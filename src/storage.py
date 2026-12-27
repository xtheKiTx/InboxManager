"""SQLite storage for mailbox accounts and per-account sender keywords.

Passwords are stored encrypted (see crypto.Cipher). Everything else is plain.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .crypto import Cipher

# Known IMAP endpoints for popular German (and a few global) providers.
PROVIDERS: dict[str, tuple[str, int]] = {
    "t-online.de": ("secureimap.t-online.de", 993),
    "web.de": ("imap.web.de", 993),
    "gmx.de": ("imap.gmx.net", 993),
    "gmx.net": ("imap.gmx.net", 993),
    "freenet.de": ("mx.freenet.de", 993),
    "mail.de": ("imap.mail.de", 993),
    "gmail.com": ("imap.gmail.com", 993),
    "googlemail.com": ("imap.gmail.com", 993),
    "outlook.com": ("outlook.office365.com", 993),
    "hotmail.com": ("outlook.office365.com", 993),
    "yahoo.com": ("imap.mail.yahoo.com", 993),
}


def guess_imap(email: str) -> tuple[str, int] | None:
    """Built-in providers only (SSL). Kept for callers that don't need the directory."""
    domain = email.split("@", 1)[-1].lower()
    return PROVIDERS.get(domain)


def _email_domain(email: str) -> str:
    return email.split("@", 1)[-1].strip().lower()


