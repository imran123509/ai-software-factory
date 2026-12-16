"""Plan rules beyond the basics in `documents.validate_plan`, and the dependency analysis a
person uses to judge a plan.

`owned_paths` are globs; a trailing slash means everything under that directory. Two globs
overlap when some file could match both (`src/app/**` and `src/app/api/*.py` do; `src/a/*.py`
and `src/b/*.py` do not). When unsure the check says they overlap: that costs a planner some
splitting, never a missed clash.
"""

import fnmatch
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Any

from pydantic import BaseModel, ConfigDict

from factory.domain.dag import longest_path_lengths
from factory.domain.documents import PlanContent, PlannedTask, content_hash
from factory.domain.errors import InvalidDocumentError

MAX_PATHS_PER_TASK = 12
MAX_CRITERIA_PER_TASK = 6
MAX_DEPENDENCIES_PER_TASK = 8
AGENT_TASK_ROLES = frozenset({"developer", "test_author"})
# Top-level directories that belong to no architecture module.
UNOWNED_DIRECTORIES = ("tests", "docs")

# Files that many tasks would otherwise edit at once. A task owning one must declare the
# named resource, and the scheduler then lets only one such task run at a time.
HOT_SPOTS: dict[str, tuple[str, ...]] = {
    "dependencies": ("pyproject.toml", "uv.lock", "requirements*.txt"),
    "migrations": ("alembic.ini", "src/*/migrations/**", "migrations/**", "alembic/**"),
    "wiring": ("src/*/main.py", "src/*/app.py", "src/*/__init__.py", "src/*/config.py"),
    "ci": (".github/**", ".gitlab-ci.yml", "Dockerfile", "docker-compose*.yml"),
}


def static_prefix(pattern: str) -> str:
    """The literal leading directories of a glob, with no trailing slash."""
    parts: list[str] = []
    for part in pattern.replace("\\", "/").strip("/").split("/"):
        if any(c in part for c in "*?["):
            break
        parts.append(part)
    return "/".join(parts)


def _normalize(glob: str) -> tuple[str, ...]:
    text = glob.replace("\\", "/").removeprefix("./")
    if text.endswith("/"):
        text += "**"  # a directory means everything under it
    return tuple(part for part in text.split("/") if part)


def _wild(segment: str) -> bool:
    return any(c in segment for c in "*?[")


def _segments_compatible(a: str, b: str) -> bool:
    wa, wb = _wild(a), _wild(b)
    if not wa and not wb:
        return a == b
    if wa and wb:
        return True  # cannot tell cheaply, so assume they can meet
    literal, pattern = (b, a) if wa else (a, b)
    return fnmatch.fnmatchcase(literal, pattern)


