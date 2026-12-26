"""What Claude's models cost."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Prices:
    """US dollars per million tokens, at list price."""

    input: float
    write_5m: float
    write_1h: float
    cache_read: float
    output: float


# https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-24.
_PRICES = {
    "claude-opus-5-6": Prices(4.0, 5.0, 8.0, 0.20, 20.0),
    "claude-sonnet-5-6": Prices(2.0, 2.50, 4.0, 0.10, 10.0),
    "claude-haiku-5-5": Prices(0.10, 0.125, 0.20, 0.01, 0.50),
}
# Haiku costs more for a request whose input is larger than this.
_HAIKU_LONG_LIMIT = 100_000
_HAIKU_LONG_PRICES = Prices(0.50, 0.625, 1.0, 0.05, 2.50)


def prices_of(model: str, input_tokens: int) -> Prices | None:
    """Return the prices of a request, or None if no price is known.

    ``input_tokens`` are all input tokens of the request, cached ones too.
    """
    for prefix, prices in _PRICES.items():
        if model.startswith(prefix):
            break
    else:
        return None
    if prefix == "claude-haiku-5-5" and input_tokens > _HAIKU_LONG_LIMIT:
        return _HAIKU_LONG_PRICES
    return prices
