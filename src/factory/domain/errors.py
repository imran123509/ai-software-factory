class FactoryError(Exception):
    """Base class for expected, caller-visible failures."""


class NotFoundError(FactoryError):
    pass


class ConflictError(FactoryError):
    """The request is valid but not allowed in the current state."""


class InvalidTransitionError(ConflictError):
    pass


class InvalidDocumentError(FactoryError):
    pass


class LeaseLostError(FactoryError):
    """The worker no longer owns the task and must discard its result."""


class ProviderError(FactoryError):
    """A language-model provider call failed."""


class TransientProviderError(ProviderError):
    """Rate limit, overload, timeout or network failure. Worth retrying later."""

    def __init__(
        self, message: str, retry_after: float | None = None, *, rate_limited: bool = False
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        # The provider asked for fewer requests (429 or overload), not just a failed one.
        self.rate_limited = rate_limited


class ConfigurationError(ProviderError):
    """Credentials, permissions, model name or request shape. Retrying cannot help."""


class BudgetExceededError(FactoryError):
    pass


class RefusalError(FactoryError):
    def __init__(self, category: str | None) -> None:
        super().__init__(f"the model declined the request (category: {category or 'unknown'})")
        self.category = category


class AgentLoopError(FactoryError):
    """The model's output could not be used: truncated, invalid, or never finished."""

    def __init__(self, message: str, fingerprint: str) -> None:
        super().__init__(message)
        self.fingerprint = fingerprint
