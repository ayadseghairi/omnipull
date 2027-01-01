"""Authenticated loopback RPC and browser Native Messaging host."""

from __future__ import annotations

import http.client
import json
import logging
import struct
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO, Callable
from urllib.parse import urlsplit

from .config import ConfigStore, config_directory
from .engines import check_url
from .queue_manager import QueueManager

MAX_MESSAGE_SIZE = 1024 * 1024
HOST_NAME = "com.ayadseghairi.omnipull"
FIREFOX_EXTENSION_ID = "omnipull@ayadseghairi.github.com"


class RPCServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_handler(
    manager: QueueManager,
    token: str,
    *,
    focus_callback: Callable[[], None] | None = None,
    confirm_callback: Callable[[dict[str, Any]], None] | None = None,
):
    class Handler(BaseHTTPRequestHandler):
        server_version = "OmniPullRPC/1.0"

        def _extension_origin(self, *, preflight: bool = False) -> str | None:
            origin = self.headers.get("Origin", "")
            extension_id = self.headers.get("X-OmniPull-Extension-Id", "")
            try:
                parsed = urlsplit(origin)
                registry = json.loads(
                    (config_directory() / "browser_extensions.json").read_text(
                        encoding="utf-8"
                    )
                )
            except (OSError, json.JSONDecodeError, ValueError):
                return None
            if not isinstance(registry, dict):
                return None
            chromium_ids = registry.get("chromium", [])
            firefox_ids = registry.get("firefox", [])
            if not isinstance(chromium_ids, list) or not isinstance(firefox_ids, list):
                return None
            if (
                parsed.scheme == "chrome-extension"
                and parsed.hostname in chromium_ids
                and (preflight or parsed.hostname == extension_id)
            ):
                return origin
            if (
                parsed.scheme == "moz-extension"
                and parsed.hostname
                and FIREFOX_EXTENSION_ID in firefox_ids
                and (preflight or extension_id == FIREFOX_EXTENSION_ID)
            ):
                return origin
            return None

        def _cors_headers(self, origin: str) -> None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, X-OmniPull-Extension-Id",
            )
            self.send_header("Vary", "Origin")

        def _authorized(self) -> bool:
            return self.headers.get("Authorization", "") == f"Bearer {token}"

        def _json(
            self, status: int, payload: dict[str, Any], *, origin: str | None = None
        ) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            if origin:
                self._cors_headers(origin)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if not self._authorized():
                self._json(401, {"error": "authorization required"})
                return
            if self.path != "/v1/queue":
                self._json(404, {"error": "not found"})
                return
            self._json(200, {"downloads": manager.list()})

        def do_OPTIONS(self) -> None:
            if self.path not in {"/api/intercept", "/api/confirm"}:
                self._json(404, {"error": "not found"})
                return
            origin = self._extension_origin(preflight=True)
            if origin is None:
                self._json(403, {"error": "unregistered extension origin"})
                return
            self.send_response(204)
            self._cors_headers(origin)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/api/wake":
                if not self._authorized():
                    self._json(401, {"ok": False, "error": "authorization required"})
                    return
                if focus_callback is None:
                    self._json(503, {"ok": False, "error": "GUI instance is unavailable"})
                    return
                focus_callback()
                self._json(200, {"ok": True, "status": "focused"})
                return
            if self.path == "/api/confirm" and self._authorized():
                if confirm_callback is None:
                    self._json(
                        503,
                        {"ok": False, "error": "GUI instance is unavailable"},
                    )
                    return
                self._handle_confirmation()
                return
            if self.path in {"/api/intercept", "/api/confirm"}:
                self._intercept()
                return
            if not self._authorized():
                self._json(401, {"error": "authorization required"})
                return
            if self.path != "/v1/download":
                self._json(404, {"error": "not found"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size < 1 or size > 65536:
                    raise ValueError("request body must be between 1 and 65536 bytes")
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict) or set(payload) - {"url", "title", "category"}:
                    raise ValueError("request fields may only be url, title, and category")
                url = manager.check_url(str(payload.get("url", "")))
                identifier = manager.enqueue(
                    url,
                    title=str(payload.get("title", "")),
                    category=str(payload["category"]) if payload.get("category") else None,
                )
                self._json(202, {"id": identifier, "status": "queued"})
            except (ValueError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                self._json(500, {"error": str(exc)})

        def _intercept(self) -> None:
            origin = self._extension_origin()
            if origin is None:
                self._json(403, {"error": "unregistered extension origin"})
                return
            self._handle_confirmation(origin=origin)

        def _handle_confirmation(self, *, origin: str | None = None) -> None:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size < 1 or size > 65536:
                    raise ValueError("request body must be between 1 and 65536 bytes")
                payload = json.loads(self.rfile.read(size))
                allowed = {
                    "action", "url", "title", "referer", "page_url", "user_agent",
                    "size_bytes", "resumable", "is_manifest", "detected_formats",
                }
                if not isinstance(payload, dict) or set(payload) - allowed:
                    raise ValueError("request contains unsupported fields")
                payload["url"] = manager.check_url(str(payload.get("url", "")))
                payload["title"] = str(payload.get("title", ""))[:512]
                payload["referer"] = _referer_url(
                    str(payload.get("referer") or payload.get("page_url") or "")
                )
                payload["page_url"] = _referer_url(
                    str(payload.get("page_url") or payload.get("referer") or "")
                )
                payload["user_agent"] = _safe_user_agent(str(payload.get("user_agent", "")))
                payload["size_bytes"] = max(0, int(payload.get("size_bytes") or 0))
                payload["resumable"] = bool(payload.get("resumable"))
                payload["is_manifest"] = bool(payload.get("is_manifest"))
                payload["detected_formats"] = payload.get("detected_formats", [])
                if not isinstance(payload["detected_formats"], list):
                    raise ValueError("detected_formats must be a list")
                if confirm_callback is not None:
                    confirm_callback(payload)
                    response = {"ok": True, "status": "confirmation_opened"}
                else:
                    response = _show_confirmation(payload)
                self._json(200, response, origin=origin)
            except (ValueError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)}, origin=origin)
            except Exception as exc:
                logging.getLogger(__name__).exception("Browser HTTP fallback failed")
                self._json(500, {"error": str(exc)}, origin=origin)

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"OmniPull RPC: {fmt % args}", file=sys.stderr)

    return Handler


