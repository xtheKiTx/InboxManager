"""Symmetric encryption for stored mailbox passwords.

The key is read from the INBOX_MANAGER_KEY environment variable if set,
otherwise from (and created at) key_path. Keep that key file out of git.
"""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet

KEY_ENV = "INBOX_MANAGER_KEY"


def _load_or_create_key(key_path: Path) -> bytes:
    env = os.environ.get(KEY_ENV)
    if env:
        return env.encode()
    if key_path.exists():
        return key_path.read_bytes()
    key = Fernet.generate_key()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(key)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass  # Windows: best effort
    return key


class Cipher:
    def __init__(self, key_path: str | Path = "secret.key") -> None:
        self._fernet = Fernet(_load_or_create_key(Path(key_path)))

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        return self._fernet.decrypt(token.encode()).decode()
