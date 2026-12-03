import ast
import asyncio
import copy
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from dotenv import load_dotenv
import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("main_envirofront_bot")

# ==============================================================================
# CONFIGURATION (.env DRIVEN)
# ==============================================================================
BOT_TOKEN = (
    os.getenv("BOT_TOKEN", "").strip()
    or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
)
DEFAULT_ALERT_CHAT_ID = (
    os.getenv("TELEGRAM_ALERT_CHAT_ID", "").strip()
    or os.getenv("ADMIN_TG_ID", "").strip()
)
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "123456").strip()

# Companion Bot Bridge Config (from .env)
COMPANION_SECRET = os.getenv("COMPANION_SECRET", "companion_secret_key").strip()
COMPANION_HOST = os.getenv("COMPANION_HOST", "127.0.0.1").strip()
COMPANION_PORT = int(os.getenv("COMPANION_PORT", "8088"))

# EnviroFRONT Portal Config (Optional live scraping)
M2M_BASE_URL = (
    os.getenv("M2M_BASE_URL", "https://envirofront.m2mlogger.com").strip().rstrip("/")
)
M2M_LOGIN_URL = os.getenv("M2M_LOGIN_URL", f"{M2M_BASE_URL}/Account/Login").strip()
M2M_USERNAME = os.getenv("M2M_USERNAME", "").strip()
M2M_PASSWORD = os.getenv("M2M_PASSWORD", "").strip()
M2M_COOKIE = os.getenv("M2M_COOKIE", "").strip()
M2M_PROXY = os.getenv("M2M_PROXY", "").strip()

# Dual AI Config (DeepSeek + Groq fallback)
AI_MODE = os.getenv("AI_MODE", "auto").strip().lower()  # "auto", "deepseek", "groq"
DEEPSEEK_API_KEY = (
    os.getenv("DEPLOY_API_KEY", "").strip()
    or os.getenv("DEEPSEEK_API_KEY", "").strip()
)
DEEPSEEK_BASE_URL = (
    os.getenv("DEPLOY_API_URL", "").strip()
    or os.getenv("DEEPSEEK_BASE_URL", "https://portal.deploy.com/v1/chat/completions").strip()
)
DEEPSEEK_MODEL = (
    os.getenv("DEPLOY_MODEL", "").strip()
    or os.getenv("DEEPSEEK_MODEL", "deepseek-ai/deepseek-v4.1-flash-1017").strip()
)

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = os.getenv(
    "GROQ_BASE_URL", "https://api.groq.com/openai/v1/chat/completions"
).strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()

# Monitoring & File Paths
DISCONNECT_ALERT_THRESHOLD = timedelta(
    hours=int(os.getenv("DISCONNECT_ALERT_HOURS", "2"))
)
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "300"))
STATE_FILE = os.getenv("STATE_FILE", "main_bot_state.json").strip()
BACKUP_DIR = os.getenv("BACKUP_DIR", "bot_backups").strip()
PATCH_LOG_FILE = os.getenv("PATCH_LOG_FILE", "bot_patches.jsonl").strip()

BADGE_MAP = {
    "CONNECTED": "🟢 𝗖𝗢𝗡𝗡𝗘𝗖𝗧𝗘𝗗",
    "DISCONNECTED": "🔴 𝗗𝗜𝗦𝗖𝗢𝗡𝗡𝗘𝗖𝗧𝗘𝗗",
    "START": "🟢 𝗦𝗧𝗔𝗥𝗧",
    "STOP": "🟠 𝗦𝗧𝗢𝗣",
    "MAINT_ON": "🛠️ 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗢𝗡",
    "MAINT_OFF": "✅ 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗢𝗙𝗙",
}


# ==============================================================================
# PERSISTENT STATE, BACKUPS & ADMIN AUTH
# ==============================================================================
DEFAULT_STATE: Dict[str, Any] = {
    "maintenance_mode": False,
    "ai_mode": AI_MODE if AI_MODE in {"auto", "deepseek", "groq"} else "auto",
    "authenticated_admins": {},
    "alert_chat_ids": [DEFAULT_ALERT_CHAT_ID] if DEFAULT_ALERT_CHAT_ID else [],
    "devices": {},
    "tanks": {},
    "api_reports_seen": [],
    "disconnect_notified": {},
    "client_followup_sent": {},
    "companion_history": [],
    "last_poll_at": None,
}


def load_state() -> Dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        state = copy.deepcopy(DEFAULT_STATE)
        save_state(state)
        return state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = copy.deepcopy(DEFAULT_STATE)
        merged.update(data)
        return merged
    except Exception as exc:
        logger.error("Failed loading state: %s", exc)
        return copy.deepcopy(DEFAULT_STATE)


def save_state(state: Dict[str, Any]) -> None:
    tmp_path = f"{STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, STATE_FILE)


STATE = load_state()