def serve(host: str | None = None, port: int | None = None) -> None:
    config = ConfigStore().load()
    manager = QueueManager(config.database_path, config)
    server = RPCServer(
        (host or config.rpc_host, port or config.rpc_port),
        create_handler(manager, config.rpc_token),
    )
    print(f"OmniPull RPC listening on {server.server_address[0]}:{server.server_address[1]}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _read_message() -> dict[str, Any] | None:
    header = sys.stdin.buffer.read(4)
    if not header:
        return None
    if len(header) != 4:
        raise ValueError("truncated native messaging header")
    size = struct.unpack("<I", header)[0]
    if size < 1 or size > MAX_MESSAGE_SIZE:
        raise ValueError("native messaging payload is too large")
    raw = sys.stdin.buffer.read(size)
    if len(raw) != size:
        raise ValueError("truncated native messaging payload")
    message = json.loads(raw)
    if not isinstance(message, dict):
        raise ValueError("native messaging message must be a JSON object")
    return message


def _write_message(message: dict[str, Any], output: BinaryIO | None = None) -> None:
    payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
    stream = output or sys.stdout.buffer
    stream.write(struct.pack("<I", len(payload)) + payload)
    stream.flush()


def _referer_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        if parsed.username or parsed.password:
            return ""
        return value[:4096]
    except ValueError:
        return ""


def _safe_user_agent(value: str) -> str:
    return "".join(character for character in value if character >= " " and character != "\x7f")[:1024]


def _show_confirmation(message: dict[str, Any]) -> dict[str, Any]:
    config = ConfigStore().load()
    url = check_url(str(message.get("url", "")), config.get_proxy_url())
    title = str(message.get("title", ""))[:512]
    referer = _referer_url(str(message.get("referer") or message.get("page_url") or ""))
    page_url = _referer_url(str(message.get("page_url") or referer))
    user_agent = _safe_user_agent(str(message.get("user_agent", "")))
    payload = {
        "url": url,
        "title": title,
        "referer": referer,
        "page_url": page_url,
        "user_agent": user_agent,
        "size_bytes": max(0, int(message.get("size_bytes") or 0)),
        "resumable": bool(message.get("resumable")),
        "is_manifest": bool(message.get("is_manifest")),
        "detected_formats": message.get("detected_formats", []),
    }
    connection = http.client.HTTPConnection(
        config.rpc_host, config.rpc_port, timeout=5
    )
    try:
        connection.request(
            "POST",
            "/api/confirm",
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {config.rpc_token}",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        response_body = response.read()
    except (OSError, http.client.HTTPException):
        response_body = b""
        response = None
    finally:
        connection.close()

    # 503 means a headless `omnipull --serve` holds the port: open the GUI instead.
    if response is not None and response.status != 503:
        if response.status == 200:
            result = json.loads(response_body)
            if isinstance(result, dict):
                return result
            raise RuntimeError("Running OmniPull instance returned an invalid response")
        return {
            "ok": False,
            "error": f"Running OmniPull instance returned HTTP {response.status}",
        }

    from .native_host import launch_confirmation_gui

    launch_confirmation_gui(payload)
    return {"ok": True, "status": "launched"}


def native_host(*, protocol_output: BinaryIO | None = None) -> int:
    config = ConfigStore().load()
    manager = QueueManager(config.database_path, config)
    while True:
        try:
            message = _read_message()
            if message is None:
                return 0
            if set(message) - {
                "action", "url", "title", "referer", "page_url", "user_agent",
                "size_bytes", "resumable", "is_manifest", "detected_formats",
            }:
                raise ValueError("Unsupported native messaging fields")
            action = message.get("action")
            if action == "queue":
                _write_message(
                    {
                        "ok": True,
                        "downloads": [
                            item for item in manager.list()
                            if item["status"] in {"queued", "downloading", "paused"}
                        ],
                    },
                    protocol_output,
                )
                continue
            if action not in {"confirm", "download"}:
                raise ValueError("Unsupported native messaging action")
            _write_message(_show_confirmation(message), protocol_output)
        except Exception as exc:
            logging.getLogger(__name__).exception("Native messaging request failed")
            _write_message({"ok": False, "error": str(exc)}, protocol_output)


def main() -> int:
    if "--native-host" in sys.argv[1:]:
        return native_host()
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

