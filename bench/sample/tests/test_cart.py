from inventory.cart import Cart


def test_add_and_total():
    c = Cart()
    c.add("pen", 2.5, 4)
    c.add("pen", 2.5)
    assert c.count() == 5
    assert c.total() == 12.5


def test_bulk_discount():
    c = Cart()
    c.add("chair", 50, 2)
    assert c.total() == 90


def test_remove_whole_line():
    c = Cart()
    c.add("pen", 1, 3)
    c.remove("pen")
    assert c.count() == 0
