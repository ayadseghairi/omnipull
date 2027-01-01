"""Engine adapters and resumable range-based HTTP transfers."""

from __future__ import annotations

import asyncio
import email.message
import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from .config import is_magnet, resolves_remotely, validate_download_url
from .router import is_hls_manifest_url
from .segments import (
    INITIAL_CONNECTIONS, PartialState, RangeUnsupported, RateLimiter, SegmentedTransfer,
    Source, _retry_delay as retry_delay,
)

ProgressCallback = Callable[[int, int, float], None]
ChunkCallback = Callable[[int, str, int, int, float, bool], None]
StateCallback = Callable[[dict], None]


MAX_FILENAME_BYTES = 220
MEDIA_SUFFIXES = {
    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".mp3", ".m4a",
    ".aac", ".ogg", ".opus", ".flac", ".wav", ".m3u8", ".mpd",
}


def engine_executable(name: str) -> str | None:
    virtualenv_bin = Path(sys.executable).absolute().parent
    local_executable = shutil.which(name, path=str(virtualenv_bin))
    if local_executable:
        return local_executable
    return shutil.which(name)


def check_url(url: str, proxy: str | None = None) -> str:
    """Validate a URL without leaking its host to local DNS when a proxy resolves it."""
    if is_magnet(url):
        if proxy:
            raise ValueError("Torrents cannot be sent through the proxy and would expose your address")
        return url.strip()
    if resolves_remotely(proxy):
        return validate_download_url(url, resolve_dns=False)
    return validate_download_url(url)


def yt_dlp_command() -> list[str]:
    """Base command; yt-dlp needs a JavaScript runtime for complete YouTube formats."""
    command = ["yt-dlp", "--ignore-config"]
    node = None if shutil.which("deno") else shutil.which("node")
    if node:
        command.extend(["--js-runtimes", f"node:{node}"])
    return command


class DownloadPaused(Exception):
    """Raised after transfer state has been persisted for a paused item."""


class DownloadControl:
    def __init__(self) -> None:
        self._paused = threading.Event()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    def check(self) -> None:
        if self.paused:
            raise DownloadPaused("Download paused; partial data is preserved")


def safe_filename(value: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", value).strip(" .")
    return _limit_filename((cleaned or "download").lstrip("."))


def _limit_filename(name: str) -> str:
    """Filesystems limit names by bytes; leave room for partial-file suffixes."""
    if len(name.encode("utf-8")) <= MAX_FILENAME_BYTES:
        return name
    suffix = Path(name).suffix
    if len(suffix.encode("utf-8")) > 16:
        suffix = ""
    stem = name[: len(name) - len(suffix)] if suffix else name
    budget = MAX_FILENAME_BYTES - len(suffix.encode("utf-8"))
    return stem.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip(" .") + suffix


def media_stem(filename: str) -> str:
    """Drop a media extension only, so titles such as "Mr. Robot" stay intact."""
    path = Path(filename)
    return path.stem if path.suffix.lower() in MEDIA_SUFFIXES else filename


def filename_from_url(url: str) -> str:
    name = unquote(Path(urlsplit(url).path).name)
    return safe_filename(name or "download")


def _safe_engine_header(value: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "", str(value))[:4096]


def validate_request_headers(headers: dict[str, str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, value in (headers or {}).items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", str(name)):
            raise ValueError("Invalid request header name")
        if any(character in str(value) for character in "\r\n"):
            raise ValueError(f"Invalid value for request header {name}")
        result[str(name)] = str(value)[:8192]
    if sum(len(name) + len(value) for name, value in result.items()) > 16384:
        raise ValueError("Request headers exceed the 16 KiB limit")
    return result


def build_url_opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_SafeRedirectHandler(proxy)]
    if not proxy:
        return urllib.request.build_opener(*handlers)

    parsed = urlsplit(proxy)
    if parsed.scheme.lower() == "http" or parsed.scheme.lower() == "https":
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return urllib.request.build_opener(*handlers)
    if parsed.scheme.lower() not in {"socks5", "socks5h"} or not parsed.hostname:
        raise ValueError("Proxy URL must use http, https, socks5, or socks5h")

    try:
        import socks
    except ImportError as exc:
        raise EngineError("SOCKS proxy support requires the PySocks package") from exc

    proxy_options = {
        "proxy_type": socks.SOCKS5,
        "proxy_addr": parsed.hostname,
        "proxy_port": parsed.port or 1080,
        "rdns": parsed.scheme.lower() == "socks5h",
        "username": unquote(parsed.username) if parsed.username else None,
        "password": unquote(parsed.password) if parsed.password else None,
    }

    class SocksHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socks.create_connection(
                (self.host, self.port),
                timeout=self.timeout,
                source_address=self.source_address,
                **proxy_options,
            )

    class SocksHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            raw_socket = socks.create_connection(
                (self.host, self.port),
                timeout=self.timeout,
                source_address=self.source_address,
                **proxy_options,
            )
            if self._tunnel_host:
                self.sock = raw_socket
                self._tunnel()
                raw_socket = self.sock
            self.sock = self._context.wrap_socket(
                raw_socket, server_hostname=self.host
            )

    class SocksHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, request):
            return self.do_open(SocksHTTPConnection, request)

    class SocksHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, request):
            return self.do_open(
                SocksHTTPSConnection,
                request,
                context=self._context,
                check_hostname=self._check_hostname,
            )

    handlers.extend((
        urllib.request.ProxyHandler({}),
        SocksHTTPHandler(),
        SocksHTTPSHandler(),
    ))
    return urllib.request.build_opener(*handlers)


