# Phase 11: GitHub integration and CI/CD

Status: **approved** (real pull request still untested). Date: 2026-12-16.
**Nothing has been run against GitHub.** Git is tested for real against local repositories and a
local HTTP server, the REST API against a stand-in. No workflow or deployment has ever run. The
Phase 11 exit test, a real pull request on a scratch repository, is therefore **not met**.

## Flow

```mermaid
sequenceDiagram
  participant P as Person
  participant F as Factory
  participant G as GitHub
  P->>F: run with a project that has a repo_url
  F->>G: fetch main (the run's work starts from it)
  F->>F: build, gate, review, verify
  P->>F: factory publish RUN
  F->>F: recheck changes and history
  F->>G: push factory/run/integration, open pull request
  G->>G: CI on the branch
  P->>G: review and merge
  P->>F: factory sync RUN
  F->>G: read pull request and CI
  F->>F: run completed
  P->>G: start the deploy workflow
```

## Setting it up

1. Create the repository on GitHub with a README, so that `main` exists. New projects only: the
   architect does not read existing code.
2. Run `factory ci-templates <your checkout>`, review the files, commit and push them yourself.
3. Protect `main`: require a pull request and the CI checks.
4. Create a fine-grained token for that repository only, with Contents and Pull requests (read
   and write) and Actions (read). Put it in `.env` as `FACTORY_GITHUB_TOKEN`.
5. Create the project with `"repo_url": "https://github.com/owner/name"`.
6. After a run reaches `awaiting_merge`: `factory publish <run-id>`, review, merge,
   `factory sync <run-id>`. The same actions are `POST /v1/runs/{id}/publish` and `/sync`.

To deploy, create a `production` environment with the four `DEPLOY_*` secrets listed in
`deploy.yml`. The host needs Docker with Compose.

## Decisions

- **Publishing is a command, not automatic.** It is the first point where work leaves the
  machine, so a person starts it.
- **The factory never merges.** The client has no call for it. Merging on GitHub is the approval.
- **A person installs the workflows.** The token has no Workflows permission, and tasks may not
  write `.github/**` or `deploy/**`. Neither generated code nor a fault in the factory can change
  the pipeline that holds deployment credentials.
- **The token is aimed only at github.com.** It is passed to git as configuration in the
  environment, not in the URL or arguments, is scoped to that origin, and redirects are not
  followed.
- **Everything outgoing is checked again**, over the whole branch and every commit in it: a
  secret that was added and then removed would still be published.
- **Text written by models is made inert** in the pull request: no mentions, issue closing,
  images, links or HTML.
- **Plain `httpx` instead of githubkit** (Phase 1 named githubkit): five endpoints did not
  justify the dependency.
- **Polling, not webhooks.** The API listens on localhost.
- **No database migration.** Publication and merge are recorded as events.

## Generated repository pipeline

| Workflow | Runs | Holds |
|----------|------|-------|
| `ci.yml` | the factory's gates, `pip-audit`, gitleaks | read-only token, no secrets |
| `deploy.yml` | only when started, only from `main` | `production` environment secrets |

The factory's own CI is `.github/workflows/ci.yml`.

## Limitations

- **The token can do more than the factory does.** Contents write allows pushing to any
  unprotected branch. Branch protection on `main` is what prevents it.
- **CI runs code nobody has reviewed**, as soon as the pull request exists. It gets no secrets,
  but it does get a runner with network access.
- A push by the factory's token triggers workflows. Do not add a workflow that gives secrets to
  `pull_request` or to pushes of `factory/**` branches.
- If `main` moves during a run, the pull request is a draft with a warning. The factory does not
  update and re-verify the branch.
- Publishing reads and writes the workspace, so it must run on the workers' machine.
- Deployment is not tracked by the factory, has no rollback, and runs no migrations. The compose
  file has no database, and the start command assumes `app.main:app`.
- Required reviewers on environments are limited to some GitHub plans for private repositories.
- Packages approved through `FACTORY_SANDBOX_ALLOWED_DEPENDENCIES` must also be added to the
  repository's `.github/factory-requirements.txt` and `deploy/Dockerfile` by hand.
- Semgrep was not added. The CI secret scan covers history, and `pip-audit` covers the pinned
  set, not packages added later by hand elsewhere.
