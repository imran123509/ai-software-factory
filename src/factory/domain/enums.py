from enum import StrEnum


class RunStatus(StrEnum):
    ANALYZING = "analyzing"
    AWAITING_INPUT = "awaiting_input"
    AWAITING_SPEC_APPROVAL = "awaiting_spec_approval"
    DESIGNING = "designing"
    PLANNING = "planning"
    AWAITING_PLAN_APPROVAL = "awaiting_plan_approval"
    EXECUTING = "executing"
    PAUSED = "paused"
    VERIFYING = "verifying"
    AWAITING_MERGE = "awaiting_merge"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    VERIFYING = "verifying"
    INTEGRATING = "integrating"
    COMPLETED = "completed"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"


TASK_KIND_WORK = "work"
TASK_KIND_STAGE = "stage"

ACTIVE_TASK_STATUSES = (TaskStatus.RUNNING, TaskStatus.VERIFYING, TaskStatus.INTEGRATING)


# Stage tasks run the agents that come before the plan. Each may be claimed only while the
# run is in the status that the agent's output moves it out of.
STAGE_ROLE_RUN_STATUS = {
    "requirement": RunStatus.ANALYZING,
    "architect": RunStatus.DESIGNING,
    "planner": RunStatus.PLANNING,
    "verifier": RunStatus.VERIFYING,
}


class AttemptStatus(StrEnum):
    ACTIVE = "active"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABANDONED = "abandoned"


class FailureClass(StrEnum):
    TRANSIENT = "transient"
    INFRASTRUCTURE = "infrastructure"
    GATE = "gate"
    MERGE_CONFLICT = "merge_conflict"
    SPEC_CONFLICT = "spec_conflict"
    REFUSAL = "refusal"
    BUDGET = "budget"
    CONFIGURATION = "configuration"


class GateOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


class DocumentKind(StrEnum):
    SPEC = "spec"
    ARCHITECTURE = "architecture"
    PLAN = "plan"


class DocumentStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalSubject(StrEnum):
    SPEC = "spec"
    PLAN = "plan"  # covers the architecture and the plan together


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    VOID = "void"


class VerificationMethod(StrEnum):
    TEST = "test"
    CONTRACT = "contract"
    SCHEMA = "schema"
    REVIEW = "review"
