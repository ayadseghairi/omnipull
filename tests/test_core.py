from __future__ import annotations

import asyncio
import base64
import hashlib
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
from omnipull.core.engines import engine_executable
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
    assert router.route("https://www.tiktok.com/@creator/video/123").engine == "yt-dlp"
    assert router.route("https://x.com/creator/status/123").engine == "yt-dlp"
    assert router.route("https://www.facebook.com/watch/?v=123").engine == "yt-dlp"
    assert router.route("https://soundcloud.com/creator/track").engine == "yt-dlp"
    assert router.route("https://cdn.example.org/live.m3u8").engine == "yt-dlp"
    assert router.route("https://cdn.example.org/archive.zip").engine == "builtin"


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn.example.org/master.m3u8",
        "https://cdn.example.org/stream?format=m3u8",
        "https://cdn.example.org/stream?mime=application%2Fvnd.apple.mpegurl",
        "https://cdn.example.org/manifest.mpd",
    ],
)
def test_router_keeps_hls_and_dash_manifests_off_raw_downloaders(url):
    route = URLRouter().route(url)
    assert route.engine == "yt-dlp"
    assert route.fallbacks == ("ffmpeg",)


def test_router_accepts_manifest_detected_from_response_content_type():
    route = URLRouter().route("https://cdn.example.org/manifest", is_manifest=True)
    assert route.engine == "yt-dlp"
    assert route.fallbacks == ("ffmpeg",)


def test_chromium_manifest_key_pins_expected_extension_id():
    manifest_path = Path(__file__).resolve().parents[1] / "extensions" / "chromium" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).digest()[:16]
    extension_id = "".join(
        "abcdefghijklmnop"[nibble]
        for byte in digest
        for nibble in (byte >> 4, byte & 0x0F)
    )
    assert extension_id == CHROME_EXTENSION_ID


def test_engine_executable_prefers_omnipull_virtual_environment(tmp_path, monkeypatch):
    venv_bin = tmp_path / "venv" / "bin"
    system_bin = tmp_path / "system-bin"
    venv_bin.mkdir(parents=True)
    system_bin.mkdir()
    local_engine = venv_bin / "yt-dlp"
    system_engine = system_bin / "yt-dlp"
    for executable in (local_engine, system_engine):
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setattr("omnipull.core.engines.sys.executable", str(venv_bin / "python"))
    monkeypatch.setenv("PATH", str(system_bin))
    assert engine_executable("yt-dlp") == str(local_engine)


def test_external_engine_returns_the_created_download_file(tmp_path, monkeypatch):
    import omnipull.core.engines as engines

    class EmptyOutput:
        async def read(self, _size):
            return b""

    class FinishedProcess:
        stdout = EmptyOutput()
        returncode = 0

        async def wait(self):
            return 0

    async def create_process(*_args, **_kwargs):
        (tmp_path / "resolved-video.mp4").write_bytes(b"video")
        return FinishedProcess()

    monkeypatch.setattr(engines, "validate_download_url", lambda value: value)
    monkeypatch.setattr(engines, "engine_executable", lambda _name: "/usr/bin/yt-dlp")
    monkeypatch.setattr(engines.asyncio, "create_subprocess_exec", create_process)
    result = asyncio.run(
        engines.EngineRunner().download(
            "yt-dlp", "https://example.org/watch", tmp_path, filename="video"
        )
    )
    assert result.name == "resolved-video.mp4"


