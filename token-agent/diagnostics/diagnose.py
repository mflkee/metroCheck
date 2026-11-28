#!/usr/bin/env python3
"""Диагностика цепочки token-agent → Synology Drive → backend.

Запуск на ПК, где работает token-agent:

    python diagnose.py
    python diagnose.py --agent-dir "C:\\Users\\Zonov\\token-agent"
    python diagnose.py --probe

Скрипт ничего не меняет, кроме временного файла проверки записи
(и пробного файла при --probe). Полный токен в отчёт не попадает —
только первые символы и срок жизни.

Совместим с Python 3.7+ (в том числе с портативным Python из старого
пакета token-agent).
"""
import argparse
import base64
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

EXPECTED_TOKEN_NAME = "jwt-arshin-token.json"
OLD_TOKEN_NAMES = {"arshin-token.json", "jwt-arshin-lk.json"}
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]{0,}){0,2}")

LEVEL_ORDER = {"FAIL": 0, "WARN": 1, "OK": 2, "INFO": 3}


def redact(text: str) -> str:
    """Убрать JWT из строки, оставить безопасный фрагмент."""
    text = JWT_RE.sub("eyJ...<redacted>", text)
    return text


def preview(token: str, length: int = 16) -> str:
    if not token:
        return "(пусто)"
    return token[:length] + "..." if len(token) > length else token


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def age_str(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 0:
        return "в будущем"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return "%d д %d ч %d мин" % (days, hours, minutes)
    if hours:
        return "%d ч %d мин" % (hours, minutes)
    if minutes:
        return "%d мин %d с" % (minutes, secs)
    return "%d с" % secs


def norm_path(value: Any) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(value))))
    except Exception:
        return str(value)


