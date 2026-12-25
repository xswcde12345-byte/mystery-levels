"""Taiwan equity market (TWSE/TPEx) full-day holidays and session helpers."""
import sys
from datetime import date, timedelta

_HOLIDAYS: dict[int, set[tuple[int, int]]] = {
    2026: {
        (1, 1),
        (2, 12), (2, 13), (2, 16), (2, 17), (2, 18), (2, 19), (2, 20),
        (2, 27),
        (4, 3), (4, 6),
        (5, 1),
        (6, 19),
        (9, 25), (9, 28),
        (10, 9), (10, 26),
        (12, 25),
    },
    2027: {
        (1, 1),
        (2, 2), (2, 3), (2, 4), (2, 5), (2, 8), (2, 9), (2, 10),
        (3, 1),
        (4, 5), (4, 6),
        (4, 30),
        (6, 9),
        (9, 15), (9, 28),
        (10, 11), (10, 25),
        (12, 24), (12, 31),
    },
}

_WARNED_YEARS: set[int] = set()


def holidays(y: int) -> set[date]:
    max_y = max(_HOLIDAYS)
    if y > max_y and y not in _WARNED_YEARS:
        _WARNED_YEARS.add(y)
        print(
            f"::warning::tw_calendar has no holiday table for {y} (max={max_y}); "
            f"please update scripts/tw_calendar.py with TWSE {y} holidays.",
            file=sys.stderr,
        )
    return {date(y, m, d) for m, d in _HOLIDAYS.get(y, set())}


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


def next_trading_day(d: date) -> date:
    x = d + timedelta(days=1)
    while not is_trading_day(x):
        x += timedelta(days=1)
    return x


def prev_trading_day(d: date) -> date:
    x = d - timedelta(days=1)
    while not is_trading_day(x):
        x -= timedelta(days=1)
    return x
