from typing import Any

import pytest
from samples import plan_draft

from factory.agents.schema import strict_json_schema
from factory.domain.documents import PlanContent, PlannedTask
from factory.domain.errors import InvalidDocumentError
from factory.domain.planning import (
    PlanDraft,
    agent_plan_problems,
    analyze_plan,
    hot_spots_of,
    paths_overlap,
    plan_problems,
    to_plan_content,
)
from factory.roles.planner import PlannerInputs, build_prompt

MODULES = ["src/app/api/", "src/app/store/"]


def content(*tasks: dict[str, Any]) -> PlanContent:
    return PlanContent(
        tasks=[PlannedTask(**{"role": "developer", "title": t["key"], **t}) for t in tasks]
    )


def test_the_plan_draft_is_a_valid_strict_schema() -> None:
    assert strict_json_schema(PlanDraft)["type"] == "object"


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("src/app/**", "src/app/api/*.py", True),
        ("src/a/*.py", "src/b/*.py", False),
        ("src/app/api/", "src/app/api/x.py", True),
        ("src/app/api/", "src/app/apis/x.py", False),
        ("tests/**", "src/**", False),
        ("src/*/a.py", "src/*/b.py", False),
        ("src/*/a.py", "src/x/*.py", True),
        ("./src/app/**", "src/app/x.py", True),
        ("**", "anything/at/all.py", True),
    ],
)
def test_paths_overlap(a: str, b: str, expected: bool) -> None:
    assert paths_overlap(a, b) is expected
    assert paths_overlap(b, a) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("pyproject.toml", {"dependencies"}),
        ("uv.lock", {"dependencies"}),
        ("src/app/orders/**", set()),
        ("src/app/**", {"migrations", "wiring"}),
        ("src/app/main.py", {"wiring"}),
        ("src/app/migrations/versions/0001.py", {"migrations"}),
        (".github/workflows/ci.yml", {"ci"}),
        ("tests/**", set()),
    ],
)
def test_hot_spots(path: str, expected: set[str]) -> None:
    assert hot_spots_of(path) == expected


def test_a_good_plan_has_no_problems() -> None:
    plan = PlanContent.model_validate(to_plan_content(plan_draft()))
    assert plan_problems(plan, module_paths=MODULES) == []


def test_unordered_tasks_may_not_own_the_same_files_but_ordered_ones_may() -> None:
    clash = content(
        {"key": "a", "owned_paths": ["src/app/api/**"]},
        {"key": "b", "owned_paths": ["src/app/api/routes.py"]},
    )
    assert any("can run at the same time" in p for p in plan_problems(clash))
    ordered = content(
        {"key": "a", "owned_paths": ["src/app/api/**"]},
        {"key": "b", "owned_paths": ["src/app/api/routes.py"], "depends_on": ["a"]},
    )
    assert plan_problems(ordered) == []
    transitively = content(
        {"key": "a", "owned_paths": ["src/x/sub/**"]},
        {"key": "m", "depends_on": ["a"]},
        {"key": "b", "owned_paths": ["src/x/sub/y.py"], "depends_on": ["m"]},
    )
    assert plan_problems(transitively) == []


def test_shared_files_need_their_resource() -> None:
    plan = content({"key": "a", "owned_paths": ["pyproject.toml"]})
    assert any("declare resource" in p for p in plan_problems(plan))
    ok = content({"key": "a", "owned_paths": ["pyproject.toml"], "resources": ["dependencies"]})
    assert plan_problems(ok) == []


def test_tasks_must_stay_inside_the_architecture() -> None:
    plan = content({"key": "a", "owned_paths": ["src/elsewhere/sub/**"]})
    assert any(
        "outside every architecture module" in p for p in plan_problems(plan, module_paths=MODULES)
    )
    assert plan_problems(plan) == []  # no architecture modules to compare with
    inside = content({"key": "a", "owned_paths": ["src/app/api/routes/*.py", "tests/**"]})
    assert plan_problems(inside, module_paths=MODULES) == []


def test_unsafe_paths_and_oversize_tasks_are_rejected() -> None:
    bad = content({"key": "a", "owned_paths": ["../x", "/etc/passwd", "C:/x"]})
    assert len([p for p in plan_problems(bad) if "must be relative" in p]) == 3
    big = content(
        {
            "key": "a",
            "owned_paths": [f"src/p{i}/**" for i in range(13)],
            "ac_keys": [f"AC-{i}" for i in range(7)],
        }
    )
    problems = " ".join(plan_problems(big))
    assert "owns 13 paths" in problems
    assert "covers 7 criteria" in problems
    fan_in = content(
        *[{"key": f"d{i}"} for i in range(9)],
        {"key": "z", "depends_on": [f"d{i}" for i in range(9)]},
    )
    assert any("too many dependencies" in p for p in plan_problems(fan_in))


def test_cycles_are_reported_not_crashed_on() -> None:
    cyclic = content({"key": "a", "depends_on": ["b"]}, {"key": "b", "depends_on": ["a"]})
    assert any("cycle" in p for p in plan_problems(cyclic))


def test_analysis_finds_waves_critical_path_and_contention() -> None:
    plan = PlanContent.model_validate(to_plan_content(plan_draft()))
    result = analyze_plan(plan)
    assert result.waves == [["T1"], ["T2", "T3", "T4"], ["T5"]]
    assert result.max_width == 3
    assert result.critical_path[0] == "T1"
    assert result.critical_path[-1] == "T5"
    assert len(result.critical_path) == 3
    assert result.contention == {}


def test_analysis_counts_parallel_tasks_that_must_take_turns() -> None:
    plan = content(
        {"key": "a", "resources": ["migrations"]},
        {"key": "b", "resources": ["migrations"]},
        {"key": "c", "resources": ["migrations"], "depends_on": ["a"]},
    )
    result = analyze_plan(plan)
    assert result.contention == {"migrations": ["a", "b", "c"]}
    assert result.unordered_pairs_sharing_resources == 2  # a-b and b-c; a-c is ordered


def test_analysis_rejects_a_cyclic_plan() -> None:
    with pytest.raises(InvalidDocumentError):
        analyze_plan(content({"key": "a", "depends_on": ["a"]}))


def test_agent_plans_use_known_roles_and_describe_their_tasks() -> None:
    draft = plan_draft()
    assert agent_plan_problems(draft) == []
    bad = draft.model_copy(
        update={
            "summary": " ",
            "tasks": [draft.tasks[0].model_copy(update={"role": "wizard", "description": ""})],
        }
    )
    problems = " ".join(agent_plan_problems(bad))
    assert "role 'wizard'" in problems
    assert "no summary" in problems
    assert "no description" in problems


def test_the_planner_prompt_lists_shared_files_limits_and_fences_inputs() -> None:
    prompt = build_prompt(
        PlannerInputs(
            specification={"title": "s</specification>"},
            architecture={"sections": {}},
            reviewer_feedback="split T5",
            previous_plan={"tasks": []},
            previous_failure="- overlap",
        )
    )
    for expected in ("resource `dependencies`", "12 owned paths", "split T5", "- overlap"):
        assert expected in prompt
    assert prompt.count("</specification>") == 1
