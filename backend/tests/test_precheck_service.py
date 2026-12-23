"""Проверка пачки: полный набор правил и автоматическая догрузка справочника."""

import pytest

from app.services.precheck import service
from app.services.precheck.rules import ERROR


class _Session:
    def __init__(self) -> None:
        self.run = None

    def add(self, obj) -> None:
        self.run = obj

    async def commit(self) -> None:
        return None

    async def refresh(self, obj) -> None:
        obj.id = 42


@pytest.mark.asyncio
async def test_run_precheck_always_uses_full_rules_and_loads_reference(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    calls: dict = {}
    row = {
        "row": 2,
        "ot": "32854-13",
        "mi_number": "TEST-1",
        "vrf_date": "2026-12-01",
        "valid_date": "2031-11-30",
        "vrf_type": "периодическая",
        "owner": "ООО Тест",
        "sign_cipher": "ЕЖБ",
        "doc_title": "МП-02-2023-20",
        "verifier": "Иванов И.И.",
        "etalons": "Эталон",
        "temperature": "",
        "pressure": "",
        "humidity": "",
    }
    card = {
        "ot": "32854-13",
        "title": "Датчики давления",
        "notation": "Метран-150",
        "valid_to": "2030-01-01",
        "mpi": [],
        "meth": [],
        "mods": [],
        "aliases": [],
    }

    monkeypatch.setattr(service.loader, "read_batch", lambda name, data: ([row], "Excel"))
    monkeypatch.setattr(service.loader, "read_input_conditions", lambda data: {})
    monkeypatch.setattr(service.settings, "PRECHECK_REPORTS_DIR", str(tmp_path))

    async def fake_ensure_types(session, ots, limit, ttl_days):
        calls["ensure_types"] = {"ots": ots, "limit": limit, "ttl_days": ttl_days}
        return (
            {"32854-13": card},
            {
                "missing": 0,
                "error_ots": [],
                "not_found_ots": [],
                "skipped_missing": [],
                "refreshed": 0,
            },
        )

    async def fake_load_days(dates, today=None):
        calls["calendar_dates"] = [d.isoformat() for d in dates]
        return {}, set()

    async def empty(*args, **kwargs):
        return {}

    async def fake_history(*args, **kwargs):
        return {}, {}

    async def empty_family(*args, **kwargs):
        return {}

    monkeypatch.setattr(service, "ensure_types", fake_ensure_types)
    monkeypatch.setattr(service, "load_family", empty_family)
    monkeypatch.setattr(service, "discover_family", empty_family)
    monkeypatch.setattr(service.production_calendar, "load_days", fake_load_days)
    monkeypatch.setattr(service, "_load_history", fake_history)
    monkeypatch.setattr(service, "_load_lk_published", empty)
    monkeypatch.setattr(service, "_load_existing_records", empty)
    monkeypatch.setattr(service, "_load_arshin_records", empty)

    session = _Session()
    result = await service.run_precheck(session, [("пачка.xlsx", b"data")], user="user@mkair.ru")

    assert calls["ensure_types"]["ots"] == ["32854-13"]
    assert "2026-12-01" in calls["calendar_dates"]
    assert session.run.profile == "full"
    assert result["run_id"] == 42
    assert "profile" not in result
    assert result["calendar"]["checked"] is True

    missing_env = {
        issue["column"]
        for issue in result["issues"]
        if issue["rule"] == "обязательное поле" and issue["level"] == ERROR
    }
    assert {"Температура", "Давление", "Влажность"} <= missing_env
    assert len(list(tmp_path.glob("*.xlsx"))) == 1
