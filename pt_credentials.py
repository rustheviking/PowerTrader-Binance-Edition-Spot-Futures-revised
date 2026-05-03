"""
pt_credentials.py — PowerTrader Binance Edition
Secure API key storage and retrieval.

Security model:
  1. Keys are NEVER stored in plain-text files.
  2. Primary: OS keychain (Windows Credential Manager / macOS Keychain /
     Linux SecretService via keyring).
  3. Fallback: AES-256 Fernet-encrypted file (.pt_vault) whose encryption
     key is derived from a master password via PBKDF2-HMAC-SHA256 (390 000 iters).
  4. Raw keys live in memory only as long as needed.
  5. No key material ever touches gui_settings.json or any plain-text file.

Credential slots:
  None / ""      → default (backwards-compatible, used by headless mode)
  "spot_live"    → Binance spot real keys
  "spot_demo"    → Binance spot testnet keys
  "futures_live" → Binance futures real keys
  "futures_demo" → Binance futures testnet keys
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Optional, Tuple

# ---------------------------------------------------------------------------
# Optional heavy deps — imported lazily so the app still boots without them
# ---------------------------------------------------------------------------
try:
    import keyring  # type: ignore
    _KEYRING_OK = True
except ImportError:
    _KEYRING_OK = False

try:
    from cryptography.fernet import Fernet          # type: ignore
    from cryptography.hazmat.primitives import hashes  # type: ignore
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC  # type: ignore
    _CRYPTO_OK = True
except ImportError:
    _CRYPTO_OK = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
KEYRING_SERVICE = "PowerTrader"
VAULT_FILENAME  = ".pt_vault"
SALT_FILENAME   = ".pt_salt"
KDF_ITERS       = 390_000

_SLOT_LABELS = {
    None:            "DEFAULT",
    "":              "DEFAULT",
    "spot_live":     "SPOT LIVE",
    "spot_demo":     "SPOT DEMO",
    "futures_live":  "FUTURES LIVE",
    "futures_demo":  "FUTURES DEMO",
}


def _slot_key(slot: str | None) -> Tuple[str, str]:
    """Return (keyring_key_entry, keyring_secret_entry) for a slot."""
    prefix = f"pt_{slot}_" if slot else "pt_"
    return f"{prefix}api_key", f"{prefix}api_secret"


# ---------------------------------------------------------------------------
# Keyring backend
# ---------------------------------------------------------------------------

def _keyring_save(slot: str | None, api_key: str, api_secret: str, base_dir: Path) -> bool:
    if not _KEYRING_OK:
        return False
    try:
        k_entry, s_entry = _slot_key(slot)
        keyring.set_password(KEYRING_SERVICE, k_entry,   api_key)
        keyring.set_password(KEYRING_SERVICE, s_entry, api_secret)
        return True
    except Exception as exc:
        print(f"[Credentials] Keyring save failed: {exc}")
        return False


def _keyring_load(slot: str | None) -> Tuple[Optional[str], Optional[str]]:
    if not _KEYRING_OK:
        return None, None
    try:
        k_entry, s_entry = _slot_key(slot)
        key    = keyring.get_password(KEYRING_SERVICE, k_entry)
        secret = keyring.get_password(KEYRING_SERVICE, s_entry)
        return key, secret
    except Exception:
        return None, None


def _keyring_exists(slot: str | None) -> bool:
    key, _ = _keyring_load(slot)
    return bool(key)


def _keyring_delete(slot: str | None) -> None:
    if not _KEYRING_OK:
        return
    try:
        k_entry, s_entry = _slot_key(slot)
        keyring.delete_password(KEYRING_SERVICE, k_entry)
        keyring.delete_password(KEYRING_SERVICE, s_entry)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Encrypted vault backend
# ---------------------------------------------------------------------------

def _derive_key(password: str, salt: bytes) -> bytes:
    if not _CRYPTO_OK:
        raise RuntimeError("cryptography package not installed.")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=KDF_ITERS,
    )
    raw = kdf.derive(password.encode())
    return base64.urlsafe_b64encode(raw)


def _vault_path(base_dir: Path, slot: str | None) -> Path:
    suffix = f"_{slot}" if slot else ""
    return base_dir / f"{VAULT_FILENAME}{suffix}"


def _salt_path(base_dir: Path, slot: str | None) -> Path:
    suffix = f"_{slot}" if slot else ""
    return base_dir / f"{SALT_FILENAME}{suffix}"


def _vault_save(slot: str | None, api_key: str, api_secret: str,
                base_dir: Path, master_password: str | None = None) -> bool:
    if not _CRYPTO_OK:
        print("[Credentials] cryptography not installed — cannot use vault.")
        return False
    try:
        salt = secrets.token_bytes(32)
        # Use supplied password (from GUI) or prompt interactively (headless)
        if master_password:
            password = master_password
        else:
            password = getpass.getpass(
                f"[Credentials] Set vault password for {_SLOT_LABELS.get(slot, slot)}: "
            )
        fernet_key = _derive_key(password, salt)
        fernet     = Fernet(fernet_key)
        payload    = json.dumps({"key": api_key, "secret": api_secret}).encode()
        encrypted  = fernet.encrypt(payload)

        _salt_path(base_dir, slot).write_bytes(salt)
        _vault_path(base_dir, slot).write_bytes(encrypted)
        return True
    except Exception as exc:
        print(f"[Credentials] Vault save failed: {exc}")
        return False


def _vault_load(slot: str | None, base_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    vp = _vault_path(base_dir, slot)
    sp = _salt_path(base_dir, slot)
    if not vp.exists() or not sp.exists():
        return None, None
    if not _CRYPTO_OK:
        print("[Credentials] cryptography not installed — cannot decrypt vault.")
        return None, None
    try:
        salt      = sp.read_bytes()
        encrypted = vp.read_bytes()
        password  = getpass.getpass(
            f"[Credentials] Vault password for {_SLOT_LABELS.get(slot, slot)}: "
        )
        fernet_key = _derive_key(password, salt)
        fernet     = Fernet(fernet_key)
        payload    = json.loads(fernet.decrypt(encrypted))
        return payload["key"], payload["secret"]
    except Exception as exc:
        print(f"[Credentials] Vault decrypt failed: {exc}")
        return None, None


def _vault_exists(slot: str | None, base_dir: Path) -> bool:
    return _vault_path(base_dir, slot).exists() and _salt_path(base_dir, slot).exists()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def credentials_exist(base_dir: Path, slot: str | None = None) -> bool:
    """
    Return True if credentials exist for this slot (any backend).

    When called with slot=None (startup check), also checks all named slots
    so the "No API credentials found" banner never appears if the user has
    saved keys under any specific slot (spot_live, spot_demo, etc.).
    """
    # 1. Env vars (headless / VPS mode)
    if os.environ.get("PT_BINANCE_API_KEY") and os.environ.get("PT_BINANCE_API_SECRET"):
        return True

    # 2. Exact slot check
    if _keyring_exists(slot):
        return True
    if _vault_exists(slot, base_dir):
        return True

    # 3. If no specific slot requested, check all known slots as fallback
    #    (handles the startup "any credentials at all?" check in pt_hub.py)
    if slot is None:
        for s in ("spot_live", "spot_demo", "futures_live", "futures_demo"):
            if _keyring_exists(s):
                return True
            if _vault_exists(s, base_dir):
                return True

    return False


def load_credentials(base_dir: Path, slot: str | None = None) -> Tuple[str, str]:
    """
    Load API credentials for `slot`.
    Tries: env vars → keyring → vault.
    Raises RuntimeError if none found.
    """
    # 1. Environment variables (headless / VPS mode)
    env_key    = os.environ.get("PT_BINANCE_API_KEY",    "")
    env_secret = os.environ.get("PT_BINANCE_API_SECRET", "")
    if env_key and env_secret:
        return env_key, env_secret

    # 2. OS keychain
    key, secret = _keyring_load(slot)
    if key and secret:
        return key, secret

    # 3. Encrypted vault
    key, secret = _vault_load(slot, base_dir)
    if key and secret:
        return key, secret

    label = _SLOT_LABELS.get(slot, str(slot))
    raise RuntimeError(
        f"No credentials found for slot [{label}].\n"
        f"Run:  python pt_hub.py  → Settings → API Setup"
    )


def save_credentials(
    api_key: str,
    api_secret: str,
    base_dir: Path,
    master_password: str | None = None,
    slot: str | None = None,
) -> str:
    """
    Save credentials for `slot`.
    Signature matches what pt_hub.py's APISetupDialog._save() calls:
        save_credentials(key, sec, self.base_dir, master_password=pw or None, slot=slot)

    Tries OS keychain first; falls back to AES-256 encrypted vault.
    Returns "keychain" or "vault" to indicate which backend was used.
    """
    if not api_key or not api_secret:
        raise ValueError("API key and secret must not be empty.")

    if _keyring_save(slot, api_key, api_secret, base_dir):
        label = _SLOT_LABELS.get(slot, str(slot))
        print(f"[Credentials] Saved to OS keychain — slot [{label}].")
        return "keychain"

    # Keyring unavailable — use vault
    print("[Credentials] Keyring unavailable — using encrypted vault.")
    ok = _vault_save(slot, api_key, api_secret, base_dir,
                     master_password=master_password)
    if ok:
        return "vault"
    raise RuntimeError(
        "Failed to save credentials to keychain or vault.\n"
        "Ensure 'keyring' or 'cryptography' is installed."
    )


def delete_credentials(base_dir: Path, slot: str | None = None) -> None:
    """Remove credentials for `slot` from all backends."""
    _keyring_delete(slot)
    try:
        _vault_path(base_dir, slot).unlink(missing_ok=True)
        _salt_path(base_dir, slot).unlink(missing_ok=True)
    except Exception:
        pass
    label = _SLOT_LABELS.get(slot, str(slot))
    print(f"[Credentials] Deleted slot [{label}].")


def interactive_setup(base_dir: Path, slot: str | None = None) -> bool:
    """
    Interactive CLI credential setup.
    Used by start_headless.py --setup and the GUI setup dialog.
    """
    label = _SLOT_LABELS.get(slot, str(slot) if slot else "DEFAULT")
    print(f"\n── API Key Setup — {label} ──")
    print("Enter your Binance API credentials.")
    print("Keys are stored securely and never written to plain-text files.\n")

    try:
        api_key    = input("API Key:    ").strip()
        api_secret = getpass.getpass("API Secret: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n[Credentials] Setup cancelled.")
        return False

    if not api_key or not api_secret:
        print("[Credentials] Empty input — aborting.")
        return False

    return save_credentials(base_dir, api_key, api_secret, slot)
