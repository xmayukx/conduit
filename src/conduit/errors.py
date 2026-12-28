class ConduitError(Exception):
    """Base class. Each subclass maps to one HTTP status in main.py."""


class PaymentNotFound(ConduitError):
    pass


class InvalidTransition(ConduitError):
    def __init__(self, current: str, target: str):
        super().__init__(f"Cannot move a payment from '{current}' to '{target}'")
        self.current, self.target = current, target


class InvalidAmount(ConduitError):
    pass


class IdempotencyMismatch(ConduitError):
    """Same Idempotency-Key reused with a different request."""


class IdempotencyInProgress(ConduitError):
    """Another request with this key is still running."""


class OperationInProgress(ConduitError):
    """A provider call for this payment is still running. Try again shortly."""


class ProviderError(ConduitError):
    """The provider refused or failed an operation we cannot retry elsewhere."""


class UnknownProvider(ConduitError):
    """The request named a provider this server has not configured."""


class UnsupportedCurrency(ConduitError):
    """No configured provider can take this currency."""


class ProviderUnavailable(ConduitError):
    """Every provider that could take this payment is shut off by its circuit breaker.

    Nothing is saved, so the client can retry later with the same Idempotency-Key.
    """
