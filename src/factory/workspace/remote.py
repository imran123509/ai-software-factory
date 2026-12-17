"""The only git operations that use the network: fetching a base branch and pushing a run's
integration branch. Run in the factory's own repository, which generated code cannot write.
"""

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Remote:
    url: str
    default_branch: str = "main"
    protocol: str = "https"  # the single git protocol allowed for this remote
    env: Mapping[str, str] = field(default_factory=dict, repr=False)  # holds the credential


def token_environment(token: str, origin: str = "https://github.com/") -> dict[str, str]:
    """Pass the credential as git configuration in the environment: not in the URL, which git
    would store, and not in an argument, which other processes can read. It applies to
    `origin` only, and redirects are not followed, so it cannot be sent elsewhere."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    settings = (
        (f"http.{origin}.extraheader", f"AUTHORIZATION: basic {basic}"),
        ("http.followRedirects", "false"),
        ("credential.helper", ""),
    )
    env = {"GIT_CONFIG_COUNT": str(len(settings))}
    for index, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env
