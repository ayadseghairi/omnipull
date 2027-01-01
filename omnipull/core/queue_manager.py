"""SQLite-backed queue with pausable transfers and resumable engine state."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

from .config import (
    AppConfig, category_for, is_magnet, resolves_remotely, validate_download_url,
)
from .engines import (
    ChunkedHTTPDownloader, DownloadControl, DownloadPaused,
    EngineError, EngineRunner, RejectedResponse, WebPageResponse, aria2_control_file,
    check_url, filename_from_url, media_stem, safe_filename, validate_request_headers,
)
from .router import URLRouter
from .segments import INITIAL_CONNECTIONS

ProgressCallback = Callable[[str, int, int, float], None]
QueueChunkCallback = Callable[[str, int, str, int, int, float, bool], None]


# Engines that resolve a page. Their failure must not trigger a raw page download.
PAGE_ENGINES = {"yt-dlp", "spotdl", "gallery-dl", "streamlink", "ffmpeg"}
PAGE_ENGINE_CATEGORIES = {"yt-dlp": "Video", "spotdl": "Music", "gallery-dl": "Images"}


class DownloadFailed(EngineError):
    """One queue item failed; its state is persisted and the queue may continue."""

    def __init__(self, task: dict[str, Any], message: str) -> None:
        super().__init__(message)
        self.task = task


class QueueManager:
    TRANSFER_COLUMNS = {
        "format_profile": "TEXT NOT NULL DEFAULT ''",
        "referer": "TEXT NOT NULL DEFAULT ''",
        "user_agent": "TEXT NOT NULL DEFAULT ''",
        "is_manifest": "INTEGER NOT NULL DEFAULT 0",
        "size_bytes": "INTEGER NOT NULL DEFAULT 0",
        "total_bytes": "INTEGER NOT NULL DEFAULT 0",
        "bytes_received": "INTEGER NOT NULL DEFAULT 0",
        "speed_bytes": "INTEGER NOT NULL DEFAULT 0",
        "segment_count": "INTEGER NOT NULL DEFAULT 16",
        "resume_supported": "INTEGER NOT NULL DEFAULT 0",
        "etag": "TEXT",
        "accept_ranges": "INTEGER NOT NULL DEFAULT 0",
        "chunk_map": "TEXT NOT NULL DEFAULT '[]'",
        "scheduled_at": "REAL",
        "headers_required": "INTEGER NOT NULL DEFAULT 0",
        "filename_reserved": "INTEGER NOT NULL DEFAULT 0",
        "start_requested": "INTEGER NOT NULL DEFAULT 0",
        "owner_pid": "INTEGER NOT NULL DEFAULT 0",
        "filename_auto": "INTEGER NOT NULL DEFAULT 0",
        "mirrors": "TEXT NOT NULL DEFAULT '[]'",
    }

    def __init__(self, database: str | Path, config: AppConfig | None = None) -> None:
        self.database = str(database)
        self.config = config or AppConfig()
        Path(self.database).parent.mkdir(parents=True, exist_ok=True)
        self._controls: dict[str, DownloadControl] = {}
        self._control_lock = threading.RLock()
        self._request_headers: dict[str, dict[str, str]] = {}
        self._headers_lock = threading.RLock()
        self._initialize()
        self.router = URLRouter()
        self.engines = EngineRunner()
        self.http = ChunkedHTTPDownloader(segments=self.config.max_segments)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS downloads (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL, title TEXT NOT NULL,
                    filename TEXT, category TEXT NOT NULL, destination TEXT NOT NULL,
                    engine TEXT NOT NULL, status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
                    retries INTEGER NOT NULL DEFAULT 0, error TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                )"""
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(downloads)")}
            for name, declaration in self.TRANSFER_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE downloads ADD COLUMN {name} {declaration}")
                    if name == "filename_reserved":
                        # Transfers started by older versions own their partial files.
                        db.execute(
                            "UPDATE downloads SET filename_reserved=1 WHERE bytes_received>0"
                        )
            db.execute(
                """CREATE TABLE IF NOT EXISTS seen_urls (
                    url_hash TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('accepted','dismissed','completed')),
                    updated_at REAL NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS host_connections (
                    host TEXT PRIMARY KEY, connections INTEGER NOT NULL, updated_at REAL NOT NULL
                )"""
            )
            db.execute("PRAGMA user_version = 8")

    @staticmethod
    def _url_hash(url: str) -> str:
        return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()

    def has_seen_url(self, url: str) -> bool:
        url_hash = self._url_hash(url)
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM seen_urls WHERE url_hash=?", (url_hash,)
            ).fetchone() is not None

    def mark_url_seen(self, url: str, action: str) -> None:
        if action not in {"accepted", "dismissed", "completed"}:
            raise ValueError("Seen URL action must be accepted, dismissed, or completed")
        normalized_url = url.strip()
        if not normalized_url:
            raise ValueError("Seen URL cannot be empty")
        with self._connect() as db:
            db.execute(
                """INSERT INTO seen_urls (url_hash,url,action,updated_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(url_hash) DO UPDATE SET
                   url=excluded.url,action=excluded.action,updated_at=excluded.updated_at""",
                (self._url_hash(normalized_url), normalized_url, action, time.time()),
            )

    def seen_url_action(self, url: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT action FROM seen_urls WHERE url_hash=?", (self._url_hash(url),)
            ).fetchone()
        return str(row["action"]) if row else None

    def check_url(self, url: str) -> str:
        """Validate a URL or magnet link, honoring proxies that resolve DNS remotely."""
        proxy = self.config.get_proxy_url()
        if is_magnet(url):
            return check_url(url, proxy)
        if resolves_remotely(proxy):
            return validate_download_url(url, resolve_dns=False)
        return validate_download_url(url)

    def _remembered_connections(self, url: str) -> int:
        with self._connect() as db:
            row = db.execute(
                "SELECT connections FROM host_connections WHERE host=?", (urlsplit(url).netloc,)
            ).fetchone()
        return row["connections"] if row else INITIAL_CONNECTIONS

    def _remember_connections(self, url: str, connections: int) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO host_connections (host,connections,updated_at) VALUES (?,?,?)
                   ON CONFLICT(host) DO UPDATE SET
                   connections=excluded.connections,updated_at=excluded.updated_at""",
                (urlsplit(url).netloc, connections, time.time()),
            )

    def enqueue(
        self,
        url: str,
        *,
        title: str = "",
        filename: str | None = None,
        category: str | None = None,
        destination: str | None = None,
        engine: str = "auto",
        priority: int = 0,
        format_profile: str = "",
        referer: str = "",
        user_agent: str = "",
        is_manifest: bool = False,
        size_bytes: int = 0,
        resume_supported: bool = False,
        scheduled_at: float | None = None,
        request_headers: dict[str, str] | None = None,
        filename_auto: bool = False,
        mirrors: list[str] | None = None,
    ) -> str:
        url = self.check_url(url)
        mirrors = [self.check_url(mirror) for mirror in mirrors or [] if mirror.strip()]
        safe_headers = validate_request_headers(request_headers)
        route = self.router.route(url, engine=engine, is_manifest=is_manifest)
        file_name: str | None
        if filename or title.strip():
            file_name = safe_filename(filename or title)
        elif is_magnet(url):
            name = dict(parse_qsl(urlsplit(url).query)).get("dn", "")
            file_name = safe_filename(name or "torrent")
            category = category or ("Torrents" if "Torrents" in self.config.categories else None)
        elif route.engine in PAGE_ENGINE_CATEGORIES and not (
            is_manifest or route.reason == "HLS or DASH manifest"
        ):
            # Page paths such as /watch are not names; let the engine use the title.
            file_name = None
        else:
            file_name = filename_from_url(url)
            filename_auto = True
        display_title = title.strip() or file_name or url
        guessed_category = category or (
            category_for(file_name, self.config.categories)
            if file_name
            else PAGE_ENGINE_CATEGORIES[route.engine]
        )
        if guessed_category not in self.config.categories:
            raise ValueError(f"Unknown category: {guessed_category}")
        if size_bytes < 0:
            raise ValueError("size_bytes cannot be negative")
        if scheduled_at is not None and scheduled_at <= time.time():
            raise ValueError("Scheduled start must be in the future")
        identifier = str(uuid.uuid4())
        timestamp = time.time()
        proxy_url = self.config.get_proxy_url()
        if (
            engine == "auto"
            and proxy_url
            and urlsplit(proxy_url).scheme.lower() == "socks5h"
            and route.engine == "aria2c"
        ):
            route = self.router.route(url, engine="builtin")
        segment_count = max(1, min(32, self.config.max_segments))
        initial_map = [
            {"status": "pending", "received": 0, "total": 0, "speed": 0.0, "verified": False}
            for _ in range(max(16, segment_count))
        ]
        with self._connect() as db:
            db.execute(
                """INSERT INTO downloads (
                    id,url,title,filename,category,destination,engine,status,priority,
                    created_at,updated_at,format_profile,referer,user_agent,is_manifest,size_bytes,total_bytes,
                    segment_count,resume_supported,chunk_map,scheduled_at,headers_required,
                    filename_auto,mirrors
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    identifier, url, display_title, file_name, guessed_category,
                    destination or str(Path(self.config.download_directory) / guessed_category),
                    route.engine, "queued", priority, timestamp, timestamp,
                    format_profile, referer, user_agent[:1024], int(is_manifest), size_bytes, size_bytes, segment_count,
                    int(resume_supported), json.dumps(initial_map), scheduled_at,
                    int(bool(safe_headers)), int(filename_auto), json.dumps(mirrors),
                ),
            )
        if safe_headers:
            with self._headers_lock:
                self._request_headers[identifier] = safe_headers
        return identifier

    def import_urls(
        self, urls: list[str], *, rejected: list[tuple[str, str]] | None = None, **options: Any
    ) -> list[str]:
        """Queue every valid URL; invalid lines are collected instead of aborting."""
        identifiers = []
        for line in urls:
            url = line.strip()
            if not url or url.startswith("#"):
                continue
            try:
                identifiers.append(self.enqueue(url, **options))
            except ValueError as exc:
                if rejected is None:
                    raise
                rejected.append((url, str(exc)))
        return identifiers

    def request_start(self, identifier: str | None = None) -> None:
        """Mark one item, or every waiting item, to be started by the desktop app."""
        with self._connect() as db:
            if identifier is None:
                db.execute(
                    """UPDATE downloads SET start_requested=1
                       WHERE status='queued' AND scheduled_at IS NULL"""
                )
            else:
                db.execute(
                    """UPDATE downloads SET start_requested=1,scheduled_at=NULL
                       WHERE status='queued' AND id=?""",
                    (identifier,),
                )

    def has_requested(self) -> bool:
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM downloads WHERE status='queued' AND start_requested=1 LIMIT 1"
            ).fetchone() is not None

    def redownload(self, identifier: str) -> None:
        """Queue a completed item again, for example when its file was moved."""
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE downloads SET status='queued',filename_reserved=0,bytes_received=0,
                   speed_bytes=0,error=NULL,etag=NULL,chunk_map='[]',updated_at=?
                   WHERE id=? AND status='completed'""",
                (time.time(), identifier),
            )
            if not cursor.rowcount:
                raise KeyError(f"No completed download with id {identifier}")

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as db:
            if status:
                rows = db.execute(
                    "SELECT * FROM downloads WHERE status=? ORDER BY priority DESC,created_at", (status,)
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM downloads ORDER BY priority DESC,created_at").fetchall()
        return [dict(row) for row in rows]

    def recover_interrupted(self) -> int:
        """Requeue items whose process is gone, leaving other live processes alone."""
        with self._connect() as db:
            stale = [
                (time.time(), row["id"])
                for row in db.execute(
                    "SELECT id,owner_pid FROM downloads WHERE status='downloading'"
                )
                if not _other_process_alive(row["owner_pid"])
            ]
            db.executemany(
                """UPDATE downloads SET status='queued',speed_bytes=0,start_requested=0,
                   updated_at=? WHERE id=?""",
                stale,
            )
            return len(stale)

    def _control(self, identifier: str) -> DownloadControl:
        with self._control_lock:
            return self._controls.setdefault(identifier, DownloadControl())

    def set_status(self, identifier: str, status: str) -> None:
        if status not in {"queued", "paused"}:
            raise ValueError("Queue status must be queued or paused")
        control = self._control(identifier)
        if status == "paused":
            control.pause()
            allowed = "'queued','downloading','paused'"
        else:
            control.resume()
            allowed = "'queued','paused'"
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE downloads SET status=?,updated_at=?,"
                f"start_requested=0 WHERE id=? AND status IN ({allowed})",
                (status, time.time(), identifier),
            )
            if not cursor.rowcount:
                raise KeyError(f"Download {identifier} is missing or cannot transition to {status}")

    def set_scheduled(self, identifier: str, timestamp: float | None) -> None:
        if timestamp is not None and timestamp <= time.time():
            raise ValueError("Scheduled start must be in the future")
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE downloads SET scheduled_at=?,
                   status=CASE WHEN status='paused' AND ? IS NOT NULL THEN 'queued' ELSE status END,
                   updated_at=?
                   WHERE id=? AND status IN ('queued','paused')""",
                (timestamp, timestamp, time.time(), identifier),
            )
            if not cursor.rowcount:
                raise KeyError(f"Download {identifier} is missing or currently downloading")
        if timestamp is not None:
            self._control(identifier).resume()

    def reorder(self, identifier: str, priority: int) -> None:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE downloads SET priority=?,updated_at=? WHERE id=?",
                (priority, time.time(), identifier),
            )
            if not cursor.rowcount:
                raise KeyError(f"No queued download with id {identifier}")

    def retry(self, identifier: str) -> None:
        self._control(identifier).resume()
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE downloads SET status='queued',error=NULL,updated_at=? WHERE id=? AND status='failed'",
                (time.time(), identifier),
            )
            if not cursor.rowcount:
                raise KeyError(f"No failed download with id {identifier}")

    def update_completed_filename(self, identifier: str, filename: str) -> None:
        normalized = safe_filename(filename)
        if normalized != filename:
            raise ValueError("Completed filename must be a plain file name")
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE downloads SET filename=?,updated_at=?
                   WHERE id=? AND status='completed'""",
                (normalized, time.time(), identifier),
            )
            if not cursor.rowcount:
                raise KeyError(f"No completed download with id {identifier}")

    def remove(self, identifier: str) -> None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM downloads WHERE id=?", (identifier,)).fetchone()
            cursor = db.execute(
                "DELETE FROM downloads WHERE id=? AND status!='downloading'", (identifier,)
            )
            if not cursor.rowcount:
                raise KeyError(f"Download {identifier} is missing or currently downloading")
        with self._control_lock:
            self._controls.pop(identifier, None)
        with self._headers_lock:
            self._request_headers.pop(identifier, None)
        if row:
            self._discard_partial_data(dict(row))

    @staticmethod
    def _work_directory(task: dict[str, Any]) -> Path:
        return Path(task["destination"]) / f".omnipull-{task['id']}"

    def _discard_partial_data(self, task: dict[str, Any]) -> None:
        """Delete everything an unfinished item left on disk."""
        shutil.rmtree(self._work_directory(task), ignore_errors=True)
        if task["status"] == "completed" or not task["filename_reserved"] or not task["filename"]:
            return
        target = Path(task["destination"]) / task["filename"]
        _remove_partial_files(target)
        if task["engine"] == "yt-dlp":
            _remove_media_leftovers(target)

    def _persist_transfer_state(self, identifier: str, state: dict) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE downloads SET
                   total_bytes=?,size_bytes=?,bytes_received=?,speed_bytes=?,
                   segment_count=?,resume_supported=?,etag=?,accept_ranges=?,chunk_map=?,updated_at=?
                   WHERE id=?""",
                (
                    int(state.get("total_bytes", 0)),
                    int(state.get("total_bytes", 0)),
                    int(state.get("bytes_received", 0)),
                    int(state.get("speed_bytes", 0)),
                    int(state.get("segment_count", 1)),
                    int(bool(state.get("resume_supported"))),
                    state.get("etag") or None,
                    int(bool(state.get("accept_ranges"))),
                    json.dumps(state.get("chunk_map", []), separators=(",", ":")),
                    time.time(),
                    identifier,
                ),
            )

    @staticmethod
    def _reserve_filename(db: sqlite3.Connection, task: dict[str, Any]) -> str | None:
        """Claim a name that no existing file or other unfinished item uses."""
        filename = task.get("filename")
        if not filename or task.get("filename_reserved"):
            return filename
        directory = Path(task["destination"])
        used = {path.name for path in directory.iterdir()} if directory.is_dir() else set()
        used.update(
            row["filename"]
            for row in db.execute(
                """SELECT filename FROM downloads
                   WHERE destination=? AND id!=? AND filename_reserved=1
                     AND status!='completed' AND filename IS NOT NULL""",
                (task["destination"], task["id"]),
            )
        )
        by_stem = task["engine"] in {"yt-dlp", "ffmpeg"}
        if by_stem:
            stem = media_stem(filename)
            suffix = filename[len(stem):]
        else:
            stem, suffix = Path(filename).stem, Path(filename).suffix

        def free(candidate: str) -> bool:
            # Media engines choose the extension, so the whole stem must be unused.
            key = media_stem(candidate) if by_stem else candidate
            return not any(name == key or name.startswith(f"{key}.") for name in used)

        candidate, index = filename, 1
        while not free(candidate):
            candidate = f"{stem} ({index}){suffix}"
            index += 1
        return candidate

    async def run_next(
        self,
        progress: ProgressCallback | None = None,
        chunk_progress: QueueChunkCallback | None = None,
        *,
        scheduled_only: bool = False,
        requested_only: bool = False,
    ) -> dict[str, Any] | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT * FROM downloads
                   WHERE status='queued'
                     AND ((scheduled_at IS NULL AND ?=0 AND (?=0 OR start_requested=1))
                          OR scheduled_at<=?)
                   ORDER BY priority DESC,created_at LIMIT 1""",
                (int(scheduled_only), int(requested_only), time.time()),
            ).fetchone()
            if row is None:
                return None
            task = dict(row)
            task["filename"] = self._reserve_filename(db, task)
            db.execute(
                """UPDATE downloads SET status='downloading',filename=?,
                   filename_reserved=1,owner_pid=?,updated_at=? WHERE id=?""",
                (task["filename"], os.getpid(), time.time(), task["id"]),
            )

        identifier = task["id"]
        control = self._control(identifier)
        state_lock = threading.Lock()
        last_saved = [0.0]
        last_statuses = [None]
        # Validators learned during this run; losing them would discard partial data.
        validators = {
            key: task.get(key) for key in ("etag", "accept_ranges", "resume_supported")
        }

        def persist_http_state(state: dict) -> None:
            validators.update({key: state.get(key) for key in validators})
            persist_state(state)

        def persist_state(state: dict) -> None:
            chunk_map = state.get("chunk_map", [])
            statuses = tuple(chunk.get("status") for chunk in chunk_map)
            now = time.monotonic()
            with state_lock:
                if now - last_saved[0] < 0.6 and statuses == last_statuses[0]:
                    return
                last_saved[0] = now
                last_statuses[0] = statuses
            self._persist_transfer_state(identifier, state)

        cells_lock = threading.Lock()
        cells = _decode_chunk_map(task.get("chunk_map", "[]"))
        cell_count = max(16, min(32, len(cells)))
        derive_cells = [False]

        def update_cell(index: int, *state: Any) -> None:
            cell = dict(zip(("status", "received", "total", "speed", "verified"), state))
            with cells_lock:
                while len(cells) <= index:
                    cells.append(
                        {"status": "pending", "received": 0, "total": 0, "speed": 0.0, "verified": False}
                    )
                if cells[index] == cell:
                    return
                cells[index] = cell
            if chunk_progress:
                chunk_progress(identifier, index, *state)

        def report_progress(received: int, total: int, speed: float) -> None:
            if progress:
                progress(identifier, received, total, speed)
            if derive_cells[0]:
                for index, state in enumerate(_progress_cells(received, total, speed, cell_count)):
                    update_cell(index, *state)
            with cells_lock:
                snapshot = [dict(cell) for cell in cells]
            persist_state({
                "bytes_received": received,
                "total_bytes": total,
                "speed_bytes": int(speed),
                "segment_count": task.get("segment_count", self.config.max_segments),
                **validators,
                "chunk_map": snapshot,
            })

        def forward_progress(*state: Any) -> None:
            # The built-in engine persists its complete state itself.
            if progress:
                progress(identifier, *state)

        watcher = asyncio.create_task(self._watch_external_pause(identifier, control))
        try:
            with self._headers_lock:
                request_headers = dict(self._request_headers.get(identifier, {}))
            if task.get("headers_required") and not request_headers:
                raise EngineError(
                    "Browser session headers are no longer available; rescan the page before retrying"
                )
            directory = Path(task["destination"])
            proxy_url = self.config.get_proxy_url()
            masked_proxy_url = self.config.get_masked_proxy_url()
            is_manifest = bool(task.get("is_manifest"))
            default_route = self.router.route(
                task["url"], is_manifest=is_manifest
            )
            if (
                proxy_url
                and urlsplit(proxy_url).scheme.lower() == "socks5h"
                and default_route.engine == "aria2c"
            ):
                route = self.router.route(task["url"], engine="builtin")
            else:
                route = default_route
            engines_to_try = [task["engine"]]
            if task["engine"] == route.engine or task["engine"] not in PAGE_ENGINES:
                engines_to_try.extend((route.engine, *route.fallbacks))
            if request_headers:
                # These engines cannot receive session headers safely.
                engines_to_try = [
                    name for name in engines_to_try if name not in {"aria2c", "wget"}
                ] or ["builtin"]
            engines_to_try = list(dict.fromkeys(engines_to_try))
            http_headers = {
                name: value
                for name, value in (
                    ("Referer", task.get("referer")), ("User-Agent", task.get("user_agent"))
                )
                if value and name.lower() not in {key.lower() for key in request_headers}
            }
            http_headers.update(request_headers)
            result: Path | None = None
            failures: list[str] = []
            mirrors = json.loads(task.get("mirrors") or "[]")
            while engines_to_try:
                candidate = engines_to_try.pop(0)
                try:
                    if candidate == "builtin":
                        result = await asyncio.to_thread(
                            self.http.download,
                            task["url"],
                            directory,
                            filename=task.get("filename") or task["title"],
                            proxy=proxy_url,
                            headers=http_headers,
                            speed_limit=self.config.speed_limit_bytes,
                            progress=forward_progress,
                            chunk_progress=update_cell,
                            state_callback=persist_http_state,
                            prefer_remote_name=bool(task.get("filename_auto")),
                            mirrors=mirrors,
                            start_connections=await asyncio.to_thread(
                                self._remembered_connections, task["url"]
                            ),
                            connections_callback=lambda count: self._remember_connections(
                                task["url"], count
                            ),
                            control=control,
                        )
                    elif self.engines.available(candidate):
                        # Only aria2 reports real pieces; show the others' total progress.
                        derive_cells[0] = candidate != "aria2c"
                        if derive_cells[0]:
                            report_progress(0, 0, 0.0)
                        result = await self.engines.download(
                            candidate,
                            task["url"],
                            directory,
                            filename=task.get("filename"),
                            proxy=proxy_url,
                            speed_limit=self.config.speed_limit_bytes,
                            format_profile=task.get("format_profile", ""),
                            referer=task.get("referer", ""),
                            user_agent=task.get("user_agent", ""),
                            headers=request_headers,
                            is_manifest=bool(task.get("is_manifest")),
                            connections=self.config.max_segments,
                            mirrors=mirrors,
                            sponsorblock=self.config.sponsorblock,
                            workdir=self._work_directory(task),
                            control=control,
                            progress=report_progress,
                            chunk_progress=update_cell,
                        )
                    else:
                        failures.append(f"{candidate}: executable not installed")
                        continue
                    if candidate in {"builtin", "wget"} and task.get("filename"):
                        result = _replace_abandoned_aria2_file(
                            directory / task["filename"], result
                        )
                    break
                except DownloadPaused:
                    raise
                except RejectedResponse as exc:
                    failures.append(f"{candidate}: {exc}")
                    break
                except WebPageResponse as exc:
                    # Another file engine would save the page itself as the download.
                    failures.append(f"{candidate}: {exc}")
                    engines_to_try = [] if request_headers else ["yt-dlp"]
                except (EngineError, OSError, ValueError) as exc:
                    message = str(exc)
                    if proxy_url and masked_proxy_url:
                        message = message.replace(proxy_url, masked_proxy_url)
                    failures.append(f"{candidate}: {message}")
            if result is None:
                raise EngineError("; ".join(failures))
            shutil.rmtree(self._work_directory(task), ignore_errors=True)
            if candidate != "builtin" and task.get("filename"):
                _remove_partial_files(directory / task["filename"])
            filename = result.name if result.exists() and result != directory else task.get("filename")
            if result.is_dir() and result != directory:
                # Torrents and galleries may produce a folder of their own.
                size = sum(path.stat().st_size for path in result.rglob("*") if path.is_file())
            else:
                size = result.stat().st_size if result.is_file() else task.get("total_bytes", 0)
            for index, state in enumerate(_progress_cells(size, size, 0.0, cell_count)):
                update_cell(index, *state)
            with self._connect() as db:
                db.execute(
                    """UPDATE downloads SET status='completed',filename=?,total_bytes=?,
                       size_bytes=?,bytes_received=?,speed_bytes=0,error=NULL,chunk_map=?,
                       updated_at=? WHERE id=?""",
                    (filename, size, size, size, json.dumps(cells), time.time(), identifier),
                )
                db.execute(
                    "UPDATE seen_urls SET action='completed',updated_at=? WHERE url_hash=?",
                    (time.time(), self._url_hash(task["url"])),
                )
            with self._control_lock:
                self._controls.pop(identifier, None)
            with self._headers_lock:
                self._request_headers.pop(identifier, None)
            return {**task, "status": "completed", "filename": filename}
        except DownloadPaused:
            with self._connect() as db:
                row = db.execute("SELECT status FROM downloads WHERE id=?", (identifier,)).fetchone()
                next_status = (
                    "queued"
                    if row and row["status"] == "queued" and not control.paused
                    else "paused"
                )
                db.execute(
                    """UPDATE downloads SET status=?,speed_bytes=0,etag=COALESCE(?,etag),
                       updated_at=? WHERE id=?""",
                    (next_status, validators["etag"] or None, time.time(), identifier),
                )
            return {**task, "status": next_status}
        except asyncio.CancelledError:
            # Ctrl+C: stop transfer threads and leave the item resumable.
            control.pause()
            with self._control_lock:
                self._controls.pop(identifier, None)
            with self._connect() as db:
                db.execute(
                    """UPDATE downloads SET status='queued',speed_bytes=0,
                       etag=COALESCE(?,etag),updated_at=? WHERE id=?""",
                    (validators["etag"] or None, time.time(), identifier),
                )
            raise
        except Exception as exc:
            with self._connect() as db:
                db.execute(
                    "UPDATE downloads SET status='failed',retries=retries+1,error=?,speed_bytes=0,updated_at=? WHERE id=?",
                    (str(exc), time.time(), identifier),
                )
            with self._control_lock:
                self._controls.pop(identifier, None)
            raise DownloadFailed({**task, "status": "failed"}, str(exc)) from exc
        finally:
            watcher.cancel()

    async def _watch_external_pause(self, identifier: str, control: DownloadControl) -> None:
        """Honor a pause written by another process, such as `omnipull pause`."""
        while True:
            await asyncio.sleep(1)
            with self._connect() as db:
                row = db.execute(
                    "SELECT status FROM downloads WHERE id=?", (identifier,)
                ).fetchone()
            if row is None or row["status"] == "paused":
                control.pause()
                return

    async def run_queue(
        self,
        progress: ProgressCallback | None = None,
        chunk_progress: QueueChunkCallback | None = None,
        *,
        scheduled_only: bool = False,
        requested_only: bool = False,
        on_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Run ready items, several at a time; a failed item does not stop the rest."""
        results: list[dict[str, Any]] = []
        active = 0

        async def worker(index: int) -> None:
            nonlocal active
            while True:
                # Honor a limit lowered in the settings while the queue runs.
                if index and index >= self.config.max_concurrent:
                    return
                active += 1
                try:
                    result = await self.run_next(
                        progress, chunk_progress,
                        scheduled_only=scheduled_only, requested_only=requested_only,
                    )
                except DownloadFailed as exc:
                    result = {**exc.task, "error": str(exc)}
                finally:
                    active -= 1
                if result is not None:
                    results.append(result)
                    if on_result:
                        on_result(result)
                elif active:
                    # Items may be added while other downloads are still running.
                    await asyncio.sleep(0.3)
                else:
                    return

        await asyncio.gather(*(worker(index) for index in range(self.config.max_concurrent)))
        return results

    def export_queue(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.list(), indent=2), encoding="utf-8")


