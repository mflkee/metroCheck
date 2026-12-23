"""Проверка пачки перед загрузкой в АРШИН («Перед АРШИНом»)."""

from __future__ import annotations

import os
from typing import Any

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies.auth import get_current_user
from app.core.database import get_db
from app.models.precheck import ArshinMeth, ArshinMod, ArshinMpi, ArshinType, PrecheckRun
from app.services.precheck import reference
from app.services.precheck.service import run_precheck
from app.utils import fmt_msk
from app.utils.time import MSK

router = APIRouter()


class RunFileInfo(BaseModel):
    name: str
    sheet: str
    rows: int
    errors: int
    warnings: int


class RunTotals(BaseModel):
    rows: int
    errors: int
    warnings: int


class RunIssue(BaseModel):
    row: int
    file: str = ""
    column: str = ""
    level: str
    rule: str
    message: str
    hint: str = ""
    ot: str = ""
    mi_number: str = ""


class RunReferenceInfo(BaseModel):
    requested: int = 0
    loaded: int = 0
    missing: int = 0
    refreshed: int = 0
    not_found_ots: list[str] = []
    error_ots: list[str] = []
    skipped_missing: list[str] = []


class RunCalendarInfo(BaseModel):
    checked: bool = False
    nonworking_dates: int = 0
    failed_years: list[int] = []


class RunObjectInfo(BaseModel):
    name: str
    rows: int
    errors: int
    warnings: int


class RunResponse(BaseModel):
    run_id: int
    files: list[RunFileInfo]
    skipped: list[str] = []
    totals: RunTotals
    reference: RunReferenceInfo | None = None
    calendar: RunCalendarInfo | None = None
    issues: list[RunIssue] = []
    objects: list[RunObjectInfo] = []
    report_url: str


class RunHistoryItem(BaseModel):
    id: int
    created_at: str
    user: str | None
    rows: int
    errors: int
    warnings: int
    files: list[RunFileInfo] = []
    has_details: bool = False
    report_available: bool = False


class RunDetailResponse(RunHistoryItem):
    skipped: list[str] = []
    issues: list[RunIssue] = []
    reference: RunReferenceInfo | None = None
    calendar: RunCalendarInfo | None = None
    objects: list[RunObjectInfo] = []


class RunHistoryPage(BaseModel):
    items: list[RunHistoryItem]
    total: int
    limit: int
    offset: int


class RunUserItem(BaseModel):
    user: str | None
    count: int
    last_at: str


class RunMonthItem(BaseModel):
    month: str
    count: int


class ReferenceStats(BaseModel):
    types: int
    mpi: int
    meth: int
    mods: int = 0


class TypeCardMpi(BaseModel):
    months: int | None = None
    parameter: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None


class TypeCardMeth(BaseModel):
    title: str | None = None
    dec_num: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None


class TypeCardInfo(BaseModel):
    ot: str
    status: str
    title: str | None = None
    notation: str | None = None
    valid_to: str | None = None
    spec_url: str | None = None
    mpi: list[TypeCardMpi] = []
    meth: list[TypeCardMeth] = []
    mods: list[str] = []


def _history_fields(run: PrecheckRun) -> dict:
    return {
        "id": run.id,
        "created_at": fmt_msk(run.created_at),
        "user": run.user,
        "rows": run.rows,
        "errors": run.errors,
        "warnings": run.warnings,
        "files": run.files or [],
        "has_details": bool(run.details),
        "report_available": bool(run.report_path and os.path.exists(run.report_path)),
    }