def test_ytdlp_manifest_download_preserves_browser_headers_and_merges(tmp_path, monkeypatch):
    import omnipull.core.engines as engines

    calls = {}

    class EmptyOutput:
        async def read(self, _size):
            return b""

    class FinishedProcess:
        stdout = EmptyOutput()
        returncode = 0

        async def wait(self):
            return 0

    async def create_process(*args, **_kwargs):
        calls["args"] = list(args)
        (tmp_path / "resolved-video.mp4").write_bytes(b"video")
        return FinishedProcess()

    monkeypatch.setattr(engines, "validate_download_url", lambda value: value)
    monkeypatch.setattr(engines, "engine_executable", lambda _name: "/usr/bin/yt-dlp")
    monkeypatch.setattr(engines.asyncio, "create_subprocess_exec", create_process)
    asyncio.run(
        engines.EngineRunner().download(
            "yt-dlp",
            "https://cdn.example.org/master.m3u8",
            tmp_path,
            filename="Page title.mp4",
            format_profile="1080p MP4",
            referer="https://example.org/watch?id=42",
            user_agent="Browser/1.0",
            is_manifest=True,
        )
    )
    args = calls["args"]
    assert args[0] == "/usr/bin/yt-dlp"
    assert args[args.index("--referer") + 1] == "https://example.org/watch?id=42"
    assert args[args.index("--user-agent") + 1] == "Browser/1.0"
    assert args[args.index("-N") + 1] == "8"
    assert args[args.index("--merge-output-format") + 1] == "mp4"
    assert "aria2c" not in args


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
    assert len(paths) == 6
    assert any("Brave-Origin" in path.parts for path in paths)
    chromium = json.loads(paths[0].read_text(encoding="utf-8"))
    firefox = json.loads(paths[-1].read_text(encoding="utf-8"))
    assert chromium["path"] == str(executable.resolve())
    assert chromium["allowed_origins"] == [
        f"chrome-extension://{CHROME_EXTENSION_ID}/"
    ]
    assert firefox["allowed_extensions"] == [FIREFOX_EXTENSION_ID]
    with pytest.raises(ValueError):
        register_browser_hosts("invalid")


def test_native_host_launches_detached_gui_when_rpc_is_unavailable(monkeypatch):
    import omnipull.core.ipc_server as ipc_server
    import omnipull.core.native_host as native_host

    launched = {}
    for module in ("engines", "queue_manager"):
        monkeypatch.setattr(f"omnipull.core.{module}.validate_download_url", lambda value: value)

    class RefusedConnection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            raise ConnectionRefusedError

        def close(self):
            pass

    monkeypatch.setattr(
        ipc_server.http.client, "HTTPConnection", RefusedConnection
    )
    monkeypatch.setattr(
        native_host,
        "launch_confirmation_gui",
        lambda payload: launched.update(payload),
    )
    result = ipc_server._show_confirmation(
        {
            "url": "https://cdn.example.org/master.m3u8",
            "title": "Sample video",
            "page_url": "https://example.org/watch?id=7",
            "referer": "https://example.org/watch?id=7",
            "user_agent": "Browser/1.0",
            "is_manifest": True,
        }
    )
    assert result == {"ok": True, "status": "launched"}
    assert launched["url"] == "https://cdn.example.org/master.m3u8"
    assert launched["page_url"] == "https://example.org/watch?id=7"
    assert launched["user_agent"] == "Browser/1.0"
    assert launched["is_manifest"] is True