class EngineError(RuntimeError):
    pass


class RejectedResponse(EngineError):
    """The file does not exist; trying another engine cannot help."""


class WebPageResponse(EngineError):
    """The URL is a web page; only a page-aware engine can help."""


def _move_finished(path: Path, directory: Path) -> Path:
    """Move a finished file or folder out of the work directory without overwriting."""
    target = ChunkedHTTPDownloader._next_available(directory / path.name, include_original=True)
    path.replace(target)
    return target


class YtDlpProgress:
    """Turn yt-dlp's machine-readable progress into one total for all its streams."""

    TEMPLATE = (
        "download:@omnipull %(progress.downloaded_bytes)s %(progress.total_bytes)s "
        "%(progress.total_bytes_estimate)s %(progress.speed)s"
    )

    def __init__(self, callback: ProgressCallback) -> None:
        self.callback = callback
        self._line = b""
        self._finished = 0
        self._received = 0

    def feed(self, block: bytes) -> None:
        *lines, self._line = (self._line + block).replace(b"\r", b"\n").split(b"\n")
        for line in lines:
            fields = line.decode("utf-8", "replace").split()
            if len(fields) == 5 and fields[0] == "@omnipull":
                self._report(*(_number(value) for value in fields[1:]))

    def _report(self, received: int, total: int, estimate: int, speed: int) -> None:
        if received < self._received:
            # Video and audio arrive one after the other; keep counting upwards.
            self._finished += self._received
        self._received = received
        known = total or estimate
        self.callback(
            self._finished + received,
            self._finished + max(known, received) if known else 0,
            float(speed),
        )


def _number(value: str) -> int:
    try:
        return max(0, int(float(value)))
    except (ValueError, OverflowError):
        return 0


