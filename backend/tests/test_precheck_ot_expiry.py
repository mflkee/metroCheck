from app.services.precheck import rules


def _card(ot: str, valid_to: str) -> dict:
    return {
        "ot": ot,
        "title": "Термопреобразователи сопротивления",
        "notation": "Метран-250",
        "valid_to": valid_to,
        "updated_at": "2026-12-01T00:00:00",
        "mpi": [],
        "meth": [],
        "mods": [],
        "aliases": [],
    }


def _issues(year_built: str) -> list[rules.Issue]:
    types = {"21969-06": _card("21969-06", "2011-11-01")}
    ctx = rules.Context(
        types=types,
        online=True,
        ot_expired="error",
        today="2026-12-01",
        successors=rules.build_successors(types),
    )
    row = {
        "row": 1,
        "ot": "21969-06",
        "year_built": year_built,
        "vrf_date": "2026-11-15",
    }
    return rules.rule_ot(row, ctx)


def test_expired_type_manufactured_before_is_not_flagged() -> None:
    issues = _issues("2010")
    assert not any(issue.rule == "ОТ не действует" for issue in issues)
    assert any("изготовлено" in issue.message for issue in issues)


def test_expired_type_without_manufacture_year_is_warning() -> None:
    issues = _issues("")
    expired = [issue for issue in issues if issue.rule == "ОТ не действует"]
    assert expired and expired[0].level == rules.WARNING


def test_expired_type_with_ambiguous_year_is_warning() -> None:
    issues = _issues("2011")
    expired = [issue for issue in issues if issue.rule == "ОТ не действует"]
    assert expired and expired[0].level == rules.WARNING


def test_expired_type_manufactured_after_is_error() -> None:
    issues = _issues("2012")
    expired = [issue for issue in issues if issue.rule == "ОТ не действует"]
    assert expired and expired[0].level == rules.ERROR


def test_holiday_warning_for_verification_date() -> None:
    ctx = rules.Context(nonworking_days={"2026-01-01": "праздничный/нерабочий день"})
    row = {"row": 1, "vrf_date": "2026-01-01", "valid_date": "2027-01-01"}
    issues = rules.rule_holiday(row, ctx)
    assert any(issue.rule == "выходной/праздник" and issue.column == "Дата поверки"
               for issue in issues)


def test_no_holiday_warning_for_working_day() -> None:
    ctx = rules.Context(nonworking_days={})
    row = {"row": 1, "vrf_date": "2026-01-02", "valid_date": "2027-01-02"}
    assert not rules.rule_holiday(row, ctx)


def test_means_presence_is_visible_without_gso() -> None:
    ctx = rules.Context(types={})
    row = {"row": 1, "ot": "00000-00", "mis": "манометр", "etalons_gso": ""}
    issues = rules.rule_means(row, ctx)
    assert any("ГСО: нет" in issue.message for issue in issues)
    assert not any(issue.level == rules.WARNING for issue in issues)


def test_gas_type_without_gso_is_warning() -> None:
    ctx = rules.Context(types={"00000-00": {"title": "Газоанализаторы"}})
    row = {"row": 1, "ot": "00000-00", "mis": "манометр", "etalons_gso": ""}
    issues = rules.rule_means(row, ctx)
    assert any(issue.rule == "средства поверки"
               and issue.level == rules.WARNING
               and "ГСО" in issue.message
               for issue in issues)


def test_no_means_at_all_is_required_error() -> None:
    row = {
        "row": 1, "ot": "00000-00", "etalons": "", "mis": "", "etalons_gso": "",
        "owner": "x", "sign_cipher": "x", "doc_title": "x",
        "vrf_date": "2026-01-01", "vrf_type": "первичная",
        "mi_number": "1", "temperature": "20", "pressure": "100", "humidity": "50",
    }
    issues = rules.rule_required(row, rules.Context())
    assert any("эталоны, СИ или ГСО" in issue.message for issue in issues)
