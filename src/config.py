"""Load and validate config.json."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class TelegramConfig:
    bot_token: str
    allowed_user_ids: list[int] = field(default_factory=list)

    @property
    def admin_ids(self) -> list[int]:
        """The ids in config are the bot's admins. Partners are granted at runtime via
        the approval flow and live in the DB, not here."""
        return list(self.allowed_user_ids)


@dataclass
class Defaults:
    poll_interval_seconds: int = 8
    use_idle: bool = True
    idle_timeout_seconds: int = 300     # how long to hold one IDLE before renewing
    delete_mode: str = "permanent"      # "permanent" | "trash" | "off"
    trash_folder: str = "Trash"
    html_output_dir: str = "data/emails"
    # --- Monitoring / heartbeat ---
    heartbeat_interval_seconds: int = 300   # how often to refresh the "alive" message / ping
    down_alert_seconds: int = 180           # grace before alerting that a mailbox is down
    healthcheck_url: str = ""               # optional healthchecks.io ping URL (dead-man switch)
    # --- Extra folders: INBOX stays real-time (IDLE); Spam/Trash are swept on an interval ---
    secondary_scan_seconds: int = 900       # how often to check Spam/Trash (min 60)
    watch_spam: bool = True                 # also forward new mail that lands in Spam/Junk
    watch_trash: bool = True                # also forward new mail that lands in Trash
    startup_jitter_seconds: int = 15        # spread first connects so mailboxes don't hit one proxy IP at once
    home_retry_seconds: int = 1800          # when off home proxy, re-test home this often and return if healthy
    verify_ip_count: int = 3                # when a mailbox fails, re-test login on this many OTHER low-usage
                                            # pool IPs before the verdict (0 = off). Tells "dead mailbox" from
                                            # "dead proxy"; unpinned boxes auto-move to a working low-usage IP.
    # --- Smart spread across IPs: one IP (the server's own, or a proxy) only holds so
    # many mailboxes of one provider before it throttles them. Auto boxes fill the least
    # loaded IP under this cap; the direct server IP is free so it fills first, proxies
    # take the overflow. 0 = no cap (old behaviour: everything direct / on the pool).
    max_boxes_per_ip: int = 15
    # --- Reconnect: a few quick tries (a transient SSL-EOF / brief throttle usually
    # clears), then the mailbox "rests" with a growing wait so a hot IP cools down.
    fast_retries: int = 3                   # quick attempts before cooldown
    fast_retry_seconds: int = 4             # wait between quick attempts
    cooldown_base_seconds: int = 60         # first rest; doubles each round
    cooldown_max_seconds: int = 900         # longest rest between attempts
    # IMAP hosts that connect WITHOUT a proxy (work fine from the datacenter and
    # dislike residential proxies, which drop them with SSL EOF). t-online still needs
    # the proxy; web.de/gmx do not.
    direct_hosts: list = field(default_factory=lambda: ["imap.web.de", "imap.gmx.net"])


@dataclass
class StorageConfig:
    db_path: str = "data/inbox_manager.db"
    key_path: str = "secret.key"


@dataclass
class ProxyConfig:
    enabled: bool = False
    type: str = "socks5"                # only socks5 is supported
    host: str = ""
    port: int = 1080
    user: str = ""
    password: str = ""
    backups: list = field(default_factory=list)  # ["ip:port:user:pass", ...] failover order

    def as_dict(self) -> dict | None:
        """Return a dict for ImapAccountClient, or None when disabled."""
        if not self.enabled or not self.host:
            return None
        return {
            "host": self.host,
            "port": int(self.port),
            "user": self.user or None,
            "password": self.password or None,
        }


@dataclass
class ApiConfig:
    """Local HTTP control API for external apps (e.g. Client Combine). Off by default.
    Listens with TLS when tls_cert/tls_key are set; meant to sit behind HTTPS so mail
    passwords never cross the wire in the clear."""
    enabled: bool = False
    token: str = ""                     # Bearer token; empty => API refuses every request
    host: str = "0.0.0.0"
    port: int = 8443
    tls_cert: str = ""                  # path to PEM cert (relative to config dir), "" = plain HTTP
    tls_key: str = ""                   # path to PEM private key


@dataclass
class Config:
    telegram: TelegramConfig
    defaults: Defaults
    storage: StorageConfig
    proxy: ProxyConfig
    api: ApiConfig
    base_dir: Path

    @property
    def html_output_dir(self) -> Path:
        return self.base_dir / self.defaults.html_output_dir

    @property
    def proxy_dict(self) -> dict | None:
        return self.proxy.as_dict()


def load_config(path: str | Path = "config.json") -> Config:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. Copy config.example.json to config.json and fill it in."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    base_dir = path.resolve().parent

    tg = raw.get("telegram", {})
    if not tg.get("bot_token") or tg["bot_token"].startswith("PUT-YOUR"):
        raise ValueError("telegram.bot_token is not set in config.json")
    if not tg.get("allowed_user_ids"):
        raise ValueError("telegram.allowed_user_ids is empty — set your Telegram user id(s)")

    return Config(
        telegram=TelegramConfig(
            bot_token=tg["bot_token"],
            allowed_user_ids=[int(x) for x in tg["allowed_user_ids"]],
        ),
        defaults=Defaults(**{**Defaults().__dict__, **raw.get("defaults", {})}),
        storage=StorageConfig(**{**StorageConfig().__dict__, **raw.get("storage", {})}),
        proxy=ProxyConfig(**{**ProxyConfig().__dict__, **raw.get("proxy", {})}),
        api=ApiConfig(**{**ApiConfig().__dict__, **raw.get("api", {})}),
        base_dir=base_dir,
    )
