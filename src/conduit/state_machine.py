"""The only place that decides which payment status changes are legal."""

from enum import StrEnum

from conduit.errors import InvalidTransition


class Status(StrEnum):
    CREATED = "created"
    AUTHORIZED = "authorized"
    CAPTURED = "captured"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"
    FAILED = "failed"
    CANCELED = "canceled"


S = Status
ALLOWED: dict[Status, frozenset[Status]] = {
    S.CREATED: frozenset({S.AUTHORIZED, S.FAILED, S.CANCELED}),
    S.AUTHORIZED: frozenset({S.CAPTURED, S.FAILED, S.CANCELED}),
    S.CAPTURED: frozenset({S.PARTIALLY_REFUNDED, S.REFUNDED}),
    S.PARTIALLY_REFUNDED: frozenset({S.PARTIALLY_REFUNDED, S.REFUNDED}),
    S.REFUNDED: frozenset(),
    S.FAILED: frozenset(),
    S.CANCELED: frozenset(),
}


def can_transition(current: Status, target: Status) -> bool:
    return target in ALLOWED[current]


def assert_transition(current: Status | str, target: Status | str) -> None:
    current, target = Status(current), Status(target)
    if not can_transition(current, target):
        raise InvalidTransition(current.value, target.value)
