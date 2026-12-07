"""Blocking IMAP access built on imap_tools.

One ImapAccountClient owns a single connection and reconnects on failure.
All methods are synchronous; the worker runs them via asyncio.to_thread.
"""
from __future__ import annotations

import imaplib
import logging
import socket
from dataclasses import dataclass, field

from imap_tools import AND, MailBox

log = logging.getLogger(__name__)


class _ProxyIMAP4SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL that opens its TCP socket through a SOCKS5 proxy (optional)
    and enables TCP keepalive so dead peers are detected faster."""

    def __init__(self, host, port, *, ssl_context=None, timeout=None, proxy=None):
        self._proxy = proxy
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout=None):
        if self._proxy:
            import socks  # PySocks; imported only when a proxy is configured

            sock = socks.socksocket()
            sock.set_proxy(
                socks.SOCKS5,
                self._proxy["host"],
                int(self._proxy["port"]),
                username=self._proxy.get("user"),
                password=self._proxy.get("password"),
            )
            sock.settimeout(timeout)
            sock.connect((self.host, self.port))
        else:
            sock = socket.create_connection((self.host, self.port), timeout)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


class _ProxyMailBox(MailBox):
    """MailBox whose IMAP client routes through a SOCKS5 proxy."""

    def __init__(self, *args, proxy=None, **kwargs):
        self._proxy_cfg = proxy
        super().__init__(*args, **kwargs)

    def _get_mailbox_client(self) -> imaplib.IMAP4:
        return _ProxyIMAP4SSL(
            self._host,
            self._port,
            ssl_context=self._ssl_context,
            timeout=self._timeout,
            proxy=self._proxy_cfg,
        )


@dataclass
class FetchedEmail:
    uid: str
    subject: str
    from_: str
    date: str
    html: str
    text: str
    attachments: list = field(default_factory=list)  # imap_tools Attachment objects


def parse_proxy_line(line: str) -> dict | None:
    """Parse 'ip:port' or 'ip:port:login:pass' into a proxy dict, or None."""
    line = line.strip()
    if not line:
        return None
    parts = line.split(":", 3)
    if len(parts) == 2:
        host, port = parts
        user = password = None
    elif len(parts) == 4:
        host, port, user, password = parts
    else:
        return None
    host = host.strip()
    port = port.strip()
    if not host or not port.isdigit():
        return None
    return {"host": host, "port": int(port), "user": user or None, "password": password or None}


def check_proxy(
    proxy: dict, imap_host: str = "imap.web.de", imap_port: int = 993, timeout: int = 10
) -> dict:
    """Two checks: the proxy endpoint is reachable, and port 993 (IMAP) is
    reachable *through* the SOCKS5 proxy. Returns a result dict."""
    result = {"proxy_ok": False, "imap993_ok": False, "error": "", "status": ""}

    # 1) Is the proxy endpoint itself reachable (plain TCP)?
    try:
        s = socket.create_connection((proxy["host"], int(proxy["port"])), timeout)
        s.close()
        result["proxy_ok"] = True
    except Exception as e:  # noqa: BLE001
        result["error"] = f"прокси недоступен: {e}"
        result["status"] = "✖ прокси недоступен"
        return result

    # 2) Can we open an IMAP:993 connection through the SOCKS5 proxy?
    try:
        import socks

        s = socks.socksocket()
        s.set_proxy(
            socks.SOCKS5,
            proxy["host"],
            int(proxy["port"]),
            username=proxy.get("user"),
            password=proxy.get("password"),
        )
        s.settimeout(timeout)
        s.connect((imap_host, imap_port))
        s.close()
        result["imap993_ok"] = True
        result["status"] = "✔ ок (993 доступен)"
    except Exception as e:  # noqa: BLE001
        result["error"] = f"993 через прокси не прошёл: {e}"
        result["status"] = "✖ прокси ок, но 993 закрыт"
    return result


def proxy_can_reach(proxy: dict | None, host: str, port: int, timeout: int = 8) -> bool:
    """True if host:port is reachable (optionally through a SOCKS5 proxy). Used to
    probe whether a proxy can still serve a given mailbox (e.g. t-online:993)."""
    try:
        if proxy:
            import socks

            s = socks.socksocket()
            s.set_proxy(
                socks.SOCKS5,
                proxy["host"],
                int(proxy["port"]),
                username=proxy.get("user"),
                password=proxy.get("password"),
            )
        else:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((host, int(port)))
        s.close()
        return True
    except Exception:
        return False


def mail_download_size(mail: "FetchedEmail") -> int:
    """Approximate bytes downloaded for one message (body + attachments)."""
    size = len(mail.html or "") + len(mail.text or "")
    for att in mail.attachments:
        payload = getattr(att, "payload", None)
        if payload:
            size += len(payload)
    return size


def _matches(from_addr: str, subject: str, keywords: list[str]) -> bool:
    """Empty keyword list = match everything. Otherwise case-insensitive substring."""
    if not keywords:
        return True
    hay = f"{from_addr} {subject}".lower()
    return any(k.lower() in hay for k in keywords)


class ImapAccountClient:
    def __init__(
        self, host: str, port: int, email: str, password: str, proxy: dict | None = None
    ) -> None:
        self.host = host
        self.port = port
        self.email = email
        self.password = password
        self.proxy = proxy
        self._box: MailBox | None = None

    @property
    def connected(self) -> bool:
        return self._box is not None

    def connect(self) -> MailBox:
        if self._box is not None:
            return self._box
        # No proxy -> stock imap_tools (unchanged path). Proxy -> SOCKS5 MailBox.
        if self.proxy:
            box = _ProxyMailBox(self.host, port=self.port, proxy=self.proxy)
        else:
            box = MailBox(self.host, port=self.port)
        box.login(self.email, self.password, initial_folder="INBOX")
        self._box = box
        log.info("Connected: %s%s", self.email, " via proxy" if self.proxy else "")
        return box

    def close(self) -> None:
        if self._box is not None:
            try:
                self._box.logout()
            except Exception:
                pass
            self._box = None

    def reconnect(self) -> MailBox:
        self.close()
        return self.connect()

    def wait_idle(self, timeout: int) -> bool:
        """Block up to `timeout` seconds for server activity. Returns True if something arrived."""
        box = self.connect()
        try:
            with box.idle as idle:
                responses = idle.poll(timeout=timeout)
            return bool(responses)
        except Exception as e:
            log.warning("IDLE failed for %s (%s); falling back to poll", self.email, e)
            self.reconnect()
            return True  # force a fetch pass

    def folder_baseline(self, folder: str = "INBOX") -> tuple[int, int]:
        """(UIDVALIDITY, UIDNEXT) for a folder. The next NEW message gets UID >= UIDNEXT,
        so UIDNEXT is a clean watermark for 'only mail from now on'. STATUS does not
        change the selected folder, so IDLE on INBOX is unaffected."""
        box = self.connect()
        st = box.folder.status(folder, ["UIDNEXT", "UIDVALIDITY"])

        def _int(v) -> int:
            try:
                return int(v)
            except (TypeError, ValueError):
                return 0

        return _int(st.get("UIDVALIDITY")), _int(st.get("UIDNEXT"))

    def fetch_unseen_matching(
        self, keywords: list[str], min_uid: int = 0, folder: str = "INBOX"
    ) -> list[FetchedEmail]:
        box = self.connect()
        if folder:
            box.folder.set(folder)  # select the target folder before fetching
        criteria = AND(seen=False, uid=f"{min_uid}:*") if min_uid else AND(seen=False)

        # Phase 1 — HEADERS ONLY. Decide which messages match without downloading
        # any bodies or attachments. This is the big traffic saver: mail that does
        # not match the filter never costs a full download, even if it sits unread.
        matched: list[str] = []
        for msg in box.fetch(criteria, mark_seen=False, bulk=True, headers_only=True):
            # Guard against the IMAP 'N:*' quirk that can return the highest existing
            # message even when it's below N — never process pre-baseline mail.
            try:
                if min_uid and int(msg.uid) < min_uid:
                    continue
            except (TypeError, ValueError):
                continue
            if _matches(msg.from_, msg.subject, keywords):
                matched.append(msg.uid)
        if not matched:
            return []

        # Phase 2 — full download ONLY for the matching UIDs.
        out: list[FetchedEmail] = []
        for msg in box.fetch(AND(uid=",".join(matched)), mark_seen=False, bulk=True):
            out.append(
                FetchedEmail(
                    uid=msg.uid,
                    subject=msg.subject or "(no subject)",
                    from_=msg.from_ or "",
                    date=msg.date_str or "",
                    html=msg.html or "",
                    text=msg.text or "",
                    attachments=list(msg.attachments),
                )
            )
        return out

    def delete(
        self, uids: list[str], mode: str, trash_folder: str = "Trash", folder: str = "INBOX"
    ) -> None:
        if not uids:
            return
        box = self.connect()
        if folder:
            box.folder.set(folder)  # delete from the folder the mail actually lives in
        if mode == "permanent":
            box.delete(uids)
        elif mode == "trash":
            try:
                box.move(uids, trash_folder)
            except Exception as e:
                log.warning("move to %s failed (%s); leaving message", trash_folder, e)
        # mode == "off": leave the message in place

    def set_folder(self, folder: str = "INBOX") -> None:
        """Re-select a folder (used to return to INBOX before IDLE)."""
        box = self.connect()
        box.folder.set(folder)

    def discover_special_folders(self) -> dict:
        """Find the Spam/Junk and Trash folders by IMAP special-use flags, with a
        name fallback (incl. German) so it works on t-online and most providers."""
        box = self.connect()
        out: dict[str, str | None] = {"spam": None, "trash": None}
        try:
            for f in box.folder.list():
                flags = {str(x).lower() for x in (getattr(f, "flags", None) or ())}
                name = getattr(f, "name", "") or ""
                low = name.lower()
                if out["spam"] is None and (
                    "\\junk" in flags or "junk" in low or "spam" in low
                ):
                    out["spam"] = name
                if out["trash"] is None and (
                    "\\trash" in flags or "trash" in low or "papierkorb" in low or "корзина" in low
                ):
                    out["trash"] = name
        except Exception as e:  # noqa: BLE001
            log.warning("folder discovery failed: %s", e)
        return out
