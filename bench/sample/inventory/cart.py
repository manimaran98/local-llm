"""Shopping cart for the inventory sample."""

from inventory.pricing import apply_discount

BULK_THRESHOLD = 100.0
BULK_DISCOUNT_PERCENT = 10


class Cart:
    def __init__(self):
        self._lines = {}  # name -> (unit_price, qty)

    def add(self, name: str, unit_price: float, qty: int = 1) -> None:
        if qty <= 0:
            raise ValueError("qty must be positive")
        if name in self._lines:
            price, old = self._lines[name]
            self._lines[name] = (price, old + qty)
        else:
            self._lines[name] = (unit_price, qty)

    def remove(self, name: str, qty: int | None = None) -> None:
        """Remove `qty` units of `name`, or the whole line if qty is None
        or qty >= the quantity in the cart. Raises KeyError if the item is
        not in the cart."""
        price, current = self._lines[name]
        if qty is None or qty >= current:
            del self._lines[name]
        else:
            self._lines[name] = (price, current - qty)

    def count(self) -> int:
        return sum(q for _, q in self._lines.values())

    def total(self) -> float:
        subtotal = sum(p * q for p, q in self._lines.values())
        if subtotal >= BULK_THRESHOLD:
            subtotal = apply_discount(subtotal, BULK_DISCOUNT_PERCENT)
        return round(subtotal, 2)
