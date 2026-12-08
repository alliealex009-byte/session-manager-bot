"""
Session Manager Bot — Session Vault (@thebotcore)
-------------------------------------------------
Features:
  - Telethon, Pyrogram, Kurigram, Fernet (gAAAAAB...), .session, .json, .zip, DC:HEX
  - Colored inline buttons (KeyboardButtonStyle) + HTML blockquote UI
  - Persistent MongoDB storage (users, encrypted packs, proxy settings)
  - Owner Panel (/owner): Stats, Broadcast, Login-Only Proxy, Load from DB, Error Logs
  - Force Join (@thebotcore), Cancel button on every prompt, Timeout-safe Spam Scan
Run: python3 bot.py
"""

import asyncio
from collections import deque
import html
import io
import os
import re
import tempfile
import time
import zipfile
from typing import Dict, List, Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import qrcode
from telethon import Button, TelegramClient, events
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    PasswordHashInvalidError,
    PeerFloodError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
    SessionRevokedError,
    UserDeactivatedBanError,
    UsernameInvalidError,
    UsernameOccupiedError,
    UserNotParticipantError,
    UserRestrictedError,
)
from telethon.sessions import StringSession
from telethon.tl import functions, types

try:
    from pyrogram import Client as KurigramClient
    from pyrogram.errors import SessionPasswordNeeded as Pyro2FANeeded
    HAS_KURIGRAM = True
except ImportError:
    HAS_KURIGRAM = False

try:
    import python_socks
except ImportError:
    python_socks = None

from db import BotStorage
from session_core import (
    DC_INFO,
    AccountSession,
    SessionPack,
    decrypt_fernet_if_needed,
    estimate_account_age,
    load_sessions_from_mongo,
    load_zip_sessions,
    parse_json_descriptor,
    parse_proxy_string,
    parse_session_string,
    parse_sqlite_session,
)

# ============================================================================
# CONFIGURATION (.env)
# ============================================================================
API_ID = int(os.getenv("API_ID", "123456"))
API_HASH = os.getenv("API_HASH", "your_api_hash")
BOT_TOKEN = os.getenv("BOT_TOKEN", "your_bot_token")

FORCE_JOIN_CHANNEL = os.getenv("FORCE_JOIN_CHANNEL", "thebotcore").strip().lstrip("@")
CHANNEL_URL = f"https://t.me/{FORCE_JOIN_CHANNEL}" if FORCE_JOIN_CHANNEL else "https://t.me/thebotcore"

FERNET_KEY = os.getenv("FERNET_KEY", "").strip()

OWNER_ID = int(os.getenv("OWNER_ID", "0"))
MONGO_URI = os.getenv("MONGO_URI", "").strip()
BOT_MONGO_DB = os.getenv("BOT_MONGO_DB", "session_manager_bot").strip()
MONGO_DB = os.getenv("MONGO_DB", "telegram_tagall_bot").strip()
MONGO_COLLECTION = os.getenv("MONGO_COLLECTION", "").strip()

ENGINE_VERSION = "v3.2-Vault"
START_TIME = time.time()

storage = BotStorage(mongo_uri=MONGO_URI, db_name=BOT_MONGO_DB, fernet_key=FERNET_KEY)
user_states: Dict[int, dict] = {}
error_log: deque = deque(maxlen=15)
_seen_messages: deque = deque(maxlen=200)


def log_error(context: str, err: Exception) -> None:
    ts = time.strftime("%H:%M:%S")
    entry = f"[{ts}] {context}: {type(err).__name__}: {err}"
    error_log.append(entry)
    print(entry)


def is_owner(uid: int) -> bool:
    return bool(OWNER_ID and uid == OWNER_ID)


# ============================================================================
# LOGIN-ONLY PROXY HELPERS (Used ONLY when logging in new devices!)
# ============================================================================
def get_login_proxy_config() -> Optional[dict]:
    cfg = storage.get_setting("login_proxy")
    if isinstance(cfg, dict) and cfg.get("enabled") and cfg.get("host") and cfg.get("port"):
        return cfg
    return None


def get_telethon_login_proxy():
    """Returns a python-socks proxy dict for Telethon login only (None if disabled)."""
    cfg = get_login_proxy_config()
    if not cfg:
        return None
    scheme = cfg.get("scheme", "socks5")
    proxy_type = scheme
    if python_socks:
        mapping = {
            "socks5": python_socks.ProxyType.SOCKS5,
            "socks4": python_socks.ProxyType.SOCKS4,
            "http": python_socks.ProxyType.HTTP,
        }
        proxy_type = mapping.get(scheme, python_socks.ProxyType.SOCKS5)
    d = {
        "proxy_type": proxy_type,
        "addr": cfg["host"],
        "port": int(cfg["port"]),
        "rdns": True,
    }
    if cfg.get("username"):
        d["username"] = cfg["username"]
    if cfg.get("password"):
        d["password"] = cfg["password"]
    return d


def get_kurigram_login_proxy():
    """Returns a Pyrogram/Kurigram proxy dict for login only (None if disabled)."""
    cfg = get_login_proxy_config()
    if not cfg:
        return None
    d = {
        "scheme": cfg.get("scheme", "socks5"),
        "hostname": cfg["host"],
        "port": int(cfg["port"]),
    }
    if cfg.get("username"):
        d["username"] = cfg["username"]
    if cfg.get("password"):
        d["password"] = cfg["password"]
    return d


# ============================================================================
# COLORED BUTTON BUILDER (Telethon 1.44+ / Telegram Layer 225 KeyboardButtonStyle)
# ============================================================================
HAS_BUTTON_STYLE = hasattr(types, "KeyboardButtonStyle")


def _make_style(color: Optional[str]):
    if not color or not HAS_BUTTON_STYLE:
        return None
    if color == "primary":
        return types.KeyboardButtonStyle(bg_primary=True)
    if color == "success":
        return types.KeyboardButtonStyle(bg_success=True)
    if color == "danger":
        return types.KeyboardButtonStyle(bg_danger=True)
    return None


def _apply_style(btn, color: Optional[str]):
    style = _make_style(color)
    if style is not None:
        try:
            target = getattr(btn, "button", btn)
            if hasattr(target, "style"):
                target.style = style
        except Exception:
            pass
    return btn


def cb_btn(text: str, data: bytes, color: Optional[str] = None):
    return _apply_style(Button.inline(text, data), color)


def url_btn(text: str, url: str, color: Optional[str] = None):
    return _apply_style(Button.url(text, url), color)


def markup(rows: list):
    return [row for row in rows if row]


def cancel_buttons(back_data: bytes = b"cancel_action"):
    return markup([[cb_btn("❌ Cancel", back_data, "danger")]])


def get_uptime() -> str:
    sec = int(time.time() - START_TIME)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


# ============================================================================
# FORCE JOIN CHECK
# ============================================================================
async def is_user_joined(uid: int) -> bool:
    if not FORCE_JOIN_CHANNEL or is_owner(uid):
        return True
    try:
        await bot(functions.channels.GetParticipantRequest(FORCE_JOIN_CHANNEL, uid))
        return True
    except UserNotParticipantError:
        return False
    except (ChatAdminRequiredError, ChannelPrivateError):
        print(f"[ForceJoin] Warning: Add bot as admin in @{FORCE_JOIN_CHANNEL} for reliable checks.")
        return True
    except Exception as e:
        log_error("ForceJoin", e)
        return True


def force_join_text() -> str:
    return (
        "✦ <b>THEBOTCORE · ACCESS GATE</b>\n\n"
        f"<blockquote>Join <b>@{html.escape(FORCE_JOIN_CHANNEL)}</b> to unlock the Session Vault, "
        "OTP fetcher, 2FA controls, and multi-format converter.</blockquote>\n\n"
        "Tap <b>Join Channel</b> below, then hit <b>Verify Access</b>."
    )


