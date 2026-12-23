"""Правила проверки пачки перед загрузкой в АРШИН.

Правило — функция(record, ctx) -> list[Issue]. Набор расширяется добавлением функции
в RULES. Все правила выполняются всегда: отдельного «упрощённого» режима нет,
обязательные поля, условия среды, МПИ, ОТ, методика, модификации, даты, дубли и
сверка с АРШИН проверяются в каждом запуске.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from app.services.precheck.common import (
    empty,
    levenshtein,
    meth_core,
    mpi_valid_until,
    norm_condition,
    norm_number,
    norm_text,
    used_months,
)

ERROR, WARNING, INFO = "ошибка", "предупреждение", "инфо"

# Колонки, в которых может быть эталон (шаблон МКАИР и книга контрагента)
ETALON_FIELDS = ("etalons", "etalons_order", "etalons_noorder", "etalons_gpe")


def _has_etalons(r: dict) -> bool:
    return any(not empty(r.get(key)) for key in ETALON_FIELDS)


def _has_gso(r: dict) -> bool:
    return not empty(r.get("etalons_gso"))


def _has_si(r: dict) -> bool:
    return not empty(r.get("mis"))


def _is_gas_type(r: dict, card: dict | None = None) -> bool:
    """Эвристика «газовое СИ»: тип, модификация, методика."""
    parts = (
        (card or {}).get("title"), (card or {}).get("notation"),
        r.get("mitype_title"), r.get("modification"), r.get("doc_title"),
    )
    text = " ".join(str(part or "") for part in parts).lower()
    return any(word in text for word in ("газ", "газоанализ", "газосигнализатор",
                                         "хроматограф"))


def ru_date(value: object) -> str:
    """ISO-дата → ДД.ММ.ГГГГ для сообщений."""
    if not value:
        return "—"
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return str(value)


@dataclass
class Issue:
    row: int
    column: str
    level: str
    rule: str
    message: str
    hint: str = ""
    file: str = ""


@dataclass
class Context:
    """Данные для правил: справочник типов, условия по датам, настройки."""

    types: dict[str, dict] = field(default_factory=dict)
    previous: dict[tuple[str, str], list[dict]] = field(default_factory=dict)
    published: dict[str, dict] = field(default_factory=dict)
    # свидетельства, найденные в ЛК АРШИН (когда есть токен): docnum -> запись
    lk_published: dict[str, dict] = field(default_factory=dict)
    # записи АРШИН, найденные по ссылке/ID из строки: vri_id -> запись
    existing_records: dict[str, dict] = field(default_factory=dict)
    # все записи АРШИН по прибору: (ОТ, нормализованный заводской №) -> записи
    arshin_records: dict[tuple[str, str], list[dict]] = field(default_factory=dict)
    conditions_by_date: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    # нерабочие дни по производственному календарю: iso-дата → описание
    nonworking_days: dict[str, str] = field(default_factory=dict)
    calendar_failed_years: set[int] = field(default_factory=set)
    # что именно не получилось загрузить из справочника АРШИН
    reference_failed: set[str] = field(default_factory=set)
    reference_not_found: set[str] = field(default_factory=set)
    mpi_mode: str = "strict"
    ot_expired: str = "warning"
    ot_expired_renewed: str = ""
    allowed_ciphers: set[str] = field(default_factory=set)
    today: str = ""
    batch_index: dict[tuple[str, str], list[int]] = field(default_factory=dict)
    # сколько раз модификация встречается в этой же пачке: (ОТ, нормализованное имя)
    mod_usage: dict[tuple[str, str], int] = field(default_factory=dict)
    # ОТ → более позднее утверждение того же типа (переутверждение)
    successors: dict[str, tuple[str, str]] = field(default_factory=dict)
    # ОТ → предыдущие утверждения того же типа (для проверки года выпуска)
    predecessors: dict[str, list[dict]] = field(default_factory=dict)


# --------------------------------------------------------------- правила
def rule_required(r: dict, ctx: Context) -> list[Issue]:
    out: list[Issue] = []
    checks = [
        ("ot", "ОТ (обозначение СИ)", "Не указан номер типа СИ.",
         "без номера типа запись не импортируется в АРШИН"),
        ("vrf_date", "Дата поверки", "Не указана дата поверки.",
         "по дате считается срок действия"),
        ("vrf_type", "Вид поверки",
         "Не указан вид поверки: 1 — первичная, 2 — периодическая.",
         "поле обязательно для XML"),
        ("owner", "Владелец СИ", "Не указан владелец СИ.",
         "поле miOwner обязательно для XML"),
        ("sign_cipher", "Шифр клейма", "Не указан шифр клейма.",
         "поле signCipher обязательно для XML"),
        ("doc_title", "Методика поверки", "Не указана методика поверки.",
         "поле docTitle обязательно для XML"),
        ("verifier", "Поверитель",
         "Не указан поверитель (ФИО).",
         "поле metrologist: без него в АРШИН не попадёт ФИО поверителя, "
         "а выгрузка для ФСА останется без поверителя"),
    ]
    for key, col, message, hint in checks:
        if empty(r.get(key)):
            out.append(Issue(r["row"], col, ERROR, "обязательное поле", message, hint))
    if empty(r.get("mi_number")) and empty(r.get("inventory_number")):
        out.append(Issue(r["row"], "Заводской/Инвентарный номер", ERROR, "обязательное поле",
                         "Нет ни заводского, ни инвентарного номера.",
                         "нужен хотя бы один из них, иначе прибор не идентифицировать"))
    if not (_has_etalons(r) or _has_si(r) or _has_gso(r)):
        out.append(Issue(r["row"], "Средства поверки", ERROR, "обязательное поле",
                         "Не указаны средства поверки: эталоны, СИ или ГСО.",
                         "заполните хотя бы одну из колонок: эталоны, СИ, ГСО"))
    for key, col in (("temperature", "Температура"), ("pressure", "Давление"),
                     ("humidity", "Влажность")):
        if empty(r.get(key)):
            out.append(Issue(r["row"], col, ERROR, "обязательное поле",
                             f"Не указано значение: {col.lower()}.",
                             "условия поверки обязательны для XML"))
    return out


def _parse_year_built(value: object) -> tuple[int, int | None, int | None] | None:
    """Разобрать год/дату изготовления: «2010», «2010-05-12», «12.05.2010»."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]

    match = re.match(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})", text)
    if match:
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    match = re.match(r"^(\d{1,2})[./](\d{1,2})[./](\d{4})", text)
    if match:
        return int(match.group(3)), int(match.group(2)), int(match.group(1))

    match = re.match(r"^(\d{4})(?:[-./](\d{1,2}))?", text)
    if match:
        month = int(match.group(2)) if match.group(2) else None
        return int(match.group(1)), month, None

    match = re.search(r"(\d{4})", text)
    if match:
        return int(match.group(1)), None, None
    return None


