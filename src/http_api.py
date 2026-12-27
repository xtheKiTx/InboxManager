"""Small HTTP control API for Inbox Manager, used by the Client Combine desktop app.

It reuses the exact add-mailbox pipeline the Telegram add-wizard uses (test login via
the proxy pool, add account, baseline INBOX, assign the owner's first filter), so a
mailbox taken "into work" in Client Combine lands on the server identically to one added
by hand in the bot.

Auth: a single Bearer token (config.api.token). Transport: TLS is terminated by the
server itself (see main.py) — the API is meant to be reached only over HTTPS, because
mailbox passwords cross it.

All storage calls run in the event-loop thread (same as the bot's own handlers, which
share this one sqlite connection); only the network login test is offloaded to a thread.
"""
from __future__ import annotations

import asyncio
import logging

from aiohttp import web

from .config import Config
from .storage import Storage
from .telegram_bot import _build_pool, _test_login
from .imap_client import parse_proxy_line

log = logging.getLogger("inbox_manager.api")


def _attach_first_filter(storage: Storage, owner_id: int, email: str) -> str | None:
    """Hang the owner's FIRST filter (the "preset") on a mailbox. None => owner has none."""
    filters = storage.list_filters(owner_id)
    if not filters:
        return None
    fid = filters[0]["id"]
    storage.assign_filter(email, fid)
    return filters[0]["name"]


def _mailbox_view(storage: Storage, acc, st=None) -> dict:
    # Живой статус подключения из воркера (StatusRegistry): как в боте.
    if not acc.enabled:
        conn = "off"
    elif st is None:
        conn = "wait"          # включён, но воркер ещё не доложил (только стартовал)
    elif st.connected:
        conn = "ok"
    elif getattr(st, "last_error", ""):
        conn = "err"           # реальная ошибка входа/соединения
    else:
        conn = "wait"          # ещё подключается, ошибки пока нет
    return {
        "email": acc.email,
        "password": acc.password or "",   # владельцу в его же программе (как в менеджере паролей)
        "enabled": bool(acc.enabled),
        "filter": acc.filter_name,
        "filter_id": acc.filter_id,
        "label": acc.label,
        "imap_host": acc.imap_host,
        "security": acc.security,
        "emails": storage.count_emails(acc.email),
        "last_email_at": storage.last_email_at(acc.email),
        "conn": conn,
        "connected": bool(getattr(st, "connected", False)) if st else False,
        "last_ok": int(st.last_ok) if (st and getattr(st, "last_ok", 0)) else None,
        "last_error": (getattr(st, "last_error", "") or "") if st else "",
        "verify_note": (getattr(st, "verify_note", "") or "") if st else "",
        "ip": (getattr(st, "proxy_label", "") or "") if st else "",
    }


