"""macOS Keychain credential helper (uses built-in /usr/bin/security; zero external deps).

Keeps Clockify API keys & workspace IDs out of SQLite databases and out of `.app` bundles.
"""

from __future__ import annotations

import os
import platform
import subprocess
from typing import Dict, Optional

SERVICE_NAME = "TerranixClockifyDashboard"
KNOWN_KEYS = ("CLOCKIFY_API_KEY", "CLOCKIFY_WORKSPACE_ID")


def _is_macos() -> bool:
    return platform.system() == "Darwin" and os.path.exists("/usr/bin/security")


def get_secret(account: str) -> Optional[str]:
    if _is_macos():
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/security",
                    "find-generic-password",
                    "-s",
                    SERVICE_NAME,
                    "-a",
                    account,
                    "-w",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip()
                if val:
                    return val
        except OSError:
            pass
    return os.getenv(account) or None


def set_secret(account: str, value: str) -> bool:
    if not _is_macos():
        return False
    proc = subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-U",
            "-s",
            SERVICE_NAME,
            "-a",
            account,
            "-w",
            value,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def delete_secret(account: str) -> bool:
    if not _is_macos():
        return False
    proc = subprocess.run(
        [
            "/usr/bin/security",
            "delete-generic-password",
            "-s",
            SERVICE_NAME,
            "-a",
            account,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def get_keychain_status() -> Dict[str, bool]:
    """Return only booleans — never return raw secret values to the browser UI."""
    return {k: bool(get_secret(k)) for k in KNOWN_KEYS}


def build_subprocess_env() -> Dict[str, str]:
    """Build environment dict for child connector scripts, injecting Keychain secrets in-memory."""
    env = os.environ.copy()
    for k in KNOWN_KEYS:
        val = get_secret(k)
        if val:
            env[k] = val
    return env
