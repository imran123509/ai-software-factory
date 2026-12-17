"""Writing the CI and deployment files for a generated repository.

A person runs this and commits the result. The factory's token has no permission to change
workflow files, so neither generated code nor a fault in the factory can alter the pipeline
that holds the deployment credentials.
"""

from pathlib import Path

_TEMPLATES = Path(__file__).parent / "templates"
FILES = {
    "ci.yml": ".github/workflows/ci.yml",
    "deploy.yml": ".github/workflows/deploy.yml",
    "requirements.txt": ".github/factory-requirements.txt",
    "Dockerfile": "deploy/Dockerfile",
    "compose.yaml": "deploy/compose.yaml",
}


def install_templates(directory: Path) -> list[Path]:
    """Write every file, or none if any already exists."""
    targets = {name: directory / relative for name, relative in FILES.items()}
    for target in targets.values():
        if target.exists():
            raise FileExistsError(str(target))
    for name, target in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((_TEMPLATES / name).read_bytes())
    return list(targets.values())
