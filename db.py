"""
Persistent MongoDB storage for Session Manager Bot (users + session packs).
Uses a dedicated database (default: session_manager_bot) so it stays cleanly
separated from telegram_tagall_bot. Falls back to in-memory mode if MONGO_URI is unset.
"""

import time
from typing import Dict, List, Optional, Tuple

try:
    from pymongo import MongoClient
except ImportError:
    MongoClient = None

try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None

from session_core import AccountSession, SessionPack


class BotStorage:
    def __init__(self, mongo_uri: str = "", db_name: str = "session_manager_bot", fernet_key: str = ""):
        self.mongo_uri = mongo_uri.strip()
        self.db_name = db_name.strip() or "session_manager_bot"
        self._fernet = None
        if fernet_key and Fernet:
            try:
                self._fernet = Fernet(fernet_key.strip().encode("utf-8"))
            except Exception:
                self._fernet = None

        self.client = None
        self.db = None
        self.enabled = False

        # In-memory cache (also used as fallback when MongoDB is not configured)
        self.packs: Dict[int, Dict[int, SessionPack]] = {}
        self.counters: Dict[int, int] = {}
        self._users: set = set()
        self._settings: dict = {}

        if self.mongo_uri and MongoClient:
            try:
                self.client = MongoClient(self.mongo_uri, serverSelectionTimeoutMS=6000)
                self.client.admin.command("ping")
                self.db = self.client[self.db_name]
                self.db["packs"].create_index([("owner_uid", 1), ("pack_id", 1)], unique=True)
                self.db["users"].create_index("user_id", unique=True)
                self.enabled = True
                print(f"[MongoDB] Connected to database: {self.db_name}")
            except Exception as e:
                print(f"[MongoDB] Connection failed (using in-memory fallback): {e}")
                self.enabled = False

    # ---- Auth Key Encryption Helpers ----
    def _encode_key(self, auth_key: bytes) -> str:
        hex_str = auth_key.hex()
        if self._fernet:
            return "enc:" + self._fernet.encrypt(hex_str.encode("utf-8")).decode("utf-8")
        return hex_str

    def _decode_key(self, stored: str) -> Optional[bytes]:
        try:
            if stored.startswith("enc:"):
                if not self._fernet:
                    return None
                hex_str = self._fernet.decrypt(stored[4:].encode("utf-8")).decode("utf-8")
                return bytes.fromhex(hex_str)
            return bytes.fromhex(stored)
        except Exception:
            return None

    def _serialize_pack(self, uid: int, pack: SessionPack) -> dict:
        return {
            "owner_uid": uid,
            "pack_id": pack.pack_id,
            "name": pack.name,
            "updated_at": int(time.time()),
            "accounts": [
                {
                    "dc_id": a.dc_id,
                    "auth_key": self._encode_key(a.auth_key),
                    "source_format": a.source_format,
                    "label": a.label,
                    "user_id": a.user_id,
                    "is_bot": a.is_bot,
                    "phone": a.phone,
                    "username": a.username,
                    "full_name": a.full_name,
                }
                for a in pack.accounts
            ],
        }

    def _deserialize_pack(self, doc: dict) -> SessionPack:
        accounts: List[AccountSession] = []
        for item in doc.get("accounts", []):
            key = self._decode_key(item.get("auth_key", ""))
            if not key or len(key) != 256:
                continue
            accounts.append(
                AccountSession(
                    dc_id=int(item["dc_id"]),
                    auth_key=key,
                    source_format=str(item.get("source_format", "UNKNOWN")),
                    label=str(item.get("label", "account")),
                    user_id=int(item.get("user_id", 0)),
                    is_bot=bool(item.get("is_bot", False)),
                    phone=str(item.get("phone", "")),
                    username=str(item.get("username", "")),
                    full_name=str(item.get("full_name", "")),
                )
            )
        return SessionPack(
            pack_id=int(doc["pack_id"]),
            name=str(doc.get("name", f"Pack #{doc['pack_id']}")),
            accounts=accounts,
        )

    # ---- User Tracking ----
    def touch_user(self, uid: int, username: str = "", first_name: str = "") -> None:
        self._users.add(uid)
        if not self.enabled:
            return
        now = int(time.time())
        try:
            self.db["users"].update_one(
                {"user_id": uid},
                {
                    "$set": {"username": username or "", "first_name": first_name or "", "last_seen": now},
                    "$setOnInsert": {"joined_at": now},
                },
                upsert=True,
            )
        except Exception as e:
            print(f"[MongoDB] touch_user error: {e}")

    def get_stats(self) -> Tuple[int, int, int]:
        """Returns (total_users, total_packs, total_accounts)."""
        if self.enabled:
            try:
                u_cnt = self.db["users"].count_documents({})
                p_cnt = self.db["packs"].count_documents({})
                pipeline = [{"$project": {"n": {"$size": "$accounts"}}}, {"$group": {"_id": None, "t": {"$sum": "$n"}}}]
                agg = list(self.db["packs"].aggregate(pipeline))
                a_cnt = agg[0]["t"] if agg else 0
                return u_cnt, p_cnt, a_cnt
            except Exception:
                pass
        p_cnt = sum(len(v) for v in self.packs.values())
        a_cnt = sum(len(p.accounts) for v in self.packs.values() for p in v.values())
        return len(self.packs), p_cnt, a_cnt

    # ---- Pack CRUD ----
    def _ensure_loaded(self, uid: int) -> None:
        if uid in self.packs or not self.enabled:
            return
        self.packs[uid] = {}
        max_id = 0
        try:
            for doc in self.db["packs"].find({"owner_uid": uid}):
                pack = self._deserialize_pack(doc)
                self.packs[uid][pack.pack_id] = pack
                if pack.pack_id > max_id:
                    max_id = pack.pack_id
        except Exception as e:
            print(f"[MongoDB] load packs error: {e}")
        self.counters[uid] = max(self.counters.get(uid, 0), max_id)

    def list_packs(self, uid: int) -> Dict[int, SessionPack]:
        self._ensure_loaded(uid)
        return self.packs.get(uid, {})

    def get_pack(self, uid: int, pid: int) -> Optional[SessionPack]:
        self._ensure_loaded(uid)
        return self.packs.get(uid, {}).get(pid)

    def create_pack(self, uid: int, name: str, accounts: List[AccountSession]) -> SessionPack:
        self._ensure_loaded(uid)
        pid = self.counters.get(uid, 0) + 1
        self.counters[uid] = pid
        pack = SessionPack(pack_id=pid, name=name, accounts=accounts)
        self.packs.setdefault(uid, {})[pid] = pack
        self.save_pack(uid, pack)
        return pack

    def save_pack(self, uid: int, pack: SessionPack) -> None:
        self.packs.setdefault(uid, {})[pack.pack_id] = pack
        if not self.enabled:
            return
        try:
            self.db["packs"].replace_one(
                {"owner_uid": uid, "pack_id": pack.pack_id},
                self._serialize_pack(uid, pack),
                upsert=True,
            )
        except Exception as e:
            print(f"[MongoDB] save_pack error: {e}")

    def delete_pack(self, uid: int, pid: int) -> None:
        self._ensure_loaded(uid)
        self.packs.get(uid, {}).pop(pid, None)
        if not self.enabled:
            return
        try:
            self.db["packs"].delete_one({"owner_uid": uid, "pack_id": pid})
        except Exception as e:
            print(f"[MongoDB] delete_pack error: {e}")

    def get_all_user_ids(self) -> List[int]:
        if self.enabled:
            try:
                return [int(d["user_id"]) for d in self.db["users"].find({}, {"user_id": 1})]
            except Exception as e:
                print(f"[MongoDB] get_all_user_ids error: {e}")
        return list(self._users | set(self.packs.keys()))

    def get_setting(self, key: str, default=None):
        if key in self._settings:
            return self._settings[key]
        if self.enabled:
            try:
                doc = self.db["settings"].find_one({"_id": key})
                if doc and "value" in doc:
                    self._settings[key] = doc["value"]
                    return doc["value"]
            except Exception as e:
                print(f"[MongoDB] get_setting error: {e}")
        return default

    def set_setting(self, key: str, value) -> None:
        self._settings[key] = value
        if not self.enabled:
            return
        try:
            self.db["settings"].update_one(
                {"_id": key},
                {"$set": {"value": value, "updated_at": int(time.time())}},
                upsert=True,
            )
        except Exception as e:
            print(f"[MongoDB] set_setting error: {e}")
