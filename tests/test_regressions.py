"""Regression tests for data loss and false-success bugs, using a real local server."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnipull.core import engines as engines_module
from omnipull.core import queue_manager as queue_module
from omnipull.core.config import AppConfig
from omnipull.core.engines import EngineError, safe_filename
from omnipull.core.queue_manager import QueueManager
from omnipull.core.router import URLRouter

CONTENT = os.urandom(1024 * 1024) * 6
PROJECT = Path(__file__).resolve().parents[1]


class Site:
    def __init__(self):
        self.requests = []
        self.delay = 0.0
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.respond(False)

            def do_GET(self):
                self.respond(True)

            def respond(self, with_body):
                site.requests.append((self.command, self.path, dict(self.headers)))
                if self.path == "/missing.zip" or (
                    self.path == "/referer.zip" and not self.headers.get("Referer")
                ):
                    self.send_error(404 if "missing" in self.path else 403)
                    return
                body = CONTENT
                requested = self.headers.get("Range")
                if requested:
                    first, last = requested.removeprefix("bytes=").split("-")
                    start, end = int(first), int(last) if last else len(CONTENT) - 1
                    body = CONTENT[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(CONTENT)}")
                else:
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"stable"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not with_body:
                    return
                try:
                    for offset in range(0, len(body), 65536):
                        self.wfile.write(body[offset : offset + 65536])
                        time.sleep(site.delay)
                except OSError:
                    pass

            def log_message(self, _format, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def site(monkeypatch):
    for module in (engines_module, queue_module):
        monkeypatch.setattr(module, "validate_download_url", lambda value: value)
    instance = Site()
    yield instance
    instance.server.shutdown()
    instance.server.server_close()


@pytest.fixture
def manager(tmp_path):
    config = AppConfig(
        database_path=str(tmp_path / "queue.sqlite3"),
        download_directory=str(tmp_path / "downloads"),
    )
    return QueueManager(config.database_path, config)


def item(manager, identifier):
    return next(entry for entry in manager.list() if entry["id"] == identifier)


def start_then(manager, identifier, action, minimum=1):
    """Run the queue in a thread and call action once bytes have arrived."""
    worker = threading.Thread(target=lambda: asyncio.run(manager.run_queue()))
    worker.start()
    deadline = time.monotonic() + 10
    while item(manager, identifier)["bytes_received"] < minimum:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    action()
    worker.join(timeout=20)
    assert not worker.is_alive()


@pytest.mark.parametrize("engine", ["aria2c", "wget", "builtin"])
def test_existing_file_with_the_same_name_is_never_modified(site, manager, tmp_path, engine):
    if engine != "builtin" and not shutil.which(engine):
        pytest.skip(f"{engine} is not installed")
    folder = tmp_path / "downloads" / "Documents"
    folder.mkdir(parents=True)
    existing = folder / "file.bin"
    existing.write_bytes(b"A" * 1_500_000)
    identifier = manager.enqueue(f"{site.url}/file.bin", engine=engine)
    asyncio.run(manager.run_queue())
    result = item(manager, identifier)
    assert existing.read_bytes() == b"A" * 1_500_000
    assert result["status"] == "completed"
    assert result["filename"] == "file (1).bin"
    assert result["total_bytes"] == len(CONTENT)
    assert (folder / result["filename"]).read_bytes() == CONTENT


@pytest.mark.skipif(not shutil.which("aria2c"), reason="aria2c is not installed")
def test_aria2_pause_resumes_the_same_file(site, manager, tmp_path):
    site.delay = 0.1
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="aria2c")
    start_then(manager, identifier, lambda: manager.set_status(identifier, "paused"))
    assert item(manager, identifier)["status"] == "paused"
    site.delay = 0.0
    manager.set_status(identifier, "queued")
    asyncio.run(manager.run_queue())
    files = list((tmp_path / "downloads" / "Documents").iterdir())
    assert [path.name for path in files] == ["file.bin"]
    assert files[0].read_bytes() == CONTENT


def test_page_urls_do_not_become_filenames(site, manager):
    for video in ("one", "two"):
        manager.enqueue(f"https://www.youtube.com/watch?v={video}")
    assert [entry["filename"] for entry in manager.list()] == [None, None]
    assert {entry["category"] for entry in manager.list()} == {"Video"}


def test_media_items_with_equal_names_get_distinct_names(site, manager, monkeypatch):
    names = []

    async def download(_engine, _url, directory, *, filename, **_kwargs):
        names.append(filename)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{Path(filename).stem}.mkv"
        target.write_bytes(b"video")
        return target

    monkeypatch.setattr(manager.engines, "available", lambda _name: True)
    monkeypatch.setattr(manager.engines, "download", download)
    for video in ("one", "two"):
        manager.enqueue(f"https://youtu.be/{video}", filename="Clip.mp4")
    asyncio.run(manager.run_queue())
    assert names == ["Clip.mp4", "Clip (1).mp4"]


@pytest.mark.parametrize("engine", ["auto", "yt-dlp"])
@pytest.mark.parametrize("url", ["https://youtu.be/private", "https://video.example/private"])
def test_failed_media_engine_never_saves_the_page(site, manager, monkeypatch, engine, url):
    if engine == "auto" and "example" in url:
        pytest.skip("routed to direct downloaders")
    attempted = []

    async def download(name, *_args, **_kwargs):
        attempted.append(name)
        raise EngineError("Private video")

    monkeypatch.setattr(manager.engines, "available", lambda _name: True)
    monkeypatch.setattr(manager.engines, "download", download)
    monkeypatch.setattr(
        manager.http, "download", lambda *_a, **_k: pytest.fail("page was downloaded")
    )
    identifier = manager.enqueue(url, engine=engine)
    asyncio.run(manager.run_queue())
    assert attempted == ["yt-dlp"]
    assert item(manager, identifier)["status"] == "failed"


def test_router_matches_whole_domains_only():
    for url in ("https://www.dropbox.com/a.zip", "https://www.fedex.com/a.pdf"):
        assert URLRouter().route(url).engine == "builtin"


def test_failed_item_does_not_stop_the_queue(site, manager):
    broken = manager.enqueue(f"{site.url}/missing.zip", engine="builtin", priority=5)
    healthy = manager.enqueue(f"{site.url}/good.zip", engine="builtin")
    reported = []
    results = asyncio.run(manager.run_queue(on_result=reported.append))
    assert [entry["status"] for entry in results] == ["failed", "completed"]
    assert reported == results
    assert item(manager, broken)["status"] == "failed"
    assert item(manager, healthy)["status"] == "completed"


def test_builtin_resume_keeps_partial_data(site, manager, tmp_path):
    site.delay = 0.1
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="builtin")
    start_then(manager, identifier, lambda: manager.set_status(identifier, "paused"), 1_000_000)
    paused = item(manager, identifier)
    assert paused["status"] == "paused"
    assert paused["etag"] == '"stable"'
    folder = tmp_path / "downloads" / "Documents"
    missing = json.loads((folder / "file.bin.part.json").read_text())["missing"]
    assert sum(last - first + 1 for first, last in missing) <= len(CONTENT) - 1_000_000
    site.delay = 0.0
    site.requests.clear()
    manager.set_status(identifier, "queued")
    asyncio.run(manager.run_queue())
    for _method, _path, headers in site.requests:
        start = int(headers["Range"].removeprefix("bytes=").split("-")[0])
        assert any(first <= start <= last for first, last in missing)
    assert (folder / "file.bin").read_bytes() == CONTENT
    assert [path.name for path in folder.iterdir()] == ["file.bin"]


def test_resume_discards_parts_when_segment_count_changes(site, manager, tmp_path):
    site.delay = 0.1
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="builtin")
    start_then(manager, identifier, lambda: manager.set_status(identifier, "paused"))
    site.delay = 0.0
    manager.http.segments = 5
    manager.set_status(identifier, "queued")
    asyncio.run(manager.run_queue())
    assert (tmp_path / "downloads/Documents/file.bin").read_bytes() == CONTENT


def test_interrupted_run_leaves_item_queued(site, manager):
    site.delay = 0.1
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="builtin")

    async def interrupt():
        task = asyncio.create_task(manager.run_queue())
        while not item(manager, identifier)["bytes_received"]:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(interrupt())
    assert item(manager, identifier)["status"] == "queued"


@pytest.mark.parametrize("engine", ["aria2c", "wget", "builtin"])
def test_referer_and_user_agent_reach_every_direct_engine(site, manager, engine):
    if engine != "builtin" and not shutil.which(engine):
        pytest.skip(f"{engine} is not installed")
    identifier = manager.enqueue(
        f"{site.url}/referer.zip", engine=engine,
        referer="https://example.org/page", user_agent="Browser/1.0",
    )
    asyncio.run(manager.run_queue())
    assert item(manager, identifier)["status"] == "completed"
    assert all(headers["User-Agent"] == "Browser/1.0" for _m, _p, headers in site.requests)


def test_speed_limit_is_respected(site, manager):
    manager.config.speed_limit_bytes = 1_500_000
    manager.enqueue(f"{site.url}/file.bin", engine="builtin")
    started = time.monotonic()
    asyncio.run(manager.run_queue())
    assert time.monotonic() - started > 3.5


def test_arabic_names_are_decoded_and_fit_the_filesystem(site, manager):
    manager.enqueue("https://example.org/%D9%85%D9%84%D9%81.zip")
    assert manager.list()[0]["filename"] == "ملف.zip"
    long_name = safe_filename("ملف" * 100 + ".zip")
    assert long_name.endswith(".zip")
    assert len(long_name.encode("utf-8")) <= 220


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("browser", ["chromium", "firefox"])
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"ok": True, "status": "confirmation_opened"}, ["pause", "cancel"]),
        ({"ok": False, "error": "offline"}, ["pause", "resume"]),
    ],
)
def test_intercepted_download_runs_in_one_place_only(tmp_path, browser, reply, expected):
    harness = tmp_path / "harness.js"
    harness.write_text(
        """
