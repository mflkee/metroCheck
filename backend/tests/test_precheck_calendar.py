from datetime import date

import pytest

from app.services.precheck import calendar


class _Response:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _fake_client(responses: list[str | tuple[int, str] | Exception]):
    calls: list[tuple[int | None, int | None]] = []

    def factory(*args, **kwargs):
        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, params=None):
                params = params or {}
                calls.append((params.get("year"), params.get("month")))
                value = responses.pop(0)
                if isinstance(value, Exception):
                    raise value
                if isinstance(value, tuple):
                    status, text = value
                else:
                    status, text = 200, value
                return _Response(status, text)

        return _Client()

    return factory, calls


@pytest.fixture(autouse=True)
def _clear_cache():
    calendar._CACHE.clear()
    yield
    calendar._CACHE.clear()


async def test_unpublished_future_year_is_not_error(monkeypatch: pytest.MonkeyPatch) -> None:
    factory, _ = _fake_client([(404, "101")])
    monkeypatch.setattr(calendar.httpx, "AsyncClient", factory)

    nonworking, failed = await calendar.load_days([date(2028, 12, 25)], today=date(2027, 12, 23))

    assert nonworking == {}
    assert failed == set()


async def test_far_future_year_is_not_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    factory, calls = _fake_client([])
    monkeypatch.setattr(calendar.httpx, "AsyncClient", factory)

    nonworking, failed = await calendar.load_days([date(2028, 12, 25)], today=date(2026, 12, 23))

    assert nonworking == {}
    assert failed == set()
    assert calls == []


async def test_next_year_is_still_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    factory, calls = _fake_client(["1" + "0" * 30])
    monkeypatch.setattr(calendar.httpx, "AsyncClient", factory)

    nonworking, failed = await calendar.load_days(
        [date(2027, 12, 1), date(2028, 12, 1)], today=date(2026, 12, 23))

    assert failed == set()
    assert calls == [(2027, 12)]
    assert "2027-12-01" in nonworking


async def test_network_error_marks_year_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    factory, _ = _fake_client([RuntimeError("network down")])
    monkeypatch.setattr(calendar.httpx, "AsyncClient", factory)

    nonworking, failed = await calendar.load_days([date(2026, 12, 25)])

    assert nonworking == {}
    assert failed == {2026}


async def test_valid_calendar_finds_nonworking_day(monkeypatch: pytest.MonkeyPatch) -> None:
    factory, _ = _fake_client(["1" + "0" * 30])
    monkeypatch.setattr(calendar.httpx, "AsyncClient", factory)

    nonworking, failed = await calendar.load_days([date(2026, 12, 1), date(2026, 12, 2)])

    assert failed == set()
    assert "2026-12-01" in nonworking
    assert "2026-12-02" not in nonworking


async def test_failed_month_is_retried_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(calendar, "monotonic", lambda: clock[0])
    factory, calls = _fake_client([RuntimeError("network down"), "0" * 31])
    monkeypatch.setattr(calendar.httpx, "AsyncClient", factory)
    day = date(2026, 12, 15)

    _, failed = await calendar.load_days([day])
    assert failed == {2026}
    assert len(calls) == 1

    clock[0] += 60
    _, failed = await calendar.load_days([day])
    assert failed == {2026}
    assert len(calls) == 1

    clock[0] += calendar._FAIL_TTL + 1
    _, failed = await calendar.load_days([day])
    assert failed == set()
    assert len(calls) == 2