def manufactured_year(value: object) -> int | None:
    """Год изготовления из значения колонки «Год выпуска»."""
    parts = _parse_year_built(value)
    return parts[0] if parts else None


def ot_approval_year(ot: str, today: str | None = None) -> int | None:
    """Год утверждения типа из номера ОТ вида «32854-13» (2013)."""
    match = re.match(r"^\d+-(\d{2})$", (ot or "").strip())
    if not match:
        return None
    yy = int(match.group(1))
    current = int(today[:4]) if today and str(today)[:4].isdigit() else date.today().year
    return 2000 + yy if yy <= current % 100 + 1 else 1900 + yy


def _manufactured_before(year_built: object, valid_to: str) -> bool | None:
    """True — СИ изготовлено до окончания действия типа; False — после.

    None — год/дата не указаны, не разобраны или год совпадает с годом
    окончания, а точной даты изготовления нет.
    """
    parts = _parse_year_built(year_built)
    if not parts:
        return None
    year, month, day = parts
    try:
        expiry = date.fromisoformat(str(valid_to)[:10])
    except ValueError:
        return None

    if year != expiry.year:
        return year < expiry.year

    if month and day:
        try:
            built = date(year, month, day)
        except ValueError:
            return None
        return built <= expiry

    if month:
        if month != expiry.month:
            return month < expiry.month
        return None

    # Только год и он совпадает с годом окончания — без точной даты
    # нельзя утверждать, что прибор выпущен до окончания действия типа.
    return None


def rule_means(r: dict, ctx: Context) -> list[Issue]:
    """Наличие эталонов, СИ и ГСО в соответствующих колонках."""
    etalons = _has_etalons(r)
    si = _has_si(r)
    gso = _has_gso(r)
    out = [Issue(
        r["row"],
        "Средства поверки",
        INFO,
        "средства поверки",
        f"Эталоны: {'да' if etalons else 'нет'}; "
        f"СИ: {'да' if si else 'нет'}; "
        f"ГСО: {'да' if gso else 'нет'}.",
        "справочно: какие средства поверки указаны в строке",
    )]

    card = ctx.types.get((r.get("ot") or "").strip()) or {}
    if _is_gas_type(r, card) and not gso:
        out.append(Issue(
            r["row"],
            "ГСО",
            WARNING,
            "средства поверки",
            "Для газового СИ не указаны ГСО (стандартные образцы).",
            "проверьте, должны ли применяться ГСО; заполните колонку «ГСО»",
        ))
    return out


_MONTHS_GENITIVE = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11,
    "декабря": 12,
}


def _compare_made(cut: date, prep: str, year_built: object) -> bool | None:
    parts = _parse_year_built(year_built)
    if not parts:
        return None
    made_year, made_month, made_day = parts
    if made_year != cut.year:
        if made_year < cut.year:
            return prep == "до"
        return prep in ("с", "после")
    if made_month and made_day:
        try:
            made = date(made_year, made_month, made_day)
        except ValueError:
            return None
        if prep == "до":
            return made < cut
        if prep == "с":
            return made >= cut
        return made > cut
    if made_month:
        if made_month < cut.month:
            return prep == "до"
        if made_month > cut.month:
            return prep in ("с", "после")
    return None


def _predecessor_for_year(predecessors: list[dict], year: int) -> dict | None:
    fitting: list[dict] = []
    for item in predecessors:
        prev_year = item.get("approval_year")
        if prev_year and year < prev_year:
            continue
        valid_to = item.get("valid_to")
        if valid_to:
            try:
                expiry = date.fromisoformat(str(valid_to)[:10])
            except ValueError:
                expiry = None
            if expiry and year > expiry.year:
                continue
        fitting.append(item)
    return fitting[0] if fitting else None


def _approval_year_issue(r: dict, ctx: Context, ot: str, card: dict) -> Issue | None:
    """Проверить, что тип утверждён не позже года выпуска прибора."""
    year = manufactured_year(r.get("year_built"))
    approval_year = ot_approval_year(ot, ctx.today)
    if not year or not approval_year or year >= approval_year:
        return None
    prev = _predecessor_for_year(ctx.predecessors.get(ot, []), year)
    advice = ""
    if prev:
        prev_ot = prev.get("ot")
        prev_valid = prev.get("valid_to")
        advice = f" Для приборов {year} года выпуска обычно применяется предыдущий ОТ {prev_ot}"
        if prev_valid:
            advice += f" (действовал до {ru_date(prev_valid)})"
        advice += "."
        hint = (
            f"проверьте ОТ: для ранее выпущенных СИ обычно используется {prev_ot}; "
            f"если новое описание типа распространяется на них, оставьте {ot}"
        )
    else:
        hint = (
            "проверьте, распространяется ли новое описание типа на ранее выпущенные СИ; "
            "если нет, укажите ОТ, действовавший в год выпуска прибора"
        )
    return Issue(
        r["row"],
        "ОТ",
        WARNING,
        "ОТ не соответствует году выпуска",
        f"СИ изготовлено в {r.get('year_built')}, а тип {ot} утверждён в {approval_year}."
        f"{advice} Проверьте, распространяется ли новое описание типа на ранее выпущенные СИ.",
        hint,
    )


