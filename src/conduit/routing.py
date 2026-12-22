"""Pick which providers to try for a payment, best first.

Step 1, rules: for each currency, an ordered list of preferred providers (set with
ROUTING_RULES). Providers that are not configured, or that cannot take the currency, drop out.
Step 2, health: providers whose circuit is open drop out, and the rest are ordered by recent
success rate. Rates are rounded to the nearest tenth, so a tiny difference keeps the rule order,
and a provider is only judged once it has the breaker's minimum number of recent calls: one
hiccup must not demote it.
A provider whose cooldown is over (half-open) goes FIRST: it needs one real call as its test,
and the next provider is the safety net if that call fails. Without this, a recovered provider
behind a healthy one would never be tried again.
"""

import json

from conduit.health import CircuitBreaker, HealthTracker, State
from conduit.providers.base import PaymentProvider
from conduit.schemas import SUPPORTED_CURRENCIES

KNOWN_PROVIDERS = frozenset({"mock", "stripe", "razorpay"})

# Real providers first. Mock is last: it is a stand-in, not a way to take real money.
DEFAULT_RULES: dict[str, list[str]] = {
    "INR": ["razorpay", "stripe", "mock"],
    "USD": ["stripe", "mock"],
}


def parse_rules(raw: str) -> dict[str, list[str]]:
    """ROUTING_RULES is JSON like {"USD": ["mock", "stripe"]}. It overrides the defaults."""
    rules = {currency: list(order) for currency, order in DEFAULT_RULES.items()}
    if not raw.strip():
        return rules
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"ROUTING_RULES is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise ValueError('ROUTING_RULES must be a JSON object like {"USD": ["stripe"]}')
    for currency, order in parsed.items():
        if currency not in SUPPORTED_CURRENCIES:
            raise ValueError(f"ROUTING_RULES: unsupported currency {currency!r}")
        if not isinstance(order, list) or not all(isinstance(n, str) for n in order):
            raise ValueError(f"ROUTING_RULES[{currency}] must be a list of provider names")
        unknown = set(order) - KNOWN_PROVIDERS
        if unknown:
            raise ValueError(f"ROUTING_RULES[{currency}]: unknown provider(s) {sorted(unknown)}")
        if len(set(order)) != len(order):
            raise ValueError(f"ROUTING_RULES[{currency}] lists a provider twice")
        rules[currency] = order
    return rules


class Router:
    def __init__(
        self,
        providers: dict[str, PaymentProvider],
        rules: dict[str, list[str]],
        breaker: CircuitBreaker,
        health: HealthTracker,
    ):
        self.providers = providers
        self.rules = rules
        self.breaker = breaker
        self.health = health

    def eligible(self, currency: str) -> list[str]:
        """Configured providers that can take this currency, in rule order. Health ignored."""
        return [
            name
            for name in self.rules.get(currency, [])
            if name in self.providers and currency in self.providers[name].currencies
        ]

    async def candidates(self, currency: str) -> list[str]:
        """Providers worth trying now, best first. Empty when none can take it right now."""
        ranked = []
        for name in self.eligible(currency):
            state = await self.breaker.state(name)
            if state == State.OPEN:
                continue
            h = await self.health.snapshot(name)
            tenths = h.tenths if h.calls >= self.breaker.min_calls else 10
            ranked.append((0 if state == State.HALF_OPEN else 1, -tenths, len(ranked), name))
        # The third item is the position in the rules, so equal health keeps the rule order.
        return [name for *_, name in sorted(ranked)]
