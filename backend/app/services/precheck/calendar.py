"""Производственный календарь РФ для проверки дат поверки.

Источник — isdayoff.ru: он учитывает не только выходные и официальные
праздники, но и переносы рабочих дней. Данные кэшируются по месяцам,
чтобы не делать запрос на каждую строку пачки.
"""

from __future__ import annotations

import asyncio
import calendar as pycalendar
from dataclasses import dataclass
from datetime import date
from time import monotonic

import httpx

_NO_DATA = "101"  # isdayoff отвечает так, если календарь на год ещё не опубликован
_FAIL_TTL = 600.0  # ошибки и отсутствие данных перепроверяем через 10 минут


@dataclass(frozen=True)
class _Entry:
    data: str | None
    error: bool
    expires_at: float | None


_CACHE: dict[tuple[int, int], _Entry] = {}
_LOCK = asyncio.Lock()

_URL = "https://isdayoff.ru/api/getdata"
_TIMEOUT = 10.0
_HEADERS = {"User-Agent": "metroCheck-precheck/1.0"}


async def _month_data(year: int, month: int) -> tuple[str | None, bool]:
    """Вернуть (строка по дням месяца или None, была ли ошибка загрузки).

    None без ошибки означает, что календарь на этот месяц ещё не опубликован
    (isdayoff отвечает 101): для будущих лет это нормально и не предупреждение.
    """
    key = (year, month)
    cached = _CACHE.get(key)
    if cached is not None and (cached.expires_at is None or cached.expires_at > monotonic()):
        return cached.data, cached.error

    async with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None and (cached.expires_at is None or cached.expires_at > monotonic()):
            return cached.data, cached.error
        text: str | None = None
        failed = True
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
                response = await client.get(_URL, params={"year": year, "month": month})
            raw = response.text.strip()
            if response.status_code in (200, 404) and raw == _NO_DATA:
                failed = False
            else:
                response.raise_for_status()
                days = pycalendar.monthrange(year, month)[1]
                if len(raw) >= days and set(raw[:days]) <= {"0", "1", "2", "4"}:
                    text = raw[:days]
                    failed = False
        except Exception:
            failed = True
        expires_at = None if text is not None else monotonic() + _FAIL_TTL
        _CACHE[key] = _Entry(data=text, error=failed, expires_at=expires_at)
        return text, failed


def _label(day: date) -> str:
    if day.weekday() == 5:
        return "выходной день (суббота)"
    if day.weekday() == 6:
        return "выходной день (воскресенье)"
    return "праздничный/нерабочий день"


async def load_days(
    dates: list[date], today: date | None = None,
) -> tuple[dict[str, str], set[int]]:
    """Вернуть (iso-дата → описание нерабочего дня, годы без календаря).

    Проверяем только даты не позже следующего года относительно текущей даты:
    производственный календарь на более дальние годы ещё не публикуется, и
    запрашивать его (а тем более предупреждать об отсутствии) нет смысла.
    """
    if today is None:
        from app.utils import msk_now
        today = msk_now().date()
    horizon = today.year + 1
    dates = [d for d in dates if d.year <= horizon]
    if not dates:
        return {}, set()
    wanted = {(d.year, d.month) for d in dates}
    failed_years: set[int] = set()
    for year, month in sorted(wanted):
        data, failed = await _month_data(year, month)
        if data is None and failed:
            failed_years.add(year)

    result: dict[str, str] = {}
    for day in dates:
        data, _ = await _month_data(day.year, day.month)
        if data is None:
            continue
        index = day.day - 1
        if 0 <= index < len(data) and data[index] == "1":
            result[day.isoformat()] = _label(day)
    return result, failed_years
