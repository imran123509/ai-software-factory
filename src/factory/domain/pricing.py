from dataclasses import dataclass
from decimal import Decimal

from factory.domain.llm import Usage

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal


def _price(i: str, o: str, read: str, w5: str, w1: str) -> ModelPrice:
    return ModelPrice(*(Decimal(v) for v in (i, o, read, w5, w1)))


# claude-opus-5-5 figures are the published ones. Sonnet's cache-write prices are derived
# from the same 1.25x and 2x multiples of the input price; check them against current pricing.
PRICES: dict[str, ModelPrice] = {
    "claude-opus-5-5": _price("4", "20", "0.20", "5", "8"),
    "claude-sonnet-5-5": _price("2", "10", "0.10", "2.5", "4"),
}


def cost_usd(
    model: str, usage: Usage, prices: dict[str, ModelPrice] | None = None
) -> tuple[Decimal, bool]:
    """Return (cost, estimated). A model with no known price is billed at the most expensive
    known rate, so budgets err toward stopping early rather than overspending."""
    table = PRICES if prices is None else prices
    price = table.get(model)
    estimated = price is None
    if price is None:
        price = ModelPrice(
            *(max(getattr(p, f) for p in table.values()) for f in ModelPrice.__dataclass_fields__)
        )
    total = (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_tokens * price.cache_read
        + usage.cache_write_5m_tokens * price.cache_write_5m
        + usage.cache_write_1h_tokens * price.cache_write_1h
    ) / _MILLION
    return total, estimated