def test_detached_gui_launcher_uses_payload_and_desktop_environment(tmp_path, monkeypatch):
    import omnipull.core.native_host as native_host

    home = tmp_path / "home"
    gui = home / ".local/share/omnipull/venv/bin/omnipull-gui"
    gui.parent.mkdir(parents=True)
    gui.write_text("", encoding="utf-8")
    calls = {}
    monkeypatch.setattr(native_host.Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(native_host.sys, "argv", [str(tmp_path / "omnipull-native-host")])
    monkeypatch.setattr(native_host.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        native_host.subprocess,
        "Popen",
        lambda *args, **kwargs: calls.update(args=args, kwargs=kwargs),
    )
    monkeypatch.setenv("DISPLAY", ":8")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    payload = {"url": "https://example.org/video"}
    native_host.launch_confirmation_gui(payload)
    args = calls["args"][0]
    assert args[0] == str(gui)
    assert args[1] == "--confirm-payload"
    assert json.loads(base64.b64decode(args[2])) == payload
    assert calls["kwargs"]["start_new_session"] is True
    assert calls["kwargs"]["stdin"] is native_host.subprocess.DEVNULL
    assert calls["kwargs"]["env"]["DISPLAY"] == ":8"
    assert calls["kwargs"]["env"]["WAYLAND_DISPLAY"] == "wayland-1"


def test_gui_confirmation_payload_decoding():
    from omnipull.gui.app import _decode_confirmation_payload

    encoded = base64.b64encode(
        json.dumps(
            {
                "url": "https://cdn.example.org/master.m3u8",
                "title": "Sample video",
                "is_manifest": True,
                "user_agent": "Browser/1.0",
            }
        ).encode("utf-8")
    ).decode("ascii")
    assert _decode_confirmation_payload(encoded)["is_manifest"] is True
    with pytest.raises(ValueError):
        _decode_confirmation_payload("not-base64")


def test_open_file_double_click_accepts_items_and_model_indexes(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from types import SimpleNamespace

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QTableWidget, QTableWidgetItem

    from omnipull.gui.app import OmniPullWindow

    application = QApplication.instance() or QApplication([])
    table = QTableWidget(1, 1)
    item = QTableWidgetItem("completed file")
    item.setData(Qt.ItemDataRole.UserRole, "download-id")
    table.setItem(0, 0, item)
    opened = []
    window = SimpleNamespace(
        download_table=table,
        manager=SimpleNamespace(
            list=lambda: [{"id": "download-id", "status": "completed"}]
        ),
        open_selected_file=lambda: opened.append(True),
        _select_row=lambda row: table.setCurrentCell(row, 0),
    )

    OmniPullWindow._open_file_on_double_click(window, item)
    OmniPullWindow._open_file_on_double_click(window, table.model().index(0, 0))
    assert opened == [True, True]
    application.processEvents()


def test_hls_confirmation_dialog_uses_page_filename_and_available_resolutions(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    import omnipull.gui.download_dialog as download_dialog
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance() or QApplication([])
    monkeypatch.setattr(download_dialog, "engine_executable", lambda _engine: None)
    page_url = "https://example.org/watch?id=8"
    dialog = download_dialog.DownloadConfirmDialog(
        {
            "url": "https://cdn.example.org/master.m3u8",
            "title": "Sample video - YouTube",
            "page_url": page_url,
            "referer": page_url,
            "is_manifest": True,
        },
        categories=["Video"],
        default_directory=str(tmp_path),
        engine="yt-dlp",
        segments=8,
        i18n=I18nManager("en"),
    )
    assert dialog.metadata_probe is not None
    assert dialog.metadata_probe.wait(2000)
    assert dialog.filename.text() == "Sample video.mp4"
    assert dialog.referer.text() == page_url
    assert dialog.engine.text() == "HLS Video Stream (yt-dlp + ffmpeg)"

    dialog._metadata_loaded(
        {
            "title": "Resolved title",
            "duration": 120,
            "formats": [
                {"height": 1080, "vcodec": "avc1"},
                {"height": 720, "vcodec": "avc1"},
            ],
        }
    )
    assert dialog.filename.text() == "Resolved title.mp4"
    assert dialog.format_selector.model().item(
        dialog.format_selector.findData("1080p MP4")
    ).isEnabled()
    dialog._metadata_loaded(
        {
            "title": "Resolved title",
            "formats": [{"height": 720, "vcodec": "avc1"}],
        }
    )
    assert not dialog.format_selector.model().item(
        dialog.format_selector.findData("1080p MP4")
    ).isEnabled()
    assert dialog.format_selector.model().item(
        dialog.format_selector.findData("720p MP4")
    ).isEnabled()
    dialog.reject()
    application.processEvents()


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
    for module in ("engines", "queue_manager"):
        monkeypatch.setattr(f"omnipull.core.{module}.validate_download_url", lambda url: url)
    confirmation_request = {}

    def show_confirmation(request):
        confirmation_request.update(request)
        return {"ok": True, "status": "confirmation_accepted", "action": "later"}

    monkeypatch.setattr(ipc_server, "_show_confirmation", show_confirmation)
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
            "/api/confirm",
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
                "referer": "https://example.org/watch?token=abc",
                "page_url": "https://example.org/watch?token=abc",
                "user_agent": "Browser/1.0",
                "is_manifest": True,
            }
        )
        connection.request(
            "POST",
            "/api/confirm",
            body=payload,
            headers={**headers, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["status"] == "confirmation_accepted"
        assert confirmation_request["referer"] == "https://example.org/watch?token=abc"
        assert confirmation_request["user_agent"] == "Browser/1.0"
        assert confirmation_request["is_manifest"] is True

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


def test_authenticated_wake_and_confirm_probes_dispatch_to_existing_gui(
    tmp_path, monkeypatch
):
    import omnipull.core.ipc_server as ipc_server
    from omnipull.gui.app import _wake_existing_instance

    for module in ("engines", "queue_manager"):
        monkeypatch.setattr(f"omnipull.core.{module}.validate_download_url", lambda value: value)
    focus_requests = []
    confirmation_requests = []
    manager = QueueManager(str(tmp_path / "queue.sqlite3"), AppConfig())
    server = RPCServer(
        ("127.0.0.1", 0),
        create_handler(
            manager,
            "single-instance-token",
            focus_callback=lambda: focus_requests.append(True),
            confirm_callback=confirmation_requests.append,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = AppConfig(
        rpc_host="127.0.0.1",
        rpc_port=server.server_address[1],
        rpc_token="single-instance-token",
    )
    try:
        assert _wake_existing_instance(config)
        assert focus_requests == [True]
        request = {
            "url": "https://example.org/video.mp4",
            "title": "Sample video",
            "referer": "https://example.org/watch?id=2",
        }
        assert _wake_existing_instance(config, request)
        assert len(confirmation_requests) == 1
        assert confirmation_requests[0]["url"] == request["url"]
        assert confirmation_requests[0]["referer"] == request["referer"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(("status", "existing"), [(404, True), (503, False)])
def test_wake_probe_distinguishes_old_windows_from_headless_servers(tmp_path, status, existing):
    from omnipull.gui.app import _wake_existing_instance

    manager = QueueManager(str(tmp_path / "queue.sqlite3"), AppConfig())
    handler = create_handler(manager, "legacy-token")
    if status == 404:
        handler.do_POST = lambda self: self._json(404, {"error": "not found"})
    server = RPCServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = AppConfig(
        rpc_host="127.0.0.1",
        rpc_port=server.server_address[1],
        rpc_token="legacy-token",
    )
    try:
        assert _wake_existing_instance(config) is existing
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
        user_agent="Browser/1.0",
        is_manifest=True,
        size_bytes=4096,
        resume_supported=True,
        scheduled_at=scheduled_at,
    )
    manager.set_scheduled(identifier, scheduled_at + 60)
    item = manager.list()[0]
    assert item["filename"] == "song.m4a"
    assert item["format_profile"] == "Audio Only M4A"
    assert item["referer"] == "https://example.org"
    assert item["user_agent"] == "Browser/1.0"
    assert item["is_manifest"] == 1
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
            first, last = self.headers["Range"].removeprefix("bytes=").split("-")
            start, end = int(first), int(last) if last else len(content) - 1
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
            first, last = self.headers["Range"].removeprefix("bytes=").split("-")
            start, end = int(first), int(last) if last else len(content) - 1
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
        assert (tmp_path / "resumable.bin.part.json").is_file()

        control.resume()
        resumed = downloader.download(
            url,
            tmp_path,
            control=control,
        )
        assert resumed.read_bytes() == content
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
