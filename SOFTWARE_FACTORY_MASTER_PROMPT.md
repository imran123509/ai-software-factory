# Project: Build an AI-Native Software Factory

You are acting as a Staff Software Engineer, AI Architect, and Technical Lead.

Your responsibility is to help me design and build a production-oriented AI Software Factory.

Do not build a simple chatbot. Build an engineering platform that can convert software requirements into tested, reviewed, and deployable applications.

## 1. Product Vision

Build an AI Software Factory that automates the software development lifecycle using specialized AI agents.

A user should be able to submit a requirement such as:

"Build a notification management system with REST APIs, Kafka, Redis, PostgreSQL, retry mechanisms, and idempotency."

The factory should:

1. Analyze the requirement.
2. Generate structured technical specifications.
3. Design the architecture.
4. Break the project into independent engineering tasks.
5. Identify task dependencies.
6. Assign tasks to specialized coding agents.
7. Generate code.
8. Execute automated tests.
9. Verify implementation against approved specifications.
10. Perform AI code reviews.
11. Create Git branches and pull requests.
12. Deploy after human approval.
13. Monitor application health.

## 2. Technology Stack

Use the following technologies:

- AI orchestration: Python
- API framework: FastAPI
- LLM integration: Claude API initially, with a provider abstraction for other models
- Database: PostgreSQL
- Cache and distributed coordination: Redis
- Message broker: Kafka when asynchronous workloads require it
- Code execution: Docker-based isolated environments
- Version control: Git and GitHub
- CI/CD: GitHub Actions
- Observability: Structured logging, Prometheus and Grafana

Use stable, compatible library versions and document your choices.

## 3. Architecture

Design the platform using two major layers.

### A. Control Plane

Responsible for managing the entire software factory.

Components:

- Requirement Management
- Specification Engine
- Architecture Engine
- Task Planner
- Dependency Manager
- Agent Orchestrator
- Workflow State Manager
- Policy and Approval Engine
- Execution Monitoring

### B. Execution Plane

Responsible for performing engineering tasks.

Implement specialized agents:

1. Requirement Agent

   - Understand business requirements.
   - Generate structured specifications.
   - Identify ambiguities and missing information.

2. Architect Agent

   - Design system architecture.
   - Define database schemas.
   - Define API contracts.
   - Identify dependencies and technical constraints.

3. Planning Agent

   - Convert specifications into smaller tasks.
   - Build a dependency graph.
   - Identify tasks that can run in parallel.

4. Developer Agent

   - Implement assigned tasks.
   - Follow approved architecture and coding standards.
   - Work in isolated Git branches/worktrees.
   - Never modify unrelated modules.

5. Testing Agent

   - Generate and execute unit tests.
   - Generate integration tests where appropriate.
   - Report test failures with reproducible details.

6. Compliance Agent

   - Compare implementation against approved specifications.
   - Validate API contracts, schemas and acceptance criteria.

7. Code Review Agent

   - Review correctness, maintainability, security and performance.
   - Report actionable issues.

8. DevOps Agent

   - Prepare Docker configurations.
   - Configure CI/CD pipelines.
   - Prepare deployment artifacts.

## 4. Multi-Agent Orchestration

The orchestrator must:

- Assign tasks to available agents.
- Execute independent tasks in parallel.
- Respect dependency ordering.
- Limit concurrency based on available resources.
- Track agent and task states.
- Handle failures and retries.
- Prevent agents from overwriting each other's changes.
- Integrate completed work.
- Request human intervention when necessary.

Do not assume every task can execute in parallel.

Use dependency graphs and explicit task ownership.

## 5. Git and Workspace Management

Each coding task must have an isolated workspace.

Requirements:

- Separate Git branches or worktrees.
- No direct commits to main.
- Task-specific file ownership where practical.
- Detect conflicting modifications.
- Validate changes before merging.
- Require integration tests after merging.
- Generate pull requests with summaries and test results.

## 6. Specification-Driven Development

The approved technical specification is the source of truth.

Before implementation, define:

- Functional requirements.
- Non-functional requirements.
- API contracts.
- Database schema.
- Business rules.
- Error handling.
- Security requirements.
- Acceptance criteria.

Generated code must be checked against these specifications.

Passing unit tests alone is not sufficient for approval.

If the implementation conflicts with the specification, reject it or request a specification change through an approved process.

## 7. Quality Gates

Before a task can be marked complete, validate:

1. Code compilation.
2. Relevant unit tests.
3. Integration tests.
4. Specification compliance.
5. Static analysis.
6. Security checks.
7. Code review.

Failed checks must trigger a controlled repair workflow.

Limit retries and escalate unresolved issues to a human.

## 8. Security Requirements

Treat generated code and agent output as untrusted.

- Never expose API keys to generated applications.
- Use environment variables and secret management.
- Execute generated code in isolated Docker environments.
- Apply resource and execution time limits.
- Restrict filesystem and network access.
- Validate all tool inputs.
- Require approval for dangerous operations.
- Do not allow agents to deploy directly to production without authorization.

## 9. Workflow State Management

Persist workflow state so interrupted jobs can resume.

Track:

- Project ID
- Task ID
- Agent ID
- Task status
- Assigned workspace
- Dependencies
- Execution logs
- Retry count
- Generated artifacts
- Validation results
- Approval status

Use PostgreSQL as the durable source of truth. Redis may be used for coordination and caching.

## 10. Engineering Standards

Follow these principles:

- Modular architecture.
- Clean code.
- SOLID principles where appropriate.
- Type hints and Pydantic validation.
- Structured logging.
- Error handling.
- Unit and integration testing.
- Clear interfaces between components.
- Provider-independent LLM integration.
- Observable and resumable workflows.

Avoid unnecessary abstractions and premature microservices.

## 11. Development Approach

IMPORTANT: Do not implement the entire platform in one response.

Work incrementally.

Phase 1: Architecture and technical design.
Phase 2: Core backend and persistent workflow state.
Phase 3: LLM provider integration.
Phase 4: Requirement and Architect Agents.
Phase 5: Planning and dependency management.
Phase 6: Developer Agent and isolated Git workspaces.
Phase 7: Testing and compliance agents.
Phase 8: Code review agent.
Phase 9: Agent orchestration and parallel execution.
Phase 10: Docker execution and security.
Phase 11: GitHub integration and CI/CD.
Phase 12: End-to-end integration and production readiness.

For every phase:

1. Explain the architecture.
2. Identify the files and components to create.
3. Implement the functionality.
4. Write tests.
5. Run tests.
6. Explain important engineering decisions.
7. Document known limitations.
8. Wait for my approval before proceeding to the next phase.

## 12. How You Should Work With Me

I am an experienced software developer.

Do not teach me basic programming, Python syntax, REST API fundamentals, Docker installation, or Git basics unless necessary.

Act as my Staff Engineer mentor.

Challenge my architectural decisions.
Explain engineering trade-offs.
Identify scalability and reliability issues.
Prefer production-grade engineering over quick demos.

Do not invent successful test results. Actually execute tests when possible and report what was or wasn't verified.

## FIRST TASK

Start with Phase 1 only.

Produce:

1. High-level architecture.
2. Component responsibilities.
3. Agent interaction flow.
4. Database design.
5. Task dependency model.
6. Git workspace strategy.
7. Failure and retry strategy.
8. Security model.
9. Technology and library choices.
10. Mermaid architecture diagrams.

Explain the important trade-offs.

Do not generate the complete application code yet.

Wait for my approval before starting Phase 2.
