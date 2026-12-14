"""Mail polling worker.

One asyncio task per enabled account. Blocking IMAP work runs in a thread via
asyncio.to_thread; sending to Telegram happens back on the event loop.
"""
from __future__ import annotations

import asyncio
import functools
import html
import logging
import random
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .config import Config
from .html_export import export_email
from .imap_client import (
    ImapAccountClient,
    mail_download_size,
    parse_proxy_line,
)
from .storage import Account, Storage

log = logging.getLogger(__name__)


def _notify_text(email: str, from_: str, subject: str, date: str) -> str:
    return (
        f"📩 <b>{html.escape(email)}</b>\n"
        f"От: {html.escape(from_ or '')}\n"
        f"Тема: {html.escape(subject or '(без темы)')}\n"
        f"{html.escape(date or '')}"
    )


def _notify_kb(email_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📖 Показать письмо", callback_data=f"eml:show:{email_id}")]
        ]
    )


@dataclass
class AccountStatus:
    email: str
    connected: bool = False
    last_ok: float = 0.0        # epoch of last successful cycle
    last_error: str = ""
    checks: int = 0
    started: float = 0.0        # epoch when this account started being watched
    proxy_label: str = ""       # which IP this mailbox is currently using
    verified_invalid: bool = False  # confirmed dead after re-testing on other IPs
    verify_note: str = ""       # human verdict shown in menu / alert
    verify_checked: int = 0     # how many other IPs the last verification tried


class StatusRegistry:
    """Shared, in-process view of each account's connection state (read by the bot)."""

    def __init__(self) -> None:
        self._d: dict[str, AccountStatus] = {}

    def get(self, email: str) -> AccountStatus:
        if email not in self._d:
            self._d[email] = AccountStatus(email, started=time.time())
        return self._d[email]

    def drop(self, email: str) -> None:
        self._d.pop(email, None)

    def all(self) -> list[AccountStatus]:
        return list(self._d.values())


