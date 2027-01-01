"""Native-messaging host entry point and browser registration helpers."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .config import config_directory

CHROME_EXTENSION_ID = "abfemncgkgieoafaedcgdjlgaalmaied"
FIREFOX_EXTENSION_ID = "omnipull@ayadseghairi.github.com"
# Without a locale, Mozilla redirects to the visitor's language.
FIREFOX_ADDON_URL = "https://addons.mozilla.org/firefox/addon/omnipull-download-companion/"
HOST_NAME = "com.ayadseghairi.omnipull"
CHROME_ID_PATTERN = re.compile(r"^[a-p]{32}$")


def launch_confirmation_gui(payload: dict[str, Any]) -> None:
    candidates = [
        Path(sys.argv[0]).resolve().with_name("omnipull-gui"),
        Path.home() / ".local/share/omnipull/venv/bin/omnipull-gui",
    ]
    located = shutil.which("omnipull-gui")
    if located:
        candidates.insert(0, Path(located))
    gui = next((candidate for candidate in candidates if candidate.is_file()), None)
    if gui is None:
        raise RuntimeError("The omnipull-gui executable is not available on this system")
    encoded_payload = base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    environment = os.environ.copy()
    for variable in ("DISPLAY", "WAYLAND_DISPLAY"):
        if variable in os.environ:
            environment[variable] = os.environ[variable]
    subprocess.Popen(
        [str(gui), "--confirm-payload", encoded_payload],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
    )


def _native_host_path() -> Path:
    sibling = Path(sys.executable).with_name("omnipull-native-host")
    located = shutil.which("omnipull-native-host")
    candidate = sibling if sibling.is_file() else Path(located) if located else sibling
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise RuntimeError(
            "omnipull-native-host is not installed or is not executable; reinstall OmniPull."
        )
    return candidate.resolve()


def register_browser_hosts(chrome_extension_id: str) -> list[Path]:
    extension_id = chrome_extension_id.strip().lower()
    if extension_id == FIREFOX_EXTENSION_ID:
        extension_id = CHROME_EXTENSION_ID
    if not CHROME_ID_PATTERN.fullmatch(extension_id):
        raise ValueError(
            "Enter the Chromium extension ID (32 characters from a through p) "
            "or OmniPull's Firefox add-on ID."
        )

    host_path = _native_host_path()
    config_root = config_directory().parent
    chromium_manifest: dict[str, Any] = {
        "name": HOST_NAME,
        "description": "OmniPull browser-to-desktop download confirmation",
        "path": str(host_path),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id}/"],
    }
    firefox_manifest: dict[str, Any] = {
        "name": HOST_NAME,
        "description": "OmniPull browser-to-desktop download confirmation",
        "path": str(host_path),
        "type": "stdio",
        "allowed_extensions": [FIREFOX_EXTENSION_ID],
    }
    destinations = (
        (config_root / "BraveSoftware/Brave-Browser/NativeMessagingHosts", chromium_manifest),
        (config_root / "BraveSoftware/Brave-Origin/NativeMessagingHosts", chromium_manifest),
        (config_root / "google-chrome/NativeMessagingHosts", chromium_manifest),
        (config_root / "chromium/NativeMessagingHosts", chromium_manifest),
        (config_root / "microsoft-edge/NativeMessagingHosts", chromium_manifest),
        (Path.home() / ".mozilla/native-messaging-hosts", firefox_manifest),
    )
    written: list[Path] = []
    for directory, manifest in destinations:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{HOST_NAME}.json"
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=directory, prefix=f".{HOST_NAME}.", delete=False
        ) as temporary:
            json.dump(manifest, temporary, indent=2)
            temporary.write("\n")
            temporary_path = Path(temporary.name)
        os.chmod(temporary_path, 0o644)
        temporary_path.replace(path)
        written.append(path)

    registry = config_directory() / "browser_extensions.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=registry.parent, prefix=".browser_extensions.", delete=False
    ) as temporary:
        json.dump(
            {
                "chromium": [extension_id],
                "firefox": [FIREFOX_EXTENSION_ID],
            },
            temporary,
            indent=2,
        )
        temporary.write("\n")
        registry_temp = Path(temporary.name)
    os.chmod(registry_temp, 0o600)
    registry_temp.replace(registry)
    return written


def main() -> int:
    protocol_output = sys.stdout.buffer
    log_path = config_directory() / "native_host.log"
    log_file = None
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        os.chmod(log_path, 0o600)
    except OSError as exc:
        if log_file:
            log_file.close()
        from .ipc_server import _write_message

        _write_message({"ok": False, "error": str(exc)}, protocol_output)
        return 1
    assert log_file is not None
    sys.stdout = log_file
    sys.stderr = log_file
    logging.basicConfig(
        filename=log_path,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        from .ipc_server import native_host

        return native_host(protocol_output=protocol_output)
    except Exception as exc:
        logging.exception("Native messaging host failed")
        try:
            from .ipc_server import _write_message

            _write_message(
                {"ok": False, "error": str(exc)},
                protocol_output,
            )
        except (BrokenPipeError, OSError):
            logging.exception("Could not send native host failure response")
        return 1
    finally:
        log_file.close()


if __name__ == "__main__":
    raise SystemExit(main())