class EngineRunner:
    COMMANDS = {
        "yt-dlp": ("yt-dlp",),
        "aria2c": ("aria2c",),
        "spotdl": ("spotdl",),
        "gallery-dl": ("gallery-dl",),
        "streamlink": ("streamlink",),
        "wget": ("wget",),
        "ffmpeg": ("ffmpeg",),
    }

    def available(self, engine: str) -> bool:
        command = self.COMMANDS.get(engine)
        return bool(command and engine_executable(command[0]))

    async def download(
        self,
        engine: str,
        url: str,
        directory: Path,
        *,
        filename: str | None = None,
        proxy: str | None = None,
        speed_limit: int = 0,
        format_profile: str = "",
        referer: str = "",
        user_agent: str = "",
        headers: dict[str, str] | None = None,
        is_manifest: bool = False,
        connections: int = 16,
        mirrors: list[str] | None = None,
        sponsorblock: bool = False,
        workdir: Path | None = None,
        control: DownloadControl | None = None,
        progress: ProgressCallback | None = None,
        chunk_progress: ChunkCallback | None = None,
    ) -> Path:
        check_url(url, proxy)
        request_headers = validate_request_headers(headers)
        directory.mkdir(parents=True, exist_ok=True)
        # Unfinished data stays here, so the queue can resume or discard it as a whole.
        workdir = workdir or directory / ".omnipull-work"
        unfinished: Path | None = None
        manifest = is_manifest or is_hls_manifest_url(url)
        if manifest and engine not in {"yt-dlp", "ffmpeg"}:
            engine = "yt-dlp"
        if engine == "aria2c":
            return await self._download_aria2(
                url, directory, filename=filename, proxy=proxy, speed_limit=speed_limit,
                referer=referer, user_agent=user_agent, connections=connections,
                mirrors=mirrors, workdir=workdir, control=control, progress=progress, chunk_progress=chunk_progress,
            )
        marker_directory: tempfile.TemporaryDirectory | None = None
        wget_partial: Path | None = None
        if engine == "yt-dlp":
            marker_directory = tempfile.TemporaryDirectory(prefix="omnipull-")
            args = [
                *yt_dlp_command(), "--no-playlist", "--continue", "--newline",
                "--progress-template", YtDlpProgress.TEMPLATE,
                "--embed-metadata", "-P", str(directory), "-P", f"temp:{workdir}",
                "-N", "8" if manifest else str(max(1, min(4, connections))),
            ]
            if sponsorblock:
                args.extend(["--sponsorblock-remove", "sponsor"])
            if filename:
                template_name = media_stem(safe_filename(filename)) or "download"
                # An absolute template would disable the temporary directory.
                template = template_name.replace("%", "%%")
                args.extend(["-o", f"{template}.%(ext)s"])
            args.extend([
                "--print-to-file", "after_move:filepath",
                str(Path(marker_directory.name) / "result").replace("%", "%%"),
            ])
            if referer:
                args.extend(["--referer", _safe_engine_header(referer)])
            if user_agent:
                args.extend(["--user-agent", _safe_engine_header(user_agent)])
            for name, value in request_headers.items():
                args.extend(["--add-headers", f"{name}:{value}"])
            if manifest:
                if format_profile not in {"1080p MP4", "720p MP4", "Best Video MKV"}:
                    args.extend(["--merge-output-format", "mp4"])
            if format_profile == "1080p MP4":
                args.extend(["-f", "bv*[height<=1080]+ba/b[height<=1080]", "--merge-output-format", "mp4"])
            elif format_profile == "720p MP4":
                args.extend(["-f", "bv*[height<=720]+ba/b[height<=720]", "--merge-output-format", "mp4"])
            elif format_profile == "Best Video MKV":
                args.extend(["--merge-output-format", "mkv"])
            elif format_profile == "Audio Only M4A":
                args.extend(["-x", "--audio-format", "m4a"])
            elif format_profile == "Audio Only MP3":
                args.extend(["-x", "--audio-format", "mp3"])
            elif format_profile == "Subtitles":
                args.extend(["--write-subs", "--all-subs", "--skip-download"])
            args.append(url)
            if proxy:
                args[1:1] = ["--proxy", proxy]
            if speed_limit:
                args[1:1] = ["--limit-rate", str(speed_limit)]
        elif engine == "spotdl":
            args = ["spotdl", "download", url, "--output", str(directory / "{title}.{output-ext}")]
            if format_profile == "Audio Only M4A":
                args.extend(["--format", "m4a"])
            elif format_profile == "Audio Only MP3":
                args.extend(["--format", "mp3"])
            if proxy:
                args.extend(["--proxy", proxy])
        elif engine == "gallery-dl":
            args = [
                "gallery-dl", "--directory", str(directory),
                "-o", f"part-directory={json.dumps(str(workdir))}", url,
            ]
            if proxy:
                args.extend(["--proxy", proxy])
        elif engine == "streamlink":
            unfinished = workdir / safe_filename(filename or filename_from_url(url))
            args = ["streamlink", "--force", "-o", str(unfinished), url, "best"]
            if proxy:
                args[1:1] = ["--http-proxy", proxy]
        elif engine == "wget":
            # Resume only our own partial file, never an unrelated finished file.
            wget_target = directory / safe_filename(filename or filename_from_url(url))
            wget_partial = wget_target.with_name(wget_target.name + ".wget.part")
            args = ["wget", "--tries=3", "--timeout=30", "--continue", "--output-document", str(wget_partial), url]
            if referer:
                args[1:1] = ["--referer", _safe_engine_header(referer)]
            if user_agent:
                args[1:1] = ["--user-agent", _safe_engine_header(user_agent)]
            if proxy:
                if urlsplit(proxy).scheme.lower().startswith("socks"):
                    raise EngineError(
                        "wget does not support SOCKS proxies; use the built-in downloader"
                    )
                args[1:1] = ["--execute", "use_proxy=yes", "--execute", f"http_proxy={proxy}", "--execute", f"https_proxy={proxy}"]
            if speed_limit:
                args[1:1] = ["--limit-rate", str(speed_limit)]
        elif engine == "ffmpeg":
            output_format = "mkv" if format_profile == "Best Video MKV" else "mp4"
            filename_stem = media_stem(safe_filename(filename or filename_from_url(url)))
            unfinished = workdir / f"{filename_stem}.{output_format}"
            args = ["ffmpeg", "-y"]
            headers = []
            if referer:
                headers.append(f"Referer: {_safe_engine_header(referer)}\r\n")
            if user_agent:
                headers.append(f"User-Agent: {_safe_engine_header(user_agent)}\r\n")
            headers.extend(
                f"{name}: {_safe_engine_header(value)}\r\n"
                for name, value in request_headers.items()
            )
            if headers:
                args.extend(["-headers", "".join(headers)])
            if proxy:
                args.extend(["-http_proxy", proxy])
            args.extend([
                "-i", url, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                "-movflags", "+faststart", str(unfinished),
            ])
        else:
            raise EngineError(f"Unknown external engine: {engine}")

        previous_files = {
            path: path.stat().st_mtime_ns
            for path in directory.rglob("*")
            if path.is_file()
        }
        executable = engine_executable(self.COMMANDS[engine][0])
        if not executable:
            raise EngineError(f"{engine} executable is not installed")
        args[0] = executable
        workdir.mkdir(exist_ok=True)
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        output = bytearray()
        media_progress = (
            YtDlpProgress(progress) if engine == "yt-dlp" and progress else None
        )
        try:
            while process.stdout is not None:
                if control and control.paused:
                    await self._interrupt_process(process)
                    raise DownloadPaused("Download paused; engine partial data is preserved")
                try:
                    block = await asyncio.wait_for(process.stdout.read(4096), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                if not block:
                    break
                output.extend(block)
                if len(output) > 8192:
                    del output[:-8192]
                if media_progress:
                    media_progress.feed(block)
            await process.wait()
        except DownloadPaused:
            raise
        except BaseException:
            if process.returncode is None:
                await self._interrupt_process(process)
            raise
        if process.returncode:
            detail = output.decode("utf-8", "replace")[-2000:]
            raise EngineError(f"{engine} exited with status {process.returncode}: {detail}")
        if unfinished is not None:
            if not unfinished.is_file():
                raise EngineError(f"{engine} finished without producing a file")
            return _move_finished(unfinished, directory)
        if wget_partial is not None and wget_partial.is_file():
            target = wget_partial.with_name(wget_partial.name.removesuffix(".wget.part"))
            if target.exists():
                target = ChunkedHTTPDownloader._next_available(target)
            wget_partial.replace(target)
            return target
        if marker_directory is not None:
            with marker_directory:
                marker = Path(marker_directory.name) / "result"
                reported = (
                    marker.read_text(encoding="utf-8", errors="replace").splitlines()
                    if marker.is_file() else []
                )
            if reported and Path(reported[-1]).is_file():
                return Path(reported[-1])
        if engine == "gallery-dl":
            # gallery-dl prints one path per line and prefixes skipped files with "#".
            written = {
                Path(line.removeprefix("#").strip())
                for line in output.decode("utf-8", "replace").splitlines()
            }
            written = {path for path in written if path.is_absolute() and path.is_file()}
            if not written:
                raise EngineError("gallery-dl found nothing to download")
            return written.pop() if len(written) == 1 else directory
        sidecar_suffixes = {".part", ".temp", ".json"}
        if engine in {"yt-dlp", "spotdl"}:
            sidecar_suffixes.update(
                {
                    ".description", ".json", ".jpg", ".jpeg", ".lrc", ".nfo",
                    ".png", ".srt", ".vtt", ".webp",
                }
            )
        changed_files = [
            path
            for path in directory.rglob("*")
            if path.is_file()
            and workdir not in path.parents
            and path.suffix.lower() not in sidecar_suffixes
            and previous_files.get(path) != path.stat().st_mtime_ns
        ]
        if changed_files:
            return max(changed_files, key=lambda path: (path.stat().st_size, path.stat().st_mtime_ns))
        if engine == "yt-dlp" and format_profile != "Subtitles":
            raise EngineError("yt-dlp finished without producing a file")
        return directory

    @staticmethod
    async def _interrupt_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            if process.pid and hasattr(signal, "SIGINT"):
                process.send_signal(signal.SIGINT)
            else:
                process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=8)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    async def _download_aria2(
        self,
        url: str,
        directory: Path,
        *,
        filename: str | None,
        proxy: str | None,
        speed_limit: int,
        referer: str = "",
        user_agent: str = "",
        connections: int = 16,
        mirrors: list[str] | None = None,
        workdir: Path,
        control: DownloadControl | None,
        progress: ProgressCallback | None,
        chunk_progress: ChunkCallback | None,
    ) -> Path:
        target = directory / safe_filename(filename or filename_from_url(url))
        # aria2 treats an existing file as partial data. Without its control file
        # the data is not ours, and continuing would corrupt it.
        if target.exists() and not aria2_control_file(target).exists():
            target = ChunkedHTTPDownloader._next_available(target)
        # Torrents and Metalinks choose their own file names.
        container = is_magnet(url) or urlsplit(url).path.lower().endswith(
            (".torrent", ".metalink", ".meta4")
        )
        if container:
            workdir.mkdir(exist_ok=True)
        port = _unused_loopback_port()
        secret = secrets.token_urlsafe(24)
        args = [
            "aria2c", "--enable-rpc=true", "--rpc-listen-all=false",
            f"--rpc-listen-port={port}", f"--rpc-secret={secret}",
            "--console-log-level=warn", "--continue=true", "--seed-time=0",
        ]
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        endpoint = f"http://127.0.0.1:{port}/jsonrpc"
        token = f"token:{secret}"
        try:
            await self._wait_aria2(endpoint, token, process)
            options = {
                "dir": str(workdir if container else directory),
                "continue": "true",
                "max-connection-per-server": str(max(1, min(16, connections))),
                "split": str(max(1, connections)),
                "min-split-size": "1M",
                "file-allocation": "none",
                "follow-torrent": "mem",
                "follow-metalink": "mem",
                "bt-stop-timeout": "300",
                "allow-overwrite": "false",
                "auto-file-renaming": "true",
            }
            if not container:
                options["out"] = target.name
            if referer:
                options["referer"] = _safe_engine_header(referer)
            if user_agent:
                options["user-agent"] = _safe_engine_header(user_agent)
            if proxy:
                parsed_proxy = urlsplit(proxy)
                if parsed_proxy.scheme.lower() == "socks5h":
                    raise EngineError(
                        "aria2c cannot guarantee remote DNS with socks5h; "
                        "use the built-in downloader for this proxy"
                    )
                options["all-proxy"] = proxy
            if speed_limit:
                options["max-overall-download-limit"] = str(speed_limit)
            gid = await self._aria2_call(endpoint, token, "aria2.addUri", [[url, *(mirrors or [])], options])
            while True:
                if control and control.paused:
                    await self._aria2_call(endpoint, token, "aria2.pause", [gid])
                    await self._stop_aria2(process, endpoint, token)
                    raise DownloadPaused("Download paused; aria2 control data is preserved")
                state = await self._aria2_call(
                    endpoint, token, "aria2.tellStatus",
                    [gid, ["status", "totalLength", "completedLength", "downloadSpeed",
                           "connections", "numPieces", "bitfield", "errorMessage", "files", "followedBy", "dir"]],
                )
                total = int(state.get("totalLength", 0))
                completed = int(state.get("completedLength", 0))
                speed = float(state.get("downloadSpeed", 0))
                if progress:
                    progress(completed, total, speed)
                if chunk_progress:
                    _report_aria2_chunks(state, chunk_progress)
                if state.get("status") == "complete" and state.get("followedBy"):
                    # Torrent metadata or a Metalink finished; follow the real content.
                    gid = state["followedBy"][0]
                    continue
                if state.get("status") == "complete":
                    break
                if state.get("status") in {"error", "removed"}:
                    raise EngineError(state.get("errorMessage") or f"aria2 status: {state.get('status')}")
                await asyncio.sleep(0.35)
            await self._stop_aria2(process, endpoint, token)
            files = [
                Path(entry["path"]) for entry in state.get("files") or []
                if entry.get("path") and Path(entry["path"]).is_file()
            ]
            if files and not container:
                return files[0]
            if files:
                # The first path component inside the work directory is the content.
                names = {path.relative_to(workdir).parts[0] for path in files}
                if len(names) == 1:
                    return _move_finished(workdir / names.pop(), directory)
                folder = ChunkedHTTPDownloader._next_available(
                    directory / (Path(target.name).stem or "download"), include_original=True
                )
                folder.mkdir()
                for name in names:
                    (workdir / name).replace(folder / name)
                return folder
            raise EngineError("aria2c finished without producing a file")
        except DownloadPaused:
            raise
        except Exception:
            await self._stop_aria2(process, endpoint, token)
            raise
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()

    async def _wait_aria2(
        self, endpoint: str, token: str, process: asyncio.subprocess.Process
    ) -> None:
        last_error: Exception | None = None
        for _ in range(40):
            if process.returncode is not None:
                raise EngineError("aria2c exited before its local RPC service was ready")
            try:
                await self._aria2_call(endpoint, token, "aria2.getVersion", [])
                return
            except (OSError, ValueError, urllib.error.URLError) as exc:
                last_error = exc
                await asyncio.sleep(0.15)
        raise EngineError(f"aria2c local RPC did not become ready: {last_error}")

    @staticmethod
    async def _aria2_call(endpoint: str, token: str, method: str, params: list) -> object:
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": "omnipull",
            "method": method,
            "params": [token, *params],
        }).encode("utf-8")

        def request() -> object:
            req = urllib.request.Request(
                endpoint, data=payload, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=3) as response:
                data = json.loads(response.read())
            if "error" in data:
                raise EngineError(data["error"].get("message", "aria2 RPC error"))
            return data.get("result")

        return await asyncio.to_thread(request)

    async def _stop_aria2(self, process, endpoint: str, token: str) -> None:
        if process.returncode is None:
            try:
                await self._aria2_call(endpoint, token, "aria2.shutdown", [])
            except (OSError, ValueError, urllib.error.URLError, EngineError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=8)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()