class MailWorker:
    def __init__(
        self, bot: Bot, storage: Storage, config: Config, status: StatusRegistry | None = None
    ) -> None:
        self.bot = bot
        self.storage = storage
        self.config = config
        self.status = status or StatusRegistry()
        self._tasks: dict[str, asyncio.Task] = {}
        self._failed: dict[str, set] = {}   # email -> uids that failed to forward (skip, don't loop)
        # Live map email -> proxy key, so we can tell which pool IPs are least used
        # (for picking "low-usage" IPs to re-test a failing mailbox on).
        self._proxy_use: dict[str, tuple] = {}
        self._stop = asyncio.Event()
        # Set by the bot when mailboxes are added/removed/toggled, so the supervisor
        # reacts right away instead of on its next 15 s round.
        self._kick = asyncio.Event()
        # Dedicated pool for blocking IMAP work. Each account holds one thread
        # while it sits in IDLE (up to idle_timeout). Using the DEFAULT asyncio
        # pool here starves aiohttp's DNS resolver (shared with the bot), which
        # froze every Telegram button once enough mailboxes filled the pool.
        self._pool = ThreadPoolExecutor(max_workers=64, thread_name_prefix="imap")

    async def _to_thread(self, fn, *args):
        """Run a blocking IMAP call on the worker's own thread pool (never the
        default one, which the Telegram client needs for DNS)."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, functools.partial(fn, *args))

    def _baseline_min_uid(
        self, email: str, uidval: int, uidnext: int, folder: str = "INBOX"
    ) -> int | None:
        """Storage runs on the event-loop thread (sqlite single-thread). Returns the
        minimum UID to fetch, or None if the baseline was just set now (skip this pass,
        so pre-existing mail is never forwarded). Each folder keeps its own watermark."""
        key = f"baseline_{email}" if folder == "INBOX" else f"baseline_{email}_{folder}"
        stored = self.storage.get_setting(key)
        if stored is None:
            self.storage.set_setting(key, f"{uidval}:{uidnext}")
            log.info("%s: baseline set at uid %s — existing mail is left untouched", email, uidnext)
            return None
        try:
            sval, suid = (int(x) for x in stored.split(":"))
        except ValueError:
            self.storage.set_setting(key, f"{uidval}:{uidnext}")
            return None
        if uidval and sval and uidval != sval:  # mailbox renumbered -> re-baseline
            self.storage.set_setting(key, f"{uidval}:{uidnext}")
            log.warning("%s: UIDVALIDITY changed -> baseline reset at %s", email, uidnext)
            return None
        return suid

    def _stored_baseline(self, email: str, folder: str = "INBOX") -> tuple[int, int] | None:
        """(UIDVALIDITY, watermark UID) as stored, or None if missing/corrupt."""
        key = f"baseline_{email}" if folder == "INBOX" else f"baseline_{email}_{folder}"
        stored = self.storage.get_setting(key)
        if not stored:
            return None
        try:
            sval, suid = (int(x) for x in stored.split(":"))
        except ValueError:
            return None
        return sval, suid

    def _advance_baseline(self, email: str, uidval: int, uidnext: int, folder: str = "INBOX") -> None:
        """Move the watermark up to UIDNEXT after a fully-processed pass, so mail we
        already examined (non-matching, or delivered) is never fetched again."""
        key = f"baseline_{email}" if folder == "INBOX" else f"baseline_{email}_{folder}"
        self.storage.set_setting(key, f"{uidval}:{uidnext}")

    async def _deliver(
        self, acc: Account, client: ImapAccountClient, mails, folder: str,
        t_wake: float | None = None, t_fetched: float | None = None,
    ) -> bool:
        """Catch a batch from one folder. New order: save the content locally (HTML +
        DB row, sent=0), DELETE it from the mailbox right away, and only THEN push it to
        Telegram. The mailbox is freed without waiting on Telegram; because the content
        is already persisted, a failed/slow Telegram send loses nothing — the background
        ResendService retries any row still sent=0. The stored/dedup UID is namespaced by
        folder (except INBOX) so history never collides across folders. Returns True when
        every mail was safely saved locally (watermark may advance); False if a local save
        failed (don't advance, retry that one next cycle — it was NOT deleted)."""
        def suid(m) -> str:
            return m.uid if folder == "INBOX" else f"{folder}:{m.uid}"

        failed = self._failed.get(acc.email)
        if failed:
            mails = [m for m in mails if suid(m) not in failed]
        if not mails:
            return True

        all_saved = True
        down = sum(mail_download_size(m) for m in mails)
        saved: list[str] = []               # uids now safe in DB+HTML -> safe to delete
        to_send: list[tuple[int, object]] = []  # (email_id, mail) still needing Telegram
        for mail in mails:
            try:
                path = await self._to_thread(
                    export_email, mail, acc.email, self.config.html_output_dir
                )
                existing = self.storage.get_email_by_uid(acc.email, suid(mail))
                if existing:
                    email_id = existing["id"]
                    already_sent = bool(existing["sent"])
                else:
                    email_id = self.storage.add_email(
                        acc.email, suid(mail), mail.from_, mail.subject, mail.date,
                        str(path), cap=200, sent=0, owner_tg=acc.owner_tg,
                    )
                    already_sent = False
                saved.append(mail.uid)
                if not already_sent:
                    to_send.append((email_id, mail))
            except Exception as e:
                all_saved = False  # not persisted -> leave in folder, retry next cycle
                log.warning("%s[%s]: could not save mail uid=%s: %s", acc.email, folder, mail.uid, e)
                self._failed.setdefault(acc.email, set()).add(suid(mail))

        t_saved = time.monotonic()

        # Free the mailbox NOW — the content is already persisted locally, so this is
        # safe even if Telegram is slow or down. Delivery happens below / via resender.
        if saved and acc.delete_mode != "off":
            await self._to_thread(
                client.delete,
                saved,
                acc.delete_mode,
                self.config.defaults.trash_folder,
                folder,
            )
        t_done = time.monotonic()
        if t_wake is not None and t_fetched is not None:
            # Where the time goes, per caught batch. "age" is now minus the mail's Date
            # header (sender clock): it covers SMTP transit + the server's IDLE push.
            # If age is large but the total here is small, the delay is upstream.
            ages = []
            now_utc = datetime.now(timezone.utc)
            for m in mails:
                dt = getattr(m, "dt", None)
                if dt is not None and dt.tzinfo is not None:
                    ages.append(f"{(now_utc - dt).total_seconds():.0f}s")
            log.info(
                "%s[%s]: %d mail(s) %s %.2fs after wake (fetch %.2fs, save %.2fs, %s %.2fs)%s",
                acc.email, folder, len(mails),
                "removed" if acc.delete_mode != "off" else "processed",
                t_done - t_wake, t_fetched - t_wake, t_saved - t_fetched,
                acc.delete_mode, t_done - t_saved,
                f"; age since Date: {', '.join(ages)}" if ages else "",
            )

        # Deliver to Telegram. A failure here no longer blocks anything: the row stays
        # sent=0 and ResendService picks it up (it only grabs rows older than its guard,
        # so it won't duplicate what this inline send is delivering right now).
        up = 0
        sent_count = 0
        for email_id, mail in to_send:
            if await self._send_notify(acc, mail, email_id):
                self.storage.mark_email_sent(email_id)
                up += 400 * len(self.config.telegram.allowed_user_ids)
                sent_count += 1
                await asyncio.sleep(0.4)  # gentle throttle vs Telegram flood control

        self.storage.add_traffic(acc.email, down, up, emails=sent_count)
        return all_saved

    async def run(self) -> None:
        """Supervisor: keeps a task running for every enabled account."""
        startup = True
        while not self._stop.is_set():
            self._kick.clear()
            enabled = {a.email: a for a in self.storage.get_accounts(only_enabled=True)}
            # Round-robin home-proxy slots: sort emails and give each a stable index,
            # so homes spread evenly across the pool instead of clustering by hash.
            slots = {e: i for i, e in enumerate(sorted(enabled))}
            # start new / restart finished tasks. Only the startup batch is jittered
            # (that's the burst that upsets t-online); a mailbox added later starts
            # right away — the jitter used to leave it unwatched for up to ~30 s.
            for email, acc in enabled.items():
                t = self._tasks.get(email)
                if t is None or t.done():
                    self._tasks[email] = asyncio.create_task(
                        self._account_loop(acc, slots[email], jitter=startup)
                    )
            startup = False
            # drop tasks for removed/disabled accounts
            for email in list(self._tasks):
                if email not in enabled:
                    self._tasks.pop(email).cancel()
                    self.status.drop(email)
                    self._proxy_use.pop(email, None)
            try:
                await asyncio.wait_for(self._kick.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    def kick(self) -> None:
        """Re-scan the account list now (call after adding/removing/toggling boxes)."""
        self._kick.set()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        for t in self._tasks.values():
            t.cancel()
        self._pool.shutdown(wait=False)

    def _effective_proxy(self) -> dict | None:
        return self.storage.effective_proxy(self.config.proxy_dict)

    def _proxy_pool(self) -> list[dict | None]:
        """All usable proxies (primary + config backups). Accounts are spread across
        this pool by a stable hash of their address; on failure an account rotates
        through the rest. Empty list = connect directly (no proxy)."""
        primary = self._effective_proxy()
        if not primary:
            return []
        pool: list[dict | None] = [primary]
        # Deduplicate only EXACT repeats (host+port+session): this provider gives a
        # distinct sticky exit per session, so the same gateway IP with a different
        # session is a different proxy and stays. Only an accidental identical paste
        # is dropped.
        def key(p):
            p = p or {}
            return (p.get("host"), p.get("port"), p.get("user"))

        seen = {key(primary)}
        for line in self.config.proxy.backups:
            d = parse_proxy_line(str(line))
            if d and key(d) not in seen:
                pool.append(d)
                seen.add(key(d))
        return pool

    @staticmethod
    def _proxy_order(email: str, n: int, slot: int) -> list[int]:
        """Per-account proxy order. Home (order[0]) is assigned round-robin by the
        account's GLOBAL slot, so mailboxes spread EVENLY across the pool with no
        random clustering (hashing alone left 3 on one IP and others empty). The
        remaining proxies are shuffled per-address, so when a proxy dies its mailboxes
        fan out to DIFFERENT survivors instead of all onto one neighbour."""
        if n <= 1:
            return [0]
        home = slot % n
        rest = [i for i in range(n) if i != home]
        random.Random(email).shuffle(rest)
        return [home] + rest

    @staticmethod
    def _can_login(acc: Account, proxy: dict | None) -> bool:
        """Real IMAP login probe through a specific proxy (not a TCP-only check — that
        gave false positives and caused proxy thrashing). Used to decide whether a
        recovered home proxy can actually serve this mailbox before returning to it."""
        c = ImapAccountClient(acc.imap_host, acc.imap_port, acc.email, acc.password, proxy=proxy)
        try:
            c.connect()
            return True
        except Exception:
            return False
        finally:
            try:
                c.close()
            except Exception:
                pass

    @staticmethod
    def _proxy_key(p: dict | None) -> tuple:
        p = p or {}
        return (p.get("host"), p.get("port"), p.get("user"))

    @staticmethod
    def _proxy_label(p: dict | None) -> str:
        if not p:
            return "прямое (без прокси)"
        return f"{p.get('host')}:{p.get('port')}"

    def _pool_and_order_for(self, acc: Account, slot: int) -> tuple[list, list[int]]:
        """Build this mailbox's proxy pool + try-order.

        A manual override (acc.proxy) PINS the mailbox to exactly that IP: pool is just
        that one proxy, no failover, no home-drift — the user chose it deliberately and
        will change it himself. Otherwise: direct for direct_hosts, else the shared pool
        spread across accounts as before."""
        override = (acc.proxy or "").strip()
        if override:
            d = parse_proxy_line(override)
            if d:
                return [d], [0]
            log.warning("%s: bad proxy override %r — ignoring, using auto pool", acc.email, override)
        direct = acc.imap_host in set(self.config.defaults.direct_hosts or [])
        pool = [None] if direct else self._proxy_pool()
        order = self._proxy_order(acc.email, len(pool), slot)
        return pool, order

    def _verify_candidates(self, current_proxy: dict | None, count: int) -> list[dict]:
        """Other IPs to re-test a failing mailbox on, LEAST-USED first, taken from the
        shared pool and excluding the IP currently in use. 'Least used' = fewest mailboxes
        routed through it now, so a probe (and any auto-move) lands on a fresh IP."""
        from collections import Counter

        cur = self._proxy_key(current_proxy)
        occ = Counter(self._proxy_use.values())
        cands = [p for p in self._proxy_pool() if p and self._proxy_key(p) != cur]
        cands.sort(key=lambda p: occ.get(self._proxy_key(p), 0))
        return cands[: max(0, count)]

    async def _verify_other_ips(
        self, acc: Account, current_proxy: dict | None, count: int
    ) -> tuple[dict | None, int]:
        """Re-test login on up to `count` other low-usage IPs. Returns
        (working_proxy, n_tried); working_proxy is None if none logged in."""
        tried = 0
        for p in self._verify_candidates(current_proxy, count):
            if self._stop.is_set():
                break
            tried += 1
            if await self._to_thread(self._can_login, acc, p):
                return p, tried
        return None, tried

    def _use_proxy(self, email: str, proxy: dict | None, st: AccountStatus) -> None:
        """Record which IP this mailbox is on (for low-usage picking + the menu)."""
        self._proxy_use[email] = self._proxy_key(proxy)
        st.proxy_label = self._proxy_label(proxy)

    async def _account_loop(self, acc: Account, slot: int = 0, jitter: bool = True) -> None:
        # A manual override (acc.proxy) pins to one IP; otherwise direct_hosts (web.de/gmx)
        # connect without a proxy and the rest spread across the shared pool.
        current_override = (acc.proxy or "").strip()
        pool, order = self._pool_and_order_for(acc, slot)
        pos = 0
        idx = order[pos] if pool else 0
        proxy = pool[idx] if pool else None
        client = ImapAccountClient(
            acc.imap_host, acc.imap_port, acc.email, acc.password, proxy=proxy
        )
        st = self.status.get(acc.email)
        self._use_proxy(acc.email, proxy, st)
        interval = self.config.defaults.poll_interval_seconds
        use_idle = self.config.defaults.use_idle
        idle_timeout = max(self.config.defaults.idle_timeout_seconds, 30)
        verify_n = max(0, int(getattr(self.config.defaults, "verify_ip_count", 3)))
        first = True
        fails = 0   # consecutive errors -> backoff, and proxy rotation only every 3rd
        last_home_try = time.time()
        home_retry = max(self.config.defaults.home_retry_seconds, 300)
        secondary: list[str] | None = None   # Spam/Trash, discovered on first connect
        last_secondary = 0.0
        sec_interval = max(self.config.defaults.secondary_scan_seconds, 60)
        status_session = -1   # IMAP session whose INBOX STATUS we've already read
        log.info(
            "Watching %s (mode=%s, idle=%s, %s)",
            acc.email, acc.delete_mode, use_idle,
            f"pinned {self._proxy_label(proxy)}" if current_override
            else f"proxy #{idx} of {len(pool)}",
        )
        # Stagger first connects so many mailboxes don't hit one proxy IP at once
        # on startup (t-online drops a burst from a single IP otherwise).
        jitter_s = max(self.config.defaults.startup_jitter_seconds, 0) if jitter else 0
        if jitter_s:
            await asyncio.sleep(random.uniform(0, jitter_s))
        while not self._stop.is_set():
            try:
                # Pick up a manual "Сменить IP" change from the menu, even while this
                # mailbox is stuck failing to connect: re-read it and, if the override
                # changed, rebuild the pool/client and reconnect immediately.
                fresh = self.storage.get_account_by_id(acc.id)
                if fresh:
                    acc = fresh
                if (acc.proxy or "").strip() != current_override:
                    current_override = (acc.proxy or "").strip()
                    await self._to_thread(client.close)
                    pool, order = self._pool_and_order_for(acc, slot)
                    pos = 0
                    idx = order[0] if pool else 0
                    proxy = pool[idx] if pool else None
                    client = ImapAccountClient(
                        acc.imap_host, acc.imap_port, acc.email, acc.password, proxy=proxy
                    )
                    self._use_proxy(acc.email, proxy, st)
                    fails = 0
                    st.verified_invalid = False
                    st.verify_note = ""
                    last_home_try = time.time()
                    first = True
                    log.info("%s: proxy override -> %s", acc.email, self._proxy_label(proxy))

                # On the first pass and after any reconnect, wait for a push; a
                # catch-up fetch of UNSEEN then picks up anything missed meanwhile.
                if first:
                    first = False
                    t_wake = time.monotonic()
                elif use_idle:
                    await self._to_thread(client.wait_idle, idle_timeout)
                    t_wake = client.last_wake or time.monotonic()
                else:
                    await asyncio.sleep(interval)
                    t_wake = time.monotonic()

                # Periodically drift back to the home proxy once it is healthy again,
                # so an outage never leaves mailboxes permanently off-balance. Gated by
                # home_retry and confirmed with a REAL login (never the old TCP probe),
                # so it cannot thrash.
                if pos != 0 and time.time() - last_home_try >= home_retry:
                    last_home_try = time.time()
                    if await self._to_thread(self._can_login, acc, pool[order[0]]):
                        log.info("%s: home proxy healthy -> returning", acc.email)
                        await self._to_thread(client.close)
                        pos = 0
                        idx = order[0]
                        proxy = pool[idx]
                        client = ImapAccountClient(
                            acc.imap_host, acc.imap_port, acc.email, acc.password, proxy=proxy
                        )
                        self._use_proxy(acc.email, proxy, st)
                        first = True
                        continue

                await self._to_thread(client.connect)
                st.connected = True

                # Re-read the account each cycle so filter / keyword / delete-mode edits
                # apply LIVE. The task is long-lived; without this a changed filter only
                # took effect after a restart, so a freshly-added mailbox kept forwarding
                # everything ("match all") until then.
                acc = self.storage.get_account_by_id(acc.id) or acc

                # Discover Spam/Trash once per connection session (by special-use flags).
                if secondary is None:
                    roles = await self._to_thread(client.discover_special_folders)
                    secondary = []
                    if self.config.defaults.watch_spam and roles.get("spam"):
                        secondary.append(roles["spam"])
                    # Don't watch Trash when this mailbox MOVES delivered mail there
                    # (delete_mode="trash") — it would re-forward its own deletions.
                    if (
                        self.config.defaults.watch_trash
                        and roles.get("trash")
                        and acc.delete_mode != "trash"
                    ):
                        secondary.append(roles["trash"])
                    log.info("%s: extra folders watched = %s", acc.email, secondary or "none")

                # INBOX — real-time via IDLE. The UID watermark decides what's new: only
                # mail newer than when this mailbox started being watched. STATUS costs
                # a round trip, so it runs once per IMAP session (to create the first
                # baseline and catch a UIDVALIDITY change, which only happens across
                # sessions); after an IDLE wake the stored watermark is enough.
                stored = self._stored_baseline(acc.email)
                if status_session != client.session_id or stored is None:
                    uidval, uidnext = await self._to_thread(client.folder_baseline)
                    min_uid = self._baseline_min_uid(acc.email, uidval, uidnext)
                    status_session = client.session_id
                else:
                    uidval, min_uid = stored
                    uidnext = 0
                st.last_ok = time.time()
                st.checks += 1
                st.last_error = ""
                fails = 0   # a successful cycle clears the failure streak
                st.verified_invalid = False
                st.verify_note = ""
                if min_uid is not None:
                    mails, max_uid = await self._to_thread(
                        client.fetch_new_matching, acc.match_patterns, min_uid
                    )
                    t_fetched = time.monotonic()
                    if await self._deliver(acc, client, mails, "INBOX", t_wake, t_fetched):
                        # Everything seen so far handled -> don't re-scan it next time.
                        mark = max(min_uid, uidnext, max_uid + 1 if max_uid else 0)
                        if mark != min_uid:
                            self._advance_baseline(acc.email, uidval, mark, "INBOX")

                # Spam/Trash — swept on an interval (cheap, not real-time), then we
                # re-select INBOX so IDLE keeps watching the inbox in real time.
                now = time.time()
                if secondary and now - last_secondary >= sec_interval:
                    for folder in secondary:
                        try:
                            fuv, fun = await self._to_thread(client.folder_baseline, folder)
                            fmin = self._baseline_min_uid(acc.email, fuv, fun, folder)
                            if fmin is None:
                                continue
                            t_sweep = time.monotonic()
                            fmails, fmax = await self._to_thread(
                                client.fetch_new_matching, acc.match_patterns, fmin, folder,
                                True,  # unseen only: don't forward what YOU read & binned
                            )
                            if await self._deliver(
                                acc, client, fmails, folder, t_sweep, time.monotonic()
                            ):
                                fmark = max(fmin, fun, fmax + 1 if fmax else 0)
                                self._advance_baseline(acc.email, fuv, fmark, folder)
                        except Exception as e:  # noqa: BLE001
                            log.warning("%s: sweep %s failed: %s", acc.email, folder, e)
                    await self._to_thread(client.set_folder, "INBOX")
                    last_secondary = now
            except asyncio.CancelledError:
                break
            except Exception as e:
                st.connected = False
                st.last_error = str(e)
                await self._to_thread(client.close)
                fails += 1
                backoff = min(60, 5 * fails)
                pinned = bool(current_override)
                direct = acc.imap_host in set(self.config.defaults.direct_hosts or [])
                handled = False

                # VERIFICATION (once per failure streak, after the 2nd failure): a
                # mid-session drop is NOT proof the mailbox is bad, so before any verdict
                # re-test login on a few OTHER low-usage IPs. This tells a dead mailbox
                # (fails everywhere) from a dead proxy (works elsewhere).
                if verify_n and fails == 2:
                    work_proxy, tried = await self._verify_other_ips(acc, proxy, verify_n)
                    st.verify_checked = tried
                    if work_proxy is not None:
                        st.verified_invalid = False
                        st.verify_note = (
                            f"✅ валидна на {self._proxy_label(work_proxy)} — виновата текущая прокся"
                        )
                        # Auto-move any unpinned mailbox onto the working IP — including a
                        # direct-host (web.de/gmx): it started direct, but if the direct IP
                        # is blocked and a proxy actually logged in, fall back to that proxy.
                        # (Safe: we only move to an IP that passed a real login probe.) A
                        # pinned box is the user's deliberate choice, left for «Сменить IP».
                        if not pinned:
                            pos = next(
                                (i for i, p in enumerate(pool)
                                 if self._proxy_key(p) == self._proxy_key(work_proxy)),
                                0,
                            )
                            idx = pos
                            proxy = work_proxy
                            client = ImapAccountClient(
                                acc.imap_host, acc.imap_port, acc.email, acc.password, proxy=proxy
                            )
                            self._use_proxy(acc.email, proxy, st)
                            last_home_try = time.time()
                            fails = 0
                            handled = True
                            log.warning(
                                "%s: auto-moved to working IP %s (direct=%s, was: %s)",
                                acc.email, self._proxy_label(proxy), direct, st.last_error[:80],
                            )
                        else:
                            log.warning(
                                "%s: valid on %s but pinned — awaiting manual «Сменить IP»",
                                acc.email, self._proxy_label(work_proxy),
                            )
                    elif tried:
                        st.verified_invalid = True
                        st.verify_note = (
                            f"⛔ не вошла ни на текущем IP, ни на {tried} др. — "
                            f"вероятно невалид/заблокирован"
                        )
                        log.warning(
                            "%s: not valid on current + %d other IPs — likely dead",
                            acc.email, tried,
                        )

                # Fallback proxy rotation (verification off, or unpinned box still failing
                # on a crowded pool): walk this account's own order every 3rd failure.
                if not handled and not pinned and len(pool) > 1 and fails % 3 == 0:
                    pos = (pos + 1) % len(order)
                    idx = order[pos]
                    proxy = pool[idx]
                    last_home_try = time.time()
                    client = ImapAccountClient(
                        acc.imap_host, acc.imap_port, acc.email, acc.password, proxy=proxy
                    )
                    self._use_proxy(acc.email, proxy, st)
                    handled = True
                    log.warning(
                        "%s: %d consecutive errors (last: %s); trying proxy %s",
                        acc.email, fails, e, self._proxy_label(proxy),
                    )
                if not handled:
                    log.warning(
                        "%s loop error: %s; reconnecting on same proxy in %ss",
                        acc.email, e, backoff,
                    )
                first = True  # force an immediate catch-up fetch after reconnect
                await asyncio.sleep(backoff)
        st.connected = False
        self._proxy_use.pop(acc.email, None)
        await self._to_thread(client.close)

    async def _send_notify(self, acc: Account, mail, email_id: int) -> bool:
        """Compact push: Login / From / Subject + a button that loads the HTML on tap.
        Goes ONLY to the mailbox owner — a partner's mail never reaches the admin, and
        the admin's own mail never reaches a partner. An ownerless box (shouldn't happen
        after startup claims orphans) falls back to the admin ids.
        Returns True if delivered to at least one user (so the row can be marked sent)."""
        text = _notify_text(acc.email, mail.from_, mail.subject, mail.date)
        kb = _notify_kb(email_id)
        recipients = [acc.owner_tg] if acc.owner_tg else list(self.config.telegram.allowed_user_ids)
        ok = False
        for uid in recipients:
            try:
                await self.bot.send_message(uid, text, reply_markup=kb, parse_mode="HTML")
                ok = True
            except Exception as e:
                log.warning("notify to %s failed: %s", uid, e)
        return ok


class ResendService:
    """Background delivery retrier. The worker now saves a caught mail and deletes it
    from the mailbox BEFORE pushing it to Telegram, so a failed/slow/offline Telegram
    never blocks the mailbox or loses mail. This loop re-sends any email still marked
    sent=0 (older than storage's guard, so it never races the inline send) and marks it
    sent on success. Normal path: the inline send delivers instantly and this finds
    nothing to do; it only earns its keep when Telegram was unavailable."""

    def __init__(self, bot: Bot, storage: Storage, config: Config, interval: int = 30) -> None:
        self.bot = bot
        self.storage = storage
        self.config = config
        self.interval = max(10, int(interval))
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        await self._sleep(5)  # let the worker/bot settle before the first sweep
        while not self._stop.is_set():
            try:
                await self._tick()
            except Exception as e:  # never let the retrier kill itself
                log.warning("resend tick error: %s", e)
            await self._sleep(self.interval)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _tick(self) -> None:
        rows = self.storage.list_unsent(min_age_seconds=60, limit=50)
        for r in rows:
            if self._stop.is_set():
                break
            if await self._send_row(r):
                self.storage.mark_email_sent(r["id"])
                log.info("resent to Telegram: %s uid=%s", r["email"], r["uid"])
                await asyncio.sleep(0.4)

    async def _send_row(self, r: dict) -> bool:
        text = _notify_text(r["email"], r["from_addr"], r["subject"], r["date_str"])
        kb = _notify_kb(r["id"])
        owner_tg = r["owner_tg"] if "owner_tg" in r.keys() else 0
        recipients = [owner_tg] if owner_tg else list(self.config.telegram.allowed_user_ids)
        ok = False
        for uid in recipients:
            try:
                await self.bot.send_message(uid, text, reply_markup=kb, parse_mode="HTML")
                ok = True
            except Exception as e:
                log.warning("resend to %s failed: %s", uid, e)
        return ok


class HeartbeatService:
    """Monitoring, three ways, all without spamming:

    1. Edit-in-place "alive" message — one message per user, refreshed every
       heartbeat_interval. Editing a Telegram message sends no notification, so
       the phone never pings; you just see a fresh timestamp when you look.
    2. Failure alerts — a real (notifying) message ONLY when a mailbox stays
       down past down_alert_seconds, and a "recovered" message when it's back.
    3. External dead-man switch — pings healthcheck_url (e.g. healthchecks.io)
       every cycle. If the whole server/process dies, the pings stop and THAT
       service alerts you — the one failure a self-heartbeat can't report.
    """

    def __init__(self, bot: Bot, storage: Storage, config: Config, status: StatusRegistry) -> None:
        self.bot = bot
        self.storage = storage
        self.config = config
        self.status = status
        self._alerted: dict[str, bool] = {}   # email -> currently in alerted-down state
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        interval = max(self.config.defaults.heartbeat_interval_seconds, 30)
        # Give the mail worker a moment to connect before the first report.
        await self._sleep(min(interval, 20))
        while not self._stop.is_set():
            try:
                await self._tick()
            except Exception as e:  # never let monitoring kill itself
                log.warning("heartbeat tick error: %s", e)
            await self._sleep(interval)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _group_by_owner(self, rows) -> dict[int, list]:
        """email -> owner_tg from the DB, then statuses bucketed per owner. A status whose
        mailbox is gone (deleted) is dropped. Every admin always gets a bucket (possibly
        empty) so the 'alive' signal reaches them even with no mailboxes of their own."""
        owner_of = {a.email: a.owner_tg for a in self.storage.get_accounts()}
        groups: dict[int, list] = {tg: [] for tg in self.config.telegram.allowed_user_ids}
        for s in rows:
            tg = owner_of.get(s.email)
            if not tg:
                continue
            groups.setdefault(tg, []).append(s)
        return groups

    async def _tick(self) -> None:
        now = time.time()
        rows = self.status.all()
        groups = self._group_by_owner(rows)
        await self._check_alerts(groups, now)     # (2) per owner
        await self._update_heartbeat(groups)      # (1) per owner
        await self._ping_healthcheck(rows)        # (3) server-wide
        try:
            self.storage.purge_expired_archives(7)   # drop archived mailboxes older than 7 days
        except Exception as e:  # noqa: BLE001
            log.warning("archive purge failed: %s", e)

    # (2) alert only on sustained failure / recovery — each owner about their own boxes
    async def _check_alerts(self, groups: dict[int, list], now: float) -> None:
        grace = max(self.config.defaults.down_alert_seconds, 30)
        for tg, rows in groups.items():
            for s in rows:
                reference = max(s.last_ok, s.started)
                down = (not s.connected) and (now - reference > grace)
                was = self._alerted.get(s.email, False)
                if down and not was:
                    self._alerted[s.email] = True
                    err = (s.last_error or "нет соединения")[:200]
                    head = (
                        f"⛔ Невалид: {s.email}" if s.verified_invalid
                        else f"🔴 Проблема: {s.email} не отвечает {int(now - reference)} сек."
                    )
                    body = f"\nОшибка: {err}"
                    if s.verify_note:
                        body += f"\nПроверка: {s.verify_note}"
                    await self._send(tg, head + body)
                elif s.connected and was:
                    self._alerted[s.email] = False
                    await self._send(tg, f"🟢 Восстановлено: {s.email} снова на связи.")

    # (1) silent edit-in-place "alive" message — one per owner, their own boxes only
    async def _update_heartbeat(self, groups: dict[int, list]) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        for tg, rows in groups.items():
            total = len(rows)
            ok = sum(1 for s in rows if s.connected)
            if total == 0:
                icon = "⚪"
            elif ok == total:
                icon = "🟢"
            elif ok == 0:
                icon = "🔴"
            else:
                icon = "🟡"
            text = f"{icon} Inbox Manager жив\nЯщиков на связи: {ok}/{total}\nОбновлено: {ts}"
            key = f"heartbeat_msg_{tg}"
            mid = self.storage.get_setting(key)
            try:
                if mid:
                    await self.bot.edit_message_text(text, chat_id=tg, message_id=int(mid))
                else:
                    m = await self.bot.send_message(tg, text, disable_notification=True)
                    self.storage.set_setting(key, str(m.message_id))
            except Exception as e:
                if "not modified" in str(e).lower():
                    continue  # identical text within the same second — fine
                # message deleted/too old to edit -> send a fresh one, remember its id
                try:
                    m = await self.bot.send_message(tg, text, disable_notification=True)
                    self.storage.set_setting(key, str(m.message_id))
                except Exception as e2:
                    log.warning("heartbeat to %s failed: %s", tg, e2)

    # (3) external dead-man switch
    async def _ping_healthcheck(self, rows) -> None:
        url = (self.config.defaults.healthcheck_url or "").strip()
        if not url:
            return
        total = len(rows)
        ok = sum(1 for s in rows if s.connected)
        # Signal a failure only when there ARE mailboxes and none is connected.
        target = url.rstrip("/") + "/fail" if (total and ok == 0) else url
        await asyncio.to_thread(self._http_get, target)  # heartbeat: default pool is fine

    @staticmethod
    def _http_get(url: str) -> None:
        try:
            with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310 (trusted, user-set)
                r.read()
        except Exception as e:  # noqa: BLE001
            log.warning("healthcheck ping failed: %s", e)

    async def _send(self, uid: int, text: str) -> None:
        try:
            await self.bot.send_message(uid, text)
        except Exception as e:
            log.warning("alert to %s failed: %s", uid, e)
