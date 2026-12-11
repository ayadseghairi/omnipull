from __future__ import annotations

import asyncio
import http.client
import json
import shutil
import zipfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnipull.core.config import AppConfig, ConfigStore, validate_download_url
from omnipull.core.engines import ChunkedHTTPDownloader, DownloadControl, DownloadPaused
from omnipull.core.i18n import I18nManager
from omnipull.core.ipc_server import RPCServer, create_handler
from omnipull.core.native_host import (
    CHROME_EXTENSION_ID,
    FIREFOX_EXTENSION_ID,
    register_browser_hosts,
)
from omnipull.core.postprocess import checksum, extract_archive
from omnipull.core.queue_manager import QueueManager
from omnipull.core.router import URLRouter


def test_config_store_round_trip(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    config = store.load()
    assert config.rpc_token
    config.max_segments = 4
    store.save(config)
    assert store.load().max_segments == 4


def test_i18n_loads_user_locales_and_falls_back_to_english(tmp_path):
    bundled = Path(__file__).resolve().parents[1] / "omnipull" / "locales"
    user_locales = tmp_path / "locales"
    user_locales.mkdir()
    (user_locales / "fr.json").write_text(
        json.dumps({
            "_meta": {"code": "fr", "name": "Français", "direction": "ltr", "author": "Contributor"},
            "toolbar": {"add_url": "Ajouter une URL"},
        }),
        encoding="utf-8",
    )
    manager = I18nManager("fr", bundled_directory=bundled, user_directory=user_locales)
    assert manager.t("toolbar.add_url") == "Ajouter une URL"
    assert manager.t("table.size") == "Size"
    assert manager.get_direction() == "ltr"
    assert any(language["code"] == "fr" for language in manager.available_languages())


def test_locale_validator_reports_invalid_json_and_missing_keys(tmp_path):
    locales = tmp_path / "locales"
    locales.mkdir()
    bundled = Path(__file__).resolve().parents[1] / "omnipull" / "locales"
    shutil.copyfile(bundled / "en.json", locales / "en.json")
    (locales / "fr.json").write_text(
        '{"_meta":{"code":"fr","name":"Français","direction":"ltr","author":"Contributor"}}',
        encoding="utf-8",
    )
    (locales / "broken.json").write_text("{ invalid", encoding="utf-8")
    errors, checked = I18nManager.validate_bundled_locales(locales)
    assert checked == 3
    assert any("invalid JSON" in error for error in errors)
    assert any("missing key 'toolbar.add_url'" in error for error in errors)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://localhost/private", "https://user:pass@example.org/"])
def test_url_validation_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        validate_download_url(url, resolve_dns=False)


def test_router_selects_media_engines():
    router = URLRouter()
    assert router.route("https://www.youtube.com/watch?v=abc").engine == "yt-dlp"
    assert router.route("https://cdn.example.org/live.m3u8").engine == "streamlink"
    assert router.route("https://cdn.example.org/archive.zip").engine == "aria2c"


def test_queue_persists_items_and_status(tmp_path, monkeypatch):
    monkeypatch.setattr("omnipull.core.queue_manager.validate_download_url", lambda value: value)
    config = AppConfig(database_path=str(tmp_path / "queue.sqlite3"), download_directory=str(tmp_path / "downloads"))
    manager = QueueManager(config.database_path, config)
    identifier = manager.enqueue("https://example.org/file.pdf")
    manager.set_status(identifier, "paused")
    assert QueueManager(config.database_path, config).list()[0]["status"] == "paused"


def test_queue_persists_seen_url_actions(tmp_path):
    config = AppConfig(database_path=str(tmp_path / "queue.sqlite3"))
    manager = QueueManager(config.database_path, config)
    url = "https://example.org/video.mp4"

    assert not manager.has_seen_url(url)
    manager.mark_url_seen(url, "dismissed")
    assert manager.has_seen_url(url)
    assert manager.seen_url_action(url) == "dismissed"
    manager.mark_url_seen(url, "accepted")
    assert manager.seen_url_action(url) == "accepted"
    with pytest.raises(ValueError):
        manager.mark_url_seen(url, "ignored")


def test_native_host_registration_writes_browser_manifests(tmp_path, monkeypatch):
    import omnipull.core.native_host as native_host

    home = tmp_path / "home"
    config = home / ".config" / "omnipull"
    executable = tmp_path / "bin" / "omnipull-native-host"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setattr(native_host, "config_directory", lambda: config)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(native_host.shutil, "which", lambda _name: str(executable))
    monkeypatch.setattr(native_host.sys, "executable", str(tmp_path / "python"))

    paths = register_browser_hosts(CHROME_EXTENSION_ID)
    assert len(paths) == 5
    chromium = json.loads(paths[0].read_text(encoding="utf-8"))
    firefox = json.loads(paths[-1].read_text(encoding="utf-8"))
    assert chromium["path"] == str(executable.resolve())
    assert chromium["allowed_origins"] == [
        f"chrome-extension://{CHROME_EXTENSION_ID}/"
    ]
    assert firefox["allowed_extensions"] == [FIREFOX_EXTENSION_ID]
    with pytest.raises(ValueError):
        register_browser_hosts("invalid")


def test_extension_http_fallback_requires_registered_extension_and_excludes_cookies(
    tmp_path, monkeypatch
):
    import omnipull.core.ipc_server as ipc_server

    config_directory = tmp_path / "config" / "omnipull"
    config_directory.mkdir(parents=True)
    (config_directory / "browser_extensions.json").write_text(
        json.dumps(
            {
                "chromium": [CHROME_EXTENSION_ID],
                "firefox": [FIREFOX_EXTENSION_ID],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ipc_server, "config_directory", lambda: config_directory)
    monkeypatch.setattr(ipc_server, "validate_download_url", lambda url: url)
    monkeypatch.setattr(
        ipc_server,
        "_show_confirmation",
        lambda _request: {"ok": True, "status": "confirmation_accepted", "action": "later"},
    )
    manager = QueueManager(str(tmp_path / "queue.sqlite3"), AppConfig())
    server = RPCServer(
        ("127.0.0.1", 0), create_handler(manager, "test-token")
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"chrome-extension://{CHROME_EXTENSION_ID}"
    headers = {
        "Origin": origin,
        "X-OmniPull-Extension-Id": CHROME_EXTENSION_ID,
    }
    try:
        connection = http.client.HTTPConnection(*server.server_address, timeout=5)
        connection.request(
            "OPTIONS",
            "/api/intercept",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-omnipull-extension-id",
            },
        )
        preflight = connection.getresponse()
        assert preflight.status == 204
        assert preflight.getheader("Access-Control-Allow-Origin") == origin
        preflight.read()

        payload = json.dumps(
            {
                "url": "https://example.org/video.mp4",
                "title": "Video",
                "referer": "https://example.org/watch",
            }
        )
        connection.request(
            "POST",
            "/api/intercept",
            body=payload,
            headers={**headers, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["status"] == "confirmation_accepted"

        payload_with_cookie = json.dumps(
            {"url": "https://example.org/video.mp4", "cookies": "secret"}
        )
        connection.request(
            "POST",
            "/api/intercept",
            body=payload_with_cookie,
            headers={**headers, "Content-Type": "application/json"},
        )
        assert connection.getresponse().status == 400
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_queue_persists_confirmation_and_schedule_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr("omnipull.core.queue_manager.validate_download_url", lambda value: value)
    config = AppConfig(database_path=str(tmp_path / "queue.sqlite3"), download_directory=str(tmp_path / "downloads"))
    manager = QueueManager(config.database_path, config)
    scheduled_at = time.time() + 3600
    identifier = manager.enqueue(
        "https://example.org/song.m4a",
        filename="song.m4a",
        format_profile="Audio Only M4A",
        referer="https://example.org",
        size_bytes=4096,
        resume_supported=True,
        scheduled_at=scheduled_at,
    )
    manager.set_scheduled(identifier, scheduled_at + 60)
    item = manager.list()[0]
    assert item["filename"] == "song.m4a"
    assert item["format_profile"] == "Audio Only M4A"
    assert item["referer"] == "https://example.org"
    assert item["size_bytes"] == 4096
    assert item["resume_supported"] == 1
    assert item["scheduled_at"] == scheduled_at + 60
    assert asyncio.run(manager.run_next(scheduled_only=True)) is None

    with manager._connect() as db:
        db.execute("UPDATE downloads SET status='downloading' WHERE id=?", (identifier,))
    assert manager.recover_interrupted() == 1
    assert manager.list()[0]["status"] == "queued"


def test_queue_bridges_progress_and_persists_chunk_state(tmp_path, monkeypatch):
    monkeypatch.setattr("omnipull.core.queue_manager.validate_download_url", lambda value: value)
    config = AppConfig(database_path=str(tmp_path / "queue.sqlite3"), download_directory=str(tmp_path / "downloads"))
    manager = QueueManager(config.database_path, config)
    manager.engines.available = lambda _engine: False

    class FakeDownloader:
        def download(self, _url, directory, *, filename, progress, chunk_progress, state_callback, **_kwargs):
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / filename
            chunks = [{"status": "downloading", "received": 2, "total": 4, "speed": 10.0, "verified": False}]
            state_callback({
                "etag": '"stable"', "accept_ranges": True, "resume_supported": True,
                "total_bytes": 4, "bytes_received": 2, "speed_bytes": 10,
                "segment_count": 1, "chunk_map": chunks,
            })
            progress(2, 4, 10.0)
            chunks[0] = {
                "status": "completed", "received": 4, "total": 4,
                "speed": 10.0, "verified": True,
            }
            chunk_progress(0, "completed", 4, 4, 10.0, True)
            state_callback({
                "etag": '"stable"', "accept_ranges": True, "resume_supported": True,
                "total_bytes": 4, "bytes_received": 4, "speed_bytes": 0,
                "segment_count": 1, "chunk_map": chunks,
            })
            target.write_bytes(b"data")
            return target

    manager.http = FakeDownloader()
    identifier = manager.enqueue("https://example.org/file.bin")
    manager.mark_url_seen("https://example.org/file.bin", "accepted")
    progress_events = []
    chunk_events = []
    result = asyncio.run(manager.run_next(
        progress=lambda *event: progress_events.append(event),
        chunk_progress=lambda *event: chunk_events.append(event),
    ))
    item = manager.list()[0]
    assert result["status"] == "completed"
    assert item["status"] == "completed"
    assert manager.seen_url_action("https://example.org/file.bin") == "completed"
    assert item["etag"] == '"stable"'
    assert item["accept_ranges"] == 1
    assert item["resume_supported"] == 1
    assert item["bytes_received"] == 4
    assert json.loads(item["chunk_map"])[0]["status"] == "completed"
    assert progress_events[0][0] == identifier
    assert chunk_events[0][:3] == (identifier, 0, "completed")


def test_checksum_and_safe_archive_extract(tmp_path):
    source = tmp_path / "sample.txt"
    source.write_text("OmniPull", encoding="utf-8")
    assert checksum(source) == "cdc9cf716ffe9c1fc866c5e614d58418a82b702e7fa0161137c86f4cb4bf871e"
    archive = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape.txt", "unsafe")
    with pytest.raises(ValueError, match="escapes"):
        extract_archive(archive, tmp_path / "extracted")


def test_chunked_downloader_validates_ranges_and_reports_progress(tmp_path, monkeypatch):
    content = b"x" * (2 * 1024 * 1024)

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            chunk = content[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(content)}")
            self.end_headers()
            self.wfile.write(chunk)

        def log_message(self, _format, *_args):
            return

    monkeypatch.setattr("omnipull.core.engines.validate_download_url", lambda value: value)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    progress = []
    try:
        url = f"http://127.0.0.1:{server.server_port}/sample.bin"
        result = ChunkedHTTPDownloader(segments=4).download(
            url, tmp_path, progress=lambda received, total, speed: progress.append((received, total, speed))
        )
        assert result.read_bytes() == content
        assert progress[-1][0:2] == (len(content), len(content))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_chunked_downloader_pauses_and_resumes_partial_ranges(tmp_path, monkeypatch):
    content = b"r" * (8 * 1024 * 1024)

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"stable"')
            self.end_headers()

        def do_GET(self):
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            chunk = content[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(content)}")
            self.send_header("ETag", '"stable"')
            self.end_headers()
            try:
                for offset in range(0, len(chunk), 65536):
                    self.wfile.write(chunk[offset : offset + 65536])
                    self.wfile.flush()
                    time.sleep(0.002)
            except BrokenPipeError:
                pass

        def log_message(self, _format, *_args):
            return

    monkeypatch.setattr("omnipull.core.engines.validate_download_url", lambda value: value)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = f"http://127.0.0.1:{server.server_port}/resumable.bin"
    control = DownloadControl()
    downloader = ChunkedHTTPDownloader(segments=4)
    started = threading.Event()
    states = []
    outcome = []

    def run_download():
        try:
            outcome.append(downloader.download(
                url,
                tmp_path,
                control=control,
                state_callback=states.append,
                chunk_progress=lambda _i, state, *_rest: started.set() if state == "downloading" else None,
            ))
        except Exception as exc:
            outcome.append(exc)

    transfer = threading.Thread(target=run_download)
    try:
        transfer.start()
        assert started.wait(5)
        control.pause()
        transfer.join(timeout=5)
        assert not transfer.is_alive()
        assert isinstance(outcome[0], DownloadPaused)
        assert (tmp_path / "resumable.bin.parts").is_dir()

        control.resume()
        resumed = downloader.download(
            url,
            tmp_path,
            control=control,
            resume_state=states[-1],
        )
        assert resumed.read_bytes() == content
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
