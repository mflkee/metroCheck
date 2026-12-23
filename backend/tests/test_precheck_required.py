"""Обязательные поля пачки: поверитель и чтение его колонки."""

from io import BytesIO

from openpyxl import Workbook

from app.services.precheck import loader, rules


def make_row(**overrides) -> dict:
    row = {
        "row": 1,
        "ot": "61055-15",
        "vrf_date": "2026-12-01",
        "vrf_type": "периодическая",
        "owner": "ООО ИНК",
        "sign_cipher": "ЕЖБ",
        "doc_title": "МП 116-221-2014",
        "mi_number": "ER210205234",
        "etalons": "Эталон 1",
        "mis": "",
        "etalons_gso": "",
        "temperature": "20",
        "pressure": "100",
        "humidity": "50",
        "verifier": "Чупин А.А.",
    }
    row.update(overrides)
    return row


def test_missing_verifier_is_required_error():
    issues = rules.rule_required(make_row(verifier=""), rules.Context())
    assert any(
        issue.rule == "обязательное поле"
        and issue.column == "Поверитель"
        and issue.level == rules.ERROR
        for issue in issues
    )


def test_present_verifier_is_not_flagged():
    issues = rules.rule_required(make_row(), rules.Context())
    assert not any(issue.column == "Поверитель" for issue in issues)


def test_all_rules_are_enabled_without_profiles():
    assert rules.rule_required in rules.RULES
    assert rules.rule_conditions in rules.RULES
    assert rules.rule_dates in rules.RULES
    assert not hasattr(rules, "PROFILES")


def test_default_run_checks_environment_parameters():
    row = make_row(temperature="", pressure="", humidity="")
    issues = rules.run([row], rules.Context())
    missing = {
        issue.column
        for issue in issues
        if issue.rule == "обязательное поле" and issue.level == rules.ERROR
    }
    assert {"Температура", "Давление", "Влажность"} <= missing


def test_loader_maps_fio_poveritelya_header():
    wb = Workbook()
    ws = wb.active
    ws.append([
        "Обозначение СИ", "Заводской номер", "Дата поверки", "Вид поверки",
        "Владелец СИ", "Шифр клейма", "Методика поверки", "ФИО поверителя",
    ])
    ws.append([
        "61055-15", "ER210205234", "01.12.2026", "периодическая",
        "ООО ИНК", "ЕЖБ", "МП 116-221-2014", "Чупин А.А.",
    ])
    buf = BytesIO()
    wb.save(buf)

    records, _sheet = loader.read_xlsx(buf.getvalue())

    assert records[0]["verifier"] == "Чупин А.А."
