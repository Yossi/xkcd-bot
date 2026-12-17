"""Tiny JSON-file persistence for users and delivery progress.

File format:
{
  "latest_seen": 3000,
  "users": {
    "123456789": {
      "name": "Yossi", "username": "yossi",
      "status": "approved",      # approved | pending | rejected
      "active": true,            # false once the user has blocked the bot
      "paused": false,           # /pause
      "last_sent": 3000          # last comic number delivered to this user
    }
  }
}

Everything runs on one asyncio thread, so no locking is needed.
"""

import json
import os
from typing import NotRequired, TypedDict

APPROVED = "approved"
PENDING = "pending"
REJECTED = "rejected"


class UserRecord(TypedDict):
    name: str
    username: str | None
    status: str  # APPROVED | PENDING | REJECTED
    active: bool  # False once the user has blocked the bot
    paused: bool  # /pause
    last_sent: int | None  # last comic delivered; None until first seeded
    cursor: NotRequired[int | None]  # last comic the user saw, for /prev and /next


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        self.users: dict[int, UserRecord] = {}
        self.latest_seen: int | None = None
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path) as f:
                raw = json.load(f)
        except FileNotFoundError:
            return
        self.latest_seen = raw.get("latest_seen")
        for uid, rec in raw.get("users", {}).items():
            self.users[int(uid)] = rec

    def save(self) -> None:
        data = {
            "latest_seen": self.latest_seen,
            "users": {str(uid): rec for uid, rec in self.users.items()},
        }
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.path)

    def ensure_admin(self, admin_id: int) -> None:
        """Make sure the admin exists as an approved user."""
        rec = self.users.get(admin_id)
        if rec is None:
            rec = {
                "name": "Admin",
                "username": None,
                "status": APPROVED,
                "active": True,
                "paused": False,
                # None => seeded from the latest comic on the first check.
                "last_sent": None,
            }
            self.users[admin_id] = rec
            self.save()
        elif rec.get("status") != APPROVED:
            rec["status"] = APPROVED
            self.save()

    def add_pending(self, uid: int, name: str, username: str | None) -> UserRecord:
        self.users[uid] = {
            "name": name,
            "username": username,
            "status": PENDING,
            "active": True,
            "paused": False,
            "last_sent": None,
        }
        self.save()
        return self.users[uid]

    def pending_count(self) -> int:
        return sum(1 for r in self.users.values() if r.get("status") == PENDING)


def deliverable(rec: UserRecord) -> bool:
    """Should this user get new comics pushed to them?"""
    return rec.get("status") == APPROVED and rec.get("active", True) and not rec.get("paused")