def create_timestamped_backup(tag: str = "manual") -> str:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(BACKUP_DIR, f"{os.path.basename(__file__)}.{ts}.{tag}.bak")
    shutil.copy2(__file__, dest)
    return dest


def list_backups() -> List[str]:
    if not os.path.isdir(BACKUP_DIR):
        return []
    files = sorted(
        [f for f in os.listdir(BACKUP_DIR) if f.endswith(".bak")],
        reverse=True,
    )
    return files[:15]


def rollback_to_backup(backup_filename: str) -> Tuple[bool, str]:
    safe_name = os.path.basename(backup_filename)
    src = os.path.join(BACKUP_DIR, safe_name)
    if not os.path.isfile(src):
        return False, f"Backup not found: {safe_name}"
    try:
        with open(src, "r", encoding="utf-8") as f:
            content = f.read()
        ast.parse(content)
        create_timestamped_backup("pre_rollback")
        with open(__file__, "w", encoding="utf-8") as f:
            f.write(content)
        return True, f"Rolled back to {safe_name}"
    except Exception as exc:
        return False, f"Rollback failed: {exc}"


def apply_safe_patch(code_snippet: str, note: str = "patch") -> Tuple[bool, str]:
    try:
        ast.parse(code_snippet)
    except SyntaxError as exc:
        return False, f"SyntaxError at line {exc.lineno}: {exc.msg}"

    backup_path = create_timestamped_backup("pre_patch")
    digest = hashlib.sha256(code_snippet.encode("utf-8")).hexdigest()
    record = {
        "timestamp": datetime.now().isoformat(),
        "note": note,
        "backup": backup_path,
        "sha256": digest,
        "code": code_snippet,
    }
    with open(PATCH_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return True, f"Syntax OK & saved ({digest[:10]}). Backup: {os.path.basename(backup_path)}"


def is_admin(user_id: Optional[int]) -> bool:
    if user_id is None:
        return False
    uid = str(user_id)
    expiry = STATE.get("authenticated_admins", {}).get(uid)
    if not expiry:
        return False
    if time.time() > float(expiry):
        STATE["authenticated_admins"].pop(uid, None)
        save_state(STATE)
        return False
    return True


def grant_admin(user_id: int, hours: int = 12) -> None:
    STATE.setdefault("authenticated_admins", {})[str(user_id)] = time.time() + (
        hours * 3600
    )
    save_state(STATE)


def revoke_admin(user_id: int) -> None:
    STATE.get("authenticated_admins", {}).pop(str(user_id), None)
    save_state(STATE)


# ==============================================================================
# DUAL AI ENGINE (DEEPSEEK + GROQ WITH AUTOMATIC FALLBACK)
# ==============================================================================
class DualAIEngine:
    def __init__(self) -> None:
        self.session = requests.Session()

    def _call_deepseek(self, prompt: str, system_prompt: str) -> Tuple[bool, str]:
        if not DEEPSEEK_API_KEY:
            return False, "DEEPSEEK_API_KEY not configured"
        headers = {
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": DEEPSEEK_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
        try:
            resp = self.session.post(
                DEEPSEEK_BASE_URL, headers=headers, json=payload, timeout=35
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"].strip()
            return True, content
        except Exception as exc:
            return False, f"DeepSeek error: {exc}"

    def _call_groq(self, prompt: str, system_prompt: str) -> Tuple[bool, str]:
        if not GROQ_API_KEY:
            return False, "GROQ_API_KEY missing hai."
        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
        try:
            resp = self.session.post(
                GROQ_BASE_URL, headers=headers, json=payload, timeout=35
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"].strip()
            return True, content
        except Exception as exc:
            return False, f"Groq error: {exc}"

    def ask(
        self,
        prompt: str,
        system_prompt: str = (
            "You are a concise, practical assistant for EnviroFRONT M2M telemetry, "
            "Distillery/Bottling/STP monitoring, and Python automation."
        ),
        preferred_mode: Optional[str] = None,
    ) -> str:
        mode = (preferred_mode or STATE.get("ai_mode") or "auto").lower()

        if mode == "deepseek":
            ok, res = self._call_deepseek(prompt, system_prompt)
            return f"[AI: DeepSeek]\n{res}" if ok else f"[AI: DeepSeek Failed]\n{res}"

        if mode == "groq":
            ok, res = self._call_groq(prompt, system_prompt)
            return f"[AI: Groq]\n{res}" if ok else f"[AI: Groq Failed]\n{res}"

        ok_ds, res_ds = self._call_deepseek(prompt, system_prompt)
        if ok_ds:
            return f"[AI: DeepSeek | Auto]\n{res_ds}"

        ok_gq, res_gq = self._call_groq(prompt, system_prompt)
        if ok_gq:
            return f"[AI: Groq Fallback | Auto]\n{res_gq}"

        return f"[AI Unavailable]\n• {res_ds}\n• {res_gq}"


AI_ENGINE = DualAIEngine()


# ==============================================================================
# ENVIROFRONT M2M RULES, PARSER & SCRAPER
# ==============================================================================
def parse_m2m_timestamp(ts_str: str) -> Optional[datetime]:
    if not ts_str:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y %I:%M:%S %p"):
        try:
            return datetime.strptime(ts_str.strip(), fmt)
        except ValueError:
            continue
    return None


def classify_site_type(site_name: str, unit_type: str = "") -> str:
    combined = f"{site_name} {unit_type}".lower()
    if "bottling" in combined:
        return "BOTTLING"
    if "stp" in combined:
        return "STP"
    if "distillery" in combined or "storage" in combined:
        return "DISTILLERY"
    return "GENERAL"


def normalize_tank_action(raw_action: str) -> Optional[str]:
    val = (raw_action or "").strip().upper()
    if val in {"START", "UP", "INTIAL", "INITIAL", "I", "RUNNING", "ON"}:
        return "START"
    if val in {"STOP", "DOWN", "FINAL", "F", "STOPPED", "OFF"}:
        return "STOP"
    return None


def format_device_alert(
    device: Dict[str, Any],
    status_label: str,
    disconnected_duration: Optional[timedelta] = None,
) -> str:
    serial = device.get("serial_no", "N/A")
    industry = device.get("industry", "N/A")
    site = device.get("site", "N/A")
    device_type = device.get("device_type", "LOGPRO PLUS")
    timestamp = device.get("timestamp", "N/A")
    site_type = classify_site_type(site, device_type)

    badge = (
        BADGE_MAP["CONNECTED"]
        if status_label.upper() == "CONNECTED"
        else BADGE_MAP["DISCONNECTED"]
    )
    lines = [
        "📡 <b>EnviroFRONT :: Device Status</b>",
        f"• <b>Industry:</b> <code>{industry}</code>",
        f"• <b>Site:</b> <code>{site}</code> ({site_type})",
        f"• <b>Serial No:</b> <code>{serial}</code> | <b>Type:</b> <code>{device_type}</code>",
        f"• <b>Status:</b> {badge}",
        f"• <b>Timestamp:</b> <code>{timestamp}</code>",
    ]
    if status_label.upper() == "DISCONNECTED" and disconnected_duration is not None:
        hours = round(disconnected_duration.total_seconds() / 3600, 2)
        lines.append(f"• <b>Disconnected For:</b> <code>{hours} hrs</code> (≥ 2h rule)")
    return "\n".join(lines)


def format_tank_alert(
    site: str,
    tank_name: str,
    action: str,
    reading_summary: str = "",
) -> str:
    badge = BADGE_MAP["START"] if action == "START" else BADGE_MAP["STOP"]
    lines = [
        "🛢️ <b>EnviroFRONT :: Tank Status</b>",
        f"• <b>Site:</b> <code>{site}</code>",
        f"• <b>Tank Name:</b> <code>{tank_name}</code>",
        f"• <b>State:</b> {badge}",
    ]
    if reading_summary:
        lines.append(f"• <b>Reading:</b> <code>{reading_summary}</code>")
    return "\n".join(lines)


def format_api_report_alert(report: Dict[str, Any]) -> Optional[str]:
    site = report.get("site", "")
    unit_type = report.get("unit_type", "")
    if classify_site_type(site, unit_type) == "BOTTLING":
        logger.info("Skipping API report for Bottling site: %s", site)
        return None

    return (
        "📑 <b>EnviroFRONT :: API Report (Distillery)</b>\n"
        f"• <b>Site:</b> <code>{site}</code>\n"
        f"• <b>Unit / Vat:</b> <code>{report.get('unit_code', 'N/A')}</code> / <code>{report.get('vat_code', 'N/A')}</code>\n"
        f"• <b>Request ID:</b> <code>{report.get('request_id', 'N/A')}</code>\n"
        f"• <b>Type / Process:</b> <code>{report.get('request_type', 'N/A')}</code> → <code>{report.get('process', 'N/A')}</code>\n"
        f"• <b>Status / Code:</b> <code>{report.get('status', 'N/A')}</code> (<code>{report.get('error_code', 'N/A')}</code> — {report.get('message', '')})\n"
        f"• <b>Timestamp:</b> <code>{report.get('timestamp', 'N/A')}</code>"
    )


def check_reading_health(site: str, readings: List[Dict[str, Any]]) -> List[str]:
    alerts: List[str] = []
    if not readings:
        alerts.append(
            f"⚠️ <b>No Data / N.A:</b> <code>{site}</code> — Client follow-up & device reconnect required."
        )
        return alerts

    na_items: List[str] = []
    for item in readings:
        tag = str(item.get("tag", "TAG")).strip()
        val = str(item.get("value", "")).strip()
        unit = str(item.get("unit", "")).strip()
        if not val or "n.a" in val.lower():
            na_items.append(f"{tag} ({unit or 'unit'})")

    if na_items:
        alerts.append(
            f"⚠️ <b>N.A Readings on {site}:</b> <code>{', '.join(na_items)}</code> — Client reconnect follow-up."
        )
    return alerts


class EnviroFrontScraper:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        })
        if M2M_PROXY:
            self.session.proxies.update({"http": M2M_PROXY, "https": M2M_PROXY})
        if M2M_COOKIE:
            self.session.headers["Cookie"] = M2M_COOKIE

    def login_if_needed(self) -> bool:
        if M2M_COOKIE:
            return True
        if not M2M_USERNAME or not M2M_PASSWORD:
            return False
        try:
            get_resp = self.session.get(M2M_LOGIN_URL, timeout=20)
            soup = BeautifulSoup(get_resp.text, "html.parser")
            token_el = soup.find("input", {"name": "__RequestVerificationToken"})
            payload: Dict[str, str] = {
                "Email": M2M_USERNAME,
                "UserName": M2M_USERNAME,
                "Password": M2M_PASSWORD,
            }
            if token_el and token_el.get("value"):
                payload["__RequestVerificationToken"] = str(token_el["value"])
            post_resp = self.session.post(M2M_LOGIN_URL, data=payload, timeout=25)
            return post_resp.status_code in {200, 302}
        except Exception as exc:
            logger.error("Portal login failed: %s", exc)
            return False

    def parse_devices_html(self, html_text: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html_text, "html.parser")
        devices: List[Dict[str, Any]] = []
        for tr in soup.select("table tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) >= 9 and re.match(r"^\d{6,}$", tds[0]):
                devices.append({
                    "serial_no": tds[0],
                    "industry": tds[1],
                    "site": tds[2],
                    "device_type": tds[4],
                    "firmware": tds[5],
                    "status": tds[6],
                    "meta": tds[7],
                    "timestamp": tds[8],
                })
        return devices

    def fetch_devices(self) -> List[Dict[str, Any]]:
        self.login_if_needed()
        url = f"{M2M_BASE_URL}/pae/ControlPanel/Devices"
        resp = self.session.get(url, timeout=25)
        resp.raise_for_status()
        return self.parse_devices_html(resp.text)


SCRAPER = EnviroFrontScraper()


# ==============================================================================
# CORE TELEMETRY & BACKGROUND MONITOR
# ==============================================================================
_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None
_TG_APP: Optional[Application] = None


async def broadcast_html(app: Application, html_text: str) -> None:
    targets = set(STATE.get("alert_chat_ids") or [])
    if DEFAULT_ALERT_CHAT_ID:
        targets.add(DEFAULT_ALERT_CHAT_ID)
    for chat_id in targets:
        try:
            await app.bot.send_message(
                chat_id=chat_id,
                text=html_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.error("Alert send failed to %s: %s", chat_id, exc)


async def process_telemetry_batch(
    app: Application, payload: Dict[str, Any]
) -> Dict[str, Any]:
    if STATE.get("maintenance_mode"):
        return {
            "ok": True,
            "maintenance": True,
            "alerts_sent": 0,
            "detail": "Maintenance mode is ON; alerts paused.",
        }

    now = datetime.now()
    alerts_sent = 0

    for dev in payload.get("devices", []):
        serial = str(dev.get("serial_no", "")).strip()
        if not serial:
            continue

        status = str(dev.get("status", "Connected")).strip().upper()
        ts_str = str(dev.get("timestamp", "")).strip()
        parsed_ts = parse_m2m_timestamp(ts_str)

        prev = STATE["devices"].get(serial)
        prev_status = (prev or {}).get("status", "").upper()

        STATE["devices"][serial] = {
            "serial_no": serial,
            "industry": dev.get("industry", ""),
            "site": dev.get("site", ""),
            "device_type": dev.get("device_type", "LOGPRO PLUS"),
            "status": status,
            "timestamp": ts_str,
        }

        if status == "CONNECTED":
            STATE["disconnect_notified"].pop(serial, None)
            if prev_status == "DISCONNECTED":
                msg = format_device_alert(STATE["devices"][serial], "CONNECTED")
                await broadcast_html(app, msg)
                alerts_sent += 1

        elif status == "DISCONNECTED":
            anchor = parsed_ts or now
            elapsed = now - anchor
            if elapsed >= DISCONNECT_ALERT_THRESHOLD and serial not in STATE.get(
                "disconnect_notified", {}
            ):
                msg = format_device_alert(
                    STATE["devices"][serial],
                    "DISCONNECTED",
                    disconnected_duration=elapsed,
                )
                await broadcast_html(app, msg)
                STATE.setdefault("disconnect_notified", {})[serial] = now.isoformat()
                alerts_sent += 1

    for tank in payload.get("tanks", []):
        site = str(tank.get("site", "Unknown Site")).strip()
        tank_name = str(tank.get("tank_name", "Unknown Tank")).strip()
        action = normalize_tank_action(str(tank.get("state", "")))
        if not action:
            continue

        key = f"{site}:{tank_name}"
        prev_action = (STATE["tanks"].get(key) or {}).get("state")
        reading = str(tank.get("reading", "")).strip()

        STATE["tanks"][key] = {
            "site": site,
            "tank_name": tank_name,
            "state": action,
            "reading": reading,
            "updated_at": now.isoformat(),
        }

        if prev_action != action:
            msg = format_tank_alert(site, tank_name, action, reading)
            await broadcast_html(app, msg)
            alerts_sent += 1

    for rep in payload.get("api_reports", []):
        dedup_key = (
            f"{rep.get('request_id','')}|{rep.get('process','')}|{rep.get('timestamp','')}"
        )
        if dedup_key in STATE["api_reports_seen"]:
            continue
        STATE["api_reports_seen"].append(dedup_key)
        STATE["api_reports_seen"] = STATE["api_reports_seen"][-500:]

        msg = format_api_report_alert(rep)
        if msg:
            await broadcast_html(app, msg)
            alerts_sent += 1

    for block in payload.get("site_readings", []):
        site = str(block.get("site", "Unknown Site")).strip()
        for note in check_reading_health(site, block.get("readings", [])):
            last_sent = STATE.get("client_followup_sent", {}).get(site)
            should_send = True
            if last_sent:
                try:
                    if now - datetime.fromisoformat(last_sent) < timedelta(hours=4):
                        should_send = False
                except ValueError:
                    pass
            if should_send:
                await broadcast_html(app, note)
                STATE.setdefault("client_followup_sent", {})[site] = now.isoformat()
                alerts_sent += 1

    STATE["last_poll_at"] = now.isoformat()
    save_state(STATE)
    return {"ok": True, "maintenance": False, "alerts_sent": alerts_sent}


async def background_monitor_loop(app: Application) -> None:
    while True:
        try:
            if STATE.get("maintenance_mode"):
                logger.debug("Maintenance ON; monitor loop paused.")
            else:
                if M2M_COOKIE or (M2M_USERNAME and M2M_PASSWORD):
                    try:
                        live_devs = await asyncio.to_thread(SCRAPER.fetch_devices)
                        if live_devs:
                            await process_telemetry_batch(app, {"devices": live_devs})
                    except Exception as exc:
                        logger.warning("Live device fetch warning: %s", exc)

                now = datetime.now()
                changed = False
                for serial, dev in list(STATE.get("devices", {}).items()):
                    if dev.get("status") == "DISCONNECTED":
                        parsed = parse_m2m_timestamp(dev.get("timestamp", ""))
                        elapsed = now - (parsed or now)
                        if elapsed >= DISCONNECT_ALERT_THRESHOLD and serial not in STATE.get(
                            "disconnect_notified", {}
                        ):
                            msg = format_device_alert(dev, "DISCONNECTED", elapsed)
                            await broadcast_html(app, msg)
                            STATE.setdefault("disconnect_notified", {})[serial] = (
                                now.isoformat()
                            )
                            changed = True
                if changed:
                    save_state(STATE)
        except Exception as exc:
            logger.error("Monitor loop error: %s", exc)
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


# ==============================================================================
# COMPANION BOT HTTP BRIDGE (STDLIB ThreadingHTTPServer — NO aiohttp NEEDED)
# ==============================================================================
def _run_coro_sync(coro: Any) -> Any:
    if _MAIN_LOOP is None or _MAIN_LOOP.is_closed():
        return asyncio.run(coro)
    fut = asyncio.run_coroutine_threadsafe(coro, _MAIN_LOOP)
    return fut.result(timeout=30)


def execute_companion_command(cmd: str, args: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    clean_cmd = cmd.strip().lower()
    STATE.setdefault("companion_history", []).append(
        {"ts": datetime.now().isoformat(), "command": clean_cmd, "args": args}
    )
    STATE["companion_history"] = STATE["companion_history"][-100:]

    if clean_cmd == "maintenance_on":
        STATE["maintenance_mode"] = True
        save_state(STATE)
        if _TG_APP is not None:
            _run_coro_sync(
                broadcast_html(_TG_APP, f"🛠️ <b>Companion:</b> {BADGE_MAP['MAINT_ON']}")
            )
        return 200, {"ok": True, "maintenance_mode": True}

    if clean_cmd == "maintenance_off":
        STATE["maintenance_mode"] = False
        save_state(STATE)
        if _TG_APP is not None:
            _run_coro_sync(
                broadcast_html(_TG_APP, f"✅ <b>Companion:</b> {BADGE_MAP['MAINT_OFF']}")
            )
        return 200, {"ok": True, "maintenance_mode": False}

    if clean_cmd == "status":
        return 200, {
            "ok": True,
            "maintenance_mode": STATE.get("maintenance_mode", False),
            "ai_mode": STATE.get("ai_mode", "auto"),
            "devices_count": len(STATE.get("devices", {})),
            "tanks_count": len(STATE.get("tanks", {})),
            "last_poll_at": STATE.get("last_poll_at"),
        }

    if clean_cmd == "ingest_telemetry":
        if _TG_APP is None:
            return 503, {"ok": False, "error": "Bot application not ready"}
        res = _run_coro_sync(process_telemetry_batch(_TG_APP, args))
        return 200, res

    if clean_cmd == "ai_ask":
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return 400, {"ok": False, "error": "Missing prompt"}
        reply = AI_ENGINE.ask(prompt, preferred_mode=args.get("ai_mode"))
        return 200, {"ok": True, "reply": reply}

    if clean_cmd == "set_ai_mode":
        mode = str(args.get("mode", "auto")).strip().lower()
        if mode not in {"auto", "deepseek", "groq"}:
            return 400, {"ok": False, "error": "Invalid AI mode"}
        STATE["ai_mode"] = mode
        save_state(STATE)
        return 200, {"ok": True, "ai_mode": mode}

    if clean_cmd == "patch_code":
        code = str(args.get("code", ""))
        note = str(args.get("note", "companion_patch"))
        ok, detail = apply_safe_patch(code, note)
        return 200, {"ok": ok, "detail": detail}

    if clean_cmd == "backup":
        path = create_timestamped_backup("companion")
        return 200, {"ok": True, "backup": path}

    if clean_cmd == "rollback":
        fname = str(args.get("filename", "")).strip()
        ok, detail = rollback_to_backup(fname)
        return 200, {"ok": ok, "detail": detail}

    if clean_cmd == "send_alert":
        text = str(args.get("text", "")).strip()
        if not text:
            return 400, {"ok": False, "error": "Missing text"}
        if _TG_APP is not None:
            _run_coro_sync(broadcast_html(_TG_APP, text))
        return 200, {"ok": True, "sent": True}

    return 400, {"ok": False, "error": f"Unknown command: {clean_cmd}"}


class CompanionHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("CompanionHTTP: " + format, *args)

    def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        if self.path.rstrip("/") != "/companion/command":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        token = self.headers.get("X-Companion-Token", "").strip()
        if not COMPANION_SECRET or not hmac.compare_digest(token, COMPANION_SECRET):
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        try:
            body_raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(body_raw or "{}")
        except Exception:
            self._send_json(400, {"ok": False, "error": "Invalid JSON"})
            return

        cmd = str(body.get("command", "")).strip()
        args = body.get("args") or {}
        if not isinstance(args, dict):
            args = {}

        code, resp_payload = execute_companion_command(cmd, args)
        self._send_json(code, resp_payload)


def start_companion_http_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((COMPANION_HOST, COMPANION_PORT), CompanionHTTPHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info(
        "Companion HTTP bridge listening on http://%s:%s",
        COMPANION_HOST,
        COMPANION_PORT,
    )
    return server


# ==============================================================================
# TELEGRAM HANDLERS (STRICT ADMIN-ONLY VISIBILITY & ACCESS)
# ==============================================================================
def build_keyboard(user_id: Optional[int]) -> InlineKeyboardMarkup:
    if not is_admin(user_id):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔐 Admin Login (/login 123456)", callback_data="hint_login")]
        ])

    maint_btn = (
        "🔴 Maintenance: ON (Click OFF)"
        if STATE.get("maintenance_mode")
        else "🟢 Maintenance: OFF (Click ON)"
    )
    ai_label = STATE.get("ai_mode", "auto").upper()

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(maint_btn, callback_data="adm_toggle_maint")],
        [
            InlineKeyboardButton(f"🤖 AI: {ai_label}", callback_data="adm_cycle_ai"),
            InlineKeyboardButton("📊 Status", callback_data="adm_status"),
        ],
        [
            InlineKeyboardButton("💾 Backup", callback_data="adm_backup"),
            InlineKeyboardButton("📌 Bind Alert Chat", callback_data="adm_bind_chat"),
        ],
        [InlineKeyboardButton("🔒 Logout", callback_data="adm_logout")],
    ])


async def _denied(update: Update) -> bool:
    user = update.effective_user
    if not user or not is_admin(user.id):
        if update.message:
            await update.message.reply_text("Access denied.")
        return True
    return False


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    uid = user.id if user else None

    if not is_admin(uid):
        await update.message.reply_text(
            "EnviroFRONT M2M Bot ready.\nUse /login <password> to unlock.",
            reply_markup=build_keyboard(uid),
        )
        return

    maint_badge = (
        BADGE_MAP["MAINT_ON"] if STATE.get("maintenance_mode") else BADGE_MAP["MAINT_OFF"]
    )
    await update.message.reply_html(
        "🛡️ <b>EnviroFRONT Unified Admin Panel</b>\n"
        f"• <b>Maintenance:</b> {maint_badge}\n"
        f"• <b>AI Mode:</b> <code>{STATE.get('ai_mode', 'auto').upper()}</code>\n\n"
        "<b>Commands:</b>\n"
        "• <code>/maint on</code> | <code>/maint off</code>\n"
        "• <code>/ai &lt;prompt&gt;</code> | <code>/aimode auto|deepseek|groq</code>\n"
        "• <code>/companion &lt;cmd&gt; [json_args]</code>\n"
        "• <code>/patch &lt;python_code&gt;</code>\n"
        "• <code>/backups</code> | <code>/rollback &lt;file.bak&gt;</code>\n"
        "• <code>/status</code> | <code>/logout</code>",
        reply_markup=build_keyboard(uid),
    )


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    if not context.args:
        await update.message.reply_text("Usage: /login <password>")
        return

    secret = " ".join(context.args).strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if hmac.compare_digest(secret, ADMIN_PASSWORD):
        grant_admin(user.id, hours=12)
        await cmd_start(update, context)
    else:
        await update.effective_message.reply_text("Invalid credentials.")


async def cmd_logout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_admin(user.id):
        return
    revoke_admin(user.id)
    await update.message.reply_text("Logged out.", reply_markup=build_keyboard(user.id))


async def cmd_maint(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    arg = (context.args[0].lower() if context.args else "").strip()
    if arg in {"on", "1", "true", "enable"}:
        STATE["maintenance_mode"] = True
        save_state(STATE)
        await update.message.reply_html(
            BADGE_MAP["MAINT_ON"], reply_markup=build_keyboard(update.effective_user.id)
        )
    elif arg in {"off", "0", "false", "disable"}:
        STATE["maintenance_mode"] = False
        save_state(STATE)
        await update.message.reply_html(
            BADGE_MAP["MAINT_OFF"], reply_markup=build_keyboard(update.effective_user.id)
        )
    else:
        badge = (
            BADGE_MAP["MAINT_ON"] if STATE.get("maintenance_mode") else BADGE_MAP["MAINT_OFF"]
        )
        await update.message.reply_html(
            f"Current: {badge}\nUse <code>/maint on</code> or <code>/maint off</code>."
        )


async def cmd_aimode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    if not context.args:
        await update.message.reply_html(
            f"AI Mode: <code>{STATE.get('ai_mode', 'auto')}</code>\nUse: <code>/aimode auto|deepseek|groq</code>"
        )
        return
    mode = context.args[0].strip().lower()
    if mode not in {"auto", "deepseek", "groq"}:
        await update.message.reply_text("Invalid mode. Choose auto, deepseek, or groq.")
        return
    STATE["ai_mode"] = mode
    save_state(STATE)
    await update.message.reply_html(f"AI Mode set to <code>{mode.upper()}</code>.")


async def cmd_ai(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    prompt = " ".join(context.args).strip()
    if not prompt:
        await update.message.reply_text("Usage: /ai <question>")
        return
    msg = await update.message.reply_text("Running dual AI...")
    out = await asyncio.to_thread(AI_ENGINE.ask, prompt)
    await msg.edit_text(out[:4000])


async def cmd_patch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    raw_code = (
        update.message.text.partition(" ")[2]
        if update.message and update.message.text
        else ""
    )
    if not raw_code.strip():
        await update.message.reply_text("Usage: /patch <python_snippet>")
        return
    ok, info = apply_safe_patch(raw_code, note="telegram_patch")
    await update.message.reply_text(info)


async def cmd_backups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    files = list_backups()
    if not files:
        await update.message.reply_text("No backups found.")
        return
    listing = "\n".join(f"• <code>{fn}</code>" for fn in files)
    await update.message.reply_html(f"<b>Recent Backups:</b>\n{listing}")


async def cmd_rollback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /rollback <backup_filename.bak>")
        return
    ok, info = rollback_to_backup(context.args[0].strip())
    await update.message.reply_text(info)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    maint_badge = (
        BADGE_MAP["MAINT_ON"] if STATE.get("maintenance_mode") else BADGE_MAP["MAINT_OFF"]
    )
    text = (
        "📊 <b>EnviroFRONT Bot Status</b>\n"
        f"• <b>Maintenance:</b> {maint_badge}\n"
        f"• <b>AI Mode:</b> <code>{STATE.get('ai_mode', 'auto').upper()}</code>\n"
        f"• <b>Tracked Devices:</b> <code>{len(STATE.get('devices', {}))}</code>\n"
        f"• <b>Tracked Tanks:</b> <code>{len(STATE.get('tanks', {}))}</code>\n"
        f"• <b>Disconnect Threshold:</b> <code>{int(DISCONNECT_ALERT_THRESHOLD.total_seconds() // 3600)} hrs</code>\n"
        f"• <b>Last Poll:</b> <code>{STATE.get('last_poll_at') or 'Never'}</code>"
    )
    await update.message.reply_html(
        text, reply_markup=build_keyboard(update.effective_user.id)
    )


async def cmd_companion(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _denied(update):
        return
    if not context.args:
        await update.message.reply_html(
            "<b>Companion Bridge Commands:</b>\n"
            "• <code>/companion maintenance_on</code>\n"
            "• <code>/companion maintenance_off</code>\n"
            "• <code>/companion status</code>\n"
            "• <code>/companion ai_ask {\"prompt\": \"...\"}</code>"
        )
        return

    cmd = context.args[0].strip().lower()
    raw_args = " ".join(context.args[1:]).strip()
    args_dict: Dict[str, Any] = {}
    if raw_args:
        try:
            args_dict = json.loads(raw_args)
        except Exception as exc:
            await update.message.reply_text(f"Invalid JSON args: {exc}")
            return

    code, resp_payload = await asyncio.to_thread(
        execute_companion_command, cmd, args_dict
    )
    await update.message.reply_text(
        f"Companion ({code}):\n{json.dumps(resp_payload, ensure_ascii=False)[:3500]}"
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    uid = query.from_user.id if query.from_user else None
    data = query.data or ""

    if data == "hint_login":
        await query.answer("Use /login <password>", show_alert=False)
        return

    if not is_admin(uid):
        await query.answer("Unauthorized", show_alert=True)
        return

    if data == "adm_toggle_maint":
        STATE["maintenance_mode"] = not bool(STATE.get("maintenance_mode"))
        save_state(STATE)
        await query.answer("Maintenance toggled")
        await query.edit_message_reply_markup(reply_markup=build_keyboard(uid))

    elif data == "adm_cycle_ai":
        cycle = ["auto", "deepseek", "groq"]
        cur = STATE.get("ai_mode", "auto")
        nxt = cycle[(cycle.index(cur) + 1) % len(cycle)] if cur in cycle else "auto"
        STATE["ai_mode"] = nxt
        save_state(STATE)
        await query.answer(f"AI: {nxt.upper()}")
        await query.edit_message_reply_markup(reply_markup=build_keyboard(uid))

    elif data == "adm_status":
        await query.answer()
        await cmd_status(update, context)

    elif data == "adm_backup":
        path = create_timestamped_backup("ui")
        await query.answer(f"Saved: {os.path.basename(path)}", show_alert=False)

    elif data == "adm_bind_chat":
        cid = str(query.message.chat_id) if query.message else ""
        if cid and cid not in STATE.get("alert_chat_ids", []):
            STATE.setdefault("alert_chat_ids", []).append(cid)
            save_state(STATE)
        await query.answer("Alert chat bound")

    elif data == "adm_logout":
        revoke_admin(uid)
        await query.answer("Logged out")
        await query.edit_message_text("Logged out.", reply_markup=build_keyboard(uid))


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_admin(user.id) or not update.message or not update.message.text:
        return
    prompt = update.message.text.strip()
    if prompt.startswith("/"):
        return
    msg = await update.message.reply_text("Thinking...")
    reply = await asyncio.to_thread(AI_ENGINE.ask, prompt)
    await msg.edit_text(reply[:4000])


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
async def main() -> None:
    global _MAIN_LOOP, _TG_APP

    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN (ya TELEGRAM_BOT_TOKEN) is not set.")

    _MAIN_LOOP = asyncio.get_running_loop()
    tg_app = Application.builder().token(BOT_TOKEN).build()
    _TG_APP = tg_app

    tg_app.add_handler(CommandHandler("start", cmd_start))
    tg_app.add_handler(CommandHandler("login", cmd_login))
    tg_app.add_handler(CommandHandler("logout", cmd_logout))
    tg_app.add_handler(CommandHandler("maint", cmd_maint))
    tg_app.add_handler(CommandHandler("ai", cmd_ai))
    tg_app.add_handler(CommandHandler("aimode", cmd_aimode))
    tg_app.add_handler(CommandHandler("patch", cmd_patch))
    tg_app.add_handler(CommandHandler("backups", cmd_backups))
    tg_app.add_handler(CommandHandler("rollback", cmd_rollback))
    tg_app.add_handler(CommandHandler("status", cmd_status))
    tg_app.add_handler(CommandHandler("companion", cmd_companion))
    tg_app.add_handler(CallbackQueryHandler(handle_callback))
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    http_server = start_companion_http_server()

    await tg_app.initialize()
    await tg_app.start()
    monitor_task = asyncio.create_task(background_monitor_loop(tg_app))

    try:
        await tg_app.updater.start_polling(drop_pending_updates=True)
        while True:
            await asyncio.sleep(3600)
    finally:
        monitor_task.cancel()
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
        http_server.shutdown()
        http_server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