const fs = require("fs"), vm = require("vm");
const [source, reply] = [process.argv[2], JSON.parse(process.argv[3])];
const calls = [], none = { addListener() {} };
let created;
const record = (name) => async () => { calls.push(name); };
const api = {
  storage: { onChanged: none,
    local: { get: async () => ({ interceptDownloads: true }), set: async () => {} } },
  runtime: { id: "x", onInstalled: none, onMessage: none,
    sendNativeMessage: (_h, _m, done) => done ? done(reply) : Promise.resolve(reply) },
  contextMenus: { onClicked: none }, tabs: { onRemoved: none },
  webRequest: { onHeadersReceived: none, onCompleted: none },
  downloads: { onCreated: { addListener(f) { created = f; } }, onChanged: none,
    erase: async () => {},
    pause: record("pause"), resume: record("resume"), cancel: record("cancel") }
};
const context = { chrome: api, URL, AbortController, setTimeout, clearTimeout, console,
  fetch: async () => ({ ok: reply.ok, json: async () => reply }) };
vm.runInNewContext(fs.readFileSync(source, "utf8"), context);
created({ id: 1, url: "https://example.org/a.zip", filename: "" })
  .then(() => console.log(JSON.stringify(calls)));
""",
        encoding="utf-8",
    )
    source = PROJECT / "extensions" / browser / "background.js"
    output = subprocess.run(
        ["node", str(harness), str(source), json.dumps(reply)],
        capture_output=True, text=True, check=True, timeout=20,
    )
    assert json.loads(output.stdout) == expected


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize(
    ("ok", "expected"),
    [(True, ["ui:false", "cancel", "erase"]), (False, ["ui:false", "suggest", "ui:true"])],
)
def test_chromium_shows_no_download_window_for_handed_off_files(tmp_path, ok, expected):
    harness = tmp_path / "ui.js"
    harness.write_text(
        """
