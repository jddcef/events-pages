"""Liturgical season and colour for a date (Roman calendar, simplified).

Used only for colour on the site: event cards without a poster, and the
ring around the diocese "stories". Not a full calendar: feasts and saints'
days are ignored apart from the rose Sundays, the Triduum and Pentecost.
"""
from __future__ import annotations

import datetime as dt

COLOURS = {  # name: (background, text)
    "violet": ("#5E2B7E", "#FFFFFF"),
    "green": ("#2E6B45", "#FFFFFF"),
    "white": ("#FBF6E7", "#7A5B12"),   # white vestments, gold trim
    "rose": ("#C9789A", "#FFFFFF"),
    "red": ("#A3242E", "#FFFFFF"),
}


def easter(year: int) -> dt.date:
    """Anonymous Gregorian computus."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def advent_start(year: int) -> dt.date:
    christmas = dt.date(year, 12, 25)
    return christmas - dt.timedelta(days=((christmas.weekday() + 1) % 7) or 7) - dt.timedelta(days=21)


def season(day: dt.date, time: str | None = None) -> tuple[str, str]:
    """(season name, colour key) for a date. An evening event on 24 December counts as Christmas (the vigil)."""
    y = day.year
    if day.month == 12 and day.day == 24 and time and time >= "16:00":
        return "Christmas", "white"
    adv = advent_start(y)
    if day >= dt.date(y, 12, 25):
        return "Christmas", "white"
    if day >= adv:
        return ("Advent", "rose") if day == adv + dt.timedelta(days=14) else ("Advent", "violet")
    jan6 = dt.date(y, 1, 6)
    baptism = jan6 + dt.timedelta(days=(6 - jan6.weekday()) or 7)  # Sunday after 6 January
    if day <= baptism:
        return "Christmas", "white"
    ez = easter(y)
    if ez - dt.timedelta(days=46) <= day < ez:
        if day == ez - dt.timedelta(days=21):
            return "Lent", "rose"
        if day == ez - dt.timedelta(days=2):
            return "Good Friday", "red"
        return "Lent", "violet"
    pentecost = ez + dt.timedelta(days=49)
    if ez <= day < pentecost:
        return "Easter", "white"
    if day == pentecost:
        return "Pentecost", "red"
    return "Ordinary Time", "green"


if __name__ == "__main__":
    for d in ["2026-11-28", "2026-11-29", "2026-12-13", "2026-12-25", "2027-01-10", "2027-01-11",
              "2027-02-10", "2027-03-07", "2027-03-26", "2027-03-28", "2027-05-16", "2027-07-01"]:
        print(d, season(dt.date.fromisoformat(d)))
