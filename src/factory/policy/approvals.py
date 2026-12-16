"""An approval is bound to the exact content the human reviewed."""

from factory.domain.documents import content_hash
from factory.persistence.models import Document


def spec_subject_hash(spec: Document) -> str:
    return spec.content_hash


def plan_subject_hash(architecture: Document, plan: Document) -> str:
    return content_hash({"architecture": architecture.content_hash, "plan": plan.content_hash})
