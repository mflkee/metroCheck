"""Производственный календарь РФ для проверки дат поверки.

Источник — isdayoff.ru: он учитывает не только выходные и официальные
праздники, но и переносы рабочих дней. Данные кэшируются по месяцам,
чтобы не делать запрос на каждую строку пачки.
"""

from __future__ import annotations

import asyncio
import calendar as pycalendar
from datetime import date

import httpx

_CACHE: dict[tuple[int, int], str | None] = {}
_LOCK = asyncio.Lock()

_URL = "https://isdayoff.ru/api/getdata"
_TIMEOUT = 10.0
_HEADERS = {"User-Agent": "metroCheck-precheck/1.0"}


async def _month_data(year: int, month: int) -> str | None:
    """Строка из 0/1/2/4 по дням месяца или None, если календарь недоступен."""
    key = (year, month)
    if key in _CACHE:
        return _CACHE[key]

    async with _LOCK:
        if key in _CACHE:
            return _CACHE[key]
        text: str | None = None
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
                response = await client.get(_URL, params={"year": year, "month": month})
                response.raise_for_status()
                raw = response.text.strip()
            days = pycalendar.monthrange(year, month)[1]
            if len(raw) >= days and set(raw[:days]) <= {"0", "1", "2", "4"}:
                text = raw[:days]
        except Exception:
            text = None
        _CACHE[key] = text
        return text


def _label(day: date) -> str:
    if day.weekday() == 5:
        return "выходной день (суббота)"
    if day.weekday() == 6:
        return "выходной день (воскресенье)"
    return "праздничный/нерабочий день"


async def load_days(dates: list[date]) -> tuple[dict[str, str], set[int]]:
    """Вернуть (iso-дата → описание нерабочего дня, годы без календаря)."""
    wanted = {(d.year, d.month) for d in dates}
    failed_years: set[int] = set()
    for year, month in sorted(wanted):
        if await _month_data(year, month) is None:
            failed_years.add(year)

    result: dict[str, str] = {}
    for day in dates:
        data = await _month_data(day.year, day.month)
        if data is None:
            continue
        index = day.day - 1
        if 0 <= index < len(data) and data[index] == "1":
            result[day.isoformat()] = _label(day)
    return result, failed_years
