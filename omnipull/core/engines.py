"""Engine adapters and resumable range-based HTTP transfers."""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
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
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlsplit

from .config import validate_download_url
from .router import is_hls_manifest_url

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
    handlers: list[urllib.request.BaseHandler] = [_SafeRedirectHandler()]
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
        control: DownloadControl | None = None,
        progress: ProgressCallback | None = None,
        chunk_progress: ChunkCallback | None = None,
    ) -> Path:
        validate_download_url(url)
        request_headers = validate_request_headers(headers)
        directory.mkdir(parents=True, exist_ok=True)
        manifest = is_manifest or is_hls_manifest_url(url)
        if manifest and engine not in {"yt-dlp", "ffmpeg"}:
            engine = "yt-dlp"
        if engine == "aria2c":
            return await self._download_aria2(
                url, directory, filename=filename, proxy=proxy, speed_limit=speed_limit,
                referer=referer, user_agent=user_agent, control=control, progress=progress, chunk_progress=chunk_progress,
            )
        marker_directory: tempfile.TemporaryDirectory | None = None
        wget_partial: Path | None = None
        if engine == "yt-dlp":
            marker_directory = tempfile.TemporaryDirectory(prefix="omnipull-")
            args = [
                "yt-dlp", "--ignore-config", "--no-playlist", "--continue",
                "--sponsorblock-remove", "all", "--embed-metadata", "-P", str(directory),
            ]
            if filename:
                template_name = media_stem(safe_filename(filename)) or "download"
                template = str(directory / template_name).replace("%", "%%")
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
                args.extend(["-N", "8"])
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
            args = ["gallery-dl", "--directory", str(directory), url]
            if proxy:
                args.extend(["--proxy", proxy])
        elif engine == "streamlink":
            args = ["streamlink", "--force", "-o", str(directory / safe_filename(filename or filename_from_url(url))), url, "best"]
            if proxy:
                args[1:1] = ["--http-proxy", proxy]
        elif engine == "wget":
            # Resume only our own partial file, never an unrelated finished file.
            wget_target = directory / safe_filename(filename or filename_from_url(url))
            wget_partial = wget_target.with_name(wget_target.name + ".wget.part")
            args = ["wget", "--continue", "--output-document", str(wget_partial), url]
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
            output_path = directory / f"{filename_stem}.{output_format}"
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
                "-movflags", "+faststart", str(output_path),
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
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        output = bytearray()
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
                self._report_engine_progress(engine, block, progress)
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
        sidecar_suffixes = {".part", ".temp"}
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

    @staticmethod
    def _report_engine_progress(
        engine: str, output: bytes, callback: ProgressCallback | None
    ) -> None:
        if not callback or engine != "yt-dlp":
            return
        text = output.decode("utf-8", "replace")
        match = re.search(
            r"\[download\]\s+(\d+(?:\.\d+)?)% of\s+~?([\d.]+)\s*([KMG]?i?B).*?at\s+([\d.]+)\s*([KMG]?i?B/s)",
            text,
        )
        if not match:
            return
        units = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3,
                 "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
        total = int(float(match.group(2)) * units.get(match.group(3), 1))
        speed = float(match.group(4)) * units.get(match.group(5).removesuffix("/s"), 1)
        callback(int(total * float(match.group(1)) / 100), total, speed)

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
        control: DownloadControl | None,
        progress: ProgressCallback | None,
        chunk_progress: ChunkCallback | None,
    ) -> Path:
        target = directory / safe_filename(filename or filename_from_url(url))
        # aria2 treats an existing file as partial data. Without its control file
        # the data is not ours, and continuing would corrupt it.
        if target.exists() and not aria2_control_file(target).exists():
            target = ChunkedHTTPDownloader._next_available(target)
        port = _unused_loopback_port()
        secret = secrets.token_urlsafe(24)
        args = [
            "aria2c", "--enable-rpc=true", "--rpc-listen-all=false",
            f"--rpc-listen-port={port}", f"--rpc-secret={secret}",
            "--console-log-level=warn", "--continue=true", "--max-connection-per-server=16",
            "--split=16",
        ]
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        endpoint = f"http://127.0.0.1:{port}/jsonrpc"
        token = f"token:{secret}"
        try:
            await self._wait_aria2(endpoint, token, process)
            options = {
                "dir": str(directory),
                "continue": "true",
                "max-connection-per-server": "16",
                "split": "16",
                "allow-overwrite": "false",
                "auto-file-renaming": "true",
            }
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
            gid = await self._aria2_call(endpoint, token, "aria2.addUri", [[url], options])
            while True:
                if control and control.paused:
                    await self._aria2_call(endpoint, token, "aria2.pause", [gid])
                    await self._stop_aria2(process, endpoint, token)
                    raise DownloadPaused("Download paused; aria2 control data is preserved")
                state = await self._aria2_call(
                    endpoint, token, "aria2.tellStatus",
                    [gid, ["status", "totalLength", "completedLength", "downloadSpeed",
                           "connections", "numPieces", "bitfield", "errorMessage", "files"]],
                )
                total = int(state.get("totalLength", 0))
                completed = int(state.get("completedLength", 0))
                speed = float(state.get("downloadSpeed", 0))
                if progress:
                    progress(completed, total, speed)
                if chunk_progress:
                    _report_aria2_chunks(state, chunk_progress)
                if state.get("status") == "complete":
                    break
                if state.get("status") in {"error", "removed"}:
                    raise EngineError(state.get("errorMessage") or f"aria2 status: {state.get('status')}")
                await asyncio.sleep(0.35)
            await self._stop_aria2(process, endpoint, token)
            for entry in state.get("files") or []:
                if entry.get("path") and Path(entry["path"]).is_file():
                    return Path(entry["path"])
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
    connections = int(state.get("connections", 0))
    total = int(state.get("totalLength", 0))
    completed = int(state.get("completedLength", 0))
    speed = float(state.get("downloadSpeed", 0))
    for index in range(count):
        begin = index * pieces // count if pieces else 0
        end = (index + 1) * pieces // count if pieces else 0
        group = bits[begin:end] if bits else ""
        if group and all(bit == "1" for bit in group):
            status, received = "completed", total * (index + 1) // count
        elif any(bit == "1" for bit in group) or index < connections:
            status, received = "downloading", min(completed, total * (index + 1) // count)
        else:
            status, received = "connecting", 0
        callback(index, status, received, total * (index + 1) // count if total else 0,
                 speed / max(connections, 1), status == "completed")


def _block_size(speed_limit: int, connections: int) -> int:
    if speed_limit <= 0:
        return 256 * 1024
    return max(4096, min(256 * 1024, speed_limit // (connections * 2)))


class ChunkedHTTPDownloader:
    def __init__(self, *, segments: int = 16, timeout: int = 30, user_agent: str = "OmniPull/1.0.0") -> None:
        self.segments = max(1, min(64, segments))
        self.timeout = timeout
        self.user_agent = user_agent

    def _opener(self, proxy: str | None) -> urllib.request.OpenerDirector:
        return build_url_opener(proxy)

    def download(
        self,
        url: str,
        directory: Path,
        *,
        filename: str | None = None,
        proxy: str | None = None,
        headers: dict[str, str] | None = None,
        speed_limit: int = 0,
        progress: ProgressCallback | None = None,
        chunk_progress: ChunkCallback | None = None,
        state_callback: StateCallback | None = None,
        resume_state: dict | None = None,
        control: DownloadControl | None = None,
    ) -> Path:
        validate_download_url(url)
        directory.mkdir(parents=True, exist_ok=True)
        opener = self._opener(proxy)
        request_headers = {"User-Agent": self.user_agent}
        request_headers.update(validate_request_headers(headers))
        probe = urllib.request.Request(url, headers=request_headers, method="HEAD")
        total = 0
        etag = ""
        ranges = False
        try:
            with opener.open(probe, timeout=self.timeout) as response:
                total = int(response.headers.get("Content-Length", "0"))
                etag = response.headers.get("ETag", "") or response.headers.get("Last-Modified", "")
                ranges = "bytes" in response.headers.get("Accept-Ranges", "").lower()
                disposition = response.headers.get("Content-Disposition", "")
                match = re.search(r'filename\*?=(?:UTF-8\'\')?["]?([^";]+)', disposition, re.I)
                remote_name = unquote(match.group(1).strip('"')) if match else filename_from_url(response.geturl())
        except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
            remote_name = filename_from_url(url)

        target = directory / safe_filename(filename or remote_name)
        if target.exists():
            target = self._next_available(target)
        part_dir = target.with_name(target.name + ".parts")
        single_part = target.with_name(target.name + ".part")
        old_etag = str((resume_state or {}).get("etag") or "")
        has_partial_data = part_dir.exists() or single_part.exists()
        if has_partial_data and (not etag or old_etag != etag):
            shutil.rmtree(part_dir, ignore_errors=True)
            single_part.unlink(missing_ok=True)
            resume_state = None
        self._persist_state(state_callback, etag, ranges, total, [])

        if total > 0 and ranges and total >= 2 * 1024 * 1024 and self.segments > 1:
            return self._download_ranges(
                url, target, total, etag, opener, request_headers, part_dir,
                speed_limit, progress, chunk_progress, state_callback, control,
            )
        return self._download_single(
            url, target, total, etag, ranges, opener, request_headers, single_part,
            speed_limit, progress, chunk_progress, state_callback, control,
        )

    def _download_ranges(
        self,
        url: str,
        target: Path,
        total: int,
        etag: str,
        opener: urllib.request.OpenerDirector,
        headers: dict[str, str],
        part_dir: Path,
        speed_limit: int,
        progress: ProgressCallback | None,
        chunk_progress: ChunkCallback | None,
        state_callback: StateCallback | None,
        control: DownloadControl | None,
    ) -> Path:
        count = min(self.segments, 32, total)
        # Part files are only reusable with identical segment boundaries.
        layout = json.dumps({"total": total, "count": count, "etag": etag})
        layout_file = part_dir / "layout.json"
        if part_dir.exists() and (
            not layout_file.is_file()
            or layout_file.read_text(encoding="utf-8") != layout
        ):
            shutil.rmtree(part_dir)
        part_dir.mkdir(parents=True, exist_ok=True)
        layout_file.write_text(layout, encoding="utf-8")
        lock = threading.Lock()
        received = [sum(min((part_dir / f"{index}.part").stat().st_size,
                            total * (index + 1) // count - total * index // count)
                        for index in range(count) if (part_dir / f"{index}.part").exists())]
        resumed_bytes = received[0]
        block_size = _block_size(speed_limit, count)
        started = time.monotonic()
        stopped = threading.Event()
        chunk_states = [
            {"status": "pending", "received": 0, "total": 0, "speed": 0.0, "verified": False}
            for _ in range(count)
        ]

        def report(index: int, state: str, done: int, expected: int, speed: float, verified=False) -> None:
            with lock:
                chunk_states[index] = {
                    "status": state, "received": done, "total": expected,
                    "speed": speed, "verified": verified,
                }
                snapshot = [dict(chunk) for chunk in chunk_states]
            self._persist_state(state_callback, etag, True, total, snapshot, received[0])
            if chunk_progress:
                chunk_progress(index, state, done, expected, speed, verified)

        def fetch(index: int) -> Path:
            if control:
                control.check()
            if stopped.is_set():
                raise EngineError("Segment transfer stopped after another segment failed")
            start = total * index // count
            end = total * (index + 1) // count - 1
            part = part_dir / f"{index}.part"
            existing = min(part.stat().st_size, end - start + 1) if part.exists() else 0
            if existing >= end - start + 1:
                report(index, "completed", existing, end - start + 1, 0.0, True)
                return part
            range_start = start + existing
            request_headers = {**headers, "Range": f"bytes={range_start}-{end}"}
            if etag:
                request_headers["If-Range"] = etag
            report(index, "connecting", existing, end - start + 1, 0.0)
            request = urllib.request.Request(url, headers=request_headers)
            try:
                with opener.open(request, timeout=self.timeout) as response:
                    if response.status != 206:
                        raise EngineError("Server stopped honoring byte-range requests")
                    content_range = response.headers.get("Content-Range", "")
                    expected = f"bytes {range_start}-{end}/{total}"
                    if content_range != expected:
                        raise EngineError("Server returned an invalid byte range")
                    mode = "ab" if existing else "wb"
                    with part.open(mode) as stream:
                        while True:
                            if control:
                                control.check()
                            if stopped.is_set():
                                raise EngineError("Segment transfer stopped after another segment failed")
                            block = response.read(block_size)
                            if not block:
                                break
                            stream.write(block)
                            with lock:
                                received[0] += len(block)
                                current_received = received[0]
                            byte_count = part.stat().st_size
                            session_bytes = current_received - resumed_bytes
                            speed = session_bytes / max(time.monotonic() - started, 0.001)
                            report(index, "downloading", byte_count, end - start + 1, speed)
                            if progress:
                                progress(current_received, total, speed)
                            self._throttle(started, speed_limit, session_bytes, control)
                expected_size = end - start + 1
                if part.stat().st_size != expected_size:
                    raise EngineError(f"Segment {index + 1} ended before all bytes arrived")
                report(index, "completed", expected_size, expected_size,
                       expected_size / max(time.monotonic() - started, 0.001), True)
                return part
            except DownloadPaused:
                stopped.set()
                raise
            except Exception as exc:
                stopped.set()
                if control and control.paused:
                    raise DownloadPaused("Download paused; partial data is preserved") from exc
                raise

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
                parts = list(pool.map(fetch, range(count)))
            assembled = target.with_name(target.name + ".assemble")
            with assembled.open("wb") as output:
                for part in parts:
                    with part.open("rb") as source:
                        shutil.copyfileobj(source, output)
            if assembled.stat().st_size != total:
                assembled.unlink(missing_ok=True)
                raise EngineError("Downloaded file size does not match the server's content length")
            assembled.replace(target)
            shutil.rmtree(part_dir, ignore_errors=True)
            return target
        except Exception as exc:
            stopped.set()
            if control and control.paused:
                raise DownloadPaused("Download paused; partial data is preserved") from exc
            raise

    def _download_single(
        self,
        url: str,
        target: Path,
        total: int,
        etag: str,
        ranges: bool,
        opener: urllib.request.OpenerDirector,
        headers: dict[str, str],
        part: Path,
        speed_limit: int,
        progress: ProgressCallback | None,
        chunk_progress: ChunkCallback | None,
        state_callback: StateCallback | None,
        control: DownloadControl | None,
    ) -> Path:
        existing = part.stat().st_size if part.exists() and ranges else 0
        request_headers = dict(headers)
        if existing:
            request_headers["Range"] = f"bytes={existing}-"
            if etag:
                request_headers["If-Range"] = etag
        if chunk_progress:
            chunk_progress(0, "connecting", existing, total, 0.0, False)
        request = urllib.request.Request(url, headers=request_headers)
        started = time.monotonic()
        mode = "wb"
        with opener.open(request, timeout=self.timeout) as response:
            if existing and response.status == 206:
                content_range = response.headers.get("Content-Range", "")
                if not content_range.startswith(f"bytes {existing}-"):
                    raise EngineError("Server returned an invalid resume range")
                mode = "ab"
                range_match = re.search(r"/(\d+)$", content_range)
                if range_match:
                    total = int(range_match.group(1))
            else:
                existing = 0
                total = int(response.headers.get("Content-Length", total))
            self._persist_state(state_callback, etag, ranges, total, [
                {"status": "downloading", "received": existing, "total": total,
                 "speed": 0.0, "verified": False}
            ], existing)
            received = existing
            block_size = _block_size(speed_limit, 1)
            with part.open(mode) as output:
                while True:
                    if control:
                        control.check()
                    block = response.read(block_size)
                    if not block:
                        break
                    output.write(block)
                    received += len(block)
                    session_bytes = received - existing
                    speed = session_bytes / max(time.monotonic() - started, 0.001)
                    if progress:
                        progress(received, total, speed)
                    if chunk_progress:
                        chunk_progress(0, "downloading", received, total, speed, False)
                    self._persist_state(state_callback, etag, ranges, total, [
                        {"status": "downloading", "received": received, "total": total,
                         "speed": speed, "verified": False}
                    ], received)
                    self._throttle(started, speed_limit, session_bytes, control)
        if total and part.stat().st_size != total:
            raise EngineError("Downloaded file size does not match the server's content length")
        part.replace(target)
        if chunk_progress:
            chunk_progress(0, "completed", received, total, received / max(time.monotonic() - started, 0.001), True)
        return target

    @staticmethod
    def _persist_state(
        callback: StateCallback | None,
        etag: str,
        ranges: bool,
        total: int,
        chunks: list[dict],
        received: int = 0,
    ) -> None:
        if callback:
            callback({
                "etag": etag,
                "accept_ranges": ranges,
                "total_bytes": total,
                "bytes_received": received or sum(int(chunk.get("received", 0)) for chunk in chunks),
                "resume_supported": ranges,
                "segment_count": len(chunks),
                "chunk_map": chunks,
            })

    @staticmethod
    def _throttle(
        started: float, limit: int, received: int, control: DownloadControl | None = None
    ) -> None:
        while limit > 0:
            delay = received / limit - (time.monotonic() - started)
            if delay <= 0:
                return
            if control:
                control.check()
            time.sleep(min(delay, 0.25))

    @staticmethod
    def _next_available(path: Path) -> Path:
        for index in range(1, 10000):
            candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
            if not candidate.exists():
                return candidate
        raise EngineError(f"Could not find an available filename for {path.name}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_download_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and urlsplit(req.full_url).netloc.lower() != urlsplit(newurl).netloc.lower():
            redirected.remove_header("Cookie")
            redirected.remove_header("Authorization")
            redirected.remove_header("Proxy-Authorization")
        return redirected

