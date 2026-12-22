"""A tiny shop with the kinds of bugs that make tests flaky."""
import datetime
import random

settings = {"currency": "USD"}


def discount_code():
    return "".join(random.choice("ABCDEFGHJK23456789") for _ in range(6))


def same_day_next_month():
    today = datetime.date.today()
    return today.replace(year=today.year + today.month // 12, month=today.month % 12 + 1)
