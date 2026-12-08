"""ReportService — генерация детализированных Excel отчетов с тремя источниками."""

import json
import math
import os
import re
from collections import defaultdict
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from app.utils import fmt_msk_now, format_verifier, msk_now, normalize_verifier
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.calibration_repository import CalibrationRepository
from app.repositories.check_result_repository import CheckResultRepository
from app.repositories.check_run_repository import CheckRunRepository
from app.repositories.protocol_data_repository import ProtocolDataRepository


class ReportService:
    """Service for generating comprehensive Excel reports with three data sources."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.cal_repo = CalibrationRepository(db)
        self.result_repo = CheckResultRepository(db)
        self.run_repo = CheckRunRepository(db)
        self.proto_repo = ProtocolDataRepository(db)
        self._period = ""

    # ------------------------------------------------------------------
    # Autosizing / presentation helpers
    # ------------------------------------------------------------------
    _DEFAULT_COL_WIDTH = 8.43
    _LINE_HEIGHT = 14.5          # px per wrapped line (≈11pt)
    _ROW_PADDING = 4.0
    _MAX_ROW_HEIGHT = 409.0      # Excel hard limit for a row

    @staticmethod
    def _to_number(val: Any) -> Any:
        """Return a numeric value when possible, otherwise the original value."""
        if val is None or val == "":
            return ""
        try:
            return float(val)
        except (TypeError, ValueError):
            return val

    def _col_width(self, ws, col_idx: int) -> float:
        dim = ws.column_dimensions.get(get_column_letter(col_idx))
        if dim is not None and dim.width:
            return float(dim.width)
        default = ws.sheet_format.defaultColWidth
        return float(default) if default else self._DEFAULT_COL_WIDTH

    def _fit_row_heights(self, ws, first_row: int = 1, last_row: int | None = None) -> None:
        """Size rows so wrapped text is fully visible.

        Excel never auto-fits rows that carry an explicit height and never
        auto-fits merged cells, so we estimate the number of wrapped lines each
        row needs (counting merged spans as their combined width) and grow the
        row height accordingly.
        """
        last_row = last_row or ws.max_row
        if last_row < first_row:
            return
        max_col = ws.max_column or 1

        merged_width: dict[tuple[int, int], float] = {}
        merged_skip: set[tuple[int, int]] = set()
        for rng in list(ws.merged_cells.ranges):
            width = sum(self._col_width(ws, c) for c in range(rng.min_col, rng.max_col + 1))
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    if (r, c) == (rng.min_row, rng.min_col):
                        merged_width[(r, c)] = width
                    else:
                        merged_skip.add((r, c))

        for row in range(first_row, last_row + 1):
            lines_needed = 1
            has_wrapped = False
            for col in range(1, max_col + 1):
                if (row, col) in merged_skip:
                    continue
                cell = ws.cell(row=row, column=col)
                value = cell.value
                if value is None:
                    continue
                align = cell.alignment
                if not (align and align.wrap_text):
                    continue
                has_wrapped = True
                width = merged_width.get((row, col), self._col_width(ws, col))
                chars = max(width - 1.0, 1.0)
                cell_lines = 0
                for part in str(value).split("\n"):
                    cell_lines += max(1, math.ceil(len(part) / chars))
                lines_needed = max(lines_needed, cell_lines)
            if not has_wrapped:
                continue
            needed = min(
                self._MAX_ROW_HEIGHT,
                lines_needed * self._LINE_HEIGHT + self._ROW_PADDING,
            )
            current = ws.row_dimensions[row].height or 0
            if needed > current:
                ws.row_dimensions[row].height = needed

    def _setup_print(self, ws, *, landscape: bool = True, title_rows: str = "1:1") -> None:
        ws.page_setup.orientation = "landscape" if landscape else "portrait"
        ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        if title_rows:
            ws.print_title_rows = title_rows
        ws.print_options.horizontalCentered = True
        ws.page_margins.left = ws.page_margins.right = 0.4
        ws.page_margins.top = ws.page_margins.bottom = 0.5
        ws.oddFooter.center.text = "Стр. &P из &N"
        if self._period:
            ws.oddHeader.right.text = self._period
            ws.oddHeader.right.size = 9

    def _finalize_sheet(
        self,
        ws,
        *,
        tab_color: str | None = None,
        freeze: str | None = None,
        landscape: bool = True,
        title_rows: str = "1:1",
        show_gridlines: bool = True,
    ) -> None:
        """Apply print setup, freeze panes and auto row heights to a sheet."""
        if tab_color:
            ws.sheet_properties.tabColor = tab_color
        if freeze:
            ws.freeze_panes = freeze
        ws.sheet_view.showGridLines = show_gridlines
        self._fit_row_heights(ws, 1, ws.max_row)
        self._setup_print(ws, landscape=landscape, title_rows=title_rows)

    @staticmethod
    def _combine_name_type(name: str, type_: str) -> str:
        if not type_:
            return name or ""
        if not name:
            return type_
        if type_.startswith(name):
            return type_
        # Тип уже входит в название («ТП типа: ТХА» + «ТХА») — не дублируем.
        if type_.lower() in name.lower():
            return name
        return f"{name} {type_}"

    @staticmethod
    def _normalize_text(text: str) -> str:
        """Normalize text for comparison: lowercase, remove extra spaces."""
        if not text:
            return ""
        text = text.lower().strip()
        text = text.rstrip(".,;:")
        return text

    @staticmethod
    def _normalize_serial(serial: str) -> str:
        """Normalize serial number for comparison (handle homoglyphs, garbage)."""
        if not serial:
            return ""
        replacements = {
            "А": "A", "В": "B", "С": "C", "Е": "E",
            "Н": "H", "К": "K", "М": "M", "О": "O",
            "Р": "P", "Т": "T", "Х": "X",
            "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
        }
        normalized = serial
        for old, new in replacements.items():
            normalized = normalized.replace(old, new)
        normalized = re.sub(r'[^A-Za-z0-9]', '', normalized)
        normalized = normalized.lstrip('0')
        return normalized.upper().strip()

    @staticmethod
    def _normalize_mit_number(mit_number: str) -> str:
        """Normalize MIT type number (ОТ) for comparison: keep digits, letters, dash."""
        if not mit_number:
            return ""
        return re.sub(r"[^A-Za-z0-9-]", "", mit_number).strip().upper()

    @staticmethod
    def _extract_range_from_text(text: str) -> str:
        """Extract measurement range from protocol text."""
        if not text:
            return ""
        match = re.search(
            r'Диапазон\s+измерений.{0,300}?от\s+([\d.,]+)\s+до\s+([\d.,]+)\s+([^\n]{1,30})',
            text, re.IGNORECASE | re.DOTALL
        )
        if match:
            return f"({match.group(1)}-{match.group(2)}) {match.group(3).strip()}"
        match = re.search(
            r'от\s+([\d.,]+)\s+до\s+([\d.,]+)\s+([^\n]{1,30})',
            text, re.IGNORECASE
        )
        if match:
            return f"({match.group(1)}-{match.group(2)}) {match.group(3).strip()}"
        return ""

    async def generate_interim_report(self, year: int, month: int, output_dir: str = "/reports", job_id: int | None = None, use_lk: bool = True) -> dict[str, Any]:
        """Generate interim Excel report with full comparison layout."""
        self._period = f"Период: {month:02d}.{year}"
        calibrations = await self.cal_repo.get_by_month(year, month)
        protocols = await self.proto_repo.get_by_month(year, month)

        wb = Workbook()
        ws_summary = wb.active
        ws_summary.title = "0. Сводка"
        summary_stats = self._fill_summary_sheet(ws_summary, calibrations, protocols, year, month, use_lk=use_lk)

        ws_public = wb.create_sheet("1. ARSHIN Public API")
        self._fill_public_sheet(ws_public, calibrations)

        if use_lk:
            ws_lk = wb.create_sheet("2. ARSHIN LK")
            self._fill_lk_sheet(ws_lk, calibrations)

        ws_proto = wb.create_sheet("3. Протоколы")
        self._fill_protocol_sheet(ws_proto, protocols)

        ws_compare = wb.create_sheet("4. Сравнение")
        self._fill_comparison_sheet(ws_compare, calibrations, protocols, use_lk=use_lk)

        os.makedirs(output_dir, exist_ok=True)
        filename = (
            f"Проверка протоколов {year}-{month:02d} от "
            f"{msk_now().strftime('%d.%m.%Y %H-%M-%S')} (МСК).xlsx"
        )
        file_path = os.path.join(output_dir, filename)
        wb.save(file_path)

        return {
            "file_path": file_path,
            "filename": filename,
            "year": year,
            "month": month,
            "total_calibrations": len(calibrations),
            "total_protocols": len(protocols),
            "error_count": summary_stats.get("error_count", 0),
            "warning_count": summary_stats.get("warning_count", 0),
            "missing_protocols": summary_stats.get("missing_protocols", 0),
            "is_interim": True,
            "use_lk": use_lk,
        }

    def _fill_summary_sheet(
        self,
        ws,
        calibrations: list,
        protocols: list,
        year: int,
        month: int,
        use_lk: bool = True,
    ) -> None:
        """Fill summary dashboard sheet with KPIs, charts, per-owner breakdown, performed checks and duplicates."""
        from collections import defaultdict

        def norm_owner(val: str | None) -> str:
            if not val:
                return "Владелец не определён"
            owner = str(val).strip()
            # Strip INN/KPP and trailing digits/spaces
            import re as _re
            owner = _re.split(r"\s*[Ии][Нн][Нн]\s*/?\s*[Кк][Пп][Пп]?", owner)[0].strip()
            owner = _re.split(r"\s*[Ии][Нн][Нн]", owner)[0].strip()
            owner = _re.sub(r"\s+\d[\d\s]*$", "", owner).strip()
            return owner or "Владелец не определён"

        def write_cell(r: int, c: int, value, *, fill=None, font=None, alignment=None, border=True):
            cell = ws.cell(row=r, column=c, value=value)
            if border:
                cell.border = thin_border
            if fill:
                cell.fill = fill
            if font:
                cell.font = font
            cell.alignment = alignment or Alignment(horizontal="left", vertical="center", wrap_text=False)
            return cell

        def set_col_widths(widths: dict[int, int]):
            for col, width in widths.items():
                ws.column_dimensions[get_column_letter(col)].width = width

        # Colors
        header_fill = PatternFill(start_color="5B9BD5", end_color="5B9BD5", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF", size=10)
        section_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        section_font = Font(bold=True, color="FFFFFF", size=12)
        good_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
        good_font = Font(color="006100", bold=True)
        warn_fill = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")
        warn_font = Font(color="9C5700", bold=True)
        bad_fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
        bad_font = Font(color="9C0006", bold=True)
        kpi_label_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        kpi_label_font = Font(color="305496", bold=True, size=9)
        kpi_value_font = Font(color="305496", bold=True, size=16)
        thin_border = Border(
            left=Side(style="thin"), right=Side(style="thin"),
            top=Side(style="thin"), bottom=Side(style="thin"),
        )

        # Build calibrations lookup by (serial, mit_number) pair (original + normalized serial)
        cal_by_pair: dict[tuple[str, str], list] = defaultdict(list)
        cal_by_serial: dict[str, list] = defaultdict(list)
        cal_by_norm_serial: dict[str, list] = defaultdict(list)
        for c in calibrations:
            if c.mi_number:
                serial = c.mi_number.strip()
                mit = (c.mit_number or "").strip()
                cal_by_serial[serial].append(c)
                norm = self._normalize_serial(serial)
                if norm:
                    cal_by_norm_serial[norm].append(c)
                    if mit:
                        cal_by_pair[(norm, mit)].append(c)

        def _find_cal_list(proto) -> list:
            """Find matching calibrations for a protocol by serial+mit_number, falling back to serial only."""
            serial = (proto.serial_number or "").strip()
            mit = (proto.mit_number or "").strip()
            norm_serial = self._normalize_serial(serial)
            if norm_serial and mit:
                pair_list = cal_by_pair.get((norm_serial, mit), [])
                if pair_list:
                    return pair_list
            # Fallback to serial-only match
            cal_list = cal_by_serial.get(serial, [])
            if not cal_list and norm_serial:
                cal_list = cal_by_norm_serial.get(norm_serial, [])
            if not cal_list and norm_serial:
                for norm_cal_serial, items in cal_by_norm_serial.items():
                    if self._serials_equivalent(norm_serial, norm_cal_serial):
                        cal_list = items
                        break
            return cal_list

        # Match protocols to calibrations, tracking which calibrations are consumed.
        # Дубли одного номера протокола сравниваем один раз — выбираем лучшую запись.
        protocols_for_match, _ = self._dedupe_protocols(protocols, _find_cal_list)
        consumed_cal_ids: set[str] = set()
        matched_protocols: list = []
        extra_protocols: list = []
        for proto in protocols_for_match:
            serial = (proto.serial_number or "").strip()
            norm_serial = self._normalize_serial(serial)
            cal_list = _find_cal_list(proto)
            if cal_list:
                matched_protocols.append((proto, cal_list))
                for c in cal_list:
                    if c.vri_id:
                        consumed_cal_ids.add(c.vri_id)
            else:
                extra_protocols.append(proto)

        # missing_cals = calibrations whose VRI ID was NOT consumed by any protocol match
        missing_cals = [c for c in calibrations if c.mi_number and c.vri_id and c.vri_id not in consumed_cal_ids]

        # Errors/warnings per matched pair
        error_count = 0
        warning_count = 0
        per_owner: dict[str, dict[str, int]] = defaultdict(lambda: {
            "protocols": 0, "matched": 0, "missing": 0, "extra": 0,
            "errors": 0, "warnings": 0,
        })

        for proto, cal_list in matched_protocols:
            owner = norm_owner(proto.owner)
            serial = (proto.serial_number or "").strip()
            per_owner[owner]["protocols"] += 1
            per_owner[owner]["matched"] += 1

            date_status = "no_arshin"
            best_cal = None
            if proto.verification_date:
                proto_date = proto.verification_date
                # Exact match required
                exact = [c for c in cal_list if c.verification_date == proto_date]
                if exact:
                    date_status = "green"
                    best_cal = exact[0]
                else:
                    date_status = "red"
                    best_cal = max(
                        [c for c in cal_list if c.verification_date],
                        key=lambda c: c.verification_date,
                        default=cal_list[0],
                    )
            else:
                date_status = "green"
                best_cal = cal_list[0]

            cal = best_cal
            pair_errors = 0
            pair_warnings = 0

            if date_status == "red":
                pair_errors += 1

            # Поверитель есть только в ЛК АРШИН — без ЛК его не сверяем
            # (иначе в сводке появляются ошибки, которых нет в сравнении).
            if use_lk and cal and cal.verifier and proto.verifier:
                norm_proto = normalize_verifier(proto.verifier)
                norm_cal = normalize_verifier(cal.verifier)
                if norm_proto != norm_cal:
                    pair_errors += 1

            # Check OT type (mit_number)
            if cal and cal.mit_number and proto.mit_number:
                if self._normalize_mit_number(cal.mit_number) != self._normalize_mit_number(proto.mit_number):
                    pair_errors += 1

            if use_lk:
                lk_conditions = {}
                if cal and cal.conditions:
                    try:
                        lk_conditions = json.loads(cal.conditions)
                    except json.JSONDecodeError:
                        pass

                # Exact match for conditions
                for field in ("temperature", "humidity", "pressure"):
                    proto_val = getattr(proto, field, None)
                    cal_val = lk_conditions.get(field)
                    if proto_val is not None and cal_val is not None:
                        try:
                            if float(proto_val) != float(cal_val):
                                pair_errors += 1
                        except (ValueError, TypeError):
                            pass

            # Check serial from filename vs protocol
            file_name_serial = ""
            if proto.protocol_file and proto.protocol_file.file_name:
                file_name_serial = self._extract_serial_from_filename(proto.protocol_file.file_name)
            if file_name_serial and serial and self._serials_differ(file_name_serial, serial):
                pair_warnings += 1

            if pair_errors:
                error_count += pair_errors
                per_owner[owner]["errors"] += pair_errors
            if pair_warnings:
                warning_count += pair_warnings
                per_owner[owner]["warnings"] += pair_warnings

        for proto in extra_protocols:
            owner = norm_owner(proto.owner)
            per_owner[owner]["protocols"] += 1
            per_owner[owner]["extra"] += 1

        for _cal in missing_cals:
            per_owner["Владелец не определён"]["missing"] += 1

        # Protocol number uniqueness (computed over all files, not the deduped list)
        proto_by_number: dict[str, list] = defaultdict(list)
        for proto in protocols:
            num = (proto.protocol_number or "").strip()
            if num:
                proto_by_number[num].append(proto)
        duplicate_numbers = {num: items for num, items in proto_by_number.items() if len(items) > 1}

        # Determine owner statuses
        sorted_owners = sorted(
            per_owner.items(),
            key=lambda x: (x[0] == "Владелец не определён", x[0]),
        )
        owner_statuses = {}
        status_groups = {"OK": 0, "Есть замечания": 0, "Требует внимания": 0}
        for owner, stats in sorted_owners:
            if stats["errors"] or stats["missing"]:
                status = "Требует внимания"
                status_groups["Требует внимания"] += 1
            elif stats["warnings"] or stats["extra"]:
                status = "Есть замечания"
                status_groups["Есть замечания"] += 1
            else:
                status = "OK"
                status_groups["OK"] += 1
            owner_statuses[owner] = status

        # --- Layout ---
        set_col_widths({1: 45, 2: 60, 3: 38, 4: 17, 5: 17, 6: 13, 7: 18, 8: 20})

        row = 1

        # Title
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(row, 1, f"Сводка проверки протоколов за {month:02d}.{year}",
                   fill=section_fill, font=section_font,
                   alignment=Alignment(horizontal="center", vertical="center"))
        ws.row_dimensions[row].height = 30
        row += 1

        # Generation stamp
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(row, 1,
                   f"Сформировано: {fmt_msk_now()}  ·  metroCheck",
                   font=Font(color="808080", size=9, italic=True),
                   alignment=Alignment(horizontal="right", vertical="center"))
        row += 1

        # KPI row
        kpi_items = [
            ("Всего поверок АРШИН", len(calibrations), "plain"),
            ("Всего протоколов", len(protocols), "plain"),
            ("Сопоставлено", len(matched_protocols), "good"),
            ("Нет протокола", len(missing_cals), "bad"),
            ("Нет в Аршине", len(extra_protocols), "warn"),
            ("Ошибки", error_count, "bad"),
            ("Предупреждения", warning_count, "warn"),
            ("Дублей номеров", len(duplicate_numbers), "bad"),
        ]
        for col_idx, (label, value, kind) in enumerate(kpi_items, 1):
            write_cell(row, col_idx, label, fill=kpi_label_fill, font=kpi_label_font,
                       alignment=Alignment(horizontal="center", vertical="center", wrap_text=False))
            ws.row_dimensions[row].height = 30
            value_fill = good_fill if kind == "good" else (warn_fill if kind == "warn" else (bad_fill if kind == "bad" else None))
            value_font = good_font if kind == "good" else (warn_font if kind == "warn" else (bad_font if kind == "bad" else Font(color="305496", bold=True, size=11)))
            write_cell(row + 1, col_idx, value, fill=value_fill, font=value_font,
                       alignment=Alignment(horizontal="center", vertical="center"))
            ws.row_dimensions[row + 1].height = 34.5
        row += 3

        # Section: Per owner breakdown
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(row, 1, "Разбивка по Заказчикам", fill=section_fill, font=section_font,
                   alignment=Alignment(horizontal="left", vertical="center"))
        ws.row_dimensions[row].height = 24
        row += 1

        owner_headers = ["Заказчик", "Протоколов", "Сопоставлено", "Нет протокола", "Нет в Аршине", "Ошибки", "Предупр.", "Статус"]
        for col_idx, h in enumerate(owner_headers, 1):
            write_cell(row, col_idx, h, fill=header_fill, font=header_font,
                       alignment=Alignment(horizontal="center", vertical="center"))
        ws.row_dimensions[row].height = 21.75
        row += 1

        for owner, stats in sorted_owners:
            write_cell(row, 1, owner, alignment=Alignment(horizontal="left", vertical="center", wrap_text=True))
            write_cell(row, 2, stats["protocols"], alignment=Alignment(horizontal="center", vertical="center"))
            write_cell(row, 3, stats["matched"], alignment=Alignment(horizontal="center", vertical="center"))
            write_cell(row, 4, stats["missing"], alignment=Alignment(horizontal="center", vertical="center"))
            write_cell(row, 5, stats["extra"], alignment=Alignment(horizontal="center", vertical="center"))
            write_cell(row, 6, stats["errors"], alignment=Alignment(horizontal="center", vertical="center"))
            write_cell(row, 7, stats["warnings"], alignment=Alignment(horizontal="center", vertical="center"))
            status = owner_statuses[owner]
            if status == "OK":
                write_cell(row, 8, status, fill=good_fill, font=good_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
            elif status == "Есть замечания":
                write_cell(row, 8, "Замечания", fill=warn_fill, font=warn_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
            else:
                write_cell(row, 8, "Внимание", fill=bad_fill, font=bad_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
            row += 1

        # Totals row
        total_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        total_font = Font(bold=True, color="305496")
        write_cell(row, 1, "Итого", fill=total_fill, font=total_font)
        for col_idx, key in enumerate(
            ("protocols", "matched", "missing", "extra", "errors", "warnings"), start=2
        ):
            write_cell(row, col_idx, sum(s[key] for s in per_owner.values()),
                       fill=total_fill, font=total_font,
                       alignment=Alignment(horizontal="center", vertical="center"))
        write_cell(row, 8, "", fill=total_fill)
        ws.row_dimensions[row].height = 15.75
        row += 1

        # Status counters
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(
            row, 1,
            "Заказчиков: "
            f"OK {status_groups['OK']} · "
            f"есть замечания {status_groups['Есть замечания']} · "
            f"требует внимания {status_groups['Требует внимания']}",
            font=Font(color="595959", size=9, italic=True),
            alignment=Alignment(horizontal="left", vertical="center"),
        )
        row += 2

        # Section: Performed checks
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(row, 1, "Выполненные проверки", fill=section_fill, font=section_font,
                   alignment=Alignment(horizontal="left", vertical="center"))
        ws.row_dimensions[row].height = 24
        row += 1

        check_headers = ["Проверка", "Описание"]
        for col_idx, h in enumerate(check_headers, 1):
            if col_idx == 1:
                write_cell(row, col_idx, h, fill=header_fill, font=header_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
            else:
                ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=8)
                write_cell(row, 2, h, fill=header_fill, font=header_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
        ws.row_dimensions[row].height = 21.75
        row += 1

        performed_checks = [
            ("Наличие протокола", "Поверка АРШИН ↔ файл протокола. Поиск по заводскому номеру."),
            ("Сопоставление с АРШИН", "Файл протокола ↔ запись АРШИН. Поиск по заводскому номеру."),
            ("Дата поверки", "Дата в протоколе ↔ verification_date в АРШИН. Точное совпадение."),
            ("ОТ (тип СИ)", "mit_number в АРШИН ↔ в протоколе. Точное совпадение."),
            ("Уникальность номера протокола", "Номера протоколов между собой. Не должно повторяться."),
            ("Соответствие номеров", "Заводской номер в имени файла ↔ в протоколе. Доп. предупреждение при расхождении."),
        ]
        if use_lk:
            performed_checks.insert(4, ("ФИО поверителя", "Поверитель в ЛК АРШИН ↔ в протоколе. Точное совпадение после нормализации."))
            performed_checks.insert(5, ("Условия окружающей среды", "t, φ, P в ЛК АРШИН ↔ в протоколе. Точное совпадение."))
        for check_name, desc in performed_checks:
            write_cell(row, 1, check_name)
            ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=8)
            write_cell(row, 2, desc, alignment=Alignment(horizontal="left", vertical="center", wrap_text=True))
            ws.row_dimensions[row].height = 15
            row += 1
        row += 1

        # Section: Legend
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(row, 1, "Расшифровка ошибок и предупреждений", fill=section_fill, font=section_font,
                   alignment=Alignment(horizontal="left", vertical="center"))
        ws.row_dimensions[row].height = 24
        row += 1

        legend_headers = ["Тип", "Описание"]
        for col_idx, h in enumerate(legend_headers, 1):
            if col_idx == 1:
                write_cell(row, col_idx, h, fill=header_fill, font=header_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
            else:
                ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=8)
                write_cell(row, 2, h, fill=header_fill, font=header_font,
                           alignment=Alignment(horizontal="center", vertical="center"))
        ws.row_dimensions[row].height = 21.75
        row += 1

        if use_lk:
            error_desc = "Дата поверки не совпадает с verification_date в АРШИН; обозначение типа (ОТ) различается; ФИО поверителя различается; условия окружающей среды не совпадают точно."
        else:
            error_desc = "Дата поверки не совпадает с verification_date в АРШИН; обозначение типа (ОТ) различается (без проверки данных ЛК)."
        warning_desc = "Заводской номер в имени файла отличается от номера в протоколе (доп. проверка)."
        legend_items = [
            ("Ошибка", error_desc),
            ("Предупреждение", warning_desc),
            ("Отсутствует протокол", "Запись есть в АРШИН, файл протокола не найден по заводскому номеру."),
            ("Лишний протокол", "Файл протокола есть, записи в АРШИН по заводскому номеру нет."),
        ]
        for label, desc in legend_items:
            if label == "Ошибка":
                write_cell(row, 1, label, fill=bad_fill, font=bad_font)
            elif label == "Предупреждение":
                write_cell(row, 1, label, fill=warn_fill, font=warn_font)
            else:
                write_cell(row, 1, label)
            ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=8)
            write_cell(row, 2, desc, alignment=Alignment(horizontal="left", vertical="center", wrap_text=True))
            ws.row_dimensions[row].height = 15
            row += 1
        row += 1

        # Section: Duplicates
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        write_cell(row, 1, "Дубли номеров протоколов", fill=section_fill, font=section_font,
                   alignment=Alignment(horizontal="left", vertical="center"))
        ws.row_dimensions[row].height = 24
        row += 1

        if duplicate_numbers:
            dup_headers = ["Номер протокола", "Количество файлов", "Список файлов"]
            for col_idx, h in enumerate(dup_headers, 1):
                if col_idx == 1:
                    write_cell(row, 1, h, fill=header_fill, font=header_font,
                               alignment=Alignment(horizontal="center", vertical="center"))
                elif col_idx == 2:
                    write_cell(row, 2, h, fill=header_fill, font=header_font,
                               alignment=Alignment(horizontal="center", vertical="center"))
                else:
                    ws.merge_cells(start_row=row, start_column=3, end_row=row, end_column=8)
                    write_cell(row, 3, h, fill=header_fill, font=header_font,
                               alignment=Alignment(horizontal="center", vertical="center"))
            ws.row_dimensions[row].height = 21.75
            row += 1
            for num, items in sorted(duplicate_numbers.items()):
                write_cell(row, 1, num)
                write_cell(row, 2, len(items), alignment=Alignment(horizontal="center", vertical="center"))
                file_list = ", ".join(
                    f"{p.protocol_file.relative_path if p.protocol_file else '—'}"
                    for p in items
                )
                ws.merge_cells(start_row=row, start_column=3, end_row=row, end_column=8)
                write_cell(row, 3, file_list, alignment=Alignment(horizontal="left", vertical="center", wrap_text=True))
                ws.row_dimensions[row].height = 15
                row += 1
        else:
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
            write_cell(row, 1, "Дубли не найдены", fill=good_fill, font=good_font,
                       alignment=Alignment(horizontal="left", vertical="center"))
            ws.row_dimensions[row].height = 15
            row += 1

        # Keep fixed widths from the manually tuned report
        ws.column_dimensions[get_column_letter(8)].width = max(ws.column_dimensions[get_column_letter(8)].width, 13)

        self._finalize_sheet(ws, tab_color="305496", landscape=False, title_rows="", show_gridlines=False)

        return {
            "error_count": error_count,
            "warning_count": warning_count,
            "missing_protocols": len(missing_cals),
            "total_calibrations": len(calibrations),
            "total_protocols": len(protocols),
        }

    def _fill_public_sheet(self, ws, calibrations) -> None:
        headers = ["№", "VRI ID", "№ОТ", "Наименование", "Обозначение", "Мод.", "Зав№",
                   "Дата", "Действует до", "№ док-та", "Результат"]
        self._write_headers(ws, headers, "4472C4")

        for idx, cal in enumerate(calibrations, 1):
            if cal.result:
                result_text = cal.result
            elif cal.applicability is True:
                result_text = "пригоден"
            elif cal.applicability is False:
                result_text = "непригоден"
            else:
                result_text = ""
            row = [idx, cal.vri_id, cal.mit_number, cal.mit_title, cal.mit_notation,
                   cal.mi_modification, cal.mi_number,
                   cal.verification_date or "",
                   cal.valid_date or "",
                   cal.result_docnum, result_text]
            self._write_data_row(ws, row, idx, "DDEBF7",
                                 number_formats={8: "DD.MM.YYYY", 9: "DD.MM.YYYY"})
        self._auto_fit_columns(ws)
        self._finalize_sheet(ws, tab_color="4472C4", freeze="A2")

    def _fill_lk_sheet(self, ws, calibrations) -> None:
        headers = ["№", "VRI ID", "Поверитель", "t, °C", "φ, %", "P, кПа"]
        self._write_headers(ws, headers, "70AD47")
        for idx, cal in enumerate(calibrations, 1):
            conditions = {}
            if cal.conditions:
                try:
                    conditions = json.loads(cal.conditions)
                except json.JSONDecodeError:
                    pass
            has_lk = bool(cal.verifier or cal.conditions)
            row = [idx, cal.vri_id,
                   format_verifier(cal.verifier) or ("Н/Д" if not has_lk else ""),
                   self._to_number(conditions.get("temperature", "")),
                   self._to_number(conditions.get("humidity", "")),
                   self._to_number(conditions.get("pressure", ""))]
            self._write_data_row(ws, row, idx, "E2EFDA",
                                 number_formats={4: "0.0", 5: "0.0", 6: "0.0"})
        self._auto_fit_columns(ws)
        self._finalize_sheet(ws, tab_color="70AD47", freeze="A2")

    def _fill_protocol_sheet(self, ws, protocols) -> None:
        headers = ["№", "№ протокола", "Наименование", "Зав№",
                   "№ОТ", "Методика", "Год", "Владелец", "Дата",
                   "Поверитель", "t, °C", "φ, %", "P, кПа", "Источник"]
        self._write_headers(ws, headers, "ED7D31")

        for idx, proto in enumerate(protocols, 1):
            full_name = self._combine_name_type(proto.device_name, proto.device_type)
            row = [idx, proto.protocol_number or "", full_name,
                   proto.serial_number or "",
                   proto.mit_number or "", proto.verification_method or "",
                   proto.manufacture_year or "", proto.owner or "",
                   proto.verification_date or "",
                   format_verifier(proto.verifier), self._to_number(proto.temperature),
                   self._to_number(proto.humidity), self._to_number(proto.pressure),
                   proto.model_used or "OCR"]
            self._write_data_row(ws, row, idx, "FCE4D6",
                                 number_formats={9: "DD.MM.YYYY", 11: "0.0", 12: "0.0", 13: "0.0"})
        self._auto_fit_columns(ws)
        self._finalize_sheet(ws, tab_color="ED7D31", freeze="A2")

    def _dedupe_protocols(self, protocols, find_cal_list=None) -> tuple[list, dict]:
        """Схлопнуть дубли одного номера протокола до одной записи.

        Один и тот же протокол может быть загружен несколькими файлами (в том
        числе с «округлённым» содержимым или чужим текстом внутри). Дубли
        нельзя сравнивать с АРШИН как самостоятельные протоколы: получаются
        ложные «НЕТ В АРШИН» и расхождения. Для отчёта оставляем запись,
        которая лучше сходится с АРШИН, затем самую заполненную, затем самую
        позднюю загруженную.
        """
        groups: dict[str, list] = defaultdict(list)
        order: list[str] = []
        for proto in protocols:
            number = (proto.protocol_number or "").strip()
            key = number or f"__noid_{getattr(proto, 'id', id(proto))}"
            if key not in groups:
                order.append(key)
            groups[key].append(proto)

        deduped: list = []
        duplicates: dict[str, list] = {}
        for key in order:
            items = groups[key]
            if key.startswith("__noid_"):
                deduped.extend(items)
                continue
            if len(items) > 1:
                duplicates[key] = items
            deduped.append(max(items, key=lambda p: self._protocol_quality(p, find_cal_list)))
        return deduped, duplicates

    def _protocol_quality(self, proto, find_cal_list=None) -> tuple:
        """Приоритет записи протокола при выборе из дублей номера."""
        matched = 0
        if find_cal_list is not None:
            try:
                matched = 1 if find_cal_list(proto) else 0
            except Exception:
                matched = 0
        # Заводской номер в протоколе должен совпадать с номером в имени файла:
        # так отсеивается перепутанный/чужой файл.
        filename_match = 0
        serial = (getattr(proto, "serial_number", "") or "").strip()
        file_name = getattr(getattr(proto, "protocol_file", None), "file_name", "") or ""
        if serial and file_name:
            file_serial = self._extract_serial_from_filename(file_name)
            if file_serial and not self._serials_differ(file_serial, serial):
                filename_match = 1
        filled = sum(
            1
            for field in (
                "serial_number",
                "mit_number",
                "verification_date",
                "owner",
                "device_name",
                "verifier",
            )
            if getattr(proto, field, None)
        )
        file_id = getattr(getattr(proto, "protocol_file", None), "id", 0) or 0
        return (matched, filename_match, filled, file_id, getattr(proto, "id", 0) or 0)

    def _fill_comparison_sheet(self, ws, calibrations, protocols, use_lk: bool = True) -> None:
        from collections import defaultdict
        # Build calibrations lookup by (serial, mit_number) pair and by serial
        cal_by_pair: dict[tuple[str, str], list] = defaultdict(list)
        cal_by_serial: dict[str, list] = defaultdict(list)
        cal_by_norm_serial: dict[str, list] = defaultdict(list)
        for c in calibrations:
            if c.mi_number:
                serial = c.mi_number.strip()
                mit = (c.mit_number or "").strip()
                cal_by_serial.setdefault(serial, []).append(c)
                norm = self._normalize_serial(serial)
                if norm:
                    cal_by_norm_serial.setdefault(norm, []).append(c)
                    if mit:
                        cal_by_pair[(norm, mit)].append(c)

        def _find_cal_list(proto) -> list:
            """Find matching calibrations by serial+mit_number, falling back to serial only."""
            serial = (proto.serial_number or "").strip()
            mit = (proto.mit_number or "").strip()
            norm_serial = self._normalize_serial(serial)
            if norm_serial and mit:
                pair_list = cal_by_pair.get((norm_serial, mit), [])
                if pair_list:
                    return pair_list
            cal_list = cal_by_serial.get(serial, [])
            if not cal_list and norm_serial:
                cal_list = cal_by_norm_serial.get(norm_serial, [])
            if not cal_list and norm_serial:
                for norm_cal_serial, items in cal_by_norm_serial.items():
                    if self._serials_equivalent(norm_serial, norm_cal_serial):
                        cal_list = items
                        break
            return cal_list

        # Track calibrations consumed during first pass (by VRI ID)
        consumed_cal_ids: set[str] = set()

        # Дубли номера протокола не проверяем повторно — оставляем лучшую запись.
        protocols, duplicate_numbers = self._dedupe_protocols(protocols, _find_cal_list)

        compare_headers = ["Статус", "Расхождения"]
        public_headers = ["№", "VRI ID", "№ОТ", "Наименование", "Обозначение", "Мод.", "Зав№",
                          "Дата", "Действует до", "№ док-та"]
        lk_headers = ["Поверитель", "t", "φ", "P"]
        proto_headers = ["№ протокола", "Наименование", "Зав№ из протокола",
                         "№ОТ", "Методика", "Год", "Владелец", "Дата",
                         "Поверитель", "t", "φ", "P", "Источник"]

        all_headers = compare_headers + public_headers + lk_headers + proto_headers if use_lk \
            else compare_headers + public_headers + proto_headers

        group_titles = [
            ("Сравнение", "5B9BD5", len(compare_headers)),
            ("Публичный АРШИН", "4472C4", len(public_headers)),
            ("Протокол", "ED7D31", len(proto_headers)),
        ]
        if use_lk:
            group_titles.insert(2, ("ЛК АРШИН", "70AD47", len(lk_headers)))

        col_start = 1
        for title, color, span in group_titles:
            col_end = col_start + span - 1
            if span > 1:
                ws.merge_cells(start_row=1, start_column=col_start, end_row=1, end_column=col_end)
            cell = ws.cell(row=1, column=col_start, value=title)
            cell.fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
            cell.font = Font(bold=True, color="FFFFFF", size=11)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                               top=Side(style='thin'), bottom=Side(style='thin'))
            col_start = col_end + 1
        ws.row_dimensions[1].height = 25

        compare_offset = 0
        public_offset = len(compare_headers)
        if use_lk:
            lk_offset = public_offset + len(public_headers)
            proto_offset = lk_offset + len(lk_headers)
        else:
            proto_offset = public_offset + len(public_headers)

        header_fills = {
            "5B9BD5": list(range(compare_offset, public_offset)),
            "4472C4": list(range(public_offset, proto_offset)),
            "ED7D31": list(range(proto_offset, proto_offset + len(proto_headers))),
        }
        if use_lk:
            header_fills["70AD47"] = list(range(lk_offset, proto_offset))

        for col_idx, header in enumerate(all_headers, 1):
            cell = ws.cell(row=2, column=col_idx, value=header)
            cell.font = Font(bold=True, color="FFFFFF", size=9)
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                               top=Side(style='thin'), bottom=Side(style='thin'))
            for color, cols in header_fills.items():
                if col_idx - 1 in cols:
                    cell.fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
                    break
        ws.row_dimensions[2].height = 30
        last_col = get_column_letter(len(all_headers))
        ws.auto_filter.ref = f"A2:{last_col}2"

        STATUS_COL = 1
        COMMENTS_COL = 2

        # 1-based columns rendered as real dates / numbers
        date_cols = {public_offset + 8, public_offset + 9, proto_offset + 8}
        num_cols = {proto_offset + 10, proto_offset + 11, proto_offset + 12}
        if use_lk:
            num_cols |= {lk_offset + 2, lk_offset + 3, lk_offset + 4}

        zebra_fill = PatternFill(start_color="F5F8FC", end_color="F5F8FC", fill_type="solid")
        error_fill = PatternFill(start_color="FDECEA", end_color="FDECEA", fill_type="solid")
        warn_fill_row = PatternFill(start_color="FFF8E1", end_color="FFF8E1", fill_type="solid")

        row_num = 3
        display_num = 1

        # FIRST PASS: iterate by protocols (all files in folder order), find matching calibration(s)
        for proto in protocols:
            serial = (proto.serial_number or "").strip()
            norm_serial = self._normalize_serial(serial)
            mit = (proto.mit_number or "").strip()
            cal_list = _find_cal_list(proto)
            if cal_list:
                for c in cal_list:
                    if c.vri_id:
                        consumed_cal_ids.add(c.vri_id)

            # Determine date status against ALL calibrations for this serial
            date_status = "no_arshin"
            best_cal = None
            if cal_list and proto.verification_date:
                proto_date = proto.verification_date
                # Exact match required
                exact_cals = [c for c in cal_list if c.verification_date == proto_date]
                if exact_cals:
                    date_status = "green"
                    best_cal = exact_cals[0]
                else:
                    date_status = "red"
                    best_cal = max(
                        [c for c in cal_list if c.verification_date],
                        key=lambda c: c.verification_date,
                        default=cal_list[0],
                    )
            elif cal_list:
                date_status = "green"
                best_cal = cal_list[0]
            else:
                date_status = "no_arshin"

            cal = best_cal
            lk_conditions = {}
            if cal and cal.conditions:
                try:
                    lk_conditions = json.loads(cal.conditions)
                except json.JSONDecodeError:
                    pass

            full_name = self._combine_name_type(proto.device_name, proto.device_type)

            file_name_serial = ""
            if proto.protocol_file and proto.protocol_file.file_name:
                file_name_serial = self._extract_serial_from_filename(proto.protocol_file.file_name)

            row_data = [
                "",
                "",
                display_num,
                cal.vri_id if cal else "",
                cal.mit_number if cal else "",
                cal.mit_title if cal else "",
                cal.mit_notation if cal else "",
                cal.mi_modification if cal else "",
                cal.mi_number if cal else "",
                (cal.verification_date if cal and cal.verification_date else ""),
                (cal.valid_date if cal and cal.valid_date else ""),
                cal.result_docnum if cal else "",
                proto.protocol_number or "",
                full_name,
                proto.serial_number or "",
                proto.mit_number or "",
                (proto.verification_method if proto.verification_method else "—"),
                proto.manufacture_year or "",
                proto.owner or "",
                (proto.verification_date or ""),
                format_verifier(proto.verifier),
                self._to_number(proto.temperature),
                self._to_number(proto.humidity),
                self._to_number(proto.pressure),
                proto.model_used or "OCR",
            ]

            if use_lk:
                # Inject LK columns between the public block and the protocol block
                lk_vals = [
                    format_verifier(cal.verifier) if cal else "",
                    self._to_number(lk_conditions.get("temperature")) if cal else "",
                    self._to_number(lk_conditions.get("humidity")) if cal else "",
                    self._to_number(lk_conditions.get("pressure")) if cal else "",
                ]
                insert_at = 2 + len(public_headers)  # after compare(2) + public(11) columns
                row_data[insert_at:insert_at] = lk_vals

            errors: list[str] = []
            warnings: list[str] = []
            notes: list[str] = []

            dup_items = duplicate_numbers.get((proto.protocol_number or "").strip())
            if dup_items:
                dup_files = ", ".join(
                    p.protocol_file.file_name
                    for p in dup_items
                    if getattr(p, "protocol_file", None)
                )
                notes.append(f"Дубль номера (файлов {len(dup_items)}): {dup_files}")

            if not cal_list:
                errors.append("НЕТ В АРШИН")
            else:
                # Несколько записей в АРШИН — это пометка, а не расхождение:
                # сверяемся с наиболее подходящей по дате записью.
                if len(cal_list) > 1:
                    vri_ids = [c.vri_id for c in cal_list if c.vri_id]
                    vri_part = f" ({', '.join(vri_ids)})" if vri_ids else ""
                    notes.append(f"Записей в АРШИН: {len(cal_list)}{vri_part}")

                if date_status == "red":
                    proto_date_str = proto.verification_date.strftime("%d.%m.%Y") if proto.verification_date else ""
                    verif_strs = [c.verification_date.strftime("%d.%m.%Y") for c in cal_list if c.verification_date]
                    errors.append(f"Дата: АРШИН {', '.join(verif_strs)} vs протокол {proto_date_str}")

                if cal and cal.mit_number and proto.mit_number:
                    if self._normalize_mit_number(cal.mit_number) != self._normalize_mit_number(proto.mit_number):
                        errors.append(f"ОТ: АРШИН {cal.mit_number} vs протокол {proto.mit_number}")

                if use_lk:
                    # Check verifier against best_cal
                    if cal and proto.verifier and cal.verifier:
                        norm_proto_verifier = normalize_verifier(proto.verifier)
                        norm_cal_verifier = normalize_verifier(cal.verifier)
                        if norm_proto_verifier != norm_cal_verifier:
                            errors.append(f"Поверитель: {format_verifier(cal.verifier)} vs {format_verifier(proto.verifier)}")

                    # Check conditions exact match
                    for field in ("temperature", "humidity", "pressure"):
                        proto_val = getattr(proto, field, None)
                        cal_val = lk_conditions.get(field)
                        if proto_val is not None and cal_val is not None:
                            try:
                                if float(proto_val) != float(cal_val):
                                    errors.append(f"{field}: {cal_val} vs {proto_val}")
                            except (ValueError, TypeError):
                                pass

            # Check serial from filename vs protocol (warning context only)
            if file_name_serial and serial and self._serials_differ(file_name_serial, serial):
                warnings.append(f"Зав№ в имени файла ({file_name_serial}) ≠ зав№ протокола ({serial})")

            # Status symbol and color: ошибка → ❌, предупреждение → ⚠, пометки → ✓
            if errors:
                status = "❌"
                status_color = "FFC7CE"
                status_font_color = "9C0006"
            elif warnings:
                status = "⚠"
                status_color = "FFEB9C"
                status_font_color = "9C5700"
            else:
                status = "✓"
                status_color = "C6EFCE"
                status_font_color = "006100"

            mismatches = errors + warnings
            row_data[STATUS_COL - 1] = status
            comments = "; ".join(errors + warnings + notes) if (errors or warnings or notes) else ""
            row_data[COMMENTS_COL - 1] = comments

            if status == "❌":
                row_fill = error_fill
            elif status == "⚠":
                row_fill = warn_fill_row
            elif display_num % 2 == 0:
                row_fill = zebra_fill
            else:
                row_fill = None

            for col_idx, value in enumerate(row_data, 1):
                cell = ws.cell(row=row_num, column=col_idx, value=value)
                cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                   top=Side(style='thin'), bottom=Side(style='thin'))
                cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
                if col_idx in date_cols:
                    cell.number_format = "DD.MM.YYYY"
                elif col_idx in num_cols:
                    cell.number_format = "0.0"
                if col_idx == STATUS_COL:
                    cell.fill = PatternFill(start_color=status_color, end_color=status_color, fill_type="solid")
                    cell.font = Font(bold=True, color=status_font_color, size=12)
                elif col_idx == COMMENTS_COL and mismatches:
                    cell.fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
                    cell.font = Font(color="9C0006", size=9)
                elif row_fill is not None:
                    cell.fill = row_fill
            row_num += 1
            display_num += 1

        # SECOND PASS: ARSHIN entries that were NOT consumed by any protocol match
        for cal in calibrations:
            cal_serial = (cal.mi_number or "").strip()
            if not cal_serial or (cal.vri_id and cal.vri_id in consumed_cal_ids):
                continue
            lk_conditions = {}
            if cal.conditions:
                try:
                    lk_conditions = json.loads(cal.conditions)
                except json.JSONDecodeError:
                    pass
            row_data = [
                "❌",
                "НЕТ ПРОТОКОЛА",
                display_num,
                cal.vri_id or "",
                cal.mit_number or "",
                cal.mit_title or "",
                cal.mit_notation or "",
                cal.mi_modification or "",
                cal_serial,
                (cal.verification_date or ""),
                (cal.valid_date or ""),
                cal.result_docnum or "",
            ]
            if use_lk:
                row_data += [
                    format_verifier(cal.verifier),
                    self._to_number(lk_conditions.get("temperature")),
                    self._to_number(lk_conditions.get("humidity")),
                    self._to_number(lk_conditions.get("pressure")),
                ]
            row_data += ["", "", "", "", "", "", "", "", "", "", "", "", ""]
            for col_idx, value in enumerate(row_data, 1):
                cell = ws.cell(row=row_num, column=col_idx, value=value)
                cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                   top=Side(style='thin'), bottom=Side(style='thin'))
                cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
                if col_idx in date_cols:
                    cell.number_format = "DD.MM.YYYY"
                elif col_idx in num_cols:
                    cell.number_format = "0.0"
                if col_idx == STATUS_COL:
                    cell.fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
                    cell.font = Font(bold=True, color="9C0006", size=12)
                elif col_idx == COMMENTS_COL:
                    cell.fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
                    cell.font = Font(color="9C0006", size=9)
                else:
                    cell.fill = error_fill
            row_num += 1
            display_num += 1

        self._auto_fit_columns(ws)
        self._finalize_sheet(
            ws,
            tab_color="5B9BD5",
            freeze="A3",
            landscape=True,
            title_rows="1:2",
            show_gridlines=False,
        )

    def _extract_serial_from_filename(self, file_name: str) -> str:
        """Extract serial number from protocol filename.

        Expected filename patterns:
            2025-10-06 № 009922 (МПИ-2).pdf      -> 009922
            2025.10.29 - 971041 (МПИ-2).pdf      -> 971041
            2026.03.10 № 828-1 828 (МПИ-3).pdf   -> 828-1 828
            2026-03-10 № S V-K7B65110 (МПИ-5).pdf -> S V-K7B65110
        """
        base = re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE).strip()
        # Remove trailing parenthesized groups like (МПИ-2)
        base = re.sub(r"\s*\([^()]+\)\s*$", "", base)
        # Everything after "№" is the serial (may be compound: "828-1 828")
        match = re.search(r"№\s*(.+)$", base)
        if match:
            return match.group(1).strip()
        # Fallback: last token after a dash separator
        match = re.search(r"[-–—]\s*([A-Za-zА-Яа-я0-9\-]+(?:\s+[A-Za-zА-Яа-я0-9\-]+)?)$", base)
        if match:
            return match.group(1).strip()
        # Fallback: last whitespace-separated token
        tokens = base.split()
        if tokens:
            return tokens[-1].strip()
        return ""

    @staticmethod
    def _serials_equivalent(a: str, b: str) -> bool:
        """Равенство нормализованных серийников с учётом потери точности.

        Длинный числовой номер, сохранённый как число (Excel/PDF), обрезается
        до 15 значащих цифр: 48773181144257828 → 48773181144257800. Поэтому
        для 16+ значных числовых номеров сравниваем первые 15 цифр.
        """
        if not a or not b:
            return False
        if a == b or a in b or b in a:
            return True
        # Округление до 15 значащих цифр: только та же длина и «хвост из нулей»
        # в потерянных разрядах. Иначе два реальных номера с одинаковым началом
        # (…57801 и …57828) считались бы одним и тем же прибором.
        if a.isdigit() and b.isdigit() and len(a) == len(b) and len(a) >= 16:
            lost = len(a) - 15
            return a[:15] == b[:15] and (
                a.endswith("0" * lost) or b.endswith("0" * lost)
            )
        return False

    def _serials_differ(self, a: str, b: str) -> bool:
        """True, если заводские номера действительно разные.

        Сравниваем нормализованные значения, а для составных номеров
        («02351116 03283332», «828-1/828», «ER 230222065») — ещё и наборы
        токенов: если один номер содержит другой или есть общий токен, это
        не расхождение, а разная запись одного номера.
        """
        na, nb = self._normalize_serial(a), self._normalize_serial(b)
        if not na or not nb or na == nb:
            return False
        if na in nb or nb in na:
            return False
        tokens_a = {
            self._normalize_serial(t)
            for t in re.split(r"[\s,/]+", a or "")
            if self._normalize_serial(t)
        }
        tokens_b = {
            self._normalize_serial(t)
            for t in re.split(r"[\s,/]+", b or "")
            if self._normalize_serial(t)
        }
        if tokens_a & tokens_b:
            return False
        return True

    def _write_headers(self, ws, headers, color) -> None:
        fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
        font = Font(bold=True, color="FFFFFF", size=10)
        border = Border(left=Side(style='thin'), right=Side(style='thin'),
                       top=Side(style='thin'), bottom=Side(style='thin'))
        for col_idx, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_idx, value=header)
            cell.fill = fill
            cell.font = font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = border
        ws.row_dimensions[1].height = 25
        from openpyxl.utils import get_column_letter
        last_col = get_column_letter(len(headers))
        ws.auto_filter.ref = f"A1:{last_col}1"

    def _write_data_row(self, ws, row_data, row_idx, color, number_formats: dict[int, str] | None = None) -> None:
        fill = PatternFill(start_color=color, end_color=color, fill_type="solid")
        border = Border(left=Side(style='thin'), right=Side(style='thin'),
                       top=Side(style='thin'), bottom=Side(style='thin'))
        number_formats = number_formats or {}
        for col_idx, value in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx + 1, column=col_idx, value=value)
            cell.fill = fill
            cell.border = border
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            if col_idx in number_formats:
                cell.number_format = number_formats[col_idx]

    def _set_column_widths(self, ws, widths) -> None:
        from openpyxl.utils import get_column_letter
        for idx, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(idx)].width = width

    def _auto_fit_columns(self, ws) -> None:
        for column in ws.columns:
            max_length = 0
            column_letter = get_column_letter(column[0].column)
            for cell in column:
                try:
                    if cell.value:
                        longest = max(
                            (len(part) for part in str(cell.value).split("\n")),
                            default=0,
                        )
                        max_length = max(max_length, longest)
                except Exception:
                    pass
            if max_length == 0:
                continue
            adjusted_width = min(max(max_length + 2, 6), 50)
            ws.column_dimensions[column_letter].width = adjusted_width
