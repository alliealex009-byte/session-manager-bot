"""
Core session parser, converter, SQLite/JSON/ZIP loader, and exporter
for Telethon, Pyrogram, Kurigram, and Hex Auth Keys.
"""

import base64
import ipaddress
import json
import os
import sqlite3
import struct
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from typing import List, Optional

DC_INFO = {
    1: ("149.154.175.53", "DC1 - Miami, US"),
    2: ("149.154.167.51", "DC2 - Amsterdam, NL"),
    3: ("149.154.175.100", "DC3 - Miami, US"),
    4: ("149.154.167.91", "DC4 - Amsterdam, NL"),
    5: ("91.108.56.130", "DC5 - Singapore, SG"),
}


@dataclass
class AccountSession:
    dc_id: int
    auth_key: bytes
    source_format: str  # TELETHON, PYROGRAM, KURIGRAM, HEX, JSON, etc.
    label: str = "account"
    user_id: int = 0
    is_bot: bool = False
    phone: str = ""
    username: str = ""

    def to_telethon_string(self) -> str:
        ip_str = DC_INFO.get(self.dc_id, DC_INFO[2])[0]
        ip_bytes = ipaddress.ip_address(ip_str).packed
        raw = struct.pack(">B4sH256s", self.dc_id, ip_bytes, 443, self.auth_key)
        return "1" + base64.urlsafe_b64encode(raw).decode("ascii")

    def to_pyrogram_kurigram_string(self, api_id: int) -> str:
        """Pyrogram v2 and Kurigram share the same 271-byte packed session string."""
        raw = struct.pack(
            ">BI?256sQ?",
            self.dc_id,
            api_id,
            False,
            self.auth_key,
            self.user_id,
            self.is_bot,
        )
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def to_hex_key(self) -> str:
        return f"{self.dc_id}:{self.auth_key.hex()}"

    def write_telethon_sqlite(self, path: str) -> None:
        ip_str = DC_INFO.get(self.dc_id, DC_INFO[2])[0]
        conn = sqlite3.connect(path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE version (version INTEGER PRIMARY KEY)")
        cur.execute("INSERT INTO version VALUES (7)")
        cur.execute(
            "CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, server_address TEXT, port INTEGER, auth_key BLOB, takeout_id INTEGER)"
        )
        cur.execute(
            "INSERT INTO sessions VALUES (?, ?, 443, ?, NULL)",
            (self.dc_id, ip_str, self.auth_key),
        )
        cur.execute(
            "CREATE TABLE entities (id INTEGER PRIMARY KEY, hash INTEGER NOT NULL, username TEXT, phone INTEGER, name TEXT, date INTEGER)"
        )
        cur.execute(
            "CREATE TABLE sent_files (md5_digest BLOB, file_size INTEGER, type INTEGER, id INTEGER, hash INTEGER, PRIMARY KEY(md5_digest, file_size, type))"
        )
        cur.execute(
            "CREATE TABLE update_state (id INTEGER PRIMARY KEY, pts INTEGER, qts INTEGER, date INTEGER, seq INTEGER)"
        )
        conn.commit()
        conn.close()

    def write_pyrogram_kurigram_sqlite(self, path: str, api_id: int) -> None:
        conn = sqlite3.connect(path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE version (number INTEGER PRIMARY KEY)")
        cur.execute("INSERT INTO version VALUES (3)")
        cur.execute(
            "CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, api_id INTEGER, test_mode INTEGER, auth_key BLOB, date INTEGER NOT NULL, user_id INTEGER, is_bot INTEGER)"
        )
        cur.execute(
            "INSERT INTO sessions VALUES (?, ?, 0, ?, ?, ?, ?)",
            (
                self.dc_id,
                api_id,
                self.auth_key,
                int(time.time()),
                self.user_id,
                int(self.is_bot),
            ),
        )
        cur.execute(
            "CREATE TABLE peers (id INTEGER PRIMARY KEY, access_hash INTEGER, type INTEGER NOT NULL, username TEXT, phone_number TEXT, last_update_on INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
        conn.close()


@dataclass
class SessionPack:
    pack_id: int
    name: str
    accounts: List[AccountSession] = field(default_factory=list)

    @property
    def format_summary(self) -> str:
        fmts = {a.source_format.split(" ")[0] for a in self.accounts}
        if not fmts:
            return "EMPTY"
        return next(iter(fmts)) if len(fmts) == 1 else "MIXED"


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def parse_session_string(text: str, label: str = "session") -> Optional[AccountSession]:
    """Auto-detect Telethon, Pyrogram (v1/v2), Kurigram, or DC:HEX session string."""
    s = text.strip()
    if not s or " " in s or "\n" in s:
        return None

    # 1. Raw DC:HEX (e.g. "2:<512-hex-chars>")
    if ":" in s:
        parts = s.split(":", 1)
        if parts[0].isdigit() and len(parts[1]) == 512:
            try:
                dc_id = int(parts[0])
                auth_key = bytes.fromhex(parts[1])
                if dc_id in DC_INFO and len(auth_key) == 256:
                    return AccountSession(dc_id, auth_key, "HEX", label=label)
            except ValueError:
                return None

    # 2. Telethon StringSession v1
    if s.startswith("1") and len(s) >= 340:
        try:
            raw = _b64url_decode(s[1:])
            if len(raw) == 263:
                dc_id, _ip, _port, auth_key = struct.unpack(">B4sH256s", raw)
                if dc_id in DC_INFO:
                    return AccountSession(dc_id, auth_key, "TELETHON", label=label)
            elif len(raw) == 275:
                dc_id, _ip, _port, auth_key = struct.unpack(">B16sH256s", raw)
                if dc_id in DC_INFO:
                    return AccountSession(dc_id, auth_key, "TELETHON", label=label)
        except Exception:
            pass

    # 3. Pyrogram / Kurigram StringSession
    if len(s) >= 340:
        try:
            raw = _b64url_decode(s)
            if len(raw) == 271:
                dc_id, _api_id, _test, auth_key, user_id, is_bot = struct.unpack(
                    ">BI?256sQ?", raw
                )
                if dc_id in DC_INFO:
                    return AccountSession(
                        dc_id, auth_key, "PYROGRAM/KURIGRAM", label=label, user_id=user_id, is_bot=is_bot
                    )
            elif len(raw) == 267:
                dc_id, _test, auth_key, user_id, is_bot = struct.unpack(">B?256sQ?", raw)
                if dc_id in DC_INFO:
                    return AccountSession(
                        dc_id, auth_key, "PYROGRAM", label=label, user_id=user_id, is_bot=is_bot
                    )
            elif len(raw) == 263:
                dc_id, _test, auth_key, user_id, is_bot = struct.unpack(">B?256sI?", raw)
                if dc_id in DC_INFO:
                    return AccountSession(
                        dc_id, auth_key, "PYROGRAM", label=label, user_id=user_id, is_bot=is_bot
                    )
        except Exception:
            pass

    return None


def parse_sqlite_session(file_path: str) -> Optional[AccountSession]:
    """Read dc_id & auth_key from a Telethon, Pyrogram, or Kurigram .session file."""
    conn = None
    try:
        conn = sqlite3.connect(file_path)
        cur = conn.cursor()
        cols = [row[1] for row in cur.execute("PRAGMA table_info(sessions)").fetchall()]
        if "dc_id" not in cols or "auth_key" not in cols:
            return None
        row = cur.execute("SELECT dc_id, auth_key FROM sessions LIMIT 1").fetchone()
        if not row or not row[1] or len(row[1]) != 256:
            return None
        dc_id, auth_key = int(row[0]), bytes(row[1])
        label = os.path.splitext(os.path.basename(file_path))[0]
        fmt = "TELETHON" if "server_address" in cols else "PYROGRAM/KURIGRAM"
        return AccountSession(dc_id, auth_key, fmt, label=label)
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def parse_json_descriptor(file_path: str) -> Optional[AccountSession]:
    """Read a JSON descriptor containing session_string or dc_id + auth_key."""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None

        label = str(data.get("phone") or os.path.splitext(os.path.basename(file_path))[0])

        for key in ("session_string", "string_session", "session"):
            val = data.get(key)
            if isinstance(val, str):
                parsed = parse_session_string(val, label=label)
                if parsed:
                    return parsed

        dc_id = data.get("dc_id") or data.get("dc")
        raw_key = data.get("auth_key") or data.get("auth_key_hex")
        if dc_id and isinstance(raw_key, str):
            dc_int = int(dc_id)
            if len(raw_key) == 512:
                auth_key = bytes.fromhex(raw_key)
            else:
                auth_key = _b64url_decode(raw_key)
            if dc_int in DC_INFO and len(auth_key) == 256:
                return AccountSession(dc_int, auth_key, "JSON", label=label, phone=str(data.get("phone", "")))
    except Exception:
        return None
    return None


def load_zip_sessions(zip_path: str) -> List[AccountSession]:
    """Extract all valid .session and .json session files from a .zip archive."""
    found: List[AccountSession] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                low = member.lower()
                if member.startswith("__MACOSX") or member.endswith("/"):
                    continue
                if low.endswith(".session"):
                    out = zf.extract(member, tmpdir)
                    acc = parse_sqlite_session(out)
                    if acc:
                        found.append(acc)
                elif low.endswith(".json"):
                    out = zf.extract(member, tmpdir)
                    acc = parse_json_descriptor(out)
                    if acc:
                        found.append(acc)
    return found


def estimate_account_age(user_id: int) -> str:
    """Rough estimate of Telegram account creation period based on numeric User ID."""
    milestones = [
        (100_000_000, "2013 – 2015"),
        (300_000_000, "2016 – 2017"),
        (700_000_000, "2018 – 2019"),
        (1_200_000_000, "2020"),
        (2_000_000_000, "2021"),
        (5_500_000_000, "2022"),
        (6_500_000_000, "2023"),
        (7_500_000_000, "2024"),
        (8_200_000_000, "2025+"),
    ]
    for limit, period in milestones:
        if user_id < limit:
            return period
    return "2026+"