def rule_ot(r: dict, ctx: Context) -> list[Issue]:
    out: list[Issue] = []
    ot = (r.get("ot") or "").strip()
    if not ot:
        return out
    card = ctx.types.get(ot)
    if card is None:
        if ot in ctx.reference_failed:
            out.append(Issue(r["row"], "ОТ", WARNING, "ОТ не проверен",
                             f"Не удалось загрузить тип СИ {ot} из АРШИН (сеть или лимит).",
                             "нажмите «Обновить справочник» для этого ОТ и проверьте снова"))
        elif ot in ctx.reference_not_found:
            out.append(Issue(r["row"], "ОТ", ERROR, "ОТ не найден",
                             f"Типа СИ {ot} нет в реестре АРШИН.",
                             "проверьте номер: частая ошибка — «протянутая» последняя цифра"))
        else:
            out.append(Issue(r["row"], "ОТ", ERROR, "ОТ не найден",
                             f"Типа СИ {ot} нет в справочнике metroCheck.",
                             "обновите справочник по этому ОТ и проверьте снова"))
        return out

    valid_to = card.get("valid_to")
    expired = bool(valid_to and r.get("vrf_date") and valid_to < r["vrf_date"])
    manufactured_before = (
        _manufactured_before(r.get("year_built"), valid_to)
        if expired and valid_to else None
    )
    approval_issue = _approval_year_issue(r, ctx, ot, card)

    if card.get("title"):
        note = (
            f"Тип найден: {ot} — {card['title']}"
            + (f", обозн. {card['notation']}" if card.get("notation") else "")
        )
        if expired and manufactured_before is True:
            note += (
                f". Тип истёк {ru_date(valid_to)}, но СИ изготовлено "
                f"в {r.get('year_built')} — до окончания действия типа, поверка под "
                f"этим ОТ допустима"
            )
        out.append(Issue(r["row"], "ОТ", INFO, "ОТ распознан", note))

    if not expired:
        if approval_issue:
            out.append(approval_issue)
        return out
    if manufactured_before is True:
        return out
    if approval_issue:
        out.append(approval_issue)

    successor = ctx.successors.get(ot)
    policy = ctx.ot_expired
    if successor and ctx.ot_expired_renewed:
        policy = ctx.ot_expired_renewed

    # Если изготовление точно позже окончания действия типа — это ошибка
    # (по политике). Если год не указан или совпадает с годом окончания,
    # доказать допустимость нельзя — предупреждаем, но не блокируем.
    if manufactured_before is False:
        level = {"error": ERROR, "warning": WARNING}.get(policy)
    else:
        level = WARNING if policy != "ignore" else None
    if not level:
        return out

    year_built = (r.get("year_built") or "").strip()
    if manufactured_before is False:
        reason = (
            f"Срок утверждения типа {ot} истёк {ru_date(valid_to)}, "
            f"а СИ изготовлено в {year_built} — после окончания действия типа. "
            f"Поверка проведена {ru_date(r.get('vrf_date'))}."
        )
    elif not year_built:
        reason = (
            f"Срок утверждения типа {ot} истёк {ru_date(valid_to)}, "
            f"а год изготовления СИ не указан — подтвердить, что СИ выпущено "
            f"до окончания действия типа, нельзя. Поверка проведена "
            f"{ru_date(r.get('vrf_date'))}."
        )
    elif manufactured_before is None:
        reason = (
            f"Срок утверждения типа {ot} истёк {ru_date(valid_to)}, "
            f"год изготовления {year_built} совпадает с годом окончания "
            f"или указан не полностью — подтвердить, что СИ выпущено до "
            f"окончания действия типа, нельзя. Поверка проведена "
            f"{ru_date(r.get('vrf_date'))}."
        )
    else:
        reason = (
            f"Срок утверждения типа {ot} истёк {ru_date(valid_to)}, "
            f"а поверка проведена {ru_date(r.get('vrf_date'))}."
        )

    if successor:
        new_ot, new_valid = successor
        tail = f" Вероятно, тип переутверждён: {new_ot}"
        if new_valid:
            tail += f" (действует до {ru_date(new_valid)})."
        hint = f"проверьте, не должен ли в строке стоять ОТ {new_ot}"
    else:
        tail = ""
        hint = "уточните, не должен ли использоваться переутверждённый ОТ"

    out.append(Issue(r["row"], "ОТ", level, "ОТ не действует", reason + tail, hint))
    return out


def build_successors(types: dict[str, dict]) -> dict[str, tuple[str, str]]:
    """Для каждого ОТ — более позднее утверждение того же типа.

    Номер типа СИ записывается как «номер-год утверждения» (10135-00, 10135-15):
    одна и та же основа с другим годом означает переутверждение типа. Берём более
    позднее утверждение с самым свежим сроком действия.
    """
    by_base: dict[str, list[tuple[str, str]]] = {}
    for ot, card in types.items():
        base = ot.split("-")[0]
        by_base.setdefault(base, []).append((card.get("valid_to") or "", ot))
    out: dict[str, tuple[str, str]] = {}
    for items in by_base.values():
        items.sort(reverse=True)
        for valid, ot in items:
            later = [(v, o) for v, o in items if v and v > valid]
            if later:
                out[ot] = (later[0][1], later[0][0])
    return out


