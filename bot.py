"""
Session Manager Bot — Multi-Session Pack Control (Telethon, Pyrogram & Kurigram)
Supports Fernet-encrypted sessions (gAAAAAB...) and optional MongoDB import.
Run: python3 bot.py
"""

import asyncio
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
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
    SessionRevokedError,
    UserDeactivatedBanError,
    UsernameInvalidError,
    UsernameOccupiedError,
)
from telethon.sessions import StringSession
from telethon.tl import functions

try:
    from pyrogram import Client as KurigramClient
    from pyrogram.errors import SessionPasswordNeeded as Pyro2FANeeded
    HAS_KURIGRAM = True
except ImportError:
    HAS_KURIGRAM = False

from session_core import (
    DC_INFO,
    AccountSession,
    SessionPack,
    decrypt_fernet_if_needed,
    estimate_account_age,
    load_sessions_from_mongo,
    load_zip_sessions,
    parse_json_descriptor,
    parse_session_string,
    parse_sqlite_session,
)

# ============================================================================
# CONFIGURATION (.env)
# ============================================================================
API_ID = int(os.getenv("API_ID", "123456"))
API_HASH = os.getenv("API_HASH", "your_api_hash")
BOT_TOKEN = os.getenv("BOT_TOKEN", "your_bot_token")

# Optional: Fernet key for decrypting gAAAAAB... sessions from telegram_tagall_bot
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()

# Optional: Owner-only MongoDB import (e.g. telegram_tagall_bot)
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB = os.getenv("MONGO_DB", "telegram_tagall_bot").strip()
MONGO_COLLECTION = os.getenv("MONGO_COLLECTION", "").strip()

ENGINE_VERSION = "v2.1-Stable"
START_TIME = time.time()

# ============================================================================
# IN-MEMORY STATE (Per User ID)
# ============================================================================
user_packs: Dict[int, Dict[int, SessionPack]] = {}
pack_counter: Dict[int, int] = {}
user_states: Dict[int, dict] = {}


def get_uptime() -> str:
    sec = int(time.time() - START_TIME)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


def create_pack(uid: int, name: str, accounts: List[AccountSession]) -> SessionPack:
    pid = pack_counter.get(uid, 0) + 1
    pack_counter[uid] = pid
    pack = SessionPack(pack_id=pid, name=name, accounts=accounts)
    user_packs.setdefault(uid, {})[pid] = pack
    return pack


def get_pack(uid: int, pid: int) -> Optional[SessionPack]:
    return user_packs.get(uid, {}).get(pid)


