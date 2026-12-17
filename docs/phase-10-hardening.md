# Phase 10: Docker execution and security hardening

Status: **approved**. Date: 2026-12-16.
**No container has ever been run.** Docker is not installed on the development machine, so every
statement about what a container prevents is a statement about the flags passed to Docker, not
an observation.

## A sandbox escape that was found and fixed

Present since Phase 6. A task's checkout is a git worktree, and its `.git` is a small file
pointing at the repository. The sandbox could write to the whole checkout, including that file.
Code under test could repoint it at a repository of its own making with a content filter
configured; the next `git add`, run by the factory **on the host**, would execute that filter.

This was reproduced with a harmless marker command, then fixed. It was not exploited: no real
model or container has run. A related gap let `write_file` create a nested `.git` directory,
because only the first part of a path was checked.

| Defence | Depends on Docker |
|---------|-------------------|
| The factory passes its own `--git-dir` and `--work-tree`; it never follows the pointer | No |
| Before any git command, an altered pointer or a nested git directory is refused | No |
| Any spelling of `.git` (case, trailing dot or space, stream suffix, short name) is refused | No |
| The pointer is mounted read-only in the container | Yes |

Tests: `tests/integration/test_escape.py`.

## Layers

```mermaid
flowchart TB
  model["model output (untrusted)"] --> tools["tools: paths inside the checkout,<br/>owned paths only, no git files"]
  tools --> checks["ownership, secret scan,<br/>change policy"]
  checks --> box["container: no network, read-only image,<br/>no capabilities, resource limits"]
  box --> host["host re-checks the checkout<br/>before running git"]
  host --> review["gates, then code review"]
  review --> human["a person approves the merge"]
```

## What was added

**Change policy** (`domain/change_policy.py`), applied before anything is run:

- Only packages already in the sandbox image, or listed in
  `FACTORY_SANDBOX_ALLOWED_DEPENDENCIES`, may be declared.
- URLs, paths, installer options and custom package indexes are refused.
- `.github/**`, `.gitattributes`, `.gitmodules`, `setup.py` and `setup.cfg` may not be written.

**Container flags:** never pull an image, init process, no IPC, no daemon-side logs, file size,
open file and core dump limits, a workspace size limit, and an optional `--runtime` (gVisor).

**Gates:** pytest runs with `-o addopts=`, so a project cannot configure its tests to be
collected but not run.

**Factory process:** credentials are redacted from logs, and request bodies over 1 MB are
refused while they arrive.

**`factory sandbox-check`** now also probes capabilities, seccomp, network interfaces, the
Docker socket, host credentials, `/tmp` execution, process and file size limits, and the
read-only pointer.

## Decisions

- **The host checks do not rely on the container.** A kernel or Docker fault should not be the
  only thing between generated code and the operator's machine.
- **Dependencies are a fixed image, not an install step.** Phase 1 described a build step
  through a package proxy. It was not built. Approving a package means adding it to the setting
  and to the image, then rebuilding, which a person does.
- **Protected files fail the task** instead of asking for approval, because there is no
  per-change approval flow.

## Verification

- Injection tests script a hostile model: reading outside the checkout, writing git files,
  calling tools that do not exist, adding an unknown package.
- The `addopts` test runs real pytest and shows the trick works without the override.
- 13 safeguards were each removed in turn and the tests had to fail. All 13 were caught. The
  workspace limit survived the first run for lack of a test, which was then added.

## Limitations

- **The escape probes are unrun.** The Phase 10 exit test is only half met: the injection and
  host-side escape tests run, the container probes have not.
- The workspace limit is checked after a job. It does not stop the disk filling during one.
- On a Linux host, jobs run as the factory's own unprivileged uid so they can write the
  checkout. A factory running as root falls back to uid 10001, which cannot write it.
- Tests share a process with the code they test, so that code could forge results. Black-box
  acceptance tests from a separate container were not built.
- The lint gate reads the project's own ruff configuration, so a task can relax lint rules.
  The security gate ignores project configuration.
- There is no per-attempt network with test services, so generated tests cannot use a real
  database.
- No dependency audit, semgrep or gitleaks. They fit the CI work in Phase 11.
- Redaction and the secret scan match known patterns only.
- `/docs`, `/openapi.json` and `/metrics` need no authentication. The API listens on
  localhost by default.
- Workers hold the model key and database credentials, and run on the same host as the
  containers. A dedicated machine or VM is still advised.
