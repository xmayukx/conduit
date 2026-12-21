import pytest

from conduit.errors import InvalidTransition
from conduit.state_machine import ALLOWED, Status, assert_transition, can_transition

LEGAL = [(a, b) for a, targets in ALLOWED.items() for b in targets]
ILLEGAL = [(a, b) for a in Status for b in Status if not can_transition(a, b)]


@pytest.mark.parametrize(("a", "b"), LEGAL)
def test_legal_moves_pass(a, b):
    assert_transition(a, b)


@pytest.mark.parametrize(("a", "b"), ILLEGAL)
def test_illegal_moves_rejected(a, b):
    with pytest.raises(InvalidTransition):
        assert_transition(a, b)


def test_refund_before_capture_is_illegal():
    assert not can_transition(Status.AUTHORIZED, Status.REFUNDED)
    assert not can_transition(Status.CREATED, Status.PARTIALLY_REFUNDED)


def test_capture_after_cancel_is_illegal():
    assert not can_transition(Status.CANCELED, Status.CAPTURED)


@pytest.mark.parametrize("s", [Status.REFUNDED, Status.FAILED, Status.CANCELED])
def test_terminal_states_have_no_exits(s):
    assert ALLOWED[s] == frozenset()