def aria2_control_file(target: Path) -> Path:
    return target.with_name(target.name + ".aria2")


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        return int(server.getsockname()[1])


def _report_aria2_chunks(state: dict, callback: ChunkCallback) -> None:
    pieces = max(0, int(state.get("numPieces", 0)))
    count = max(16, min(32, pieces or 16))
    bitfield = str(state.get("bitfield", "")).removeprefix("0x")
    bits = "".join(f"{int(char, 16):04b}" for char in bitfield if char in "0123456789abcdefABCDEF")
    bits = bits[:pieces]
    total = int(state.get("totalLength", 0))
    for index in range(count):
        # With fewer pieces than cells, neighbouring cells show the same piece.
        begin = index * pieces // count
        end = max(begin + 1, (index + 1) * pieces // count)
        group = bits[begin:end]
        done = group.count("1") / (end - begin) if pieces else 0.0
        size = total * (index + 1) // count - total * index // count
        status = (
            "completed" if done == 1 else "downloading" if done else "pending"
        )
        callback(index, status, int(size * done), size, 0.0, status == "completed")


@dataclass
class _Probe:
    response: Any
    total: int
    validator: str
    ranges: bool


class ChunkedHTTPDownloader:
    def __init__(self, *, segments: int = 16, timeout: int = 30, user_agent: str = "OmniPull/1.1") -> None:
        self.segments = segments
        self.timeout = timeout
        self.user_agent = user_agent
        self.limiter = RateLimiter()

    def download(
        self,
        url: str,
        directory: Path,
        *,
        filename: str | None = None,
        prefer_remote_name: bool = False,
        proxy: str | None = None,
        headers: dict[str, str] | None = None,
        speed_limit: int = 0,
        mirrors: list[str] | None = None,
        start_connections: int = INITIAL_CONNECTIONS,
        progress: ProgressCallback | None = None,
        chunk_progress: ChunkCallback | None = None,
        state_callback: StateCallback | None = None,
        connections_callback: Callable[[int], None] | None = None,
        control: DownloadControl | None = None,
    ) -> Path:
        check_url(url, proxy)
        directory.mkdir(parents=True, exist_ok=True)
        self.limiter.limit = speed_limit
        opener = build_url_opener(proxy)
        request_headers = {"User-Agent": self.user_agent}
        request_headers.update(validate_request_headers(headers))
        name = safe_filename(filename or filename_from_url(url))
        part = directory / f"{name}.part"
        state_path = directory / f"{name}.part.json"
        # Layout used by OmniPull 1.0; its parts cannot be verified safely.
        shutil.rmtree(directory / f"{name}.parts", ignore_errors=True)

        for attempt in range(2):
            if control:
                control.check()
            saved = PartialState.load(state_path, part) if attempt == 0 else None
            probe = self._probe(url, opener, request_headers, saved)
            with probe.response:
                self._reject_web_page(url, name, probe.response)
                remote_name = self._remote_name(name, probe.response)
                try:
                    if probe.ranges:
                        done = self._segmented(
                            url, opener, request_headers, part, state_path, probe, saved,
                            [*(mirrors or []), *redirect_mirrors(opener, proxy)],
                            start_connections, progress, chunk_progress, state_callback,
                            connections_callback, control,
                        )
                    else:
                        done = self._single(
                            part, probe, progress, chunk_progress, state_callback, control
                        )
                except RangeUnsupported:
                    # The remote file changed or ranges broke: start over once.
                    state_path.unlink(missing_ok=True)
                    if attempt:
                        raise EngineError("The server changed the file during the transfer")
                    continue
            if not done:
                raise DownloadPaused("Download paused; partial data is preserved")
            target = directory / (remote_name if prefer_remote_name else name)
            if target.exists():
                target = self._next_available(target)
            part.replace(target)
            state_path.unlink(missing_ok=True)
            return target
        raise EngineError("The transfer could not be completed")

    def _probe(self, url, opener, headers, saved: PartialState | None) -> _Probe:
        """Open the file. The same connection then delivers the first bytes."""
        start = saved.missing[0][0] if saved and saved.missing else 0
        for failures in range(1, 5):
            try:
                try:
                    response = opener.open(
                        urllib.request.Request(url, headers={**headers, "Range": f"bytes={start}-"}),
                        timeout=self.timeout,
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code not in {400, 405, 416, 501}:
                        raise
                    response = opener.open(
                        urllib.request.Request(url, headers=headers), timeout=self.timeout
                    )
                break
            except urllib.error.HTTPError as exc:
                if exc.code in {404, 410}:
                    raise RejectedResponse(f"HTTP {exc.code}: {exc.reason}") from exc
                if exc.code not in {408, 425, 429, 500, 502, 503, 504} or failures == 4:
                    raise
                time.sleep(retry_delay(exc, failures))
            except (OSError, urllib.error.URLError):
                if failures == 4:
                    raise
                time.sleep(2 ** (failures - 1))
        validator = response.headers.get("ETag") or response.headers.get("Last-Modified") or ""
        match = re.fullmatch(
            rf"bytes {start}-(\d+)/(\d+)", response.headers.get("Content-Range", "")
        )
        if response.status == 206 and match and int(match.group(1)) == int(match.group(2)) - 1:
            total = int(match.group(2))
            if saved and (saved.total != total or saved.validator != validator):
                response.close()
                saved.missing = []
                return self._probe(url, opener, headers, None)
            return _Probe(response, total, validator, True)
        if response.status == 206:
            response.close()
            response = opener.open(
                urllib.request.Request(url, headers=headers), timeout=self.timeout
            )
        length = response.headers.get("Content-Length", "")
        return _Probe(response, int(length) if length.isdigit() else 0, validator, False)

    @staticmethod
    def _reject_web_page(url: str, name: str, response: Any) -> None:
        kind = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        disposition = response.headers.get("Content-Disposition", "").lower()
        wanted = (Path(urlsplit(url).path).suffix.lower(), Path(name).suffix.lower())
        if (
            kind in {"text/html", "application/xhtml+xml"}
            and "attachment" not in disposition
            and not {".html", ".htm", ".xhtml"}.intersection(wanted)
        ):
            raise WebPageResponse("The server returned a web page instead of a file")

    @staticmethod
    def _remote_name(name: str, response: Any) -> str:
        """Prefer the server's own file name, then a name that has an extension."""
        disposition = response.headers.get("Content-Disposition", "")
        if disposition:
            message = email.message.Message()
            message["content-disposition"] = disposition
            suggested = message.get_filename()
            if suggested:
                try:
                    # urllib decodes raw UTF-8 header bytes as Latin-1.
                    suggested = suggested.encode("latin-1").decode("utf-8")
                except UnicodeError:
                    pass
                return safe_filename(unquote(suggested))
        if Path(name).suffix:
            return name
        redirected = filename_from_url(response.geturl())
        if Path(redirected).suffix:
            return redirected
        kind = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if kind in {"", "application/octet-stream"}:
            return name
        return name + (mimetypes.guess_extension(kind) or "")

    def _segmented(
        self, url, opener, headers, part, state_path, probe, saved, mirrors,
        start_connections, progress, chunk_progress, state_callback,
        connections_callback, control,
    ) -> bool:
        resuming = bool(saved and saved.missing)
        if resuming:
            state = saved
        else:
            with part.open("wb") as output:
                output.truncate(probe.total)
            state = PartialState(
                state_path, probe.total, probe.validator, [(0, probe.total - 1)]
            )
        state.save()
        maximum = max(1, min(32, self.segments))
        cell_count = max(16, maximum)
        previous: list[dict | None] = [None] * cell_count

        def report(transfer: SegmentedTransfer) -> None:
            cells = transfer.cells(cell_count)
            if progress:
                progress(transfer.received, transfer.total, transfer.speed)
            if chunk_progress:
                for index, cell in enumerate(cells):
                    if cell != previous[index]:
                        previous[index] = cell
                        chunk_progress(
                            index, cell["status"], cell["received"], cell["total"],
                            cell["speed"], cell["verified"],
                        )
            self._persist_state(
                state_callback, probe.validator, True, transfer.total, cells,
                transfer.received, transfer.speed, transfer.active,
            )

        transfer = SegmentedTransfer(
            opener=opener,
            sources=[
                Source(url, probe.validator),
                *(Source(mirror, primary=False) for mirror in dict.fromkeys(mirrors) if mirror != url),
            ],
            headers=headers, part=part, state=state, first_response=probe.response,
            max_connections=maximum, start_connections=start_connections, limiter=self.limiter,
            paused=lambda: bool(control and control.paused), report=report,
        )
        done = transfer.run()
        if done and connections_callback:
            connections_callback(transfer.tuner.best)
        return done

    def _single(
        self, part, probe, progress, chunk_progress, state_callback, control
    ) -> bool:
        """Servers without byte ranges: one connection, not resumable."""
        received, total = 0, probe.total
        started = last_report = time.monotonic()

        def report(status: str) -> None:
            speed = received / max(time.monotonic() - started, 0.001)
            cell = {"status": status, "received": received, "total": total,
                    "speed": speed, "verified": status == "completed"}
            if progress:
                progress(received, total, speed)
            if chunk_progress:
                chunk_progress(0, status, received, total, speed, status == "completed")
            self._persist_state(
                state_callback, probe.validator, False, total, [cell], received, speed, 1
            )

        with part.open("wb") as output:
            while True:
                if control and control.paused:
                    return False
                block = probe.response.read1(self.limiter.block_size())
                if not block:
                    break
                self.limiter.wait(len(block), lambda: bool(control and control.paused))
                output.write(block)
                received += len(block)
                if time.monotonic() - last_report >= 0.25:
                    last_report = time.monotonic()
                    report("downloading")
        if total and received != total:
            raise EngineError("Downloaded file size does not match the server's content length")
        total = received
        report("completed")
        return True

    @staticmethod
    def _persist_state(
        callback: StateCallback | None, validator: str, ranges: bool, total: int,
        chunks: list[dict], received: int, speed: float, connections: int,
    ) -> None:
        if callback:
            callback({
                "etag": validator,
                "accept_ranges": ranges,
                "total_bytes": total,
                "bytes_received": received,
                "speed_bytes": int(speed),
                "resume_supported": ranges,
                "segment_count": connections,
                "chunk_map": chunks,
            })

    @staticmethod
    def _next_available(path: Path, *, include_original: bool = False) -> Path:
        if include_original and not path.exists():
            return path
        for index in range(1, 10000):
            candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
            if not candidate.exists():
                return candidate
        raise EngineError(f"Could not find an available filename for {path.name}")


def redirect_mirrors(opener: urllib.request.OpenerDirector, proxy: str | None) -> list[str]:
    """Mirrors announced by the server itself (RFC 6249 "duplicate" links)."""
    found: list[tuple[int, str]] = []
    for handler in opener.handlers:
        for value in getattr(handler, "links", ()):
            for entry in re.split(r",\s*(?=<)", value):
                match = re.match(r"<([^>]+)>(.*)", entry.strip())
                if not match or not re.search(r"rel=\"?duplicate", match.group(2), re.I):
                    continue
                if not match.group(1).startswith(("http://", "https://")):
                    continue
                priority = re.search(r"pri=(\d+)", match.group(2))
                found.append((int(priority.group(1)) if priority else 999, match.group(1)))
    mirrors = []
    for _priority, mirror in sorted(found)[:6]:
        try:
            mirrors.append(check_url(mirror, proxy))
        except ValueError:
            continue
    return mirrors[:4]


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, proxy: str | None = None) -> None:
        self.proxy = proxy
        self.links: list[str] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl, self.proxy)
        if not self.links:
            self.links = list(headers.get_all("Link") or [])
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and urlsplit(req.full_url).netloc.lower() != urlsplit(newurl).netloc.lower():
            redirected.remove_header("Cookie")
            redirected.remove_header("Authorization")
            redirected.remove_header("Proxy-Authorization")
        return redirected

