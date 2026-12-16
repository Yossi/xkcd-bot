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

The old single-user format ({"last_sent": N}) is migrated automatically.
Everything runs on one asyncio thread, so no locking is needed.
"""

import json
import os

APPROVED = "approved"
PENDING = "pending"
REJECTED = "rejected"


class Store:
    def __init__(self, path):
        self.path = path
        self.users = {}  # int user id -> record dict
        self.latest_seen = None
        self._legacy_last_sent = None
        self._load()

    def _load(self):
        try:
            with open(self.path) as f:
                raw = json.load(f)
        except FileNotFoundError:
            return
        self.latest_seen = raw.get("latest_seen")
        self._legacy_last_sent = raw.get("last_sent")
        for uid, rec in raw.get("users", {}).items():
            self.users[int(uid)] = rec

    def save(self):
        data = {
            "latest_seen": self.latest_seen,
            "users": {str(uid): rec for uid, rec in self.users.items()},
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.path)

    def ensure_admin(self, admin_id):
        """Make sure the admin exists as an approved user (migrating old state)."""
        rec = self.users.get(admin_id)
        if rec is None:
            rec = {
                "name": "Admin",
                "username": None,
                "status": APPROVED,
                "active": True,
                "paused": False,
                # None => seeded from the latest comic on the first check.
                "last_sent": self._legacy_last_sent,
            }
            self.users[admin_id] = rec
            self.save()
        elif rec.get("status") != APPROVED:
            rec["status"] = APPROVED
            self.save()

    def add_pending(self, uid, name, username):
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

    def pending_count(self):
        return sum(1 for r in self.users.values() if r.get("status") == PENDING)


def deliverable(rec):
    """Should this user get new comics pushed to them?"""
    return rec.get("status") == APPROVED and rec.get("active", True) and not rec.get("paused")