@cache
def _may_meet(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if not a and not b:
        return True
    if a and a[0] == "**":
        return _may_meet(a[1:], b) or (bool(b) and _may_meet(a, b[1:]))
    if b and b[0] == "**":
        return _may_meet(a, b[1:]) or (bool(a) and _may_meet(a[1:], b))
    if not a or not b:
        return False
    return _segments_compatible(a[0], b[0]) and _may_meet(a[1:], b[1:])


def paths_overlap(a: str, b: str) -> bool:
    """True if some file could match both globs. Errs toward True when unsure."""
    return _may_meet(_normalize(a), _normalize(b))


def hot_spots_of(path: str) -> set[str]:
    return {
        resource
        for resource, patterns in HOT_SPOTS.items()
        if any(paths_overlap(path, pattern) for pattern in patterns)
    }


def ancestors(dependencies: Mapping[str, Sequence[str]]) -> dict[str, set[str]]:
    """Every task each task must wait for, directly or not. Needs an acyclic graph."""
    result: dict[str, set[str]] = {}

    def visit(node: str) -> set[str]:
        if node not in result:
            found: set[str] = set()
            for parent in dependencies[node]:
                found |= {parent} | visit(parent)
            result[node] = found
        return result[node]

    for node in dependencies:
        visit(node)
    return result


def plan_problems(plan: PlanContent, *, module_paths: Sequence[str] | None = None) -> list[str]:
    """Problems a person should never have to find. `module_paths` are the paths owned by
    the approved architecture's modules; when given, every task must stay inside them."""
    problems: list[str] = []
    graph = {t.key: t.depends_on for t in plan.tasks}
    try:
        longest_path_lengths(graph)
        before = ancestors(graph)
    except InvalidDocumentError as exc:
        return [str(exc)]  # the rest assumes an acyclic graph

    for task in plan.tasks:
        problems += _task_problems(task, module_paths)

    for i, a in enumerate(plan.tasks):
        for b in plan.tasks[i + 1 :]:
            ordered = a.key in before[b.key] or b.key in before[a.key]
            if ordered:
                continue
            clash = next(
                ((pa, pb) for pa in a.owned_paths for pb in b.owned_paths if paths_overlap(pa, pb)),
                None,
            )
            if clash:
                problems.append(
                    f"tasks {a.key} and {b.key} can run at the same time but both own "
                    f"{clash[0]!r} / {clash[1]!r}: order them or split the paths"
                )
    return problems


def _task_problems(task: PlannedTask, module_paths: Sequence[str] | None) -> list[str]:
    problems: list[str] = []
    if len(task.owned_paths) > MAX_PATHS_PER_TASK:
        problems.append(f"task {task.key} owns {len(task.owned_paths)} paths; split it")
    if len(task.ac_keys) > MAX_CRITERIA_PER_TASK:
        problems.append(f"task {task.key} covers {len(task.ac_keys)} criteria; split it")
    if len(set(task.depends_on)) > MAX_DEPENDENCIES_PER_TASK:
        problems.append(f"task {task.key} has too many dependencies; add an integration task")
    if len(set(task.depends_on)) != len(task.depends_on):
        problems.append(f"task {task.key} lists a dependency twice")
    for path in task.owned_paths:
        normalized = path.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/") or ":" in normalized:
            problems.append(f"task {task.key} path {path!r} must be relative and inside the repo")
            continue
        missing = hot_spots_of(path) - set(task.resources)
        if missing:
            problems.append(
                f"task {task.key} owns {path!r}, which includes shared files: "
                f"declare resource(s) {sorted(missing)}"
            )
        if module_paths is not None and not hot_spots_of(path):
            prefix = static_prefix(path)
            inside = any(
                prefix == static_prefix(m) or prefix.startswith(static_prefix(m).rstrip("/") + "/")
                for m in (*module_paths, *UNOWNED_DIRECTORIES)
            )
            if not inside:
                problems.append(
                    f"task {task.key} path {path!r} is outside every architecture module"
                )
    return problems


@dataclass(frozen=True)
class PlanAnalysis:
    """What a reviewer needs to see about the shape of a plan."""

    waves: list[list[str]]
    critical_path: list[str]
    max_width: int
    # Resources and the tasks that contend for them; those tasks run one at a time.
    contention: dict[str, list[str]]
    unordered_pairs_sharing_resources: int


def analyze_plan(plan: PlanContent) -> PlanAnalysis:
    graph = {t.key: sorted(set(t.depends_on)) for t in plan.tasks}
    longest_path_lengths(graph)  # validates: no cycles, no unknown tasks
    level: dict[str, int] = {}

    def depth(key: str) -> int:
        if key not in level:
            level[key] = 1 + max((depth(d) for d in graph[key]), default=0)
        return level[key]

    for key in graph:
        depth(key)
    waves: list[list[str]] = [[] for _ in range(max(level.values()))]
    for key, wave in level.items():
        waves[wave - 1].append(key)
    waves = [sorted(w) for w in waves]

    tail = max(level, key=lambda k: (level[k], k))
    path = [tail]
    while graph[path[-1]]:
        path.append(max(graph[path[-1]], key=lambda k: (level[k], k)))
    path.reverse()

    by_resource: dict[str, list[str]] = defaultdict(list)
    for task in plan.tasks:
        for resource in task.resources:
            by_resource[resource].append(task.key)
    contention = {r: sorted(keys) for r, keys in by_resource.items() if len(keys) > 1}
    before = ancestors(graph)
    shared = sum(
        1
        for keys in contention.values()
        for i, a in enumerate(keys)
        for b in keys[i + 1 :]
        if a not in before[b] and b not in before[a]
    )
    return PlanAnalysis(
        waves=waves,
        critical_path=path,
        max_width=max(len(w) for w in waves),
        contention=contention,
        unordered_pairs_sharing_resources=shared,
    )


# What the Planning agent returns. Strict-schema friendly: no defaults, no constraints.
class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskDraft(_Out):
    key: str
    role: str
    title: str
    description: str
    depends_on: list[str]
    owned_paths: list[str]
    resources: list[str]
    ac_keys: list[str]


class PlanDraft(_Out):
    summary: str
    tasks: list[TaskDraft]


def agent_plan_problems(draft: PlanDraft) -> list[str]:
    problems = [
        f"task {t.key} has role {t.role!r}; use one of {sorted(AGENT_TASK_ROLES)}"
        for t in draft.tasks
        if t.role not in AGENT_TASK_ROLES
    ]
    if not draft.summary.strip():
        problems.append("the plan has no summary")
    problems += [
        f"task {t.key} has no description" for t in draft.tasks if not t.description.strip()
    ]
    return problems


def to_plan_content(draft: PlanDraft) -> dict[str, Any]:
    return {
        "summary": draft.summary,
        "tasks": [t.model_dump(mode="json") for t in draft.tasks],
    }


def plan_hash(plan: PlanContent) -> str:
    return content_hash(plan.model_dump(mode="json"))
