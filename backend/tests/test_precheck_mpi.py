"""МПИ и применимость условий по дате изготовления прибора."""

from app.services.precheck.rules import ERROR, Context, rule_mpi
from app.services.precheck.common import mpi_valid_until


def _ctx() -> Context:
    return Context(
        types={
            "32854-13": {
                "title": "Датчики давления",
                "valid_to": "2028-11-19",
                "mpi": [
                    {
                        "months": 60,
                        "parameter": "Для датчиков изготовленных до 24 января 2023 г.",
                        "valid_from": "2013-01-07",
                        "valid_to": None,
                    },
                    {
                        "months": 72,
                        "parameter": (
                            "Для датчиков изготовленных с 24 января 2023 г.: "
                            "для датчиков с Pmax от 1600 до 68947 кПа"
                        ),
                        "valid_from": "2023-01-24",
                        "valid_to": None,
                    },
                ],
            },
        },
        mpi_mode="strict",
    )


def _row(year_built: str, valid_date: str) -> dict:
    return {
        "row": 2,
        "ot": "32854-13",
        "vrf_date": "2026-01-01",
        "valid_date": valid_date,
        "year_built": year_built,
    }


def test_strict_mpi_uses_old_interval_for_old_device():
    old_valid = mpi_valid_until("2026-01-01", 60)
    issues = rule_mpi(_row("2022", old_valid), _ctx())
    assert not any(issue.level == ERROR for issue in issues)
    assert any("60 мес" in issue.message for issue in issues)


def test_strict_mpi_rejects_new_interval_for_old_device():
    new_valid = mpi_valid_until("2026-01-01", 72)
    issues = rule_mpi(_row("2022", new_valid), _ctx())
    errors = [issue for issue in issues if issue.level == ERROR]
    assert errors
    assert "60 мес" in errors[0].message


def test_strict_mpi_accepts_new_interval_for_new_device():
    new_valid = mpi_valid_until("2026-01-01", 72)
    issues = rule_mpi(_row("2024", new_valid), _ctx())
    assert not any(issue.level == ERROR for issue in issues)
    assert any("72 мес" in issue.message for issue in issues)


def test_strict_mpi_keeps_both_variants_in_boundary_year():
    old_valid = mpi_valid_until("2026-01-01", 60)
    new_valid = mpi_valid_until("2026-01-01", 72)
    for valid in (old_valid, new_valid):
        issues = rule_mpi(_row("2023", valid), _ctx())
        assert not any(issue.level == ERROR for issue in issues)
