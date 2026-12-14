"""Price helpers for the inventory sample."""


def apply_discount(price: float, percent: float) -> float:
    """Return price reduced by `percent` (e.g. 10 means 10%)."""
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return price - price * percent / 100


def format_price(amount: float) -> str:
    """Format an amount as a dollar string, e.g. 3.5 -> '$3.50'."""
    return f"${amount:,.2f}"