@router.post("/run", response_model=RunResponse)
async def run_check(
    files: list[UploadFile] = File(..., description="пачки .xlsm/.xlsx и/или XML"),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
) -> RunResponse:
    """Проверить загруженные файлы по полному набору правил."""
    payload: list[tuple[str, bytes]] = []
    for upload in files:
        data = await upload.read()
        payload.append((upload.filename or "без имени", data))
    try:
        result = await run_precheck(
            db, payload, user=user.get("email") or user.get("username"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RunResponse(**result)


def _filters(user: str | None, month: str | None = None) -> list:
    where = []
    if user == "__none__":
        where.append(PrecheckRun.user.is_(None))
    elif user:
        where.append(PrecheckRun.user == user)
    if month:
        try:
            year, month_number = (int(part) for part in month.split("-", 1))
            if not 1 <= month_number <= 12:
                raise ValueError
            next_year, next_month = (year + 1, 1) if month_number == 12 else (year, month_number + 1)
            start = datetime(year, month_number, 1, tzinfo=MSK).astimezone(UTC).replace(tzinfo=None)
            end = datetime(next_year, next_month, 1, tzinfo=MSK).astimezone(UTC).replace(tzinfo=None)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="month должен быть в формате ГГГГ-ММ") from None
        where.extend([PrecheckRun.created_at >= start, PrecheckRun.created_at < end])
    return where


@router.get("/runs", response_model=RunHistoryPage)
async def list_runs(
    limit: int = 10,
    offset: int = 0,
    user: str | None = None,
    month: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),  # noqa: ARG001
) -> RunHistoryPage:
    """История проверок: фильтры по пользователю и месяцу, постранично."""
    where = _filters(user, month)
    limit = min(max(limit, 1), 100)
    offset = max(offset, 0)
    total = int((await db.execute(
        select(func.count()).select_from(PrecheckRun).where(*where)
    )).scalar() or 0)
    stmt = (
        select(PrecheckRun)
        .where(*where)
        .order_by(PrecheckRun.created_at.desc(), PrecheckRun.id.desc())
        .offset(offset)
        .limit(limit)
    )
    rows = (await db.execute(stmt)).scalars()
    return RunHistoryPage(
        items=[RunHistoryItem(**_history_fields(r)) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/runs/months", response_model=list[RunMonthItem])
async def list_run_months(
    user: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),  # noqa: ARG001
) -> list[RunMonthItem]:
    """Месяцы, за которые есть проверки, для фильтра истории."""
    where = _filters(user)
    month_expr = func.to_char(
        PrecheckRun.created_at + text("interval '3 hours'"), "YYYY-MM")
    rows = (await db.execute(
        select(month_expr.label("month"), func.count(PrecheckRun.id))
        .where(*where)
        .group_by(month_expr)
        .order_by(month_expr.desc())
    )).all()
    return [
        RunMonthItem(month=str(month), count=int(count))
        for month, count in rows if month
    ]


@router.get("/runs/users", response_model=list[RunUserItem])
async def list_run_users(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),  # noqa: ARG001
) -> list[RunUserItem]:
    """Список пользователей, запускавших проверки, для фильтра истории."""
    rows = (await db.execute(
        select(
            PrecheckRun.user,
            func.count(PrecheckRun.id),
            func.max(PrecheckRun.created_at),
        )
        .group_by(PrecheckRun.user)
        .order_by(func.max(PrecheckRun.created_at).desc())
    )).all()
    return [
        RunUserItem(user=user, count=int(count), last_at=fmt_msk(last_at))
        for user, count, last_at in rows
    ]


@router.get("/runs/{run_id}", response_model=RunDetailResponse)
async def get_run(
    run_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),  # noqa: ARG001
) -> RunDetailResponse:
    """Детали проверки: файлы, замечания, справочник и календарь."""
    run = await db.get(PrecheckRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="проверка не найдена")
    details = run.details or {}
    return RunDetailResponse(
        **_history_fields(run),
        skipped=details.get("skipped") or [],
        issues=details.get("issues") or [],
        reference=details.get("reference"),
        calendar=details.get("calendar"),
        objects=details.get("objects") or [],
    )


@router.get("/runs/{run_id}/report")
async def download_report(
    run_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),  # noqa: ARG001
) -> FileResponse:
    """Скачать отчёт проверки."""
    run = await db.get(PrecheckRun, run_id)
    if run is None or not run.report_path or not os.path.exists(run.report_path):
        raise HTTPException(status_code=404, detail="отчёт не найден")
    return FileResponse(
        run.report_path,
        filename=os.path.basename(run.report_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/reference", response_model=ReferenceStats)
async def reference_stats(
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),  # noqa: ARG001
) -> ReferenceStats:
    """Сколько типов СИ в справочнике."""
    async def count(model: Any) -> int:
        return int((await db.execute(select(func.count()).select_from(model))).scalar() or 0)

    return ReferenceStats(types=await count(ArshinType), mpi=await count(ArshinMpi),
                          meth=await count(ArshinMeth), mods=await count(ArshinMod))


@router.post("/reference/lookup", response_model=list[TypeCardInfo])
async def reference_lookup(
    ots: str = Form(..., description="номера ОТ через запятую или с новой строки"),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),  # noqa: ARG001
) -> list[TypeCardInfo]:
    """Показать карточки типов СИ из АРШИН: МПИ, методики, модификации."""
    items = [part.strip() for part in ots.replace(",", "\n").split("\n") if part.strip()]
    if not items:
        raise HTTPException(status_code=400, detail="передайте хотя бы один номер ОТ")
    if len(items) > 50:
        raise HTTPException(status_code=400, detail="не больше 50 номеров ОТ за раз")
    rows = await reference.lookup_types(db, items)
    return [TypeCardInfo(**row) for row in rows]


@router.post("/reference/mods")
async def reference_mods(
    ots: str = Form("", description="номера ОТ через запятую; пусто — все из справочника"),
    limit: int = Form(50),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),  # noqa: ARG001
) -> dict:
    """Скачать описания типов и обновить справочник модификаций (PDF)."""
    items = [part.strip() for part in ots.replace(",", "\n").split("\n") if part.strip()]
    stats = await reference.sync_mods(db, items or None, limit=min(limit, 500))
    return {"status": "ok", **stats}


@router.post("/reference/sync")
async def reference_sync(
    ots: str = Form("", description="номера ОТ через запятую или с новой строки"),
    limit: int = Form(500),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),  # noqa: ARG001
) -> dict:
    """Обновить справочник по списку типов СИ из реестра АРШИН."""
    items = [part.strip() for part in ots.replace(",", "\n").split("\n") if part.strip()]
    if not items:
        raise HTTPException(status_code=400, detail="передайте список ОТ (ots)")
    stats = await reference.sync_types(db, items, limit=min(limit, 1000), source="manual")
    return {"status": "ok", **stats}
