"""Health check endpoint."""

from fastapi import APIRouter

from app.services.health_monitor import get_health_monitor

router = APIRouter()


@router.get("/health")
async def health_check():
    """Full system health check."""
    monitor = get_health_monitor()
    health = await monitor.check_all()
    
    # Overall status: expired/waiting token is a warning, not a failure.
    fatal = [
        key for key, value in health.items()
        if isinstance(value, dict) and value.get("status") in ("error", "unreachable")
    ]
    warnings = [
        key for key, value in health.items()
        if isinstance(value, dict) and value.get("status") in ("expired", "waiting")
    ]

    return {
        "status": "degraded" if fatal else "ok",
        "service": "metroCheck-backend",
        "systems": health,
        "warnings": warnings,
    }


@router.get("/health/live")
async def health_check_live():
    """Liveness probe — fast check that backend is running."""
    return {"status": "ok", "service": "metroCheck-backend"}
