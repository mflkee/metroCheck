"""Проверка пачки перед загрузкой в АРШИН («Перед АРШИНом»)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies.auth import get_current_user
from app.core.database import get_db
from app.models.precheck import ArshinMeth, ArshinMod, ArshinMpi, ArshinType, PrecheckRun
from app.services.precheck import reference
from app.services.precheck.service import run_precheck
from app.utils import fmt_msk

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
    profile: str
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
    profile: str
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


class RunUserItem(BaseModel):
    user: str | None
    count: int
    last_at: str


class ReferenceStats(BaseModel):
    types: int
    mpi: int
    meth: int
    mods: int = 0


def _history_fields(run: PrecheckRun) -> dict:
    return {
        "id": run.id,
        "created_at": fmt_msk(run.created_at),
        "user": run.user,
        "profile": run.profile,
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
    profile: str = Form("mvp"),
    online: bool = Form(True),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
) -> RunResponse:
    """Проверить загруженные файлы и вернуть сводку (отчёт — по report_url)."""
    if profile not in ("mvp", "full"):
        raise HTTPException(status_code=400, detail="profile должен быть mvp или full")
    payload: list[tuple[str, bytes]] = []
    for upload in files:
        data = await upload.read()
        payload.append((upload.filename or "без имени", data))
    try:
        result = await run_precheck(
            db, payload, profile=profile, online=online,
            user=user.get("email") or user.get("username"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RunResponse(**result)


@router.get("/runs", response_model=list[RunHistoryItem])
async def list_runs(
    limit: int = 50,
    offset: int = 0,
    user: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),  # noqa: ARG001
) -> list[RunHistoryItem]:
    """История проверок с фильтром по пользователю (кто запустил)."""
    stmt = select(PrecheckRun)
    if user == "__none__":
        stmt = stmt.where(PrecheckRun.user.is_(None))
    elif user:
        stmt = stmt.where(PrecheckRun.user == user)
    stmt = (
        stmt.order_by(PrecheckRun.created_at.desc(), PrecheckRun.id.desc())
        .offset(max(offset, 0))
        .limit(min(max(limit, 1), 200))
    )
    rows = (await db.execute(stmt)).scalars()
    return [RunHistoryItem(**_history_fields(r)) for r in rows]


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
