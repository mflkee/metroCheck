"""Справочник типов СИ (ОТ) из публичного API АРШИН → PostgreSQL.

Храним только то, что нужно правилам: наименование, обозначение, срок действия,
межповерочные интервалы и методики. Обновляется по требованию (sync) и во время
проверки — для типов, которых ещё нет в базе.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.precheck import ArshinMeth, ArshinMod, ArshinMpi, ArshinType
from app.services.precheck.common import iso

# не более ~2 запросов/сек — ограничение публичного API
_MIN_INTERVAL = 0.55
_lock = asyncio.Lock()
_last_request = 0.0


class ArshinApi:
    """Минимальный клиент eAPI: карточка типа по номеру."""

    def __init__(self, base_url: str | None = None, timeout: float = 30.0) -> None:
        self.base_url = (base_url or settings.ARSHIN_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.requests = 0

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict | None = None) -> dict:
        global _last_request
        async with _lock:
            delta = asyncio.get_running_loop().time() - _last_request
            if delta < _MIN_INTERVAL:
                await asyncio.sleep(_MIN_INTERVAL - delta)
            _last_request = asyncio.get_running_loop().time()
        self.requests += 1
        for attempt in range(3):
            try:
                resp = await client.get(f"{self.base_url}/{path}", params=params,
                                        timeout=self.timeout)
                if resp.status_code == 429 or resp.status_code >= 500:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPError:
                if attempt == 2:
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))
        return {}

    async def type_card(self, client: httpx.AsyncClient, ot: str) -> dict | None:
        # The public API occasionally returns 200 with an empty result under
        # load even though the type exists. Retry before declaring "not found".
        items: list[dict] = []
        for attempt in range(2):
            found = await self._get(client, "mit", {"number": ot, "rows": 3})
            items = (found.get("result") or {}).get("items") or []
            if items:
                break
            if attempt == 0:
                await asyncio.sleep(1.0)
        if not items:
            return None
        uuid = items[0].get("mit_uuid")
        card = await self._get(client, f"mit/{uuid}") if uuid else {}
        general = card.setdefault("general", {})
        general.setdefault("mit_uuid", uuid)
        general.setdefault("number", items[0].get("number"))
        general.setdefault("title", items[0].get("title"))
        general.setdefault("notation", items[0].get("notation"))
        return card

    async def find_by_title(
        self, client: httpx.AsyncClient, title: str, notation: str,
    ) -> list[dict]:
        """Найти в АРШИН типы с тем же наименованием и обозначением."""
        if not title or not notation:
            return []
        found = await self._get(
            client, "mit", {"title": title, "notation": notation, "rows": 50})
        return (found.get("result") or {}).get("items") or []


def _notation(value: object) -> str | None:
    if isinstance(value, list):
        return "; ".join(str(x) for x in value) or None
    return str(value) if value else None


def _card_fields(card: dict) -> dict:
    g = card.get("general") or {}
    spec_url = next((s.get("doc_url") for s in card.get("spec") or [] if s.get("doc_url")), None)
    return {
        "ot": (g.get("number") or "").strip(),
        "mit_uuid": g.get("mit_uuid"),
        "title": g.get("title"),
        "notation": _notation(g.get("notation")),
        "valid_to": iso(g.get("valid_to")),
        "spec_url": spec_url,
    }


async def save_type(session: AsyncSession, card: dict, source: str | None = None) -> str | None:
    """Записать карточку типа в справочник (заменяя интервалы и методики)."""
    fields = _card_fields(card)
    ot = fields["ot"]
    if not ot:
        return None
    row = await session.get(ArshinType, ot)
    if row is None:
        row = ArshinType(ot=ot)
        session.add(row)
    row.mit_uuid = fields["mit_uuid"]
    row.title = fields["title"]
    row.notation = fields["notation"]
    row.valid_to = fields["valid_to"]
    row.spec_url = fields["spec_url"]
    row.source = source or row.source
    row.updated_at = datetime.utcnow()

    await session.execute(delete(ArshinMpi).where(ArshinMpi.ot == ot))
    for mpi in card.get("mpi") or []:
        session.add(ArshinMpi(
            ot=ot,
            months=mpi.get("mpi"),
            parameter=(mpi.get("parameter") or "").strip() or None,
            valid_from=iso(mpi.get("valid_from")),
            valid_to=iso(mpi.get("valid_to")),
        ))
    await session.execute(delete(ArshinMeth).where(ArshinMeth.ot == ot))
    for meth in card.get("meth") or []:
        session.add(ArshinMeth(
            ot=ot,
            title=meth.get("title"),
            dec_num=meth.get("dec_num"),
            valid_from=iso(meth.get("valid_from")),
            valid_to=iso(meth.get("valid_to")),
        ))
    return ot


async def load_types(session: AsyncSession, ots: list[str]) -> dict[str, dict]:
    """Достать из базы карточки типов в виде, пригодном для правил."""
    if not ots:
        return {}
    result: dict[str, dict] = {}
    rows = (await session.execute(select(ArshinType).where(ArshinType.ot.in_(ots)))).scalars()
    types = {r.ot: r for r in rows}
    if not types:
        return {}
    mpi_rows = (await session.execute(select(ArshinMpi).where(ArshinMpi.ot.in_(types)))).scalars()
    meth_rows = (await session.execute(select(ArshinMeth).where(ArshinMeth.ot.in_(types)))).scalars()
    for t in types.values():
        result[t.ot] = {
            "ot": t.ot,
            "title": t.title,
            "notation": t.notation,
            "valid_to": t.valid_to,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            "mpi": [],
            "meth": [],
            "mods": [],
            "aliases": [],
        }
    for m in mpi_rows:
        result[m.ot]["mpi"].append({
            "months": m.months,
            "parameter": m.parameter,
            "valid_from": m.valid_from,
            "valid_to": m.valid_to,
        })
    for m in meth_rows:
        result[m.ot]["meth"].append({
            "title": m.title,
            "dec_num": m.dec_num,
            "valid_from": m.valid_from,
            "valid_to": m.valid_to,
        })
    mod_rows = (await session.execute(
        select(ArshinMod).where(ArshinMod.ot.in_(types)))).scalars()
    for mod in mod_rows:
        result[mod.ot]["mods"].append(mod.name)
    for card in result.values():
        card["mpi"].sort(key=lambda x: (x["months"] is None, x["months"] or 0))
    return result


async def sync_types(
    session: AsyncSession,
    ots: list[str],
    limit: int | None = None,
    source: str = "sync",
) -> dict[str, int]:
    """Дотянуть справочник по списку ОТ. Возвращает статистику."""
    stats = {
        "requested": len(ots), "saved": 0, "not_found": 0, "errors": 0,
        "not_found_ots": [], "error_ots": [],
    }
    todo = [ot for ot in dict.fromkeys(o.strip() for o in ots) if ot]
    if limit:
        todo = todo[:limit]
    api = ArshinApi()
    async with httpx.AsyncClient(headers={"User-Agent": "metroCheck-precheck/1.0"}) as client:
        for ot in todo:
            try:
                card = await api.type_card(client, ot)
            except httpx.HTTPError:
                stats["errors"] += 1
                stats["error_ots"].append(ot)
                continue
            if not card:
                stats["not_found"] += 1
                stats["not_found_ots"].append(ot)
                continue
            if await save_type(session, card, source=source):
                stats["saved"] += 1
        await session.commit()
    stats["requests"] = api.requests
    return stats


def _is_stale(card: dict, ttl_days: int, now: datetime) -> bool:
    """Карточка устарела, если обновлялась раньше, чем ttl_days назад."""
    if ttl_days <= 0:
        return False
    updated = card.get("updated_at")
    if not updated:
        return True
    try:
        stamp = datetime.fromisoformat(updated)
    except ValueError:
        return True
    return (now - stamp).days >= ttl_days


async def ensure_types(
    session: AsyncSession,
    ots: list[str],
    limit: int = 40,
    ttl_days: int = 7,
) -> tuple[dict[str, dict], dict[str, int]]:
    """Достать карточки типов, обновив отсутствующие и устаревшие (TTL).

    Справочник из АРШИН догружается всегда: отдельного выключателя у проверки нет.
    Возвращает (карточки, статистика обновления). TTL нужен, чтобы замечать
    изменения в описании типа — например, новую редакцию методики поверки.
    """
    known = await load_types(session, ots)
    now = datetime.utcnow()
    missing = [ot for ot in ots if ot and ot not in known]
    stale = [ot for ot, card in known.items() if _is_stale(card, ttl_days, now)]
    # Сначала закрываем пробелы: без карточки типа проверять нечего.
    missing_todo = missing[:limit]
    skipped_missing = missing[limit:]
    remaining = max(0, limit - len(missing_todo))
    stale_todo = stale[:remaining]
    todo = list(dict.fromkeys(missing_todo + stale_todo))
    stats = {
        "missing": len(missing), "stale": len(stale), "refreshed": 0,
        "not_found_ots": [], "error_ots": [], "skipped_missing": skipped_missing,
    }
    if not todo:
        return known, stats

    synced = await sync_types(session, todo, source="auto: проверка пачки (TTL)")
    stats["refreshed"] = synced.get("saved", 0)
    stats["not_found_ots"] = synced.get("not_found_ots", [])
    stats["error_ots"] = synced.get("error_ots", [])
    return await load_types(session, ots), stats


async def load_family(session: AsyncSession, ots: list[str]) -> dict[str, dict]:
    """Загрузить из базы все типы той же основы, что и ОТ из пачки.

    Нужно для подсказок о переутверждении и для проверки, что тип утверждён
    не позже года выпуска прибора.
    """
    bases = sorted({ot.split("-", 1)[0] for ot in ots if "-" in ot})
    if not bases:
        return {}
    rows = (await session.execute(
        select(ArshinType.ot).where(
            or_(*[ArshinType.ot.like(f"{base}-%") for base in bases]))
    )).scalars()
    family_ots = sorted({str(ot) for ot in rows} - set(ots))
    if not family_ots:
        return {}
    return await load_types(session, family_ots)


async def discover_family(
    session: AsyncSession,
    cards: dict[str, dict],
    ots: set[str],
    limit: int = 12,
) -> dict[str, dict]:
    """Дозагрузить из АРШИН типы-родственники по наименованию и обозначению.

    Это нужно, только если в базе ещё нет нового/старого ОТ того же типа.
    Возвращает минимальные карточки (ОТ, название, обозначение, срок действия).
    """
    todo = [ot for ot in sorted(ots) if ot in cards][:limit]
    if not todo:
        return {}
    api = ArshinApi()
    out: dict[str, dict] = {}
    async with httpx.AsyncClient(headers={"User-Agent": "metroCheck-precheck/1.0"}) as client:
        for ot in todo:
            card = cards.get(ot) or {}
            try:
                items = await api.find_by_title(
                    client, str(card.get("title") or ""), str(card.get("notation") or ""))
            except httpx.HTTPError:
                continue
            for item in items:
                number = str(item.get("number") or "").strip()
                if not number or number in cards or number in out:
                    continue
                out[number] = {
                    "ot": number,
                    "title": item.get("title"),
                    "notation": item.get("notation"),
                    "valid_to": iso(item.get("valid_to")),
                    "updated_at": None,
                    "mpi": [],
                    "meth": [],
                    "mods": [],
                    "aliases": [],
                }
    return out


async def lookup_types(session: AsyncSession, ots: list[str]) -> list[dict]:
    """Показать карточки типов СИ из АРШИН: ОТ, срок, МПИ, методики, модификации.

    Карточки заодно сохраняются в справочник, чтобы следующая проверка пачки
    сразу видела актуальные МПИ и методики. Модификации берутся из уже
    собранного справочника (они извлекаются из PDF описаний типов).
    """
    todo = [ot for ot in dict.fromkeys((ot or "").strip() for ot in ots) if ot]
    api = ArshinApi()
    results: list[dict] = []
    async with httpx.AsyncClient(headers={"User-Agent": "metroCheck-precheck/1.0"}) as client:
        for ot in todo:
            item: dict = {
                "ot": ot,
                "status": "ok",
                "title": None,
                "notation": None,
                "valid_to": None,
                "spec_url": None,
                "mpi": [],
                "meth": [],
                "mods": [],
            }
            try:
                card = await api.type_card(client, ot)
            except httpx.HTTPError:
                item["status"] = "error"
                results.append(item)
                continue
            if not card:
                item["status"] = "not_found"
                results.append(item)
                continue
            if not await save_type(session, card, source="lookup"):
                item["status"] = "not_found"
                results.append(item)
                continue
            fields = _card_fields(card)
            item.update({
                "title": fields["title"],
                "notation": fields["notation"],
                "valid_to": fields["valid_to"],
                "spec_url": fields["spec_url"],
                "mpi": [
                    {
                        "months": m.get("mpi"),
                        "parameter": (m.get("parameter") or "").strip() or None,
                        "valid_from": iso(m.get("valid_from")),
                        "valid_to": iso(m.get("valid_to")),
                    }
                    for m in (card.get("mpi") or [])
                ],
                "meth": [
                    {
                        "title": m.get("title"),
                        "dec_num": m.get("dec_num"),
                        "valid_from": iso(m.get("valid_from")),
                        "valid_to": iso(m.get("valid_to")),
                    }
                    for m in (card.get("meth") or [])
                ],
            })
            mod_rows = (await session.execute(
                select(ArshinMod).where(ArshinMod.ot == ot))).scalars()
            item["mods"] = sorted({m.name for m in mod_rows})
            results.append(item)
    await session.commit()
    return results


async def sync_mods(
    session: AsyncSession,
    ots: list[str] | None = None,
    limit: int = 50,
) -> dict[str, int]:
    """Скачать описания типов и обновить справочник модификаций."""
    from app.services.precheck.specs import sync_mods_for_type

    stats = {"requested": 0, "saved": 0, "no_spec": 0, "errors": 0}
    if ots:
        missing = [ot for ot in ots if await session.get(ArshinType, ot) is None]
        if missing:
            await sync_types(session, missing, limit=len(missing), source="mods")
    query = select(ArshinType).where(ArshinType.spec_url.is_not(None))
    if ots:
        query = query.where(ArshinType.ot.in_(ots))
    types = list((await session.execute(query.limit(limit))).scalars())
    stats["requested"] = len(types)
    async with httpx.AsyncClient(headers={"User-Agent": "metroCheck-precheck/1.0"}) as client:
        for row in types:
            result = await sync_mods_for_type(session, row.ot, row.spec_url or "", client)
            if result["error"]:
                if "не найдены" in result["error"]:
                    stats["no_spec"] += 1
                else:
                    stats["errors"] += 1
            else:
                stats["saved"] += result["saved"]
            await session.commit()
    return stats
