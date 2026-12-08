"""SQLite storage for mailbox accounts and per-account sender keywords.

Passwords are stored encrypted (see crypto.Cipher). Everything else is plain.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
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
    domain = email.split("@", 1)[-1].lower()
    return PROVIDERS.get(domain)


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
    proxy: str = ""                        # manual proxy override line ("" = auto pool)
    filter_id: int | None = None
    filter_name: str | None = None
    filter_senders: list[str] = field(default_factory=list)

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
CREATE TABLE IF NOT EXISTS accounts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    email        TEXT UNIQUE NOT NULL,
    password_enc TEXT NOT NULL,
    imap_host    TEXT NOT NULL,
    imap_port    INTEGER NOT NULL DEFAULT 993,
    enabled      INTEGER NOT NULL DEFAULT 1,
    delete_mode  TEXT NOT NULL DEFAULT 'trash',
    label        TEXT NOT NULL DEFAULT '',
    proxy        TEXT NOT NULL DEFAULT ''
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
    last_status  TEXT NOT NULL DEFAULT '',
    last_checked TEXT NOT NULL DEFAULT '',
    UNIQUE (host, port, user)
);
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS filters (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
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
    sent        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_emails_email ON emails(email, received_at);
CREATE TABLE IF NOT EXISTS archived_accounts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT NOT NULL,
    snapshot    TEXT NOT NULL,
    archived_at INTEGER NOT NULL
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

    # ---- accounts -------------------------------------------------------
    def add_account(
        self,
        email: str,
        password: str,
        imap_host: str,
        imap_port: int = 993,
        delete_mode: str = "trash",
        label: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT INTO accounts (email, password_enc, imap_host, imap_port, delete_mode, label) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (email, self.cipher.encrypt(password), imap_host, imap_port, delete_mode, label),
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
        """Pin a mailbox to a specific proxy line ('' / None = back to the auto pool)."""
        cur = self._conn.execute(
            "UPDATE accounts SET proxy = ? WHERE email = ?",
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

    def get_accounts(self, only_enabled: bool = False) -> list[Account]:
        q = "SELECT * FROM accounts"
        if only_enabled:
            q += " WHERE enabled = 1"
        rows = self._conn.execute(q).fetchall()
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
            filter_id=fid,
            filter_name=fname,
            filter_senders=fsenders,
        )

    # ---- filters (named sender sets) ------------------------------------
    def create_filter(self, name: str) -> int:
        cur = self._conn.execute("INSERT INTO filters (name) VALUES (?)", (name.strip(),))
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

    def filter_name_exists(self, name: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM filters WHERE lower(name) = lower(?)", (name.strip(),)
            ).fetchone()
            is not None
        )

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
        return {"id": r["id"], "name": r["name"], "senders": senders, "used_by": used}

    def list_filters(self) -> list[dict]:
        rows = self._conn.execute("SELECT id FROM filters ORDER BY name COLLATE NOCASE").fetchall()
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

    # ---- proxies --------------------------------------------------------
    def add_proxy(self, host: str, port: int, user: str | None = None,
                  password: str | None = None) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO proxies (host, port, user, password_enc) VALUES (?, ?, ?, ?)",
            (host, int(port), user or "", self.cipher.encrypt(password) if password else ""),
        )
        self._conn.commit()

    def remove_proxy(self, proxy_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM proxies WHERE id = ?", (int(proxy_id),))
        self._conn.commit()
        if self.get_setting("active_proxy_id") == str(proxy_id):
            self._conn.execute("DELETE FROM app_settings WHERE key = 'active_proxy_id'")
            self._conn.commit()
        return cur.rowcount > 0

    def list_proxies(self) -> list[dict]:
        rows = self._conn.execute("SELECT * FROM proxies ORDER BY id").fetchall()
        return [
            {
                "id": r["id"],
                "host": r["host"],
                "port": r["port"],
                "user": r["user"] or None,
                "has_pass": bool(r["password_enc"]),
                "last_status": r["last_status"],
                "last_checked": r["last_checked"],
            }
            for r in rows
        ]

    def _proxy_dict(self, r: sqlite3.Row) -> dict:
        return {
            "id": r["id"],
            "host": r["host"],
            "port": r["port"],
            "user": r["user"] or None,
            "password": self.cipher.decrypt(r["password_enc"]) if r["password_enc"] else None,
        }

    def get_proxy(self, proxy_id: int) -> dict | None:
        r = self._conn.execute(
            "SELECT * FROM proxies WHERE id = ?", (int(proxy_id),)
        ).fetchone()
        return self._proxy_dict(r) if r else None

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

    def traffic_summary(self) -> dict:
        today = date.today().isoformat()
        row_today = self._conn.execute(
            "SELECT COALESCE(SUM(bytes_down),0) d, COALESCE(SUM(bytes_up),0) u, "
            "COALESCE(SUM(emails),0) e FROM traffic WHERE day = ?",
            (today,),
        ).fetchone()
        row_total = self._conn.execute(
            "SELECT COALESCE(SUM(bytes_down),0) d, COALESCE(SUM(bytes_up),0) u, "
            "COALESCE(SUM(emails),0) e FROM traffic"
        ).fetchone()
        per = self._conn.execute(
            "SELECT email, SUM(bytes_down) d, SUM(bytes_up) u, SUM(emails) e "
            "FROM traffic GROUP BY email ORDER BY (SUM(bytes_down)+SUM(bytes_up)) DESC"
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
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO emails (email, uid, from_addr, subject, date_str, html_path, "
            "received_at, sent) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (email, uid or "", from_addr or "", subject or "", date_str or "",
             html_path or "", int(datetime.now().timestamp()), 1 if sent else 0),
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
        snap = {
            "email": r["email"],
            "password_enc": r["password_enc"],
            "imap_host": r["imap_host"],
            "imap_port": r["imap_port"],
            "delete_mode": r["delete_mode"],
            "label": r["label"],
            "proxy": r["proxy"] if "proxy" in r.keys() else "",
            "filter_id": r["filter_id"] if "filter_id" in r.keys() else None,
            "keywords": kws,
        }
        self._conn.execute(
            "INSERT INTO archived_accounts (email, snapshot, archived_at) VALUES (?, ?, ?)",
            (email, json.dumps(snap), int(datetime.now().timestamp())),
        )
        self._conn.execute("DELETE FROM accounts WHERE email = ?", (email,))
        self._conn.commit()
        return True

    def list_archived(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, email, archived_at FROM archived_accounts ORDER BY archived_at DESC"
        ).fetchall()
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
        cur = self._conn.execute(
            "INSERT INTO accounts (email, password_enc, imap_host, imap_port, enabled, "
            "delete_mode, label, proxy, filter_id) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (
                email, snap["password_enc"], snap["imap_host"], snap["imap_port"],
                snap.get("delete_mode", "permanent"), snap.get("label", ""),
                snap.get("proxy", ""), fid,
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