const fs = require("fs"), vm = require("vm");
const ok = process.argv[3] === "true", calls = [], none = { addListener() {} }, kept = {};
let determining;
const reply = ok ? { ok, status: "confirmation_opened" } : { ok, error: "closed" };
const api = {
  storage: { onChanged: none, local: { get: async () => ({ interceptDownloads: true }) },
    session: { get: async () => ({ ...kept }), set: async (value) => Object.assign(kept, value) } },
  runtime: { id: "x", onInstalled: none, onMessage: none, sendNativeMessage: (_h, _m, done) => done(reply) },
  contextMenus: { onClicked: none }, tabs: { onRemoved: none },
  webRequest: { onHeadersReceived: none, onCompleted: none },
  downloads: { onChanged: none, onDeterminingFilename: { addListener(f) { determining = f; } },
    cancel: async () => { calls.push("cancel"); }, erase: async () => { calls.push("erase"); },
    setUiOptions: async ({ enabled }) => { calls.push(`ui:${enabled}`); } }
};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { chrome: api, URL, AbortController,
  setTimeout, clearTimeout, console, fetch: async () => ({ ok, json: async () => reply }) });
setTimeout(() => {
  const waits = determining({ id: 1, url: "https://example.org/a.zip", filename: "a.zip" },
    () => calls.push("suggest"));
  if (waits !== true) calls.push("browser did not wait");
}, 20);
setTimeout(() => console.log(JSON.stringify(calls)), 120);
""",
        encoding="utf-8",
    )
    output = subprocess.run(
        ["node", str(harness), str(PROJECT / "extensions/chromium/background.js"), str(ok).lower()],
        capture_output=True, text=True, check=True, timeout=20,
    )
    assert sorted(json.loads(output.stdout)) == sorted(expected)


def test_start_now_leaves_later_items_waiting(site, manager):
    later = manager.enqueue(f"{site.url}/later.zip", engine="builtin", priority=9)
    now = manager.enqueue(f"{site.url}/now.zip", engine="builtin")
    manager.request_start(now)
    asyncio.run(manager.run_queue(requested_only=True))
    assert item(manager, now)["status"] == "completed"
    assert item(manager, later)["status"] == "queued"
    manager.request_start()
    asyncio.run(manager.run_queue(requested_only=True))
    assert item(manager, later)["status"] == "completed"


def test_pause_from_another_process_stops_the_transfer(site, manager):
    site.delay = 0.3
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="builtin")
    other = QueueManager(manager.database, manager.config)
    start_then(manager, identifier, lambda: other.set_status(identifier, "paused"))
    assert item(manager, identifier)["status"] == "paused"


def test_recovery_ignores_items_of_a_live_process(manager, site):
    identifier = manager.enqueue(f"{site.url}/file.bin")
    with manager._connect() as db:
        db.execute("UPDATE downloads SET status='downloading',owner_pid=?", (os.getppid(),))
    assert manager.recover_interrupted() == 0
    with manager._connect() as db:
        db.execute("UPDATE downloads SET owner_pid=0")
    assert manager.recover_interrupted() == 1
    assert item(manager, identifier)["status"] == "queued"


def test_import_skips_invalid_lines(manager, site, monkeypatch):
    def validate(value):
        if "bad" in value:
            raise ValueError("not a URL")
        return value

    monkeypatch.setattr(queue_module, "validate_download_url", validate)
    rejected = []
    added = manager.import_urls(
        ["https://a.example/1.zip", "bad", "# note", "https://a.example/2.zip"], rejected=rejected
    )
    assert len(added) == 2
    assert rejected == [("bad", "not a URL")]


def test_removing_an_unfinished_download_keeps_unrelated_files(site, manager, tmp_path):
    site.delay = 0.1
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="builtin")
    start_then(manager, identifier, lambda: manager.set_status(identifier, "paused"))
    folder = tmp_path / "downloads" / "Documents"
    (folder / "mine.bin").write_bytes(b"keep")
    manager.remove(identifier)
    assert [path.name for path in folder.iterdir()] == ["mine.bin"]


def test_timer_triggers_the_installed_service(tmp_path, monkeypatch):
    from omnipull.cli import main as cli
    from omnipull.core.i18n import I18nManager

    monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "run", lambda *_a, **_k: None)
    cli._install_timer(I18nManager())
    units = tmp_path / ".config/systemd/user"
    service = next(units.glob("*.service"))
    assert f"Unit={service.name}" in (units / "omnipull-queue.timer").read_text()


def test_extension_scripts_are_identical_for_both_browsers():
    for name in ("background.js", "content.js", "popup.js", "popup.html", "popup.css"):
        chromium, firefox = (
            (PROJECT / "extensions" / browser / name).read_bytes()
            for browser in ("chromium", "firefox")
        )
        assert chromium == firefox, name


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_extension_picks_the_clicked_player(tmp_path):
    harness = tmp_path / "pick.js"
    harness.write_text(
        """
