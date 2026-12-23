"""Telegram control surface (aiogram 3).

Commands (owner only):
  /start, /help
  /add <email> <password> [host] [port]   add a mailbox (host auto-detected if known)
  /del <email>                             remove a mailbox
  /list                                    list mailboxes
  /on <email> | /off <email>               enable / disable polling
  /mode <email> <permanent|trash|off>      deletion behaviour after forwarding
  /kw_add <email> <keyword>                add a sender/subject keyword filter
  /kw_del <email> <keyword>                remove a keyword
  /kw_list <email>                         list keywords (empty = forward everything)
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from datetime import datetime
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from .config import Config
from .imap_client import ImapAccountClient, parse_proxy_line
from .storage import Storage

log = logging.getLogger(__name__)


def human_bytes(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


class ActiveUser(Filter):
    """Lets through the bot's admins (ids from config) and any partner whose request
    the admin approved (status 'active' in the DB). Everyone else — unknown, pending or
    blocked — falls through to the gate router, which runs the approval flow. Checked
    live per event, so approving/blocking a partner takes effect without a restart."""

    def __init__(self, storage: Storage, admin_ids: list[int]) -> None:
        self.storage = storage
        self.admin_ids = set(admin_ids)

    async def __call__(self, event) -> bool:
        user = getattr(event, "from_user", None)  # Message and CallbackQuery both have it
        if not user:
            return False
        if user.id in self.admin_ids:
            return True
        row = self.storage.get_user(user.id)
        return bool(row and row["status"] == "active")


def _owned_account(storage: Storage, acc_id, owner_id: int):
    """The account by id, but only if it belongs to this owner — so a guessed id from
    another partner never resolves. Returns None otherwise (handlers show 'not found')."""
    a = storage.get_account_by_id(acc_id)
    return a if (a and a.owner_id == owner_id) else None


def main_menu_kb(is_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="➕ Добавить почту", callback_data="menu:add")],
        [
            InlineKeyboardButton(text="🧩 Фильтры", callback_data="menu:filters"),
            InlineKeyboardButton(text="📬 Список почт", callback_data="menu:accounts"),
        ],
        [
            InlineKeyboardButton(text="🌐 Прокси", callback_data="menu:proxies"),
            InlineKeyboardButton(text="🗄 Архив", callback_data="menu:archive"),
        ],
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="menu:home")],
    ]
    if is_admin:
        rows.insert(0, [
            InlineKeyboardButton(text="👑 Партнёры", callback_data="adm:home"),
            InlineKeyboardButton(text="🗄 Серверы", callback_data="srv:home"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# --- Persistent reply keyboard (the bar that stays below the input, always visible) ---
# The labels double as the router keys, so the handlers match on this exact text.
BTN_ADD = "➕ Добавить почту"
BTN_LIST = "📬 Список почт"
BTN_FILTERS = "🧩 Фильтры"
BTN_ARCHIVE = "🗄 Архив"
BTN_STATUS = "📶 Статус"
BTN_TRAFFIC = "📊 Трафик"
BTN_PROXIES = "🌐 Прокси"
BTN_HOME = "🏠 Меню"

MENU_BAR_HINT = "⌨️ Быстрые кнопки снизу — всегда под рукой 👇"


BTN_PARTNERS = "👑 Партнёры"


def reply_menu_kb(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Persistent bar under the text field. Stays visible across the whole chat
    (is_persistent), shrinks to a neat size (resize_keyboard). Tapping a button sends
    its label as text, which the matching @router.message(F.text == ...) handler opens."""
    keyboard = [
        [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_LIST)],
        [KeyboardButton(text=BTN_FILTERS), KeyboardButton(text=BTN_ARCHIVE)],
        [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_TRAFFIC)],
        [KeyboardButton(text=BTN_PROXIES), KeyboardButton(text=BTN_HOME)],
    ]
    if is_admin:
        keyboard.append([KeyboardButton(text=BTN_PARTNERS)])
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        is_persistent=True,
    )


def main_menu_text(storage: Storage, status, owner_id: int) -> str:
    accs = storage.get_accounts(owner_id=owner_id)
    total = len(accs)
    enabled = sum(1 for a in accs if a.enabled)
    mine = {a.email for a in accs}
    connected = sum(1 for s in status.all() if s.connected and s.email in mine) if status else 0
    return (
        "🏠 <b>Inbox Manager</b>\n\n"
        f"📮 Ящиков: <b>{total}</b>   ·   включено: <b>{enabled}</b>   ·   "
        f"на связи: <b>{connected}</b>\n\n"
        "Выберите действие:"
    )


class AddAccount(StatesGroup):
    waiting = State()
    server = State()   # asking for an unknown provider's IMAP server during add


ADD_PROMPT = (
    "➕ <b>Добавить почту</b>\n\n"
    "Пришли ящики любым способом:\n"
    "• одной строкой <code>mail:pass</code>\n"
    "• списком — по одной <code>mail:pass</code> на строку\n"
    "• или <b>.txt-файлом</b> с такими строками\n\n"
    "IMAP-хост определю сам для t-online / web.de / gmx и др. "
    "Если провайдер незнаком — спрошу сервер и запомню его на будущее. "
    "Мусор после пароля (через пробел) отброшу. "
    "Сообщение с паролями удалю сразу после разбора."
)


def _cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✖ Отмена", callback_data="add:cancel")]]
    )


def parse_cred(line: str) -> tuple[str, str] | None:
    """'mail:pass' -> (email, password). Password = the token right after the
    first colon, up to the first whitespace; anything after a space is dropped."""
    line = line.strip()
    if ":" not in line:
        return None
    email, rest = line.split(":", 1)
    email = email.strip().strip("<>").strip()
    tokens = rest.split()
    password = tokens[0] if tokens else ""
    if "@" not in email or not password:
        return None
    return email, password


def parse_server_spec(line: str) -> tuple[str, str, int, str] | None:
    """'domain:host:port' or 'domain:host:port:ssl|starttls' -> (domain, host, port, security).
    Security aliases: ssl/tls/993 -> ssl; starttls/143 -> starttls. None if malformed."""
    parts = [p.strip() for p in (line or "").strip().split(":")]
    if len(parts) < 3:
        return None
    domain, host, port = parts[0], parts[1], parts[2]
    domain = domain.lower().lstrip("@")
    if "." not in domain or not host or not port.isdigit():
        return None
    sec_raw = parts[3].lower() if len(parts) >= 4 and parts[3] else "ssl"
    if sec_raw in ("starttls", "tls143", "143"):
        security = "starttls"
    else:
        security = "ssl"
    return domain, host, int(port), security


def _build_pool(config: Config, storage: Storage) -> list:
    """Full proxy pool (primary + backups, exact-duplicate sessions removed), so the
    add wizard can try them one by one instead of failing on a single bad proxy."""
    primary = storage.effective_proxy(config.proxy_dict)
    if not primary:
        return [None]  # no proxy configured -> connect directly
    pool = [primary]
    seen = {(primary.get("host"), primary.get("port"), primary.get("user"))}
    for line in config.proxy.backups:
        d = parse_proxy_line(str(line))
        if d:
            k = (d.get("host"), d.get("port"), d.get("user"))
            if k not in seen:
                pool.append(d)
                seen.add(k)
    return pool


def _test_login(
    host: str, port: int, email: str, password: str, pool: list, security: str = "ssl"
) -> tuple[bool, str, tuple[int, int] | None]:
    """Try logging in through each proxy in the pool until one works. Returns
    (ok, error, (UIDVALIDITY, UIDNEXT) of INBOX or None). A bad/flaky proxy no longer
    blocks adding a valid mailbox — only a failure on EVERY proxy (usually wrong
    credentials) is reported as not authorized. The INBOX position is read in the same
    session so the mailbox is watched from THIS moment, not from whenever the worker
    gets round to its first pass (mail sent in between used to be silently skipped)."""
    last_err = "не удалось подключиться"
    for proxy in pool or [None]:
        client = ImapAccountClient(host, port, email, password, proxy=proxy, security=security)
        try:
            client.connect()
            try:
                baseline = client.folder_baseline()
            except Exception:  # noqa: BLE001 — login worked; worker sets it later
                baseline = None
            return True, "", baseline
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:200]
        finally:
            try:
                client.close()
            except Exception:
                pass
    return False, last_err, None


async def _add_one(
    storage: Storage, config: Config, pool: list, me: int,
    email: str, password: str, host: str, port: int, security: str,
) -> tuple[str, str]:
    """Test-login then add or update one mailbox for owner `me`.
    Returns (outcome, err) where outcome is 'added' | 'updated' | 'taken' | 'authfail'."""
    existing = storage.get_account(email)
    if existing and existing.owner_id != me:
        return "taken", ""
    test_pool = [None] if host in set(config.defaults.direct_hosts or []) else pool
    ok, err, baseline = await asyncio.to_thread(
        _test_login, host, port, email, password, test_pool, security
    )
    if not ok:
        return "authfail", err
    if existing:
        storage.update_account(email, password, host, port, security=security)
        if baseline:  # keep an existing watermark: it may have unprocessed mail
            storage.set_baseline(email, *baseline, only_if_missing=True)
        return "updated", ""
    storage.add_account(email, password, host, port, config.defaults.delete_mode,
                        owner_id=me, security=security)
    if baseline:
        storage.set_baseline(email, *baseline)
    return "added", ""


def _add_summary_lines(added, updated, auth_fail, taken, bad_fmt) -> list[str]:
    def esc(s: object) -> str:
        return html.escape(str(s))
    lines: list[str] = []
    if added:
        lines.append("✅ <b>Добавлено:</b> " + ", ".join(esc(e) for e in added))
    if updated:
        lines.append("♻️ <b>Обновлено:</b> " + ", ".join(esc(e) for e in updated))
    if auth_fail:
        lines.append("⛔ <b>Не авторизовано:</b>")
        lines += [f"   • {esc(e)} — {esc(err)}" for e, err in auth_fail]
    if taken:
        lines.append("🚫 <b>Уже в работе у другого пользователя:</b> "
                     + ", ".join(esc(e) for e in taken))
    if bad_fmt:
        lines.append(f"⚠️ Пропущено нераспознанных строк: {bad_fmt}")
    return lines


