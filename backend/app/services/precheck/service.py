"""Оркестратор проверки пачки: чтение файлов → правила → отчёт + запись истории."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.calibration import Calibration
from app.models.precheck import PrecheckRun
from app.services.precheck import calendar as production_calendar
from app.services.precheck import loader, rules
from app.services.precheck.reference import discover_family, ensure_types, load_family
from app.services.precheck.report import build_report
from app.utils import msk_now

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_RECORDS = 50_000


@dataclass
class ParsedFile:
    name: str
    sheet: str
    records: list[dict]


REPORT_TTL_DAYS = 14


def _object_stats(parsed: list[ParsedFile], issues: list[rules.Issue]) -> list[dict]:
    """Сводка по объектам — если в файлах есть колонка «Объект».

    Схема «месяц × объект»: одна книга за месяц может содержать несколько объектов,
    и руководителю нужен итог по каждому. Если колонки нет — возвращаем пустой список.
    """
    row_object: dict[tuple[str, int], str] = {}
    stats: dict[str, dict] = {}
    for item in parsed:
        for r in item.records:
            obj = (r.get("object") or "").strip()
            if not obj:
                continue
            row_object[(item.name, r["row"])] = obj
            entry = stats.setdefault(obj, {"name": obj, "rows": 0, "errors": 0, "warnings": 0})
            entry["rows"] += 1
    if not stats:
        return []
    for issue in issues:
        obj = row_object.get((issue.file, issue.row))
        if not obj:
            continue
        if issue.level == rules.ERROR:
            stats[obj]["errors"] += 1
        elif issue.level == rules.WARNING:
            stats[obj]["warnings"] += 1
    return sorted(stats.values(), key=lambda s: (-s["errors"], -s["warnings"], s["name"]))


def _serialize_issues(
    issues: list[rules.Issue], records: dict[tuple[str, int], dict],
) -> list[dict]:
    """Замечания в виде, пригодном для JSONB и экрана истории проверок."""
    out: list[dict] = []
    for issue in issues:
        rec = records.get((issue.file, issue.row)) or {}
        out.append({
            "row": issue.row,
            "file": issue.file,
            "column": issue.column,
            "level": issue.level,
            "rule": issue.rule,
            "message": issue.message,
            "hint": issue.hint,
            "ot": str(rec.get("ot") or ""),
            "mi_number": str(rec.get("mi_number") or rec.get("inventory_number") or ""),
        })
    return out


def _reports_dir() -> str:
    """Каталог отчётов (volume /reports — переживает пересоздание контейнера)."""
    path = settings.PRECHECK_REPORTS_DIR
    os.makedirs(path, exist_ok=True)
    cutoff = datetime.now().timestamp() - REPORT_TTL_DAYS * 86400
    for old in Path(path).glob("*.xlsx"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    return path


def _read_lk_token() -> tuple[str, int] | None:
    """Прочитать токен ЛК, не забирая файл у основного пайплайна."""
    try:
        with open(settings.TOKEN_FILE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    token = data.get("token")
    if not token:
        return None
    from app.integrations.arshin_client import ArshinClient
    expires_in = ArshinClient._jwt_expires_in(token)  # noqa: SLF001
    if expires_in <= 0:
        return None
    return token, expires_in


async def _load_lk_published(docnums: list[str]) -> dict[str, dict]:
    """Найти свидетельства в ЛК АРШИН, чтобы предупредить о повторной загрузке.

    Работает только при живом токене ЛК; без токена молча пропускаем — проверка
    пачки не должна зависеть от личного кабинета.
    """
    if not docnums:
        return {}
    token_data = _read_lk_token()
    if token_data is None:
        return {}
    token, expires_in = token_data

    from app.integrations.arshin_client import ArshinClient

    client = ArshinClient()
    client._token = token  # noqa: SLF001
    client._token_expires = time.time() + expires_in  # noqa: SLF001

    found: dict[str, dict] = {}
    semaphore = asyncio.Semaphore(3)

    async def lookup(docnum: str) -> None:
        async with semaphore:
            try:
                view = await client.get_lk_details_by_docnum(docnum)
            except Exception:  # noqa: BLE001
                view = None
            if view:
                found[docnum] = view

    try:
        await asyncio.wait_for(
            asyncio.gather(*(lookup(doc) for doc in docnums[:50])), timeout=25)
    except TimeoutError:
        pass
    return found


async def _load_existing_records(records: list[dict]) -> dict[str, dict]:
    """Проверить по публичному API записи, на которые в строках есть ссылка АРШИН."""
    ids = sorted({rules.vri_id(r) for r in records if rules.vri_id(r)})[:20]
    if not ids:
        return {}

    import httpx

    found: dict[str, dict] = {}
    semaphore = asyncio.Semaphore(2)

    async with httpx.AsyncClient(
        headers={"User-Agent": "metroCheck-precheck/1.0"}, timeout=15.0,
    ) as client:
        async def lookup(vri: str) -> None:
            async with semaphore:
                try:
                    response = await client.get(f"{settings.ARSHIN_BASE_URL}/vri/{vri}")
                    data = response.json()
                except Exception:  # noqa: BLE001
                    return
                if response.status_code == 200 and data.get("result"):
                    found[vri] = data["result"]

        try:
            await asyncio.wait_for(
                asyncio.gather(*(lookup(vri) for vri in ids)), timeout=20)
        except TimeoutError:
            pass
    return found


async def _load_arshin_records(records: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """Найти в АРШИН все записи по паре (ОТ, заводской номер).

    Публичный поиск АРШИН умеет искать по заводскому номеру и типу, поэтому
    дубликаты ловятся даже у других поверителей, которых нет в нашей базе.
    """
    from app.services.precheck.common import iso, norm_number

    groups: dict[str, set[str]] = {}
    for record in records:
        ot = str(record.get("ot") or "").strip()
        serial = norm_number(record.get("mi_number") or record.get("inventory_number"))
        if ot and serial:
            groups.setdefault(ot, set()).add(serial)
    if not groups:
        return {}

    import httpx

    fields = ("vri_id,org_title,mi.mitnumber,mi.number,verification_date,valid_date,"
              "result_docnum,applicability,mi.mititle,mi.modification")
    found: dict[tuple[str, str], list[dict]] = {}
    semaphore = asyncio.Semaphore(1)

    def esc(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    async with httpx.AsyncClient(
        headers={"User-Agent": "metroCheck-precheck/1.0"}, timeout=20.0,
    ) as client:
        async def lookup(ot: str, serials: list[str]) -> None:
            parts = [f'mi.number:"{esc(serial)}"' for serial in serials]
            query = f'mi.mitnumber:"{esc(ot)}" AND (' + " OR ".join(parts) + ")"
            params = {
                "q": query, "fl": fields,
                "rows": min(200, max(20, len(serials) * 5)), "start": 0,
            }
            async with semaphore:
                data: dict = {}
                for attempt in range(3):
                    try:
                        response = await client.get(
                            settings.ARSHIN_SEARCH_URL, params=params)
                        data = response.json()
                        if response.status_code == 200:
                            break
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.sleep(0.5)
            for doc in (data.get("response") or {}).get("docs") or []:
                key = (str(doc.get("mi.mitnumber") or "").strip(),
                       norm_number(doc.get("mi.number")))
                if not all(key):
                    continue
                found.setdefault(key, []).append({
                    "vri_id": doc.get("vri_id"),
                    "org": doc.get("org_title"),
                    "vrf_date": iso(doc.get("verification_date")),
                    "valid_date": iso(doc.get("valid_date")),
                    "docnum": (doc.get("result_docnum") or "").strip(),
                    "title": doc.get("mi.mititle"),
                    "modification": doc.get("mi.modification"),
                })

        tasks = []
        # Сначала редкие типы (мало приборов), потом массовые: иначе крупная
        # группа может занять всё время и «съесть» проверку редкого прибора.
        for ot, serials in sorted(groups.items(), key=lambda item: len(item[1])):
            ordered = sorted(serials)
            for start in range(0, len(ordered), 25):
                tasks.append(lookup(ot, ordered[start:start + 25]))
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=120)
        except TimeoutError:
            pass
    return found


async def _load_history(
    session: AsyncSession, records: list[dict],
) -> tuple[dict[tuple[str, str], list[dict]], dict[str, dict]]:
    """История поверок из нашей базы: для проверки «раньше окончания предыдущей»
    и сверки с тем, что уже опубликовано."""
    from app.services.precheck.common import norm_number

    ots = sorted({(r.get("ot") or "").strip() for r in records if r.get("ot")})
    serials = {norm_number(r.get("mi_number") or r.get("inventory_number")) for r in records}
    serials.discard("")
    if not ots or not serials:
        return {}, {}

    rows = (await session.execute(
        select(Calibration).where(Calibration.mit_number.in_(ots))
    )).scalars()

    previous: dict[tuple[str, str], list[dict]] = {}
    published: dict[str, dict] = {}
    for cal in rows:
        key = (cal.mit_number or "", norm_number(cal.mi_number))
        if key[1] not in serials:
            continue
        item = {
            "vrf_date": cal.verification_date.isoformat() if cal.verification_date else None,
            "valid_date": cal.valid_date.isoformat() if cal.valid_date else None,
            "docnum": cal.result_docnum,
            "org": cal.org_title,
        }
        previous.setdefault(key, []).append(item)
        if cal.result_docnum:
            published[cal.result_docnum] = {
                "ot": cal.mit_number,
                "mi_number": cal.mi_number,
                "vrf_date": item["vrf_date"],
                "valid_date": item["valid_date"],
            }
    return previous, published


async def run_precheck(
    session: AsyncSession,
    files: list[tuple[str, bytes]],
    user: str | None = None,
) -> dict:
    """Проверить файлы по полному набору правил и сохранить отчёт.

    Справочник типов из АРШИН всегда догружается автоматически, отдельного
    упрощённого профиля нет. Возвращает словарь: run_id, files[], totals{}, report_url.
    """
    if not files:
        raise ValueError("не передано ни одного файла")

    parsed: list[ParsedFile] = []
    problems: list[str] = []
    conditions: dict[str, tuple[str, str, str]] = {}

    for name, data in files:
        if len(data) > MAX_FILE_BYTES:
            problems.append(f"{name}: файл больше 50 МБ")
            continue
        try:
            records, sheet = loader.read_batch(name, data)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{name}: {exc}")
            continue
        if not records:
            problems.append(f"{name}: нет записей")
            continue
        if len(records) > MAX_RECORDS:
            problems.append(f"{name}: больше {MAX_RECORDS} записей — разбейте пачку")
            continue
        parsed.append(ParsedFile(name=name, sheet=sheet, records=records))
        if not conditions:
            conditions = loader.read_input_conditions(data)

    if not parsed:
        raise ValueError("ни один файл не удалось прочитать: " + "; ".join(problems))

    today = msk_now().date()
    ots = sorted({(r.get("ot") or "").strip() for f in parsed for r in f.records
                  if r.get("ot")})
    types, ref_stats = await ensure_types(
        session, ots,
        limit=settings.PRECHECK_ONLINE_LIMIT,
        ttl_days=settings.PRECHECK_REFERENCE_TTL_DAYS,
    )

    all_records = [r for f in parsed for r in f.records]

    # Родственные типы (переутверждения) нужны для подсказок по старым/новым ОТ.
    family = await load_family(session, ots)
    need_family: set[str] = set()
    for rec in all_records:
        ot = (rec.get("ot") or "").strip()
        card = types.get(ot)
        if not card:
            continue
        vrf = str(rec.get("vrf_date") or today.isoformat())
        valid_to = card.get("valid_to")
        if valid_to and (valid_to < vrf or valid_to < today.isoformat()):
            need_family.add(ot)
        approval_year = rules.ot_approval_year(ot, today.isoformat())
        year = rules.manufactured_year(rec.get("year_built"))
        if approval_year and year and year < approval_year:
            need_family.add(ot)
    if need_family:
        family.update(await discover_family(session, types, need_family))
    all_types = {**family, **types}

    nonworking_days: dict[str, str] = {}
    calendar_failed_years: set[int] = set()
    check_dates: list[date] = []
    for rec in all_records:
        for key in ("vrf_date", "valid_date"):
            raw = rec.get(key)
            if not raw:
                continue
            try:
                check_dates.append(date.fromisoformat(str(raw)[:10]))
            except ValueError:
                continue
    if check_dates:
        nonworking_days, calendar_failed_years = await production_calendar.load_days(
            check_dates, today=today)

    previous, published = await _load_history(session, all_records)
    docnums = sorted({str(r.get("docnum") or "").strip() for r in all_records
                      if str(r.get("docnum") or "").strip()})
    lk_published, existing_records, arshin_records = await asyncio.gather(
        _load_lk_published(docnums),
        _load_existing_records(all_records),
        _load_arshin_records(all_records),
    )

    ctx = rules.Context(
        types=all_types,
        previous=previous,
        published=published,
        lk_published=lk_published,
        existing_records=existing_records,
        arshin_records=arshin_records,
        conditions_by_date=conditions,
        nonworking_days=nonworking_days,
        calendar_failed_years=calendar_failed_years,
        reference_failed=set(ref_stats.get("error_ots", []))
        | set(ref_stats.get("skipped_missing", [])),
        reference_not_found=set(ref_stats.get("not_found_ots", [])),
        mpi_mode=settings.PRECHECK_MPI_MODE,
        ot_expired=settings.PRECHECK_OT_EXPIRED,
        ot_expired_renewed=settings.PRECHECK_OT_EXPIRED_RENEWED,
        allowed_ciphers={c.strip().upper() for c in settings.PRECHECK_CIPHERS.split(",")
                         if c.strip()},
        successors=rules.build_successors(all_types),
        predecessors=rules.build_predecessors(all_types),
        today=today.isoformat(),
    )

    all_issues: list[rules.Issue] = []
    file_rows: list[dict] = []
    titles = {ot: (card.get("title") or "") for ot, card in types.items()}

    for item in parsed:
        issues = rules.run(item.records, ctx)
        issues += rules.check_filename(item.name, item.records, titles)
        issues += rules.check_ciphers(item.records, ctx.allowed_ciphers)
        for issue in issues:
            issue.file = item.name
        all_issues.extend(issues)
        file_rows.append({
            "name": item.name,
            "sheet": item.sheet,
            "rows": len(item.records),
            "errors": sum(1 for i in issues if i.level == rules.ERROR),
            "warnings": sum(1 for i in issues if i.level == rules.WARNING),
        })

    for year in sorted(calendar_failed_years):
        all_issues.append(rules.Issue(
            0,
            "Дата поверки",
            rules.WARNING,
            "календарь",
            f"Не удалось загрузить производственный календарь на {year} — "
            f"проверка дат на выходные/праздники не выполнена.",
            "проверьте доступ к isdayoff.ru и повторите проверку",
        ))

    reference_note = ""
    if ref_stats.get("refreshed"):
        reference_note = (f"справочник обновлён из АРШИН: {ref_stats['refreshed']} тип(ов), "
                          f"из них новых — {ref_stats['missing']}")
    objects = _object_stats(parsed, all_issues)
    records = {(item.name, r["row"]): r for item in parsed for r in item.records}
    report = build_report(file_rows, all_issues, reference_note=reference_note,
                          objects=objects, records=records)
    stamp = msk_now().strftime("%d.%m.%Y %H-%M-%S")
    report_path = os.path.join(_reports_dir(), f"Перед АРШИНом {stamp} (МСК).xlsx")
    with open(report_path, "wb") as fh:
        fh.write(report)

    reference_payload = {
        "requested": len(ots),
        "loaded": len(types),
        "missing": ref_stats.get("missing", 0),
        "refreshed": ref_stats.get("refreshed", 0),
        "not_found_ots": ref_stats.get("not_found_ots", []),
        "error_ots": ref_stats.get("error_ots", []),
        "skipped_missing": ref_stats.get("skipped_missing", []),
    }
    calendar_payload = {
        "checked": True,
        "nonworking_dates": len(nonworking_days),
        "failed_years": sorted(calendar_failed_years),
    }
    issues_payload = _serialize_issues(all_issues, records)
    details = {
        "issues": issues_payload,
        "skipped": problems,
        "reference": reference_payload,
        "calendar": calendar_payload,
        "objects": objects,
    }

    calendar_warnings = len(calendar_failed_years)
    run = PrecheckRun(
        user=user,
        profile="full",
        files=file_rows,
        details=details,
        rows=sum(f["rows"] for f in file_rows),
        errors=sum(f["errors"] for f in file_rows),
        warnings=sum(f["warnings"] for f in file_rows) + calendar_warnings,
        report_path=report_path,
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    return {
        "run_id": run.id,
        "files": file_rows,
        "skipped": problems,
        "totals": {
            "rows": run.rows,
            "errors": run.errors,
            "warnings": run.warnings,
        },
        "reference": reference_payload,
        "calendar": calendar_payload,
        "issues": issues_payload,
        "objects": objects,
        "report_url": f"/api/v1/precheck/runs/{run.id}/report",
    }