def force_join_buttons():
    return markup(
        [
            [url_btn(f"🚀 Join @{FORCE_JOIN_CHANNEL}", CHANNEL_URL, "primary")],
            [cb_btn("✅ Verify Access", b"check_join", "success")],
        ]
    )


# ============================================================================
# WORKER CLIENT HELPER (Direct connection, strict timeout — never hangs!)
# ============================================================================
async def run_on_account(acc: AccountSession, callback, timeout_sec: float = 18.0):
    """
    Runs an action on an existing session using DIRECT connection (saves login proxy bandwidth)
    with a hard timeout so frozen/dead/slow accounts never hang the bot.
    """
    client = TelegramClient(
        StringSession(acc.to_telethon_string()),
        API_ID,
        API_HASH,
        device_model="Session Vault",
        system_version="3.2",
        connection_retries=2,
        retry_delay=1,
        timeout=10,
    )
    try:
        async def _exec():
            await client.connect()
            if not await client.is_user_authorized():
                return False, "Expired / Unauthorized"
            if not acc.full_name or acc.user_id == 0:
                me = await client.get_me()
                if me:
                    acc.user_id = me.id
                    acc.is_bot = bool(me.bot)
                    acc.phone = str(me.phone or "")
                    acc.username = str(me.username or "")
                    acc.full_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
            return True, await callback(client)

        return await asyncio.wait_for(_exec(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        return False, "Timed out (Frozen / Network slow)"
    except (AuthKeyUnregisteredError, SessionRevokedError, AuthKeyDuplicatedError):
        return False, "Revoked / Invalidated"
    except UserDeactivatedBanError:
        return False, "Deactivated / Banned"
    except UserRestrictedError:
        return False, "Frozen / Restricted by Telegram"
    except PeerFloodError:
        return False, "Spam-Limited (PeerFlood)"
    except Exception as e:
        log_error(f"Account({acc.display_name})", e)
        return False, f"{type(e).__name__}: {str(e)[:90]}"
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=4)
        except Exception:
            pass


# ============================================================================
# KEYBOARDS (COLORED & STYLED)
# ============================================================================
def home_buttons(uid: int = 0):
    rows = [
        [
            cb_btn("➕ Create Telethon", b"new_telethon", "success"),
            cb_btn("➕ Create Pyro / Kuri", b"new_kurigram", "success"),
        ],
        [
            cb_btn("📷 Login via QR", b"login_qr", "primary"),
            cb_btn("🔑 Input String / Hex", b"input_string", "primary"),
        ],
        [
            cb_btn("📦 My Packs", b"my_packs", "primary"),
            url_btn("📢 Channel", CHANNEL_URL),
        ],
    ]
    if is_owner(uid):
        rows.append([cb_btn("👑 Owner Panel", b"owner_panel", "danger")])
    return markup(rows)


def owner_panel_buttons():
    proxy_cfg = get_login_proxy_config()
    proxy_label = "🌐 Login Proxy: ON" if proxy_cfg else "🌐 Login Proxy: OFF"
    rows = [
        [
            cb_btn("📊 Bot Stats", b"own_stats", "primary"),
            cb_btn("📢 Broadcast", b"own_broadcast", "success"),
        ],
        [
            cb_btn(proxy_label, b"own_proxy", "primary"),
            cb_btn("⚠️ Error Logs", b"own_errors", "danger"),
        ],
    ]
    if MONGO_URI:
        rows.append([cb_btn(f"🗄 Load DB ({MONGO_DB})", b"load_mongo", "success")])
    rows.append([cb_btn("🏠 Home", b"home")])
    return markup(rows)


def pack_buttons(pid: int):
    return markup(
        [
            [
                cb_btn("✅ Verify", f"p:{pid}:verify".encode(), "success"),
                cb_btn("🚫 Spam Scan", f"p:{pid}:spam".encode(), "danger"),
            ],
            [
                cb_btn("🌟 Check All", f"p:{pid}:checkall".encode(), "success"),
                cb_btn("🔑 Fetch OTP", f"p:{pid}:otp".encode(), "success"),
            ],
            [
                cb_btn("🔐 TwoFA", f"p:{pid}:2fa".encode(), "primary"),
                cb_btn("📱 Devices", f"p:{pid}:devices".encode(), "primary"),
            ],
            [
                cb_btn("📅 Check Age", f"p:{pid}:age".encode()),
                cb_btn("🌐 DC Info", f"p:{pid}:dc".encode()),
            ],
            [
                cb_btn("👁 Mark Read", f"p:{pid}:markread".encode()),
                cb_btn("🧹 Clean Dead", f"p:{pid}:clean".encode(), "danger"),
            ],
            [
                cb_btn("🏷 Set Name", f"p:{pid}:setname".encode()),
                cb_btn("📝 Set Bio", f"p:{pid}:setbio".encode()),
            ],
            [
                cb_btn("👤 Username", f"p:{pid}:setuser".encode()),
                cb_btn("🖼 Change Pic", f"p:{pid}:setpic".encode()),
            ],
            [
                cb_btn("🗑 Delete Pics", f"p:{pid}:delpics".encode(), "danger"),
                cb_btn("✏️ Rename Pack", f"p:{pid}:rename".encode()),
            ],
            [
                cb_btn("✂️ Split", f"p:{pid}:split".encode()),
                cb_btn("🔗 Combine", f"p:{pid}:combine".encode()),
            ],
            [
                cb_btn("🔄 Convert Format", f"p:{pid}:convert".encode(), "primary"),
                cb_btn("📊 Pack Info", f"p:{pid}:info".encode()),
            ],
            [
                cb_btn("📥 Download (.zip)", f"p:{pid}:download".encode(), "primary"),
                cb_btn("📋 Export Strings", f"p:{pid}:export".encode(), "primary"),
            ],
            [
                cb_btn("🗑 Delete Pack", f"p:{pid}:delete".encode(), "danger"),
                cb_btn("🏠 Home", b"home"),
            ],
        ]
    )


def back_to_pack(pid: int):
    return markup([[cb_btn("⬅️ Back to Pack", f"p:{pid}:open".encode(), "primary")]])


def home_text(uid: int = 0, first_name: str = "") -> str:
    name = html.escape(first_name) if first_name else "there"
    kuri_status = "Kurigram + Telethon" if HAS_KURIGRAM else "Telethon"
    db_status = "MongoDB" if storage.enabled else "RAM"
    saved_packs = len(storage.list_packs(uid)) if uid else 0
    return (
        f"✦ <b>Hey {name}, welcome to Session Vault</b>\n"
        f"<i>Powered by @thebotcore</i>\n\n"
        "<blockquote>"
        "Drop any <b>Telethon</b>, <b>Pyrogram</b>, <b>Kurigram</b>, or <b>Fernet</b> session "
        "(string, <code>.session</code>, <code>.json</code>, <code>.zip</code>, or <code>dc:hex</code>) "
        "right here to fetch OTPs, manage 2FA, inspect devices, edit profiles, and convert formats."
        "</blockquote>\n\n"
        "<blockquote>"
        "🔒 <b>End-to-End Encrypted:</b> All saved sessions are encrypted with Fernet before storage, "
        "and raw session strings or 2FA passwords you paste are auto-deleted."
        "</blockquote>\n\n"
        "<blockquote>"
        f"<b>Status:</b> <code>Online · {get_uptime()}</code>\n"
        f"<b>Engines:</b> <code>{kuri_status}</code>  |  <b>DB:</b> <code>{db_status}</code>\n"
        f"<b>Your Packs:</b> <code>{saved_packs}</code>  |  <b>Ver:</b> <code>{ENGINE_VERSION}</code>"
        "</blockquote>"
    )


def pack_text(pack: SessionPack) -> str:
    return (
        f"◈ <b>{html.escape(pack.name)}</b>\n\n"
        "<blockquote>"
        f"<b>Pack ID:</b> <code>#{pack.pack_id}</code>  |  "
        f"<b>Format:</b> <code>{html.escape(pack.format_summary)}</code>\n"
        f"<b>Accounts Loaded:</b> <code>{len(pack.accounts)}</code>"
        "</blockquote>\n\n"
        "Choose a tool below:"
    )


def owner_panel_text() -> str:
    u_cnt, p_cnt, a_cnt = storage.get_stats()
    proxy_cfg = get_login_proxy_config()
    proxy_str = f"{proxy_cfg['scheme']}://{proxy_cfg['host']}:{proxy_cfg['port']}" if proxy_cfg else "Disabled (Direct)"
    return (
        "👑 <b>OWNER CONTROL PANEL</b>\n\n"
        "<blockquote>"
        f"<b>Users:</b> <code>{u_cnt}</code>  |  <b>Packs:</b> <code>{p_cnt}</code>  |  <b>Accounts:</b> <code>{a_cnt}</code>\n"
        f"<b>Storage:</b> <code>{'MongoDB' if storage.enabled else 'RAM'}</code>  |  <b>Errors:</b> <code>{len(error_log)}</code>\n"
        f"<b>Login-Only Proxy:</b> <code>{html.escape(proxy_str)}</code>\n"
        f"<b>Force Join:</b> <code>@{html.escape(FORCE_JOIN_CHANNEL or 'OFF')}</code>"
        "</blockquote>\n\n"
        "Select an admin action below:"
    )


# ============================================================================
# BOT CLIENT (In-Memory StringSession prevents SQLite "database is locked"!)
# ============================================================================
bot = TelegramClient(StringSession(), API_ID, API_HASH)


@bot.on(events.NewMessage(incoming=True, pattern=r"^/start$", func=lambda e: e.is_private))
async def cmd_start(event):
    uid = event.sender_id
    sender = await event.get_sender()
    storage.touch_user(uid, getattr(sender, "username", ""), getattr(sender, "first_name", ""))
    await _cleanup_login_client(uid)
    user_states.pop(uid, None)
    if not await is_user_joined(uid):
        await event.reply(force_join_text(), buttons=force_join_buttons(), parse_mode="html")
        return
    await event.reply(home_text(uid, getattr(sender, "first_name", "")), buttons=home_buttons(uid), parse_mode="html")


@bot.on(events.NewMessage(incoming=True, pattern=r"^/(owner|admin)$", func=lambda e: e.is_private))
async def cmd_owner(event):
    if not is_owner(event.sender_id):
        return
    await event.reply(owner_panel_text(), buttons=owner_panel_buttons(), parse_mode="html")


@bot.on(events.NewMessage(incoming=True, pattern=r"^/stats$", func=lambda e: e.is_private))
async def cmd_stats(event):
    if not is_owner(event.sender_id):
        return
    u_cnt, p_cnt, a_cnt = storage.get_stats()
    db_mode = f"MongoDB (`{BOT_MONGO_DB}`)" if storage.enabled else "In-Memory"
    await event.reply(
        "📊 **Bot Statistics**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"╭ 👥 Users: `{u_cnt}`\n"
        f"├ 📦 Saved Packs: `{p_cnt}`\n"
        f"├ 📱 Total Accounts: `{a_cnt}`\n"
        f"├ 🗄 Storage: {db_mode}\n"
        f"╰ ⏱ Uptime: `{get_uptime()}`"
    )


@bot.on(events.NewMessage(incoming=True, pattern=r"^/cancel$", func=lambda e: e.is_private))
async def cmd_cancel(event):
    uid = event.sender_id
    await _cleanup_login_client(uid)
    user_states.pop(uid, None)
    await event.reply("❌ Cancelled.", buttons=home_buttons(uid))


async def _cleanup_login_client(uid: int):
    st = user_states.get(uid)
    if st and "client" in st:
        try:
            await st["client"].disconnect()
        except Exception:
            pass


def _parse_bulk_lines(raw: str):
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    parsed_list = []
    seen_keys = set()
    fernet_err = None
    for idx, ln in enumerate(lines, 1):
        if ln.startswith("gAAAAAB"):
            _, err = decrypt_fernet_if_needed(ln, FERNET_KEY)
            if err:
                fernet_err = err
                continue
        acc = parse_session_string(ln, label=f"acc_{idx}", fernet_key=FERNET_KEY)
        if acc and acc.auth_key not in seen_keys:
            seen_keys.add(acc.auth_key)
            parsed_list.append(acc)
    return parsed_list, fernet_err


@bot.on(events.NewMessage(incoming=True, func=lambda e: e.is_private and not e.out and not (e.text or "").startswith("/")))
async def handle_dm(event):
    if event.out:
        return
    msg_key = (event.chat_id, event.id)
    if msg_key in _seen_messages:
        return
    _seen_messages.append(msg_key)

    sender = await event.get_sender()
    if sender and getattr(sender, "bot", False):
        return
    uid = event.sender_id
    storage.touch_user(uid, getattr(sender, "username", ""), getattr(sender, "first_name", ""))

    if not await is_user_joined(uid):
        await event.reply(force_join_text(), buttons=force_join_buttons(), parse_mode="html")
        return

    if uid in user_states:
        await handle_state(event, user_states[uid])
        return

    if event.document:
        fname = (event.file.name or "").lower()
        if fname.endswith((".session", ".json", ".zip")):
            msg = await event.reply("⏳ Loading session file...")
            with tempfile.TemporaryDirectory() as td:
                path = await event.download_media(file=os.path.join(td, fname))
                accounts: List[AccountSession] = []
                if fname.endswith(".session"):
                    acc = parse_sqlite_session(path)
                    if acc:
                        accounts.append(acc)
                elif fname.endswith(".json"):
                    acc = parse_json_descriptor(path, fernet_key=FERNET_KEY)
                    if acc:
                        accounts.append(acc)
                elif fname.endswith(".zip"):
                    try:
                        accounts = load_zip_sessions(path, fernet_key=FERNET_KEY)
                    except zipfile.BadZipFile:
                        await msg.edit("❌ Invalid `.zip` archive.")
                        return

            if not accounts:
                await msg.edit("❌ No valid Telethon, Pyrogram, or Kurigram sessions found in that file.")
                return

            pack = storage.create_pack(uid, os.path.splitext(event.file.name)[0], accounts)
            await msg.edit(pack_text(pack), buttons=pack_buttons(pack.pack_id), parse_mode="html")
            return

    raw = (event.raw_text or "").strip()
    parsed_list, fernet_err = _parse_bulk_lines(raw)

    if parsed_list:
        try:
            await event.delete()
        except Exception:
            pass
        pack = storage.create_pack(uid, f"String Pack ({len(parsed_list)})", parsed_list)
        await bot.send_message(event.chat_id, pack_text(pack), buttons=pack_buttons(pack.pack_id), parse_mode="html")
        return

    if fernet_err:
        await event.reply(f"⚠️ {fernet_err}")
        return

    await event.reply(
        "Send a valid **Telethon**, **Pyrogram**, **Kurigram**, or **Fernet (`gAAAAAB...`)** session string, `.session`, `.json`, or `.zip` file.\n"
        "Or tap `/start` for the main menu."
    )


# ============================================================================
# INTERACTIVE MULTI-STEP HANDLER
# ============================================================================
async def handle_state(event, st: dict):
    uid = event.sender_id
    action = st.get("action")
    text = (event.raw_text or "").strip()

    # ---- Owner: Broadcast ----
    if action == "own_broadcast" and is_owner(uid):
        user_states.pop(uid, None)
        uids = storage.get_all_user_ids()
        status = await event.reply(f"📢 Broadcasting to `{len(uids)}` user(s)...")
        sent = 0
        failed = 0
        for target_uid in uids:
            try:
                await bot.send_message(target_uid, event.message)
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
        await status.edit(
            f"📢 **Broadcast Complete**\n• Sent: `{sent}`\n• Failed: `{failed}`",
            buttons=markup([[cb_btn("👑 Owner Panel", b"owner_panel", "primary")]]),
        )
        return

    # ---- Owner: Add Login-Only Proxy ----
    if action == "own_set_proxy" and is_owner(uid):
        user_states.pop(uid, None)
        parsed = parse_proxy_string(text)
        if not parsed:
            await event.reply(
                "❌ Invalid proxy format.\nUse `socks5://user:pass@host:port`, `http://host:port`, or `host:port:user:pass`.",
                buttons=markup([[cb_btn("👑 Owner Panel", b"owner_panel", "primary")]]),
            )
            return
        parsed["enabled"] = True
        storage.set_setting("login_proxy", parsed)
        try:
            await event.delete()
        except Exception:
            pass
        await bot.send_message(
            event.chat_id,
            f"✅ **Login-Only Proxy Saved & Enabled**\n`{parsed['scheme']}://{parsed['host']}:{parsed['port']}`\n\n"
            "_This proxy is used ONLY when logging in new sessions (Create Telethon / Pyro / QR) to protect login IPs without using proxy bandwidth for normal checks._",
            buttons=markup([[cb_btn("👑 Owner Panel", b"owner_panel", "primary")]]),
        )
        return

    if action == "await_string":
        user_states.pop(uid, None)
        accounts, fernet_err = _parse_bulk_lines(text)
        if not accounts:
            await event.reply(fernet_err or "❌ Invalid session string or hex key.", buttons=home_buttons(uid))
            return
        try:
            await event.delete()
        except Exception:
            pass
        pack = storage.create_pack(uid, f"String Pack ({len(accounts)})", accounts)
        await bot.send_message(event.chat_id, pack_text(pack), buttons=pack_buttons(pack.pack_id), parse_mode="html")
        return

    # ---- Create Telethon Session (Uses Login-Only Proxy if enabled) ----
    if action == "create_telethon_phone":
        proxy = get_telethon_login_proxy()
        client = TelegramClient(StringSession(), API_ID, API_HASH, proxy=proxy, connection_retries=2, timeout=15)
        try:
            await asyncio.wait_for(client.connect(), timeout=15)
            sent = await client.send_code_request(text)
            st.update(action="create_telethon_code", client=client, phone=text, phone_code_hash=sent.phone_code_hash)
            await event.reply(
                "📩 **OTP sent!**\nReply with the 5-digit code (with or without spaces, e.g. `12345` or `1 2 3 4 5`):",
                buttons=cancel_buttons(),
            )
        except Exception as e:
            log_error("CreateTelethon", e)
            await client.disconnect()
            user_states.pop(uid, None)
            await event.reply(f"❌ Failed to send code: `{e}`", buttons=home_buttons(uid))
        return

    if action == "create_telethon_code":
        code = re.sub(r"\D", "", text)
        if not code:
            await event.reply("❌ Please send digits only (with or without spaces, e.g. `1 2 3 4 5`):", buttons=cancel_buttons())
            return
        client: TelegramClient = st["client"]
        try:
            await client.sign_in(st["phone"], code, phone_code_hash=st["phone_code_hash"])
            s_str = client.session.save()
            await client.disconnect()
            user_states.pop(uid, None)
            acc = parse_session_string(s_str, label=st["phone"])
            pack = storage.create_pack(uid, f"Telethon ({st['phone']})", [acc])
            await event.reply(
                f"✅ <b>Telethon session created!</b>\n\n<code>{s_str}</code>\n\n" + pack_text(pack),
                buttons=pack_buttons(pack.pack_id),
                parse_mode="html",
            )
        except SessionPasswordNeededError:
            st["action"] = "create_telethon_2fa"
            await event.reply("🔐 2FA is enabled. Send your 2FA password (auto-deleted):", buttons=cancel_buttons())
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as e:
            await event.reply(f"❌ Code error: `{e}`. Try again:", buttons=cancel_buttons())
        except Exception as e:
            log_error("TelethonSignIn", e)
            await client.disconnect()
            user_states.pop(uid, None)
            await event.reply(f"❌ Login failed: `{e}`", buttons=home_buttons(uid))
        return

    if action == "create_telethon_2fa":
        try:
            await event.delete()
        except Exception:
            pass
        client: TelegramClient = st["client"]
        try:
            await client.sign_in(password=text)
            s_str = client.session.save()
            await client.disconnect()
            user_states.pop(uid, None)
            acc = parse_session_string(s_str, label=st["phone"])
            pack = storage.create_pack(uid, f"Telethon ({st['phone']})", [acc])
            await bot.send_message(
                event.chat_id,
                f"✅ <b>Telethon session created!</b>\n\n<code>{s_str}</code>\n\n" + pack_text(pack),
                buttons=pack_buttons(pack.pack_id),
                parse_mode="html",
            )
        except Exception as e:
            await bot.send_message(event.chat_id, f"❌ 2FA error: `{e}`. Try again:", buttons=cancel_buttons())
        return

    # ---- Create Kurigram / Pyrogram Session (Uses Login-Only Proxy if enabled) ----
    if action == "create_kurigram_phone":
        if not HAS_KURIGRAM:
            st["action"] = "create_telethon_phone"
            await handle_state(event, st)
            return
        kproxy = get_kurigram_login_proxy()
        kclient = KurigramClient(
            f"tmp_kuri_{uid}_{int(time.time())}",
            api_id=API_ID,
            api_hash=API_HASH,
            in_memory=True,
            proxy=kproxy,
        )
        try:
            await asyncio.wait_for(kclient.connect(), timeout=15)
            sent = await kclient.send_code(text)
            st.update(action="create_kurigram_code", client=kclient, phone=text, phone_code_hash=sent.phone_code_hash)
            await event.reply(
                "📩 **OTP sent via Kurigram!**\nReply with the 5-digit code (with or without spaces, e.g. `12345` or `1 2 3 4 5`):",
                buttons=cancel_buttons(),
            )
        except Exception as e:
            log_error("CreateKurigram", e)
            await kclient.disconnect()
            user_states.pop(uid, None)
            await event.reply(f"❌ Failed to send code: `{e}`", buttons=home_buttons(uid))
        return

    if action == "create_kurigram_code":
        code = re.sub(r"\D", "", text)
        if not code:
            await event.reply("❌ Please send digits only (with or without spaces):", buttons=cancel_buttons())
            return
        kclient = st["client"]
        try:
            await kclient.sign_in(st["phone"], st["phone_code_hash"], code)
            s_str = await kclient.export_session_string()
            await kclient.disconnect()
            user_states.pop(uid, None)
            acc = parse_session_string(s_str, label=st["phone"])
            pack = storage.create_pack(uid, f"Kurigram/Pyrogram ({st['phone']})", [acc])
            await event.reply(
                f"✅ <b>Pyrogram / Kurigram session created!</b>\n\n<code>{s_str}</code>\n\n" + pack_text(pack),
                buttons=pack_buttons(pack.pack_id),
                parse_mode="html",
            )
        except Pyro2FANeeded:
            st["action"] = "create_kurigram_2fa"
            await event.reply("🔐 2FA is enabled. Send your 2FA password (auto-deleted):", buttons=cancel_buttons())
        except Exception as e:
            await event.reply(f"❌ Code error: `{e}`. Try again:", buttons=cancel_buttons())
        return

    if action == "create_kurigram_2fa":
        try:
            await event.delete()
        except Exception:
            pass
        kclient = st["client"]
        try:
            await kclient.check_password(text)
            s_str = await kclient.export_session_string()
            await kclient.disconnect()
            user_states.pop(uid, None)
            acc = parse_session_string(s_str, label=st["phone"])
            pack = storage.create_pack(uid, f"Kurigram/Pyrogram ({st['phone']})", [acc])
            await bot.send_message(
                event.chat_id,
                f"✅ <b>Pyrogram / Kurigram session created!</b>\n\n<code>{s_str}</code>\n\n" + pack_text(pack),
                buttons=pack_buttons(pack.pack_id),
                parse_mode="html",
            )
        except Exception as e:
            await bot.send_message(event.chat_id, f"❌ 2FA error: `{e}`. Try again:", buttons=cancel_buttons())
        return

    # ---- Pack-Scoped State Inputs ----
    pid = st.get("pid")
    pack = storage.get_pack(uid, pid)
    if not pack:
        user_states.pop(uid, None)
        await event.reply("Pack not found.", buttons=home_buttons(uid))
        return

    if action.startswith("2fa_"):
        try:
            await event.delete()
        except Exception:
            pass

    if action == "rename_pack":
        user_states.pop(uid, None)
        pack.name = text[:50]
        storage.save_pack(uid, pack)
        await event.reply(pack_text(pack), buttons=pack_buttons(pid), parse_mode="html")

    elif action == "set_name":
        user_states.pop(uid, None)
        parts = text.split(" ", 1)
        fn, ln = parts[0], (parts[1] if len(parts) > 1 else "")
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(
                acc, lambda c: c(functions.account.UpdateProfileRequest(first_name=fn, last_name=ln))
            )
            results.append(f"• `{acc.display_name}`: {'✅ Updated' if ok else f'❌ {res}'}")
        await bot.send_message(event.chat_id, "🏷 **Set Name Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "set_bio":
        user_states.pop(uid, None)
        bio = "" if text.lower() == "clear" else text[:70]
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(
                acc, lambda c: c(functions.account.UpdateProfileRequest(about=bio))
            )
            results.append(f"• `{acc.display_name}`: {'✅ Updated' if ok else f'❌ {res}'}")
        await bot.send_message(event.chat_id, "📝 **Set Bio Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "set_user":
        user_states.pop(uid, None)
        uname = "" if text.lower() == "clear" else text.lstrip("@")
        acc = pack.accounts[0]

        async def _op(c):
            try:
                await c(functions.account.UpdateUsernameRequest(username=uname))
                acc.username = uname
                storage.save_pack(uid, pack)
                return "✅ Username cleared." if not uname else f"✅ Username set to `@{uname}`."
            except (UsernameOccupiedError, UsernameInvalidError) as e:
                return f"❌ Failed: {e}"

        _ok, res = await run_on_account(acc, _op)
        await bot.send_message(event.chat_id, str(res), buttons=back_to_pack(pid))

    elif action == "set_pic":
        if not event.photo:
            await event.reply("Please send a photo:", buttons=cancel_buttons(f"p:{pid}:open".encode()))
            return
        user_states.pop(uid, None)
        with tempfile.TemporaryDirectory() as td:
            photo_path = await event.download_media(file=os.path.join(td, "pfp.jpg"))
            results = []
            for acc in pack.accounts:
                async def _op(c):
                    f = await c.upload_file(photo_path)
                    await c(functions.photos.UploadProfilePhotoRequest(file=f))
                    return "✅ Updated"

                ok, res = await run_on_account(acc, _op)
                results.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        await bot.send_message(event.chat_id, "🖼 **Change Pic Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "2fa_set_new":
        user_states.pop(uid, None)
        parts = [p.strip() for p in text.split("|", 1)]
        new_pw, hint = parts[0], (parts[1] if len(parts) > 1 else "")
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(acc, lambda c: c.edit_2fa(new_password=new_pw, hint=hint))
            results.append(f"• `{acc.display_name}`: {'✅ 2FA Set' if ok else f'❌ {res}'}")
        await bot.send_message(event.chat_id, "🔐 **2FA Set Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "2fa_change_old":
        st["action"] = "2fa_change_new"
        st["old_pw"] = text
        await bot.send_message(
            event.chat_id,
            "Send the **new 2FA password** (optional hint: `newpass | hint`):",
            buttons=cancel_buttons(f"p:{pid}:open".encode()),
        )

    elif action == "2fa_change_new":
        old_pw = st["old_pw"]
        user_states.pop(uid, None)
        parts = [p.strip() for p in text.split("|", 1)]
        new_pw, hint = parts[0], (parts[1] if len(parts) > 1 else "")
        results = []
        for acc in pack.accounts:
            async def _op(c):
                try:
                    await c.edit_2fa(current_password=old_pw, new_password=new_pw, hint=hint)
                    return "✅ Changed"
                except PasswordHashInvalidError:
                    return "❌ Wrong current password"

            ok, res = await run_on_account(acc, _op)
            results.append(f"• `{acc.display_name}`: {res}")
        await bot.send_message(event.chat_id, "🔐 **2FA Change Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "2fa_remove_old":
        user_states.pop(uid, None)
        results = []
        for acc in pack.accounts:
            async def _op(c):
                try:
                    await c.edit_2fa(current_password=text, new_password=None)
                    return "✅ Removed"
                except PasswordHashInvalidError:
                    return "❌ Wrong current password"

            ok, res = await run_on_account(acc, _op)
            results.append(f"• `{acc.display_name}`: {res}")
        await bot.send_message(event.chat_id, "🔐 **2FA Remove Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))


# ============================================================================
# INLINE CALLBACK HANDLER
# ============================================================================
@bot.on(events.CallbackQuery)
async def handle_cb(event):
    uid = event.sender_id
    data = event.data.decode("utf-8")

    if data == "cancel_action":
        await _cleanup_login_client(uid)
        user_states.pop(uid, None)
        await event.edit(home_text(uid), buttons=home_buttons(uid), parse_mode="html")
        return

    if data == "check_join":
        if await is_user_joined(uid):
            await event.answer("✅ Verified! Welcome.", alert=False)
            await event.edit(home_text(uid), buttons=home_buttons(uid), parse_mode="html")
        else:
            await event.answer(f"Please join @{FORCE_JOIN_CHANNEL} first!", alert=True)
        return

    if not await is_user_joined(uid):
        await event.answer(f"Join @{FORCE_JOIN_CHANNEL} to continue.", alert=True)
        await event.edit(force_join_text(), buttons=force_join_buttons(), parse_mode="html")
        return

    if data == "home":
        await _cleanup_login_client(uid)
        user_states.pop(uid, None)
        await event.edit(home_text(uid), buttons=home_buttons(uid), parse_mode="html")
        return

    # ---- Owner Panel Callbacks ----
    if data == "owner_panel":
        if not is_owner(uid):
            await event.answer("Owner only.", alert=True)
            return
        user_states.pop(uid, None)
        await event.edit(owner_panel_text(), buttons=owner_panel_buttons(), parse_mode="html")
        return

    if data == "own_stats":
        if not is_owner(uid):
            return
        await event.edit(owner_panel_text(), buttons=owner_panel_buttons(), parse_mode="html")
        await event.answer("Stats refreshed.")
        return

    if data == "own_broadcast":
        if not is_owner(uid):
            return
        user_states[uid] = {"action": "own_broadcast"}
        await event.edit(
            "📢 **Broadcast Mode**\nSend the message (text, photo, or document) you want to broadcast to all bot users:",
            buttons=cancel_buttons(b"owner_panel"),
        )
        return

    if data == "own_proxy":
        if not is_owner(uid):
            return
        cfg = storage.get_setting("login_proxy") or {}
        if cfg.get("host"):
            state_txt = f"`{cfg.get('scheme', 'socks5')}://{cfg['host']}:{cfg['port']}` ({'ON' if cfg.get('enabled') else 'OFF'})"
        else:
            state_txt = "`Not Configured`"
        btns = [
            [cb_btn("➕ Set / Replace Proxy", b"own_proxy_set", "success")],
        ]
        if cfg.get("host"):
            tog = "🔴 Disable Proxy" if cfg.get("enabled") else "🟢 Enable Proxy"
            btns.append([
                cb_btn(tog, b"own_proxy_toggle", "primary"),
                cb_btn("🗑 Clear Proxy", b"own_proxy_clear", "danger"),
            ])
        btns.append([cb_btn("⬅️ Back to Owner Panel", b"owner_panel")])
        await event.edit(
            "🌐 **Login-Only Proxy Settings**\n"
            f"Current: {state_txt}\n\n"
            "_Used ONLY during new session login (Create Telethon / Pyro / QR) to protect login IPs without using proxy bandwidth on normal operations._",
            buttons=markup(btns),
        )
        return

    if data == "own_proxy_set":
        if not is_owner(uid):
            return
        user_states[uid] = {"action": "own_set_proxy"}
        await event.edit(
            "🌐 **Send your Login Proxy** in any of these formats:\n"
            "• `socks5://user:pass@host:port`\n"
            "• `http://user:pass@host:port`\n"
            "• `host:port:user:pass`\n"
            "• `host:port`\n\n"
            "_(Your message will be auto-deleted.)_",
            buttons=cancel_buttons(b"own_proxy"),
        )
        return

    if data == "own_proxy_toggle":
        if not is_owner(uid):
            return
        cfg = storage.get_setting("login_proxy") or {}
        if cfg.get("host"):
            cfg["enabled"] = not cfg.get("enabled", False)
            storage.set_setting("login_proxy", cfg)
        await event.edit(owner_panel_text(), buttons=owner_panel_buttons(), parse_mode="html")
        return

    if data == "own_proxy_clear":
        if not is_owner(uid):
            return
        storage.set_setting("login_proxy", {})
        await event.edit("🗑 Login proxy cleared.", buttons=markup([[cb_btn("👑 Owner Panel", b"owner_panel", "primary")]]))
        return

    if data == "own_errors":
        if not is_owner(uid):
            return
        txt = "\n".join(error_log) if error_log else "No errors logged yet."
        await event.edit(
            f"⚠️ **Recent Errors ({len(error_log)}):**\n\n`{txt[-3500:]}`",
            buttons=markup(
                [
                    [cb_btn("🧹 Clear Logs", b"own_errors_clear", "danger")],
                    [cb_btn("⬅️ Owner Panel", b"owner_panel", "primary")],
                ]
            ),
        )
        return

    if data == "own_errors_clear":
        if not is_owner(uid):
            return
        error_log.clear()
        await event.edit("✅ Error logs cleared.", buttons=markup([[cb_btn("👑 Owner Panel", b"owner_panel", "primary")]]))
        return

    if data == "load_mongo":
        if not is_owner(uid):
            await event.answer("Owner only.", alert=True)
            return
        await event.edit(f"⏳ Loading sessions from MongoDB (`{MONGO_DB}`)...")
        accounts, err = await asyncio.to_thread(
            load_sessions_from_mongo, MONGO_URI, MONGO_DB, MONGO_COLLECTION, FERNET_KEY
        )
        if err:
            await event.edit(f"❌ {err}", buttons=owner_panel_buttons())
            return
        if not accounts:
            await event.edit(
                f"⚠️ No valid/decryptable sessions found in `{MONGO_DB}`.\n"
                "Verify `MONGO_DB`, `MONGO_COLLECTION`, and `FERNET_KEY` in `.env`.",
                buttons=owner_panel_buttons(),
            )
            return
        pack = storage.create_pack(uid, f"DB: {MONGO_DB}", accounts)
        await event.edit(pack_text(pack), buttons=pack_buttons(pack.pack_id), parse_mode="html")
        return

    if data == "input_string":
        user_states[uid] = {"action": "await_string"}
        await event.edit(
            "🔑 Paste your **Telethon**, **Pyrogram**, **Kurigram**, or **Fernet (`gAAAAAB...`)** session string(s) or `dc:hex` key(s) below (one per line):",
            buttons=cancel_buttons(),
        )
        return

    if data == "new_telethon":
        user_states[uid] = {"action": "create_telethon_phone"}
        await event.edit(
            "📱 Send your phone number in international format (e.g. `+919876543210`) to create a **Telethon** session:",
            buttons=cancel_buttons(),
        )
        return

    if data == "new_kurigram":
        user_states[uid] = {"action": "create_kurigram_phone"}
        await event.edit(
            "📱 Send your phone number in international format (e.g. `+919876543210`) to create a **Pyrogram / Kurigram** session:",
            buttons=cancel_buttons(),
        )
        return

    if data == "login_qr":
        await event.edit("⏳ Generating QR login code...")
        proxy = get_telethon_login_proxy()
        client = TelegramClient(StringSession(), API_ID, API_HASH, proxy=proxy, connection_retries=2, timeout=15)
        try:
            await asyncio.wait_for(client.connect(), timeout=15)
            qr_login = await client.qr_login()
            img = qrcode.make(qr_login.url)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.name = "qr_login.png"
            buf.seek(0)
            qr_msg = await bot.send_file(
                event.chat_id,
                buf,
                caption="📷 **Scan this QR code** in Telegram (`Settings -> Devices -> Link Desktop Device`) within 60 seconds.",
            )
            await qr_login.wait(timeout=60)
            s_str = client.session.save()
            await client.disconnect()
            await qr_msg.delete()
            acc = parse_session_string(s_str, label="qr_login")
            pack = storage.create_pack(uid, "QR Login Session", [acc])
            await bot.send_message(event.chat_id, pack_text(pack), buttons=pack_buttons(pack.pack_id), parse_mode="html")
        except asyncio.TimeoutError:
            await client.disconnect()
            await bot.send_message(event.chat_id, "⏱ QR login timed out. Try again.", buttons=home_buttons(uid))
        except SessionPasswordNeededError:
            user_states[uid] = {"action": "create_telethon_2fa", "client": client, "phone": "qr_login"}
            await bot.send_message(event.chat_id, "🔐 QR scanned! Account has 2FA enabled — send your 2FA password:", buttons=cancel_buttons())
        except Exception as e:
            log_error("QRLogin", e)
            await client.disconnect()
            await bot.send_message(event.chat_id, f"❌ QR login failed: `{e}`", buttons=home_buttons(uid))
        return

    if data == "my_packs":
        packs = storage.list_packs(uid)
        if not packs:
            await event.edit("📦 You have no saved session packs yet. Upload a session or create one!", buttons=home_buttons(uid))
            return
        rows = [
            [cb_btn(f"📦 #{p.pack_id} — {p.name} ({len(p.accounts)})", f"p:{p.pack_id}:open".encode(), "primary")]
            for p in packs.values()
        ]
        rows.append([cb_btn("🏠 Home", b"home")])
        await event.edit("📦 **Your Saved Session Packs:**", buttons=markup(rows))
        return

    if not data.startswith("p:"):
        return
    parts = data.split(":")
    pid = int(parts[1])
    act = parts[2]
    pack = storage.get_pack(uid, pid)
    if not pack:
        await event.answer("Pack not found or already deleted.", alert=True)
        return

    if act == "open":
        user_states.pop(uid, None)
        await event.edit(pack_text(pack), buttons=pack_buttons(pid), parse_mode="html")

    elif act == "delete":
        storage.delete_pack(uid, pid)
        await event.edit(f"🗑 Pack `#{pid}` deleted.", buttons=home_buttons(uid))

    elif act == "verify":
        await event.edit(f"⏳ Verifying {len(pack.accounts)} account(s)...")
        lines = []
        alive = 0
        for acc in pack.accounts:
            async def _op(c):
                me = await c.get_me()
                pwd = await c(functions.account.GetPasswordRequest())
                acc.user_id = me.id
                acc.is_bot = bool(me.bot)
                acc.phone = str(me.phone or "")
                acc.username = str(me.username or "")
                name = f"{me.first_name or ''} {me.last_name or ''}".strip()
                return f"✅ `{name}` (`{me.id}`) | 2FA: `{'On' if pwd.has_password else 'Off'}`"

            ok, res = await run_on_account(acc, _op)
            if ok:
                alive += 1
            lines.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        storage.save_pack(uid, pack)
        await event.edit(
            f"✅ **Verification ({alive}/{len(pack.accounts)} Active):**\n\n" + "\n".join(lines[:20]),
            buttons=back_to_pack(pid),
        )

    elif act == "checkall":
        await event.edit(f"🌟 Running full health check on {len(pack.accounts)} account(s)...")
        lines = []
        alive = 0
        for acc in pack.accounts[:15]:
            async def _op(c):
                me = await c.get_me()
                pwd = await c(functions.account.GetPasswordRequest())
                acc.user_id = me.id
                acc.is_bot = bool(me.bot)
                acc.phone = str(me.phone or "")
                acc.username = str(me.username or "")
                age = estimate_account_age(me.id)
                prem = "⭐" if getattr(me, "premium", False) else ""
                return f"✅ `{me.id}` {prem}| DC{acc.dc_id} | ~{age} | 2FA:`{'On' if pwd.has_password else 'Off'}`"

            ok, res = await run_on_account(acc, _op)
            if ok:
                alive += 1
            lines.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        storage.save_pack(uid, pack)
        await event.edit(
            f"🌟 **Check All Summary ({alive}/{len(pack.accounts)} Active):**\n\n" + "\n".join(lines),
            buttons=back_to_pack(pid),
        )

    elif act == "clean":
        await event.edit("🧹 Scanning & removing dead/revoked sessions...")
        kept = []
        removed = 0
        for acc in pack.accounts:
            ok, _ = await run_on_account(acc, lambda c: c.get_me())
            if ok:
                kept.append(acc)
            else:
                removed += 1
        pack.accounts = kept
        storage.save_pack(uid, pack)
        await event.edit(
            f"🧹 **Clean Complete:** Removed `{removed}` dead session(s). `{len(kept)}` active account(s) remaining.",
            buttons=back_to_pack(pid),
        )

    elif act == "spam":
        await event.edit(f"🚫 Running @SpamBot check on {len(pack.accounts)} account(s)...")
        lines = []
        for acc in pack.accounts[:15]:
            async def _op(c):
                try:
                    await c.send_message("SpamBot", "/start")
                except (UserRestrictedError, PeerFloodError):
                    return "🧊 Frozen / Restricted (cannot message @SpamBot)"
                await asyncio.sleep(1.5)
                msgs = await c.get_messages("SpamBot", limit=1)
                if not msgs:
                    return "⚠️ No reply from @SpamBot"
                reply = (msgs[0].raw_text or "").splitlines()[0].strip()
                low = reply.lower()
                if "blocked" in low or "frozen" in low or "violation" in low:
                    return f"🧊 FROZEN/BLOCKED: {reply[:110]}"
                if "good news" in low or "no limits" in low:
                    return f"✅ CLEAN: {reply[:110]}"
                return f"⚠️ {reply[:110]}"

            ok, res = await run_on_account(acc, _op, timeout_sec=16.0)
            lines.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        await event.edit("🚫 **Spam Scan Results:**\n\n" + "\n".join(lines), buttons=back_to_pack(pid))

    elif act == "age":
        await event.edit("📅 Checking account age...")
        lines = []
        for acc in pack.accounts[:20]:
            if acc.user_id == 0:
                async def _id(c):
                    me = await c.get_me()
                    acc.user_id = me.id
                    return me.id
                await run_on_account(acc, _id)
            est = estimate_account_age(acc.user_id) if acc.user_id else "Unknown"
            lines.append(f"• `{acc.display_name}` (`{acc.user_id}`): ~`{est}`")
        storage.save_pack(uid, pack)
        await event.edit("📅 **Estimated Account Age:**\n\n" + "\n".join(lines), buttons=back_to_pack(pid))

    elif act == "dc":
        lines = []
        for acc in pack.accounts[:20]:
            ip, reg = DC_INFO.get(acc.dc_id, ("Unknown", f"DC{acc.dc_id}"))
            lines.append(f"• `{acc.display_name}`: **{reg}** (`{ip}:443`) [{acc.source_format}]")
        await event.edit("🌐 **Data Center Info:**\n\n" + "\n".join(lines), buttons=back_to_pack(pid))

    elif act == "info":
        dc_counts: Dict[int, int] = {}
        for a in pack.accounts:
            dc_counts[a.dc_id] = dc_counts.get(a.dc_id, 0) + 1
        dc_summary = ", ".join(f"DC{k}: {v}" for k, v in sorted(dc_counts.items()))
        await event.edit(
            f"📊 **Pack Info — {pack.name}**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• **Pack ID:** `#{pack.pack_id}`\n"
            f"• **Accounts:** `{len(pack.accounts)}`\n"
            f"• **Format:** `{pack.format_summary}`\n"
            f"• **DC Breakdown:** `{dc_summary or 'None'}`",
            buttons=back_to_pack(pid),
        )

    elif act == "otp":
        await event.edit("🔑 Fetching latest OTP from Telegram (`777000`)...")
        lines = []
        for acc in pack.accounts[:10]:
            async def _op(c):
                msgs = await c.get_messages(777000, limit=5)
                for m in msgs:
                    match = re.search(r"\b(\d{5})\b", m.raw_text or "")
                    if match:
                        ts = m.date.strftime("%H:%M:%S UTC")
                        return f"🔑 OTP: `{match.group(1)}` ({ts})"
                return "No 5-digit OTP found"

            ok, res = await run_on_account(acc, _op)
            lines.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        await event.edit(
            "🔑 **Latest OTP Results:**\n\n" + "\n".join(lines),
            buttons=markup(
                [
                    [cb_btn("🔄 Refresh OTP", f"p:{pid}:otp".encode(), "success")],
                    [cb_btn("⬅️ Back to Pack", f"p:{pid}:open".encode(), "primary")],
                ]
            ),
        )

    elif act == "2fa":
        await event.edit(
            f"🔐 **2FA Settings — Pack #{pid}**\nChoose an action to apply:",
            buttons=markup(
                [
                    [cb_btn("✅ Set New 2FA", f"p:{pid}:2fa_set".encode(), "success")],
                    [cb_btn("🔄 Change 2FA", f"p:{pid}:2fa_change".encode(), "primary")],
                    [cb_btn("❌ Remove 2FA", f"p:{pid}:2fa_remove".encode(), "danger")],
                    [cb_btn("⬅️ Back to Pack", f"p:{pid}:open".encode())],
                ]
            ),
        )

    elif act == "2fa_set":
        user_states[uid] = {"action": "2fa_set_new", "pid": pid}
        await event.edit("🔐 Send the **new 2FA password** (optional hint: `NewPass | hint`):", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "2fa_change":
        user_states[uid] = {"action": "2fa_change_old", "pid": pid}
        await event.edit("🔐 Send the **current 2FA password** first:", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "2fa_remove":
        user_states[uid] = {"action": "2fa_remove_old", "pid": pid}
        await event.edit("🔐 Send the **current 2FA password** to disable 2FA:", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "devices":
        if not pack.accounts:
            await event.answer("Pack is empty.", alert=True)
            return
        await event.edit("📱 Fetching active devices (first account in pack)...")
        acc = pack.accounts[0]

        async def _op(c):
            auths = await c(functions.account.GetAuthorizationsRequest())
            rows = [f"📱 **Devices for `{acc.display_name}` ({len(auths.authorizations)}):**\n"]
            for i, a in enumerate(auths.authorizations[:12], 1):
                cur = " **(Current)**" if a.current else ""
                rows.append(f"{i}. `{a.device_model}` — {a.app_name} ({a.country}){cur}")
            return "\n".join(rows)

        ok, res = await run_on_account(acc, _op)
        await event.edit(
            str(res),
            buttons=markup(
                [
                    [cb_btn("💀 Terminate Other Devices", f"p:{pid}:killdev".encode(), "danger")],
                    [cb_btn("⬅️ Back to Pack", f"p:{pid}:open".encode(), "primary")],
                ]
            ),
        )

    elif act == "killdev":
        await event.edit("💀 Terminating other sessions...")
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(acc, lambda c: c(functions.auth.ResetAuthorizationsRequest()))
            results.append(f"• `{acc.display_name}`: {'✅ Terminated others' if ok else f'❌ {res}'}")
        await event.edit("💀 **Device Reset Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif act == "markread":
        await event.edit("👁 Marking unread chats as read...")
        results = []
        for acc in pack.accounts:
            async def _op(c):
                cnt = 0
                async for d in c.iter_dialogs(limit=40):
                    if d.unread_count > 0:
                        await c.send_read_acknowledge(d.entity)
                        cnt += 1
                return f"✅ Marked {cnt} chat(s)"

            ok, res = await run_on_account(acc, _op)
            results.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        await event.edit("👁 **Mark Read Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif act == "setname":
        user_states[uid] = {"action": "set_name", "pid": pid}
        await event.edit("🏷 Send new name (`FirstName LastName`):", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "setbio":
        user_states[uid] = {"action": "set_bio", "pid": pid}
        await event.edit("📝 Send new bio (max 70 chars) or `clear`:", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "setuser":
        user_states[uid] = {"action": "set_user", "pid": pid}
        await event.edit("👤 Send new username (without `@`) or `clear`:", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "setpic":
        user_states[uid] = {"action": "set_pic", "pid": pid}
        await event.edit("🖼 Send a photo to set as profile picture:", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "delpics":
        await event.edit("🗑 Deleting profile photos...")
        results = []
        for acc in pack.accounts:
            async def _op(c):
                photos = await c.get_profile_photos("me")
                if photos:
                    await c(functions.photos.DeletePhotosRequest(id=photos))
                return f"✅ Deleted {len(photos)} photo(s)"

            ok, res = await run_on_account(acc, _op)
            results.append(f"• `{acc.display_name}`: {res if ok else f'❌ {res}'}")
        await event.edit("🗑 **Delete Pics Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif act == "rename":
        user_states[uid] = {"action": "rename_pack", "pid": pid}
        await event.edit("✏️ Send the new name for this pack:", buttons=cancel_buttons(f"p:{pid}:open".encode()))

    elif act == "split":
        if len(pack.accounts) < 2:
            await event.answer("Pack needs at least 2 accounts to split.", alert=True)
            return
        mid = len(pack.accounts) // 2
        p1 = storage.create_pack(uid, f"{pack.name} (Part 1)", pack.accounts[:mid])
        p2 = storage.create_pack(uid, f"{pack.name} (Part 2)", pack.accounts[mid:])
        await event.edit(
            f"✂️ Split into **Pack #{p1.pack_id}** ({len(p1.accounts)}) and **Pack #{p2.pack_id}** ({len(p2.accounts)}).",
            buttons=markup([[cb_btn("📦 My Packs", b"my_packs", "primary")]]),
        )

    elif act == "combine":
        others = [p for p in storage.list_packs(uid).values() if p.pack_id != pid]
        if not others:
            await event.answer("You need at least 2 packs to combine.", alert=True)
            return
        rows = [
            [cb_btn(f"🔗 Merge #{o.pack_id} — {o.name} ({len(o.accounts)})", f"p:{pid}:merge:{o.pack_id}".encode(), "success")]
            for o in others
        ]
        rows.append([cb_btn("⬅️ Back to Pack", f"p:{pid}:open".encode())])
        await event.edit(f"🔗 **Combine with Pack #{pid}**\nChoose a pack to merge into this one:", buttons=markup(rows))

    elif act == "merge" and len(parts) >= 4:
        other_id = int(parts[3])
        other = storage.get_pack(uid, other_id)
        if not other:
            await event.answer("Target pack not found.", alert=True)
            return
        existing_keys = {a.auth_key for a in pack.accounts}
        added = 0
        for a in other.accounts:
            if a.auth_key not in existing_keys:
                pack.accounts.append(a)
                existing_keys.add(a.auth_key)
                added += 1
        storage.save_pack(uid, pack)
        storage.delete_pack(uid, other_id)
        await event.edit(
            f"🔗 Merged <b>Pack #{other_id}</b> into <b>Pack #{pid}</b> (<code>+{added}</code> unique account(s)).\n\n" + pack_text(pack),
            buttons=pack_buttons(pid),
            parse_mode="html",
        )

    elif act == "convert":
        await event.edit(
            "🔄 **Convert & Download `.session` ZIP**\nChoose the target library format:",
            buttons=markup(
                [
                    [cb_btn("⚡ Convert to Pyrogram / Kurigram (.zip)", f"p:{pid}:dl_kuri".encode(), "success")],
                    [cb_btn("⚡ Convert to Telethon (.zip)", f"p:{pid}:dl_tele".encode(), "primary")],
                    [cb_btn("⬅️ Back to Pack", f"p:{pid}:open".encode())],
                ]
            ),
        )

    elif act in ("download", "dl_kuri", "dl_tele"):
        target = "pyrogram_kurigram" if act == "dl_kuri" else "telethon"
        await event.edit(f"📥 Exporting `{target}` `.session` archive...")
        with tempfile.TemporaryDirectory() as td:
            zpath = os.path.join(td, f"pack_{pid}_{target}.zip")
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
                for idx, acc in enumerate(pack.accounts, 1):
                    spath = os.path.join(td, f"{acc.display_name}_{idx}.session")
                    if target == "pyrogram_kurigram":
                        acc.write_pyrogram_kurigram_sqlite(spath, API_ID)
                    else:
                        acc.write_telethon_sqlite(spath)
                    zf.write(spath, os.path.basename(spath))
            await bot.send_file(event.chat_id, zpath, caption=f"📥 Exported **Pack #{pid}** ({target})")
        await event.edit(pack_text(pack), buttons=pack_buttons(pid), parse_mode="html")

    elif act == "export":
        lines = []
        for acc in pack.accounts[:5]:
            lines.append(
                f"**{acc.display_name}**\n"
                f"• Telethon:\n`{acc.to_telethon_string()}`\n"
                f"• Pyrogram / Kurigram:\n`{acc.to_pyrogram_kurigram_string(API_ID)}`\n"
                f"• Hex:\n`{acc.to_hex_key()}`\n"
            )
        text_out = "\n".join(lines) or "Pack is empty."
        if len(text_out) > 3800:
            buf = io.BytesIO(text_out.encode("utf-8"))
            buf.name = f"pack_{pid}_strings.txt"
            await bot.send_file(event.chat_id, buf, caption=f"📋 Exported Strings / Hex for Pack #{pid}")
            await event.edit(pack_text(pack), buttons=pack_buttons(pid), parse_mode="html")
        else:
            await event.edit(text_out, buttons=back_to_pack(pid))


def main():
    print("Starting Session Vault Bot...")
    bot.start(bot_token=BOT_TOKEN)
    print("Bot is running.")
    bot.run_until_disconnected()


if __name__ == "__main__":
    main()
