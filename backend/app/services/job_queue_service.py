"""Job queue service — manages check execution queue with priorities."""

import asyncio
import contextlib
import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.arshin_client import ArshinClient
from app.models.job import Job
from app.repositories.job_repository import JobRepository
from app.services.check_service import CheckService
from app.services.email_service import EmailService
from app.services.task_manager import get_task_manager
from app.utils import iso_utc

logger = logging.getLogger(__name__)


class JobQueueService:
    """Manages prioritized job queue for check runs.
    
    Workflow:
      1. Auto mode: waits for token, then checks previous month non-stop
      2. Manual mode: interrupts auto, runs immediately
      3. After completion: sends email report
      4. If token expires mid-check: waits and resumes
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = JobRepository(db)
        self.email = EmailService()
        self._current_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    async def enqueue_manual(
        self,
        year: int,
        month: int,
        triggered_by: str = "user",
        use_lk: bool = True,
    ) -> Job:
        """Add manual job with high priority. Cancels auto jobs."""
        pending_auto = await self.repo.list_by_status("pending")
        for job in pending_auto:
            if job.job_type == "auto":
                await self.repo.cancel_job(job.id)

        return await self.repo.create(
            year=year,
            month=month,
            job_type="manual",
            priority=10,
            triggered_by=triggered_by,
            use_lk=use_lk,
        )

    async def enqueue_auto(
        self,
        year: int,
        month: int,
        triggered_by: str = "cron",
        use_lk: bool = True,
    ) -> Job:
        """Add automatic job with low priority."""
        return await self.repo.create(
            year=year,
            month=month,
            job_type="auto",
            priority=0,
            triggered_by=triggered_by,
            use_lk=use_lk,
        )

    async def start_worker(self) -> None:
        """Start background worker that processes jobs."""
        self._stop_event.clear()

        # Clean up stale "running" jobs left over from a restart
        try:
            stale = await self.repo.list_by_status("running")
            for s in stale:
                s.status = "failed"
                s.error_message = "Backend restart — job was left in running state"
                s.progress = "Отменено после перезапуска"
                s.completed_at = datetime.utcnow()
                logger.warning("Marked stale running job #%d as failed", s.id)
            if stale:
                await self.db.commit()
        except Exception:
            try:
                await self.db.rollback()
            except Exception:
                pass

        while not self._stop_event.is_set():
            try:
                processed = await self._process_next_job()
                # Sleep between polls to avoid hammering the database
                if not processed:
                    await asyncio.sleep(10)
            except asyncio.CancelledError:
                logger.warning("Job cancelled, continuing...")
                await asyncio.sleep(3)
            except Exception as e:
                logger.error("Worker error: %s", e)
                # Rollback on error to avoid "transaction aborted"
                try:
                    await self.db.rollback()
                except Exception:
                    pass
                # Recreate session if corrupted
                try:
                    await self.db.close()
                except Exception:
                    pass
                from app.core.database import AsyncSessionLocal
                from app.repositories.job_repository import JobRepository
                self.db = AsyncSessionLocal()
                self.repo = JobRepository(self.db)
                await asyncio.sleep(5)

    def stop_worker(self) -> None:
        """Signal worker to stop."""
        self._stop_event.set()
        if self._current_task and not self._current_task.done():
            self._current_task.cancel()

    async def _process_next_job(self) -> bool:
        """Pick and run the next highest priority job.

        Returns True if a job was processed, False otherwise.
        """
        running = await self.repo.get_running()
        if running:
            await self.db.rollback()
            return False

        job = await self.repo.get_next_pending()
        if not job:
            await self.db.rollback()
            return False

        job.status = "running"
        job.started_at = datetime.utcnow()
        await self.db.commit()

        task = asyncio.create_task(self._execute_job(job))
        self._current_task = task

        try:
            result = await task
            self._current_task = None
            job.status = "completed"
            job.result_json = json.dumps(result)
            job.progress = "Completed"
            job.progress_percent = 100
            job.processed_devices = job.total_devices
            job.completed_at = datetime.utcnow()

            await self.db.commit()

            # Send email report
            await self._send_report(job, result)
            return True

        except asyncio.CancelledError:
            self._current_task = None
            job.status = "cancelled"
            job.progress = "Cancelled"
            job.completed_at = datetime.utcnow()
            try:
                await self.db.commit()
            except Exception:
                # Session corrupted — recreate and re-save
                try:
                    await self.db.rollback()
                    await self.db.close()
                except Exception:
                    pass
                from app.core.database import AsyncSessionLocal
                from app.repositories.job_repository import JobRepository
                self.db = AsyncSessionLocal()
                self.repo = JobRepository(self.db)
                fresh_job = await self.repo.get_by_id(job.id)
                if fresh_job:
                    fresh_job.status = "cancelled"
                    fresh_job.progress = "Cancelled"
                    fresh_job.completed_at = datetime.utcnow()
                    await self.db.commit()
            raise
        except Exception as e:
            self._current_task = None
            try:
                await self.db.rollback()
            except Exception:
                pass

            # Recreate session in case it was corrupted by task cancellation
            # (greenlet_spawn error) — a single shared session is used for all jobs
            try:
                await self.db.close()
            except Exception:
                pass
            from app.core.database import AsyncSessionLocal
            from app.repositories.job_repository import JobRepository
            self.db = AsyncSessionLocal()
            self.repo = JobRepository(self.db)

            # Re-attach and update job in the new session
            fresh_job = await self.repo.get_by_id(job.id)
            if fresh_job:
                fresh_job.status = "failed"
                fresh_job.error_message = str(e)
                fresh_job.progress = f"Failed: {e}"
                fresh_job.completed_at = datetime.utcnow()
            else:
                # Fallback: re-add the detached object
                job.status = "failed"
                job.error_message = str(e)
                job.progress = f"Failed: {e}"
                job.completed_at = datetime.utcnow()
                self.db.add(job)

            try:
                await self.db.commit()
            except Exception:
                try:
                    await self.db.rollback()
                    await self.db.commit()
                except Exception:
                    pass
            return True

    async def _check_cancelled(self, job_id: int) -> None:
        """Check if job was cancelled externally using a fresh session to avoid
        holding the worker's main transaction open."""
        from app.core.database import AsyncSessionLocal
        from app.repositories.job_repository import JobRepository

        async with AsyncSessionLocal() as session:
            repo = JobRepository(session)
            job = await repo.get_by_id(job_id)
            if job and job.status == "cancelled":
                raise asyncio.CancelledError()

    async def _execute_job(self, job: Job) -> dict[str, Any]:
        """Execute a single check job with token-independent phases first.

        Phases:
        1. public_api    — Fetch calibrations from public API (no token)
        2. protocol_scan — Scan protocol folder (no token)
        3. protocol_ocr  — Extract text from protocols (no token)
        4. partial_check — Compare protocols with public API (no token)
        5. wait_token    — Wait for LK token (if missing)
        6. lk_api        — Fetch LK details + data2 (needs token)
        7. full_check    — Run full checks with all data
        8. report        — Generate and send report
        """
        tm = get_task_manager()
        task_id = await tm.create(f"job_{job.id}_{job.year}_{job.month}")

        await self._check_cancelled(job.id)

        from app.repositories.protocol_file_repository import ProtocolFileRepository
        from app.services.arshin_service import ArshinService
        from app.services.protocol_scanner import ProtocolScanner

        arshin_service = ArshinService(self.db)
        scanner = ProtocolScanner(self.db, settings.METROCHECK_PROTOCOLS_PATH or "/protocols")
        proto_repo = ProtocolFileRepository(self.db)
        check_service = CheckService(self.db)

        stats: dict[str, Any] = {}

        # ── Phase 1: Public API ───────────────────────────────────────────
        await self._set_phase(job, "public_api", "Загрузка поверок из АРШИН (public API)...", 5, stats)

        async def _on_public_api_progress(fetched: int, total: int, saved: int, errors: int) -> None:
            pct = min(5 + int(fetched / max(total, 1) * 15), 19)
            msg = f"АРШИН: {fetched}/{total} записей, сохранено {saved} за {job.month:02d}.{job.year}"
            await self._set_phase(job, "public_api", msg, pct, stats)

        cal_result = await arshin_service.fetch_and_save_calibrations(
            job.year, job.month, progress_callback=_on_public_api_progress
        )
        total_devices = cal_result.get('saved', 0)
        stats["public_api"] = {
            "total": cal_result.get('total', 0),
            "saved": cal_result.get('saved', 0),
            "errors": cal_result.get('errors', 0),
            "status": "completed",
        }
        await self._set_phase(job, "public_api", f"Загружено {cal_result['saved']} поверок", 20, stats, total_devices=total_devices)

        # ── Phase 2: Protocol Scan ────────────────────────────────────────
        await self._set_phase(job, "protocol_scan", "Подсчёт файлов...", 24, stats)
        await self._check_cancelled(job.id)

        async def _on_scan_progress(done: int, total: int) -> None:
            pct = min(25 + int(done / max(total, 1) * 5), 29)
            msg = f"Сканирование: {done}/{total} файлов..."
            await self._set_phase(job, "protocol_scan", msg, pct, stats)

        scan_result = await scanner.scan(job.year, job.month, progress_callback=_on_scan_progress)
        stats["protocol_scan"] = {
            "found": scan_result.get('found', 0),
            "saved": scan_result.get('saved', 0),
            "errors": scan_result.get('errors', 0),
            "status": "completed",
        }
        await self._set_phase(job, "protocol_scan", f"Найдено {scan_result.get('found', 0)} файлов", 30, stats)

        # ── Phase 3: Protocol OCR ─────────────────────────────────────────
        await self._set_phase(job, "protocol_ocr", "Извлечение текста из протоколов...", 35, stats)
        await self._check_cancelled(job.id)

        # Reset all protocols to pending so we process EVERY file
        # (also clear cached OCR text so a re-run re-scans instead of reusing
        #  a stale raw_text that may miss parser/OCR fixes e.g. (cid:N) glyphs)
        protocols = await proto_repo.get_by_month(job.year, job.month)
        for p in protocols:
            p.status = "pending"
            p.raw_text = None
        await self.db.commit()

        # Refresh list after reset
        protocols = await proto_repo.get_by_month(job.year, job.month)
        extracted_count = 0
        ocr_errors = 0
        needs_ocr = protocols  # Process ALL files
        total = len(needs_ocr)

        for idx, proto in enumerate(needs_ocr):
            try:
                result = await scanner.extract_text(proto.id)
                if result.get("error"):
                    ocr_errors += 1
                else:
                    extracted_count += 1
            except Exception as e:
                ocr_errors += 1
                logger.warning("OCR failed for protocol %s: %s", proto.id, e)

            # Update progress every 5 files
            if idx % 5 == 0 or idx == total - 1:
                pct = 35 + int((idx + 1) / max(total, 1) * 15)
                await self._set_phase(job, "protocol_ocr", f"OCR: {idx + 1}/{total}...", min(pct, 50), stats)

        stats["protocol_ocr"] = {
            "total": total,
            "extracted": extracted_count,
            "errors": ocr_errors,
            "status": "completed",
        }
        await self._set_phase(job, "protocol_ocr", f"OCR: {extracted_count}/{total} обработано", 50, stats)

        # ── Phase 4: Extract data via AI ────────────────────────────────
        await self._set_phase(job, "data_extract", "Извлечение данных из протоколов через AI...", 50, stats)
        await self._check_cancelled(job.id)

        from app.models.protocol_data import ProtocolData
        from app.repositories.protocol_data_repository import ProtocolDataRepository
        from app.services.protocol_extraction_service import get_protocol_extraction_service

        proto_data_repo = ProtocolDataRepository(self.db)
        extraction_service = get_protocol_extraction_service()
        extracted = 0
        extract_errors = 0

        # Re-fetch protocols to get updated status after OCR
        protocols = await proto_repo.get_by_month(job.year, job.month)

        # Get protocols that have been scanned but not yet have data
        scanned_protocols = [p for p in protocols if p.status == "scanned"]
        logger.info("[DEBUG] data_extract: %d scanned protocols", len(scanned_protocols))

        for idx, proto in enumerate(scanned_protocols):
            try:
                text = proto.raw_text or ""
                if not text or len(text) < 50:
                    logger.info("[DEBUG] Protocol %s: text too short (%d), skipping", proto.id, len(text))
                    extract_errors += 1
                    continue

                logger.info("[DEBUG] Protocol %s: starting extraction", proto.id)
                # Use multi-pass extraction with validation
                ai_result = await extraction_service.extract(text, proto.file_name, proto.file_path)
                logger.info("[DEBUG] Protocol %s: extraction done, status=%s", proto.id, ai_result.get("status"))
                extracted_data = ai_result.get("content") or {}

                verification_date = None
                vd = extracted_data.get('verification_date')
                if vd:
                    try:
                        from datetime import datetime
                        verification_date = datetime.strptime(vd, '%Y-%m-%d').date()
                    except (ValueError, TypeError):
                        pass

                temperature = extracted_data.get('temperature')
                if temperature is not None:
                    temperature = float(str(temperature).replace(',', '.').split()[0].replace('°C', '').replace('C', ''))

                humidity = extracted_data.get('humidity')
                if humidity is not None:
                    humidity = float(str(humidity).replace('%', '').replace(',', '.').split()[0])

                pressure = extracted_data.get('pressure')
                if pressure is not None:
                    pressure = float(str(pressure).replace(',', '.').split()[0])

                manufacture_year = extracted_data.get('manufacture_year')
                if manufacture_year is not None:
                    try:
                        manufacture_year = int(manufacture_year)
                    except (ValueError, TypeError):
                        manufacture_year = None

                fields = dict(
                    protocol_number=extracted_data.get('protocol_number'),
                    device_name=extracted_data.get('device_name'),
                    device_type=extracted_data.get('device_type'),
                    serial_number=extracted_data.get('serial_number'),
                    mit_number=extracted_data.get('mit_number'),
                    manufacture_year=manufacture_year,
                    owner=extracted_data.get('owner'),
                    verification_date=verification_date,
                    verifier=extracted_data.get('verifier'),
                    temperature=temperature,
                    humidity=humidity,
                    pressure=pressure,
                    result=extracted_data.get('result'),
                    verification_method=extracted_data.get('verification_method'),
                    measurement_range=extracted_data.get('measurement_range'),
                    raw_text=text[:10000],
                    status=ai_result.get("status") or "manual_review",
                    model_used=ai_result.get("model_used") or "unknown",
                    confidence=ai_result.get("confidence") or 0.0,
                    cost=ai_result.get("cost") or 0.0,
                    attempts=ai_result.get("attempts") or 0,
                    pressure_units=extracted_data.get("pressure_units"),
                )
                existing = await proto_data_repo.get_by_protocol_file_id(proto.id)
                if existing:
                    for key, value in fields.items():
                        setattr(existing, key, value)
                else:
                    data = ProtocolData(protocol_file_id=proto.id, **fields)
                    self.db.add(data)

                # Count as extracted if we have at least serial_number or protocol_number
                if extracted_data.get('serial_number') or extracted_data.get('protocol_number'):
                    extracted += 1
                else:
                    extract_errors += 1

            except Exception as e:
                extract_errors += 1
                logger.warning("AI extraction failed for protocol %s: %s", proto.id, e)

            logger.info("[DEBUG] Protocol %s: before _set_phase in loop", proto.id)
            if idx % 2 == 0 or idx == len(scanned_protocols) - 1:
                pct = 50 + int((idx + 1) / max(len(scanned_protocols), 1) * 5)
                await self._set_phase(job, "data_extract", f"Обработка: {idx + 1}/{len(scanned_protocols)} протоколов...", min(pct, 55), stats)
            logger.info("[DEBUG] Protocol %s: after _set_phase in loop", proto.id)

        logger.info("[DEBUG] data_extract loop done, extracted=%d, errors=%d", extracted, extract_errors)
        stats["data_extract"] = {
            "total": len(scanned_protocols),
            "extracted": extracted,
            "errors": extract_errors,
            "status": "completed",
        }
        logger.info("[DEBUG] Before final data_extract _set_phase")
        await self._set_phase(job, "data_extract", f"Извлечено: {extracted}/{len(scanned_protocols)}", 55, stats)
        logger.info("[DEBUG] After final data_extract _set_phase")

        # ── Phase 5: Partial Checks (no token) ────────────────────────────
        logger.info("[DEBUG] Before partial_check _set_phase")
        await self._set_phase(job, "partial_check", "Частичная проверка (public API + протоколы)...", 55, stats)
        logger.info("[DEBUG] After partial_check _set_phase")
        await self._check_cancelled(job.id)

        logger.info("[DEBUG] Before run_partial_checks")
        partial_result = await check_service.run_partial_checks(job.year, job.month)
        logger.info("[DEBUG] After run_partial_checks: %s", partial_result)
        stats["partial_check"] = {
            "matched": partial_result.get('matched', 0),
            "mismatched": partial_result.get('mismatched', 0),
            "missing_protocols": partial_result.get('missing_protocols', 0),
            "status": "completed",
        }
        await self._set_phase(job, "partial_check", f"Частичная проверка: {partial_result.get('matched', 0)} совпадений", 57, stats)

        if job.use_lk:
            final_result = await self._execute_lk_phases(job, arshin_service, check_service, stats, total_devices, extracted_count, ocr_errors, cal_result, scan_result, partial_result)
        else:
            # No LK mode: skip waiting for token and LK data. The partial check
            # is the final check. The pipeline completes green without touching
            # the token or LK.
            stats["wait_token"] = {"status": "skipped", "waited": False}
            stats["lk_api"] = {"status": "skipped"}
            stats["full_check"] = {
                "errors": partial_result.get("mismatched", 0),
                "missing": partial_result.get("missing_protocols", 0),
                "status": "completed",
            }
            await self._set_phase(job, "wait_token", "Без ЛК — токен не требуется", 60, stats)
            await self._set_phase(job, "lk_api", "Без ЛК — данные ЛК пропущены", 70, stats)
            await self._set_phase(job, "full_check", "Проверка завершена (без ЛК)", 95, stats, processed_devices=total_devices)

            final_result = {
                "public_api": cal_result,
                "protocol_scan": scan_result,
                "protocol_ocr": {"extracted": extracted_count, "errors": ocr_errors},
                "partial_check": partial_result,
                "full_check": {
                    "errors": partial_result.get("mismatched", 0),
                    "missing": partial_result.get("missing_protocols", 0),
                    "warnings": 0,
                    "run_id": None,
                },
                "use_lk": False,
            }

        # ── Phase 8: Report ───────────────────────────────────────────────
        await self._set_phase(job, "report", "Формирование отчета...", 98, stats)
        await self._check_cancelled(job.id)

        stats["report"] = {"status": "completed"}
        await self._set_phase(job, "report", "Готово!", 100, stats)

        return final_result

    async def _execute_lk_phases(
        self,
        job: Job,
        arshin_service: Any,
        check_service: CheckService,
        stats: dict,
        total_devices: int,
        extracted_count: int,
        ocr_errors: int,
        cal_result: dict,
        scan_result: dict,
        partial_result: dict,
    ) -> dict[str, Any]:
        """Execute the LK-dependent pipeline phases (token wait, LK API, full checks)."""
        # ── Phase 5: Wait for token ───────────────────────────────────────
        await self._check_cancelled(job.id)
        # Use the same client as ArshinService: the client that waits for the
        # token must be the one that later makes LK requests. Otherwise the
        # waiter consumes the token file, and the service client waits forever
        # for another file (job stuck at "ЛК АРШИН 0/...") .
        client = arshin_service.client
        if not client.bearer_token:
            await self._set_phase(job, "wait_token", "Ожидание токена ЛК АРШИН...", 55, stats)
            await self._wait_for_token(job, client)
            stats["wait_token"] = {"status": "completed", "waited": True}
        else:
            stats["wait_token"] = {"status": "completed", "waited": False}

        # ── Phase 6: LK API ───────────────────────────────────────────────
        await self._set_phase(job, "lk_api", "ЛК АРШИН: подготовка", 60, stats)
        await self._check_cancelled(job.id)

        async def lk_progress(done: int, total: int, updated: int) -> None:
            try:
                percent = 60 + int(10 * done / total) if total else 60
                percent = min(percent, 70)
                await self._set_phase(
                    job,
                    "lk_api",
                    f"ЛК АРШИН {done}/{total}",
                    percent,
                    stats,
                )
            except Exception as exc:
                logger.warning("Failed to update LK progress: %s", exc)

        async def lk_cancel_check() -> None:
            await self._check_cancelled(job.id)

        lk_result = await arshin_service.fetch_lk_details(
            job.year,
            job.month,
            progress_callback=lk_progress,
            cancel_check=lk_cancel_check,
        )
        stats["lk_details"] = {
            "total": lk_result.get('total', 0),
            "updated": lk_result.get('updated', 0),
            "errors": lk_result.get('errors', 0),
            "status": "completed",
        }
        await self._set_phase(job, "lk_api", "ЛК АРШИН: готово", 70, stats, processed_devices=total_devices // 3)

        async def data2_progress(done: int, total: int, updated: int) -> None:
            try:
                percent = 75 + int(5 * done / total) if total else 75
                percent = min(percent, 80)
                await self._set_phase(
                    job,
                    "lk_api",
                    f"ЛК АРШИН: доп. данные {done}/{total}",
                    percent,
                    stats,
                )
            except Exception as exc:
                logger.warning("Failed to update LK data2 progress: %s", exc)

        await self._set_phase(job, "lk_api", "ЛК АРШИН: доп. данные", 75, stats)

        data2_result = await arshin_service.fetch_lk_data2(
            job.year,
            job.month,
            progress_callback=data2_progress,
            cancel_check=lk_cancel_check,
        )
        stats["lk_data2"] = {
            "total": data2_result.get('total', 0),
            "updated": data2_result.get('updated', 0),
            "errors": data2_result.get('errors', 0),
            "status": "completed",
        }
        await self._set_phase(job, "lk_api", "ЛК АРШИН: готово", 80, stats, processed_devices=total_devices * 2 // 3)

        # ── Phase 7: Full Checks ──────────────────────────────────────────
        await self._set_phase(job, "full_check", "Полная проверка с данными ЛК...", 85, stats)
        await self._check_cancelled(job.id)

        check_result = await check_service.run_checks(job.year, job.month)
        if check_result.get("run_id"):
            job.check_run_id = check_result["run_id"]
            await self.db.commit()

        stats["full_check"] = {
            "errors": check_result.get('errors', 0),
            "warnings": check_result.get('warnings', 0),
            "missing": check_result.get('missing', 0),
            "status": "completed",
        }
        await self._set_phase(job, "full_check", f"Проверка: {check_result.get('errors', 0)} ошибок, {check_result.get('warnings', 0)} предупр.", 95, stats, processed_devices=total_devices)

        return {
            "public_api": cal_result,
            "protocol_scan": scan_result,
            "protocol_ocr": {"extracted": extracted_count, "errors": ocr_errors},
            "partial_check": partial_result,
            "lk_details": lk_result,
            "lk_data2": data2_result,
            "full_check": check_result,
            "use_lk": True,
        }

    async def _set_phase(
        self,
        job: Job,
        phase: str,
        progress: str,
        percent: int,
        stats: dict,
        total_devices: int | None = None,
        processed_devices: int | None = None,
    ) -> None:
        """Update job phase and stats using a fresh session to avoid
        concurrent use of the shared queue service session."""
        from app.core.database import AsyncSessionLocal
        from app.repositories.job_repository import JobRepository

        stats_json = json.dumps(stats, ensure_ascii=False, default=str)
        async with AsyncSessionLocal() as session:
            repo = JobRepository(session)
            await repo.update_status(
                job.id,
                status="running",
                progress=progress,
                progress_percent=percent,
                phase_stats=stats_json,
                current_phase=phase,
                total_devices=total_devices if total_devices is not None else job.total_devices,
                processed_devices=processed_devices if processed_devices is not None else job.processed_devices,
            )
            await session.commit()

    async def _wait_for_token(self, job: Job, client: ArshinClient) -> None:
        """Wait for token and update job status.

        Sends an alert immediately when the token is missing, then waits
        indefinitely until a fresh token appears. A second alert is sent
        when the token is received and work resumes.
        """
        await self.repo.update_status(
            job.id,
            status="running",
            progress="Токен ЛК Аршин истек, ожидание обновления...",
            progress_percent=job.progress_percent,
        )
        job.waiting_for_token = True
        await self.db.commit()

        # Send alert immediately, but only once per wait episode
        await self._send_token_expired_alert(job)

        # Wait for a fresh token, checking periodically for cancellation
        token = None
        while token is None:
            token = await client._request_new_token(timeout=10)
            if token is None:
                await self._check_cancelled(job.id)

        job.waiting_for_token = False
        await self.db.commit()

        await self.repo.update_status(
            job.id,
            status="running",
            progress="Токен получен, продолжение работы...",
            progress_percent=job.progress_percent,
        )

        # Notify that work has resumed
        await self._send_token_resumed_alert(job)

    async def _send_token_expired_alert(self, job: Job) -> None:
        """Gather info and send email alert about expired token (once)."""
        try:
            from app.repositories.email_repository import EmailRepository
            from app.repositories.protocol_file_repository import ProtocolFileRepository

            email_repo = EmailRepository(self.db)
            recipients = [e.email for e in await email_repo.get_all()]
            if not recipients:
                return

            # Avoid duplicate alerts for the same job
            if getattr(job, "token_alert_sent", False):
                return

            proto_repo = ProtocolFileRepository(self.db)
            protocols = await proto_repo.get_by_month(job.year, job.month)
            total_protocols = len(protocols)
            processed_protocols = sum(
                1 for p in protocols if p.status not in (None, "pending")
            )

            pending_jobs = await self.repo.list_by_status("pending")
            queue_months = sorted(
                {(j.year, j.month) for j in pending_jobs},
                key=lambda x: (x[0], x[1]),
            )

            sent = await self.email.send_token_expired_alert(
                recipients=recipients,
                year=job.year,
                month=job.month,
                total_protocols=total_protocols,
                processed_protocols=processed_protocols,
                queue_months=queue_months,
            )
            if sent:
                job.token_alert_sent = True
                await self.db.commit()
                logger.info("Token expired alert sent for job %s", job.id)
            else:
                logger.warning("Token expired alert was not sent for job %s", job.id)
        except Exception as e:
            logger.error("Failed to send token expired alert: %s", e)

    async def _send_token_resumed_alert(self, job: Job) -> None:
        """Send email alert that token was received and check resumed."""
        try:
            from app.repositories.email_repository import EmailRepository

            email_repo = EmailRepository(self.db)
            recipients = [e.email for e in await email_repo.get_all()]
            if not recipients:
                return

            sent = await self.email.send_token_resumed_alert(
                recipients=recipients,
                year=job.year,
                month=job.month,
            )
            if sent:
                logger.info("Token resumed alert sent for job %s", job.id)
            else:
                logger.warning("Token resumed alert was not sent for job %s", job.id)
        except Exception as e:
            logger.error("Failed to send token resumed alert: %s", e)

    async def _send_report(self, job: Job, result: dict[str, Any]) -> None:
        """Send email report after completion using a fresh session for report
        generation so long-running Excel creation does not hold the worker's
        main transaction."""
        from app.core.database import AsyncSessionLocal
        from app.repositories.email_repository import EmailRepository
        from app.services.report_service import ReportService

        report_email = None
        report_path = None
        total_calibrations = 0
        total_errors = 0
        total_warnings = 0
        total_missing = 0
        async with AsyncSessionLocal() as session:
            email_repo = EmailRepository(session)
            # Автоотправка — только тем адресатам, у кого включён личный флаг
            recipients = await email_repo.get_auto_send_emails()
            if recipients:
                report_email = ", ".join(recipients)

            try:
                report_service = ReportService(session)
                report_result = await report_service.generate_interim_report(
                    job.year, job.month, job_id=job.id, use_lk=job.use_lk
                )
                report_path = report_result.get("file_path")
                total_calibrations = report_result.get("total_calibrations", 0)
                # Цифры в теле письма берутся из отчёта, чтобы совпадать со вложенным Excel
                total_errors = report_result.get("error_count", 0)
                total_warnings = report_result.get("warning_count", 0)
                total_missing = report_result.get("missing_protocols", 0)
            except Exception as e:
                logger.error("[Email] Failed to generate report: %s", e)

        if not report_email:
            logger.info(
                "Auto report sending: нет адресатов с включённой автоотправкой — "
                "отчёт для job %s (%02d.%s) сформирован, письмо не отправлено",
                job.id, job.month, job.year,
            )
            return

        sent = await self.email.send_check_report(
            year=job.year,
            month=job.month,
            total_devices=total_calibrations,
            errors=total_errors,
            warnings=total_warnings,
            missing=total_missing,
            check_run_id=job.check_run_id or 0,
            report_path=report_path,
            recipient_email=report_email,
        )

        job.email_sent = sent
        if not sent:
            logger.warning(
                "Report email was NOT sent for job %s (%02d.%s)",
                job.id, job.month, job.year,
            )
        await self.db.commit()

    async def cancel_job(self, job_id: int, db: AsyncSession | None = None) -> bool:
        """Cancel a pending or running job."""
        from app.repositories.job_repository import JobRepository
        repo = JobRepository(db or self.db)
        job = await repo.get_by_id(job_id)
        if not job:
            return False

        if job.status == "running":
            if self._current_task:
                self._current_task.cancel()
            else:
                # API instances do not share the worker's task; use the singleton
                # to cancel the actual running worker.
                with contextlib.suppress(Exception):
                    singleton = get_queue_service()
                    if singleton._current_task and not singleton._current_task.done():
                        singleton._current_task.cancel()
            job.status = "cancelled"
            job.progress = "Cancelled"
            job.completed_at = datetime.utcnow()
            await (db or self.db).commit()
            return True

        if job.status == "pending":
            return await repo.cancel_job(job_id)

        return False

    async def pause_job(self, job_id: int) -> bool:
        """Pause a pending job."""
        return await self.repo.pause_job(job_id)

    async def resume_job(self, job_id: int) -> bool:
        """Resume a paused job."""
        return await self.repo.resume_job(job_id)

    async def get_queue_status(self) -> dict[str, Any]:
        """Get current queue status with device progress."""
        running = await self.repo.get_running()
        pending = await self.repo.list_by_status("pending")
        paused = await self.repo.list_by_status("paused")
        recent = await self.repo.list_all(limit=10)

        return {
            "running": self._job_to_dict(running) if running else None,
            "pending": [self._job_to_dict(j) for j in pending],
            "paused": [self._job_to_dict(j) for j in paused],
            "recent": [self._job_to_dict(j) for j in recent],
        }

    @staticmethod
    def _job_to_dict(job: Job) -> dict[str, Any]:
        return {
            "id": job.id,
            "year": job.year,
            "month": job.month,
            "job_type": job.job_type,
            "status": job.status,
            "priority": job.priority,
            "progress": job.progress,
            "progress_percent": job.progress_percent,
            "total_devices": job.total_devices,
            "processed_devices": job.processed_devices,
            "current_device": job.current_device,
            "created_at": iso_utc(job.created_at),
            "started_at": iso_utc(job.started_at),
            "completed_at": iso_utc(job.completed_at),
            "triggered_by": job.triggered_by,
            "check_run_id": job.check_run_id,
            "error_message": job.error_message,
            "waiting_for_token": job.waiting_for_token,
            "email_sent": job.email_sent,
            "use_lk": job.use_lk,
            "phase_stats": job.phase_stats,
            "current_phase": job.current_phase,
        }


_queue_service_instance: JobQueueService | None = None


def get_queue_service(db: AsyncSession | None = None) -> JobQueueService:
    """Get a queue service instance.

    If a db session is provided, return a dedicated instance bound to that
    session (used by API endpoints). Otherwise fall back to the worker/scheduler
    singleton initialized at startup.
    """
    if db is not None:
        return JobQueueService(db)
    global _queue_service_instance
    if _queue_service_instance is not None:
        return _queue_service_instance
    raise RuntimeError("Queue service not initialized. Call init_queue_service(db) first.")


def init_queue_service(db: AsyncSession) -> JobQueueService:
    global _queue_service_instance
    _queue_service_instance = JobQueueService(db)
    return _queue_service_instance
