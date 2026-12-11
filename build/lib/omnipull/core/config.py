"""Configuration storage and URL safety checks."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import socket
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


DEFAULT_CATEGORIES = {
    "Video": [".mp4", ".mkv", ".webm", ".mov"],
    "Music": [".mp3", ".flac", ".m4a", ".ogg", ".opus"],
    "Software": [".exe", ".msi", ".deb", ".rpm", ".pkg", ".AppImage"],
    "Documents": [".pdf", ".docx", ".odt", ".txt", ".epub"],
    "Torrents": [".torrent"],
}


def config_directory() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "omnipull"


@dataclass
class AppConfig:
    download_directory: str = str(Path.home() / "Downloads")
    database_path: str = str(config_directory() / "queue.sqlite3")
    rpc_host: str = "127.0.0.1"
    rpc_port: int = 49152
    rpc_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    max_segments: int = 16
    speed_limit_bytes: int = 0
    proxy: str | None = None
    tor_proxy: str | None = None
    use_tor: bool = False
    categories: dict[str, list[str]] = field(
        default_factory=lambda: {key: list(value) for key, value in DEFAULT_CATEGORIES.items()}
    )
    rules: list[dict[str, str]] = field(default_factory=list)
    language: str = "en"


class ConfigStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config_directory() / "config.json"

    def load(self) -> AppConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            config = AppConfig()
            self.save(config)
            return config
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("configuration root must be a JSON object")
            allowed = AppConfig.__dataclass_fields__.keys()
            config = AppConfig(**{key: value for key, value in data.items() if key in allowed})
            self._validate(config)
            return config
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"Unable to load OmniPull configuration at {self.path}: {exc}") from exc

    def save(self, config: AppConfig) -> None:
        self._validate(config)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(asdict(config), indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)
        if os.name != "nt":
            self.path.chmod(0o600)

    @staticmethod
    def _validate(config: AppConfig) -> None:
        try:
            rpc_address = ipaddress.ip_address(config.rpc_host)
        except ValueError as exc:
            raise ValueError("rpc_host must be a loopback IP address") from exc
        if not rpc_address.is_loopback:
            raise ValueError("rpc_host must be a loopback IP address")
        if not (1 <= config.rpc_port <= 65535):
            raise ValueError("rpc_port must be between 1 and 65535")
        if not (1 <= config.max_segments <= 64):
            raise ValueError("max_segments must be between 1 and 64")
        if config.speed_limit_bytes < 0:
            raise ValueError("speed_limit_bytes cannot be negative")
        if config.use_tor and not config.tor_proxy:
            raise ValueError("tor_proxy is required when use_tor is enabled")
        if not config.rpc_token:
            raise ValueError("rpc_token cannot be empty")
        if not isinstance(config.language, str) or not config.language.strip():
            raise ValueError("language must be a non-empty language code")


def validate_download_url(url: str, *, resolve_dns: bool = True) -> str:
    """Accept only public HTTP(S) URLs, rejecting local and non-routable targets."""
    candidate = url.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only absolute HTTP and HTTPS URLs are supported")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing embedded credentials are not accepted")

    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
        raise ValueError("Localhost URLs are not accepted")

    try:
        address = ipaddress.ip_address(hostname)
        addresses = [address]
    except ValueError:
        if not resolve_dns:
            return candidate
        try:
            results = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve URL hostname: {hostname}") from exc
        addresses = [ipaddress.ip_address(result[4][0].split("%", 1)[0]) for result in results]
    if not addresses:
        raise ValueError("URL hostname resolved to no addresses")
    if any(not address.is_global for address in addresses):
        raise ValueError("URLs resolving to private, reserved, or local addresses are not accepted")
    return candidate


def category_for(filename: str, categories: dict[str, list[str]] | None = None) -> str:
    suffix = Path(filename).suffix.lower()
    for category, extensions in (categories or DEFAULT_CATEGORIES).items():
        if suffix in {extension.lower() for extension in extensions}:
            return category
    return "Documents"


def merge_config(data: dict[str, Any], config: AppConfig) -> AppConfig:
    allowed = AppConfig.__dataclass_fields__.keys()
    updated = asdict(config)
    updated.update({key: value for key, value in data.items() if key in allowed})
    result = AppConfig(**updated)
    ConfigStore._validate(result)
    return result