def _other_process_alive(pid: int) -> bool:
    if os.name == "nt" or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _remove_partial_files(target: Path) -> None:
    """Delete leftovers of an unfinished download, never a finished file."""
    control = aria2_control_file(target)
    if control.exists():
        target.unlink(missing_ok=True)
        control.unlink(missing_ok=True)
    for suffix in (".part", ".part.json", ".wget.part"):
        target.with_name(target.name + suffix).unlink(missing_ok=True)
    shutil.rmtree(target.with_name(target.name + ".parts"), ignore_errors=True)


def _remove_media_leftovers(target: Path) -> None:
    """Delete stream fragments that versions before 1.1 wrote next to the target."""
    prefix = media_stem(target.name) + "."
    leftover = re.compile(
        r"(?:f[\w-]+\.)?\w+\.(?:part(?:-Frag\d+(?:\.part)?)?|ytdl)|f\d[\w-]*\.\w{2,4}"
    )
    if not target.parent.is_dir():
        return
    for path in target.parent.iterdir():
        if path.name.startswith(prefix) and leftover.fullmatch(path.name[len(prefix):]):
            path.unlink(missing_ok=True)


def _replace_abandoned_aria2_file(wanted: Path, result: Path) -> Path:
    """Drop aria2's unfinished file once another engine completed the download."""
    control = aria2_control_file(wanted)
    if result == wanted or not control.exists():
        return result
    wanted.unlink(missing_ok=True)
    control.unlink(missing_ok=True)
    result.replace(wanted)
    return wanted


def _progress_cells(
    received: int, total: int, speed: float, count: int
) -> list[tuple[str, int, int, float, bool]]:
    """Spread one sequential transfer over equal cells."""
    finished = received >= total and (total > 0 or received > 0)
    result = []
    for index in range(count):
        first, last = total * index // count, total * (index + 1) // count
        done = min(max(received - first, 0), last - first)
        if finished or (total and done == last - first):
            result.append(("completed", last - first, last - first, 0.0, True))
        elif done or (first <= received < last) or (not total and index == 0):
            result.append(("downloading", done, last - first, speed, False))
        else:
            result.append(("pending", 0, last - first, 0.0, False))
    return result


def _decode_chunk_map(value: str | list | None) -> list[dict]:
    if isinstance(value, list):
        return [dict(item) for item in value]
    if not value:
        return []
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    return decoded if isinstance(decoded, list) else []
