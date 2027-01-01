"""Configuration storage and URL safety checks."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit


DEFAULT_CATEGORIES = {
    "Video": [".mp4", ".mkv", ".webm", ".mov"],
    "Music": [".mp3", ".flac", ".m4a", ".ogg", ".opus"],
    "Software": [".exe", ".msi", ".deb", ".rpm", ".pkg", ".AppImage"],
    "Documents": [
        ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".epub", ".csv",
        ".xls", ".xlsx", ".ppt", ".pptx",
    ],
    "Torrents": [".torrent"],
    "Compressed": [
        ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".zst", ".tgz",
    ],
    "Images": [".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg"],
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
    proxy_enabled: bool = False
    proxy_type: str = "http"
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 8080
    proxy_username: str = ""
    proxy_password: str = ""
    categories: dict[str, list[str]] = field(
        default_factory=lambda: {key: list(value) for key, value in DEFAULT_CATEGORIES.items()}
    )
    rules: list[dict[str, str]] = field(default_factory=list)
    language: str = "en"
    max_concurrent: int = 3
    sponsorblock: bool = False

    def get_proxy_url(self) -> str | None:
        if self.proxy_enabled:
            scheme = self.proxy_type.lower()
            username = quote(self.proxy_username, safe="")
            password = quote(self.proxy_password, safe="")
            credentials = f"{username}:{password}@" if username or password else ""
            host = self.proxy_host.strip()
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            return f"{scheme}://{credentials}{host}:{self.proxy_port}"
        if self.use_tor and self.tor_proxy:
            return self.tor_proxy
        return self.proxy

    def get_masked_proxy_url(self) -> str | None:
        proxy_url = self.get_proxy_url()
        if not proxy_url:
            return None
        parsed = urlsplit(proxy_url)
        if parsed.username is None and parsed.password is None:
            return proxy_url
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://****:****@{host}{port}"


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
    def validate(config: AppConfig) -> None:
        ConfigStore._validate(config)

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
        if not isinstance(config.max_concurrent, int) or not 1 <= config.max_concurrent <= 8:
            raise ValueError("max_concurrent must be between 1 and 8")
        if config.speed_limit_bytes < 0:
            raise ValueError("speed_limit_bytes cannot be negative")
        if config.use_tor and not config.tor_proxy:
            raise ValueError("tor_proxy is required when use_tor is enabled")
        for label, value in (("proxy", config.proxy), ("tor_proxy", config.tor_proxy)):
            if value is None:
                continue
            try:
                parsed_proxy = urlsplit(value)
                proxy_port = parsed_proxy.port
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{label} must be a valid proxy URL") from exc
            if (
                parsed_proxy.scheme.lower() not in {"http", "https", "socks5", "socks5h"}
                or not parsed_proxy.hostname
                or parsed_proxy.path not in {"", "/"}
                or parsed_proxy.query
                or parsed_proxy.fragment
                or (proxy_port is not None and not 1 <= proxy_port <= 65535)
            ):
                raise ValueError(f"{label} must be a valid HTTP(S) or SOCKS5 proxy URL")
        if not isinstance(config.proxy_type, str) or config.proxy_type not in {
            "http", "https", "socks5", "socks5h"
        }:
            raise ValueError("proxy_type must be http, https, socks5, or socks5h")
        if not isinstance(config.proxy_port, int) or not 1 <= config.proxy_port <= 65535:
            raise ValueError("proxy_port must be between 1 and 65535")
        if not isinstance(config.proxy_host, str):
            raise ValueError("proxy_host must be text")
        if not isinstance(config.proxy_username, str) or not isinstance(config.proxy_password, str):
            raise ValueError("proxy credentials must be text")
        if config.proxy_enabled and not config.proxy_host.strip():
            raise ValueError("proxy_host is required when proxy is enabled")
        proxy_host = config.proxy_host.strip()
        normalized_host = (
            proxy_host[1:-1]
            if proxy_host.startswith("[") and proxy_host.endswith("]")
            else proxy_host
        )
        if (
            not normalized_host
            or any(character.isspace() or character in "/?#@" for character in normalized_host)
            or len(normalized_host) > 253
        ):
            raise ValueError("proxy_host contains invalid characters")
        if ":" in normalized_host:
            try:
                ipaddress.IPv6Address(normalized_host)
            except ValueError as exc:
                raise ValueError("proxy_host must be a hostname or IP address") from exc
        elif any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or not all(character.isalnum() or character == "-" for character in label)
            for label in normalized_host.rstrip(".").split(".")
        ):
            raise ValueError("proxy_host must be a hostname or IP address")
        if any(character in config.proxy_username + config.proxy_password for character in "\r\n"):
            raise ValueError("proxy credentials contain invalid characters")
        if len(config.proxy_username) > 1024 or len(config.proxy_password) > 1024:
            raise ValueError("proxy credentials must not exceed 1024 characters")
        if not isinstance(config.categories, dict):
            raise ValueError("categories must be an object")
        for category, extensions in DEFAULT_CATEGORIES.items():
            config.categories.setdefault(category, list(extensions))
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


def is_magnet(url: str) -> bool:
    return bool(re.match(r"magnet:\?(?:.*&)?xt=urn:bt(?:ih|mh):[0-9A-Za-z]+", url.strip(), re.I))


def resolves_remotely(proxy: str | None) -> bool:
    """True when the proxy must perform DNS, so a local lookup would leak the host."""
    return bool(proxy) and urlsplit(proxy).scheme.lower() == "socks5h"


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