# ============================================================================
# WORKER CLIENT HELPER
# ============================================================================
async def run_on_account(acc: AccountSession, callback):
    client = TelegramClient(
        StringSession(acc.to_telethon_string()),
        API_ID,
        API_HASH,
        device_model="Session Manager",
        system_version="2.1",
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return False, "Expired / Unauthorized"
        return True, await callback(client)
    except (AuthKeyUnregisteredError, SessionRevokedError, AuthKeyDuplicatedError):
        return False, "Revoked / Invalidated"
    except UserDeactivatedBanError:
        return False, "Deactivated / Banned"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ============================================================================
# KEYBOARDS
# ============================================================================
def home_buttons(uid: int = 0):
    rows = [
        [
            Button.inline("+ Create Session (Telethon)", b"new_telethon"),
            Button.inline("+ Create Session (Pyro/Kuri)", b"new_kurigram"),
        ],
        [
            Button.inline("Login via QR", b"login_qr"),
            Button.inline("Input String / Hex Key", b"input_string"),
        ],
        [
            Button.inline("My Packs", b"my_packs"),
        ],
    ]
    if OWNER_ID and uid == OWNER_ID and MONGO_URI:
        rows[-1].append(Button.inline("Load from DB", b"load_mongo"))
    return rows


def pack_buttons(pid: int):
    return [
        [
            Button.inline("Verify", f"p:{pid}:verify".encode()),
            Button.inline("Spam Scan", f"p:{pid}:spam".encode()),
        ],
        [
            Button.inline("Check Age", f"p:{pid}:age".encode()),
            Button.inline("DC Info", f"p:{pid}:dc".encode()),
        ],
        [
            Button.inline("TwoFA", f"p:{pid}:2fa".encode()),
            Button.inline("Fetch OTP", f"p:{pid}:otp".encode()),
        ],
        [
            Button.inline("Devices", f"p:{pid}:devices".encode()),
            Button.inline("Mark Read", f"p:{pid}:markread".encode()),
        ],
        [
            Button.inline("Set Name", f"p:{pid}:setname".encode()),
            Button.inline("Set Bio", f"p:{pid}:setbio".encode()),
        ],
        [
            Button.inline("Username", f"p:{pid}:setuser".encode()),
            Button.inline("Change Pic", f"p:{pid}:setpic".encode()),
        ],
        [
            Button.inline("Delete Pics", f"p:{pid}:delpics".encode()),
            Button.inline("Rename Pack", f"p:{pid}:rename".encode()),
        ],
        [
            Button.inline("Split Pack", f"p:{pid}:split".encode()),
            Button.inline("Convert Format", f"p:{pid}:convert".encode()),
        ],
        [
            Button.inline("Download & Export (.zip)", f"p:{pid}:download".encode()),
            Button.inline("Export Strings / Hex", f"p:{pid}:export".encode()),
        ],
        [
            Button.inline("Delete Pack", f"p:{pid}:delete".encode()),
            Button.inline("Home", b"home"),
        ],
    ]


def back_to_pack(pid: int):
    return [[Button.inline("Back to Pack", f"p:{pid}:open".encode())]]


def home_text() -> str:
    kuri_status = "Kurigram + Telethon Active" if HAS_KURIGRAM else "Telethon Core Active"
    fernet_status = "Enabled" if FERNET_KEY else "Not Set"
    return (
        "**Session Manager — Session Control**\n\n"
        "**Quick Start / Upload Session**\n"
        "Send or forward any of the following in DM:\n"
        "- `.zip` archive containing `.session` or `.json` files\n"
        "- Raw `.session` file (Telethon / Pyrogram / Kurigram)\n"
        "- `.json` descriptor file with session key data\n\n"
        "**Direct Authentication**\n"
        "- Paste a **Telethon**, **Pyrogram**, **Kurigram**, or **Fernet (`gAAAAAB...`)** session string\n"
        "- Or paste a Hex Auth Key (`dc_id:hex_key`)\n\n"
        "**System Performance**\n"
        f"- Uptime: `{get_uptime()}`\n"
        f"- Runtime: `{kuri_status}`\n"
        f"- Fernet Decrypt: `{fernet_status}`\n"
        f"- Engine: `{ENGINE_VERSION}`"
    )


def pack_text(pack: SessionPack) -> str:
    return (
        f"**MULTI-SESSION PACK — {pack.name}**\n"
        f"- **ID:** `#{pack.pack_id}`\n"
        f"- **Format:** `{pack.format_summary}`\n"
        f"- **Count:** `{len(pack.accounts)} account(s)`\n\n"
        "Select an action from the options below:"
    )


# ============================================================================
# BOT CLIENT & HANDLERS
# ============================================================================
bot = TelegramClient("session_manager_bot", API_ID, API_HASH)


@bot.on(events.NewMessage(pattern=r"^/start$", func=lambda e: e.is_private))
async def cmd_start(event):
    await _cleanup_login_client(event.sender_id)
    user_states.pop(event.sender_id, None)
    await event.reply(home_text(), buttons=home_buttons(event.sender_id))


@bot.on(events.NewMessage(pattern=r"^/cancel$", func=lambda e: e.is_private))
async def cmd_cancel(event):
    await _cleanup_login_client(event.sender_id)
    user_states.pop(event.sender_id, None)
    await event.reply("Cancelled.", buttons=home_buttons(event.sender_id))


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
    fernet_err = None
    for idx, ln in enumerate(lines, 1):
        if ln.startswith("gAAAAAB"):
            _, err = decrypt_fernet_if_needed(ln, FERNET_KEY)
            if err:
                fernet_err = err
                continue
        acc = parse_session_string(ln, label=f"acc_{idx}", fernet_key=FERNET_KEY)
        if acc:
            parsed_list.append(acc)
    return parsed_list, fernet_err


@bot.on(events.NewMessage(func=lambda e: e.is_private and not (e.text or "").startswith("/")))
async def handle_dm(event):
    uid = event.sender_id

    if uid in user_states:
        await handle_state(event, user_states[uid])
        return

    if event.document:
        fname = (event.file.name or "").lower()
        if fname.endswith((".session", ".json", ".zip")):
            msg = await event.reply("Loading session file...")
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
                        await msg.edit("Invalid `.zip` archive.")
                        return

            if not accounts:
                await msg.edit("No valid Telethon, Pyrogram, or Kurigram sessions found in that file.")
                return

            pack = create_pack(uid, os.path.splitext(event.file.name)[0], accounts)
            await msg.edit(pack_text(pack), buttons=pack_buttons(pack.pack_id))
            return

    raw = (event.raw_text or "").strip()
    parsed_list, fernet_err = _parse_bulk_lines(raw)

    if parsed_list:
        try:
            await event.delete()
        except Exception:
            pass
        pack = create_pack(uid, f"String Pack ({len(parsed_list)})", parsed_list)
        await bot.send_message(event.chat_id, pack_text(pack), buttons=pack_buttons(pack.pack_id))
        return

    if fernet_err:
        await event.reply(fernet_err)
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

    if action == "await_string":
        user_states.pop(uid, None)
        accounts, fernet_err = _parse_bulk_lines(text)
        if not accounts:
            await event.reply(fernet_err or "Invalid session string or hex key.", buttons=home_buttons(uid))
            return
        try:
            await event.delete()
        except Exception:
            pass
        pack = create_pack(uid, f"String Pack ({len(accounts)})", accounts)
        await bot.send_message(event.chat_id, pack_text(pack), buttons=pack_buttons(pack.pack_id))
        return

    if action == "create_telethon_phone":
        client = TelegramClient(StringSession(), API_ID, API_HASH)
        await client.connect()
        try:
            sent = await client.send_code_request(text)
            st.update(action="create_telethon_code", client=client, phone=text, phone_code_hash=sent.phone_code_hash)
            await event.reply("OTP sent! Reply with the 5-digit code (add spaces like `1 2 3 4 5` so Telegram doesn't invalidate it), or `/cancel`:")
        except Exception as e:
            await client.disconnect()
            user_states.pop(uid, None)
            await event.reply(f"Failed to send code: `{e}`", buttons=home_buttons(uid))
        return

    if action == "create_telethon_code":
        code = re.sub(r"\D", "", text)
        client: TelegramClient = st["client"]
        try:
            await client.sign_in(st["phone"], code, phone_code_hash=st["phone_code_hash"])
            s_str = client.session.save()
            await client.disconnect()
            user_states.pop(uid, None)
            acc = parse_session_string(s_str, label=st["phone"])
            pack = create_pack(uid, f"Telethon ({st['phone']})", [acc])
            await event.reply(f"**Telethon session created!**\n\n`{s_str}`\n\n" + pack_text(pack), buttons=pack_buttons(pack.pack_id))
        except SessionPasswordNeededError:
            st["action"] = "create_telethon_2fa"
            await event.reply("2FA is enabled. Send your 2FA password (message will be deleted):")
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as e:
            await event.reply(f"Code error: `{e}`. Try again or `/cancel`.")
        except Exception as e:
            await client.disconnect()
            user_states.pop(uid, None)
            await event.reply(f"Login failed: `{e}`", buttons=home_buttons(uid))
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
            pack = create_pack(uid, f"Telethon ({st['phone']})", [acc])
            await bot.send_message(event.chat_id, f"**Telethon session created!**\n\n`{s_str}`\n\n" + pack_text(pack), buttons=pack_buttons(pack.pack_id))
        except Exception as e:
            await bot.send_message(event.chat_id, f"2FA error: `{e}`. Try again or `/cancel`.")
        return

    if action == "create_kurigram_phone":
        if not HAS_KURIGRAM:
            st["action"] = "create_telethon_phone"
            await handle_state(event, st)
            return
        kclient = KurigramClient(f"tmp_kuri_{uid}_{int(time.time())}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
        await kclient.connect()
        try:
            sent = await kclient.send_code(text)
            st.update(action="create_kurigram_code", client=kclient, phone=text, phone_code_hash=sent.phone_code_hash)
            await event.reply("OTP sent via Kurigram! Reply with the 5-digit code (e.g. `1 2 3 4 5`), or `/cancel`:")
        except Exception as e:
            await kclient.disconnect()
            user_states.pop(uid, None)
            await event.reply(f"Failed to send code: `{e}`", buttons=home_buttons(uid))
        return

    if action == "create_kurigram_code":
        code = re.sub(r"\D", "", text)
        kclient = st["client"]
        try:
            await kclient.sign_in(st["phone"], st["phone_code_hash"], code)
            s_str = await kclient.export_session_string()
            await kclient.disconnect()
            user_states.pop(uid, None)
            acc = parse_session_string(s_str, label=st["phone"])
            pack = create_pack(uid, f"Kurigram/Pyrogram ({st['phone']})", [acc])
            await event.reply(f"**Pyrogram / Kurigram session created!**\n\n`{s_str}`\n\n" + pack_text(pack), buttons=pack_buttons(pack.pack_id))
        except Pyro2FANeeded:
            st["action"] = "create_kurigram_2fa"
            await event.reply("2FA is enabled. Send your 2FA password (message will be deleted):")
        except Exception as e:
            await event.reply(f"Code error: `{e}`. Try again or `/cancel`.")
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
            pack = create_pack(uid, f"Kurigram/Pyrogram ({st['phone']})", [acc])
            await bot.send_message(event.chat_id, f"**Pyrogram / Kurigram session created!**\n\n`{s_str}`\n\n" + pack_text(pack), buttons=pack_buttons(pack.pack_id))
        except Exception as e:
            await bot.send_message(event.chat_id, f"2FA error: `{e}`. Try again or `/cancel`.")
        return

    pid = st.get("pid")
    pack = get_pack(uid, pid)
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
        await event.reply(pack_text(pack), buttons=pack_buttons(pid))

    elif action == "set_name":
        user_states.pop(uid, None)
        parts = text.split(" ", 1)
        fn, ln = parts[0], (parts[1] if len(parts) > 1 else "")
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(
                acc, lambda c: c(functions.account.UpdateProfileRequest(first_name=fn, last_name=ln))
            )
            results.append(f"- `{acc.label}`: {'Updated' if ok else res}")
        await bot.send_message(event.chat_id, "**Set Name Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "set_bio":
        user_states.pop(uid, None)
        bio = "" if text.lower() == "clear" else text[:70]
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(
                acc, lambda c: c(functions.account.UpdateProfileRequest(about=bio))
            )
            results.append(f"- `{acc.label}`: {'Updated' if ok else res}")
        await bot.send_message(event.chat_id, "**Set Bio Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "set_user":
        user_states.pop(uid, None)
        uname = "" if text.lower() == "clear" else text.lstrip("@")
        acc = pack.accounts[0]

        async def _op(c):
            try:
                await c(functions.account.UpdateUsernameRequest(username=uname))
                return "Username cleared." if not uname else f"Username set to `@{uname}`."
            except (UsernameOccupiedError, UsernameInvalidError) as e:
                return f"Failed: {e}"

        _ok, res = await run_on_account(acc, _op)
        await bot.send_message(event.chat_id, str(res), buttons=back_to_pack(pid))

    elif action == "set_pic":
        if not event.photo:
            await event.reply("Please send a photo (or `/cancel`).")
            return
        user_states.pop(uid, None)
        with tempfile.TemporaryDirectory() as td:
            photo_path = await event.download_media(file=os.path.join(td, "pfp.jpg"))
            results = []
            for acc in pack.accounts:
                async def _op(c):
                    f = await c.upload_file(photo_path)
                    await c(functions.photos.UploadProfilePhotoRequest(file=f))
                    return "Updated"

                ok, res = await run_on_account(acc, _op)
                results.append(f"- `{acc.label}`: {'Updated' if ok else res}")
        await bot.send_message(event.chat_id, "**Change Pic Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "2fa_set_new":
        user_states.pop(uid, None)
        parts = [p.strip() for p in text.split("|", 1)]
        new_pw, hint = parts[0], (parts[1] if len(parts) > 1 else "")
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(acc, lambda c: c.edit_2fa(new_password=new_pw, hint=hint))
            results.append(f"- `{acc.label}`: {'2FA Set' if ok else res}")
        await bot.send_message(event.chat_id, "**2FA Set Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "2fa_change_old":
        st["action"] = "2fa_change_new"
        st["old_pw"] = text
        await bot.send_message(event.chat_id, "Send the **new 2FA password** (optional hint: `newpass | hint`), or `/cancel`:")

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
                    return "Changed"
                except PasswordHashInvalidError:
                    return "Wrong current password"

            ok, res = await run_on_account(acc, _op)
            results.append(f"- `{acc.label}`: {res}")
        await bot.send_message(event.chat_id, "**2FA Change Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif action == "2fa_remove_old":
        user_states.pop(uid, None)
        results = []
        for acc in pack.accounts:
            async def _op(c):
                try:
                    await c.edit_2fa(current_password=text, new_password=None)
                    return "Removed"
                except PasswordHashInvalidError:
                    return "Wrong current password"

            ok, res = await run_on_account(acc, _op)
            results.append(f"- `{acc.label}`: {res}")
        await bot.send_message(event.chat_id, "**2FA Remove Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))


# ============================================================================
# INLINE CALLBACK HANDLER
# ============================================================================
@bot.on(events.CallbackQuery)
async def handle_cb(event):
    uid = event.sender_id
    data = event.data.decode("utf-8")

    if data == "home":
        user_states.pop(uid, None)
        await event.edit(home_text(), buttons=home_buttons(uid))
        return

    if data == "load_mongo":
        if not OWNER_ID or uid != OWNER_ID:
            await event.answer("Owner only.", alert=True)
            return
        await event.edit(f"Loading sessions from MongoDB (`{MONGO_DB}`)...")
        accounts, err = await asyncio.to_thread(
            load_sessions_from_mongo, MONGO_URI, MONGO_DB, MONGO_COLLECTION, FERNET_KEY
        )
        if err:
            await event.edit(err, buttons=home_buttons(uid))
            return
        if not accounts:
            await event.edit(
                f"No valid/decryptable sessions found in `{MONGO_DB}`.\n"
                "Verify `MONGO_DB`, `MONGO_COLLECTION`, and `FERNET_KEY` in `.env`.",
                buttons=home_buttons(uid),
            )
            return
        pack = create_pack(uid, f"DB: {MONGO_DB}", accounts)
        await event.edit(pack_text(pack), buttons=pack_buttons(pack.pack_id))
        return

    if data == "input_string":
        user_states[uid] = {"action": "await_string"}
        await event.edit("Paste your **Telethon**, **Pyrogram**, **Kurigram**, or **Fernet (`gAAAAAB...`)** session string(s) or `dc:hex` key(s) below (one per line), or `/cancel`:")
        return

    if data == "new_telethon":
        user_states[uid] = {"action": "create_telethon_phone"}
        await event.edit("Send your phone number in international format (e.g. `+919876543210`) to create a **Telethon** session, or `/cancel`:")
        return

    if data == "new_kurigram":
        user_states[uid] = {"action": "create_kurigram_phone"}
        await event.edit("Send your phone number in international format (e.g. `+919876543210`) to create a **Pyrogram / Kurigram** session, or `/cancel`:")
        return

    if data == "login_qr":
        await event.edit("Generating QR login code...")
        client = TelegramClient(StringSession(), API_ID, API_HASH)
        await client.connect()
        try:
            qr_login = await client.qr_login()
            img = qrcode.make(qr_login.url)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.name = "qr_login.png"
            buf.seek(0)
            qr_msg = await bot.send_file(
                event.chat_id,
                buf,
                caption="**Scan this QR code** in Telegram (`Settings -> Devices -> Link Desktop Device`) within 60 seconds.",
            )
            await qr_login.wait(timeout=60)
            s_str = client.session.save()
            await client.disconnect()
            await qr_msg.delete()
            acc = parse_session_string(s_str, label="qr_login")
            pack = create_pack(uid, "QR Login Session", [acc])
            await bot.send_message(event.chat_id, pack_text(pack), buttons=pack_buttons(pack.pack_id))
        except asyncio.TimeoutError:
            await client.disconnect()
            await bot.send_message(event.chat_id, "QR login timed out. Try again.", buttons=home_buttons(uid))
        except SessionPasswordNeededError:
            user_states[uid] = {"action": "create_telethon_2fa", "client": client, "phone": "qr_login"}
            await bot.send_message(event.chat_id, "QR scanned! Your account has 2FA enabled — send your 2FA password:")
        except Exception as e:
            await client.disconnect()
            await bot.send_message(event.chat_id, f"QR login failed: `{e}`", buttons=home_buttons(uid))
        return

    if data == "my_packs":
        packs = user_packs.get(uid, {})
        if not packs:
            await event.edit("You have no loaded session packs yet. Upload a session or create one!", buttons=home_buttons(uid))
            return
        btns = [
            [Button.inline(f"#{p.pack_id} — {p.name} ({len(p.accounts)})", f"p:{p.pack_id}:open".encode())]
            for p in packs.values()
        ]
        btns.append([Button.inline("Home", b"home")])
        await event.edit("**Your Loaded Session Packs:**", buttons=btns)
        return

    if not data.startswith("p:"):
        return
    _, pid_str, act = data.split(":", 2)
    pid = int(pid_str)
    pack = get_pack(uid, pid)
    if not pack:
        await event.answer("Pack not found or already deleted.", alert=True)
        return

    if act == "open":
        user_states.pop(uid, None)
        await event.edit(pack_text(pack), buttons=pack_buttons(pid))

    elif act == "delete":
        user_packs.get(uid, {}).pop(pid, None)
        await event.edit(f"Pack `#{pid}` deleted from memory.", buttons=home_buttons(uid))

    elif act == "verify":
        await event.edit(f"Verifying {len(pack.accounts)} account(s)...")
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
                return f"Active | `{name}` (`{me.id}`) | 2FA: `{'On' if pwd.has_password else 'Off'}`"

            ok, res = await run_on_account(acc, _op)
            if ok:
                alive += 1
            lines.append(f"- `{acc.label}`: {res}")
        await event.edit(
            f"**Verification Complete ({alive}/{len(pack.accounts)} Active):**\n\n" + "\n".join(lines[:20]),
            buttons=back_to_pack(pid),
        )

    elif act == "spam":
        await event.edit("Running SpamBot check...")
        lines = []
        for acc in pack.accounts:
            async def _op(c):
                await c.send_message("SpamBot", "/start")
                await asyncio.sleep(1.5)
                msgs = await c.get_messages("SpamBot", limit=1)
                return (msgs[0].raw_text or "No reply").splitlines()[0][:120] if msgs else "No reply"

            ok, res = await run_on_account(acc, _op)
            lines.append(f"- `{acc.label}`: {res}")
        await event.edit("**Spam Scan Results:**\n\n" + "\n".join(lines[:15]), buttons=back_to_pack(pid))

    elif act == "age":
        await event.edit("Checking account age...")
        lines = []
        for acc in pack.accounts:
            if acc.user_id == 0:
                async def _id(c):
                    me = await c.get_me()
                    acc.user_id = me.id
                    return me.id
                await run_on_account(acc, _id)
            est = estimate_account_age(acc.user_id) if acc.user_id else "Unknown"
            lines.append(f"- `{acc.label}` (`{acc.user_id}`): ~`{est}`")
        await event.edit("**Estimated Account Age:**\n\n" + "\n".join(lines[:20]), buttons=back_to_pack(pid))

    elif act == "dc":
        lines = []
        for acc in pack.accounts[:20]:
            ip, reg = DC_INFO.get(acc.dc_id, ("Unknown", f"DC{acc.dc_id}"))
            lines.append(f"- `{acc.label}`: **{reg}** (`{ip}:443`) [{acc.source_format}]")
        await event.edit("**Data Center Info:**\n\n" + "\n".join(lines), buttons=back_to_pack(pid))

    elif act == "otp":
        await event.edit("Fetching latest OTP from Telegram (`777000`)...")
        lines = []
        for acc in pack.accounts[:10]:
            async def _op(c):
                msgs = await c.get_messages(777000, limit=5)
                for m in msgs:
                    match = re.search(r"\b(\d{5})\b", m.raw_text or "")
                    if match:
                        ts = m.date.strftime("%H:%M:%S UTC")
                        return f"OTP: `{match.group(1)}` ({ts})"
                return "No 5-digit OTP found"

            ok, res = await run_on_account(acc, _op)
            lines.append(f"- `{acc.label}`: {res}")
        await event.edit(
            "**Latest OTP Results:**\n\n" + "\n".join(lines),
            buttons=[
                [Button.inline("Refresh OTP", f"p:{pid}:otp".encode())],
                [Button.inline("Back to Pack", f"p:{pid}:open".encode())],
            ],
        )

    elif act == "2fa":
        await event.edit(
            f"**2FA Settings — Pack #{pid}**\nChoose an action to apply:",
            buttons=[
                [Button.inline("Set New 2FA", f"p:{pid}:2fa_set".encode())],
                [Button.inline("Change 2FA", f"p:{pid}:2fa_change".encode())],
                [Button.inline("Remove 2FA", f"p:{pid}:2fa_remove".encode())],
                [Button.inline("Back to Pack", f"p:{pid}:open".encode())],
            ],
        )

    elif act == "2fa_set":
        user_states[uid] = {"action": "2fa_set_new", "pid": pid}
        await event.edit("Send the **new 2FA password** (optional hint: `NewPass | hint`), or `/cancel`:")

    elif act == "2fa_change":
        user_states[uid] = {"action": "2fa_change_old", "pid": pid}
        await event.edit("Send the **current 2FA password** first, or `/cancel`:")

    elif act == "2fa_remove":
        user_states[uid] = {"action": "2fa_remove_old", "pid": pid}
        await event.edit("Send the **current 2FA password** to disable 2FA, or `/cancel`:")

    elif act == "devices":
        await event.edit("Fetching active devices (first account in pack)...")
        acc = pack.accounts[0]

        async def _op(c):
            auths = await c(functions.account.GetAuthorizationsRequest())
            rows = [f"**Devices for `{acc.label}` ({len(auths.authorizations)}):**\n"]
            for i, a in enumerate(auths.authorizations[:12], 1):
                cur = " **(Current)**" if a.current else ""
                rows.append(f"{i}. `{a.device_model}` — {a.app_name} ({a.country}){cur}")
            return "\n".join(rows)

        ok, res = await run_on_account(acc, _op)
        await event.edit(
            str(res),
            buttons=[
                [Button.inline("Terminate Other Devices", f"p:{pid}:killdev".encode())],
                [Button.inline("Back to Pack", f"p:{pid}:open".encode())],
            ],
        )

    elif act == "killdev":
        await event.edit("Terminating other sessions...")
        results = []
        for acc in pack.accounts:
            ok, res = await run_on_account(acc, lambda c: c(functions.auth.ResetAuthorizationsRequest()))
            results.append(f"- `{acc.label}`: {'Terminated others' if ok else res}")
        await event.edit("**Device Reset Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif act == "markread":
        await event.edit("Marking unread chats as read...")
        results = []
        for acc in pack.accounts:
            async def _op(c):
                cnt = 0
                async for d in c.iter_dialogs(limit=40):
                    if d.unread_count > 0:
                        await c.send_read_acknowledge(d.entity)
                        cnt += 1
                return f"Marked {cnt} chat(s)"

            ok, res = await run_on_account(acc, _op)
            results.append(f"- `{acc.label}`: {res}")
        await event.edit("**Mark Read Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif act == "setname":
        user_states[uid] = {"action": "set_name", "pid": pid}
        await event.edit("Send new name (`FirstName LastName`), or `/cancel`:")

    elif act == "setbio":
        user_states[uid] = {"action": "set_bio", "pid": pid}
        await event.edit("Send new bio (max 70 chars) or `clear`, or `/cancel`:")

    elif act == "setuser":
        user_states[uid] = {"action": "set_user", "pid": pid}
        await event.edit("Send new username (without `@`) or `clear`, or `/cancel`:")

    elif act == "setpic":
        user_states[uid] = {"action": "set_pic", "pid": pid}
        await event.edit("Send a photo to set as profile picture, or `/cancel`:")

    elif act == "delpics":
        await event.edit("Deleting profile photos...")
        results = []
        for acc in pack.accounts:
            async def _op(c):
                photos = await c.get_profile_photos("me")
                if photos:
                    await c(functions.photos.DeletePhotosRequest(id=photos))
                return f"Deleted {len(photos)} photo(s)"

            ok, res = await run_on_account(acc, _op)
            results.append(f"- `{acc.label}`: {res}")
        await event.edit("**Delete Pics Results:**\n" + "\n".join(results), buttons=back_to_pack(pid))

    elif act == "rename":
        user_states[uid] = {"action": "rename_pack", "pid": pid}
        await event.edit("Send the new name for this pack, or `/cancel`:")

    elif act == "split":
        if len(pack.accounts) < 2:
            await event.answer("Pack needs at least 2 accounts to split.", alert=True)
            return
        mid = len(pack.accounts) // 2
        p1 = create_pack(uid, f"{pack.name} (Part 1)", pack.accounts[:mid])
        p2 = create_pack(uid, f"{pack.name} (Part 2)", pack.accounts[mid:])
        await event.edit(
            f"Split into **Pack #{p1.pack_id}** ({len(p1.accounts)}) and **Pack #{p2.pack_id}** ({len(p2.accounts)}).",
            buttons=[[Button.inline("My Packs", b"my_packs")]],
        )

    elif act == "convert":
        await event.edit(
            "**Convert & Download `.session` ZIP**\nChoose the target library format:",
            buttons=[
                [Button.inline("Convert to Pyrogram / Kurigram (.zip)", f"p:{pid}:dl_kuri".encode())],
                [Button.inline("Convert to Telethon (.zip)", f"p:{pid}:dl_tele".encode())],
                [Button.inline("Back to Pack", f"p:{pid}:open".encode())],
            ],
        )

    elif act in ("download", "dl_kuri", "dl_tele"):
        target = "pyrogram_kurigram" if act == "dl_kuri" else "telethon"
        await event.edit(f"Exporting `{target}` `.session` archive...")
        with tempfile.TemporaryDirectory() as td:
            zpath = os.path.join(td, f"pack_{pid}_{target}.zip")
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
                for idx, acc in enumerate(pack.accounts, 1):
                    spath = os.path.join(td, f"{acc.label}_{idx}.session")
                    if target == "pyrogram_kurigram":
                        acc.write_pyrogram_kurigram_sqlite(spath, API_ID)
                    else:
                        acc.write_telethon_sqlite(spath)
                    zf.write(spath, os.path.basename(spath))
            await bot.send_file(event.chat_id, zpath, caption=f"Exported **Pack #{pid}** ({target})")
        await event.edit(pack_text(pack), buttons=pack_buttons(pid))

    elif act == "export":
        lines = []
        for acc in pack.accounts[:5]:
            lines.append(
                f"**{acc.label}**\n"
                f"- Telethon:\n`{acc.to_telethon_string()}`\n"
                f"- Pyrogram / Kurigram:\n`{acc.to_pyrogram_kurigram_string(API_ID)}`\n"
                f"- Hex:\n`{acc.to_hex_key()}`\n"
            )
        text_out = "\n".join(lines)
        if len(text_out) > 3800:
            buf = io.BytesIO(text_out.encode("utf-8"))
            buf.name = f"pack_{pid}_strings.txt"
            await bot.send_file(event.chat_id, buf, caption=f"Exported Strings / Hex for Pack #{pid}")
            await event.edit(pack_text(pack), buttons=pack_buttons(pid))
        else:
            await event.edit(text_out, buttons=back_to_pack(pid))


def main():
    print("Starting Session Manager Bot...")
    bot.start(bot_token=BOT_TOKEN)
    print("Bot is running.")
    bot.run_until_disconnected()


if __name__ == "__main__":
    main()