def build_api_app(storage: Storage, config: Config, admin_uid: int, kick=None, status=None, worker=None) -> web.Application:
    token = (config.api.token or "").strip()

    @web.middleware
    async def auth_mw(request: web.Request, handler):
        if request.path == "/api/health":
            return await handler(request)
        if not token:
            return web.json_response({"ok": False, "error": "api token not configured"}, status=503)
        hdr = request.headers.get("Authorization", "")
        supplied = hdr[7:].strip() if hdr.startswith("Bearer ") else request.headers.get("X-Api-Token", "").strip()
        if supplied != token:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        return await handler(request)

    async def _body(request: web.Request) -> dict:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    # -- health -------------------------------------------------------------
    async def health(request):
        return web.json_response({"ok": True, "service": "inbox-manager"})

    # -- take a mailbox into work (add + first filter), idempotent ----------
    async def take(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        password = str(data.get("password") or "")
        if not email or "@" not in email or not password:
            return web.json_response(
                {"ok": False, "status": "error", "error": "нужны email и password"}, status=400
            )

        existing = storage.get_account(email)
        if existing:
            if existing.owner_id and existing.owner_id != admin_uid:
                return web.json_response(
                    {"ok": False, "status": "error", "error": "ящик принадлежит другому владельцу"},
                    status=409,
                )
            # idempotent: refresh password, make sure it's on, (re)hang the first filter
            storage.update_account(email, password=password)
            storage.set_enabled(email, True)
            fname = _attach_first_filter(storage, admin_uid, email)
            if kick:
                kick()
            return web.json_response({
                "ok": True, "status": "exists", "filter": fname,
                "filter_set": fname is not None,
                "warning": None if fname else "у владельца нет ни одного фильтра",
            })

        resolved = storage.resolve_server(email)
        if not resolved:
            domain = email.split("@", 1)[-1]
            return web.json_response(
                {"ok": False, "status": "error",
                 "error": f"неизвестный IMAP-сервер для домена {domain} — добавьте его в боте"},
                status=422,
            )
        host, port, security = resolved
        pool = _build_pool(config, storage)
        test_pool = [None] if host in set(config.defaults.direct_hosts or []) else pool
        ok, err, baseline = await asyncio.to_thread(
            _test_login, host, port, email, password, test_pool, security
        )
        if not ok:
            return web.json_response(
                {"ok": False, "status": "error", "error": err or "не удалось войти в почту"},
                status=502,
            )
        storage.add_account(
            email, password, host, port, config.defaults.delete_mode,
            owner_id=admin_uid, security=security,
        )
        if baseline:
            storage.set_baseline(email, *baseline)
        fname = _attach_first_filter(storage, admin_uid, email)
        if kick:
            kick()
        return web.json_response({
            "ok": True, "status": "added", "filter": fname,
            "filter_set": fname is not None,
            "warning": None if fname else "у владельца нет ни одного фильтра",
        })

    # -- list mailboxes -----------------------------------------------------
    async def mailboxes(request):
        accs = storage.get_accounts(owner_id=admin_uid)
        smap = {s.email: s for s in (status.all() if status else [])}
        return web.json_response({"ok": True, "mailboxes": [_mailbox_view(storage, a, smap.get(a.email)) for a in accs]})

    # -- list filters -------------------------------------------------------
    async def filters(request):
        fs = storage.list_filters(admin_uid)
        out = [{"id": f["id"], "name": f["name"], "senders": len(f["senders"]), "used_by": f["used_by"]}
               for f in fs]
        return web.json_response({"ok": True, "filters": out})

    # -- assign a filter to a mailbox --------------------------------------
    async def set_filter(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        fid = data.get("filter_id")
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        if fid in (None, "", 0, "0"):
            storage.assign_filter(email, None)
            return web.json_response({"ok": True, "filter": None})
        fid = int(fid)
        if storage.filter_owner(fid) != admin_uid:
            return web.json_response({"ok": False, "error": "фильтр не найден"}, status=404)
        storage.assign_filter(email, fid)
        f = storage.get_filter(fid)
        return web.json_response({"ok": True, "filter": f["name"] if f else None})

    # -- enable / disable ---------------------------------------------------
    async def set_enabled(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        enabled = bool(data.get("enabled", True))
        storage.set_enabled(email, enabled)
        if kick:
            kick()
        return web.json_response({"ok": True, "enabled": enabled})

    # -- remove (archive) ---------------------------------------------------
    async def remove(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        storage.archive_account(email)  # recoverable: goes to the bot's archive
        if kick:
            kick()
        return web.json_response({"ok": True, "status": "archived"})

    # -- force reconnect one mailbox ---------------------------------------
    async def reconnect(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        if not acc.enabled:
            return web.json_response({"ok": False, "error": "ящик выключен"}, status=409)
        if worker is not None:
            worker.reconnect(email)
        elif kick:
            kick()
        return web.json_response({"ok": True})

    # -- set a mailbox label (name) ----------------------------------------
    async def set_label(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        label = str(data.get("label") or "").strip()[:80]
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        storage.update_account(email, label=label)
        return web.json_response({"ok": True, "label": label})

    # -- probe one mailbox across ALL proxies ------------------------------
    async def probe(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        if worker is None:
            return web.json_response({"ok": False, "error": "воркер недоступен"}, status=503)
        res = await worker.probe_all_ips(email)
        return web.json_response(res)

    # -- proxy inventory (desktop «Прокси» section) ------------------------
    async def proxies_list(request):
        return web.json_response({"ok": True, "proxies": storage.list_proxies(owner_id=admin_uid)})

    async def proxies_add(request):
        data = await _body(request)
        role = str(data.get("role") or "mailbox")
        if role not in ("mailbox", "invalid"):
            role = "mailbox"
        lines = data.get("lines") or []
        if isinstance(lines, str):
            lines = lines.splitlines()
        added = bad = 0
        for raw in lines:
            s = str(raw or "").strip()
            if not s:
                continue
            d = parse_proxy_line(s)
            if not d:
                bad += 1
                continue
            storage.add_proxy(d["host"], int(d["port"]), d.get("user") or "",
                              d.get("password") or "", owner_id=admin_uid, role=role)
            added += 1
        if worker is not None:
            worker.kick()
        return web.json_response({"ok": True, "added": added, "bad": bad})

    async def proxies_remove(request):
        data = await _body(request)
        ids = data.get("ids")
        if ids is None and data.get("id") is not None:
            ids = [data.get("id")]
        removed = 0
        for pid in (ids or []):
            try:
                if storage.proxy_owner(int(pid)) not in (admin_uid, 0):
                    continue
                if storage.remove_proxy(int(pid)):
                    removed += 1
            except Exception:
                pass
        if worker is not None:
            worker.kick()
        return web.json_response({"ok": True, "removed": removed})

    async def mailbox_proxy(request):
        data = await _body(request)
        email = str(data.get("email") or "").strip().lower()
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        pid = data.get("proxy_id")
        pid = int(pid) if pid else None
        if pid is not None and storage.proxy_owner(pid) not in (admin_uid, 0):
            return web.json_response({"ok": False, "error": "прокси не найден"}, status=404)
        storage.set_account_proxy_id(email, pid)
        if worker is not None:
            worker.reconnect(email)
        elif kick:
            kick()
        return web.json_response({"ok": True})

    # -- letters caught for ONE mailbox (metadata only) ---------------------
    async def emails_list(request):
        email = str(request.query.get("email") or "").strip().lower()
        try:
            limit = int(request.query.get("limit") or 100)
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(limit, 500))
        acc = storage.get_account(email)
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "ящик не найден"}, status=404)
        rows = storage.list_emails(email, limit)
        out = [{
            "id": r.get("id"),
            "from": r.get("from_addr") or "",
            "subject": r.get("subject") or "",
            "date": r.get("date_str") or "",
            "received_at": r.get("received_at"),
            "has_body": bool(r.get("html_path")),
        } for r in rows]
        return web.json_response({"ok": True, "email": email, "emails": out})

    # -- body (exported HTML) of one letter ---------------------------------
    async def email_body(request):
        try:
            eid = int(request.query.get("id") or 0)
        except (TypeError, ValueError):
            eid = 0
        row = storage.get_email(eid) if eid else None
        if not row:
            return web.json_response({"ok": False, "error": "письмо не найдено"}, status=404)
        # owner scope: the letter's mailbox must belong to this admin
        acc = storage.get_account(row.get("email") or "")
        if not acc or (acc.owner_id and acc.owner_id != admin_uid):
            return web.json_response({"ok": False, "error": "нет доступа"}, status=403)
        html = ""
        path = row.get("html_path") or ""
        if path:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    html = fh.read()
            except Exception as e:  # noqa: BLE001
                log.warning("email body read failed id=%s: %s", eid, e)
        return web.json_response({
            "ok": True, "id": eid, "email": row.get("email") or "",
            "from": row.get("from_addr") or "", "subject": row.get("subject") or "",
            "date": row.get("date_str") or "", "html": html,
        })

    app = web.Application(middlewares=[auth_mw])
    app.add_routes([
        web.get("/api/health", health),
        web.post("/api/mailbox/take", take),
        web.get("/api/mailboxes", mailboxes),
        web.get("/api/filters", filters),
        web.post("/api/mailbox/filter", set_filter),
        web.post("/api/mailbox/enabled", set_enabled),
        web.post("/api/mailbox/remove", remove),
        web.post("/api/mailbox/reconnect", reconnect),
        web.post("/api/mailbox/label", set_label),
        web.post("/api/mailbox/proxy", mailbox_proxy),
        web.post("/api/mailbox/probe", probe),
        web.get("/api/proxies", proxies_list),
        web.post("/api/proxies/add", proxies_add),
        web.post("/api/proxies/remove", proxies_remove),
        web.get("/api/emails", emails_list),
        web.get("/api/email", email_body),
    ])
    return app
