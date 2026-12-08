"""Тесты сопоставления протоколов с АРШИН в отчёте."""

from datetime import date
from types import SimpleNamespace

from app.services.report_service import ReportService


def make_proto(
    proto_id: int,
    number: str,
    serial: str,
    *,
    verification_date: date | None = None,
    mit_number: str | None = None,
    owner: str = "ООО ИНК",
    device_name: str = "Датчики-газоанализаторы стационарные",
    verifier: str = "Чупин А.А.",
    file_id: int | None = None,
    file_name: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=proto_id,
        protocol_number=number,
        serial_number=serial,
        verification_date=verification_date,
        mit_number=mit_number,
        owner=owner,
        device_name=device_name,
        device_type=None,
        verifier=verifier,
        verification_method=None,
        manufacture_year=None,
        temperature=None,
        humidity=None,
        pressure=None,
        model_used="regex",
        protocol_file=SimpleNamespace(
            id=file_id or proto_id,
            file_name=file_name or f"{number}.pdf",
        ),
    )


def make_calibration(
    *,
    vri_id: str,
    mit_number: str,
    mi_number: str,
    verification_date: date,
    valid_date: date | None = None,
    verifier: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        vri_id=vri_id,
        mit_number=mit_number,
        mit_title="Термопреобразователи",
        mit_notation="ТП",
        mi_modification="ТП-2088",
        mi_number=mi_number,
        verification_date=verification_date,
        valid_date=valid_date or verification_date,
        result_docnum="С-ЕЖБ/23-04-2026/1",
        verifier=verifier,
        conditions=None,
    )


def test_dedupe_prefers_protocol_that_matches_arshin():
    """Дубль с чужим содержимым не должен подменять правильный протокол."""
    svc = ReportService(None)
    bad = make_proto(1, "02/833/26", "ER210171448", file_id=1)
    good = make_proto(2, "02/833/26", "ER210205234", file_id=2)

    def find_cal_list(proto):
        return [object()] if proto.serial_number == "ER210205234" else []

    deduped, duplicates = svc._dedupe_protocols([bad, good], find_cal_list)

    assert deduped == [good]
    assert duplicates["02/833/26"] == [bad, good]


def test_dedupe_prefers_latest_when_both_match():
    """Если оба дубля сходятся с АРШИН, оставляем более поздний файл."""
    svc = ReportService(None)
    old = make_proto(1, "02/1169/26", "ER210171448", file_id=1)
    new = make_proto(2, "02/1169/26", "ER210171448", file_id=2)

    deduped, _ = svc._dedupe_protocols([old, new], lambda _p: [object()])

    assert deduped == [new]


def test_dedupe_prefers_file_whose_name_matches_serial():
    """Перепутанный файл (номер в имени ≠ номер в протоколе) проигрывает даже если загружен позже."""
    svc = ReportService(None)
    good = make_proto(
        2, "02/833/26", "ER210205234", file_id=2,
        file_name="2026.02.16 - ER210205234 (МПИ 3).pdf",
    )
    wrong = make_proto(
        3, "02/833/26", "ER210171448", file_id=3,
        file_name="2026.02.16 - ER210205234 (МПИ 3).pdf",
    )

    deduped, _ = svc._dedupe_protocols([good, wrong], lambda _p: [object()])

    assert deduped == [good]


def test_dedupe_keeps_protocols_without_number():
    svc = ReportService(None)
    first = make_proto(1, "", "A1")
    second = make_proto(2, "", "A2")

    deduped, duplicates = svc._dedupe_protocols([first, second])

    assert deduped == [first, second]
    assert duplicates == {}


def test_serials_equivalent_handles_rounded_long_number():
    """18-значный номер, обрезанный до 15 значащих цифр, — тот же номер."""
    assert ReportService._serials_equivalent(
        "48773181144257800", "48773181144257828"
    )


def test_serials_equivalent_does_not_match_different_numbers():
    assert not ReportService._serials_equivalent(
        "48773181144257", "48773181144258"
    )


def test_serials_equivalent_does_not_match_same_prefix_real_numbers():
    """Два реальных номера с одинаковым началом, но разными последними цифрами."""
    assert not ReportService._serials_equivalent(
        "48773181144257801", "48773181144257828"
    )
    assert not ReportService._serials_equivalent(
        "1234567890123456", "1234567890123457"
    )


def test_serials_equivalent_requires_same_length():
    assert not ReportService._serials_equivalent(
        "48773181144257800", "487731811442578280"
    )


def test_combine_name_type_does_not_duplicate_type():
    assert (
        ReportService._combine_name_type("ТП типа: ТХА", "ТХА")
        == "ТП типа: ТХА"
    )


def test_comparison_hides_duplicate_and_matches_rounded_serial():
    """В отчёте остаётся одна строка на номер протокола, и она зелёная."""
    from openpyxl import Workbook

    svc = ReportService(None)
    cal = make_calibration(
        vri_id="1-506275260",
        mit_number="28354-10",
        mi_number="487731811442 57828",
        verification_date=date(2026, 1, 23),
    )
    rounded = make_proto(
        1,
        "01/432/26",
        "48773181144257800",
        verification_date=date(2026, 1, 23),
        mit_number="28354-10",
        file_id=1,
        file_name="2026.01.23 № 48773181144257800 (МПИ-2).pdf",
    )
    exact = make_proto(
        2,
        "01/432/26",
        "487731811442 57828",
        verification_date=date(2026, 1, 23),
        mit_number="28354-10",
        file_id=2,
        file_name="2026.01.23 № 487731811442 57828 (МПИ-2).pdf",
    )

    wb = Workbook()
    ws = wb.active
    svc._fill_comparison_sheet(ws, [cal], [rounded, exact], use_lk=False)

    rows = list(ws.iter_rows(min_row=3, max_row=3, values_only=True))
    assert len(rows) == 1
    status, comment = rows[0][0], rows[0][1]
    assert status == "✓"
    assert "НЕТ В АРШИН" not in (comment or "")
    # 15-я колонка (use_lk=False, 1-based) — «Зав№ из протокола»
    assert rows[0][14] == "487731811442 57828"


def test_comparison_matches_tp_form_by_serial_only():
    """Протокол на ТП без №ОТ сопоставляется по заводскому номеру."""
    from openpyxl import Workbook

    svc = ReportService(None)
    cal = make_calibration(
        vri_id="1-522283303",
        mit_number="61084-15",
        mi_number="6686",
        verification_date=date(2026, 4, 23),
    )
    proto = make_proto(
        1,
        "04/2067/26",
        "6686",
        verification_date=date(2026, 4, 23),
        device_name="ТП типа: ТХА",
        verifier="Большаков С.Н.",
        file_name="2026.04.23 - 6686 (МПИ-4).pdf",
    )

    wb = Workbook()
    ws = wb.active
    svc._fill_comparison_sheet(ws, [cal], [proto], use_lk=False)

    row = list(ws.iter_rows(min_row=3, max_row=3, values_only=True))[0]
    assert row[0] == "✓"
    assert "НЕТ В АРШИН" not in (row[1] or "")
    assert row[8] == "6686"