def build_predecessors(types: dict[str, dict]) -> dict[str, list[dict]]:
    """Для каждого ОТ — более ранние утверждения того же типа."""
    by_base: dict[str, list[str]] = {}
    for ot in types:
        base = ot.split("-")[0]
        by_base.setdefault(base, []).append(ot)
    out: dict[str, list[dict]] = {}
    for ot in types:
        year = ot_approval_year(ot)
        if year is None:
            continue
        items: list[dict] = []
        for other in by_base.get(ot.split("-")[0], []):
            if other == ot:
                continue
            other_year = ot_approval_year(other)
            if other_year is None or other_year >= year:
                continue
            items.append({
                "ot": other,
                "approval_year": other_year,
                "valid_to": (types.get(other) or {}).get("valid_to"),
            })
        items.sort(key=lambda item: item["approval_year"], reverse=True)
        if items:
            out[ot] = items
    return out


def _mpi_applies(mpi: dict, year_built: object) -> bool | None:
    """Условие «изготовленных с/до/после <дата>» против года выпуска прибора."""
    param = (mpi.get("parameter") or "").lower()
    if not param or not year_built:
        return None
    stems = r"(?:изготовленн\w*|выпущенн\w*|производств\w*)"
    m = re.search(
        stems + r"[^.;]{0,80}?\b(с|до|после)\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})", param)
    if m:
        month = _MONTHS_GENITIVE.get(m.group(3))
        if month:
            try:
                cut = date(int(m.group(4)), month, int(m.group(2)))
            except ValueError:
                cut = None
            if cut:
                return _compare_made(cut, m.group(1), year_built)
    m = re.search(
        stems + r"[^.;]{0,80}?\b(с|до|после)\s+(\d{4})-(\d{2})-(\d{2})", param)
    if m:
        try:
            cut = date(int(m.group(2)), int(m.group(3)), int(m.group(4)))
        except ValueError:
            cut = None
        if cut:
            return _compare_made(cut, m.group(1), year_built)
    m = re.search(stems + r"[^.;]{0,80}?\b(с|до|после)\s+(\d{4})\b", param)
    if m:
        # Для условия «до YYYY» без месяца считаем год целиком входящим
        if m.group(1) == "до":
            return _compare_made(date(int(m.group(2)) + 1, 1, 1), "до", year_built)
        return _compare_made(date(int(m.group(2)), 1, 1), m.group(1), year_built)
    m = re.match(r"^\s*(с|до|после)\s+(\d{4})\b", param)
    if m:
        if m.group(1) == "до":
            return _compare_made(date(int(m.group(2)) + 1, 1, 1), "до", year_built)
        return _compare_made(date(int(m.group(2)), 1, 1), m.group(1), year_built)
    return None


def rule_mpi(r: dict, ctx: Context) -> list[Issue]:
    out: list[Issue] = []
    ot = (r.get("ot") or "").strip()
    card = ctx.types.get(ot)
    vrf = r.get("vrf_date")
    if not card or not vrf:
        return out

    # непригодное СИ: «действительно до» не заполняется
    if not empty(r.get("bad_reason")):
        if r.get("valid_date"):
            out.append(Issue(r["row"], "Действительно до", WARNING, "МПИ",
                             "СИ признано непригодным, но заполнена дата «действительно до».",
                             "для извещения о непригодности дата не указывается"))
        return out

    rows = card.get("mpi") or []
    if not rows:
        if r.get("valid_date"):
            out.append(Issue(r["row"], "Действительно до", WARNING, "МПИ не установлен",
                             "У этого типа нет периодической поверки, но дата «действительно до» заполнена.",
                             "очистите дату, если по типу предусмотрена только первичная поверка"))
        return out

    def in_period(m: dict) -> bool:
        return (not m.get("valid_from") or m["valid_from"] <= vrf) and \
               (not m.get("valid_to") or vrf <= m["valid_to"])

    cand = [m for m in rows if in_period(m)] or rows
    if ctx.mpi_mode == "strict":
        narrowed = [m for m in cand if _mpi_applies(m, r.get("year_built")) is not False]
        if narrowed:
            cand = narrowed

    real = r.get("valid_date")
    periodic = norm_text(r.get("vrf_type")) in ("2", "ПЕРИОДИЧЕСКАЯ", "ПЕРИОДИЧЕСКИЙ") \
        or (not r.get("vrf_type") and bool(real))

    if all(m.get("months") is None for m in cand):
        if real:
            out.append(Issue(r["row"], "Действительно до", WARNING, "МПИ не установлен",
                             "У типа предусмотрена только первичная поверка — дату заполнять не нужно.",
                             "очистите дату «действительно до»"))
        return out

    expected = [(m, mpi_valid_until(vrf, int(m["months"]))) for m in cand if m.get("months")]
    if not expected:
        return out

    if not real:
        if periodic:
            exp = ", ".join(sorted({e for _, e in expected}))
            out.append(Issue(r["row"], "Действительно до", ERROR, "МПИ",
                             f"Для периодической поверки нужна дата «действительно до»: "
                             f"ожидается {exp}.",
                             "если СИ признано непригодным — заполните «Причину непригодности»"))
        return out

    if any(e == real for _, e in expected):
        m = next(m for m, e in expected if e == real)
        out.append(Issue(r["row"], "Действительно до", INFO, "МПИ",
                         f"МПИ сходится: {m['months']} мес, действует до {real}."
                         + (f" Условие: {m['parameter']}." if m.get("parameter") else "")))
        return out

    used = used_months(vrf, real)
    expected_text = "; ".join(
        f"{m['months']} мес → {e}" + (f" ({m['parameter']})" if m.get("parameter") else "")
        for m, e in expected)
    actual_text = f"указано {used} мес (до {real})" if used else f"указано до {real}"
    out.append(Issue(r["row"], "Действительно до", ERROR, "МПИ",
                     f"{actual_text}, а по МПИ типа — {expected_text}.",
                     "проверьте интервал и дату: возможно, применён МПИ другого типа или редакции"))
    return out


