from __future__ import annotations


class QQSummarizerError(Exception):
    """Base class for expected application errors."""


class ConfigurationError(QQSummarizerError):
    pass


class NotFoundError(QQSummarizerError):
    pass


class ValidationError(QQSummarizerError):
    pass


class PermissionDeniedError(QQSummarizerError):
    pass


class ProviderError(QQSummarizerError):
    """Generic AI provider failure that may be retried."""


class ProviderLoginRequired(QQSummarizerError):
    """The provider needs an interactive login; automated retries must stop."""


class ProviderUnavailable(ProviderError):
    pass


class ProviderTimeout(ProviderError):
    pass


class AuthExpired(QQSummarizerError):
    """Microsoft Graph needs a new interactive authorization."""


class SendFailed(QQSummarizerError):
    retryable = True

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentSendFailure(SendFailed):
    retryable = False


class UncertainDelivery(SendFailed):
    """The remote side may have accepted the request but no response was read."""


class MediaError(QQSummarizerError):
    pass