async def _finish_add(msg, state, added, updated, auth_fail, taken, bad_fmt, still_unknown) -> None:
    """Render the add result, offer the filter step if anything is now in work."""
    targets = added + updated
    if targets:
        await state.set_state(AssignFlow.pick)
        await state.update_data(emails=targets)
    else:
        await state.clear()
    lines = _add_summary_lines(added, updated, auth_fail, taken, bad_fmt)
    if still_unknown:
        lines.append("❓ <b>Сервер не задан, пропущено:</b> "
                     + ", ".join(html.escape(d) for d in still_unknown))
    if targets:
        lines.append("\nЗелёные ящики уже в работе — ловлю новые письма с этого момента.")
    rows = []
    if targets:
        rows.append([InlineKeyboardButton(text="🧩 Настроить фильтр", callback_data="asg:open")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    body = "\n".join(lines) or "Готово."
    try:
        await msg.edit_text(body, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await msg.answer(body, reply_markup=kb, parse_mode="HTML")


class FilterFlow(StatesGroup):
    new_name = State()
    rename = State()
    add_senders = State()


class AssignFlow(StatesGroup):
    pick = State()      # choosing a filter (buttons); emails kept in FSM data
    senders = State()   # typing extra per-mailbox keywords


def _back_kb(cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅ Назад", callback_data=cb)]]
    )


async def _safe_edit(cq: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await cq.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e).lower():
            await cq.message.answer(text, reply_markup=kb, parse_mode="HTML")


def _split_patterns(text: str) -> list[str]:
    out: list[str] = []
    for chunk in (text or "").replace(",", "\n").splitlines():
        s = chunk.strip()
        if s:
            out.append(s)
    return out


def filters_view(storage: Storage, owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
    filters = storage.list_filters(owner_id=owner_id)
    if not filters:
        text = (
            "🧩 <b>Фильтры</b>\n\n"
            "Пока нет ни одного фильтра.\n"
            "Фильтр — именованный набор отправителей, который можно повесить на ящик."
        )
    else:
        lines = ["🧩 <b>Фильтры</b>\n"]
        for f in filters:
            senders = ", ".join(f["senders"]) if f["senders"] else "—"
            lines.append(
                f"• <b>{html.escape(f['name'])}</b> ({len(f['senders'])}): {html.escape(senders)}"
            )
        lines.append("\nТапни фильтр, чтобы изменить.")
        text = "\n".join(lines)
    rows = [
        [InlineKeyboardButton(text=f"✏️ {f['name']}", callback_data=f"flt:open:{f['id']}")]
        for f in filters
    ]
    rows.append([InlineKeyboardButton(text="➕ Новый фильтр", callback_data="flt:new")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def filter_detail_view(storage: Storage, fid: int, owner_id: int):
    f = storage.get_filter(fid)
    if not f or f["owner_id"] != owner_id:
        return None
    if f["senders"]:
        senders = "\n".join(f"  • {html.escape(s)}" for s in f["senders"])
    else:
        senders = "  (пусто — такой фильтр пропускает все письма)"
    text = (
        f"🧩 <b>{html.escape(f['name'])}</b>\n"
        f"Отправители ({len(f['senders'])}):\n{senders}\n\n"
        f"Используется ящиками: {f['used_by']}"
    )
    rows = [
        [
            InlineKeyboardButton(text="➕ Добавить слова", callback_data=f"flt:addkw:{fid}"),
            InlineKeyboardButton(text="➖ Удалить слово", callback_data=f"flt:delkw:{fid}"),
        ],
        [
            InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"flt:rename:{fid}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"flt:del:{fid}"),
        ],
        [
            InlineKeyboardButton(text="⬅ К фильтрам", callback_data="menu:filters"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home"),
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def filter_delkw_view(storage: Storage, fid: int, owner_id: int):
    f = storage.get_filter(fid)
    if not f or f["owner_id"] != owner_id:
        return None
    rows = [
        [InlineKeyboardButton(text=f"➖ {s}", callback_data=f"flt:rmkw:{fid}:{i}")]
        for i, s in enumerate(f["senders"])
    ]
    rows.append([InlineKeyboardButton(text="⬅ Назад", callback_data=f"flt:open:{fid}")])
    text = (
        f"🧩 <b>{html.escape(f['name'])}</b>\nНажми слово, чтобы удалить:"
        if f["senders"]
        else f"🧩 <b>{html.escape(f['name'])}</b>\nСлов нет."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def assign_picker(
    storage: Storage, emails: list[str], owner_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    filters = storage.list_filters(owner_id=owner_id)
    rows = [
        [InlineKeyboardButton(text=f"🧩 {f['name']}", callback_data=f"asg:set:{f['id']}")]
        for f in filters
    ]
    rows.append([InlineKeyboardButton(text="➖ Без фильтра", callback_data="asg:set:0")])
    rows.append([InlineKeyboardButton(text="➕ Создать фильтр", callback_data="flt:new")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    head = "Выбери фильтр для: " + ", ".join(html.escape(e) for e in emails)
    if not filters:
        head += "\n\nФильтров пока нет — создай новый или оставь без фильтра (ловит всё)."
    return head, InlineKeyboardMarkup(inline_keyboard=rows)


_MODE_NAMES = {"permanent": "🔴 перманентно", "trash": "🗑 в корзину", "off": "⏸ не удалять"}


class ProxyFlow(StatesGroup):
    paste = State()      # typing a custom proxy line for one mailbox (acc_id in FSM data)
    add = State()        # typing proxy line(s) to add to the owner's inventory


class ServerFlow(StatesGroup):
    add = State()        # admin typing domain:host:port[:security] line(s) for the directory


def _proxy_line(host: str, port, user: str | None, pw: str | None) -> str:
    """host:port or host:port:user:pass (what parse_proxy_line understands)."""
    if user or pw:
        return f"{host}:{port}:{user or ''}:{pw or ''}"
    return f"{host}:{port}"


def _proxy_short(line: str) -> str:
    """Human label for a stored proxy line — host:port only (password hidden)."""
    d = parse_proxy_line((line or "").strip())
    return f"{d['host']}:{d['port']}" if d else (line or "").strip()


def _account_proxy_label(storage: Storage, a) -> str:
    """How a mailbox's IP assignment reads in the menu: a pinned inventory proxy, a
    legacy free-text pin, or auto (smart spread)."""
    if a.proxy_id:
        p = storage.get_proxy(a.proxy_id)
        base = f"{p['host']}:{p['port']}" if p else f"#{a.proxy_id}"
        return base + " (закреплён)"
    if (a.proxy or "").strip():
        return _proxy_short(a.proxy) + " (закреплён)"
    return "авто"


def _override_choices(config: Config) -> list[dict]:
    """Known proxies to quick-pick from (config primary + backups), de-duplicated.
    Order is deterministic so the index used in a button maps back to the same proxy."""
    out: list[dict] = []
    p = config.proxy
    if p.host:
        out.append({"line": _proxy_line(p.host, p.port, p.user, p.password),
                    "label": f"{p.host}:{p.port}", "tag": "основная"})
    for line in p.backups:
        d = parse_proxy_line(str(line))
        if d:
            out.append({"line": str(line).strip(), "label": f"{d['host']}:{d['port']}", "tag": ""})
    seen: set = set()
    uniq: list[dict] = []
    for c in out:
        d = parse_proxy_line(c["line"])
        k = (d["host"], d["port"], d.get("user")) if d else (c["line"],)
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq


def _account_status(status, email: str):
    """Live AccountStatus for a mailbox, or None (without creating one)."""
    if not status:
        return None
    return next((x for x in status.all() if x.email == email), None)


def _ago(ts: int | None) -> str:
    if not ts:
        return "никогда"
    sec = int(datetime.now().timestamp() - ts)
    if sec < 60:
        return f"{sec} сек назад"
    if sec < 3600:
        return f"{sec // 60} мин назад"
    if sec < 86400:
        return f"{sec // 3600} ч назад"
    return f"{sec // 86400} дн назад"


def _retry_hint(s) -> str:
    """Note for a disconnected, cooling-down mailbox: when the next reconnect is due."""
    if not s or s.connected or not getattr(s, "next_retry_at", 0):
        return ""
    sec = int(s.next_retry_at - time.time())
    when = datetime.fromtimestamp(s.next_retry_at).strftime("%H:%M:%S")
    tag = "⏳ отлёживается" if getattr(s, "cooling", False) else "🔁 быстрый повтор"
    if sec <= 0:
        return f"{tag}, попытка сейчас"
    human = f"{sec // 60} мин" if sec >= 60 else f"{sec} сек"
    return f"{tag}, след. попытка в {when} (через {human})"


def accounts_view(storage: Storage, owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
    accs = storage.get_accounts(owner_id=owner_id)
    if not accs:
        rows = [
            [InlineKeyboardButton(text="➕ Добавить почту", callback_data="menu:add")],
            [InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")],
        ]
        return "📬 Список почт пуст. Добавь ящик.", InlineKeyboardMarkup(inline_keyboard=rows)
    lines = ["📬 <b>Список почт</b>\n"]
    rows = []
    for a in accs:
        cnt = storage.count_emails(a.email)
        last = _ago(storage.last_email_at(a.email))
        flt = a.filter_name or "—"
        extra = ", ".join(a.keywords)
        filt_txt = flt + (f" +[{extra}]" if extra else "")
        mark = "✅" if a.enabled else "⛔"
        lines.append(
            f"{mark} <b>{html.escape(a.email)}</b>\n"
            f"   фильтр: {html.escape(filt_txt)} · писем: {cnt} · последнее: {last}"
        )
        rows.append(
            [InlineKeyboardButton(text=f"📬 {a.email}", callback_data=f"acc:open:{a.id}")]
        )
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def account_detail_view(storage: Storage, acc_id: int, status=None, owner_id: int = 0):
    a = _owned_account(storage, acc_id, owner_id)
    if not a:
        return None
    cnt = storage.count_emails(a.email)
    last = _ago(storage.last_email_at(a.email))
    flt = a.filter_name or "—"
    extra = ", ".join(a.keywords) if a.keywords else "—"
    prox = _account_proxy_label(storage, a)
    # Live connection line (from the worker's status registry, if available)
    s = _account_status(status, a.email)
    conn_lines = ""
    if s:
        dot = "🟢 на связи" if s.connected else "🔴 нет соединения"
        ip = f" · IP: {html.escape(s.proxy_label)}" if s.proxy_label else ""
        conn_lines = f"\nСвязь: {dot}{ip}"
        if not s.connected and s.last_error:
            conn_lines += f"\n   ошибка: {html.escape(s.last_error[:120])}"
        if s.verify_note:
            conn_lines += f"\n   проверка: {html.escape(s.verify_note)}"
        hint = _retry_hint(s)
        if hint:
            conn_lines += f"\n   {html.escape(hint)}"
    text = (
        f"📬 <b>{html.escape(a.email)}</b>\n"
        f"<code>{html.escape(a.email)}:{html.escape(a.password)}</code>\n\n"
        f"Статус: {'✅ включён' if a.enabled else '⛔ выключен'}\n"
        f"Хост: {html.escape(a.imap_host)}:{a.imap_port}"
        f"{' · STARTTLS' if a.security == 'starttls' else ''}\n"
        f"Прокси: {html.escape(prox)}{conn_lines}\n"
        f"Фильтр: {html.escape(flt)}\n"
        f"Доп. слова: {html.escape(extra)}\n"
        f"Режим удаления: {_MODE_NAMES.get(a.delete_mode, a.delete_mode)}\n"
        f"Писем поймано: {cnt}\n"
        f"Последнее письмо: {last}"
    )
    rows = [
        [InlineKeyboardButton(text="📖 Посмотреть письма", callback_data=f"acc:emails:{a.id}")],
        [InlineKeyboardButton(text=f"🌐 Прокси: {prox}", callback_data=f"acc:proxy:{a.id}")],
        [
            InlineKeyboardButton(
                text=f"🔁 Режим: {_MODE_NAMES.get(a.delete_mode, a.delete_mode)}",
                callback_data=f"acc:mode:{a.id}",
            ),
            InlineKeyboardButton(
                text="⏸ Выключить" if a.enabled else "▶️ Включить",
                callback_data=f"acc:toggle:{a.id}",
            ),
        ],
        [InlineKeyboardButton(text="🧩 Сменить фильтр", callback_data=f"acc:filter:{a.id}")],
    ]
    if a.keywords:
        rows.append(
            [InlineKeyboardButton(text="➖ Убрать доп. слова", callback_data=f"acc:delkw:{a.id}")]
        )
    rows += [
        [InlineKeyboardButton(text="🗂 Удалить в архив", callback_data=f"acc:del:{a.id}")],
        [
            InlineKeyboardButton(text="⬅ К списку", callback_data="menu:accounts"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home"),
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def account_proxy_view(storage: Storage, config: Config, acc_id: int, owner_id: int):
    a = _owned_account(storage, acc_id, owner_id)
    if not a:
        return None
    cur_lbl = _account_proxy_label(storage, a)
    proxies = storage.list_proxies(owner_id=owner_id)
    text = (
        f"🌐 <b>Прокси для {html.escape(a.email)}</b>\n\n"
        f"Сейчас: <b>{html.escape(cur_lbl)}</b>\n\n"
        "• <b>Авто</b> — бот сам ставит ящик на наименее загруженный IP под лимитом "
        "(прямой IP сервера заполняется первым, прокси берут перелив).\n"
        "• Либо закрепи конкретный прокси из своих.\n\n"
        "Смена применяется на лету — ящик переподключится на новом IP."
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=("✅ " if not a.proxy_id and not (a.proxy or '').strip() else "")
                              + "🔀 Авто (умное распределение)", callback_data=f"acc:pxauto:{a.id}")]
    ]
    for p in proxies:
        mark = "✅ " if a.proxy_id == p["id"] else ""
        lbl = p["label"] or f"{p['host']}:{p['port']}"
        rows.append([InlineKeyboardButton(
            text=f"{mark}{lbl} · почт: {p['pins']}", callback_data=f"acc:pxset:{a.id}:{p['id']}"
        )])
    rows.append([InlineKeyboardButton(text="➕ Вставить разовую строку", callback_data=f"acc:pxpaste:{a.id}")])
    rows.append([InlineKeyboardButton(text="🌐 Управлять прокси", callback_data="menu:proxies")])
    rows.append([InlineKeyboardButton(text="⬅ К ящику", callback_data=f"acc:open:{a.id}")])
    if not proxies:
        text += "\n\n⚠️ У тебя нет прокси. Добавь их в «🌐 Управлять прокси» — тогда сможешь закрепить."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def proxies_view(storage: Storage, owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """A owner's proxy inventory: each with how many of their mailboxes use it."""
    proxies = storage.list_proxies(owner_id=owner_id)
    lines = ["🌐 <b>Мои прокси</b>\n"]
    if not proxies:
        lines.append("Пока пусто. Добавь прокси строкой <code>host:port:user:pass</code> "
                     "(можно несколько, по одной в строке).")
    else:
        lines.append(f"Всего: {len(proxies)}. Нажми, чтобы удалить.\n")
        for p in proxies:
            lbl = p["label"] or f"{p['host']}:{p['port']}"
            st = f" · {p['last_status']}" if p["last_status"] else ""
            lines.append(f"• <b>{html.escape(lbl)}</b> — почт: {p['pins']}{html.escape(st)}")
    rows = [[InlineKeyboardButton(text="➕ Добавить прокси", callback_data="px:add")]]
    for p in proxies:
        lbl = p["label"] or f"{p['host']}:{p['port']}"
        rows.append([InlineKeyboardButton(text=f"🗑 {lbl} (почт: {p['pins']})",
                                          callback_data=f"px:del:{p['id']}")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def servers_view(storage: Storage) -> tuple[str, InlineKeyboardMarkup]:
    """The shared IMAP-server directory (admin only). Built-in providers aren't listed —
    they resolve automatically; this is the base grown from unknown ones."""
    servers = storage.list_imap_servers()
    lines = ["🗄 <b>Серверы IMAP</b> (общий справочник)\n"]
    if not servers:
        lines.append("Пока пусто. web.de, gmx, t-online и другие известные определяются сами.\n"
                     "Добавь неизвестный строкой <code>домен:сервер:порт[:starttls]</code>.")
    else:
        lines.append(f"Всего: {len(servers)}. Нажми, чтобы удалить.\n")
        for s in servers:
            sec = "" if s["security"] == "ssl" else " · STARTTLS"
            lines.append(f"• <b>{html.escape(s['domain'])}</b> → "
                         f"{html.escape(s['host'])}:{s['port']}{sec}")
    rows = [[InlineKeyboardButton(text="➕ Добавить сервер", callback_data="srv:add")]]
    for s in servers:
        rows.append([InlineKeyboardButton(text=f"🗑 {s['domain']}",
                                          callback_data=f"srv:del:{s['id']}")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def account_delkw_view(storage: Storage, acc_id: int, owner_id: int):
    a = _owned_account(storage, acc_id, owner_id)
    if not a:
        return None
    if not a.keywords:
        text = f"📬 <b>{html.escape(a.email)}</b>\nДоп. слов нет."
        rows = [[InlineKeyboardButton(text="⬅ К ящику", callback_data=f"acc:open:{acc_id}")]]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)
    text = (
        f"📬 <b>{html.escape(a.email)}</b>\n"
        "Нажми слово, чтобы убрать его из доп. фильтров:"
    )
    rows = [
        [InlineKeyboardButton(text=f"➖ {s}", callback_data=f"acc:rmkw:{acc_id}:{i}")]
        for i, s in enumerate(a.keywords)
    ]
    rows.append([InlineKeyboardButton(text="⬅ К ящику", callback_data=f"acc:open:{acc_id}")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


EML_PAGE = 10


def _trim(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _email_label(e: dict) -> str:
    dt = datetime.fromtimestamp(e["received_at"]).strftime("%d.%m %H:%M")
    return f"{dt} · {_trim(e['from_addr'], 20)} · {_trim(e['subject'], 28)}"


def emails_view(storage: Storage, acc_id: int, page: int = 0, owner_id: int = 0):
    a = _owned_account(storage, acc_id, owner_id)
    if not a:
        return None
    items = storage.list_emails(a.email, limit=1000)
    total = len(items)
    if total == 0:
        rows = [[InlineKeyboardButton(text="⬅ К ящику", callback_data=f"acc:open:{acc_id}")]]
        return (
            f"📖 <b>{html.escape(a.email)}</b>\n\nПисем пока нет.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )
    pages = (total + EML_PAGE - 1) // EML_PAGE
    page = max(0, min(page, pages - 1))
    chunk = items[page * EML_PAGE : (page + 1) * EML_PAGE]
    text = (
        f"📖 <b>{html.escape(a.email)}</b> · писем: {total} "
        f"(стр. {page + 1}/{pages})\nТапни письмо, чтобы открыть HTML."
    )
    rows = [
        [InlineKeyboardButton(text=_email_label(e), callback_data=f"eml:show:{e['id']}")]
        for e in chunk
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅", callback_data=f"eml:list:{acc_id}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="➡", callback_data=f"eml:list:{acc_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="📥 Все письма", callback_data=f"eml:all:{acc_id}")])
    rows.append(
        [
            InlineKeyboardButton(text="⬅ К ящику", callback_data=f"acc:open:{acc_id}"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home"),
        ]
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _days_left(archived_at: int, keep: int = 7) -> float:
    left = keep - (datetime.now().timestamp() - archived_at) / 86400
    return max(0.0, left)


def archive_view(storage: Storage, owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
    items = storage.list_archived(owner_id=owner_id)
    if not items:
        rows = [[InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")]]
        return "🗄 Архив пуст.", InlineKeyboardMarkup(inline_keyboard=rows)
    lines = ["🗄 <b>Архив</b> (хранится 7 дней)\n"]
    rows = []
    for it in items:
        d = datetime.fromtimestamp(it["archived_at"]).strftime("%d.%m")
        lines.append(
            f"• {html.escape(it['email'])} — удалён {d}, "
            f"осталось ~{_days_left(it['archived_at']):.0f} дн"
        )
        rows.append(
            [InlineKeyboardButton(text=f"🗄 {it['email']}", callback_data=f"arc:open:{it['id']}")]
        )
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def archive_detail_view(storage: Storage, arc_id: int, owner_id: int):
    it = storage.get_archived(arc_id)
    if not it or (it["owner_id"] or 0) != owner_id:
        return None
    snap = json.loads(it["snapshot"])
    d = datetime.fromtimestamp(it["archived_at"]).strftime("%d.%m.%Y %H:%M")
    text = (
        f"🗄 <b>{html.escape(it['email'])}</b>\n"
        f"Удалён: {d}\n"
        f"Осталось в архиве: ~{_days_left(it['archived_at']):.0f} дн\n"
        f"Писем в истории: {storage.count_emails(it['email'])}\n"
        f"Доп. слов: {len(snap.get('keywords', []))}"
    )
    rows = [
        [InlineKeyboardButton(text="♻️ Восстановить", callback_data=f"arc:restore:{arc_id}")],
        [InlineKeyboardButton(text="🗑 Удалить навсегда", callback_data=f"arc:del:{arc_id}")],
        [
            InlineKeyboardButton(text="⬅ К архиву", callback_data="menu:archive"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home"),
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _user_label(u: dict) -> str:
    name = u["name"] or f"id {u['tg_id']}"
    return f"{name} (id {u['tg_id']})"


def admin_home_view(storage: Storage) -> tuple[str, InlineKeyboardMarkup]:
    pending = storage.list_users(role="partner", status="pending")
    active = storage.list_users(role="partner", status="active")
    blocked = storage.list_users(role="partner", status="blocked")
    lines = ["👑 <b>Партнёры</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []
    if pending:
        lines.append(f"⏳ <b>Заявки</b> ({len(pending)}):")
        for u in pending:
            lines.append(f"• {html.escape(_user_label(u))}")
            rows.append([
                InlineKeyboardButton(text=f"✅ Одобрить {u['name'] or u['tg_id']}",
                                     callback_data=f"adm:approve:{u['id']}"),
                InlineKeyboardButton(text="✖", callback_data=f"adm:reject:{u['id']}"),
            ])
        lines.append("")
    if active:
        lines.append(f"🟢 <b>Активные</b> ({len(active)}):")
        for u in active:
            n = storage.count_accounts(u["id"])
            lines.append(f"• {html.escape(_user_label(u))} — почт: {n}")
            rows.append([InlineKeyboardButton(
                text=f"👤 {u['name'] or u['tg_id']} ({n})", callback_data=f"adm:user:{u['id']}"
            )])
        lines.append("")
    if blocked:
        lines.append(f"⛔ <b>Заблокированы</b> ({len(blocked)}):")
        for u in blocked:
            rows.append([InlineKeyboardButton(
                text=f"🚫 {u['name'] or u['tg_id']}", callback_data=f"adm:user:{u['id']}"
            )])
    if not (pending or active or blocked):
        lines.append("Партнёров пока нет. Дай человеку ссылку на бота — он нажмёт «Старт», "
                     "и его заявка появится здесь.")
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def admin_user_view(storage: Storage, uid: int, status=None):
    u = storage.get_user_by_id(uid)
    if not u or u["role"] == "admin":
        return None
    accs = storage.get_accounts(owner_id=uid)
    st_badge = {"active": "🟢 активен", "pending": "⏳ заявка", "blocked": "⛔ заблокирован"}
    lines = [
        f"👤 <b>{html.escape(_user_label(u))}</b>",
        f"Статус: {st_badge.get(u['status'], u['status'])}",
        f"Почт в работе: {len(accs)}\n",
    ]
    if accs:
        for a in accs:
            s = _account_status(status, a.email)
            dot = "🟢" if (s and s.connected) else ("🔴" if s else "⚪")
            cnt = storage.count_emails(a.email)
            mark = "" if a.enabled else "⛔ "
            lines.append(f"{dot} {mark}{html.escape(a.email)} · писем: {cnt} · "
                         f"последнее: {_ago(storage.last_email_at(a.email))}")
    else:
        lines.append("— пока ни одной почты —")
    rows: list[list[InlineKeyboardButton]] = []
    if u["status"] == "pending":
        rows.append([InlineKeyboardButton(text="✅ Одобрить", callback_data=f"adm:approve:{uid}")])
    if u["status"] == "active":
        rows.append([InlineKeyboardButton(text="⛔ Заблокировать", callback_data=f"adm:block:{uid}")])
    if u["status"] == "blocked":
        rows.append([InlineKeyboardButton(text="▶️ Разблокировать", callback_data=f"adm:unblock:{uid}")])
    rows.append([InlineKeyboardButton(text="🗑 Удалить партнёра", callback_data=f"adm:del:{uid}")])
    rows.append([
        InlineKeyboardButton(text="⬅ К партнёрам", callback_data="adm:home"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


HELP = (
    "Inbox Manager\n\n"
    "Пользуйся кнопками: напиши /start (или любой текст) — откроется главное меню:\n"
    "• ➕ Добавить почту — мастер (список / .txt / одна строка mail:pass)\n"
    "• 🧩 Фильтры — именованные наборы отправителей\n"
    "• 📬 Список почт — ящики, письма, детали, смена режима/фильтра\n"
    "• 🗄 Архив — удалённые ящики (7 дней, восстановление)\n\n"
    "Новое письмо приходит коротко (Логин / От / Тема) + кнопка «Показать письмо».\n\n"
    "Команды-дублёры (на всякий случай):\n"
    "/add email pass [host] [port] · /del · /list · /on · /off\n"
    "/mode email permanent|trash|off · /kw_add · /kw_del · /kw_list\n"
    "/status — состояние ящиков · /traffic — расход трафика\n"
)


def build_router(
    storage: Storage, config: Config, status=None, on_accounts_changed=None,
    bot_username: str = "",
) -> Router:
    router = Router()
    # Nudges the mail worker to re-read the account list now instead of within 15 s.
    kick = on_accounts_changed or (lambda: None)
    admin_ids = set(config.telegram.admin_ids)
    router.message.filter(ActiveUser(storage, config.telegram.admin_ids))
    router.callback_query.filter(ActiveUser(storage, config.telegram.admin_ids))

    def acting(event) -> dict:
        """The DB user record for whoever sent this event. A config admin not yet in the
        DB (e.g. added to config after first run) is seeded on the spot."""
        u = event.from_user
        row = storage.get_user(u.id)
        if row is None and u.id in admin_ids:
            storage.ensure_admin(u.id, name=(u.username or u.full_name or ""))
            row = storage.get_user(u.id)
        return row or {"id": 0, "role": "partner", "status": "active", "tg_id": u.id}

    def oid(event) -> int:
        return acting(event)["id"]

    def is_admin(event) -> bool:
        return acting(event)["role"] == "admin"

    async def show_main(event, message: Message) -> None:
        await message.answer(
            main_menu_text(storage, status, oid(event)),
            reply_markup=main_menu_kb(is_admin(event)), parse_mode="HTML",
        )

    async def send_status(event, message: Message) -> None:
        if status is None:
            await message.answer("Статус недоступен.")
            return
        mine = {a.email for a in storage.get_accounts(owner_id=oid(event))}
        rows = [s for s in status.all() if s.email in mine]
        if not rows:
            await message.answer("Нет активных ящиков.")
            return
        now = time.time()
        lines = []
        for s in rows:
            state = "🟢 подключён" if s.connected else "🔴 отключён"
            ago = f"{int(now - s.last_ok)} сек назад" if s.last_ok else "ещё не было"
            line = f"{s.email}: {state}, проверок {s.checks}, последняя {ago}"
            if s.last_error:
                line += f"\n   ошибка: {s.last_error[:120]}"
            hint = _retry_hint(s)
            if hint:
                line += f"\n   {hint}"
            lines.append(line)
        await message.answer("\n".join(lines))

    async def send_traffic(event, message: Message) -> None:
        t = storage.traffic_summary(owner_id=oid(event))
        td, tot = t["today"], t["total"]
        lines = [
            "📊 Трафик (оценка по размеру писем):",
            f"Сегодня: ↓ {human_bytes(td['down'])}  ↑ {human_bytes(td['up'])}  писем {td['emails']}",
            f"Всего:   ↓ {human_bytes(tot['down'])}  ↑ {human_bytes(tot['up'])}  писем {tot['emails']}",
        ]
        if t["per_account"]:
            lines.append("")
            for a in t["per_account"][:15]:
                lines.append(f"{a['email']}: ↓{human_bytes(a['down'])} ↑{human_bytes(a['up'])}")
        lines.append("\nЧерез прокси фактический объём ~ +10–30%, и провайдер считает ×2.")
        await message.answer("\n".join(lines))

    @router.message(Command("start", "menu"))
    async def cmd_menu(message: Message, state: FSMContext) -> None:
        await state.clear()
        # Install / refresh the persistent bar first, then the inline menu.
        await message.answer(MENU_BAR_HINT, reply_markup=reply_menu_kb(is_admin(message)))
        await show_main(message, message)

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(HELP)

    # ---- Persistent reply-keyboard buttons. Registered BEFORE the FSM state handlers
    # and the catch-all, and keyed on exact text with no state filter, so a tap always
    # navigates (and cancels any half-finished wizard) instead of being read as input.
    @router.message(F.text == BTN_LIST)
    async def rb_list(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = accounts_view(storage, oid(message))
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    @router.message(F.text == BTN_FILTERS)
    async def rb_filters(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = filters_view(storage, oid(message))
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    @router.message(F.text == BTN_ARCHIVE)
    async def rb_archive(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = archive_view(storage, oid(message))
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    @router.message(F.text == BTN_STATUS)
    async def rb_status(message: Message, state: FSMContext) -> None:
        await state.clear()
        await send_status(message, message)

    @router.message(F.text == BTN_TRAFFIC)
    async def rb_traffic(message: Message, state: FSMContext) -> None:
        await state.clear()
        await send_traffic(message, message)

    @router.message(F.text == BTN_PROXIES)
    async def rb_proxies(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = proxies_view(storage, oid(message))
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    @router.message(F.text == BTN_PARTNERS)
    async def rb_partners(message: Message, state: FSMContext) -> None:
        await state.clear()
        if not is_admin(message):
            return
        text, kb = admin_home_view(storage)
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    @router.message(F.text == BTN_HOME)
    async def rb_home(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show_main(message, message)

    @router.message(F.text == BTN_ADD)
    async def rb_add(message: Message, state: FSMContext) -> None:
        await state.set_state(AddAccount.waiting)
        await message.answer(ADD_PROMPT, reply_markup=_cancel_kb(), parse_mode="HTML")

    @router.message(Command("add"))
    async def cmd_add(message: Message, command: CommandObject) -> None:
        # Delete the message so the password does not linger in the chat.
        try:
            await message.delete()
        except Exception:
            pass
        parts = (command.args or "").split()
        if len(parts) < 2:
            await message.answer("Usage: /add <email> <password> [host] [port]")
            return
        email, password = parts[0], parts[1]
        host = parts[2] if len(parts) > 2 else None
        port = int(parts[3]) if len(parts) > 3 else 993
        security = parts[4].lower() if len(parts) > 4 else "ssl"
        security = "starttls" if security in ("starttls", "143") else "ssl"
        if not host:
            resolved = storage.resolve_server(email)
            if not resolved:
                await message.answer(
                    f"Unknown provider for {email}. Add host: /add {email} <pass> <imap.host> 993"
                )
                return
            host, port, security = resolved
        # An email is global-unique; refuse if someone else already works it.
        existing = storage.get_account(email)
        if existing and existing.owner_id != oid(message):
            await message.answer("Этот ящик уже в работе у другого пользователя.")
            return
        try:
            if existing:
                storage.update_account(email, password, host, port, security=security)
            else:
                storage.add_account(email, password, host, port,
                                    config.defaults.delete_mode, owner_id=oid(message),
                                    security=security)
        except Exception as e:
            await message.answer(f"Could not add {email}: {e}")
            return
        kick()
        await message.answer(f"Added {email} ({host}:{port}).")

    def _owned_email(event, email: str) -> bool:
        a = storage.get_account(email)
        return bool(a and a.owner_id == oid(event))

    @router.message(Command("del"))
    async def cmd_del(message: Message, command: CommandObject) -> None:
        email = (command.args or "").strip()
        ok = storage.remove_account(email) if email and _owned_email(message, email) else False
        kick()
        await message.answer(f"Removed {email}." if ok else "Mailbox not found.")

    @router.message(Command("list"))
    async def cmd_list(message: Message) -> None:
        accounts = storage.get_accounts(owner_id=oid(message))
        if not accounts:
            await message.answer("No mailboxes yet. Use /add.")
            return
        lines = []
        for a in accounts:
            state = "on" if a.enabled else "off"
            kw = ", ".join(a.keywords) if a.keywords else "(all)"
            lines.append(f"{a.email} [{state}] mode={a.delete_mode} filters={kw}")
        await message.answer("\n".join(lines))

    @router.message(Command("on"))
    async def cmd_on(message: Message, command: CommandObject) -> None:
        email = (command.args or "").strip()
        ok = storage.set_enabled(email, True) if _owned_email(message, email) else False
        kick()
        await message.answer(f"{email} enabled." if ok else "Mailbox not found.")

    @router.message(Command("off"))
    async def cmd_off(message: Message, command: CommandObject) -> None:
        email = (command.args or "").strip()
        ok = storage.set_enabled(email, False) if _owned_email(message, email) else False
        kick()
        await message.answer(f"{email} disabled." if ok else "Mailbox not found.")

    @router.message(Command("mode"))
    async def cmd_mode(message: Message, command: CommandObject) -> None:
        parts = (command.args or "").split()
        if len(parts) != 2:
            await message.answer("Usage: /mode <email> <permanent|trash|off>")
            return
        email, mode = parts
        if not _owned_email(message, email):
            await message.answer("Mailbox not found.")
            return
        try:
            ok = storage.set_delete_mode(email, mode)
        except ValueError as e:
            await message.answer(str(e))
            return
        await message.answer(f"{email} delete_mode={mode}." if ok else "Mailbox not found.")

    @router.message(Command("kw_add"))
    async def cmd_kw_add(message: Message, command: CommandObject) -> None:
        parts = (command.args or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Usage: /kw_add <email> <keyword>")
            return
        email, kw = parts
        ok = storage.add_keyword(email, kw) if _owned_email(message, email) else False
        await message.answer(f"Added filter '{kw}' to {email}." if ok else "Mailbox not found.")

    @router.message(Command("kw_del"))
    async def cmd_kw_del(message: Message, command: CommandObject) -> None:
        parts = (command.args or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Usage: /kw_del <email> <keyword>")
            return
        email, kw = parts
        ok = storage.remove_keyword(email, kw) if _owned_email(message, email) else False
        await message.answer(f"Removed filter '{kw}'." if ok else "Not found.")

    @router.message(Command("kw_list"))
    async def cmd_kw_list(message: Message, command: CommandObject) -> None:
        email = (command.args or "").strip()
        if not _owned_email(message, email):
            await message.answer("Mailbox not found.")
            return
        kws = storage.list_keywords(email)
        await message.answer(", ".join(kws) if kws else "(empty — forwards everything)")

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        await send_status(message, message)

    @router.message(Command("traffic"))
    async def cmd_traffic(message: Message) -> None:
        await send_traffic(message, message)

    # ---- Add account wizard (phase 2) ----

    @router.callback_query(F.data == "menu:add")
    async def cb_add(cq: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(AddAccount.waiting)
        await cq.answer()
        await cq.message.edit_text(ADD_PROMPT, reply_markup=_cancel_kb(), parse_mode="HTML")

    @router.callback_query(F.data == "add:cancel")
    async def cb_add_cancel(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await cq.answer("Отменено")
        await cq.message.edit_text(
            main_menu_text(storage, status, oid(cq)),
            reply_markup=main_menu_kb(is_admin(cq)), parse_mode="HTML",
        )

    @router.message(AddAccount.waiting)
    async def add_input(message: Message, state: FSMContext, bot: Bot) -> None:
        if message.document:
            try:
                buf = await bot.download(message.document)
                text = buf.read().decode("utf-8", errors="replace")
            except Exception as e:  # noqa: BLE001
                await message.answer(f"Не смог прочитать файл: {e}")
                return
        elif message.text:
            text = message.text
        else:
            await message.answer("Пришли строки <code>mail:pass</code> или .txt-файл.",
                                 parse_mode="HTML")
            return

        # The message holds passwords — remove it from the chat right away.
        try:
            await message.delete()
        except Exception:
            pass

        creds: list[tuple[str, str]] = []
        bad_fmt = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            c = parse_cred(line)
            if c:
                creds.append(c)
            else:
                bad_fmt += 1
        if not creds:
            await message.answer(
                "⚠️ Не нашёл ни одной корректной строки <code>mail:pass</code>.",
                parse_mode="HTML",
            )
            return

        progress = await message.answer(f"⏳ Проверяю подключение ({len(creds)})…")
        pool = _build_pool(config, storage)
        me = oid(message)
        added: list[str] = []
        updated: list[str] = []
        auth_fail: list[tuple[str, str]] = []
        taken: list[str] = []
        pending_unknown: list[tuple[str, str]] = []   # creds whose domain has no known server
        for email, password in creds:
            resolved = storage.resolve_server(email)
            if not resolved:
                pending_unknown.append((email, password))
                continue
            host, port, security = resolved
            outcome, err = await _add_one(
                storage, config, pool, me, email, password, host, port, security
            )
            if outcome == "taken":
                taken.append(email)
            elif outcome == "authfail":
                auth_fail.append((email, err))
            elif outcome == "updated":
                updated.append(email)
            else:
                added.append(email)

        # Unknown providers: ask the user for the server, remember it on success.
        if pending_unknown:
            domains = sorted({e.split("@", 1)[-1].lower() for e, _ in pending_unknown})
            await state.set_state(AddAccount.server)
            await state.update_data(
                pending=[[e, p] for e, p in pending_unknown],
                targets=added + updated,
                added=added, updated=updated,
                auth_fail=[[e, er] for e, er in auth_fail],
                taken=taken, bad_fmt=bad_fmt,
            )
            dl = ", ".join(html.escape(d) for d in domains)
            await progress.edit_text(
                f"❓ Не знаю IMAP-сервер для: <b>{dl}</b>\n\n"
                "Пришли строку <code>домен:сервер:порт</code> — по одной на домен.\n"
                "Если нужен STARTTLS, добавь в конце <code>:starttls</code>.\n\n"
                "Например:\n<code>arcor.de:imap.arcor.de:993</code>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="⏭ Пропустить эти", callback_data="add:skipunknown"),
                    InlineKeyboardButton(text="✖ Отмена", callback_data="add:cancel"),
                ]]),
                parse_mode="HTML",
            )
            return

        await _finish_add(progress, state, added, updated, auth_fail, taken, bad_fmt, [])

    @router.message(AddAccount.server)
    async def add_server_input(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        pending = [(e, p) for e, p in data.get("pending", [])]
        if not pending:
            await state.clear()
            await message.answer("Нет ожидающих ящиков.",
                                 reply_markup=main_menu_kb(is_admin(message)))
            return
        specs: dict[str, tuple[str, int, str]] = {}
        for line in (message.text or "").splitlines():
            if not line.strip():
                continue
            ps = parse_server_spec(line)
            if ps:
                specs[ps[0]] = (ps[1], ps[2], ps[3])
        if not specs:
            await message.answer(
                "⚠️ Не понял формат. Пример: <code>arcor.de:imap.arcor.de:993</code>",
                parse_mode="HTML")
            return
        try:
            await message.delete()
        except Exception:
            pass
        me = oid(message)
        pool = _build_pool(config, storage)
        added = list(data.get("added", []))
        updated = list(data.get("updated", []))
        auth_fail = [(e, er) for e, er in data.get("auth_fail", [])]
        taken = list(data.get("taken", []))
        bad_fmt = int(data.get("bad_fmt", 0))
        saved: set[str] = set()
        still: list[tuple[str, str]] = []
        progress = await message.answer("⏳ Проверяю сервер…")
        for email, password in pending:
            domain = email.split("@", 1)[-1].lower()
            spec = specs.get(domain)
            if not spec:
                still.append((email, password))
                continue
            host, port, security = spec
            outcome, err = await _add_one(
                storage, config, pool, me, email, password, host, port, security
            )
            if outcome == "taken":
                taken.append(email)
            elif outcome == "authfail":
                auth_fail.append((email, err))
            else:
                # Connection worked -> remember this domain's server for everyone (once).
                if domain not in saved:
                    storage.add_imap_server(domain, host, port, security, added_by=me)
                    saved.add(domain)
                (updated if outcome == "updated" else added).append(email)
        if still:
            await state.update_data(
                pending=[[e, p] for e, p in still],
                added=added, updated=updated,
                auth_fail=[[e, er] for e, er in auth_fail],
                taken=taken, bad_fmt=bad_fmt,
            )
            rem = sorted({e.split("@", 1)[-1].lower() for e, _ in still})
            await progress.edit_text(
                "Осталось указать сервер для: <b>"
                + ", ".join(html.escape(d) for d in rem) + "</b>\n"
                "Формат: <code>домен:сервер:порт[:starttls]</code>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="⏭ Пропустить эти", callback_data="add:skipunknown"),
                    InlineKeyboardButton(text="✖ Отмена", callback_data="add:cancel"),
                ]]),
                parse_mode="HTML")
            return
        await _finish_add(progress, state, added, updated, auth_fail, taken, bad_fmt, [])

    @router.callback_query(F.data == "add:skipunknown")
    async def cb_add_skip_unknown(cq: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        skipped = sorted({e.split("@", 1)[-1].lower() for e, _ in data.get("pending", [])})
        await cq.answer()
        await _finish_add(
            cq.message, state,
            list(data.get("added", [])), list(data.get("updated", [])),
            [(e, er) for e, er in data.get("auth_fail", [])],
            list(data.get("taken", [])), int(data.get("bad_fmt", 0)), skipped,
        )

    # ---- Filters section (phase 3) ----

    @router.callback_query(F.data == "menu:filters")
    async def cb_filters(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        text, kb = filters_view(storage, oid(cq))
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data == "flt:new")
    async def cb_flt_new(cq: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(FilterFlow.new_name)
        await cq.answer()
        await cq.message.edit_text(
            "🧩 Введи <b>название</b> нового фильтра (например: Клиенты, Счета):",
            reply_markup=_back_kb("menu:filters"), parse_mode="HTML",
        )

    @router.message(FilterFlow.new_name)
    async def flt_new_name(message: Message, state: FSMContext) -> None:
        name = (message.text or "").strip()
        if not name:
            await message.answer("Название пустое. Введи текст.")
            return
        me = oid(message)
        if storage.filter_name_exists(name, owner_id=me):
            await message.answer("Фильтр с таким именем уже есть. Введи другое название.")
            return
        fid = storage.create_filter(name, owner_id=me)
        await state.clear()
        text, kb = filter_detail_view(storage, fid, me)
        await message.answer(
            f"✅ Фильтр создан. Добавь отправителей.\n\n{text}", reply_markup=kb, parse_mode="HTML"
        )

    @router.callback_query(F.data.startswith("flt:open:"))
    async def cb_flt_open(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        fid = int(cq.data.split(":")[2])
        v = filter_detail_view(storage, fid, oid(cq))
        if not v:
            await cq.answer("Фильтр не найден", show_alert=True)
            text, kb = filters_view(storage, oid(cq))
            await _safe_edit(cq, text, kb)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("flt:rename:"))
    async def cb_flt_rename(cq: CallbackQuery, state: FSMContext) -> None:
        fid = int(cq.data.split(":")[2])
        if storage.filter_owner(fid) != oid(cq):
            await cq.answer("Фильтр не найден", show_alert=True)
            return
        await state.set_state(FilterFlow.rename)
        await state.update_data(fid=fid)
        await cq.answer()
        await cq.message.edit_text(
            "Введи новое название фильтра:", reply_markup=_back_kb(f"flt:open:{fid}")
        )

    @router.message(FilterFlow.rename)
    async def flt_rename(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        fid = data.get("fid")
        name = (message.text or "").strip()
        me = oid(message)
        if storage.filter_owner(fid) != me:
            await state.clear()
            await message.answer("Фильтр не найден.")
            return
        if not name:
            await message.answer("Пусто. Введи название.")
            return
        if storage.filter_name_exists(name, owner_id=me):
            await message.answer("Такое имя уже есть. Введи другое.")
            return
        storage.rename_filter(fid, name)
        await state.clear()
        text, kb = filter_detail_view(storage, fid, me)
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    @router.callback_query(F.data.startswith("flt:addkw:"))
    async def cb_flt_addkw(cq: CallbackQuery, state: FSMContext) -> None:
        fid = int(cq.data.split(":")[2])
        if storage.filter_owner(fid) != oid(cq):
            await cq.answer("Фильтр не найден", show_alert=True)
            return
        await state.set_state(FilterFlow.add_senders)
        await state.update_data(fid=fid)
        await cq.answer()
        await cq.message.edit_text(
            "Пришли отправителей/слова — через запятую или с новой строки.\n"
            "Пример: <code>rechnung, mahnung, @client.de</code>",
            reply_markup=_back_kb(f"flt:open:{fid}"), parse_mode="HTML",
        )

    @router.message(FilterFlow.add_senders)
    async def flt_addkw(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        fid = data.get("fid")
        me = oid(message)
        if storage.filter_owner(fid) != me:
            await state.clear()
            await message.answer("Фильтр не найден.")
            return
        pats = _split_patterns(message.text or "")
        added_n = sum(1 for p in pats if storage.add_filter_sender(fid, p))
        await state.clear()
        text, kb = filter_detail_view(storage, fid, me)
        head = (
            f"➕ Добавлено слов: {added_n}\n\n"
            if added_n
            else "Ничего не добавилось (пусто или дубли).\n\n"
        )
        await message.answer(head + text, reply_markup=kb, parse_mode="HTML")

    @router.callback_query(F.data.startswith("flt:delkw:"))
    async def cb_flt_delkw(cq: CallbackQuery) -> None:
        fid = int(cq.data.split(":")[2])
        v = filter_delkw_view(storage, fid, oid(cq))
        if not v:
            await cq.answer("Фильтр не найден", show_alert=True)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("flt:rmkw:"))
    async def cb_flt_rmkw(cq: CallbackQuery) -> None:
        _, _, fid_s, idx_s = cq.data.split(":")
        fid, idx = int(fid_s), int(idx_s)
        f = storage.get_filter(fid)
        if f and f["owner_id"] == oid(cq) and 0 <= idx < len(f["senders"]):
            storage.remove_filter_sender(fid, f["senders"][idx])
        await cq.answer("Удалено")
        v = filter_delkw_view(storage, fid, oid(cq))
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("flt:del:"))
    async def cb_flt_del(cq: CallbackQuery) -> None:
        fid = int(cq.data.split(":")[2])
        f = storage.get_filter(fid)
        if not f or f["owner_id"] != oid(cq):
            await cq.answer("Фильтр не найден", show_alert=True)
            return
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"flt:delyes:{fid}")],
                [InlineKeyboardButton(text="⬅ Отмена", callback_data=f"flt:open:{fid}")],
            ]
        )
        await cq.answer()
        await _safe_edit(
            cq,
            f"Удалить фильтр <b>{html.escape(f['name'])}</b>? "
            f"Он отвяжется от {f['used_by']} ящ. (ящики не удаляются).",
            kb,
        )

    @router.callback_query(F.data.startswith("flt:delyes:"))
    async def cb_flt_delyes(cq: CallbackQuery) -> None:
        fid = int(cq.data.split(":")[2])
        if storage.filter_owner(fid) == oid(cq):
            storage.delete_filter(fid)
        await cq.answer("Фильтр удалён")
        text, kb = filters_view(storage, oid(cq))
        await _safe_edit(cq, text, kb)

    # ---- Assign filter to just-added mailboxes (end of add wizard) ----

    @router.callback_query(F.data == "asg:open")
    async def cb_asg_open(cq: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        emails = data.get("emails") or []
        if not emails:
            await cq.answer("Нет ящиков для настройки", show_alert=True)
            return
        text, kb = assign_picker(storage, emails, oid(cq))
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("asg:set:"))
    async def cb_asg_set(cq: CallbackQuery, state: FSMContext) -> None:
        fid = int(cq.data.split(":")[2])
        me = oid(cq)
        if fid and storage.filter_owner(fid) != me:
            await cq.answer("Фильтр не найден", show_alert=True)
            return
        data = await state.get_data()
        emails = data.get("emails") or []
        for e in emails:
            a = storage.get_account(e)
            if a and a.owner_id == me:
                storage.assign_filter(e, fid or None)
        kick()  # filter chosen -> start watching with it right away
        await state.set_state(AssignFlow.senders)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⏭ Пропустить", callback_data="asg:skip")]]
        )
        await cq.answer()
        await _safe_edit(
            cq,
            "Готово. Добавить <b>доп. отправителей</b> для этих ящиков? "
            "Пришли через запятую — или пропусти, оставив как есть.",
            kb,
        )

    @router.message(AssignFlow.senders)
    async def asg_senders(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        emails = data.get("emails") or []
        me = oid(message)
        pats = _split_patterns(message.text or "")
        for e in emails:
            a = storage.get_account(e)
            if not (a and a.owner_id == me):
                continue
            for p in pats:
                storage.add_keyword(e, p)
        await state.clear()
        await message.answer(
            f"✅ Всё настроено — ловлю письма. Доп. слов добавлено: {len(pats)}.",
            reply_markup=main_menu_kb(is_admin(message)), parse_mode="HTML",
        )

    @router.callback_query(F.data == "asg:skip")
    async def cb_asg_skip(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        kick()
        await cq.answer()
        await _safe_edit(cq, "✅ Готово — ящики в работе.", main_menu_kb(is_admin(cq)))

    # ---- Accounts section (phase 4) ----

    @router.callback_query(F.data == "menu:accounts")
    async def cb_accounts(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        text, kb = accounts_view(storage, oid(cq))
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("acc:open:"))
    async def cb_acc_open(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        acc_id = int(cq.data.split(":")[2])
        v = account_detail_view(storage, acc_id, status, oid(cq))
        if not v:
            await cq.answer("Ящик не найден", show_alert=True)
            text, kb = accounts_view(storage, oid(cq))
            await _safe_edit(cq, text, kb)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:mode:"))
    async def cb_acc_mode(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        nxt = {"permanent": "trash", "trash": "off", "off": "permanent"}.get(a.delete_mode, "trash")
        storage.set_delete_mode(a.email, nxt)
        await cq.answer(f"Режим: {_MODE_NAMES.get(nxt, nxt)}")
        v = account_detail_view(storage, acc_id, status, oid(cq))
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:toggle:"))
    async def cb_acc_toggle(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        storage.set_enabled(a.email, not a.enabled)
        kick()
        await cq.answer("Включён" if not a.enabled else "Выключен")
        v = account_detail_view(storage, acc_id, status, oid(cq))
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:filter:"))
    async def cb_acc_filter(cq: CallbackQuery, state: FSMContext) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await state.set_state(AssignFlow.pick)
        await state.update_data(emails=[a.email])
        text, kb = assign_picker(storage, [a.email], oid(cq))
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("acc:proxy:"))
    async def cb_acc_proxy(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        acc_id = int(cq.data.split(":")[2])
        v = account_proxy_view(storage, config, acc_id, oid(cq))
        if not v:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:pxauto:"))
    async def cb_acc_pxauto(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        storage.set_account_proxy_id(a.email, None)
        kick()
        await cq.answer("Авто — умное распределение")
        v = account_proxy_view(storage, config, acc_id, oid(cq))
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:pxset:"))
    async def cb_acc_pxset(cq: CallbackQuery) -> None:
        _, _, acc_id_s, pid_s = cq.data.split(":")
        acc_id, pid = int(acc_id_s), int(pid_s)
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        # Only let an owner pin to a proxy that is their own.
        if storage.proxy_owner(pid) != oid(cq):
            await cq.answer("Прокси не найден", show_alert=True)
            return
        storage.set_account_proxy_id(a.email, pid)
        kick()
        p = storage.get_proxy(pid)
        await cq.answer(f"Закреплён: {p['host']}:{p['port']}" if p else "Закреплён")
        v = account_proxy_view(storage, config, acc_id, oid(cq))
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:pxpaste:"))
    async def cb_acc_pxpaste(cq: CallbackQuery, state: FSMContext) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await state.set_state(ProxyFlow.paste)
        await state.update_data(acc_id=acc_id)
        await cq.answer()
        await cq.message.edit_text(
            "Пришли строку прокси для этого ящика:\n"
            "<code>host:port</code> или <code>host:port:user:pass</code> (socks5).\n"
            "Сообщение удалю сразу после разбора.",
            reply_markup=_back_kb(f"acc:proxy:{acc_id}"), parse_mode="HTML",
        )

    @router.message(ProxyFlow.paste)
    async def proxy_paste(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        acc_id = data.get("acc_id")
        line = (message.text or "").strip()
        try:
            await message.delete()  # may hold proxy credentials
        except Exception:
            pass
        a = _owned_account(storage, acc_id, oid(message)) if acc_id else None
        if not a:
            await state.clear()
            await message.answer("Ящик не найден.")
            return
        if not parse_proxy_line(line):
            await message.answer(
                "⚠️ Не разобрал строку. Формат: <code>host:port</code> или "
                "<code>host:port:user:pass</code>.",
                reply_markup=_back_kb(f"acc:proxy:{acc_id}"), parse_mode="HTML",
            )
            return
        storage.set_account_proxy(a.email, line)
        kick()
        await state.clear()
        v = account_detail_view(storage, acc_id, status, oid(message))
        if v:
            await message.answer(
                f"✅ IP назначен: {html.escape(_proxy_short(line))}\n\n{v[0]}",
                reply_markup=v[1], parse_mode="HTML",
            )

    # ---- Proxy inventory (per owner) ----
    @router.callback_query(F.data == "menu:proxies")
    async def cb_proxies(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        text, kb = proxies_view(storage, oid(cq))
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data == "px:add")
    async def cb_px_add(cq: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(ProxyFlow.add)
        await cq.answer()
        await cq.message.edit_text(
            "Пришли прокси (socks5), по одной в строке:\n"
            "<code>host:port</code> или <code>host:port:user:pass</code>\n\n"
            "Можно сразу несколько строк. Сообщение удалю после разбора.",
            reply_markup=_back_kb("menu:proxies"), parse_mode="HTML",
        )

    @router.message(ProxyFlow.add)
    async def px_add_input(message: Message, state: FSMContext) -> None:
        raw = message.text or ""
        try:
            await message.delete()  # may hold proxy credentials
        except Exception:
            pass
        me = oid(message)
        added, bad = 0, 0
        for ln in raw.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            d = parse_proxy_line(ln)
            if not d:
                bad += 1
                continue
            storage.add_proxy(d["host"], d["port"], d.get("user"), d.get("password"),
                              owner_id=me, label=f"{d['host']}:{d['port']}")
            added += 1
        await state.clear()
        text, kb = proxies_view(storage, me)
        note = f"✅ Добавлено: {added}" + (f", не разобрал: {bad}" if bad else "")
        await message.answer(f"{note}\n\n{text}", reply_markup=kb, parse_mode="HTML")

    @router.callback_query(F.data.startswith("px:del:"))
    async def cb_px_del(cq: CallbackQuery) -> None:
        pid = int(cq.data.split(":")[2])
        if storage.proxy_owner(pid) != oid(cq):
            await cq.answer("Прокси не найден", show_alert=True)
            return
        storage.remove_proxy(pid)
        kick()  # mailboxes pinned here fell back to auto -> re-spread
        await cq.answer("Удалён")
        text, kb = proxies_view(storage, oid(cq))
        await _safe_edit(cq, text, kb)

    # ---- IMAP server directory (admin only) ----
    @router.callback_query(F.data == "srv:home")
    async def cb_servers(cq: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(cq):
            await cq.answer("Только для админа", show_alert=True)
            return
        await state.clear()
        text, kb = servers_view(storage)
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data == "srv:add")
    async def cb_srv_add(cq: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(cq):
            await cq.answer("Только для админа", show_alert=True)
            return
        await state.set_state(ServerFlow.add)
        await cq.answer()
        await cq.message.edit_text(
            "Добавь IMAP-сервер, по одной строке:\n"
            "<code>домен:сервер:порт</code> или <code>домен:сервер:порт:starttls</code>\n\n"
            "Например:\n<code>arcor.de:imap.arcor.de:993</code>",
            reply_markup=_back_kb("srv:home"), parse_mode="HTML",
        )

    @router.message(ServerFlow.add)
    async def srv_add_input(message: Message, state: FSMContext) -> None:
        if not is_admin(message):
            await state.clear()
            return
        added, bad = 0, 0
        for ln in (message.text or "").splitlines():
            if not ln.strip():
                continue
            ps = parse_server_spec(ln)
            if not ps:
                bad += 1
                continue
            domain, host, port, security = ps
            storage.add_imap_server(domain, host, port, security, added_by=oid(message))
            added += 1
        await state.clear()
        text, kb = servers_view(storage)
        note = f"✅ Добавлено/обновлено: {added}" + (f", не разобрал: {bad}" if bad else "")
        await message.answer(f"{note}\n\n{text}", reply_markup=kb, parse_mode="HTML")

    @router.callback_query(F.data.startswith("srv:del:"))
    async def cb_srv_del(cq: CallbackQuery) -> None:
        if not is_admin(cq):
            await cq.answer("Только для админа", show_alert=True)
            return
        sid = int(cq.data.split(":")[2])
        storage.delete_imap_server(sid)
        await cq.answer("Удалён")
        text, kb = servers_view(storage)
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("acc:delkw:"))
    async def cb_acc_delkw(cq: CallbackQuery) -> None:
        await cq.answer()
        acc_id = int(cq.data.split(":")[2])
        v = account_delkw_view(storage, acc_id, oid(cq))
        if not v:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:rmkw:"))
    async def cb_acc_rmkw(cq: CallbackQuery) -> None:
        _, _, acc_id_s, idx_s = cq.data.split(":")
        acc_id, idx = int(acc_id_s), int(idx_s)
        a = _owned_account(storage, acc_id, oid(cq))
        if a and 0 <= idx < len(a.keywords):
            storage.remove_keyword(a.email, a.keywords[idx])
        await cq.answer("Убрано (применится после рестарта ящика)")
        v = account_delkw_view(storage, acc_id, oid(cq))
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("acc:del:"))
    async def cb_acc_del(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🗂 Да, в архив", callback_data=f"acc:delyes:{acc_id}")],
                [InlineKeyboardButton(text="⬅ Отмена", callback_data=f"acc:open:{acc_id}")],
            ]
        )
        await cq.answer()
        await _safe_edit(
            cq,
            f"Убрать ящик <b>{html.escape(a.email)}</b> из слежения?\n"
            f"Он уедет в архив (хранится 7 дней, можно восстановить).",
            kb,
        )

    @router.callback_query(F.data.startswith("acc:delyes:"))
    async def cb_acc_delyes(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if a:
            storage.archive_account(a.email)
            kick()
        await cq.answer("Ящик в архиве")
        text, kb = accounts_view(storage, oid(cq))
        await _safe_edit(cq, text, kb)

    # ---- View emails (phase 5) ----

    async def _send_all_emails(cq: CallbackQuery, email: str) -> None:
        items = storage.list_emails(email, limit=1000)
        sent = 0
        for e in reversed(items):  # oldest first
            p = e["html_path"]
            if p and Path(p).exists():
                try:
                    await cq.message.answer_document(
                        FSInputFile(p, filename="email.html"),
                        caption=f"{e['from_addr']}\n{e['subject']}"[:1024],
                    )
                    sent += 1
                    await asyncio.sleep(0.5)
                except Exception as ex:  # noqa: BLE001
                    log.warning("send_all doc failed: %s", ex)
        await cq.message.answer(f"Готово: отправлено {sent} писем.")

    @router.callback_query(F.data.startswith("acc:emails:"))
    async def cb_acc_emails(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        v = emails_view(storage, acc_id, 0, oid(cq))
        if not v:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("eml:list:"))
    async def cb_eml_list(cq: CallbackQuery) -> None:
        _, _, acc_id_s, page_s = cq.data.split(":")
        v = emails_view(storage, int(acc_id_s), int(page_s), oid(cq))
        if not v:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("eml:show:"))
    async def cb_eml_show(cq: CallbackQuery) -> None:
        eid = int(cq.data.split(":")[2])
        e = storage.get_email(eid)
        if not e:
            await cq.answer("Письмо не найдено", show_alert=True)
            return
        # Only the owner (or an admin) may open a stored email. owner_tg on the row is
        # the recipient the worker delivered to; a guessed id from another chat won't open.
        if not is_admin(cq) and (e["owner_tg"] or 0) != cq.from_user.id:
            await cq.answer("Письмо не найдено", show_alert=True)
            return
        path = e["html_path"]
        if not path or not Path(path).exists():
            await cq.answer("Файл письма недоступен (удалён ретенцией)", show_alert=True)
            return
        await cq.answer()
        await cq.message.answer_document(
            FSInputFile(path, filename="email.html"),
            caption=f"{e['from_addr']}\n{e['subject']}"[:1024],
        )

    @router.callback_query(F.data.startswith("eml:all:"))
    async def cb_eml_all(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        n = storage.count_emails(a.email)
        if n == 0:
            await cq.answer("Писем нет", show_alert=True)
            return
        if n > 20:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"📥 Да, прислать {n}", callback_data=f"eml:allyes:{acc_id}")],
                    [InlineKeyboardButton(text="⬅ Назад", callback_data=f"eml:list:{acc_id}:0")],
                ]
            )
            await cq.answer()
            await _safe_edit(cq, f"Прислать все {n} писем ({n} файлов)? Может занять время.", kb)
            return
        await cq.answer("Отправляю…")
        await _send_all_emails(cq, a.email)

    @router.callback_query(F.data.startswith("eml:allyes:"))
    async def cb_eml_allyes(cq: CallbackQuery) -> None:
        acc_id = int(cq.data.split(":")[2])
        a = _owned_account(storage, acc_id, oid(cq))
        if not a:
            await cq.answer("Ящик не найден", show_alert=True)
            return
        await cq.answer("Отправляю…")
        await _send_all_emails(cq, a.email)

    # ---- Inline menu navigation ----

    @router.callback_query(F.data == "menu:home")
    async def cb_home(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await cq.answer()
        text = main_menu_text(storage, status, oid(cq))
        kb = main_menu_kb(is_admin(cq))
        try:
            await cq.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception as e:
            if "not modified" not in str(e).lower():
                await cq.message.answer(text, reply_markup=kb, parse_mode="HTML")

    # ---- Archive section (phase 6) ----

    @router.callback_query(F.data == "menu:archive")
    async def cb_archive(cq: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        text, kb = archive_view(storage, oid(cq))
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("arc:open:"))
    async def cb_arc_open(cq: CallbackQuery) -> None:
        arc_id = int(cq.data.split(":")[2])
        v = archive_detail_view(storage, arc_id, oid(cq))
        if not v:
            await cq.answer("Запись не найдена", show_alert=True)
            text, kb = archive_view(storage, oid(cq))
            await _safe_edit(cq, text, kb)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("arc:restore:"))
    async def cb_arc_restore(cq: CallbackQuery) -> None:
        arc_id = int(cq.data.split(":")[2])
        it = storage.get_archived(arc_id)
        if not it or (it["owner_id"] or 0) != oid(cq):
            await cq.answer("Запись не найдена", show_alert=True)
            return
        ok, info = storage.restore_account(arc_id)
        if not ok:
            await cq.answer(f"Не удалось: {info}", show_alert=True)
            return
        kick()
        await cq.answer("Восстановлено")
        text, kb = accounts_view(storage, oid(cq))
        await _safe_edit(cq, f"♻️ Восстановлено: <b>{html.escape(info)}</b>\n\n{text}", kb)

    @router.callback_query(F.data.startswith("arc:del:"))
    async def cb_arc_del(cq: CallbackQuery) -> None:
        arc_id = int(cq.data.split(":")[2])
        it = storage.get_archived(arc_id)
        if not it or (it["owner_id"] or 0) != oid(cq):
            await cq.answer("Запись не найдена", show_alert=True)
            return
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🗑 Да, навсегда", callback_data=f"arc:delyes:{arc_id}")],
                [InlineKeyboardButton(text="⬅ Отмена", callback_data=f"arc:open:{arc_id}")],
            ]
        )
        await cq.answer()
        await _safe_edit(
            cq,
            f"Удалить <b>{html.escape(it['email'])}</b> из архива навсегда?\n"
            f"Вся история писем этого ящика будет стёрта безвозвратно.",
            kb,
        )

    @router.callback_query(F.data.startswith("arc:delyes:"))
    async def cb_arc_delyes(cq: CallbackQuery) -> None:
        arc_id = int(cq.data.split(":")[2])
        it = storage.get_archived(arc_id)
        if it and (it["owner_id"] or 0) == oid(cq):
            storage.delete_archived(arc_id)
        await cq.answer("Удалено навсегда")
        text, kb = archive_view(storage, oid(cq))
        await _safe_edit(cq, text, kb)

    # ---- Admin panel (admins only) ----

    async def _guard_admin(cq: CallbackQuery) -> bool:
        if is_admin(cq):
            return True
        await cq.answer("Недоступно", show_alert=True)
        return False

    @router.callback_query(F.data == "adm:home")
    async def cb_adm_home(cq: CallbackQuery, state: FSMContext) -> None:
        if not await _guard_admin(cq):
            return
        await state.clear()
        text, kb = admin_home_view(storage)
        await cq.answer()
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("adm:user:"))
    async def cb_adm_user(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        uid = int(cq.data.split(":")[2])
        v = admin_user_view(storage, uid, status)
        if not v:
            await cq.answer("Партнёр не найден", show_alert=True)
            text, kb = admin_home_view(storage)
            await _safe_edit(cq, text, kb)
            return
        await cq.answer()
        await _safe_edit(cq, v[0], v[1])

    async def _approve(cq: CallbackQuery, uid: int) -> None:
        u = storage.get_user_by_id(uid)
        if not u or u["role"] == "admin":
            await cq.answer("Партнёр не найден", show_alert=True)
            return
        storage.set_user_status(uid, "active")
        try:  # tell the partner they're in
            await cq.bot.send_message(
                u["tg_id"],
                "✅ Доступ открыт! Нажми /start — откроется меню, добавляй свои почты.",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("approve notify to %s failed: %s", u["tg_id"], e)

    @router.callback_query(F.data.startswith("adm:approve:"))
    async def cb_adm_approve(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        await _approve(cq, int(cq.data.split(":")[2]))
        await cq.answer("Одобрено")
        text, kb = admin_home_view(storage)
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("adm:reject:"))
    async def cb_adm_reject(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        storage.delete_user(int(cq.data.split(":")[2]))
        await cq.answer("Заявка отклонена")
        text, kb = admin_home_view(storage)
        await _safe_edit(cq, text, kb)

    @router.callback_query(F.data.startswith("adm:block:"))
    async def cb_adm_block(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        uid = int(cq.data.split(":")[2])
        u = storage.get_user_by_id(uid)
        if u and u["role"] != "admin":
            storage.set_user_status(uid, "blocked")
        await cq.answer("Заблокирован")
        v = admin_user_view(storage, uid, status)
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("adm:unblock:"))
    async def cb_adm_unblock(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        uid = int(cq.data.split(":")[2])
        u = storage.get_user_by_id(uid)
        if u and u["role"] != "admin":
            storage.set_user_status(uid, "active")
        await cq.answer("Разблокирован")
        v = admin_user_view(storage, uid, status)
        if v:
            await _safe_edit(cq, v[0], v[1])

    @router.callback_query(F.data.startswith("adm:del:"))
    async def cb_adm_del(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        uid = int(cq.data.split(":")[2])
        u = storage.get_user_by_id(uid)
        if not u or u["role"] == "admin":
            await cq.answer("Партнёр не найден", show_alert=True)
            return
        n = storage.count_accounts(uid)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"adm:delyes:{uid}")],
            [InlineKeyboardButton(text="⬅ Отмена", callback_data=f"adm:user:{uid}")],
        ])
        await cq.answer()
        await _safe_edit(
            cq,
            f"Удалить партнёра <b>{html.escape(_user_label(u))}</b>?\n"
            f"Его почты ({n} шт.), фильтры, архив и вся история будут удалены безвозвратно, "
            f"и он потеряет доступ к боту.",
            kb,
        )

    @router.callback_query(F.data.startswith("adm:delyes:"))
    async def cb_adm_delyes(cq: CallbackQuery) -> None:
        if not await _guard_admin(cq):
            return
        storage.delete_user(int(cq.data.split(":")[2]))
        kick()  # their mailboxes are gone -> worker drops the tasks
        await cq.answer("Партнёр удалён")
        text, kb = admin_home_view(storage)
        await _safe_edit(cq, text, kb)

    # Any non-command message opens the main page. Registered LAST so it only
    # catches messages no command handler (or, later, FSM state) consumed.
    @router.message()
    async def any_message(message: Message, state: FSMContext) -> None:
        await state.clear()
        text = (message.text or "").strip()
        # Typing a mailbox address (or part of it) searches YOUR mailboxes and opens them.
        if len(text) >= 3:
            low = text.lower()
            accs = storage.get_accounts(owner_id=oid(message))
            exact = [a for a in accs if a.email.lower() == low]
            matches = exact or [a for a in accs if low in a.email.lower()]
            if len(matches) == 1:
                v = emails_view(storage, matches[0].id, 0, oid(message))
                if v:
                    await message.answer(v[0], reply_markup=v[1], parse_mode="HTML")
                    return
            elif len(matches) > 1:
                rows = [
                    [InlineKeyboardButton(text=f"📬 {a.email}", callback_data=f"acc:emails:{a.id}")]
                    for a in matches
                ]
                rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu:home")])
                await message.answer(
                    f"Нашёл ящиков по «{html.escape(text)}»: {len(matches)}. Выбери:",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
                )
                return
        await show_main(message, message)

    return router


def build_gate_router(storage: Storage, config: Config) -> Router:
    """Catches everyone the main router's ActiveUser filter rejected: unknown users
    (register a pending request + ping the admins), pending users (ask them to wait) and
    blocked users (told no). Included AFTER the main router, so active users never reach
    it. This is the 'approval' access model: the bot link is public, access is not."""
    gate = Router()
    admin_ids = list(config.telegram.admin_ids)

    async def handle(event, bot: Bot) -> None:
        u = event.from_user
        row = storage.get_user(u.id)
        if row and row["status"] == "blocked":
            await bot.send_message(u.id, "⛔ Доступ закрыт.")
            return
        if row and row["status"] == "pending":
            await bot.send_message(u.id, "⏳ Заявка на рассмотрении. Жди одобрения админа.")
            return
        # brand-new user -> create a pending request and notify every admin
        name = u.username and f"@{u.username}" or (u.full_name or "")
        storage.create_pending_user(u.id, name)
        await bot.send_message(
            u.id,
            "👋 Привет! Заявка на доступ отправлена. Как только админ одобрит — "
            "нажми /start, и откроется меню.",
        )
        who = html.escape(name or f"id {u.id}")
        for admin_tg in admin_ids:
            try:
                await bot.send_message(
                    admin_tg,
                    f"🆕 Новая заявка на доступ: <b>{who}</b> (id {u.id}).\n"
                    f"Открой «👑 Партнёры», чтобы одобрить.",
                    parse_mode="HTML",
                )
            except Exception as e:  # noqa: BLE001
                log.warning("pending notify to admin %s failed: %s", admin_tg, e)

    @gate.message()
    async def gate_message(message: Message, bot: Bot) -> None:
        await handle(message, bot)

    @gate.callback_query()
    async def gate_callback(cq: CallbackQuery) -> None:
        await cq.answer("Нет доступа. Нажми /start и жди одобрения.", show_alert=True)

    return gate
