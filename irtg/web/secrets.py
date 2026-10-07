"""Encryption at rest for GitHub tokens and AI API keys.

Fernet (AES-128-CBC + HMAC-SHA256, from `cryptography`) with a key stored next
to the database, or supplied via ``IRTG_WEB_SECRET_KEY``. This protects secrets
from casual disclosure (a copied database file, a backup, a screenshot of a
table dump). It does not protect against someone who can read both the database
and the key file -- nothing local can; that is the OS account boundary.

Alternative considered: the OS keyring (`keyring` package). Rejected for now:
headless servers and containers often have no keyring backend.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class SecretError(RuntimeError):
    pass


def _key_path(data_dir: Path) -> Path:
    return data_dir / "web-secret.key"


@lru_cache(maxsize=4)
def _fernet(data_dir: str) -> Fernet:
    env = os.environ.get("IRTG_WEB_SECRET_KEY")
    if env:
        return Fernet(env.encode())
    path = _key_path(Path(data_dir))
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Fernet.generate_key())
        try:
            path.chmod(0o600)
        except OSError:  # Windows: ACLs, chmod is mostly a no-op
            pass
    return Fernet(path.read_bytes().strip())


def encrypt(data_dir: Path, plaintext: str) -> str:
    return _fernet(str(data_dir)).encrypt(plaintext.encode()).decode()


def decrypt(data_dir: Path, token: str) -> str:
    try:
        return _fernet(str(data_dir)).decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise SecretError(
            "stored secret cannot be decrypted (the key file changed); re-enter it in Settings"
        ) from exc


def mask(secret: str) -> str:
    """What the browser is allowed to see: the last 4 characters."""
    tail = secret[-4:] if len(secret) >= 8 else ""
    return f"••••{tail}"
