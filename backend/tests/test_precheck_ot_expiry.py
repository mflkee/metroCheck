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