def rule_reverify(r: dict, ctx: Context) -> list[Issue]:
    """Поверка раньше окончания предыдущей (данные передаются в ctx.previous)."""
    out: list[Issue] = []
    ot = (r.get("ot") or "").strip()
    mi = r.get("mi_number") or r.get("inventory_number")
    vrf = r.get("vrf_date")
    if not ot or not mi or not vrf or not ctx.previous:
        return out
    prev = ctx.previous.get((ot, norm_number(mi))) or []
    for p in prev:
        prev_vrf = p.get("vrf_date")
        # учитываем только более ранние поверки: та же запись (например, уже опубликованная)
        # или более поздняя «предыдущей» не является
        if prev_vrf and prev_vrf >= vrf:
            continue
        valid = p.get("valid_date")
        if valid and valid >= vrf:
            out.append(Issue(r["row"], "Дата поверки", WARNING, "повторная поверка",
                             f"Поверка раньше окончания предыдущей "
                             f"(последняя {ru_date(prev_vrf)}, действовала до {ru_date(valid)}).",
                             "для отдельных владельцев (ИНК) это допускается"))
            break
    return out


def rule_method(r: dict, ctx: Context) -> list[Issue]:
    """Методика поверки: существует у типа, действует на дату и та ли редакция.

    Ловит именно случай «в описании типа поменялась методика»: в карточке появляется
    новая редакция (новый приказ), а в файле остаётся старая.
    """
    out: list[Issue] = []
    ot = (r.get("ot") or "").strip()
    card = ctx.types.get(ot)
    doc = (r.get("doc_title") or "").strip()
    if not card or not doc:
        return out

    placeholder = {"МЕТОДИКИПОВЕРКИ", "МЕТОДИКАПОВЕРКИ", "МЕТОДИКИ", "-", ""}
    meth = [m for m in (card.get("meth") or [])
            if (m.get("dec_num") or "").strip() or norm_text(m.get("title")) not in placeholder]
    if not meth:
        return out

    vrf = r.get("vrf_date") or ctx.today

    def label(m: dict) -> str:
        code = (m.get("dec_num") or m.get("title") or "").strip()[:60]
        if m.get("valid_from") and m.get("valid_to"):
            return f"{code} (с {m['valid_from']} до {m['valid_to']})"
        if m.get("valid_from"):
            return f"{code} (с {m['valid_from']})"
        if m.get("valid_to"):
            return f"{code} (до {m['valid_to']})"
        return code

    def valid_at(m: dict, day: str) -> bool:
        return (not m.get("valid_from") or m["valid_from"] <= day) and \
               (not m.get("valid_to") or day <= m["valid_to"])

    base_in, edition_in = meth_core(doc)
    same: list[tuple[dict, str]] = []
    for m in meth:
        for value in (m.get("dec_num"), m.get("title")):
            if not value:
                continue
            base, edition = meth_core(value)
            if base and base_in and (base == base_in or base.startswith(base_in)
                                     or base_in.startswith(base)):
                same.append((m, edition))
                break

    if not same:
        allowed = "; ".join(label(m) for m in meth)
        return [Issue(r["row"], "Методика поверки", ERROR, "методика",
                      f"Методики «{doc}» нет в описании типа {ot}.",
                      f"в карточке типа указаны: {allowed}")]

    # выбираем редакцию, действовавшую на дату поверки; если такой нет — ближайшую
    applicable = [(m, e) for m, e in same if valid_at(m, vrf)]
    if applicable:
        chosen, edition_card = applicable[-1]
    else:
        newer = [(m, e) for m, e in same
                 if m.get("valid_from") and m["valid_from"] > vrf]
        chosen, edition_card = newer[0] if newer else same[0]

    problems: list[Issue] = []

    if not valid_at(chosen, vrf) and chosen.get("valid_from") and chosen["valid_from"] > vrf:
        problems.append(Issue(r["row"], "Методика поверки", ERROR, "методика",
                              f"Методика «{doc}» вводится только с {chosen['valid_from']}, "
                              f"а поверка проведена {vrf}.",
                              "на дату поверки эта редакция ещё не действовала"))

    if edition_in and edition_card and edition_in != edition_card:
        problems.append(Issue(r["row"], "Методика поверки", WARNING, "методика",
                              f"Указана редакция изм. №{edition_in}, а в карточке типа — "
                              f"№{edition_card} ({label(chosen)}).",
                              "проверьте, какая редакция действовала на дату поверки"))

    if chosen.get("valid_to") and chosen["valid_to"] < vrf:
        newer = [m for m in meth
                 if m.get("valid_from") and m["valid_from"] >= (chosen.get("valid_to") or "")]
        hint = (f"актуальная: {label(newer[0])}" if newer
                else "проверьте, нет ли новой редакции методики")
        problems.append(Issue(r["row"], "Методика поверки", WARNING, "методика",
                              f"Методика «{doc}» действовала до {chosen['valid_to']} — "
                              f"на дату поверки ({vrf}) уже неактуальна.",
                              hint))

    return problems


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _common_suffix(a: str, b: str) -> int:
    return _common_prefix(a[::-1], b[::-1])


