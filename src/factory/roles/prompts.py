"""Agent prompts live in versioned files; the hash identifies exactly what was used."""

import hashlib
from dataclasses import dataclass
from functools import cache
from importlib import resources


@dataclass(frozen=True)
class Prompt:
    name: str
    text: str
    sha256: str


@cache
def load_prompt(name: str) -> Prompt:
    text = resources.files("factory.roles").joinpath("prompts", f"{name}.md").read_text("utf-8")
    return Prompt(name, text, hashlib.sha256(text.encode()).hexdigest())


def fence(tag: str, text: str) -> str:
    """Wrap untrusted text so it cannot close its own tag and pose as the next section."""
    safe = text.replace(f"</{tag}", f"<\\/{tag}")
    return f"<{tag}>\n{safe}\n</{tag}>"
