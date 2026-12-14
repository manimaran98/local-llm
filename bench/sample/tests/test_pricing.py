import pytest

from inventory.pricing import apply_discount, format_price


def test_apply_discount():
    assert apply_discount(200, 10) == 180
    assert apply_discount(50, 0) == 50


def test_apply_discount_rejects_bad_percent():
    with pytest.raises(ValueError):
        apply_discount(10, 150)


def test_format_price():
    assert format_price(3.5) == "$3.50"
    assert format_price(1234) == "$1,234.00"
