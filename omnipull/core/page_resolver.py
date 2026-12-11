"""Discover normally accessible downloadable assets from a web page."""

from __future__ import annotations

import asyncio
import email.message
import re
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, cast
from urllib.parse import unquote, urljoin, urlsplit

from .config import category_for, validate_download_url
from .engines import build_url_opener, filename_from_url, safe_filename
from .router import is_hls_manifest_url

FILE_TYPE_FILTERS: dict[str, set[str]] = {
    "All": set(),
    "Video": {"Video"},
    "Audio": {"Music"},
    "Images": {"Images"},
    "Documents": {"Documents"},
    "Software and archives": {"Software", "Compressed", "Torrents"},
}
SEGMENT_SUFFIXES = {".ts", ".m4s", ".aac", ".vtt"}
MIN_MEDIA_SIZE = 15 * 1024
MAX_PAGE_BYTES = 8 * 1024 * 1024
MANIFEST_MIME_TYPES = {
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "application/dash+xml",
    "audio/mpegurl",
    "audio/x-mpegurl",
}


def _empty_headers() -> dict[str, str]:
    return {}


def _mask_proxy_text(message: str, proxy: str | None) -> str:
    return message.replace(proxy, "configured proxy") if proxy else message


def _clean_page_title(value: str) -> str:
    return re.sub(
        r"\s*-\s*YouTube(?:\s+Music)?\s*$",
        "",
        value.strip(),
        flags=re.IGNORECASE,
    )[:512]


@dataclass(frozen=True)
class ResolvedAsset:
    url: str
    title: str
    filename: str
    category: str
    mime_type: str = ""
    size_bytes: int = 0
    referer: str = ""
    user_agent: str = ""
    request_headers: dict[str, str] = field(default_factory=_empty_headers)
    is_manifest: bool = False


@dataclass(frozen=True)
class PageResolution:
    page_title: str
    assets: list[ResolvedAsset]
    warning: str = ""