const fs = require("fs"), vm = require("vm");
const none = { addListener() {} };
let listener;
const now = Date.now(), page = "https://site.example/page";
const media = (name, frameId, firstFoundAt) => ({ url: `https://cdn.example/${name}.m3u8`,
  tabId: 7, frameId, firstFoundAt, foundAt: now, is_manifest: true, pageUrl: page });
const detectedMedia = [media("ad", 0, now - 90000), media("first", 0, now - 60000),
  media("second", 0, now - 20000), media("framed", 4, now - 1000)];
const api = { storage: { onChanged: none, local: { get: async () => ({}), set: async () => {}, remove() {} },
    session: { get: async () => ({ detectedMedia }), set: async () => {} } },
  runtime: { id: "x", onInstalled: none, onMessage: { addListener(f) { listener = f; } } },
  contextMenus: { onClicked: none }, tabs: { onRemoved: none },
  webRequest: { onHeadersReceived: none, onCompleted: none }, downloads: { onCreated: none, onChanged: none } };
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"),
  { chrome: api, URL, console, setTimeout, clearTimeout, AbortController });
const ask = (frameId, loadStartedAt) => new Promise((resolve) => {
  const kept = listener({ action: "GET_TAB_STREAMS", loadStartedAt },
    { frameId, tab: { id: 7, url: page, title: "t" } }, resolve);
  if (kept !== true) resolve({ error: "channel closed" });
});
(async () => console.log(JSON.stringify([
  await ask(0, now - 61000), await ask(0, now - 21000), await ask(4, 0)
].map((reply) => reply.streams[0].url.split("/").pop()))))();
""",
        encoding="utf-8",
    )
    output = subprocess.run(
        ["node", str(harness), str(PROJECT / "extensions/chromium/background.js")],
        capture_output=True, text=True, check=True, timeout=20,
    )
    assert json.loads(output.stdout) == ["first.m3u8", "second.m3u8", "framed.m3u8"]


class SpeedSite:
    """Serve CONTENT with a per-connection rate, a connection limit and custom headers."""

    def __init__(self, *, rate=0, limit=99, content=CONTENT, headers=(), slow_from=None):
        self.active = self.peak = self.refused = self.served = 0
        lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with lock:
                    if site.active >= limit:
                        site.refused += 1
                        self.send_error(503)
                        return
                    site.active += 1
                    site.peak = max(site.peak, site.active)
                try:
                    first, last = self.headers.get("Range", "bytes=0-")[6:].split("-")
                    start, end = int(first), int(last) if last else len(content) - 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(content)}")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.send_header("ETag", '"v1"')
                    for name, value in headers:
                        self.send_header(name, value)
                    self.end_headers()
                    speed = rate
                    if slow_from is not None and start >= slow_from:
                        speed = 50_000
                    for offset in range(start, end + 1, 16384):
                        block = content[offset:min(offset + 16384, end + 1)]
                        self.wfile.write(block)
                        site.served += len(block)
                        if speed:
                            time.sleep(len(block) / speed)
                except OSError:
                    pass
                finally:
                    with lock:
                        site.active -= 1

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/file.bin"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def local_urls(monkeypatch):
    for module in (engines_module, queue_module):
        monkeypatch.setattr(module, "validate_download_url", lambda value: value)


def test_connections_grow_only_while_they_help(local_urls, tmp_path):
    chosen = []
    with SpeedSite(rate=400_000) as limited_per_connection:
        started = time.monotonic()
        result = engines_module.ChunkedHTTPDownloader(segments=8).download(
            limited_per_connection.url, tmp_path, connections_callback=chosen.append
        )
        elapsed = time.monotonic() - started
    assert result.read_bytes() == CONTENT
    assert limited_per_connection.peak >= 4
    assert elapsed < len(CONTENT) / 400_000 * 0.6
    assert chosen[0] >= 4


def test_refused_connections_lower_the_count_without_failing(local_urls, tmp_path):
    with SpeedSite(rate=700_000, limit=2) as site:
        result = engines_module.ChunkedHTTPDownloader(segments=16).download(
            site.url, tmp_path, start_connections=6
        )
    assert result.read_bytes() == CONTENT
    assert site.refused and site.peak == 2


def test_mirrors_share_the_work_and_bad_mirrors_are_dropped(local_urls, tmp_path):
    with SpeedSite(rate=600_000) as first, SpeedSite(rate=600_000) as second, \
            SpeedSite(content=CONTENT[:-7]) as wrong:
        result = engines_module.ChunkedHTTPDownloader(segments=6).download(
            first.url, tmp_path, mirrors=[wrong.url, second.url]
        )
    assert result.read_bytes() == CONTENT
    assert second.served > 500_000


def test_idle_connection_takes_over_a_slow_tail(local_urls, tmp_path):
    content = CONTENT[:3 * 1024 * 1024]
    with SpeedSite(rate=2_000_000, content=content, slow_from=len(content) // 2) as site:
        started = time.monotonic()
        result = engines_module.ChunkedHTTPDownloader(segments=8).download(site.url, tmp_path)
        elapsed = time.monotonic() - started
    assert result.read_bytes() == content
    # A fixed half on one 50 kB/s connection would need about 31 seconds.
    assert elapsed < 20


def test_server_file_name_replaces_only_automatic_names(local_urls, manager):
    header = ("Content-Disposition", "attachment; filename*=UTF-8''%D8%AA%D9%82%D8%B1%D9%8A%D8%B1.pdf")
    with SpeedSite(headers=[header]) as site:
        automatic = manager.enqueue(site.url)
        chosen = manager.enqueue(site.url, filename="mine.pdf")
        asyncio.run(manager.run_queue())
    assert item(manager, automatic)["filename"] == "تقرير.pdf"
    assert item(manager, chosen)["filename"] == "mine.pdf"


def test_queue_runs_several_items_at_once(local_urls, manager):
    with SpeedSite(rate=3_000_000) as site:
        manager.config.max_concurrent = 3
        manager.http.segments = 1
        identifiers = [manager.enqueue(site.url, filename=f"{index}.zip") for index in range(4)]
        running = []
        asyncio.run(manager.run_queue(
            progress=lambda *_state: running.append(len(manager.list(status="downloading")))
        ))
    # Counted in the queue: the server closes a connection after the client is done.
    assert max(running) == 3
    assert {item(manager, entry)["status"] for entry in identifiers} == {"completed"}


def test_remote_dns_proxy_never_resolves_locally(tmp_path, monkeypatch):
    def leak(*_args, **_options):
        raise AssertionError("local DNS lookup")

    monkeypatch.setattr("omnipull.core.config.socket.getaddrinfo", leak)
    config = AppConfig(
        database_path=str(tmp_path / "q.sqlite3"), proxy_enabled=True,
        proxy_type="socks5h", proxy_port=9050,
    )
    manager = QueueManager(config.database_path, config)
    manager.enqueue("https://hidden.example/file.zip")
    magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Some.iso"
    with pytest.raises(ValueError, match="expose"):
        manager.enqueue(magnet)
    config.proxy_enabled = False
    added = item(manager, manager.enqueue(magnet))
    assert (added["engine"], added["title"]) == ("aria2c", "Some.iso")


def test_sponsorblock_is_opt_in():
    assert AppConfig().sponsorblock is False


def test_ytdlp_progress_keeps_rising_across_streams():
    reports = []
    parser = engines_module.YtDlpProgress(lambda *state: reports.append(state))
    parser.feed(b"[youtube] x\n@omnipull 50 100 NA 10.5\n@omni")
    parser.feed(b"pull 100 100 NA 10\n@omnipull 10 NA 40.7 NA\n@omnipull 40 40 NA 5\n")
    assert reports == [(50, 100, 10.0), (100, 100, 10.0), (110, 140, 0.0), (140, 140, 5.0)]


def test_torrent_pieces_map_to_cells():
    cells = {}
    engines_module._report_aria2_chunks(
        {"numPieces": "4", "bitfield": "c0", "totalLength": "1600"},
        lambda index, status, received, total, *_rest: cells.update({index: (status, received, total)}),
    )
    assert [cells[index][0] for index in range(16)] == ["completed"] * 8 + ["pending"] * 8
    assert sum(size for _status, _received, size in cells.values()) == 1600


def test_removing_media_discards_every_stream_part(local_urls, manager, tmp_path):
    identifier = manager.enqueue("https://youtu.be/example", filename="clip.mkv")
    folder = tmp_path / "downloads" / "Video"

    async def interrupted(_engine, _url, _directory, *, workdir, **_options):
        workdir.mkdir(parents=True)
        (workdir / "clip.f401.mp4.part-Frag2.part").write_bytes(b"partial")
        raise engines_module.DownloadPaused("paused")

    manager.engines.available = lambda _engine: True
    manager.engines.download = interrupted
    asyncio.run(manager.run_queue())
    work = manager._work_directory(item(manager, identifier))
    assert any(work.iterdir()), "a pause must keep the data for resuming"
    for name in ("clip.f401.mp4.part", "clip.mp4.ytdl", "clip.f251.webm"):
        (folder / name).write_bytes(b"left by an older version")
    unrelated = ["clip.txt", "clip 2.mkv", "other.f401.mp4.part"]
    for name in unrelated:
        (folder / name).write_bytes(b"keep")
    manager.remove(identifier)
    assert sorted(path.name for path in folder.iterdir()) == sorted(unrelated)


def test_removing_a_finished_item_keeps_its_file(site, manager):
    identifier = manager.enqueue(f"{site.url}/file.bin", engine="builtin")
    asyncio.run(manager.run_queue())
    finished = item(manager, identifier)
    manager.remove(identifier)
    assert (Path(finished["destination"]) / finished["filename"]).read_bytes() == CONTENT
