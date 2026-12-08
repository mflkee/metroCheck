"""Protocol Extraction Service — regex-based extraction with fallbacks."""

import logging
import os
import re
from typing import Any

from app.utils import normalize_verifier

logger = logging.getLogger(__name__)

DISABLE_AI = os.environ.get("METROCHECK_DISABLE_AI", "").lower() in ("1", "true", "yes")


class ProtocolExtractionService:
    """Extract protocol data using regex patterns and text analysis."""

    # Russian month mapping
    MONTH_MAP = {
        'января': '01', 'февраля': '02', 'марта': '03', 'апреля': '04',
        'мая': '05', 'июня': '06', 'июля': '07', 'августа': '08',
        'сентября': '09', 'октября': '10', 'ноября': '11', 'декабря': '12',
    }

    @classmethod
    def _month_from_word(cls, word: str) -> str | None:
        """«марта»/«март»/«мая»/«май» → '03'/'05' (по первым буквам)."""
        w = (word or "").lower().strip()
        if not w:
            return None
        if w in cls.MONTH_MAP:
            return cls.MONTH_MAP[w]
        for key, value in cls.MONTH_MAP.items():
            if w.startswith(key[:3]) or key.startswith(w[:3]):
                return value
        return None

    async def extract(self, text: str, file_name: str | None = None, file_path: str | None = None) -> dict[str, Any]:
        """Extract all protocol data using regex + AI hybrid.

        For image files (JPG/PNG), falls back to vision LLM if regex+OCR fails.
        """
        if not text:
            return {"content": {}, "status": "manual_review", "cost": 0}

        # Phase 1: Regex extraction (fast, for standard fields)
        data = {
            "protocol_number": self._extract_protocol_number(text),
            "device_name": None,  # Will try AI
            "device_type": None,  # Will try AI
            "serial_number": self._extract_serial_number(text, file_name),
            "mit_number": self._extract_mit_number(text),
            "manufacture_year": self._extract_manufacture_year(text),
            "owner": self._extract_owner(text),
            "verification_date": self._extract_verification_date(text),
            "verifier": self._extract_verifier(text),
            "temperature": self._extract_temperature(text),
            "humidity": self._extract_humidity(text),
            "pressure": self._extract_pressure(text),
            "verification_method": self._extract_methodology(text),
            "result": self._extract_result(text),
            "measurement_range": None,  # Will try AI
        }

        # Phase 2: Try regex for device_name and range too
        data["device_name"] = self._extract_device_name(text)
        data["device_type"] = self._extract_device_type(text)
        data["measurement_range"] = self._extract_range(text, file_path)

        # Clean all values
        data = {k: self._clean_value(v) for k, v in data.items()}

        # Phase 3: AI fallback — only when necessary and not disabled
        missing = [k for k, v in data.items() if not v]
        hard_critical = {"serial_number", "verification_date", "result"}
        pre_confidence = self._calculate_confidence(data)
        cost = 0.0
        model = None
        ai_used = False

        # Skip LLM if confidence is already high and no hard-critical field is missing
        should_use_llm = bool(
            missing
            and (
                pre_confidence < 0.7
                or (hard_critical & set(missing))
                or {"owner", "verification_method"} & set(missing)
            )
        )

        if should_use_llm and not DISABLE_AI:
            ai_used = True
            try:
                ai_result = await self._ai_extract_fields(text, missing)
                ai_data = ai_result.get("content") or {}
                for field in missing:
                    if ai_data.get(field) and not data.get(field):
                        data[field] = ai_data[field]
                filled = {f: data[f] for f in missing if data.get(f)}
                if filled:
                    self._log_ai_fallback(file_name or "unknown", filled, text)
                    cost = ai_result.get("cost", 0.0)
                    model = ai_result.get("model")
            except Exception as e:
                logger.warning("AI fallback failed: %s", e)

        # Phase 4: Vision model fallback for images with poor results
        confidence = self._calculate_confidence(data)
        if not DISABLE_AI and confidence < 0.35 and file_path:
            ext = os.path.splitext(file_path)[1].lower()
            if ext in {".jpg", ".jpeg", ".png"}:
                ai_used = True
                try:
                    from app.services.ai_extraction_service import get_ai_extraction_service
                    ai_service = get_ai_extraction_service()
                    vision_result = await ai_service.extract_from_image(
                        image_path=file_path,
                        hint_text=text[:2000],
                    )
                    if vision_result.get("status") == "success" and vision_result.get("content"):
                        vision_data = vision_result["content"]
                        for field in missing:
                            if vision_data.get(field) and not data.get(field):
                                data[field] = vision_data[field]
                        cost = vision_result.get("cost", 0.0)
                        model = vision_result.get("model")
                        # Recalculate confidence
                        confidence = self._calculate_confidence(data)
                except Exception as e:
                    logger.warning("Vision model fallback failed for %s: %s", file_path, e)

        status = "success" if confidence >= 0.4 else "manual_review"
        model_used = model if ai_used and model else ("ai" if ai_used else "regex")

        return {
            "content": data,
            "status": status,
            "cost": cost,
            "attempts": 1,
            "confidence": round(confidence, 2),
            "model_used": model_used,
        }

    async def _ai_extract_fields(self, text: str, fields: list[str]) -> dict[str, Any]:
        """Use AI to extract only specific missing fields."""
        from app.services.ai_extraction_service import get_ai_extraction_service

        ai_service = get_ai_extraction_service()

        result = await ai_service.extract(
            text=text,
            max_tokens=600,
        )

        return result

    def _log_ai_fallback(self, file_name: str, filled: dict[str, Any], text: str) -> None:
        """Log AI fallback usage so patterns can be reviewed & added later."""
        field_kwargs = {
            "device_name": ["наименование", "средство", "измерений", "си"],
            "device_type": ["тип", "модификация"],
            "serial_number": ["заводской", "номер", "серийн", "№"],
            "mit_number": ["реестр", "госреестр"],
            "manufacture_year": ["год выпуска", "дата выпуска", "изготовления"],
            "owner": ["владелец", "принадлежн", "организация"],
            "verification_method": ["методик", "документ", "поверк"],
            "verifier": ["поверитель"],
            "measurement_range": ["диапазон"],
        }
        snippet_parts = []
        for field in filled:
            keywords = field_kwargs.get(field, [field])
            for kw in keywords:
                idx = text.lower().find(kw)
                if idx >= 0:
                    start = max(0, idx - 60)
                    end = min(len(text), idx + 140)
                    snippet = text[start:end].replace("\n", "↵")
                    snippet_parts.append(f"[{field}]...{snippet}...")
                    break
        snippet_str = " | ".join(snippet_parts) if snippet_parts else "(no context found)"

        logger.info(
            "AI_FALLBACK file=%s fields=%s snippet=%s",
            file_name, filled, snippet_str,
        )

    def _extract_protocol_number(self, text: str) -> str | None:
        """Extract protocol number like '12/044/25' or '01/001/24'."""
        patterns = [
            r'ПРОТОКОЛ\s+ПОВЕРКИ\s+№?\s*(\d{1,3}[/-]\d{1,4}[/-]\d{2,4})',
            r'Протокол\s+поверки\s+№?\s*(\d{1,3}[/-]\d{1,4}[/-]\d{2,4})',
            r'№\s*(\d{1,3}[/-]\d{1,4}[/-]\d{2,4})\s+от',
            r'№\s*(\d{1,3}[/-]\d{1,4}[/-]\d{2,4})',
            r'ПРОТОКОЛ\s+№?\s*(\d{1,3}[/-]\d{1,4}[/-]\d{2,4})',
            # Fallback: just look for the pattern anywhere in first 500 chars
            r'(\d{2}[/-]\d{3,4}[/-]\d{2})',
        ]
        return self._match_first(text, patterns)

    def _extract_device_name(self, text: str) -> str | None:
        """Extract device name."""
        candidates = []

        # Pattern A: line(s) BEFORE "наименование, тип" label
        match = re.search(
            r'\n([^\n\r]{3,120})\n([^\n\r]{3,120})\n\s*наименование[,\s]*тип',
            text, re.IGNORECASE
        )
        if match:
            prev_line = match.group(1).strip()
            line = match.group(2).strip()
            if (
                line
                and line[0].islower()
                and not re.search(
                    r'протокол|аккредитации|реестр|уникальный|номер|заводской|год|владел|принадлеж|документ|методик|норматив',
                    prev_line,
                    re.IGNORECASE,
                )
            ):
                candidates.append(prev_line + ' ' + line)
            candidates.append(line)
        else:
            match = re.search(r'\n([^\n\r]{3,120})\n\s*наименование[,\s]*тип', text, re.IGNORECASE)
            if match:
                candidates.append(match.group(1).strip())

        # Pattern B: "Наименование прибора X"
        match = re.search(r'Наименование\s+прибора[:\s]+([^\n\r]{2,100})', text, re.IGNORECASE)
        if match:
            candidates.append(match.group(1).strip())

        # Pattern C: "Наименование, тип, модификация: X"
        match = re.search(r'Наименование[,\s]+тип[^:\n]*:\s*([^\n\r]{2,100})', text, re.IGNORECASE)
        if match:
            candidates.append(match.group(1).strip())

        # Pattern C2: "ТП типа: ТХА" — форма МПИ-4 без слова «наименование».
        match = re.search(r'\n\s*([А-ЯЁA-Z]{2,8})\s+типа:\s*([^\n\r]{1,60})', text)
        if match:
            candidates.append(f"{match.group(1)} типа: {match.group(2).strip()}")

        # Pattern D: explicit labels
        for pattern in [
            r'Наименование\s+средства\s+измерений[:\s]+([^\n\r]{2,100})',
            r'Наименование\s+СИ[:\s]+([^\n\r]{2,100})',
            r'Наименование[:\s]+([^\n\r]{2,100})',
        ]:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                candidates.append(match.group(1).strip())

        # Helpers
        junk_prefixes = ('прибора', 'средства', 'нормативного', 'документа', 'методики', 'поверки')
        device_keywords = (
            'преобразователь', 'датчик', 'термометр', 'термопреобразователь',
            'уровнемер', 'расходомер', 'счетчик', 'манометр', 'вольтметр',
            'амперметр', 'анализатор', 'система', 'измеритель', 'регулятор',
            'клапан', 'преобразователи', 'датчики', 'термометры',
        )

        def _split_glued_words(name: str) -> str:
            # Split Cyrillic word glued to Latin/digits: "давленияМетран" -> "давления Метран"
            # Use explicit ranges without IGNORECASE so only real script transitions match.
            name = re.sub(r'([а-яё])([A-Za-z0-9])', r'\1 \2', name)
            name = re.sub(r'([A-Za-z0-9])([а-яё])', r'\1 \2', name)
            # Also handle Latin glued to Cyrillic capital if any
            name = re.sub(r'([А-ЯЁ])([A-Za-z0-9])', r'\1 \2', name)
            name = re.sub(r'([A-Za-z0-9])([А-ЯЁ])', r'\1 \2', name)
            return name

        def _score_candidate(name: str) -> int:
            lower = name.lower()
            score = 0
            if any(k in lower for k in device_keywords):
                score += 3
            if re.search(r'[а-яё]{4,}', lower):
                score += 1
            if re.match(r'^(протокол|аккред|реестр|уникальный|заводской|год|владел|принадлеж|документ|методик|норматив)', lower):
                score -= 5
            if len(name) >= 10 and len(name) <= 120:
                score += 1
            return score

        scored = []
        for raw in candidates:
            # «ТП типа: ТХА» — готовое название, не отрезаем тип как модель.
            if re.match(r'^[А-ЯЁA-Z]{2,8}\s+типа:', raw):
                scored.append((_score_candidate(raw), raw.strip()))
                continue
            name = raw
            name = re.sub(r'^средств[ао]\s+измерений[:\s]*', '', name, flags=re.IGNORECASE)
            name = re.sub(r'^прибора\s+', '', name, flags=re.IGNORECASE)
            name = re.sub(r'^типа', '', name, flags=re.IGNORECASE).strip()

            # Split glued words first
            name = _split_glued_words(name)

            # Split by semicolon: first part is usually the name
            if ';' in name:
                name = name.split(';')[0].strip()

            # Split by comma for model codes
            while ',' in name:
                parts = [p.strip() for p in name.split(',')]
                last = parts[-1]
                before = parts[-2] if len(parts) >= 2 else ''
                generic_abbrev = re.match(r'^[А-ЯA-Z]{2,4}$', last) and not re.search(r'\d', last)
                if generic_abbrev:
                    name = ','.join(parts[:-1]).strip()
                    break
                mod_series = re.match(r'^([А-ЯA-Z]{2,4})\s+серия$', last)
                if mod_series:
                    name = ','.join(parts[:-1]).strip()
                    break
                if 'и' in before or 'и' in last:
                    break
                if len(last) <= 30 and (
                    re.search(r'\d', last)
                    or re.search(r'[-/]', last)
                    or re.match(r'^[A-ZА-Я]{2,}\s*\d', last)
                ):
                    name = ','.join(parts[:-1]).strip()
                else:
                    break

            # Remove trailing model tokens
            words = name.split()
            while len(words) >= 2:
                last = words[-1]
                prev = words[-2]
                m = re.match(r'^([A-Za-zА-Яа-яЁё]{3,})(\d[\w\.\-/]*)$', last)
                if m:
                    words[-1] = m.group(1)
                    break
                common_prefixes = ('измерительный', 'преобразователь', 'давления', 'уровня',
                                   'температуры', 'расхода', 'типа', 'модель', 'серии', 'серия', 'тип')
                prefix_re = '|'.join(re.escape(p) for p in common_prefixes)
                m2 = re.match(rf'^({prefix_re})([A-ZА-Я0-9][A-Za-zА-Яа-яЁё0-9\.\-/]*)$', last)
                if m2:
                    words[-1] = m2.group(1)
                    break
                is_generic_abbrev = (
                    re.match(r'^[A-ZА-Я]{2,4}$', last)
                    and not re.search(r'\d', last)
                    and len(last) <= 4
                )
                if is_generic_abbrev and (prev == 'и' or prev.endswith(',') or prev.lower() == 'и'):
                    break
                if is_generic_abbrev:
                    words.pop()
                    continue
                if last.lower() == 'серия' and re.match(r'^[A-ZА-Я]{2,4}$', prev):
                    words.pop()
                    continue
                if re.match(r'^[A-Za-zА-Яа-яЁё0-9\.\-/]+$', last) and (
                    re.search(r'\d', last) or re.match(r'^[A-ZА-Я]{2,}', last)
                ):
                    words.pop()
                elif len(words) >= 3 and re.match(r'^\d+$', prev) and re.match(r'^\d[\d\.]+$', last):
                    words.pop()
                    words.pop()
                else:
                    break
            name = ' '.join(words)

            if name.lower().startswith(junk_prefixes):
                continue
            if len(name) <= 2:
                continue
            scored.append((_score_candidate(name), name))

        if not scored:
            return None
        scored.sort(key=lambda x: (-x[0], -len(x[1])))
        return scored[0][1]

    def _extract_device_type(self, text: str) -> str | None:
        """Extract device type/modification."""
        # Форма МПИ-4: «ТП типа: ТХА» — тип записан отдельной строкой,
        # без слова «Наименование». Иначе regex цепляет шапку таблицы.
        match = re.search(r'\n\s*[А-ЯЁA-Z]{2,8}\s+типа:\s*([^\n\r]{1,40})', text)
        if match:
            return match.group(1).strip()

        # Pattern A: type on the line AFTER a "наименование, тип, модификация:" block
        match = re.search(
            r'Наименование[,\s]+тип[^:\n]*:\s*[^\n\r]+\n\s*([^\n\r]{2,60})',
            text, re.IGNORECASE
        )
        if match:
            val = match.group(1).strip()
            if not re.search(r'^\d+\.|^(?:Заводской|Дата|Регистрационный|Принадлеж)', val, re.IGNORECASE):
                return val

        # Pattern B: from the device name line, extract the type part
        match = re.search(r'\n([^\n\r]{3,120})\n\s*наименование[,\s]*тип', text, re.IGNORECASE)
        if match:
            line = match.group(1).strip()
            # Semicolon: second part is usually type
            if ';' in line:
                type_part = line.split(';', 1)[1].strip()
                if len(type_part) > 1:
                    return type_part

            # Comma: last comma-separated chunk that looks like a model
            if ',' in line:
                parts = [p.strip() for p in line.split(',')]
                description_markers = {'если', 'входят', 'автономных', 'состав', 'перечень', 'согласно'}
                for part in reversed(parts[1:]):
                    lowered = part.lower()
                    if any(m in lowered for m in description_markers):
                        continue
                    if re.search(r'\d', part) or re.match(r'^[A-ZА-Я]{2,}', part):
                        clean = re.split(r'\s+(?:если|входят|согласно|состав)', part, flags=re.IGNORECASE)[0]
                        return clean.strip() if len(clean.strip()) > 1 else None

            # No comma/semicolon — trailing model-like tokens
            words = line.split()
            type_words: list[str] = []
            # Collect trailing words that look like model codes
            for w in reversed(words):
                # Handle glued tokens like "измерительный3051S" or "типаAPR"
                m = re.match(r'^([a-zа-яё]+?)([A-ZА-Я0-9][A-Za-zА-Яа-яЁё0-9\.\-/]*)$', w)
                if m:
                    common_prefixes = ('измерительный', 'преобразователь', 'давления', 'уровня',
                                       'температуры', 'расхода', 'типа', 'модель', 'серии', 'серия', 'тип')
                    if m.group(1).lower() in common_prefixes:
                        type_words.insert(0, m.group(2))
                    else:
                        type_words.insert(0, w)
                    continue
                if re.match(r'^[A-Za-zА-Яа-яЁё0-9\.\-/]+$', w) and (re.search(r'\d', w) or re.match(r'^[A-ZА-Я]{2,}', w)) or w.isdigit() and type_words:
                    type_words.insert(0, w)
                else:
                    break
            if type_words and len(' '.join(type_words)) > 1:
                # Also include a preceding digit if present (e.g. "2 232.50.160")
                idx = len(words) - len(type_words)
                if idx > 0 and re.match(r'^\d+$', words[idx - 1]):
                    type_words.insert(0, words[idx - 1])
                return ' '.join(type_words)

        patterns = [
            r'Тип,?\s+модификация\s+средства\s+измерений[:\s]+([^\n\r]+)',
            r'Тип,?\s+модификация[:\s]+([^\n\r]+)',
            r'Тип[:\s]+([^\n\r]+)',
            r'Модификация[:\s]+([^\n\r]+)',
        ]
        type_val = self._match_first(text, patterns)
        if type_val and not re.search(r'согласно|реестра|состав|автономных|перечень', type_val, re.IGNORECASE):
            return type_val
        return None

    def _extract_serial_number(self, text: str, file_name: str | None = None) -> str | None:
        """Extract serial number from text or file name."""
        # Compact serial token (letters, digits, dashes, slashes). Some serials have a single space inside.
        serial_tok = r'[A-Za-zА-Яа-яЁё0-9\-/]+(?:\s[A-Za-zА-Яа-яЁё0-9\-/]+)?'

        # Look for block "Заводской номер (номера): X" or "Заводской номер СИ: X" first
        match = re.search(
            r'заводской\s+номер\s*(?:\(номера\)|\s+СИ)?\s*[:\s]+(' + serial_tok + r')',
            text, re.IGNORECASE
        )
        serial = match.group(1).strip() if match else None

        if not serial:
            # Value on next line after placeholder (take only first token on that line)
            patterns = [
                r'заводской\s+номер\s*(?:\(номера\)|\s+СИ)?.*?\n\s*(' + serial_tok + r')',
                r'серийный\s+номер.*?\n\s*(' + serial_tok + r')',
                r'зав\.\s*№?[:\s]+(' + serial_tok + r')',
                r'№\s*заводской[:\s]+(' + serial_tok + r')',
            ]
            serial = self._match_first(text, patterns)

        if not serial:
            # Табличная форма без слова «Заводской номер» (протоколы на ТП,
            # форма МПИ-4): номер стоит во втором столбце таблицы.
            #   ТП   Номер  Класс  Владелец ...
            #   ТХА  6686   2      ООО "РИ-ИНВЕСТ"
            table_header = re.search(
                r'^[^\n]*\bНомер\b[^\n]*\bКласс\b[^\n]*\bВладелец\b[^\n]*$',
                text,
                re.MULTILINE,
            )
            if table_header:
                start = table_header.end()
                for line in text[start:start + 400].split('\n')[1:5]:
                    row = re.match(r'^\s*[^\s]+\s+([^\s]+)\s+\d+\s+', line)
                    if row:
                        candidate = row.group(1).strip(" ,;.-")
                        if re.search(r'\d', candidate):
                            serial = candidate
                        break

        if serial:
            # Clean up artifacts
            serial = re.sub(r'^\(номера\):\s*', '', serial)
            serial = re.sub(r'[();]', '', serial)
            serial = serial.strip()
            # Skip if it looks like a label
            if re.match(r'^(?:Год\s+выпуска|наименование|документ|методика|все\s+цифры)', serial, re.IGNORECASE):
                serial = None
            # Stop at label phrases that sometimes follow the real serial on the same line
            elif re.search(r'\b(?:Год(?:\s+выпуска)?|наименование|документ|методика|заводской|номер)', serial, re.IGNORECASE):
                serial = re.split(r'\b(?:Год(?:\s+выпуска)?|наименование|документ|методика|заводской|номер)', serial, flags=re.IGNORECASE)[0].strip()
                if len(serial) <= 1:
                    serial = None
            elif len(serial) <= 1 or len(serial) > 40:
                serial = None

        # If serial ends with a small integer (likely table row number leaked in), trim it.
        # Не трогаем случаи вроде «A 59» / «S 12», где короткий хвост — часть номера.
        if serial:
            parts = serial.split()
            previous_is_single_letter = len(parts) > 1 and len(parts[-2]) == 1 and parts[-2].isalpha()
            if (
                len(parts) > 1
                and parts[-1].isdigit()
                and len(parts[-1]) <= 2
                and not previous_is_single_letter
            ):
                serial = ' '.join(parts[:-1]).strip()
                if len(serial) <= 1:
                    serial = None

        # Fallback: extract from file name (имя файла обычно содержит полный номер,
        # в т.ч. составной: «№ S V-K7B65110», «№ 828-1 828»).
        if not serial and file_name:
            base = re.sub(r'\.pdf$', '', file_name, flags=re.IGNORECASE).strip()
            # Дата в начале имени файла — это не заводской номер
            # («2026.04.23 - 6686 (МПИ-4).pdf» → «6686»).
            base = re.sub(
                r'^\s*\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}\s*[-–—№]?\s*', '', base
            )
            base = re.sub(
                r'^\s*\d{1,2}[.\-/]\d{1,2}[.\-/]\d{4}\s*[-–—№]?\s*', '', base
            )
            # Хвостовое уточнение в скобках — не часть номера.
            base = re.sub(r'\s*\([^)]*\)\s*$', '', base)
            match = re.search(r'№\s*([^()\n]+?)\s*(?:\(|\.pdf|$)', base, re.IGNORECASE)
            if match:
                serial = match.group(1).strip()
            else:
                candidate = base.strip(" -–—")
                # Мусорные имена без цифр («protocol.pdf») номером не считаем.
                if re.search(r'\d', candidate):
                    serial = candidate

        if serial:
            serial = re.sub(r'\s+', ' ', serial).strip(" ,;.-")

        return serial

    def _extract_mit_number(self, text: str) -> str | None:
        """Extract MIT number (номер ОТ / госреестра) like '47279-11', '4041-93', '23410-13'.

        Strategy:
          1. Two-sided pattern: a registry label line ("...реестра СИ РФ"), then the
             number, then the "номер по ... реестру" label line — covers the standard
             layout where the MIT number sits between two registry captions.
          2. Line scan: from each registry-marker line look below for a self-contained
             number (±3 lines). Marker must be a real registry-СИ/government-market
             phrase so we don't latch onto e.g. "...в реестре аккредитованных лиц".
          3. Fallback: whole-text search, longer numbers first.
        Numbers that are part of a method/equation of the form "N-N-YYYY" (e.g.
        МП 208-088-2018) and model/type fragments like "Метран 286-02" are avoided.
        """
        if not text:
            return None

        # 0. Стандартная шапка протокола: номер ОТ стоит строкой сразу после
        #    «Наименование прибора …». Это самый надёжный источник — раньше regex
        #    мог поймать номер методики (напр. «НА.ГНМЦ.0147-17»).
        after_name = re.search(
            r'Наименование\s+прибора[^\n]*\n\s*(\d{3,6}-\d{2,4})(?![-\d])',
            text,
            re.IGNORECASE,
        )
        if after_name:
            return after_name.group(1)

        # 1. Two-sided layout: registry label → number → "номер по реестру" label.
        two_side = re.search(
            r'[^\n]*реестр[а-яё]*\s+СИ[^\n]*\n'
            r'\s*(?<![-\d])(\d{3,6}-\d{2,4})(?![-\d])\s*\n'
            r'[^\n]*номер\s+по\s+[^\n]*реестр[^\n]*',
            text,
            re.IGNORECASE,
        )
        if two_side:
            return two_side.group(1)

        # 2. Line scan below registry markers (real СИ/government-market phrases).
        marker_re = re.compile(
            r'реестр[а-яА-ЯёЁ]*\s+СИ\b'       # "реестра СИ" / "в реестре СИ"
            r'|гос\.?\s*реестр'                # "Гос. реестр" / "госреестр"
            r'|номер\s+по\s+[^\n]*реестр'      # "номер по Государственному реестру"
            r'|номер\s+в\s+реестре',           # "номер в реестре СИ"
            re.IGNORECASE,
        )
        standalone_re = re.compile(r'^\s*(\d{3,6}-\d{2,4})\s*$')
        # Токен «настоящего» номера ОТ: не внутри слова/после точки
        # (иначе ловятся «НА.ГНМЦ.0147-17»), но допускает OCR-мусор вокруг
        # («65(cid:9)554-16»).
        mit_token = r'(?<![\w.\-])\d{3,6}-\d{2,4}(?![\w\-])'
        lines = text.split('\n')
        for i, line in enumerate(lines):
            if not marker_re.search(line):
                continue
            end = min(len(lines), i + 4)
            window = '\n'.join(lines[i:end])
            for candidate_line in lines[i:end]:
                match = standalone_re.match(candidate_line)
                if match:
                    return match.group(1)
            match = re.search(mit_token, window)
            if match:
                return match.group(0)

        # 3. Fallback — whole text, longer numbers first.
        patterns = [
            r'(?<![\w.\-])\d{5,6}-\d{2,4}(?![\w\-])',
            r'(?<![\w.\-])\d{3,6}-\d{2,4}(?![\w\-])',
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(0)
        return None

    def _extract_manufacture_year(self, text: str) -> int | None:
        """Extract manufacture year."""
        patterns = [
            r'(?:\d+\.\s*)?Год\s+выпуска[:\s]+(\d{4})',
            r'(?:\d+\.\s*)?Дата\s+выпуска[:\s]+(\d{4})',
            r'(?:\d+\.\s*)?Год\s+изготовления[:\s]+(\d{4})',
            r'(?:\d+\.\s*)?Год\s+выпуска\D+(\d{4})',
        ]
        year_str = self._match_first(text, patterns)
        if year_str:
            try:
                year = int(year_str)
                if 1980 <= year <= 2030:
                    return year
            except ValueError:
                pass
        return None

    # Слова-«шум»: заголовки таблиц и названия полей формы, которые regex
    # иногда ловит вместо названия организации (напр. «Владелец Диапазон
    # температуры, ℃ …» из шапки таблицы или «Принадлежность: Юридическое лицо»).
    _OWNER_NOISE = (
        "диапазон", "диаметр", "масса", "класс", "разряд", "замечания",
        "юридическое лицо", "физическое лицо", "нормативный документ",
        "технические характеристики", "установленный диапазон",
        "заводской номер", "год выпуска", "дата выпуска", "средства поверки",
        "регистрационный номер", "номер по государственному реестру",
        "наименование", "принадлежн", "принадлежащ", "внешнему осмотру",
        "поверитель", "методика", "значение", "параметр", "результат",
    )
    # Название организации по аббревиатуре — сильный признак заказчика.
    _ORG_RE = re.compile(
        r'\b(?:ООО|ОАО|ЗАО|ПАО|НАО|АО|ИП|ФГУП|ГУП|МУП|ФГБУ|АНО)\b'
        r'\s*[«"\']?[^\n«»"\',;]{2,90}',
        re.IGNORECASE,
    )

    def _extract_owner(self, text: str) -> str | None:
        """Extract owner organization.

        Перебирает кандидатов по приоритету: сначала подписанные поля
        («Принадлежность», «Владелец», «Организация»), затем — название
        организации по аббревиатуре (ООО/АО/…). Первый кандидат, который
        похож на реальное название (а не на заголовок таблицы/поле формы),
        и возвращается.
        """
        if not text:
            return None

        patterns = [
            r'(?:\d+\.\s*)?Принадлеж\w*[:\s]+([^\n\r]{3,120})',
            r'(?:\d+\.\s*)?Владелец\s+средства\s+измерений[:\s]+([^\n\r]{3,120})',
            r'(?:\d+\.\s*)?Владелец[:\s]+([^\n\r]{3,120})',
            r'(?:\d+\.\s*)?Организация[-\s]*владелец[:\s]+([^\n\r]{3,120})',
            r'(?:\d+\.\s*)?Организация[:\s]+([^\n\r]{3,120})',
        ]
        candidates: list[str] = []
        for pattern in patterns:
            candidates.extend(m.group(1) for m in re.finditer(pattern, text, re.IGNORECASE))
        candidates.extend(m.group(0) for m in self._ORG_RE.finditer(text))

        for raw in candidates:
            owner = self._clean_owner(raw)
            if owner:
                return owner
        return None

    def _clean_owner(self, raw: str) -> str | None:
        """Очистить кандидата и отбросить шум (заголовки таблиц, поля формы)."""
        owner = raw
        # ИНН/КПП в любом виде, включая разбитый OCR пробелами: «ИНН 8 901001822»
        owner = re.sub(
            r'\s*,?\s*ИНН\s*(?:/\s*КПП)?\s*:?\s*[\d\s]*', ' ', owner, flags=re.IGNORECASE
        )
        # «Голый» хвостовой ИНН, который OCR разбил пробелами (≥10 цифр)
        tail_digits = re.search(r'(?:\s*\d){10,}\s*$', owner)
        if tail_digits:
            owner = owner[:tail_digits.start()]
        owner = re.sub(r'["«»\']', '', owner)
        # Название организации заканчивается на первом разделителе
        owner = re.split(r'[;,]\s*', owner)[0]
        # Убрать хвостовые нумерованные заголовки («3. Дата выпуска: …»)
        owner = re.sub(r'\s*\d+\.\s*[^\s]+.*$', '', owner)
        owner = re.sub(r'\s+', ' ', owner).strip(" ,;.-")

        if len(owner) < 4:
            return None
        lowered = owner.lower()
        if any(noise in lowered for noise in self._OWNER_NOISE):
            return None
        if not re.search(r'[А-Яа-яЁёA-Za-z]{2,}', owner):
            return None
        return owner


    def _extract_verification_date(self, text: str) -> str | None:
        """Extract verification date in YYYY-MM-DD format."""
        # Look for "Дата поверки:" near the end of the document (after "Заключение:")
        # This avoids picking up certificate dates
        conclusion_match = re.search(r'Заключение:.*?(\n\n|\Z)', text, re.DOTALL)
        search_text = conclusion_match.group(0) if conclusion_match else text

        # Pattern: "Дата поверки: 01.12.2025 г."
        match = re.search(r'Дата\s+поверки[:\s]+(\d{1,2})[\.\-/](\d{1,2})[\.\-/](\d{4})', search_text)
        if match:
            day, month, year = match.groups()
            return f"{year}-{month.zfill(2)}-{day.zfill(2)}"

        # Pattern: "Дата поверки: 31 марта 2026 г." (месяц словом)
        match = re.search(r'Дата\s+поверки[:\s]+(\d{1,2})\s+([А-Яа-яЁё]+)\s+(\d{4})', search_text)
        if match:
            day, month_ru, year = match.groups()
            month = self._month_from_word(month_ru)
            if month:
                return f"{year}-{month}-{day.zfill(2)}"

        # Header fallback: "№ 04/2067/26 от 23.04.2026" — в некоторых формах
        # (например, протоколы на ТП по МПИ-4) отдельной строки «Дата поверки» нет.
        match = re.search(
            r'№\s*[\d/]+[\s\S]{0,120}?\bот\s+'
            r'(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})',
            text[:800],
        )
        if match:
            day, month, year = match.groups()
            return f"{year}-{month.zfill(2)}-{day.zfill(2)}"

        # Fallback: "от 11.01.2024г." - but only in the last 1000 chars
        last_part = text[-1000:]
        match = re.search(r'от\s+(\d{1,2})[\.\-/](\d{1,2})[\.\-/](\d{4})', last_part)
        if match:
            day, month, year = match.groups()
            return f"{year}-{month.zfill(2)}-{day.zfill(2)}"

        # Pattern: "11 января 2024"
        match = re.search(r'(\d{1,2})\s+(\w+)\s+(\d{4})', last_part)
        if match:
            day, month_ru, year = match.groups()
            month = self._month_from_word(month_ru)
            if month:
                return f"{year}-{month}-{day.zfill(2)}"

        # Pattern: "2024-01-11"
        match = re.search(r'(\d{4})[\.\-/](\d{1,2})[\.\-/](\d{1,2})', last_part)
        if match:
            year, month, day = match.groups()
            return f"{year}-{month.zfill(2)}-{day.zfill(2)}"

        return None

    def _extract_verifier(self, text: str) -> str | None:
        """Extract verifier name.

        Handles both formats:
            Поверитель: Большаков С.Н.
            Кадыков П. Ю.
            Поверитель:
        """
        # Pattern A: name after "Поверитель:"
        match = re.search(r'поверитель[:\s]*\n\s*([^\n\r]+)', text, re.IGNORECASE)
        verifier = match.group(1).strip() if match else None
        if verifier and not re.search(r'подпись|фамилия|инициалы', verifier, re.IGNORECASE):
            verifier = normalize_verifier(verifier)
            if len(verifier) > 3:
                return verifier

        # Pattern B: name on line immediately BEFORE "Поверитель:"
        match = re.search(r'\n\s*([^\n\r]{5,40})\s*\n\s*Поверитель[:\s]*\s*$', text, re.IGNORECASE | re.MULTILINE)
        if match:
            verifier = match.group(1).strip()
            verifier = normalize_verifier(verifier)
            if len(verifier) > 3 and not re.search(r'подпись|фамилия|инициалы', verifier, re.IGNORECASE):
                return verifier

        # Fallback: inline pattern
        match = re.search(r'поверитель[:\s]+([^\n\r]+)', text, re.IGNORECASE)
        if match:
            verifier = match.group(1).strip()
            if not re.search(r'подпись|фамилия|инициалы', verifier, re.IGNORECASE):
                verifier = normalize_verifier(verifier)
                if len(verifier) > 3:
                    return verifier
        return None

    def _extract_temperature(self, text: str) -> float | None:
        """Extract temperature."""
        patterns = [
            r'температура[^\d]*(\d+[\.,]?\d*)\s*°?\s*С',
            r'температура[^\d]*(\d+[\.,]?\d*)',
            r'Температура\D+(\d+[\.,]?\d*)',
        ]
        temp_str = self._match_first(text, patterns)
        if temp_str:
            try:
                return float(temp_str.replace(',', '.'))
            except ValueError:
                pass
        return None

    def _extract_humidity(self, text: str) -> float | None:
        """Extract humidity."""
        patterns = [
            r'влажность[^\d]*(\d+[\.,]?\d*)\s*%',
            r'влажность[^\d]*(\d+[\.,]?\d*)',
            r'Влажность\D+(\d+[\.,]?\d*)',
        ]
        hum_str = self._match_first(text, patterns)
        if hum_str:
            try:
                return float(hum_str.replace(',', '.'))
            except ValueError:
                pass
        return None

    def _extract_pressure(self, text: str) -> float | None:
        """Extract pressure."""
        patterns = [
            r'давление[^\d]*(\d+[\.,]?\d*)\s*(?:кПа|гПа|hPa)',
            r'давление[^\d]*(\d+[\.,]?\d*)',
            r'Давление\D+(\d+[\.,]?\d*)',
        ]
        press_str = self._match_first(text, patterns)
        if press_str:
            try:
                return float(press_str.replace(',', '.'))
            except ValueError:
                pass
        return None

    def _extract_methodology(self, text: str) -> str | None:
        """Extract verification methodology (multi-line aware)."""
        # Pattern 1: multi-line capture until a clear boundary
        boundaries = r'(?:\n\s*(?:\d+\.\s*)?Средства\s+поверки|\n\s*(?:\d+\.\s*)?Условия\s+поверки|Технические\s+характеристики|Заключение|Дата\s+поверки)'
        labels = (
            r'(?:\d+\.\s*)?'
            r'(?:'
            r'Наименование\s+нормативного\s+документа\s+(?:(?:на\s+методику|по)\s+)?поверк(?:и|е)'
            r'|Нормативный\s+документ\s+на\s+методику\s+поверки'
            r'|Документ\s+на\s+методику\s+поверки'
            r'|Методика\s+поверки'
            r')'
        )
        match = re.search(
            labels + r'\s*[:\s]+'
            r'(.+?)' + boundaries,
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if match:
            method = match.group(1)
            method = re.sub(r'\s+', ' ', method).strip()
            method = re.sub(r'наименование\s+и\s+номер\s+документа', ' ', method, flags=re.IGNORECASE)
            method = re.sub(r'"\s*Методика\s+поверки\s*"', '', method, flags=re.IGNORECASE)
            method = re.sub(r'«\s*', '«', method)
            method = re.sub(r'\s*»', '»', method)
            # Ensure matching quotes are closed
            open_q = method.count('«')
            close_q = method.count('»')
            if open_q > close_q:
                method += '»'
            method = re.sub(r'\s+', ' ', method).strip()
            method = re.sub(r'^[\s"«»\'„.,]+|[\s"«»\'„.,]+$', '', method)
            if self._is_valid_methodology(method):
                return method

        # Fallback: content inside «...» or "..." near "Методика поверки"
        match = re.search(r'Методика\s+поверки[^«"]*[«"]([^»"]{10,200})[»"]', text, re.IGNORECASE)
        if match:
            method = match.group(1).strip()
            if self._is_valid_methodology(method):
                return method

        # Fallback: find methodology reference codes like МИ ..., МП ..., ГОСТ ... near the phrase
        match = re.search(
            r'((?:МИ|МП|ГОСТ|РЭ)[-\s]*[\d\.\-/]+[^\n\r]{0,250}?(?:Методика\s+поверки|поверки))',
            text, re.IGNORECASE
        )
        if match:
            method = match.group(1).strip()
            # Trim after closing quote if present
            method = re.split(r'["»]', method)[0].strip()
            if self._is_valid_methodology(method):
                return method

        # Fallback to single-line patterns
        patterns = [
            r'Методика\s+поверки[:\s]+([^\n\r]+)',
            r'Методика[:\s]+([^\n\r]+)',
            r'по\s+методике[:\s]+([^\n\r]+)',
        ]
        method = self._match_first(text, patterns)
        if method:
            method = re.sub(r'"\s*Методика\s+поверки\s*"', '', method, flags=re.IGNORECASE)
            method = re.sub(r'^[\s"«»\'„.,]+|[\s"«»\'„.,]+$', '', method)
            method = method.strip()
            if self._is_valid_methodology(method):
                return method
        return None

    def _is_valid_methodology(self, value: str | None) -> bool:
        """Reject garbage methodology fragments."""
        if not value:
            return False
        v = value.strip()
        if len(v) < 8 or len(v) > 200:
            return False
        if v.lower() == 'поверки':
            return False
        # Must contain a document code if very long, or be short with digits
        has_code = bool(re.search(r'(?:М[ИП]|ГОСТ|РЭ|ГСИ)\s*[\d\.\-/]', v, re.IGNORECASE))
        # Also match manufacturer codes like КУВФ.405210.003 or КУВФ.405210.003 МП
        if not has_code:
            has_code = bool(re.search(r'[A-ZА-Яa-zа-я]{2,}\.\d+(?:\.\d+)+\s*(?:М[ИП])?\b', v))
        has_digit = bool(re.search(r'\d', v))
        if not has_code and not has_digit and not (
            15 <= len(v) <= 80
            and re.search(r'[а-яё]', v, re.IGNORECASE)
            and len(v.split()) >= 2
        ):
            return False
        if not has_code and len(v) > 80:
            return False
        # Reject section headers or template text fragments
        # Only apply when no official doc code is present (avoid rejecting
        # valid methodology names like "ГОСТ 8.461 ... Методы и средства поверки")
        if not has_code:
            garbage = [
                r'средства\s+поверки',
                r'условия\s+поверки',
                r'проведение\s+поверки',
                r'наименование\s+юридического',
                r'описание\s+средства',
                r'назначение\s+средства',
            ]
            v_lower = v.lower()
            if any(re.search(g, v_lower) for g in garbage):
                return False
        return True

    def _extract_result(self, text: str) -> str | None:
        """Extract verification result."""
        text_lower = text.lower()
        if 'пригод' in text_lower or 'соответств' in text_lower:
            return 'suitable'
        elif 'непригод' in text_lower or 'не соответств' in text_lower:
            return 'unsuitable'
        return None

    def _normalize_unit(self, unit: str) -> str | None:
        """Normalize a captured unit string to canonical form; return None if it doesn't look like a unit."""
        if not unit:
            return None
        u = unit.strip().lower()
        u = re.sub(r'[;,.\s]+$', '', u)
        aliases = {
            'кгс/см²': 'кгс/см²', 'кгс/см2': 'кгс/см²',
            'м³/ч': 'м³/ч', 'м3/ч': 'м³/ч',
            'мм': 'мм', 'см': 'см',
            'мпа': 'МПа', 'мПа': 'МПа', 'МПа': 'МПа',
            'кпа': 'кПа', 'кПа': 'кПа',
            'gpa': 'гПа', 'hpa': 'hPa',
            'па': 'Па', 'Па': 'Па',
            'bar': 'bar', 'бар': 'bar',
            '% нкпр': '% НКПР', '%нкпр': '% НКПР',
            '°c': '°C', '°с': '°C',
            '%': '%',
        }
        if u in aliases:
            return aliases[u]
        # Allow simple units not in alias list if they look like a unit (no long cyrillic words)
        if re.match(r'^[°a-zа-я0-9/³²%\-]+$', u, re.IGNORECASE) and len(u) <= 12:
            return unit.strip()
        return None

    def _extract_range(self, text: str, file_path: str | None = None) -> str | None:
        """Extract measurement range from text/table."""
        # 1. Prefer explicit range statement in the protocol text
        explicit_patterns = [
            # "Установленный диапазон измерений: ... (unit) X…+Y" (unit before numbers)
            (r'Установленный\s+диапазон\s+измерений[:\s]+'
             r'.{0,200}?\(?([°\w/³²]{1,10})\)?\s+([-+]?[\d\.,]+)\s*[\.…]{1,3}\s*\+?\s*([\d\.,]+)', 2, 3, 1),
            # "Установленный диапазон измерений: ... (unit) X-Y"
            (r'Установленный\s+диапазон\s+измерений[:\s]+'
             r'.{0,200}?\(?([°\w/³²]{1,10})\)?\s+([-+]?[\d\.,]+)\s*[-–—]\s*([\d\.,]+)', 2, 3, 1),
            # "Установленный диапазон измерений: ... от X до Y unit"
            (r'Установленный\s+диапазон\s+измерений[:\s]+'
             r'.{0,200}?от\s+([\d\.,\-]+)\s+до\s+([\d\.,\-]+)\s*([°\w/³²]{1,10})', 1, 2, 3),
            # "Установленный диапазон измерений: ... X…+Y unit" (ellipsis may be U+2026 or 2-3 dots)
            (r'Установленный\s+диапазон\s+измерений[:\s]+'
             r'.{0,200}?([\d\.,\-]+)\s*[\.…]{1,3}\s*\+?\s*([\d\.,\-]+)\s*\(?([°\w/³²]{1,10})\)?', 1, 2, 3),
            # "Установленный диапазон измерений: ... X-Y unit"
            (r'Установленный\s+диапазон\s+измерений[:\s]+'
             r'.{0,200}?([\d\.,\-]+)\s*[-–—]\s*([\d\.,\-]+)\s*([°\w/³²]{1,10})', 1, 2, 3),
            # "Диапазон измерений (X-Y) unit" when on same line as label
            (r'Диапазон\s+измерений\s*[:\s]*\(?([\d\.,]+)\s*[-–—]\s*([\d\.,]+)\)?\s*([\w/°³²%]{1,20})', 1, 2, 3),
            # Generic "от X до Y unit" within 200 chars of verification-related words
            (r'(?:поверки|измерения)\s*.{0,200}?от\s+([\d\.,]+)\s+до\s+([\d\.,]+)\s+([\w/°³²%]{1,20})', 1, 2, 3),
        ]
        for pattern, g1, g2, g3 in explicit_patterns:
            match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
            if match:
                u = self._normalize_unit(match.group(g3))
                if u:
                    return f"({match.group(g1)}-{match.group(g2)}) {u}"

        # 2. Extract from pdfplumber tables if file_path is available
        if file_path and file_path.lower().endswith('.pdf'):
            try:
                table_range = self._extract_range_from_tables(file_path)
                if table_range:
                    return table_range
            except Exception:
                pass

        # 3. Fallback: try a strict "от X до Y unit" inside the verification section only
        table_match = re.search(
            r'(?:Определение|Проведение|Проведение\s+поверки)[^\n]*(?:\n[^\n]*){0,3}\n'
            r'(.{0,2500}?)(?:Заключение|Дата\s+поверки)',
            text, re.IGNORECASE | re.DOTALL
        )
        if table_match:
            table_text = table_match.group(1)
            m = re.search(r'от\s+([\d\.,]+)\s+до\s+([\d\.,]+)\s+([\w/°³²%]{1,20})', table_text, re.IGNORECASE)
            if m:
                u = self._normalize_unit(m.group(3))
                if u:
                    return f"({m.group(1)}-{m.group(2)}) {u}"

        return None

    def _extract_range_from_tables(self, file_path: str) -> str | None:
        """Use pdfplumber structured tables to determine measurement range."""
        import pdfplumber

        unit_aliases = {
            'кгс/см²': 'кгс/см²', 'кгс/см2': 'кгс/см²',
            'м³/ч': 'м³/ч', 'м3/ч': 'м³/ч',
            'мм': 'мм',
            'мпа': 'МПа', 'мПа': 'МПа', 'МПа': 'МПа',
            'кпа': 'кПа', 'кПа': 'кПа',
            'gpa': 'гПа', 'hpa': 'hPa',
            'па': 'Па', 'Па': 'Па',
            'bar': 'bar', 'бар': 'bar',
            '% нкпр': '% НКПР',
            '°c': '°C', '°с': '°C',
            '%': '%',
        }

        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                for table in tables:
                    if not table or len(table) < 3:
                        continue

                    # Flatten header/subheader rows
                    header_texts = []
                    for ridx in range(min(2, len(table))):
                        row_texts = [str(cell or '').replace('\n', ' ').strip().lower() for cell in table[ridx]]
                        header_texts.append(row_texts)

                    # Find candidate column index (measured/etalon column)
                    candidate_idx = None
                    for col in range(len(header_texts[0])):
                        col_text = ' '.join(
                            header_texts[r][col] if col < len(header_texts[r]) else ''
                            for r in range(len(header_texts))
                        )
                        if any(k in col_text for k in ['задаваемое', 'эталон', 'действительное', 'результат измерения']):
                            candidate_idx = col
                            break
                    if candidate_idx is None:
                        candidate_idx = 0

                    # Determine unit from candidate column header/subheader first
                    unit = None
                    for ridx in range(len(header_texts)):
                        if candidate_idx < len(header_texts[ridx]):
                            cell = header_texts[ridx][candidate_idx]
                            for alias, canonical in unit_aliases.items():
                                if alias.lower() in cell:
                                    unit = canonical
                                    break
                            if unit:
                                break
                    # Fallback: scan any header cell
                    if unit is None:
                        for ridx in range(len(header_texts)):
                            for cell in header_texts[ridx]:
                                for alias, canonical in unit_aliases.items():
                                    if alias.lower() in cell:
                                        unit = canonical
                                        break
                                if unit:
                                    break
                            if unit:
                                break

                    # Extra unit scan: look in first data rows for embedded units like "% НКПР"
                    if unit is None:
                        data_start = len(header_texts)
                        for ridx in range(data_start, min(data_start + 3, len(table))):
                            for raw_cell in table[ridx]:
                                c = str(raw_cell or '').replace('\n', ' ').strip().lower()
                                for alias, canonical in unit_aliases.items():
                                    if alias.lower() in c:
                                        unit = canonical
                                        break
                                if unit:
                                    break
                            if unit:
                                break

                    if unit is None:
                        continue

                    values = []
                    data_start = min(2, len(table))
                    for row in table[data_start:]:
                        if candidate_idx >= len(row):
                            continue
                        cell = str(row[candidate_idx] or '').strip()
                        if not cell:
                            continue
                        # Extract first number in cell
                        m = re.search(r'([\d\.,]+)', cell.replace(' ', '').replace('\n', ''))
                        if m:
                            try:
                                val = float(m.group(1).replace(',', '.'))
                                if 0 <= val < 1_000_000:
                                    values.append(val)
                            except ValueError:
                                continue

                    if len(values) >= 2:
                        # Filter out tiny outliers that are likely percentage errors
                        sorted_vals = sorted(values)
                        if len(sorted_vals) >= 3 and sorted_vals[1] > 0 and sorted_vals[0] / sorted_vals[1] < 0.05:
                            sorted_vals = sorted_vals[1:]
                        # Drop absurdly large max values (e.g. INN numbers leaked in)
                        if sorted_vals[-1] > 100_000:
                            sorted_vals = [v for v in sorted_vals if v <= 100_000]
                        if len(sorted_vals) < 2:
                            continue
                        min_val = sorted_vals[0]
                        max_val = sorted_vals[-1]
                        if max_val > min_val:
                            min_str = self._format_number(min_val)
                            max_str = self._format_number(max_val)
                            return f"({min_str}-{max_str}) {unit}"
        return None

    def _format_number(self, value: float) -> str:
        """Format float with comma decimal separator like original reports."""
        if value == int(value):
            return str(int(value))
        s = f"{value:.4f}".rstrip('0').replace('.', ',')
        return s

    def _match_first(self, text: str, patterns: list[str]) -> str | None:
        """Try patterns and return first match."""
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return None

    def _clean_value(self, value: Any) -> Any:
        """Clean extracted value."""
        if value is None:
            return None
        if isinstance(value, str):
            # Remove surrounding quotes and whitespace
            value = value.strip()
            value = re.sub(r'^[\s"«»\'„\.,]+|[\s"«»\'„\.,]+$', '', value)
            # Replace multiple spaces
            value = re.sub(r'\s+', ' ', value)
            return value if value else None
        return value

    def _calculate_confidence(self, data: dict) -> float:
        """Calculate extraction confidence."""
        required = [
            "protocol_number", "serial_number", "device_name",
            "verification_date", "verifier", "result",
            "owner", "verification_method",
        ]
        optional = ["mit_number", "device_type", "measurement_range"]

        score = 0
        for field in required:
            if data.get(field):
                score += 2

        for field in optional:
            if data.get(field):
                score += 1

        max_score = len(required) * 2 + len(optional)
        return min(1.0, score / max_score)


_extraction_service = None


def get_protocol_extraction_service():
    global _extraction_service
    if _extraction_service is None:
        _extraction_service = ProtocolExtractionService()
    return _extraction_service