def mod_key(value: str | None, notation: str | None = None) -> str:
    """Ключ сравнения модификаций: «Метран-150TG» и «150TG» → одно и то же.

    В протоколах пишут полное обозначение («Метран-150TG»), в описании типа —
    только модель («150TG»). Убираем обозначение типа (notation) и его числовую
    часть, чтобы сравнивать именно модификацию.
    """
    key = norm_text(value)
    if not key:
        return ""
    for name in re.split(r"[;,]", notation or ""):
        base = norm_text(name)
        if not base:
            continue
        if key.startswith(base) and len(key) > len(base):
            return key[len(base):]
        tail = re.search(r"(\d+)$", base)
        if tail and key.startswith(tail.group(1)) and len(key) > len(tail.group(1)):
            return key[len(tail.group(1)):]
    return key


def similar_mods(
    name: str,
    known: list[str],
    usage: dict[tuple[str, str], int],
    ot: str,
    limit: int = 3,
    notation: str | None = None,
) -> list[tuple[str, int, int]]:
    """Похожие модификации: (название, расстояние, сколько раз встречается в пачке).

    Расстояние Левенштейна часто даёт ничью («МП9-У» одинаково далеко от «МП2-У» и «МП3-У»).
    Тогда решает подсказка из самой пачки: если сотрудник в этом же файле уже писал «МП3-У»,
    скорее всего опечатка именно в ней. Дальше — длина общего начала и конца.
    """
    a = mod_key(name, notation)
    scored = []
    for k in known:
        nk = mod_key(k, notation)
        used = usage.get((ot, nk), 0)
        scored.append((
            levenshtein(a, nk),
            -used,
            -_common_prefix(a, nk),
            -_common_suffix(a, nk),
            len(k),
            k,
        ))
    scored.sort()
    return [(item[-1], item[0], -item[1]) for item in scored[:limit]]


def rule_modification(r: dict, ctx: Context) -> list[Issue]:
    out: list[Issue] = []
    card = ctx.types.get((r.get("ot") or "").strip())
    mod = (r.get("modification") or "").strip()
    if not card or not mod:
        return out
    known = [x for x in (card.get("mods") or []) + (card.get("aliases") or []) if x]
    if not known:
        return out
    notation = card.get("notation")
    target = mod_key(mod, notation)
    if target and any(mod_key(k, notation) == target for k in known):
        return out
    close = similar_mods(mod, known, ctx.mod_usage, (r.get("ot") or "").strip(),
                         notation=notation)
    if close and close[0][1] <= 2:
        best, used = close[0][1], close[0][2]
        # одинаково близкие варианты: если один из них уже встречался в пачке — показываем его
        tied = [k for k, dist, cnt in close if dist == best and cnt == used]
        if len(tied) > 1:
            variants = ", ".join(f"«{k}»" for k in tied[:3])
            return [Issue(r["row"], "Модификация", WARNING, "модификация",
                          f"Модификации «{mod}» нет в перечне типа. "
                          f"Возможные варианты: {variants}.",
                          "проверьте написание в описании типа")]
        return [Issue(r["row"], "Модификация", WARNING, "модификация",
                      f"Модификации «{mod}» нет в перечне типа; возможно, имелась в виду "
                      f"«{tied[0]}».",
                      "проверьте написание в описании типа")]
    return [Issue(r["row"], "Модификация", WARNING, "модификация",
                  f"Модификации «{mod}» нет в перечне типа.",
                  f"известные модификации: {', '.join(known[:8])}")]


def rule_dates(r: dict, ctx: Context) -> list[Issue]:
    out: list[Issue] = []
    vrf = r.get("vrf_date")
    if not vrf:
        return out
    if ctx.today and vrf > ctx.today:
        out.append(Issue(r["row"], "Дата поверки", ERROR, "дата",
                         f"Дата поверки в будущем: {vrf}.",
                         "проверьте год — вероятно, опечатка"))
    if r.get("valid_date") and r["valid_date"] <= vrf:
        out.append(Issue(r["row"], "Действительно до", ERROR, "дата",
                         f"Дата «действительно до» ({r['valid_date']}) не позже даты поверки "
                         f"({vrf}).",
                         "срок действия должен заканчиваться после поверки"))
    return out


def rule_holiday(r: dict, ctx: Context) -> list[Issue]:
    """Дата поверки / «действительно до» выпадает на выходной или праздник."""
    out: list[Issue] = []
    for key, column in (("vrf_date", "Дата поверки"), ("valid_date", "Действительно до")):
        raw = r.get(key)
        if not raw:
            continue
        try:
            day = date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        kind = ctx.nonworking_days.get(day.isoformat())
        if kind:
            out.append(Issue(
                r["row"],
                column,
                WARNING,
                "выходной/праздник",
                f"{column} {ru_date(day)} выпадает на {kind}.",
                "проверьте дату: возможна поверка в выходной/праздник или опечатка",
            ))
    return out


def rule_duplicates(r: dict, ctx: Context) -> list[Issue]:
    key = ((r.get("ot") or "").strip(),
           norm_number(r.get("mi_number") or r.get("inventory_number") or ""))
    if not key[0] or not key[1]:
        return []
    rows = ctx.batch_index.get(key, [])
    if len(rows) > 1 and r["row"] == rows[0]:
        return [Issue(r["row"], "Заводской номер", WARNING, "дубли",
                      f"Этот прибор встречается в пачке {len(rows)} раза "
                      f"(строки {', '.join(map(str, rows))}).",
                      "при публикации вторая запись перезапишет первую")]
    return []


def rule_dragfill(r: dict, ctx: Context) -> list[Issue]:
    """Эвристика «протяжки»: в пачке есть ОТ, отличающийся на 1, и его нет в реестре."""
    ot = (r.get("ot") or "").strip()
    if not re.match(r"^\d+-\d{2}$", ot):
        return []
    base, year = ot.rsplit("-", 1)
    if not base.isdigit():
        return []
    batch_ots = {o for (o, _mi) in ctx.batch_index}
    for delta in (+1, -1):
        neighbour = f"{int(base) + delta:0{len(base)}d}-{year}"
        if neighbour in batch_ots and neighbour not in ctx.types:
            return [Issue(r["row"], "ОТ", WARNING, "похоже на протяжку",
                          f"В пачке есть ОТ {ot} и {neighbour} — они отличаются на единицу, "
                          f"а типа {neighbour} нет в реестре.",
                          "проверьте, не «протянули» ли ячейку с ОТ")]
    return []