@dataclass
class Account:
    id: int
    email: str
    password: str          # decrypted, ready to use
    imap_host: str
    imap_port: int
    enabled: bool
    delete_mode: str
    label: str
    keywords: list[str]                    # per-account extra keywords
    proxy: str = ""                        # legacy free-text proxy pin ("" = none)
    proxy_id: int | None = None            # pinned inventory proxy id (None = auto spread)
    filter_id: int | None = None
    filter_name: str | None = None
    filter_senders: list[str] = field(default_factory=list)
    owner_id: int = 0                      # users.id of the mailbox owner (0 = unassigned)
    owner_tg: int = 0                      # owner's Telegram id — where notices are sent
    security: str = "ssl"                  # IMAP transport: "ssl" (993) | "starttls" (143)

    @property
    def match_patterns(self) -> list[str]:
        """What the worker matches on: filter senders + extra keywords.
        Empty list => forward everything (handled downstream)."""
        out: list[str] = []
        for p in [*self.filter_senders, *self.keywords]:
            if p not in out:
                out.append(p)
        return out


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id       INTEGER UNIQUE NOT NULL,
    role        TEXT NOT NULL DEFAULT 'partner',   -- 'admin' | 'partner'
    status      TEXT NOT NULL DEFAULT 'pending',   -- 'pending' | 'active' | 'blocked'
    name        TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0,
    approved_at INTEGER
);
CREATE TABLE IF NOT EXISTS accounts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    email        TEXT UNIQUE NOT NULL,
    password_enc TEXT NOT NULL,
    imap_host    TEXT NOT NULL,
    imap_port    INTEGER NOT NULL DEFAULT 993,
    enabled      INTEGER NOT NULL DEFAULT 1,
    delete_mode  TEXT NOT NULL DEFAULT 'trash',
    label        TEXT NOT NULL DEFAULT '',
    proxy        TEXT NOT NULL DEFAULT '',
    owner_id     INTEGER,
    proxy_id     INTEGER,
    security     TEXT NOT NULL DEFAULT 'ssl'
);
CREATE TABLE IF NOT EXISTS keywords (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    pattern    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS traffic (
    day        TEXT NOT NULL,
    email      TEXT NOT NULL,
    bytes_down INTEGER NOT NULL DEFAULT 0,
    bytes_up   INTEGER NOT NULL DEFAULT 0,
    emails     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, email)
);
CREATE TABLE IF NOT EXISTS proxies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    host         TEXT NOT NULL,
    port         INTEGER NOT NULL,
    user         TEXT NOT NULL DEFAULT '',
    password_enc TEXT NOT NULL DEFAULT '',
    owner_id     INTEGER,
    label        TEXT NOT NULL DEFAULT '',
    last_status  TEXT NOT NULL DEFAULT '',
    last_checked TEXT NOT NULL DEFAULT '',
    UNIQUE (host, port, user)
);
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Shared directory of IMAP endpoints by domain, grown as unknown providers are added
-- (admin-managed; partners contribute during add). Global, not per-owner.
CREATE TABLE IF NOT EXISTS imap_servers (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    domain    TEXT UNIQUE NOT NULL,
    host      TEXT NOT NULL,
    port      INTEGER NOT NULL DEFAULT 993,
    security  TEXT NOT NULL DEFAULT 'ssl',
    added_by  INTEGER,
    added_at  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS filters (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL,
    owner_id INTEGER
);
CREATE TABLE IF NOT EXISTS filter_senders (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    filter_id INTEGER NOT NULL REFERENCES filters(id) ON DELETE CASCADE,
    pattern   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS emails (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT NOT NULL,
    uid         TEXT NOT NULL DEFAULT '',
    from_addr   TEXT NOT NULL DEFAULT '',
    subject     TEXT NOT NULL DEFAULT '',
    date_str    TEXT NOT NULL DEFAULT '',
    html_path   TEXT NOT NULL DEFAULT '',
    received_at INTEGER NOT NULL,
    sent        INTEGER NOT NULL DEFAULT 0,
    owner_tg    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_emails_email ON emails(email, received_at);
CREATE TABLE IF NOT EXISTS archived_accounts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT NOT NULL,
    snapshot    TEXT NOT NULL,
    archived_at INTEGER NOT NULL,
    owner_id    INTEGER
);
"""


class Storage:
    def __init__(self, db_path: str | Path, cipher: Cipher) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cipher = cipher
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        cols = [r["name"] for r in self._conn.execute("PRAGMA table_info(accounts)")]
        if "filter_id" not in cols:
            self._conn.execute("ALTER TABLE accounts ADD COLUMN filter_id INTEGER")
            self._conn.commit()
        if "proxy" not in cols:
            self._conn.execute("ALTER TABLE accounts ADD COLUMN proxy TEXT NOT NULL DEFAULT ''")
            self._conn.commit()
        ecols = [r["name"] for r in self._conn.execute("PRAGMA table_info(emails)")]
        if "sent" not in ecols:
            # New "delivered to Telegram" flag. Mail is now saved+deleted from the
            # mailbox first and delivered afterwards (a background resender retries
            # sent=0). Existing history predates this and is already in Telegram, so
            # mark it all sent=1 — otherwise the resender would re-forward all of it.
            self._conn.execute("ALTER TABLE emails ADD COLUMN sent INTEGER NOT NULL DEFAULT 0")
            self._conn.execute("UPDATE emails SET sent = 1")
            self._conn.commit()

        # ---- multi-tenant: owner columns + per-owner filters ----
        # accounts.owner_id / archived_accounts.owner_id stay NULL until ensure_admin()
        # claims the orphans for the primary admin, so a single-user DB simply becomes
        # that admin's. emails.owner_tg routes a notice to the owner; legacy rows (0)
        # fall back to the admin ids in the worker.
        if "owner_id" not in cols:
            self._conn.execute("ALTER TABLE accounts ADD COLUMN owner_id INTEGER")
            self._conn.commit()
        if "owner_tg" not in ecols:
            self._conn.execute("ALTER TABLE emails ADD COLUMN owner_tg INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        acols = [r["name"] for r in self._conn.execute("PRAGMA table_info(archived_accounts)")]
        if "owner_id" not in acols:
            self._conn.execute("ALTER TABLE archived_accounts ADD COLUMN owner_id INTEGER")
            self._conn.commit()

        # Per-mailbox inventory-proxy pin, and a per-owner proxy inventory. Existing
        # proxies (from the old web-GUI) are ownerless until ensure_admin() claims them.
        if "proxy_id" not in cols:
            self._conn.execute("ALTER TABLE accounts ADD COLUMN proxy_id INTEGER")
            self._conn.commit()
        if "security" not in cols:
            self._conn.execute(
                "ALTER TABLE accounts ADD COLUMN security TEXT NOT NULL DEFAULT 'ssl'"
            )
            self._conn.commit()
        pcols = [r["name"] for r in self._conn.execute("PRAGMA table_info(proxies)")]
        if "owner_id" not in pcols:
            self._conn.execute("ALTER TABLE proxies ADD COLUMN owner_id INTEGER")
            self._conn.commit()
        if "label" not in pcols:
            self._conn.execute("ALTER TABLE proxies ADD COLUMN label TEXT NOT NULL DEFAULT ''")
            self._conn.commit()
        if "role" not in pcols:
            # Назначение прокси: 'mailbox' — обычный пул для подключения ящиков (и всё
            # легаси по умолчанию), 'invalid' — запасные IP только для перепроверки
            # проблемных ящиков (в обычный спред не попадают).
            self._conn.execute("ALTER TABLE proxies ADD COLUMN role TEXT NOT NULL DEFAULT 'mailbox'")
            self._conn.commit()

        # filters used to be UNIQUE(name) and global. Rebuild once to add owner_id and
        # drop the global-name constraint, so two partners may each have a "Клиенты".
        # Ids are preserved, so filter_senders.filter_id stays valid; FK enforcement is
        # off only for the table swap (standard SQLite rebuild).
        fcols = [r["name"] for r in self._conn.execute("PRAGMA table_info(filters)")]
        if "owner_id" not in fcols:
            self._conn.commit()
            self._conn.execute("PRAGMA foreign_keys=OFF")
            try:
                self._conn.executescript(
                    """
                    CREATE TABLE filters__new (
                        id       INTEGER PRIMARY KEY AUTOINCREMENT,
                        name     TEXT NOT NULL,
                        owner_id INTEGER
                    );
                    INSERT INTO filters__new (id, name, owner_id)
                        SELECT id, name, NULL FROM filters;
                    DROP TABLE filters;
                    ALTER TABLE filters__new RENAME TO filters;
                    """
                )
                self._conn.commit()
            finally:
                self._conn.execute("PRAGMA foreign_keys=ON")

    # ---- users (admins + partners) -------------------------------------
    @staticmethod
    def _user_dict(r: sqlite3.Row) -> dict:
        return {
            "id": r["id"], "tg_id": r["tg_id"], "role": r["role"],
            "status": r["status"], "name": r["name"],
            "created_at": r["created_at"], "approved_at": r["approved_at"],
        }

    def ensure_admin(self, tg_id: int, name: str = "", claim_orphans: bool = False) -> int:
        """Make sure this Telegram id is an active admin, and return its users.id.
        For the primary admin (claim_orphans=True) any mailbox/filter left ownerless by
        the migration becomes theirs, so a previously single-user bot keeps working."""
        now = int(datetime.now().timestamp())
        row = self._conn.execute("SELECT * FROM users WHERE tg_id = ?", (int(tg_id),)).fetchone()
        if row:
            self._conn.execute(
                "UPDATE users SET role='admin', status='active', approved_at=COALESCE(approved_at, ?) "
                "WHERE tg_id = ?",
                (now, int(tg_id)),
            )
            uid = row["id"]
        else:
            cur = self._conn.execute(
                "INSERT INTO users (tg_id, role, status, name, created_at, approved_at) "
                "VALUES (?, 'admin', 'active', ?, ?, ?)",
                (int(tg_id), name or "", now, now),
            )
            uid = int(cur.lastrowid)
        if claim_orphans:
            self._conn.execute("UPDATE accounts SET owner_id = ? WHERE owner_id IS NULL", (uid,))
            self._conn.execute("UPDATE filters SET owner_id = ? WHERE owner_id IS NULL", (uid,))
            self._conn.execute(
                "UPDATE archived_accounts SET owner_id = ? WHERE owner_id IS NULL", (uid,)
            )
            self._conn.execute("UPDATE proxies SET owner_id = ? WHERE owner_id IS NULL", (uid,))
            self._conn.execute(
                "UPDATE emails SET owner_tg = ? WHERE owner_tg = 0", (int(tg_id),)
            )
        self._conn.commit()
        return uid

    def get_user(self, tg_id: int) -> dict | None:
        r = self._conn.execute("SELECT * FROM users WHERE tg_id = ?", (int(tg_id),)).fetchone()
        return self._user_dict(r) if r else None

    def get_user_by_id(self, uid: int) -> dict | None:
        r = self._conn.execute("SELECT * FROM users WHERE id = ?", (int(uid),)).fetchone()
        return self._user_dict(r) if r else None

    def create_pending_user(self, tg_id: int, name: str = "") -> dict:
        """Register a brand-new user as a pending partner request. If the id already
        exists (any status), returns it unchanged — a repeat /start never resets state."""
        now = int(datetime.now().timestamp())
        self._conn.execute(
            "INSERT OR IGNORE INTO users (tg_id, role, status, name, created_at) "
            "VALUES (?, 'partner', 'pending', ?, ?)",
            (int(tg_id), name or "", now),
        )
        # keep the display name fresh even on a repeat start
        if name:
            self._conn.execute(
                "UPDATE users SET name = ? WHERE tg_id = ? AND name = ''", (name, int(tg_id))
            )
        self._conn.commit()
        return self.get_user(tg_id)

    def set_user_status(self, uid: int, status: str) -> bool:
        if status not in ("pending", "active", "blocked"):
            raise ValueError("bad status")
        approved = int(datetime.now().timestamp()) if status == "active" else None
        cur = self._conn.execute(
            "UPDATE users SET status = ?, approved_at = COALESCE(?, approved_at) WHERE id = ?",
            (status, approved, int(uid)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def list_users(self, role: str | None = None, status: str | None = None) -> list[dict]:
        q = "SELECT * FROM users"
        where, vals = [], []
        if role:
            where.append("role = ?"); vals.append(role)
        if status:
            where.append("status = ?"); vals.append(status)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY status, created_at"
        return [self._user_dict(r) for r in self._conn.execute(q, vals).fetchall()]

    def delete_user(self, uid: int) -> bool:
        """Remove a partner and everything they owned: mailboxes (+ their mail history,
        baselines), filters and archive entries. Admins cannot be deleted this way."""
        r = self._conn.execute("SELECT role FROM users WHERE id = ?", (int(uid),)).fetchone()
        if not r or r["role"] == "admin":
            return False
        emails = [
            x["email"] for x in self._conn.execute(
                "SELECT email FROM accounts WHERE owner_id = ?", (int(uid),)
            ).fetchall()
        ]
        for email in emails:
            self.delete_emails_for(email)
            self._clear_baselines(email)
        self._conn.execute("DELETE FROM accounts WHERE owner_id = ?", (int(uid),))
        self._conn.execute("DELETE FROM filters WHERE owner_id = ?", (int(uid),))
        self._conn.execute("DELETE FROM archived_accounts WHERE owner_id = ?", (int(uid),))
        self._conn.execute("DELETE FROM proxies WHERE owner_id = ?", (int(uid),))
        self._conn.execute("DELETE FROM users WHERE id = ?", (int(uid),))
        self._conn.commit()
        return True

    def count_accounts(self, owner_id: int) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE owner_id = ?", (int(owner_id),)
        ).fetchone()["c"]

    # ---- accounts -------------------------------------------------------
    def add_account(
        self,
        email: str,
        password: str,
        imap_host: str,
        imap_port: int = 993,
        delete_mode: str = "trash",
        label: str = "",
        owner_id: int | None = None,
        security: str = "ssl",
    ) -> None:
        self._conn.execute(
            "INSERT INTO accounts (email, password_enc, imap_host, imap_port, delete_mode, "
            "label, owner_id, security) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (email, self.cipher.encrypt(password), imap_host, imap_port, delete_mode, label,
             int(owner_id) if owner_id else None, security or "ssl"),
        )
        self._clear_baselines(email)  # leftovers of an earlier, deleted incarnation
        self._conn.commit()

    def remove_account(self, email: str) -> bool:
        cur = self._conn.execute("DELETE FROM accounts WHERE email = ?", (email,))
        self._clear_baselines(email)
        self._conn.commit()
        return cur.rowcount > 0

    def _clear_baselines(self, email: str) -> None:
        """Drop the UID watermarks of a mailbox (INBOX + per-folder ones). No commit."""
        esc = email.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        self._conn.execute(
            "DELETE FROM app_settings WHERE key = ? OR key LIKE ? ESCAPE '\\'",
            (f"baseline_{email}", f"baseline\\_{esc}\\_%"),
        )

    def set_baseline(self, email: str, uidvalidity: int, uidnext: int, only_if_missing: bool = False) -> None:
        """Start watching INBOX from this UID. Called right after the add-wizard's login
        test, so mail that arrives while the worker is still spinning up is caught
        instead of being treated as 'already there' by a later baseline."""
        if not uidnext:
            return
        key = f"baseline_{email}"
        if only_if_missing and self.get_setting(key) is not None:
            return
        self.set_setting(key, f"{uidvalidity}:{uidnext}")

    def set_enabled(self, email: str, enabled: bool) -> bool:
        cur = self._conn.execute(
            "UPDATE accounts SET enabled = ? WHERE email = ?", (1 if enabled else 0, email)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def set_delete_mode(self, email: str, mode: str) -> bool:
        if mode not in ("permanent", "trash", "off"):
            raise ValueError("delete_mode must be permanent, trash or off")
        cur = self._conn.execute(
            "UPDATE accounts SET delete_mode = ? WHERE email = ?", (mode, email)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def set_account_proxy(self, email: str, proxy_line: str | None) -> bool:
        """Pin a mailbox to a free-text proxy line ('' / None = back to auto). Clears any
        inventory pin so the two never fight."""
        cur = self._conn.execute(
            "UPDATE accounts SET proxy = ?, proxy_id = NULL WHERE email = ?",
            ((proxy_line or "").strip(), email),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def account_exists(self, email: str) -> bool:
        return self._account_id(email) is not None

    def update_account(
        self,
        email: str,
        password: str | None = None,
        imap_host: str | None = None,
        imap_port: int | None = None,
        delete_mode: str | None = None,
        label: str | None = None,
        security: str | None = None,
    ) -> bool:
        sets: list[str] = []
        vals: list[object] = []
        if password is not None:
            sets.append("password_enc = ?")
            vals.append(self.cipher.encrypt(password))
        if imap_host is not None:
            sets.append("imap_host = ?")
            vals.append(imap_host)
        if imap_port is not None:
            sets.append("imap_port = ?")
            vals.append(imap_port)
        if security is not None:
            sets.append("security = ?")
            vals.append(security or "ssl")
        if delete_mode is not None:
            if delete_mode not in ("permanent", "trash", "off"):
                raise ValueError("delete_mode must be permanent, trash or off")
            sets.append("delete_mode = ?")
            vals.append(delete_mode)
        if label is not None:
            sets.append("label = ?")
            vals.append(label)
        if not sets:
            return False
        vals.append(email)
        cur = self._conn.execute(
            f"UPDATE accounts SET {', '.join(sets)} WHERE email = ?", vals
        )
        self._conn.commit()
        return cur.rowcount > 0

    def get_accounts(
        self, only_enabled: bool = False, owner_id: int | None = None
    ) -> list[Account]:
        """All mailboxes, or just one owner's. The worker calls with owner_id=None (it
        watches everyone); the bot always scopes to the acting user."""
        q = "SELECT * FROM accounts"
        where, vals = [], []
        if only_enabled:
            where.append("enabled = 1")
        if owner_id is not None:
            where.append("owner_id = ?"); vals.append(int(owner_id))
        if where:
            q += " WHERE " + " AND ".join(where)
        rows = self._conn.execute(q, vals).fetchall()
        return [self._row_to_account(r) for r in rows]

    def get_account(self, email: str) -> Account | None:
        row = self._conn.execute(
            "SELECT * FROM accounts WHERE email = ?", (email,)
        ).fetchone()
        return self._row_to_account(row) if row else None

    def get_account_by_id(self, acc_id: int) -> Account | None:
        row = self._conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (int(acc_id),)
        ).fetchone()
        return self._row_to_account(row) if row else None

    def _row_to_account(self, r: sqlite3.Row) -> Account:
        kw = [
            x["pattern"]
            for x in self._conn.execute(
                "SELECT pattern FROM keywords WHERE account_id = ?", (r["id"],)
            ).fetchall()
        ]
        keys = r.keys()
        proxy = r["proxy"] if "proxy" in keys else ""
        proxy_id = (r["proxy_id"] if "proxy_id" in keys else None) or None
        security = (r["security"] if "security" in keys else "ssl") or "ssl"
        owner_id = (r["owner_id"] if "owner_id" in keys else None) or 0
        owner_tg = 0
        if owner_id:
            urow = self._conn.execute(
                "SELECT tg_id FROM users WHERE id = ?", (owner_id,)
            ).fetchone()
            if urow:
                owner_tg = urow["tg_id"]
        fid = r["filter_id"] if "filter_id" in keys else None
        fname = None
        fsenders: list[str] = []
        if fid:
            frow = self._conn.execute("SELECT name FROM filters WHERE id = ?", (fid,)).fetchone()
            if frow:
                fname = frow["name"]
                fsenders = [
                    x["pattern"]
                    for x in self._conn.execute(
                        "SELECT pattern FROM filter_senders WHERE filter_id = ? ORDER BY id", (fid,)
                    ).fetchall()
                ]
            else:
                fid = None  # dangling reference
        return Account(
            id=r["id"],
            email=r["email"],
            password=self.cipher.decrypt(r["password_enc"]),
            imap_host=r["imap_host"],
            imap_port=r["imap_port"],
            enabled=bool(r["enabled"]),
            delete_mode=r["delete_mode"],
            label=r["label"],
            keywords=kw,
            proxy=proxy or "",
            proxy_id=proxy_id,
            filter_id=fid,
            filter_name=fname,
            filter_senders=fsenders,
            owner_id=owner_id,
            owner_tg=owner_tg,
            security=security,
        )

    # ---- filters (named sender sets, per owner) -------------------------
    def create_filter(self, name: str, owner_id: int | None = None) -> int:
        cur = self._conn.execute(
            "INSERT INTO filters (name, owner_id) VALUES (?, ?)",
            (name.strip(), int(owner_id) if owner_id else None),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def rename_filter(self, filter_id: int, name: str) -> bool:
        cur = self._conn.execute(
            "UPDATE filters SET name = ? WHERE id = ?", (name.strip(), int(filter_id))
        )
        self._conn.commit()
        return cur.rowcount > 0

    def delete_filter(self, filter_id: int) -> bool:
        self._conn.execute(
            "UPDATE accounts SET filter_id = NULL WHERE filter_id = ?", (int(filter_id),)
        )
        cur = self._conn.execute("DELETE FROM filters WHERE id = ?", (int(filter_id),))
        self._conn.commit()
        return cur.rowcount > 0

    def filter_name_exists(self, name: str, owner_id: int | None = None) -> bool:
        q = "SELECT 1 FROM filters WHERE lower(name) = lower(?)"
        vals: list[object] = [name.strip()]
        if owner_id is not None:
            q += " AND owner_id = ?"; vals.append(int(owner_id))
        return self._conn.execute(q, vals).fetchone() is not None

    def filter_owner(self, filter_id: int) -> int | None:
        r = self._conn.execute(
            "SELECT owner_id FROM filters WHERE id = ?", (int(filter_id),)
        ).fetchone()
        return (r["owner_id"] if r else None) or None

    def get_filter(self, filter_id: int) -> dict | None:
        r = self._conn.execute(
            "SELECT * FROM filters WHERE id = ?", (int(filter_id),)
        ).fetchone()
        if not r:
            return None
        senders = [
            x["pattern"]
            for x in self._conn.execute(
                "SELECT pattern FROM filter_senders WHERE filter_id = ? ORDER BY id",
                (int(filter_id),),
            ).fetchall()
        ]
        used = self._conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE filter_id = ?", (int(filter_id),)
        ).fetchone()["c"]
        keys = r.keys()
        owner_id = (r["owner_id"] if "owner_id" in keys else None) or 0
        return {
            "id": r["id"], "name": r["name"], "senders": senders,
            "used_by": used, "owner_id": owner_id,
        }

    def list_filters(self, owner_id: int | None = None) -> list[dict]:
        q = "SELECT id FROM filters"
        vals: list[object] = []
        if owner_id is not None:
            q += " WHERE owner_id = ?"; vals.append(int(owner_id))
        q += " ORDER BY name COLLATE NOCASE"
        rows = self._conn.execute(q, vals).fetchall()
        return [self.get_filter(r["id"]) for r in rows]

    def add_filter_sender(self, filter_id: int, pattern: str) -> bool:
        pattern = pattern.strip()
        if not pattern:
            return False
        existing = [
            x["pattern"].lower()
            for x in self._conn.execute(
                "SELECT pattern FROM filter_senders WHERE filter_id = ?", (int(filter_id),)
            ).fetchall()
        ]
        if pattern.lower() in existing:
            return False
        self._conn.execute(
            "INSERT INTO filter_senders (filter_id, pattern) VALUES (?, ?)",
            (int(filter_id), pattern),
        )
        self._conn.commit()
        return True

    def remove_filter_sender(self, filter_id: int, pattern: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM filter_senders WHERE filter_id = ? AND pattern = ?",
            (int(filter_id), pattern),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def assign_filter(self, email: str, filter_id: int | None) -> bool:
        cur = self._conn.execute(
            "UPDATE accounts SET filter_id = ? WHERE email = ?",
            (int(filter_id) if filter_id else None, email),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def _account_id(self, email: str) -> int | None:
        row = self._conn.execute(
            "SELECT id FROM accounts WHERE email = ?", (email,)
        ).fetchone()
        return row["id"] if row else None

    # ---- keywords -------------------------------------------------------
    def add_keyword(self, email: str, pattern: str) -> bool:
        acc_id = self._account_id(email)
        if acc_id is None:
            return False
        self._conn.execute(
            "INSERT INTO keywords (account_id, pattern) VALUES (?, ?)", (acc_id, pattern)
        )
        self._conn.commit()
        return True

    def remove_keyword(self, email: str, pattern: str) -> bool:
        acc_id = self._account_id(email)
        if acc_id is None:
            return False
        cur = self._conn.execute(
            "DELETE FROM keywords WHERE account_id = ? AND pattern = ?", (acc_id, pattern)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def list_keywords(self, email: str) -> list[str]:
        acc_id = self._account_id(email)
        if acc_id is None:
            return []
        return [
            x["pattern"]
            for x in self._conn.execute(
                "SELECT pattern FROM keywords WHERE account_id = ?", (acc_id,)
            ).fetchall()
        ]

    # ---- settings -------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self._conn.commit()

    # ---- proxies (per-owner inventory) ----------------------------------
    def add_proxy(self, host: str, port: int, user: str | None = None,
                  password: str | None = None, owner_id: int | None = None,
                  label: str = "", role: str = "mailbox") -> int:
        """Add a proxy to an owner's inventory (idempotent by host:port:user). Returns
        the row id (existing one if it was already there). Re-adding an existing proxy
        with a different role moves it to that role (so categories can be reassigned)."""
        role = role if role in ("mailbox", "invalid") else "mailbox"
        self._conn.execute(
            "INSERT OR IGNORE INTO proxies (host, port, user, password_enc, owner_id, label, role) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (host, int(port), user or "", self.cipher.encrypt(password) if password else "",
             int(owner_id) if owner_id else None, label or "", role),
        )
        r = self._conn.execute(
            "SELECT id FROM proxies WHERE host = ? AND port = ? AND user = ?",
            (host, int(port), user or ""),
        ).fetchone()
        pid = int(r["id"]) if r else 0
        if pid:
            # обновить роль (и пароль, если прислали) у уже существующего
            if password:
                self._conn.execute("UPDATE proxies SET role = ?, password_enc = ? WHERE id = ?",
                                   (role, self.cipher.encrypt(password), pid))
            else:
                self._conn.execute("UPDATE proxies SET role = ? WHERE id = ?", (role, pid))
        self._conn.commit()
        return pid

    def remove_proxy(self, proxy_id: int) -> bool:
        # Unpin any mailbox that pointed here so it falls back to auto spread.
        self._conn.execute(
            "UPDATE accounts SET proxy_id = NULL WHERE proxy_id = ?", (int(proxy_id),)
        )
        cur = self._conn.execute("DELETE FROM proxies WHERE id = ?", (int(proxy_id),))
        self._conn.commit()
        if self.get_setting("active_proxy_id") == str(proxy_id):
            self._conn.execute("DELETE FROM app_settings WHERE key = 'active_proxy_id'")
            self._conn.commit()
        return cur.rowcount > 0

    def list_proxies(self, owner_id: int | None = None) -> list[dict]:
        """Proxies in inventory, or just one owner's. The worker calls per owner; the
        web-GUI calls with no owner and sees all (back-compat)."""
        q = "SELECT * FROM proxies"
        vals: list[object] = []
        if owner_id is not None:
            q += " WHERE owner_id = ?"; vals.append(int(owner_id))
        q += " ORDER BY id"
        rows = self._conn.execute(q, vals).fetchall()
        keys = rows[0].keys() if rows else []
        out = []
        for r in rows:
            pins = self._conn.execute(
                "SELECT COUNT(*) c FROM accounts WHERE proxy_id = ?", (r["id"],)
            ).fetchone()["c"]
            out.append({
                "id": r["id"],
                "host": r["host"],
                "port": r["port"],
                "user": r["user"] or None,
                "label": (r["label"] if "label" in keys else "") or "",
                "role": (r["role"] if "role" in keys else "mailbox") or "mailbox",
                "owner_id": (r["owner_id"] if "owner_id" in keys else None) or 0,
                "has_pass": bool(r["password_enc"]),
                "pins": pins,
                "last_status": r["last_status"],
                "last_checked": r["last_checked"],
            })
        return out

    def _proxy_dict(self, r: sqlite3.Row) -> dict:
        keys = r.keys()
        return {
            "id": r["id"],
            "host": r["host"],
            "port": r["port"],
            "user": r["user"] or None,
            "password": self.cipher.decrypt(r["password_enc"]) if r["password_enc"] else None,
            "owner_id": (r["owner_id"] if "owner_id" in keys else None) or 0,
            "label": (r["label"] if "label" in keys else "") or "",
            "role": (r["role"] if "role" in keys else "mailbox") or "mailbox",
        }

    def get_proxy(self, proxy_id: int) -> dict | None:
        r = self._conn.execute(
            "SELECT * FROM proxies WHERE id = ?", (int(proxy_id),)
        ).fetchone()
        return self._proxy_dict(r) if r else None

    def proxy_owner(self, proxy_id: int) -> int:
        r = self._conn.execute(
            "SELECT owner_id FROM proxies WHERE id = ?", (int(proxy_id),)
        ).fetchone()
        return (r["owner_id"] or 0) if r else 0

    def set_account_proxy_id(self, email: str, proxy_id: int | None) -> bool:
        """Pin a mailbox to an inventory proxy, or None = auto spread. Clears any legacy
        free-text pin so the two mechanisms never fight."""
        cur = self._conn.execute(
            "UPDATE accounts SET proxy_id = ?, proxy = '' WHERE email = ?",
            (int(proxy_id) if proxy_id else None, email),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def set_proxy_status(self, proxy_id: int, status: str) -> None:
        self._conn.execute(
            "UPDATE proxies SET last_status = ?, last_checked = ? WHERE id = ?",
            (status, datetime.now().isoformat(timespec="seconds"), int(proxy_id)),
        )
        self._conn.commit()

    def set_active_proxy(self, proxy_id: int | None) -> None:
        if proxy_id is None:
            self._conn.execute("DELETE FROM app_settings WHERE key = 'active_proxy_id'")
            self._conn.commit()
        else:
            self.set_setting("active_proxy_id", str(int(proxy_id)))

    def get_active_proxy(self) -> dict | None:
        aid = self.get_setting("active_proxy_id")
        return self.get_proxy(int(aid)) if aid else None

    def effective_proxy(self, fallback: dict | None = None) -> dict | None:
        """GUI toggle wins. 'proxy_mode' unset => fall back to config.json proxy."""
        mode = self.get_setting("proxy_mode")
        if mode is None:
            return fallback
        if mode != "on":
            return None
        return self.get_active_proxy()

    # ---- IMAP server directory (global, grown as unknown providers are added) ----
    def resolve_server(self, email: str) -> tuple[str, int, str] | None:
        """(host, port, security) for an email's domain: built-in providers first, then the
        shared directory. None => unknown, caller must ask for the server."""
        domain = _email_domain(email)
        builtin = PROVIDERS.get(domain)
        if builtin:
            return (builtin[0], builtin[1], "ssl")
        row = self._conn.execute(
            "SELECT host, port, security FROM imap_servers WHERE domain = ?", (domain,)
        ).fetchone()
        if row:
            return (row["host"], int(row["port"]), row["security"] or "ssl")
        return None

    def add_imap_server(
        self, domain: str, host: str, port: int = 993, security: str = "ssl",
        added_by: int | None = None,
    ) -> None:
        """Remember a domain's IMAP endpoint in the shared directory (upsert)."""
        domain = domain.strip().lower().lstrip("@")
        security = security if security in ("ssl", "starttls") else "ssl"
        self._conn.execute(
            "INSERT INTO imap_servers (domain, host, port, security, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(domain) DO UPDATE SET host=excluded.host, port=excluded.port, "
            "security=excluded.security",
            (domain, host.strip(), int(port), security,
             int(added_by) if added_by else None, int(time.time())),
        )
        self._conn.commit()

    def list_imap_servers(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, domain, host, port, security FROM imap_servers ORDER BY domain"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_imap_server(self, server_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM imap_servers WHERE id = ?", (int(server_id),))
        self._conn.commit()
        return cur.rowcount > 0

    # ---- traffic --------------------------------------------------------
    def add_traffic(self, email: str, bytes_down: int, bytes_up: int, emails: int = 0) -> None:
        if not (bytes_down or bytes_up or emails):
            return
        day = date.today().isoformat()
        self._conn.execute(
            "INSERT INTO traffic (day, email, bytes_down, bytes_up, emails) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(day, email) DO UPDATE SET "
            "bytes_down = bytes_down + excluded.bytes_down, "
            "bytes_up = bytes_up + excluded.bytes_up, "
            "emails = emails + excluded.emails",
            (day, email, int(bytes_down), int(bytes_up), int(emails)),
        )
        self._conn.commit()

    def traffic_summary(self, owner_id: int | None = None) -> dict:
        today = date.today().isoformat()
        # Scope to one owner by restricting to the mailboxes they currently own.
        scope, sv = "", []
        if owner_id is not None:
            scope = " AND email IN (SELECT email FROM accounts WHERE owner_id = ?)"
            sv = [int(owner_id)]
        row_today = self._conn.execute(
            "SELECT COALESCE(SUM(bytes_down),0) d, COALESCE(SUM(bytes_up),0) u, "
            "COALESCE(SUM(emails),0) e FROM traffic WHERE day = ?" + scope,
            (today, *sv),
        ).fetchone()
        row_total = self._conn.execute(
            "SELECT COALESCE(SUM(bytes_down),0) d, COALESCE(SUM(bytes_up),0) u, "
            "COALESCE(SUM(emails),0) e FROM traffic WHERE 1=1" + scope,
            (*sv,),
        ).fetchone()
        per = self._conn.execute(
            "SELECT email, SUM(bytes_down) d, SUM(bytes_up) u, SUM(emails) e "
            "FROM traffic WHERE 1=1" + scope +
            " GROUP BY email ORDER BY (SUM(bytes_down)+SUM(bytes_up)) DESC",
            (*sv,),
        ).fetchall()
        return {
            "today": {"down": row_today["d"], "up": row_today["u"], "emails": row_today["e"]},
            "total": {"down": row_total["d"], "up": row_total["u"], "emails": row_total["e"]},
            "per_account": [
                {"email": r["email"], "down": r["d"], "up": r["u"], "emails": r["e"]} for r in per
            ],
        }

    # ---- caught emails (history) ----------------------------------------
    @staticmethod
    def _delete_email_files(html_path: str) -> None:
        """Remove the per-email folder (html + its attachments)."""
        if not html_path:
            return
        try:
            folder = Path(html_path).parent
            if folder.exists() and folder != folder.parent:
                shutil.rmtree(folder, ignore_errors=True)
        except Exception:
            pass

    def add_email(
        self, email: str, uid: str, from_addr: str, subject: str,
        date_str: str, html_path: str, cap: int = 200, sent: int = 0,
        owner_tg: int = 0,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO emails (email, uid, from_addr, subject, date_str, html_path, "
            "received_at, sent, owner_tg) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (email, uid or "", from_addr or "", subject or "", date_str or "",
             html_path or "", int(datetime.now().timestamp()), 1 if sent else 0, int(owner_tg)),
        )
        self._conn.commit()
        self._prune_emails(email, cap)
        return int(cur.lastrowid)

    def mark_email_sent(self, email_id: int) -> None:
        self._conn.execute("UPDATE emails SET sent = 1 WHERE id = ?", (int(email_id),))
        self._conn.commit()

    def list_unsent(self, min_age_seconds: int = 60, limit: int = 50) -> list[dict]:
        """Saved emails not yet delivered to Telegram, oldest first. `min_age_seconds`
        skips rows the inline send is still handling, so the resender only picks up
        genuine failures and never races the fresh inline delivery into a duplicate."""
        cutoff = int(datetime.now().timestamp()) - max(0, int(min_age_seconds))
        rows = self._conn.execute(
            "SELECT * FROM emails WHERE sent = 0 AND received_at <= ? "
            "ORDER BY received_at ASC, id ASC LIMIT ?",
            (cutoff, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def _prune_emails(self, email: str, cap: int) -> None:
        rows = self._conn.execute(
            "SELECT id, html_path, sent FROM emails WHERE email = ? "
            "ORDER BY received_at DESC, id DESC",
            (email,),
        ).fetchall()
        pruned = False
        for r in rows[cap:]:
            if not r["sent"]:
                continue  # never drop an email that hasn't reached Telegram yet
            self._delete_email_files(r["html_path"])
            self._conn.execute("DELETE FROM emails WHERE id = ?", (r["id"],))
            pruned = True
        if pruned:
            self._conn.commit()

    def count_emails(self, email: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) c FROM emails WHERE email = ?", (email,)
        ).fetchone()["c"]

    def last_email_at(self, email: str) -> int | None:
        r = self._conn.execute(
            "SELECT MAX(received_at) m FROM emails WHERE email = ?", (email,)
        ).fetchone()
        return r["m"] if r and r["m"] else None

    def list_emails(self, email: str, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM emails WHERE email = ? ORDER BY received_at DESC, id DESC LIMIT ?",
            (email, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_email(self, email_id: int) -> dict | None:
        r = self._conn.execute("SELECT * FROM emails WHERE id = ?", (int(email_id),)).fetchone()
        return dict(r) if r else None

    def get_email_by_uid(self, email: str, uid: str) -> dict | None:
        r = self._conn.execute(
            "SELECT * FROM emails WHERE email = ? AND uid = ?", (email, str(uid))
        ).fetchone()
        return dict(r) if r else None

    def delete_emails_for(self, email: str) -> None:
        for r in self._conn.execute(
            "SELECT html_path FROM emails WHERE email = ?", (email,)
        ).fetchall():
            self._delete_email_files(r["html_path"])
        self._conn.execute("DELETE FROM emails WHERE email = ?", (email,))
        self._conn.commit()

    # ---- archive (deleted mailboxes) ------------------------------------
    def archive_account(self, email: str) -> bool:
        r = self._conn.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
        if not r:
            return False
        kws = [
            x["pattern"]
            for x in self._conn.execute(
                "SELECT pattern FROM keywords WHERE account_id = ?", (r["id"],)
            ).fetchall()
        ]
        owner_id = (r["owner_id"] if "owner_id" in r.keys() else None) or None
        snap = {
            "email": r["email"],
            "password_enc": r["password_enc"],
            "imap_host": r["imap_host"],
            "imap_port": r["imap_port"],
            "delete_mode": r["delete_mode"],
            "label": r["label"],
            "proxy": r["proxy"] if "proxy" in r.keys() else "",
            "filter_id": r["filter_id"] if "filter_id" in r.keys() else None,
            "owner_id": owner_id,
            "keywords": kws,
        }
        self._conn.execute(
            "INSERT INTO archived_accounts (email, snapshot, archived_at, owner_id) "
            "VALUES (?, ?, ?, ?)",
            (email, json.dumps(snap), int(datetime.now().timestamp()), owner_id),
        )
        self._conn.execute("DELETE FROM accounts WHERE email = ?", (email,))
        self._conn.commit()
        return True

    def list_archived(self, owner_id: int | None = None) -> list[dict]:
        q = "SELECT id, email, archived_at FROM archived_accounts"
        vals: list[object] = []
        if owner_id is not None:
            q += " WHERE owner_id = ?"; vals.append(int(owner_id))
        q += " ORDER BY archived_at DESC"
        rows = self._conn.execute(q, vals).fetchall()
        return [
            {"id": r["id"], "email": r["email"], "archived_at": r["archived_at"]} for r in rows
        ]

    def get_archived(self, archive_id: int) -> dict | None:
        r = self._conn.execute(
            "SELECT * FROM archived_accounts WHERE id = ?", (int(archive_id),)
        ).fetchone()
        return dict(r) if r else None

    def restore_account(self, archive_id: int) -> tuple[bool, str]:
        """Recreate an account from its archive snapshot. Resets the baseline so it
        resumes from now (no dump of mail that arrived while archived)."""
        r = self._conn.execute(
            "SELECT * FROM archived_accounts WHERE id = ?", (int(archive_id),)
        ).fetchone()
        if not r:
            return False, "запись архива не найдена"
        snap = json.loads(r["snapshot"])
        email = snap["email"]
        if self.account_exists(email):
            return False, "ящик с таким адресом уже активен"
        fid = snap.get("filter_id")
        if fid and not self._conn.execute(
            "SELECT 1 FROM filters WHERE id = ?", (fid,)
        ).fetchone():
            fid = None  # filter was deleted meanwhile
        owner_id = snap.get("owner_id")
        cur = self._conn.execute(
            "INSERT INTO accounts (email, password_enc, imap_host, imap_port, enabled, "
            "delete_mode, label, proxy, filter_id, owner_id) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            (
                email, snap["password_enc"], snap["imap_host"], snap["imap_port"],
                snap.get("delete_mode", "permanent"), snap.get("label", ""),
                snap.get("proxy", ""), fid, owner_id,
            ),
        )
        acc_id = cur.lastrowid
        for kw in snap.get("keywords", []):
            self._conn.execute(
                "INSERT INTO keywords (account_id, pattern) VALUES (?, ?)", (acc_id, kw)
            )
        # fresh baseline -> resume from now
        self._clear_baselines(email)
        self._conn.execute("DELETE FROM archived_accounts WHERE id = ?", (int(archive_id),))
        self._conn.commit()
        return True, email

    def delete_archived(self, archive_id: int) -> bool:
        r = self._conn.execute(
            "SELECT email FROM archived_accounts WHERE id = ?", (int(archive_id),)
        ).fetchone()
        if not r:
            return False
        email = r["email"]
        self.delete_emails_for(email)
        self._clear_baselines(email)
        self._conn.execute("DELETE FROM archived_accounts WHERE id = ?", (int(archive_id),))
        self._conn.commit()
        return True

    def purge_expired_archives(self, days: int = 7) -> int:
        cutoff = int(datetime.now().timestamp()) - days * 86400
        rows = self._conn.execute(
            "SELECT id, email FROM archived_accounts WHERE archived_at < ?", (cutoff,)
        ).fetchall()
        for r in rows:
            self.delete_emails_for(r["email"])
            self._clear_baselines(r["email"])
            self._conn.execute("DELETE FROM archived_accounts WHERE id = ?", (r["id"],))
        if rows:
            self._conn.commit()
        return len(rows)

    def close(self) -> None:
        self._conn.close()
