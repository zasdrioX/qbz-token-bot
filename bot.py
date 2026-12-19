from __future__ import annotations

import os
import re
import html
import json
import time
import asyncio
from datetime import datetime, timezone, timedelta
import httpx
from aiohttp import web
from dotenv import load_dotenv
from pyrogram import Client, filters, idle, raw
from pyrogram.enums import ParseMode
from pyrogram.errors import RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    BotCommand,
)

# Load environment configuration
load_dotenv()

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
DEFAULT_LIMIT = int(os.getenv("MAX_TOKENS_PER_COUNTRY", "2"))

if not API_ID or not API_HASH or not BOT_TOKEN:
    raise ValueError("Missing API_ID, API_HASH, or BOT_TOKEN in environment!")

CHANNEL_USERNAME = "QbzTokens"
MESSAGE_ID = 3

# Qobuz API Configuration
QOBUZ_APP_ID = "312369995"
API_BASE = "https://www.qobuz.com/api.json/0.2/"

# Rate limiting lock & timestamp tracking
LAST_CHECK_TIMESTAMP = 0.0
RATE_LIMIT_SECONDS = 10
CHECK_INTERVAL_SECONDS = 1 * 3600  # 1 Hour
CHECK_LOCK = asyncio.Lock()

# Indian Standard Time (UTC+05:30)
IST = timezone(timedelta(hours=5, minutes=30))
VAULT_FILE = "tokens_vault.json"


# ---------------- State & Standby Queue Storage ----------------

DEFAULT_SETTINGS = {
    "token_layout": "table_copy_btn",  # "table_copy_btn" | "quote_above_table" | "table_only"
    "auto_purge": False,
    "death_alerts": True,
    "show_region_pills": True,
    "show_credentials": True,
}


def load_vault() -> dict:
    if os.path.exists(VAULT_FILE):
        try:
            with open(VAULT_FILE, "r") as f:
                data = json.load(f)
                if "limit" not in data:
                    data["limit"] = DEFAULT_LIMIT
                if "queue" not in data:
                    data["queue"] = {}
                if "history" not in data:
                    data["history"] = {}
                if "post_tokens" not in data:
                    data["post_tokens"] = []
                settings = dict(DEFAULT_SETTINGS)
                if isinstance(data.get("settings"), dict):
                    settings.update(data["settings"])
                data["settings"] = settings
                return data
        except Exception:
            pass
    return {
        "limit": DEFAULT_LIMIT,
        "queue": {},
        "history": {},
        "post_tokens": [],
        "settings": dict(DEFAULT_SETTINGS),
    }


def save_vault(data: dict):
    with open(VAULT_FILE, "w") as f:
        json.dump(data, f, indent=2)


vault = load_vault()


def get_settings() -> dict:
    if not isinstance(vault.get("settings"), dict):
        vault["settings"] = dict(DEFAULT_SETTINGS)
    return vault["settings"]


# ---------------- Utilities & Formatters ----------------

def get_bot_api_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🔄 Re-check Tokens", "callback_data": "recheck_tokens"},
                {"text": "🧹 Purge Dead Tokens", "callback_data": "purge_dead_tokens"},
            ]
        ]
    }


def format_ist_datetime(ts: float) -> str:
    """Format a Unix timestamp in IST like '15 Dec 2026 03:25 pm IST'."""
    dt = datetime.fromtimestamp(ts, IST)
    date_part = dt.strftime("%d %b %Y")
    time_part = dt.strftime("%I:%M %p").lower()
    return f"{date_part} {time_part} IST"


def format_table_status(status: str) -> str:
    """Map internal status strings to clean table-friendly labels."""
    mapping = {
        "✅ [ACTIVE - Studio]": "✅ Active (Studio)",
        "🚫 [BLOCKED]": "🚫 Blocked",
        "❌ [INVALID]": "❌ Invalid",
        "⚠️ [EXPIRED]": "⚠️ Expired",
        "⚪ [FREE TIER]": "⚪ Free Tier",
        "⚠️ [CHECK FAILED]": "⚠️ Check Failed",
    }
    return mapping.get(status, status)


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


