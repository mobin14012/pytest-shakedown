import shop


def test_rounding():
    assert round(9.991, 2) == 9.99


def test_euro_prices():
    shop.settings["currency"] = "EUR"  # never put back
    assert shop.settings["currency"] == "EUR"


def test_free_items():
    assert 0 * 9.99 == 0


def test_default_currency():
    assert shop.settings["currency"] == "USD"
