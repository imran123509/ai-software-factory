"""Content-addressed storage for logs, diffs and reports."""

import hashlib
import os
import tempfile
from pathlib import Path

from factory.domain.results import ArtifactRef


class LocalArtifactStore:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def put(self, kind: str, data: bytes) -> ArtifactRef:
        digest = hashlib.sha256(data).hexdigest()
        target = self._root / digest[:2] / digest
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            # Write-then-rename so a crash never leaves a truncated object under its hash.
            handle, temporary = tempfile.mkstemp(dir=target.parent)
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            os.replace(temporary, target)
        return ArtifactRef(kind=kind, sha256=digest, size=len(data), uri=target.as_uri())