def rule_conditions(r: dict, ctx: Context) -> list[Issue]:
    """Условия среды строки против листа «Ввод» (условия по датам)."""
    out: list[Issue] = []
    if not ctx.conditions_by_date:
        return out
    vrf = r.get("vrf_date")
    if not vrf or vrf not in ctx.conditions_by_date:
        return out
    exp_t, exp_p, exp_h = ctx.conditions_by_date[vrf]
    for key, col, exp in (("temperature", "Температура", exp_t),
                          ("pressure", "Давление", exp_p),
                          ("humidity", "Влажность", exp_h)):
        got = norm_condition(r.get(key))
        if got and exp and got != exp:
            out.append(Issue(r["row"], col, WARNING, "условия среды",
                             f"В строке {col.lower()} {got}, а на {vrf} в листе «Ввод» — {exp}.",
                             "условия среды вводятся один раз на дату — сверьте с протоколом"))
    return out


_VRI_ID = re.compile(r"(?:vri/|vri=)(\d+-\d+)", re.I)


def vri_id(record: dict) -> str:
    """ID записи АРШИН из ссылки «Ссылка ФГИС АРШИН» или отдельного поля."""
    explicit = str(record.get("vri_id") or "").strip()
    if explicit:
        return explicit
    url = str(record.get("arshin_url") or "").strip()
    if not url:
        return ""
    match = _VRI_ID.search(url)
    if match:
        return match.group(1)
    match = re.search(r"/(\d{1,3}-\d{6,})(?:[/?#]|$)", url)
    return match.group(1) if match else ""


def rule_published(r: dict, ctx: Context) -> list[Issue]:
    """Сверка строки с тем, что уже опубликовано в АРШИН.

    Источники: наша база поверок, ЛК АРШИН (если есть токен) и прямая ссылка
    на запись АРШИН в строке. Если свидетельства нигде нет — молчим, потому что
    «нет у нас» не значит «не опубликовано». Найденное совпадение — предупреждение:
    повторная загрузка создаст дубль или перезапись.
    """
    doc = str(r.get("docnum") or "").strip()
    pub = ctx.published.get(doc) if doc else None
    if pub is not None:
        problems: list[str] = []
        if (pub.get("ot") or "") != (r.get("ot") or ""):
            problems.append(f"ОТ: в реестре {pub.get('ot')}, в строке {r.get('ot')}")
        if norm_number(pub.get("mi_number")) != norm_number(r.get("mi_number")):
            problems.append(
                f"заводской №: в реестре {pub.get('mi_number')}, в строке {r.get('mi_number')}")
        if pub.get("vrf_date") and r.get("vrf_date") and pub["vrf_date"] != r["vrf_date"]:
            problems.append(f"дата поверки: в реестре {pub['vrf_date']}, в строке {r['vrf_date']}")
        if (pub.get("valid_date") or None) != (r.get("valid_date") or None):
            problems.append(
                f"действительно до: в реестре {pub.get('valid_date')}, в строке {r.get('valid_date')}")
        if not problems:
            return [Issue(r["row"], "Свидетельство", WARNING, "опубликовано",
                          f"Свидетельство {doc} уже опубликовано в АРШИН "
                          f"(поверка {ru_date(pub.get('vrf_date'))}, "
                          f"действует до {ru_date(pub.get('valid_date'))}). "
                          f"Повторная загрузка создаст дубль или перезапись.",
                          "если поверка не менялась — не загружайте её второй раз")]
        return [Issue(r["row"], "Свидетельство", ERROR, "опубликовано",
                      "Запись расходится с опубликованной в АРШИН: "
                      + "; ".join(problems) + ".",
                      "сверьте запись в личном кабинете АРШИН")]

    if doc and doc in ctx.lk_published:
        return [Issue(r["row"], "Свидетельство", WARNING, "опубликовано",
                      f"Свидетельство {doc} уже есть в АРШИН (по данным ЛК). "
                      f"Повторная загрузка создаст дубль или перезапись.",
                      "если это та же поверка — не загружайте её второй раз")]

    vri = vri_id(r)
    if vri and vri in ctx.existing_records:
        return [Issue(r["row"], "Свидетельство", WARNING, "опубликовано",
                      f"Запись {vri} уже есть в АРШИН (по ссылке в строке). "
                      f"Повторная загрузка создаст дубль или перезапись.",
                      "если это та же поверка — не загружайте её второй раз")]

    return []