async def bot_api_edit_message(
    http_client: httpx.AsyncClient,
    chat_id: str,
    message_id: int,
    rich_html: str,
    reply_markup: dict = None,
) -> None:
    """Edit a message via Telegram Bot API 10.1+ rich_message (InputRichMessage HTML)."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "rich_message": {"html": rich_html},
        "link_preview_options": {"is_disabled": True},
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    resp = await http_client.post(url, json=payload, timeout=20)
    data = resp.json() if resp.text else {}
    if not data.get("ok"):
        desc = data.get("description", f"HTTP {resp.status_code}")
        if "message is not modified" in desc.lower():
            print("[*] Channel post unchanged (message is not modified).")
            return
        raise RuntimeError(f"Telegram Bot API error: {desc}")


async def bot_api_fetch_post_tokens_fallback(
    http_client: httpx.AsyncClient,
    channel_username: str,
    message_id: int,
    admin_user_id: int,
) -> list:
    """Fallback to read tokens from a Rich Message via Bot API forwardMessage + deleteMessage."""
    if not admin_user_id:
        return []
    fwd_url = f"https://api.telegram.org/bot{BOT_TOKEN}/forwardMessage"
    del_url = f"https://api.telegram.org/bot{BOT_TOKEN}/deleteMessage"
    try:
        resp = await http_client.post(
            fwd_url,
            json={
                "chat_id": admin_user_id,
                "from_chat_id": f"@{channel_username}",
                "message_id": message_id,
                "disable_notification": True,
            },
            timeout=15,
        )
        data = resp.json() if resp.text else {}
        if not data.get("ok"):
            print(f"[-] Bot API forward fallback failed: {data.get('description')}")
            return []
        result = data.get("result", {})
        fwd_msg_id = result.get("message_id")
        if fwd_msg_id:
            try:
                await http_client.post(
                    del_url,
                    json={"chat_id": admin_user_id, "message_id": fwd_msg_id},
                    timeout=10,
                )
            except Exception:
                pass
        raw_json_str = json.dumps(result, ensure_ascii=False)
        tokens = re.findall(r"[A-Za-z0-9_-]{70,}", raw_json_str)
        seen = set()
        unique_tokens = []
        for t in tokens:
            if t not in seen:
                seen.add(t)
                unique_tokens.append(t)
        return unique_tokens
    except Exception as e:
        print(f"[-] Bot API forward fallback error: {e}")
        return []


def country_code_to_flag(country_code: str) -> str:
    if not country_code or len(country_code) != 2 or country_code.upper() == "UNKNOWN":
        return "🌐"
    return "".join(chr(127397 + ord(c)) for c in country_code.upper())


def qobuz_headers(token: str) -> dict:
    return {
        "X-Device-Platform": "android",
        "X-Device-Model": "Pixel 3",
        "X-Device-Os-Version": "10",
        "X-Device-Manufacturer-Id": "ffffffff-5783-1f51-ffff-ffffef05ac4a",
        "X-App-Version": "5.16.1.5",
        "User-Agent": (
            "Dalvik/2.1.0 (Linux; U; Android 10; Pixel 3 Build/QP1A.190711.020) "
            "QobuzMobileAndroid/5.16.1.5-b21041415"
        ),
        "X-User-Auth-Token": token,
    }


def format_expiry(exp_raw: str) -> str:
    if not exp_raw:
        return "N/A"
    clean_date = str(exp_raw).split("T")[0].strip()
    try:
        dt = datetime.strptime(clean_date, "%Y-%m-%d")
        return dt.strftime("%d %b %Y")
    except Exception:
        return clean_date


def get_current_ist_timestamp() -> str:
    now_ist = datetime.now(IST)
    return now_ist.strftime("%d %b %Y | %I:%M %p IST")


def format_duration(seconds: float) -> str:
    total_seconds = int(max(0, seconds))
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60

    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


async def notify_admin_token_died(app: Client, token: str, country: str, status: str, first_seen: float):
    if not get_settings().get("death_alerts", True):
        return
    if not ADMIN_USER_ID:
        print("[-] Notification skipped: ADMIN_USER_ID not configured!")
        return

    now_ts = time.time()
    lifespan = format_duration(now_ts - first_seen)
    posted_date_str = datetime.fromtimestamp(first_seen, IST).strftime("%d %b %Y | %I:%M %p IST")
    flag = country_code_to_flag(country)

    text = (
        f"🚨 <b>Token Deceased Alert!</b>\n\n"
        f"• <b>Country:</b> {country} {flag}\n"
        f"• <b>Status:</b> <b>{status}</b>\n"
        f"• <b>Survived For:</b> <code>{lifespan}</code>\n"
        f"• <b>First Posted:</b> <code>{posted_date_str}</code>\n\n"
        f"<b>Token:</b>\n"
        f"<blockquote><code>{token}</code></blockquote>"
    )

    try:
        await app.send_message(chat_id=int(ADMIN_USER_ID), text=text, parse_mode=ParseMode.HTML)
        print(f"[+] Death notification delivered to admin ({ADMIN_USER_ID}) for {country} token!")
    except RPCError as e:
        print(f"[-] Telegram RPC Error sending DM to {ADMIN_USER_ID}: {e.MESSAGE or e}")
    except Exception as e:
        print(f"[-] Failed to send DM notification to admin: {e}")


# ---------------- Qobuz API Validator ----------------

async def check_qobuz_token(client: httpx.AsyncClient, token: str) -> tuple[str, str, str, bool]:
    params = {"app_id": QOBUZ_APP_ID, "user_auth_token": token}
    try:
        resp = await client.get(
            f"{API_BASE}user/get",
            params=params,
            headers=qobuz_headers(token),
            timeout=10,
        )
        try:
            data = resp.json()
        except Exception:
            data = {}

        if not isinstance(data, dict):
            data = {}

        user_obj = data.get("user") if isinstance(data.get("user"), dict) else data
        raw_country = user_obj.get("country_code") or data.get("country_code")
        detected_country = str(raw_country).upper() if raw_country else "UNKNOWN"

        if resp.status_code == 403 or data.get("error_code") == "USER_BLOCKED":
            return "🚫 [BLOCKED]", "Blocked", detected_country, False

        if resp.status_code != 200:
            return "❌ [INVALID]", "N/A", detected_country, False

        credential = user_obj.get("credential") if isinstance(user_obj.get("credential"), dict) else {}
        subscription = user_obj.get("subscription") if isinstance(user_obj.get("subscription"), dict) else {}
        parameters = credential.get("parameters") if isinstance(credential.get("parameters"), dict) else {}
        is_streamable = bool(parameters)

        exp_date_raw = (
            subscription.get("end_date")
            or subscription.get("expiration_date")
            or credential.get("end_date")
        )
        formatted_exp = format_expiry(exp_date_raw)

        is_expired = False
        if exp_date_raw:
            try:
                exp_date = datetime.strptime(str(exp_date_raw).split("T")[0], "%Y-%m-%d")
                if exp_date < datetime.now():
                    is_expired = True
            except Exception:
                pass

        if is_streamable and not is_expired:
            return "✅ [ACTIVE - Studio]", formatted_exp, detected_country, True
        elif is_expired or (exp_date_raw and not is_streamable):
            return "⚠️ [EXPIRED]", formatted_exp, detected_country, False
        else:
            return "⚪ [FREE TIER]", formatted_exp, detected_country, False

    except httpx.RequestError:
        return "⚠️ [CHECK FAILED]", "N/A", "UNKNOWN", False


# ---------------- Core Synchronizer ----------------

def build_token_entry(
    token: str,
    country: str,
    status: str,
    expiry: str,
    is_active: bool,
    token_meta: dict,
    now_ts: float,
) -> dict:
    first_seen = token_meta.get("first_seen", now_ts)
    added_on = format_ist_datetime(first_seen)

    if is_active:
        token_meta.pop("died_at", None)
        elapsed = max(0.0, now_ts - first_seen)
        timer_text = f"⏱ Working past {format_duration(elapsed)}"
    elif status == "⚠️ [CHECK FAILED]":
        died_at = token_meta.get("died_at")
        if died_at:
            elapsed = max(0.0, died_at - first_seen)
            timer_text = f"⏹ Worked for {format_duration(elapsed)}"
        else:
            elapsed = max(0.0, now_ts - first_seen)
            timer_text = f"⏱ Working past {format_duration(elapsed)}"
    else:
        if not token_meta.get("died_at"):
            token_meta["died_at"] = now_ts
        elapsed = max(0.0, token_meta["died_at"] - first_seen)
        timer_text = f"⏹ Worked for {format_duration(elapsed)}"

    return {
        "country": country,
        "token": token,
        "status": status,
        "expiry": expiry,
        "is_active": is_active,
        "added_on": added_on,
        "timer_text": timer_text,
    }


def format_region_html(idx: int, cc: str, tokens: list, settings: dict = None) -> str:
    cfg = settings if settings is not None else get_settings()
    token_layout = cfg.get("token_layout", "table_copy_btn")
    show_region_pills = cfg.get("show_region_pills", True)

    flag = country_code_to_flag(cc)
    cc_esc = html.escape(cc, quote=False)
    if show_region_pills:
        region_header = (
            '<tg-button-row align="center">'
            f'<tg-button type="callback_data" data="region_{cc_esc}"><b>{idx}. {cc_esc} {flag}</b></tg-button>'
            '</tg-button-row>'
        )
    else:
        region_header = f"<h3><b>{idx}. {cc_esc} {flag}</b></h3>"

    parts = ["<hr>", region_header]

    for t_idx, t in enumerate(tokens, 1):
        token_esc = html.escape(t["token"], quote=False)
        status_label = html.escape(format_table_status(t["status"]), quote=False)
        expiry_label = html.escape(str(t["expiry"]), quote=False)
        added_label = html.escape(t["added_on"], quote=False)
        timer_label = html.escape(t["timer_text"], quote=False)

        details_cell = (
            '<tr><td align="center">'
            f"<b>Status:</b> {status_label}<br>"
            f"<b>Expiry:</b> {expiry_label}<br>"
            f"<b>Added:</b> {added_label}<br>"
            f"<b>Timer:</b> {timer_label}"
            "</td></tr>"
        )

        if token_layout == "quote_above_table":
            parts.append(
                f"<blockquote><code>{token_esc}</code></blockquote>\n"
                '<table border="1">'
                "<tbody>"
                f'<tr><th align="center"><b>Token #{t_idx}</b></th></tr>'
                f"{details_cell}"
                "</tbody>"
                "</table>"
            )
        else:
            parts.append(
                '<table border="1">'
                "<tbody>"
                f'<tr><th align="center"><b>Token #{t_idx}</b><br><code>{token_esc}</code></th></tr>'
                f"{details_cell}"
                "</tbody>"
                "</table>"
            )
            if token_layout == "table_copy_btn":
                parts.append(
                    '<tg-button-row align="center">'
                    f'<tg-button type="copy_text" text="{token_esc}">📋 Copy Token #{t_idx}</tg-button>'
                    '</tg-button-row>'
                )

    return "\n".join(parts)


MAIN_TITLE = "🎵 Qobuz Studio Tokens ✨"


def build_footer_html(last_checked_timestamp: str, settings: dict = None) -> str:
    cfg = settings if settings is not None else get_settings()
    parts = []
    if cfg.get("show_credentials", True):
        parts.extend([
            "<hr>",
            "<h3>⚙️ Required App Credentials</h3>",
            "<p>• <b>User ID:</b> <code>14232934</code></p>",
            "<p>• <b>app_id:</b> <code>312369995</code></p>",
            "<p>• <b>app_secret:</b> <code>e79f8b9be485692b0e5f9dd895826368</code></p>",
        ])
    parts.extend([
        "<hr>",
        f"<p>☑️ <b>Last Checked:</b> <code>{last_checked_timestamp}</code></p>",
        "<p><i>🔄 Auto-checked &amp; updated every hour</i></p>",
        "<p>Enjoy! 😊🥂</p>",
    ])
    return "\n".join(parts)


async def update_token_post(app: Client, purge_dead: bool = False, incoming_tokens: list = None) -> dict:
    global vault
    print(f"[*] Fetching post {MESSAGE_ID} from @{CHANNEL_USERNAME} (Purge: {purge_dead})...")
    msg: Message = await app.get_messages(CHANNEL_USERNAME, MESSAGE_ID)

    content = (msg.text or msg.caption or "") if msg else ""
    if not content:
        try:
            peer = await app.resolve_peer(CHANNEL_USERNAME)
            raw_res = await app.invoke(
                raw.functions.channels.GetMessages(
                    channel=peer,
                    id=[raw.types.InputMessageID(id=MESSAGE_ID)],
                )
            )
            if raw_res and getattr(raw_res, "messages", None):
                raw_msg = raw_res.messages[0]
                content = getattr(raw_msg, "message", "") or ""
        except Exception as e:
            print(f"[-] Raw message fetch fallback failed: {e}")

    lines = content.split("\n") if content else []

    header_pattern = re.compile(r"^(?:🌍\s*)?(\d+)\.\s+([A-Z]{2}|UNKNOWN)\s+([\U0001F1E6-\U0001F1FF]{2}|🌐)", re.IGNORECASE)
    token_search_pattern = re.compile(r"[A-Za-z0-9_-]{70,}")

    max_limit = vault.get("limit", DEFAULT_LIMIT)
    standby_queue = vault.get("queue", {})
    history = vault.get("history", {})
    known_post_tokens = set(vault.get("post_tokens", []))

    existing_tokens = []
    seen_tokens = set()
    current_country = "UNKNOWN"
    title = lines[0].strip() if lines and lines[0].strip() else "Qobuz Tokens ✨"
    unformatted_loose_tokens = list(incoming_tokens) if incoming_tokens else []

    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue

        if any(marker in stripped.lower() for marker in [
            "user id:", "⚠️ must use", "app_id:", "app_secret:", "enjoy!",
            "last checked:", "automatically", "auto-checked", "required app credentials",
            "🔑 token #",
        ]):
            continue

        if any(stripped.lower().startswith(prefix) for prefix in (
            "exp:", "expiry", "status:", "status ", "added ", "timer ",
        )):
            continue

        match_header = header_pattern.match(stripped)
        if match_header:
            current_country = match_header.group(2).upper()
            continue

        for tok in token_search_pattern.findall(stripped):
            if tok not in seen_tokens:
                seen_tokens.add(tok)
                if current_country != "UNKNOWN":
                    existing_tokens.append({"token": tok, "assigned_country": current_country})
                elif tok in known_post_tokens or tok in history:
                    fallback_cc = history.get(tok, {}).get("country", "UNKNOWN")
                    existing_tokens.append({"token": tok, "assigned_country": fallback_cc})
                else:
                    unformatted_loose_tokens.append(tok)

    if not existing_tokens and vault.get("post_tokens"):
        print(f"[*] Using {len(vault['post_tokens'])} cached post token(s) from vault...")
        for tok in vault["post_tokens"]:
            if tok not in seen_tokens:
                seen_tokens.add(tok)
                fallback_cc = history.get(tok, {}).get("country", "UNKNOWN")
                existing_tokens.append({"token": tok, "assigned_country": fallback_cc})

    now_ts = time.time()
    country_groups = {}

    async with httpx.AsyncClient() as http_client:
        if not existing_tokens:
            print("[*] Attempting Bot API fallback to read tokens from channel post...")
            fallback_tokens = await bot_api_fetch_post_tokens_fallback(
                http_client=http_client,
                channel_username=CHANNEL_USERNAME,
                message_id=MESSAGE_ID,
                admin_user_id=ADMIN_USER_ID,
            )
            for tok in fallback_tokens:
                if tok not in seen_tokens:
                    seen_tokens.add(tok)
                    fallback_cc = history.get(tok, {}).get("country", "UNKNOWN")
                    existing_tokens.append({"token": tok, "assigned_country": fallback_cc})

        if not content and not existing_tokens and not unformatted_loose_tokens:
            print("[-] Could not retrieve message content and no cached/incoming tokens available.")
            return {"status": "error", "message": "Failed to fetch post"}

        print(f"[*] Validating {len(existing_tokens)} tokens from channel post...")
        for item in existing_tokens:
            token = item["token"]
            status, expiry, detected_country, is_active = await check_qobuz_token(http_client, token)
            country = detected_country if detected_country != "UNKNOWN" else item["assigned_country"]

            if token not in history:
                history[token] = {
                    "first_seen": now_ts,
                    "country": country,
                    "last_status": status,
                    "is_active": is_active,
                    "notified_death": False,
                }

            token_meta = history[token]

            if not is_active and status != "⚠️ [CHECK FAILED]" and not token_meta.get("notified_death", False):
                await notify_admin_token_died(
                    app=app,
                    token=token,
                    country=country,
                    status=status,
                    first_seen=token_meta.get("first_seen", now_ts),
                )
                token_meta["notified_death"] = True

            token_meta["is_active"] = is_active
            token_meta["last_status"] = status
            token_meta["country"] = country

            entry = build_token_entry(token, country, status, expiry, is_active, token_meta, now_ts)

            if purge_dead and not is_active and status != "⚠️ [CHECK FAILED]":
                print(f"[x] Purging dead token ({status}): {token[:12]}...")
                continue

            if country not in country_groups:
                country_groups[country] = []

            country_groups[country].append(entry)

        for new_token in unformatted_loose_tokens:
            if new_token in seen_tokens:
                continue
            seen_tokens.add(new_token)
            status, expiry, detected_country, is_active = await check_qobuz_token(http_client, new_token)
            if not is_active:
                print(f"[-] Dropped inactive loose token: {status}")
                continue

            country = detected_country
            if country not in country_groups:
                country_groups[country] = []

            active_in_group = [t for t in country_groups[country] if t["is_active"]]
            if len(active_in_group) < max_limit:
                history[new_token] = {
                    "first_seen": now_ts,
                    "country": country,
                    "last_status": status,
                    "is_active": True,
                    "notified_death": False,
                }
                entry = build_token_entry(new_token, country, status, expiry, True, history[new_token], now_ts)
                country_groups[country].append(entry)
                print(f"[+] Added active token directly to post for {country}")
            else:
                if country not in standby_queue:
                    standby_queue[country] = []
                if new_token not in standby_queue[country]:
                    standby_queue[country].append(new_token)
                print(f"[~] Quota reached for {country} ({len(active_in_group)}/{max_limit}). Queued to standby.")

        for country, tokens in country_groups.items():
            active_count = sum(1 for t in tokens if t["is_active"])
            slots_needed = max_limit - active_count

            if slots_needed > 0 and country in standby_queue and standby_queue[country]:
                print(f"[*] Attempting to replenish {slots_needed} slot(s) for {country} from standby...")
                replenished = []
                remaining_in_queue = []

                for queued_token in standby_queue[country]:
                    if slots_needed > 0:
                        q_status, q_expiry, _, q_active = await check_qobuz_token(http_client, queued_token)
                        if q_active:
                            history[queued_token] = {
                                "first_seen": now_ts,
                                "country": country,
                                "last_status": q_status,
                                "is_active": True,
                                "notified_death": False,
                            }
                            entry = build_token_entry(
                                queued_token, country, q_status, q_expiry, True, history[queued_token], now_ts
                            )
                            replenished.append(entry)
                            slots_needed -= 1
                        else:
                            print(f"[x] Discarded dead token from standby: {queued_token[:12]}...")
                    else:
                        remaining_in_queue.append(queued_token)

                tokens.extend(replenished)
                standby_queue[country] = remaining_in_queue

        vault["queue"] = standby_queue
        vault["history"] = history
        vault["post_tokens"] = [
            t["token"]
            for tokens in country_groups.values()
            for t in tokens
        ]
        save_vault(vault)

        output_parts = [f"<h1><b><i>{html.escape(MAIN_TITLE, quote=False)}</i></b></h1>\n"]

        region_idx = 1
        for cc, tokens in sorted(country_groups.items()):
            if not tokens:
                continue
            output_parts.append(format_region_html(region_idx, cc, tokens) + "\n")
            region_idx += 1

        if region_idx == 1:
            output_parts.append("<blockquote><i>⏳ No active tokens posted right now. Stay tuned!</i></blockquote>\n")

        last_checked_timestamp = format_ist_datetime(now_ts)
        output_parts.append(build_footer_html(last_checked_timestamp))
        final_formatted_message = "\n".join(output_parts)

        print("[*] Updating channel message via Telegram Bot API (rich_message HTML)...")
        await bot_api_edit_message(
            http_client=http_client,
            chat_id=f"@{CHANNEL_USERNAME}",
            message_id=MESSAGE_ID,
            rich_html=final_formatted_message,
            reply_markup=get_bot_api_keyboard(),
        )
        print(f"[+] Channel post successfully updated at {last_checked_timestamp}!")
        return {"status": "ok", "timestamp": last_checked_timestamp}


# ---------------- Telegram Bot Instance & DM Handlers ----------------

app = Client(
    "qobuz_token_checker",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
)


def admin_only_filter(_, __, message: Message):
    return message.from_user and message.from_user.id == ADMIN_USER_ID


admin_filter = filters.create(admin_only_filter)

# ---------------- Commands ----------------

@app.on_message(filters.private & admin_filter & filters.command("start"))
async def dm_start_cmd(_, message: Message):
    limit = vault.get("limit", DEFAULT_LIMIT)
    text = (
        "👑 <b>Qobuz Token Checker Admin Console</b>\n\n"
        f"• <b>Max tokens per region:</b> <code>{limit}</code>\n\n"
        "<b>Available Commands:</b>\n"
        "• <code>/recheck</code> - Force refresh of channel post & queue\n"
        "• <code>/purge</code> - Remove all expired/invalid tokens from post\n"
        "• <code>/deleteall</code> - Remove all tokens from post (including working ones)\n"
        "• <code>/limit &lt;number&gt;</code> - Change max tokens shown per region\n"
        "• <code>/queue</code> - View tokens stored in standby\n"
        "• <code>/settings</code> - Configure token layout & bot options\n\n"
        "💡 <i>To add new tokens: send or paste raw tokens directly into this chat!</i>"
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML)


LAYOUT_LABELS = {
    "table_copy_btn": "Table + Copy Button (iOS & Android)",
    "quote_above_table": "Quote Block + Table (Monospace)",
    "table_only": "Table Only",
}


def build_settings_view() -> tuple[str, InlineKeyboardMarkup]:
    cfg = get_settings()
    layout = cfg.get("token_layout", "table_copy_btn")
    limit = vault.get("limit", DEFAULT_LIMIT)
    auto_purge = cfg.get("auto_purge", False)
    death_alerts = cfg.get("death_alerts", True)
    region_pills = cfg.get("show_region_pills", True)
    show_creds = cfg.get("show_credentials", True)

    def _on_off(val: bool) -> str:
        return "✅ ON" if val else "❌ OFF"

    text = (
        "⚙️ <b>Bot Settings (Admin Only)</b>\n\n"
        f"• <b>Token Copy Layout:</b> <code>{LAYOUT_LABELS.get(layout, layout)}</code>\n"
        f"• <b>Max Tokens / Region:</b> <code>{limit}</code>\n"
        f"• <b>Death Alerts DM:</b> {_on_off(death_alerts)}\n"
        f"• <b>Auto-Purge Dead (Hourly):</b> {_on_off(auto_purge)}\n"
        f"• <b>Region Pill Buttons:</b> {_on_off(region_pills)}\n"
        f"• <b>Show App Credentials:</b> {_on_off(show_creds)}\n\n"
        "<i>Tap any option below to change it, then tap <b>Apply & Refresh Post</b>.</i>"
    )

    def _mark(key: str, label: str) -> str:
        return f"✅ {label}" if layout == key else label

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_mark("table_copy_btn", "Table + Copy"), callback_data="cfg_layout_table_copy_btn"),
            InlineKeyboardButton(_mark("quote_above_table", "Quote + Table"), callback_data="cfg_layout_quote_above_table"),
            InlineKeyboardButton(_mark("table_only", "Table Only"), callback_data="cfg_layout_table_only"),
        ],
        [
            InlineKeyboardButton("➖ Limit", callback_data="cfg_limit_dec"),
            InlineKeyboardButton(f"Limit: {limit}", callback_data="cfg_noop"),
            InlineKeyboardButton("➕ Limit", callback_data="cfg_limit_inc"),
        ],
        [
            InlineKeyboardButton(f"🔔 Alerts: {'ON' if death_alerts else 'OFF'}", callback_data="cfg_toggle_death_alerts"),
            InlineKeyboardButton(f"🧹 Auto-Purge: {'ON' if auto_purge else 'OFF'}", callback_data="cfg_toggle_auto_purge"),
        ],
        [
            InlineKeyboardButton(f"🏷️ Pills: {'ON' if region_pills else 'OFF'}", callback_data="cfg_toggle_show_region_pills"),
            InlineKeyboardButton(f"⚙️ Creds: {'ON' if show_creds else 'OFF'}", callback_data="cfg_toggle_show_credentials"),
        ],
        [
            InlineKeyboardButton("🔄 Apply & Refresh Post", callback_data="cfg_apply"),
            InlineKeyboardButton("❌ Close", callback_data="cfg_close"),
        ],
    ])
    return text, keyboard


@app.on_message(filters.private & admin_filter & filters.command("settings"))
async def dm_settings_cmd(_, message: Message):
    text, keyboard = build_settings_view()
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


@app.on_message(filters.private & admin_filter & filters.command("limit"))
async def dm_set_limit(_, message: Message):
    global vault
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.reply_text("⚠️ Usage: <code>/limit 2</code> (must be a number)", parse_mode=ParseMode.HTML)
        return

    new_limit = int(parts[1])
    if new_limit < 1:
        await message.reply_text("⚠️ Limit must be at least 1.")
        return

    vault["limit"] = new_limit
    save_vault(vault)
    await message.reply_text(f"✅ Max tokens per country set to: <b>{new_limit}</b>", parse_mode=ParseMode.HTML)


@app.on_message(filters.private & admin_filter & filters.command("queue"))
async def dm_queue_cmd(_, message: Message):
    queue = vault.get("queue", {})
    total = sum(len(v) for v in queue.values())
    if not total:
        await message.reply_text("📦 Standby Queue is empty.", parse_mode=ParseMode.HTML)
        return

    report = [f"📦 <b>Standby Tokens Queue ({total} total):</b>\n"]
    for cc, tokens in queue.items():
        if tokens:
            flag = country_code_to_flag(cc)
            report.append(f"• <b>{cc} {flag}:</b> {len(tokens)} token(s) waiting")

    await message.reply_text("\n".join(report), parse_mode=ParseMode.HTML)


@app.on_message(filters.private & admin_filter & filters.command("recheck"))
async def dm_recheck_cmd(client: Client, message: Message):
    global LAST_CHECK_TIMESTAMP
    if CHECK_LOCK.locked():
        await message.reply_text("⏳ Check in progress. Please wait...")
        return

    wait_msg = await message.reply_text("🔄 Checking tokens & updating post...")
    async with CHECK_LOCK:
        LAST_CHECK_TIMESTAMP = time.time()
        try:
            res = await update_token_post(client, purge_dead=False)
            await wait_msg.edit_text(f"✅ Updated post successfully at {res.get('timestamp')}")
        except Exception as e:
            await wait_msg.edit_text(f"❌ Failed: {e}")


@app.on_message(filters.private & admin_filter & filters.command("purge"))
async def dm_purge_cmd(client: Client, message: Message):
    global LAST_CHECK_TIMESTAMP
    if CHECK_LOCK.locked():
        await message.reply_text("⏳ A check is currently running. Please wait...")
        return

    wait_msg = await message.reply_text("🧹 Purging dead tokens & filling from standby...")
    async with CHECK_LOCK:
        LAST_CHECK_TIMESTAMP = time.time()
        try:
            res = await update_token_post(client, purge_dead=True)
            await wait_msg.edit_text(f"✅ Post purged & updated at {res.get('timestamp')}")
        except Exception as e:
            await wait_msg.edit_text(f"❌ Failed: {e}")


@app.on_message(filters.private & admin_filter & filters.command("deleteall"))
async def dm_deleteall_cmd(client: Client, message: Message):
    global LAST_CHECK_TIMESTAMP, vault
    if CHECK_LOCK.locked():
        await message.reply_text("⏳ A check is currently running. Please wait...")
        return

    wait_msg = await message.reply_text("🗑️ Removing all tokens from the channel post...")
    async with CHECK_LOCK:
        now_ts = time.time()
        LAST_CHECK_TIMESTAMP = now_ts
        try:
            removed_count = len(vault.get("post_tokens", []))
            vault["post_tokens"] = []
            save_vault(vault)

            last_checked_timestamp = format_ist_datetime(now_ts)
            empty_post_html = "\n".join([
                f"<h1><b><i>{html.escape(MAIN_TITLE, quote=False)}</i></b></h1>\n",
                "<blockquote><i>⏳ No active tokens posted right now. Stay tuned!</i></blockquote>\n",
                build_footer_html(last_checked_timestamp),
            ])

            async with httpx.AsyncClient() as http_client:
                await bot_api_edit_message(
                    http_client=http_client,
                    chat_id=f"@{CHANNEL_USERNAME}",
                    message_id=MESSAGE_ID,
                    rich_html=empty_post_html,
                    reply_markup=get_bot_api_keyboard(),
                )

            await wait_msg.edit_text(
                f"✅ Removed all tokens from the post ({removed_count} cleared) at {last_checked_timestamp}."
            )
        except Exception as e:
            await wait_msg.edit_text(f"❌ Failed: {e}")


# Put /gen ABOVE the generic text catcher so it runs for everyone
@app.on_message(filters.private & filters.command("gen"))
async def dm_gen_cmd(client: Client, message: Message):
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await message.reply_text("⚠️ <b>Usage:</b>\n<code>/gen email password</code>", parse_mode=ParseMode.HTML)
        return

    email = parts[1].strip()
    password = parts[2].strip()
    status_msg = await message.reply_text("⏳ Authenticating with Qobuz...")

    params = {
        "app_id": QOBUZ_APP_ID,
        "app_secret": "e79f8b9be485692b0e5f9dd895826368",
        "username": email,
        "password": password
    }

    login_headers = {
        "X-Device-Platform": "android",
        "X-App-Version": "5.16.1.5"
    }

    try:
        async with httpx.AsyncClient() as http_client:
            resp = await http_client.get(f"{API_BASE}user/login", params=params, headers=login_headers, timeout=15)
            data = resp.json() if resp.text else {}

            if resp.status_code == 200 and "user_auth_token" in data:
                token = data.get("user_auth_token")
                
                # SECONDARY CHECK: Immediately test if the generated token is actually allowed to stream
                val_status, _, _, is_streamable = await check_qobuz_token(http_client, token)

                user = data.get("user") or {}
                credential = user.get("credential") or {}
                subscription = user.get("subscription") or {}
                parameters = credential.get("parameters") or {}

                display_name = user.get("display_name") or "Unknown"
                country = user.get("country_code", "UNKNOWN")
                flag = country_code_to_flag(country)
                
                creation_raw = str(user.get("creation_date", "")).split("T")[0]
                creation_date = format_expiry(creation_raw) if creation_raw else "Unknown"

                start_raw = subscription.get("start_date")
                start_date = format_expiry(start_raw) if start_raw else "N/A"
                
                exp_raw = subscription.get("end_date") or credential.get("end_date")
                exp_date = format_expiry(exp_raw) if exp_raw else "N/A"
                
                plan_name = credential.get("description") or subscription.get("offer") or "Free / Unknown"
                
                hires = parameters.get("hires_streaming", False)
                lossless = parameters.get("lossless_streaming", False)
                
                # Apply the strict validator's result to the display status
                if "BLOCKED" in val_status:
                    status_str = "🚫 Blocked by Qobuz"
                elif "INVALID" in val_status:
                    status_str = "❌ Invalid Token"
                elif "EXPIRED" in val_status:
                    status_str = "⚠️ Expired"
                elif is_streamable:
                    if hires:
                        status_str = "✅ Active (Hi-Res)"
                    elif lossless:
                        status_str = "✅ Active (Lossless)"
                    else:
                        status_str = "✅ Active (Standard)"
                else:
                    status_str = "⚪ Free Tier / Inactive"

                source = str(parameters.get("source", "")).lower()
                household_size = subscription.get("household_size_max") if isinstance(subscription, dict) else None
                
                if source == "household":
                    account_type = "👨‍👩‍👧‍👦 Family Member"
                elif household_size and household_size > 1:
                    account_type = "👑 Family Owner"
                else:
                    account_type = "👤 Individual"

                text = (
                    f"✅ <b>Authentication Successful!</b>\n\n"
                    f"• <b>User:</b> <code>{display_name}</code>\n"
                    f"• <b>Country:</b> {country} {flag}\n"
                    f"• <b>Created:</b> <code>{creation_date}</code>\n"
                    f"• <b>Plan:</b> <code>{plan_name}</code>\n"
                    f"• <b>Role:</b> {account_type}\n"
                    f"• <b>Status:</b> <b>{status_str}</b>\n"
                    f"• <b>Start Date:</b> <code>{start_date}</code>\n"
                    f"• <b>Expiry Date:</b> <code>{exp_date}</code>\n\n"
                    f"<b>Token:</b>\n"
                    f"<blockquote><code>{token}</code></blockquote>"
                )
                await status_msg.edit_text(text, parse_mode=ParseMode.HTML)
            else:
                err = data.get("message") or data.get("error_code") or "Invalid credentials."
                await status_msg.edit_text(f"❌ <b>Login Failed:</b> <code>{err}</code>", parse_mode=ParseMode.HTML)
    except Exception as e:
        await status_msg.edit_text(f"❌ <b>Error:</b> <code>{e}</code>", parse_mode=ParseMode.HTML)

@app.on_message(filters.private & admin_filter & filters.text)
async def dm_add_tokens_handler(client: Client, message: Message):
    global LAST_CHECK_TIMESTAMP
    token_pattern = re.compile(r"[A-Za-z0-9_-]{70,}")
    found_tokens = token_pattern.findall(message.text)

    if not found_tokens:
        return

    status_msg = await message.reply_text(f"🔍 Found {len(found_tokens)} token(s). Validating...")

    async with CHECK_LOCK:
        LAST_CHECK_TIMESTAMP = time.time()
        try:
            res = await update_token_post(client, purge_dead=False, incoming_tokens=found_tokens)
            await status_msg.edit_text(
                f"✅ Done!\nPost updated & regional limits applied.\nOverflow tokens (if any) saved to standby queue.\n\n"
                f"🕒 Updated at: <b>{res.get('timestamp')}</b>",
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            await status_msg.edit_text(f"❌ Error updating: {e}")


# ---------------- Channel Button Callback Handler ----------------

@app.on_callback_query()
async def callback_handler(client: Client, callback: CallbackQuery):
    global LAST_CHECK_TIMESTAMP

    if callback.data and callback.data.startswith("region_"):
        cc = callback.data.split("_", 1)[1]
        flag = country_code_to_flag(cc)
        await callback.answer(f"📍 Region: {cc} {flag}", show_alert=False)
        return

    if ADMIN_USER_ID and callback.from_user.id != ADMIN_USER_ID:
        if callback.data == "purge_dead_tokens":
            msg = "⛔ Access denied: Only bot admin can purge tokens."
        elif callback.data and callback.data.startswith("cfg_"):
            msg = "⛔ Access denied: Only bot admin can change settings."
        else:
            msg = "⛔ Access denied: Only bot admin can trigger re-checks."
        await callback.answer(msg, show_alert=True)
        return

    if callback.data and callback.data.startswith("cfg_"):
        cfg = get_settings()
        action = callback.data[4:]

        if action == "noop":
            await callback.answer()
            return

        if action == "close":
            await callback.message.delete()
            await callback.answer("Settings closed.")
            return

        if action == "apply":
            if CHECK_LOCK.locked():
                await callback.answer("⏳ A check is currently running. Please wait...", show_alert=True)
                return
            await callback.answer("🔄 Updating channel post with new settings...", show_alert=False)
            async with CHECK_LOCK:
                LAST_CHECK_TIMESTAMP = time.time()
                try:
                    res = await update_token_post(client, purge_dead=False)
                    text, keyboard = build_settings_view()
                    await callback.message.edit_text(
                        f"{text}\n\n✅ <i>Post updated at {res.get('timestamp')}</i>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
                except Exception as e:
                    await callback.message.reply_text(f"❌ Failed to apply settings: {e}")
            return

        if action.startswith("layout_"):
            layout_key = action[len("layout_"):]
            if layout_key in LAYOUT_LABELS:
                cfg["token_layout"] = layout_key
        elif action == "limit_inc":
            vault["limit"] = int(vault.get("limit", DEFAULT_LIMIT)) + 1
        elif action == "limit_dec":
            vault["limit"] = max(1, int(vault.get("limit", DEFAULT_LIMIT)) - 1)
        elif action.startswith("toggle_"):
            toggle_key = action[len("toggle_"):]
            if toggle_key in DEFAULT_SETTINGS and isinstance(DEFAULT_SETTINGS[toggle_key], bool):
                cfg[toggle_key] = not bool(cfg.get(toggle_key, DEFAULT_SETTINGS[toggle_key]))

        save_vault(vault)
        text, keyboard = build_settings_view()
        try:
            await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except Exception:
            pass
        await callback.answer("✅ Setting updated!")
        return

    chat = callback.message.chat if callback.message else None
    if not chat or chat.username != CHANNEL_USERNAME or callback.message.id != MESSAGE_ID:
        await callback.answer("Unauthorized action.", show_alert=True)
        return

    if callback.data in ("recheck_tokens", "purge_dead_tokens"):
        current_time = time.time()
        time_diff = current_time - LAST_CHECK_TIMESTAMP

        if time_diff < RATE_LIMIT_SECONDS:
            remaining = int(RATE_LIMIT_SECONDS - time_diff)
            await callback.answer(f"⏳ Please wait {remaining}s before checking again.", show_alert=True)
            return

        if CHECK_LOCK.locked():
            await callback.answer("⏳ A check is currently running. Please wait...", show_alert=True)
            return

        purge = callback.data == "purge_dead_tokens"
        action_msg = "🧹 Purging dead tokens & updating..." if purge else "🔄 Checking tokens now..."

        async with CHECK_LOCK:
            LAST_CHECK_TIMESTAMP = time.time()
            await callback.answer(action_msg, show_alert=False)
            try:
                await update_token_post(client, purge_dead=purge)
            except Exception as e:
                print(f"[-] Callback update failed: {e}")


# ---------------- Hourly Background Scheduler ----------------

async def scheduler_loop(client: Client):
    global LAST_CHECK_TIMESTAMP
    while True:
        current_ts = time.time()
        elapsed = current_ts - LAST_CHECK_TIMESTAMP
        if elapsed >= CHECK_INTERVAL_SECONDS:
            print("[*] 1-Hour interval elapsed. Triggering automatic background token check...")
            async with CHECK_LOCK:
                LAST_CHECK_TIMESTAMP = time.time()
                try:
                    auto_purge = bool(get_settings().get("auto_purge", False))
                    await update_token_post(client, purge_dead=auto_purge)
                except Exception as e:
                    print(f"[-] Scheduled auto-check failed: {e}")

        await asyncio.sleep(60)


# ---------------- Dummy Web Server for Render ----------------

async def handle_ping(request):
    return web.Response(text="Qobuz Token Bot is running OK!")


async def start_web_server():
    server = web.Application()
    server.router.add_get("/", handle_ping)
    server.router.add_get("/health", handle_ping)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[+] Web server listening on port {PORT}")


# ---------------- Main Entry Point ----------------

async def main():
    global LAST_CHECK_TIMESTAMP

    await start_web_server()
    await app.start()
    
    # Register Commands with Telegram UI
    try:
        await app.set_bot_commands([
            BotCommand("gen", "Generate token (email & password)"),
            BotCommand("start", "Admin: Show admin console"),
            BotCommand("recheck", "Admin: Force refresh channel post"),
            BotCommand("purge", "Admin: Remove expired tokens"),
            BotCommand("deleteall", "Admin: Remove all tokens from post"),
            BotCommand("limit", "Admin: Set max tokens per region"),
            BotCommand("queue", "Admin: View standby tokens"),
            BotCommand("settings", "Admin: Configure bot & layout settings"),
        ])
        print("[+] Bot commands menu updated in Telegram UI!")
    except Exception as e:
        print(f"[-] Failed to set bot commands: {e}")

    print("[+] Bot started. Executing initial token check...")

    try:
        async with CHECK_LOCK:
            LAST_CHECK_TIMESTAMP = time.time()
            await update_token_post(app, purge_dead=False)
    except RPCError as e:
        print(f"[-] Telegram RPC Error: {e.MESSAGE or e}")
    except Exception as e:
        print(f"[-] Initial check error: {e}")

    asyncio.create_task(scheduler_loop(app))
    print("[+] Scheduler, Lifespan Monitor & DM Listeners active. Bot is ready!")
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