class _PageAssetParser(HTMLParser):
    ATTRIBUTES = {"src", "href", "poster", "data-src", "data-url"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del tag
        for name, value in attrs:
            if not value:
                continue
            if name.lower() in self.ATTRIBUTES:
                self.urls.append(value.strip())
            elif name.lower() == "srcset":
                self.urls.extend(
                    entry.strip().split()[0]
                    for entry in value.split(",")
                    if entry.strip()
                )


def _asset_category(url: str, mime_type: str, filename: str | None = None) -> str:
    path = (filename or urlsplit(url).path).lower()
    if path.endswith((".m3u8", ".mpd")) or _is_manifest(url, mime_type):
        return "Video"
    category = category_for(Path(path).name or filename_from_url(url))
    mime = mime_type.split(";", 1)[0].strip().lower()
    if mime.startswith("video/"):
        return "Video"
    if mime.startswith("audio/"):
        return "Music"
    if mime.startswith("image/"):
        return "Images"
    if mime in {"application/zip", "application/x-7z-compressed", "application/x-rar-compressed"}:
        return "Compressed"
    return category


def _filename_from_headers(url: str, headers: dict[str, str]) -> str:
    disposition = headers.get("content-disposition", "")
    message = email.message.Message()
    message["content-disposition"] = disposition
    filename = message.get_filename()
    if filename:
        return safe_filename(unquote(filename))
    return safe_filename(filename_from_url(url))


def _is_downloadable(
    url: str, mime_type: str = "", filename: str | None = None
) -> bool:
    path = (filename or urlsplit(url).path).lower()
    suffix = Path(path).suffix
    if suffix in SEGMENT_SUFFIXES:
        return False
    if suffix in {".m3u8", ".mpd"} or _is_manifest(url, mime_type):
        return True
    category = _asset_category(url, mime_type, filename)
    if category != "Documents" or suffix in {".pdf", ".epub", ".doc", ".docx", ".odt", ".txt"}:
        return True
    return mime_type.lower().startswith((
        "video/", "audio/", "image/", "application/zip",
        "application/x-7z-compressed", "application/x-rar-compressed",
        "application/pdf", "application/epub+zip", "application/msword",
        "application/vnd.openxmlformats-officedocument",
    ))


def _is_manifest(url: str, mime_type: str = "") -> bool:
    return is_hls_manifest_url(url) or mime_type.split(";", 1)[0].strip().lower() in MANIFEST_MIME_TYPES


def _matches_filter(asset: ResolvedAsset, file_type: str) -> bool:
    categories = FILE_TYPE_FILTERS.get(file_type)
    return not categories or asset.category in categories


def _browser_executable() -> str | None:
    for candidate in (
        "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
        "chrome", "msedge",
    ):
        executable = shutil.which(candidate)
        if executable:
            return executable
    return None


class PageResolver:
    """Use a system browser when available, otherwise parse ordinary page HTML."""

    def __init__(self, proxy: str | None = None) -> None:
        self.proxy = proxy

    async def scan(
        self,
        page_url: str,
        *,
        file_type: str = "All",
        progress: Callable[[str], None] | None = None,
    ) -> PageResolution:
        page_url = validate_download_url(page_url)
        warning = ""
        if progress:
            progress("Opening page")
        try:
            result = await self._scan_with_browser(page_url, file_type, progress)
            if result.assets:
                return result
            warning = "No downloadable assets were exposed by the rendered page."
        except (ImportError, OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
            warning = (
                "Browser discovery unavailable: "
                f"{_mask_proxy_text(str(exc), self.proxy)}"
            )

        if progress:
            progress("Reading accessible page HTML")
        fallback = await asyncio.to_thread(self._scan_html, page_url, file_type)
        return PageResolution(
            page_title=fallback.page_title,
            assets=fallback.assets,
            warning="; ".join(
                _mask_proxy_text(value, self.proxy)
                for value in (warning, fallback.warning)
                if value
            ),
        )

    async def _scan_with_browser(
        self,
        page_url: str,
        file_type: str,
        progress: Callable[[str], None] | None,
    ) -> PageResolution:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright

        executable = _browser_executable()
        if not executable:
            raise RuntimeError("No system Chromium-compatible browser was found")
        parsed_proxy = urlsplit(self.proxy or "")
        proxy_options = None
        if self.proxy:
            scheme = "socks5" if parsed_proxy.scheme.lower() == "socks5h" else parsed_proxy.scheme
            proxy_options = {
                "server": f"{scheme}://{parsed_proxy.hostname}:{parsed_proxy.port or (1080 if scheme.startswith('socks') else 8080)}"
            }
            if parsed_proxy.username:
                from urllib.parse import unquote
                proxy_options["username"] = unquote(parsed_proxy.username)
            if parsed_proxy.password:
                from urllib.parse import unquote
                proxy_options["password"] = unquote(parsed_proxy.password)

        assets: dict[str, ResolvedAsset] = {}
        pending: set[asyncio.Task[None]] = set()
        page_title = ""
        user_agent = "Mozilla/5.0 OmniPull Page Grabber"

        async def scan_response(response: Any) -> None:
            nonlocal user_agent
            try:
                if response.status >= 400:
                    return
                headers: dict[str, str] = {
                    key.lower(): str(value) for key, value in response.headers.items()
                }
                mime = headers.get("content-type", "").split(";", 1)[0].lower()
                url: str = str(response.url)
                try:
                    await asyncio.to_thread(validate_download_url, url)
                except ValueError:
                    return
                filename = _filename_from_headers(url, headers)
                if not _is_downloadable(url, mime, filename):
                    return
                try:
                    browser_headers: dict[str, str] = (
                        await response.request.all_headers()
                    )
                    user_agent = str(browser_headers.get("user-agent") or user_agent)
                except PlaywrightError:
                    browser_headers = {}
                is_manifest = _is_manifest(url, mime)
                if not is_manifest:
                    length = int(headers.get("content-length", "0") or 0)
                    if length and length < MIN_MEDIA_SIZE and (
                        mime.startswith(("video/", "audio/")) or Path(urlsplit(url).path).suffix.lower() in {
                            ".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".flac"
                        }
                    ):
                        return
                category = _asset_category(url, mime, filename)
                request_headers: dict[str, str] = {}
                if page_url:
                    request_headers["Referer"] = page_url
                if user_agent:
                    request_headers["User-Agent"] = user_agent
                asset = ResolvedAsset(
                    url=url,
                    title=Path(filename).stem,
                    filename=filename,
                    category=category,
                    mime_type=mime,
                    size_bytes=max(0, int(headers.get("content-length", "0") or 0)),
                    referer=page_url,
                    user_agent=user_agent,
                    request_headers=request_headers,
                    is_manifest=is_manifest,
                )
                assets[url] = asset
            except (TypeError, ValueError, OSError):
                return

        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    executable_path=executable,
                    headless=True,
                    proxy=cast(Any, proxy_options),
                )
                context = await browser.new_context()
                page = await context.new_page()

                async def guard_request(route: Any) -> None:
                    request_url = route.request.url
                    if request_url.startswith(("http://", "https://")):
                        try:
                            await asyncio.to_thread(validate_download_url, request_url)
                        except ValueError:
                            await route.abort()
                            return
                    await route.continue_()

                await page.route("**/*", guard_request)

                def on_response(response: Any) -> None:
                    task = asyncio.create_task(scan_response(response))
                    pending.add(task)
                    task.add_done_callback(pending.discard)

                page.on("response", on_response)
                try:
                    await page.goto(page_url, wait_until="domcontentloaded", timeout=20000)
                except PlaywrightError:
                    if not page.url.startswith(("http://", "https://")):
                        raise
                await page.wait_for_timeout(1200)
                if progress:
                    progress("Inspecting rendered media and links")
                for _ in range(5):
                    await page.evaluate("window.scrollBy(0, Math.max(400, innerHeight * 0.8))")
                    await page.wait_for_timeout(450)
                extracted: dict[str, Any] = await page.evaluate("""() => {
                    const urls = [];
                    const visited = new Set();
                    const inspect = root => {
                      if (!root || visited.has(root)) return;
                      visited.add(root);
                      for (const element of root.querySelectorAll(
                        'video, audio, source, a[href], img, iframe, object, embed'
                      )) {
                        for (const name of ['src', 'href', 'poster', 'data-src', 'data-url']) {
                          const value = element.getAttribute(name);
                          if (value) urls.push(value);
                        }
                        const srcset = element.getAttribute('srcset');
                        if (srcset) urls.push(...srcset.split(',').map(item => item.trim().split(/\\s+/)[0]));
                        if (element.shadowRoot) inspect(element.shadowRoot);
                      }
                    };
                    inspect(document);
                    return { title: document.title, urls };
                }""")
                page_title = _clean_page_title(str(extracted.get("title") or ""))
                raw_urls_value = extracted.get("urls", [])
                raw_urls: list[object] = (
                    cast(list[object], raw_urls_value)
                    if isinstance(raw_urls_value, list)
                    else []
                )
                for raw_url in raw_urls:
                    if not isinstance(raw_url, str):
                        continue
                    resolved = urljoin(page_url, raw_url)
                    if not resolved.startswith(("http://", "https://")):
                        continue
                    if not _is_downloadable(resolved):
                        continue
                    try:
                        validate_download_url(resolved)
                    except ValueError:
                        continue
                    if resolved not in assets:
                        filename = safe_filename(filename_from_url(resolved))
                        category = _asset_category(resolved, "")
                        request_headers = {"Referer": page_url, "User-Agent": user_agent}
                        assets[resolved] = ResolvedAsset(
                            url=resolved,
                            title=Path(filename).stem,
                            filename=filename,
                            category=category,
                            referer=page_url,
                            user_agent=user_agent,
                            request_headers=request_headers,
                            is_manifest=_is_manifest(resolved),
                        )
                await asyncio.gather(*tuple(pending), return_exceptions=True)
                cookies: Any = await context.cookies()
                for url, asset in tuple(assets.items()):
                    matching: list[str] = []
                    parsed_url = urlsplit(url)
                    host = (parsed_url.hostname or "").lower()
                    path = parsed_url.path or "/"
                    for cookie in cookies:
                        name = cookie.get("name")
                        value = cookie.get("value")
                        if not isinstance(name, str) or not isinstance(value, str):
                            continue
                        domain = str(cookie.get("domain") or "").lstrip(".").lower()
                        cookie_path = str(cookie.get("path") or "/")
                        if (
                            (host == domain or host.endswith(f".{domain}"))
                            and path.startswith(cookie_path)
                            and (not bool(cookie.get("secure")) or parsed_url.scheme == "https")
                        ):
                            matching.append(f"{name}={value}")
                    if matching:
                        headers = dict(asset.request_headers)
                        headers["Cookie"] = "; ".join(matching)
                        assets[url] = replace(asset, request_headers=headers)
                await context.close()
                await browser.close()
        except PlaywrightError as exc:
            raise RuntimeError(str(exc)) from exc

        filtered = [asset for asset in assets.values() if _matches_filter(asset, file_type)]
        return PageResolution(page_title, _deduplicate_assets(filtered))

    def _scan_html(self, page_url: str, file_type: str) -> PageResolution:
        opener = build_url_opener(self.proxy)
        request = urllib.request.Request(
            page_url,
            headers={"User-Agent": "Mozilla/5.0 OmniPull Page Grabber"},
        )
        try:
            with opener.open(request, timeout=15) as response:
                content_type = response.headers.get("Content-Type", "").lower()
                if "html" not in content_type and content_type:
                    raise ValueError("The page did not return HTML")
                data = response.read(MAX_PAGE_BYTES + 1)
                if len(data) > MAX_PAGE_BYTES:
                    raise ValueError("Page HTML exceeded the 8 MiB scan limit")
                page_url = response.geturl()
        except (OSError, urllib.error.URLError, ValueError) as exc:
            return PageResolution("", [], f"Could not read page HTML: {exc}")

        parser = _PageAssetParser()
        parser.feed(data.decode("utf-8", "replace"))
        user_agent = "Mozilla/5.0 OmniPull Page Grabber"
        assets: list[ResolvedAsset] = []
        seen: set[str] = set()
        for raw_url in parser.urls:
            resolved = urljoin(page_url, raw_url)
            if not resolved.startswith(("http://", "https://")) or resolved in seen:
                continue
            seen.add(resolved)
            if not _is_downloadable(resolved):
                continue
            try:
                validate_download_url(resolved)
            except ValueError:
                continue
            filename = safe_filename(filename_from_url(resolved))
            asset = ResolvedAsset(
                url=resolved,
                title=Path(filename).stem,
                filename=filename,
                category=_asset_category(resolved, ""),
                referer=page_url,
                user_agent=user_agent,
                request_headers={"Referer": page_url, "User-Agent": user_agent},
                is_manifest=_is_manifest(resolved),
            )
            if _matches_filter(asset, file_type):
                assets.append(asset)
        title_match = _extract_page_title(data.decode("utf-8", "replace"))
        return PageResolution(title_match, _deduplicate_assets(assets))


def _deduplicate_assets(assets: list[ResolvedAsset]) -> list[ResolvedAsset]:
    unique: dict[str, ResolvedAsset] = {}
    for asset in assets:
        existing = unique.get(asset.url)
        if existing is None or asset.size_bytes > existing.size_bytes:
            unique[asset.url] = asset
    return sorted(unique.values(), key=lambda asset: (asset.category, asset.filename.lower()))


def _extract_page_title(html: str) -> str:
    class TitleParser(HTMLParser):
        in_title = False
        title = ""

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            del attrs
            if tag.lower() == "title":
                self.in_title = True

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() == "title":
                self.in_title = False

        def handle_data(self, data: str) -> None:
            if self.in_title:
                self.title += data

    parser = TitleParser()
    parser.feed(html)
    return _clean_page_title(parser.title)