def rule_arshin_existing(r: dict, ctx: Context) -> list[Issue]:
    """Дубли и действующие поверки по данным самого АРШИН (не нашей базы)."""
    ot = (r.get("ot") or "").strip()
    serial = norm_number(r.get("mi_number") or r.get("inventory_number"))
    vrf = r.get("vrf_date")
    if not ot or not serial or not vrf:
        return []

    records = ctx.arshin_records.get((ot, serial)) or []
    if not records:
        return []

    local = ctx.previous.get((ot, serial), [])

    def in_local(rec: dict) -> bool:
        return any(
            p.get("vrf_date") == rec.get("vrf_date")
            and p.get("valid_date") == rec.get("valid_date")
            for p in local
        )

    doc = str(r.get("docnum") or "").strip()
    for rec in records:
        if in_local(rec):
            continue
        org = rec.get("org") or "АРШИН"
        rec_doc = str(rec.get("docnum") or "").strip()
        same = (
            (doc and rec_doc and doc == rec_doc)
            or (rec.get("vrf_date") == vrf
                and (rec.get("valid_date") or None) == (r.get("valid_date") or None))
        )
        if same:
            return [Issue(r["row"], "Свидетельство", WARNING, "уже в АРШИН",
                          f"Запись уже опубликована в АРШИН (поверитель: {org}"
                          + (f", свидетельство {rec_doc}" if rec_doc else "") + "). "
                          f"Последняя поверка: {ru_date(rec.get('vrf_date'))}, "
                          f"действует до {ru_date(rec.get('valid_date'))}. "
                          "Повторная загрузка создаст дубль или перезапись.",
                          "если это та же поверка — не загружайте её второй раз")]

    for rec in records:
        if in_local(rec):
            continue
        valid = rec.get("valid_date")
        rec_vrf = rec.get("vrf_date")
        if valid and valid >= vrf and (not rec_vrf or rec_vrf < vrf):
            org = rec.get("org") or "другой поверитель"
            return [Issue(r["row"], "Дата поверки", WARNING, "уже в АРШИН",
                          f"У прибора есть действующая поверка в АРШИН: последняя "
                          f"{ru_date(rec_vrf)}, действует до {ru_date(valid)} (поверитель: {org}). "
                          f"Новая поверка {vrf} сделана раньше окончания предыдущей.",
                          "проверьте дату: возможно, поверка ещё действует")]
    return []


RULES = [rule_required, rule_means, rule_ot, rule_mpi, rule_reverify, rule_method,
         rule_published, rule_arshin_existing, rule_modification, rule_dates,
         rule_holiday, rule_duplicates, rule_dragfill, rule_conditions]


# ------------------------------------------------ проверки уровня файла
TYPE_WORDS = [
    "газоанализатор", "датчик", "давлени", "манометр", "температур", "термометр",
    "уровнемер", "тягонапоромер", "напоромер", "контроллер", "расходомер", "вибро",
    "вычислител", "влагомер", "эри", "агзу", "калибровк", "плотномер",
]


def check_filename(name: str, records: list[dict], titles: dict[str, str]) -> list[Issue]:
    """Сверка имени файла с содержимым: количество «(N шт.)» и тип СИ."""
    out: list[Issue] = []
    low = name.lower()
    m = re.search(r"(\d+)\s*шт", low)
    if m:
        declared, actual = int(m.group(1)), len(records)
        if declared != actual:
            out.append(Issue(0, "(файл)", ERROR, "имя файла",
                             f"В имени файла указано {declared} шт., а в файле {actual} записей.",
                             "проверьте, что собран весь файл и выбран верный шаблон"))
    words = [w for w in TYPE_WORDS if w in low]
    if words:
        file_titles = " ".join(titles.get((r.get("ot") or "").strip(), "")
                               for r in records).lower()
        file_titles += " " + " ".join(str(r.get("mitype_title") or "") for r in records).lower()
        if file_titles.strip() and not any(w in file_titles for w in words):
            shown = sorted({titles.get((r.get("ot") or "").strip(), "") for r in records} - {""})
            out.append(Issue(0, "(файл)", WARNING, "имя файла",
                             f"В имени файла «{', '.join(words)}», а внутри: "
                             f"{'; '.join(t[:40] for t in shown[:3]) or 'типы не определены'}.",
                             "возможно, файл собран не из той пачки"))
    return out


def check_ciphers(records: list[dict], allowed: set[str]) -> list[Issue]:
    """Не даём принять за свою пачку данные другой организации (шифр клейма)."""
    if not allowed:
        return []
    found: dict[str, int] = {}
    for r in records:
        cipher = (r.get("sign_cipher") or "").strip().upper()
        if cipher:
            found[cipher] = found.get(cipher, 0) + 1
    foreign = {c: n for c, n in found.items() if c not in allowed}
    if not foreign:
        return []
    if len(foreign) == len(found):
        return [Issue(0, "(файл)", ERROR, "чужой файл",
                      f"Шифр клейма {', '.join(sorted(foreign))} принадлежит другой организации "
                      f"(наш шифр: {', '.join(sorted(allowed))}).",
                      "такую пачку в АРШИН загружать нельзя: это чужие поверки")]
    out: list[Issue] = []
    for r in records:
        cipher = (r.get("sign_cipher") or "").strip().upper()
        if cipher in foreign:
            out.append(Issue(r["row"], "Шифр клейма", WARNING, "чужой файл",
                             f"Шифр клейма {cipher} — не наш (наш: {', '.join(sorted(allowed))}).",
                             "проверьте, не попала ли в пачку чужая строка"))
    return out[:50]


def run(records: list[dict], ctx: Context) -> list[Issue]:
    """Прогнать все правила проверки по записям."""
    ctx.batch_index = {}
    ctx.mod_usage = {}
    for r in records:
        ot = (r.get("ot") or "").strip()
        key = (ot, norm_number(r.get("mi_number") or r.get("inventory_number") or ""))
        ctx.batch_index.setdefault(key, []).append(r["row"])
        mod = (r.get("modification") or "").strip()
        if ot and mod:
            notation = (ctx.types.get(ot) or {}).get("notation")
            mod_key_value = mod_key(mod, notation)
            mod_key_pair = (ot, mod_key_value)
            ctx.mod_usage[mod_key_pair] = ctx.mod_usage.get(mod_key_pair, 0) + 1
    issues: list[Issue] = []
    for r in records:
        for rule in RULES:
            try:
                issues.extend(rule(r, ctx) or [])
            except Exception as exc:  # noqa: BLE001
                issues.append(Issue(r["row"], "", ERROR, "сбой правила",
                                    f"{rule.__name__}: {exc}"))
    return issues
