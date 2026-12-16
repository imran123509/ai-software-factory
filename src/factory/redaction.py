"""Keeping credentials out of logs. A safety net, not a licence to log secrets."""

from collections.abc import MutableMapping
from typing import Any

from factory.domain.secrets import redact

_SENSITIVE_KEYS = ("password", "secret", "token", "api_key", "apikey", "authorization")


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _hide(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _hide(key: str, value: Any) -> Any:
    lower = key.lower()
    # Counts such as `output_tokens` are numbers, not credentials.
    if isinstance(value, str) and any(word in lower for word in _SENSITIVE_KEYS):
        return "[redacted]"
    return _clean(value)


def redact_event(
    _logger: Any, _method: str, event: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: run after exceptions have been rendered to text."""
    for key, value in list(event.items()):
        event[key] = _hide(key, value)
    return event
