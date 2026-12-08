# Telegram Session Manager Bot (Telethon, Pyrogram & Kurigram)

A clean, GitHub-ready Telegram bot for managing your own **Telethon**, **Pyrogram**, and **Kurigram** sessions in private DM.

> **Why `kurigram` instead of both `pyrogram` and `kurigram` in `requirements.txt`?**
> `kurigram` is the actively maintained drop-in fork of `pyrogram` and installs directly under the `pyrogram` module name (`from pyrogram import Client`). Installing both packages together causes pip to overwrite one with the other—so `kurigram` alone provides full native support for both **Kurigram** and **Pyrogram** sessions.

## Features
- **Multi-Format Input:** Paste Telethon, Pyrogram, or Kurigram session strings (single or bulk), `dc:hex` keys, raw `.session` SQLite files, `.json` session descriptors, or `.zip` multi-session packs.
- **In-Bot Session Creation:** Create new **Telethon** sessions, **Pyrogram / Kurigram** sessions (via phone + OTP + 2FA), or **Login via QR**.
- **Multi-Session Packs (`My Packs`):** Manage multiple loaded packs, rename or split packs.
- **Account Tools:**
  - **Verify** (active status, User ID, 2FA status)
  - **Fetch OTP** (latest 5-digit login code from `777000` with Refresh)
  - **TwoFA** (set, change, or remove 2FA password)
  - **Spam Scan** (`@SpamBot` check)
  - **Check Age** (estimated account creation period)
  - **DC Info**, **Devices** (view & terminate other sessions), **Mark Read**
  - **Profile Editor** (Set Name, Set Bio, Set Username, Change Pic, Delete Pics)
- **Convert & Export:** Convert between **Telethon** and **Pyrogram / Kurigram** `.session` `.zip` archives, or export Session Strings & Hex Auth Keys.

## Setup

```bash
git clone <your-repo-url>
cd session-manager-bot
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your API_ID, API_HASH, and BOT_TOKEN
python3 bot.py
```