def parse_env_file(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return env
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in env:
            env[key] = value
    return env


def effective_env(key: str, file_env: Dict[str, str], default: str = "") -> str:
    """Повторяем логику агента: переменная окружения важнее .env."""
    if key in os.environ and os.environ[key] != "":
        return os.environ[key]
    return file_env.get(key, default)


def decode_jwt_payload(token: str) -> Optional[Dict[str, Any]]:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1].replace("-", "+").replace("_", "/")
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        decoded = base64.b64decode(payload)
        data = json.loads(decoded.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def http_get_json(url: str, timeout: float = 5.0) -> Tuple[Optional[int], Optional[Any], Optional[str]]:
    request = Request(url, headers={"User-Agent": "token-agent-diagnostics/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            try:
                return response.status, json.loads(body), None
            except Exception:
                return response.status, body[:1000], None
    except HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return exc.code, body[:1000], None
    except URLError as exc:
        return None, None, str(exc.reason)
    except Exception as exc:
        return None, None, str(exc)


def http_get_status(url: str, timeout: float = 10.0) -> Tuple[Optional[int], Optional[str]]:
    request = Request(url, headers={"User-Agent": "token-agent-diagnostics/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, response.geturl()
    except HTTPError as exc:
        return exc.code, url
    except Exception as exc:
        return None, str(exc)


def read_tail(path: Path, max_bytes: int = 300000) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read()
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def get_processes() -> List[Dict[str, str]]:
    """Список процессов: pid, name, cmdline. Работает на Windows и Linux."""
    result: List[Dict[str, str]] = []
    if os.name == "nt":
        command = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process | "
            "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            text = completed.stdout.decode("utf-8", errors="replace").strip().lstrip("\ufeff")
            data = json.loads(text) if text else []
            if isinstance(data, dict):
                data = [data]
            for item in data:
                result.append({
                    "pid": str(item.get("ProcessId", "")),
                    "name": str(item.get("Name", "") or ""),
                    "cmdline": str(item.get("CommandLine", "") or ""),
                })
            if result:
                return result
        except Exception:
            pass
        # Fallback: tasklist без командной строки
        try:
            completed = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            text = completed.stdout.decode("utf-8", errors="replace")
            for line in text.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2:
                    result.append({"pid": parts[1], "name": parts[0], "cmdline": ""})
        except Exception:
            pass
        return result

    try:
        completed = subprocess.run(
            ["ps", "-eo", "pid=,args="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
        text = completed.stdout.decode("utf-8", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                result.append({"pid": parts[0], "name": Path(parts[1].split()[0]).name, "cmdline": parts[1]})
    except Exception:
        pass
    return result


def browser_roots() -> List[Tuple[str, Path]]:
    roots: List[Tuple[str, Path]] = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        if not local:
            return roots
        base = Path(local)
        candidates = [
            ("Chrome", base / "Google" / "Chrome" / "User Data"),
            ("Chrome Beta", base / "Google" / "Chrome Beta" / "User Data"),
            ("Edge", base / "Microsoft" / "Edge" / "User Data"),
            ("Yandex", base / "Yandex" / "YandexBrowser" / "User Data"),
            ("Brave", base / "BraveSoftware" / "Brave-Browser" / "User Data"),
            ("Chromium", base / "Chromium" / "User Data"),
            ("Vivaldi", base / "Vivaldi" / "User Data"),
            ("Opera", base / "Programs" / "Opera" / "User Data"),
        ]
    else:
        home = Path.home()
        candidates = [
            ("Chrome", home / ".config" / "google-chrome"),
            ("Chromium", home / ".config" / "chromium"),
            ("Edge", home / ".config" / "microsoft-edge"),
            ("Yandex", home / ".config" / "yandex-browser"),
            ("Brave", home / ".config" / "BraveSoftware" / "Brave-Browser"),
            ("Vivaldi", home / ".config" / "vivaldi"),
            ("Opera", home / ".config" / "opera"),
        ]
    seen = set()
    for name, path in candidates:
        key = norm_path(path)
        if key in seen:
            continue
        seen.add(key)
        if path.exists():
            roots.append((name, path))
    return roots


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def read_extension_manifest(ext_path: str) -> Dict[str, Any]:
    """Дочитать manifest.json распакованного расширения, если Chrome его не сохранил."""
    if not ext_path:
        return {}
    try:
        path = Path(os.path.expandvars(os.path.expanduser(ext_path))) / "manifest.json"
        data = load_json(path)
        return data or {}
    except Exception:
        return {}


def shorten(text: str, limit: int = 180) -> str:
    text = redact(text.replace("\r", " ").replace("\n", " "))
    return text[:limit] + "..." if len(text) > limit else text


class Report(object):
    def __init__(self) -> None:
        self.lines: List[str] = []
        self.findings: List[Dict[str, str]] = []
        self.data: Dict[str, Any] = {}

    def _add(self, level: str, message: str, code: Optional[str] = None) -> None:
        line = "[%s] %s" % (level, message)
        self.lines.append(line)
        print(line)
        if code:
            self.findings.append({"level": level, "code": code, "message": message})

    def section(self, title: str) -> None:
        line = "\n=== %s ===" % title
        self.lines.append(line)
        print(line)

    def info(self, message: str) -> None:
        self._add("INFO", message)

    def ok(self, message: str) -> None:
        self._add("OK", message)

    def warn(self, message: str, code: Optional[str] = None) -> None:
        self._add("WARN", message, code)

    def fail(self, message: str, code: Optional[str] = None) -> None:
        self._add("FAIL", message, code)

    def has(self, code: str) -> bool:
        return any(item["code"] == code for item in self.findings)

    def render(self) -> str:
        header = [
            "=" * 70,
            "ДИАГНОСТИКА TOKEN-AGENT (АРШИН)",
            "Сформировано: %s" % now_str(),
            "=" * 70,
        ]
        return "\n".join(header + self.lines) + "\n"


def check_config(report: Report, agent_dir: Path) -> Tuple[Path, Dict[str, str], Path, str, int]:
    report.section("1. КОНФИГУРАЦИЯ АГЕНТА")
    env_file = agent_dir / ".env"
    file_env: Dict[str, str] = {}
    if env_file.exists():
        file_env = parse_env_file(env_file)
        report.ok("Найден файл настроек: %s" % env_file)
    else:
        report.fail("Не найден .env в папке агента: %s" % env_file, code="env_missing")

    raw_token_path = effective_env(
        "TOKEN_FILE_PATH",
        file_env,
        str(agent_dir / EXPECTED_TOKEN_NAME),
    )
    raw_token_path = os.path.expandvars(os.path.expanduser(raw_token_path))
    token_path = Path(raw_token_path)
    if not token_path.is_absolute():
        token_path = (agent_dir / token_path).resolve()

    host = effective_env("TOKEN_AGENT_HOST", file_env, "127.0.0.1")
    port_raw = effective_env("TOKEN_AGENT_PORT", file_env, "8003")
    try:
        port = int(port_raw)
    except Exception:
        port = 8003
        report.warn("TOKEN_AGENT_PORT=%r не число, использую 8003" % port_raw)

    log_raw = effective_env("TOKEN_AGENT_LOG", file_env, str(agent_dir / "token-agent.log"))
    log_path = Path(os.path.expandvars(os.path.expanduser(log_raw)))
    if not log_path.is_absolute():
        log_path = (agent_dir / log_path).resolve()

    report.info("TOKEN_FILE_PATH = %s" % token_path)
    report.info("TOKEN_AGENT_HOST = %s, TOKEN_AGENT_PORT = %s" % (host, port))
    report.info("Лог-файл = %s" % log_path)

    if token_path.name != EXPECTED_TOKEN_NAME:
        if token_path.name in OLD_TOKEN_NAMES:
            report.fail(
                "Имя файла токена '%s' устарело. Сервер ждёт '%s' — токен не будет виден backend."
                % (token_path.name, EXPECTED_TOKEN_NAME),
                code="token_file_old_name",
            )
        else:
            report.fail(
                "Имя файла токена '%s' не совпадает с ожидаемым '%s'."
                % (token_path.name, EXPECTED_TOKEN_NAME),
                code="token_file_name_mismatch",
            )
    else:
        report.ok("Имя файла токена совпадает с ожидаемым")

    parent = token_path.parent
    if parent.exists():
        report.ok("Папка для токена существует: %s" % parent)
        try:
            probe = parent / ".write_test_token_agent"
            probe.write_text("test", encoding="utf-8")
            probe.unlink()
            report.ok("Папка доступна для записи")
        except Exception as exc:
            report.fail("Папка НЕ доступна для записи: %s" % exc, code="write_denied")
    else:
        report.fail("Папки для токена не существует: %s" % parent, code="token_dir_missing")

    return token_path, file_env, log_path, host, port


def check_agent(report: Report, token_path: Path, host: str, port: int) -> None:
    report.section("2. АГЕНТ (HTTP 127.0.0.1:%s)" % port)
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    is_open = tcp_open(connect_host, port)
    report.data["agent"] = {"host": connect_host, "port": port, "port_open": is_open}

    if not is_open:
        report.fail(
            "Порт %s:%s закрыт — агент не запущен (или слушает другой адрес/порт)."
            % (connect_host, port),
            code="agent_not_running",
        )
        return

    report.ok("Порт %s:%s слушается" % (connect_host, port))
    status, data, error = http_get_json("http://%s:%s/health" % (connect_host, port))
    if status != 200 or not isinstance(data, dict):
        report.warn(
            "Порт занят, но /health не отвечает как token-agent (HTTP %s, %s). "
            "Возможно, порт занял другой процесс." % (status, error or "не JSON"),
            code="agent_port_busy",
        )
        return

    report.ok("GET /health → status=%s" % data.get("status"))
    report.info("has_token=%s, token_file_exists=%s" % (data.get("has_token"), data.get("token_file_exists")))
    agent_file = data.get("token_file")
    if agent_file:
        report.info("Агент пишет в файл: %s" % agent_file)
        if norm_path(agent_file) != norm_path(token_path):
            report.fail(
                "Агент пишет НЕ в тот файл, что указан в .env. "
                "Проверьте, из какой папки запущен server.py и какой .env он читает.",
                code="agent_wrong_file",
            )
        else:
            report.ok("Путь агента совпадает с TOKEN_FILE_PATH")
    updated = data.get("token_updated_at")
    if updated:
        report.info("Агент помнит токен от %s (возраст %s)" % (fmt_ts(updated), age_str(time.time() - float(updated))))
    report.data["agent"]["health"] = data


def check_token_file(report: Report, token_path: Path) -> None:
    report.section("3. ФАЙЛ ТОКЕНА")
    info: Dict[str, Any] = {"path": str(token_path), "exists": token_path.exists()}
    report.data["token_file"] = info

    if not token_path.exists():
        report.warn("Файл токена не найден: %s" % token_path, code="token_file_missing")
        parent = token_path.parent
        if parent.exists():
            used_now = sorted(parent.glob(token_path.name + ".used*"))
            if used_now:
                report.info(
                    "Найдены архивные файлы .used (%s) — значит токен уже был записан "
                    "и прочитан backend. Для свежей проверки нужен новый вход в ЛК."
                    % ", ".join(p.name for p in used_now[-3:])
                )
            try:
                candidates = sorted(parent.glob("*arshin*token*.json*"))
            except Exception:
                candidates = []
            if candidates:
                report.info("Похожие файлы в папке:")
                for candidate in candidates[:10]:
                    report.info("  %s (%s байт)" % (candidate.name, candidate.stat().st_size))
    else:
        stat = token_path.stat()
        info.update({"size": stat.st_size, "mtime": stat.st_mtime})
        report.ok("Файл существует: %s (%s байт, изменён %s)" % (token_path, stat.st_size, fmt_ts(stat.st_mtime)))
        try:
            data = json.loads(token_path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            report.fail("Не удалось прочитать JSON токена: %s" % exc, code="token_json_broken")
            data = None
        if isinstance(data, dict):
            token = data.get("token") or ""
            updated_at = data.get("updated_at")
            expires_in = data.get("expires_in")
            info.update({
                "token_preview": preview(token),
                "token_length": len(token),
                "updated_at": updated_at,
                "expires_in": expires_in,
                "source": data.get("source"),
            })
            report.info("Токен: %s (длина %s), source=%s" % (preview(token), len(token), data.get("source")))
            if updated_at:
                age = time.time() - float(updated_at)
                report.info("updated_at: %s (возраст %s)" % (fmt_ts(updated_at), age_str(age)))
                if age > 7200:
                    report.warn("Токен записан давно (%s назад) — вероятно, истёк." % age_str(age), code="token_stale")
            else:
                report.warn("В файле нет updated_at")
            payload = decode_jwt_payload(token)
            if payload:
                exp = payload.get("exp")
                if exp:
                    remaining = float(exp) - time.time()
                    info["jwt_exp"] = exp
                    info["jwt_remaining"] = int(remaining)
                    if remaining <= 0:
                        report.warn("JWT истёк %s назад." % age_str(-remaining), code="token_expired")
                    else:
                        report.ok("JWT действует ещё %s." % age_str(remaining))
                else:
                    report.info("В JWT нет поля exp.")
            else:
                report.warn("Не удалось разобрать JWT (токен не похож на JWT).")

    tmp_candidates = [
        token_path.with_suffix(".tmp"),
        token_path.with_name(token_path.name + ".tmp"),
    ]
    for tmp in tmp_candidates:
        if tmp.exists():
            report.warn("Есть незавершённый временный файл: %s" % tmp, code="token_tmp_left")
    used_files = []
    if token_path.parent.exists():
        used_files = sorted(token_path.parent.glob(token_path.name + ".used*"))
    if used_files:
        report.info("Архивные файлы (.used): %s" % ", ".join(p.name for p in used_files[-5:]))


def check_log(report: Report, log_path: Path) -> None:
    report.section("4. ЛОГ АГЕНТА")
    info: Dict[str, Any] = {"path": str(log_path), "exists": log_path.exists()}
    report.data["log"] = info
    if not log_path.exists():
        report.warn("Лог не найден: %s" % log_path, code="log_missing")
        return

    stat = log_path.stat()
    text = read_tail(log_path)
    info.update({"size": stat.st_size, "mtime": stat.st_mtime})
    report.ok("Лог найден: %s (%s байт, изменён %s)" % (log_path, stat.st_size, fmt_ts(stat.st_mtime)))
    if time.time() - stat.st_mtime > 2 * 86400:
        report.warn("Лог не обновлялся больше 2 суток — агент, вероятно, не работает.", code="log_stale")

    post_count = len(re.findall(r"POST\s+/token/callback", text, re.IGNORECASE))
    token_received = len(re.findall(r"Получен токен", text, re.IGNORECASE))
    token_written = len(re.findall(r"Токен записан|Токен сохранён|Токен сохранен", text, re.IGNORECASE))
    starts = len(re.findall(r"Запуск token-agent|Запуск агента", text, re.IGNORECASE))
    errors = len(re.findall(r"\bERROR\b|\bCRITICAL\b|Traceback", text))
    info.update({
        "starts": starts,
        "post_callback": post_count,
        "token_received": token_received,
        "token_written": token_written,
        "errors": errors,
    })
    report.info("Запусков агента: %s; POST /token/callback: %s; записей токена: %s; ошибок: %s"
                % (starts, post_count, token_written, errors))

    timestamps = re.findall(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text, re.MULTILINE)
    if timestamps:
        report.info("Последняя запись в логе: %s" % timestamps[-1])

    if post_count == 0 and token_received == 0:
        report.fail(
            "В логе нет ни одного POST /token/callback — расширение ни разу не отправляло токен агенту.",
            code="log_no_posts",
        )
    elif post_count > 0 and token_written == 0:
        report.fail(
            "Запросы от расширения есть, но токен не записан — проблема с путём/правами.",
            code="log_posts_no_write",
        )
    elif token_written > 0:
        report.ok("В логе есть успешная запись токена")

    if errors:
        report.warn("В логе есть ошибки (ERROR/Traceback) — смотрите последние строки ниже.", code="log_errors")

    report.info("Последние строки лога:")
    for line in text.splitlines()[-15:]:
        if line.strip():
            report.info("  " + shorten(line, 220))


def check_extensions(report: Report) -> None:
    report.section("5. РАСШИРЕНИЕ CHROME / БРАУЗЕР")
    roots = browser_roots()
    report.data["browsers"] = []
    if not roots:
        report.warn("Не найдены каталоги профилей Chromium-браузеров.", code="browser_profiles_missing")
        return

    found_any = False
    for browser_name, root in roots:
        profiles = []
        try:
            children = sorted(root.iterdir())
        except Exception:
            children = []
        for child in children:
            if not child.is_dir():
                continue
            if not (child / "Preferences").exists() and not (child / "Secure Preferences").exists():
                continue
            profiles.append(child)

        browser_info: Dict[str, Any] = {"browser": browser_name, "root": str(root), "profiles": []}
        report.data["browsers"].append(browser_info)
        if not profiles:
            report.info("%s: профили не найдены" % browser_name)
            continue

        for profile in profiles:
            profile_info: Dict[str, Any] = {"profile": profile.name, "extensions": []}
            browser_info["profiles"].append(profile_info)
            try:
                pref_stat = (profile / "Preferences").stat() if (profile / "Preferences").exists() else (profile / "Secure Preferences").stat()
                profile_info["preferences_mtime"] = pref_stat.st_mtime
                profile_info["last_profile_write"] = fmt_ts(pref_stat.st_mtime)
                report.info(
                    "%s / %s: последняя запись настроек профиля %s"
                    % (browser_name, profile.name, fmt_ts(pref_stat.st_mtime))
                )
            except Exception:
                pass
            settings: Dict[str, Any] = {}
            developer_mode = None
            for filename in ("Preferences", "Secure Preferences"):
                data = load_json(profile / filename)
                if not data:
                    continue
                if developer_mode is None:
                    developer_mode = (
                        data.get("extensions", {}).get("ui", {}).get("developer_mode")
                    )
                chunk = data.get("extensions", {}).get("settings", {})
                if isinstance(chunk, dict):
                    settings.update(chunk)

            matched = []
            for ext_id, entry in settings.items():
                if not isinstance(entry, dict):
                    continue
                manifest = entry.get("manifest", {})
                if not isinstance(manifest, dict):
                    manifest = {}
                name = str(manifest.get("name", "") or "")
                path = str(entry.get("path", "") or "")
                haystack = ("%s %s %s" % (name, path, ext_id)).lower()
                if (
                    "arshin" in haystack
                    or "token relay" in haystack
                    or ("token-agent" in haystack and "chrome-extension" in haystack)
                ):
                    matched.append((ext_id, entry, manifest, name, path))

            if not matched:
                report.info("%s / %s: расширение ARSHIN не найдено" % (browser_name, profile.name))
                continue

            found_any = True
            for ext_id, entry, manifest, name, path in matched:
                if not name or not manifest.get("version"):
                    disk_manifest = read_extension_manifest(path)
                    if not name:
                        name = str(disk_manifest.get("name", "") or name)
                    if not manifest.get("version"):
                        manifest = dict(manifest)
                        manifest["version"] = disk_manifest.get("version", "?")
                state = entry.get("state")
                disable_reasons = entry.get("disable_reasons") or []
                enabled = state != 0 and not disable_reasons
                version = str(manifest.get("version", "?"))
                service_worker_started = entry.get("has_started_service_worker")
                location = entry.get("location")
                location_text = {
                    1: "internal",
                    2: "external_pref",
                    3: "external_registry",
                    4: "unpacked",
                    5: "component",
                    6: "external_download",
                    7: "policy",
                }.get(location, str(location))
                ext_info = {
                    "browser": browser_name,
                    "profile": profile.name,
                    "id": ext_id,
                    "name": name or "(без имени)",
                    "version": version,
                    "state": state,
                    "disable_reasons": disable_reasons,
                    "enabled": enabled,
                    "service_worker_started": service_worker_started,
                    "path": path,
                    "location": location_text,
                }
                profile_info["extensions"].append(ext_info)
                label = "%s / %s: %s v%s (%s)" % (browser_name, profile.name, name or ext_id, version, location_text)
                if not enabled:
                    report.fail(
                        "Расширение найдено, но ВЫКЛЮЧЕНО (state=%s, disable_reasons=%s): %s"
                        % (state, disable_reasons, label),
                        code="extension_disabled",
                    )
                else:
                    report.ok("Найдено включённое расширение: %s" % label)
                if service_worker_started is not None:
                    report.info(
                        "  service worker запускался: %s"
                        % ("да" if service_worker_started else "нет (расширение ещё не работало)")
                    )
                if path:
                    ext_path = Path(os.path.expandvars(os.path.expanduser(path)))
                    if ext_path.exists():
                        report.info("  папка расширения: %s" % ext_path)
                    else:
                        report.fail(
                            "  папка расширения не существует: %s (перезагрузите распакованное расширение)" % ext_path,
                            code="extension_path_missing",
                        )
                disk_manifest = read_extension_manifest(path)
                content_scripts = disk_manifest.get("content_scripts") or []
                matches = sorted({
                    str(match)
                    for script in content_scripts
                    if isinstance(script, dict)
                    for match in (script.get("matches") or [])
                })
                all_frames = any(bool(script.get("all_frames")) for script in content_scripts if isinstance(script, dict))
                if matches:
                    report.info("  content_scripts matches: %s; all_frames=%s" % (", ".join(matches), all_frames))
                    if not any("fgis.gost.ru" in match for match in matches):
                        report.warn("  расширение не запускается на fgis.gost.ru — проверьте manifest.json", code="extension_domain_mismatch")
                if developer_mode is not None:
                    report.info("  режим разработчика в профиле: %s" % ("вкл" if developer_mode else "выкл"))

    if not found_any:
        report.fail(
            "Расширение ARSHIN Token Relay не найдено ни в одном профиле Chrome/Edge/Yandex/Brave. "
            "Скорее всего, оно не установлено или установлено в другом браузере/профиле.",
            code="extension_missing",
        )

    processes = get_processes()
    running = []
    for proc in processes:
        haystack = ("%s %s" % (proc.get("name", ""), proc.get("cmdline", ""))).lower()
        for key, label in (
            ("chrome", "Chrome"),
            ("msedge", "Edge"),
            ("yandex", "Yandex"),
            ("browser.exe", "Yandex"),
            ("brave", "Brave"),
            ("chromium", "Chromium"),
            ("vivaldi", "Vivaldi"),
            ("opera", "Opera"),
        ):
            if key in haystack:
                running.append(label)
                break
    running = sorted(set(running))
    report.data["running_browsers"] = running
    if running:
        report.ok("Запущены браузеры: %s" % ", ".join(running))
    else:
        report.warn(
            "Ни один Chromium-браузер сейчас не запущен. Пока браузер закрыт, расширение не может отправить токен.",
            code="browser_not_running",
        )

    python_procs = []
    own_pid = str(os.getpid())
    for proc in processes:
        if proc.get("pid") == own_pid:
            continue
        haystack = ("%s %s" % (proc.get("name", ""), proc.get("cmdline", ""))).lower()
        if "diagnose.py" in haystack:
            continue
        if "python" not in haystack and "token-agent.exe" not in haystack and "token_agent.exe" not in haystack:
            continue
        # server.py встречается редко; main.py — слишком общее имя (hyprwhspr и т.п.),
        # поэтому для main.py обязательно упоминание token-agent.
        if "server.py" in haystack or "token-agent" in haystack or "token_agent" in haystack:
            python_procs.append(proc)
    report.data["agent_processes"] = python_procs
    if python_procs:
        for proc in python_procs:
            report.info("Процесс агента: pid=%s %s" % (proc.get("pid"), shorten(proc.get("cmdline", ""), 200)))
    else:
        report.info("Процесс server.py/main.py в списке процессов не найден (возможно, запущен как exe или без прав).")


def check_synology(report: Report, token_path: Path) -> None:
    report.section("6. SYNOLOGY DRIVE")
    processes = get_processes()
    syn = []
    for proc in processes:
        haystack = ("%s %s" % (proc.get("name", ""), proc.get("cmdline", ""))).lower()
        if "synology" in haystack or "cloud-drive" in haystack:
            syn.append(proc)
    report.data["synology_processes"] = syn
    if syn:
        report.ok("Synology Drive Client запущен (%s процесс(ов))" % len(syn))
    else:
        report.fail(
            "Процесс Synology Drive Client не найден — файл токена не уйдёт на NAS.",
            code="synology_not_running",
        )

    marker = None
    try:
        for parent in [token_path.parent] + list(token_path.parent.parents):
            if (parent / ".SynologyWorkingDirectory").exists():
                marker = parent
                break
    except Exception:
        pass
    if marker:
        report.ok("Папка токена находится внутри синхронизируемой папки Synology: %s" % marker)
    else:
        report.warn(
            "В пути к токену не найден маркер .SynologyWorkingDirectory. "
            "Проверьте, что папка действительно синхронизируется Synology Drive Client.",
            code="sync_marker_missing",
        )
        if "synologydrive" not in str(token_path).lower():
            report.warn("Путь не содержит 'SynologyDrive' — очень вероятно, что папка не синхронизируется.")


def check_network(report: Report, enabled: bool = True) -> None:
    report.section("7. СЕТЬ И АРШИН")
    if not enabled:
        report.info("Проверка сети пропущена (--no-network)")
        return
    status, final_url = http_get_status("https://fgis.gost.ru/", timeout=12)
    report.data["network"] = {"fgis_status": status, "fgis_url": final_url}
    if status is None:
        report.fail(
            "Сайт fgis.gost.ru недоступен: %s. Проверьте интернет/VPN/прокси." % final_url,
            code="arshin_unreachable",
        )
    else:
        report.ok("fgis.gost.ru доступен (HTTP %s, %s)" % (status, final_url))


def check_probe(report: Report, token_path: Path) -> None:
    if not token_path.parent.exists():
        report.warn("Пропускаю --probe: папки для токена нет.")
        return
    probe = token_path.parent / ("_sync_probe_%s_%s.txt" % (socket.gethostname(), int(time.time())))
    try:
        probe.write_text("token-agent sync probe %s\n" % now_str(), encoding="utf-8")
        report.ok("Создан пробный файл: %s" % probe)
        report.info("Через 30–60 секунд проверьте на сервере:")
        report.info("  ssh mkair-server-tmn 'ls -la ~/SynologyDrive/tokens/_sync_probe_*'")
        report.info("Если файла нет — Synology Drive не синхронизирует эту папку.")
    except Exception as exc:
        report.fail("Не удалось создать пробный файл: %s" % exc, code="probe_failed")


def build_summary(report: Report) -> None:
    report.section("8. ВЫВОДЫ")
    causes: List[str] = []
    actions: List[str] = []

    if report.has("env_missing"):
        causes.append("Не найден .env — агент может писать токен не туда.")
        actions.append("Создайте .env из .env.example и укажите путь к папке tokens в Synology Drive.")
    if report.has("token_file_old_name") or report.has("token_file_name_mismatch"):
        causes.append("Имя файла токена не совпадает с ожидаемым jwt-arshin-token.json.")
        actions.append("Исправьте TOKEN_FILE_PATH в .env на .../tokens/jwt-arshin-token.json и перезапустите агент.")
    if report.has("token_dir_missing"):
        causes.append("Папка из TOKEN_FILE_PATH не существует — опечатка в пути или папка не создана Synology Drive.")
        actions.append("Откройте .env, проверьте путь; создайте папку tokens в Synology Drive или исправьте TOKEN_FILE_PATH.")
    if report.has("write_denied"):
        causes.append("Нет прав на запись в папку токена.")
        actions.append("Выберите папку внутри Synology Drive с правами на запись или исправьте права.")
    if report.has("agent_not_running"):
        causes.append("Агент не запущен (порт закрыт).")
        actions.append("Запустите run.cmd и не закрывайте чёрное окно. Проверьте http://127.0.0.1:8003/health.")
    if report.has("agent_port_busy"):
        causes.append("Порт 8003 занят посторонним процессом.")
        actions.append("Найдите процесс, занявший порт: netstat -ano | findstr :8003, затем taskkill /PID <pid> /F.")
    if report.has("agent_wrong_file"):
        causes.append("Агент пишет в другой файл, чем указано в .env.")
        actions.append("Запустите server.py из папки token-agent и проверьте, какой .env он читает.")
    if report.has("extension_missing"):
        causes.append("Расширение ARSHIN не установлено ни в одном браузере/профиле.")
        actions.append("chrome://extensions → режим разработчика → Загрузить распакованное → папка token-agent\\chrome-extension.")
    if report.has("extension_disabled"):
        causes.append("Расширение установлено, но выключено.")
        actions.append("chrome://extensions → включите переключатель у ARSHIN Token Relay.")
    if report.has("extension_path_missing"):
        causes.append("Папка распакованного расширения перемещена или удалена.")
        actions.append("Загрузите расширение заново из актуальной папки token-agent\\chrome-extension.")
    if report.has("extension_domain_mismatch"):
        causes.append("Манифест расширения не содержит домен fgis.gost.ru.")
        actions.append("Проверьте manifest.json: в content_scripts.matches должен быть https://fgis.gost.ru/* и https://*.fgis.gost.ru/*.")
    if report.has("browser_not_running"):
        causes.append("Браузер с расширением не запущен.")
        actions.append("Откройте именно тот браузер/профиль, куда установлено расширение.")
    if report.has("log_no_posts"):
        causes.append("Расширение ни разу не отправляло токен агенту (в логе нет POST).")
        actions.append(
            "Откройте popup расширения → «Сканировать localStorage»; проверьте, что вы в той вкладке ЛК АРШИН. "
            "Если ключа u/token нет — пришлите скриншот: АРШИН мог сменить способ хранения токена."
        )
    if report.has("log_posts_no_write"):
        causes.append("Запросы от расширения приходят, но агент не может записать файл.")
        actions.append("Проверьте права на папку и путь в .env; посмотрите ERROR/Traceback в логе.")
    log_info = report.data.get("log", {})
    token_written = int(log_info.get("token_written", 0) or 0)
    if (
        report.has("token_file_missing")
        and token_written == 0
        and not report.has("agent_not_running")
        and not report.has("log_no_posts")
    ):
        causes.append("Файл токена отсутствует, хотя агент запущен.")
        actions.append("Нажмите в popup «Отправить тестовый токен» и посмотрите, появится ли файл.")
    elif report.has("token_file_missing") and token_written > 0:
        report.info(
            "Файл токена отсутствует, но в логе есть успешная запись — "
            "скорее всего, backend уже прочитал токен и переименовал его в .used. Это нормально."
        )
    if report.has("token_expired") or report.has("token_stale"):
        causes.append("Токен в файле истёк.")
        actions.append("Зайдите в ЛК АРШИН заново и дождитесь записи нового токена.")
    if report.has("synology_not_running"):
        causes.append("Synology Drive Client не запущен.")
        actions.append("Запустите Synology Drive Client и убедитесь, что папка tokens синхронизируется (зелёная галочка).")
    if report.has("sync_marker_missing"):
        causes.append("Папка токена не похожа на синхронизируемую папку Synology Drive.")
        actions.append("Сверьте путь с настройками Synology Drive Client; при необходимости создайте пробный файл (--probe).")
    if report.has("arshin_unreachable"):
        causes.append("Сайт АРШИН недоступен с этого компьютера.")
        actions.append("Проверьте интернет, VPN/прокси и доступ к https://fgis.gost.ru/.")
    if report.has("log_stale"):
        causes.append("Лог агента давно не обновлялся.")
        actions.append("Перезапустите агент и проверьте, что в консоли появляются строки запуска.")

    if not causes:
        report.ok("Явных проблем не найдено. Если токен всё равно не доходит — проверьте Synology и сервер командой check_server.sh.")
        causes.append("Локальная часть выглядит исправной; вероятна проблема синхронизации или серверной части.")
        actions.append("Запустите --probe и проверьте файл на сервере; затем check_server.sh на mkair-server-tmn.")

    report.info("Вероятные причины (по приоритету):")
    for index, cause in enumerate(causes, 1):
        report.info("  %d. %s" % (index, cause))
    report.info("Что делать:")
    for index, action in enumerate(actions, 1):
        report.info("  %d. %s" % (index, action))

    report.data["summary"] = {"causes": causes, "actions": actions}


def main() -> int:
    parser = argparse.ArgumentParser(description="Диагностика token-agent АРШИН")
    parser.add_argument("--agent-dir", default="", help="Папка token-agent (где лежит server.py и .env)")
    parser.add_argument("--no-network", action="store_true", help="Не проверять доступность fgis.gost.ru")
    parser.add_argument("--probe", action="store_true", help="Создать пробный файл для проверки синхронизации")
    parser.add_argument("--json", default="", help="Путь для JSON-отчёта")
    parser.add_argument("--no-file", action="store_true", help="Не сохранять отчёт в файл")
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    script_dir = Path(__file__).resolve().parent
    if args.agent_dir:
        agent_dir = Path(args.agent_dir).resolve()
    else:
        agent_dir = script_dir.parent

    def looks_like_agent(path: Path) -> bool:
        return (
            (path / "server.py").exists()
            or (path / "main.py").exists()
            or (path / ".env").exists()
        )

    if not looks_like_agent(agent_dir):
        candidates = [
            script_dir.parent,
            script_dir.parent.parent,
            script_dir.parent / "token-agent",
            script_dir.parent.parent / "token-agent",
            Path.cwd(),
            Path.home() / "token-agent",
            Path.home() / "Desktop" / "token-agent",
        ]
        if os.name == "nt":
            candidates.extend([
                Path("C:/Tools/token-agent"),
                Path("C:/Tools/token-agent-windows/token-agent"),
                Path("C:/token-agent"),
            ])
        for candidate in candidates:
            if looks_like_agent(candidate):
                agent_dir = candidate
                break

    report = Report()
    report.data.update({
        "generated_at": now_str(),
        "host": socket.gethostname(),
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "os": "%s %s" % (os.name, sys.platform),
        "python": sys.version.split()[0],
        "agent_dir": str(agent_dir),
    })
    report.info("Хост: %s, пользователь: %s" % (report.data["host"], report.data["user"]))
    report.info("ОС: %s, Python %s" % (report.data["os"], report.data["python"]))
    report.info("Папка агента: %s" % agent_dir)

    try:
        token_path, _file_env, log_path, host, port = check_config(report, agent_dir)
        check_agent(report, token_path, host, port)
        check_token_file(report, token_path)
        check_log(report, log_path)
        check_extensions(report)
        check_synology(report, token_path)
        check_network(report, enabled=not args.no_network)
        if args.probe:
            check_probe(report, token_path)
        build_summary(report)
    except Exception as exc:
        import traceback
        report.fail("Непредвиденная ошибка диагностики: %s" % exc, code="diagnostics_crash")
        report.info(traceback.format_exc()[:2000])

    text = report.render()
    report.data["findings"] = report.findings

    if not args.no_file:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report_path = script_dir / ("diagnostic-report-%s.txt" % stamp)
        json_path = Path(args.json) if args.json else script_dir / ("diagnostic-report-%s.json" % stamp)
        try:
            report_path.write_text(text, encoding="utf-8")
            print("\nОтчёт сохранён: %s" % report_path)
        except Exception as exc:
            print("\n[WARN] Не удалось сохранить текстовый отчёт: %s" % exc)
        try:
            json_path.write_text(
                json.dumps(report.data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print("JSON-отчёт: %s" % json_path)
        except Exception as exc:
            print("[WARN] Не удалось сохранить JSON-отчёт: %s" % exc)

    return 1 if any(item["level"] == "FAIL" for item in report.findings) else 0


if __name__ == "__main__":
    sys.exit(main())
