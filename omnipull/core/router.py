"""URL-to-engine routing."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlsplit


def is_hls_manifest_url(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.path.lower().endswith((".m3u8", ".mpd")):
        return True
    decoded_target = unquote(f"{parsed.path}?{parsed.query}").lower()
    if "m3u8" in decoded_target or ".mpd" in decoded_target:
        return True
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        normalized_key = key.lower()
        normalized_value = value.lower()
        if normalized_key == "format" and normalized_value in {"m3u8", "mpd", "hls", "dash"}:
            return True
        if normalized_key == "mime" and normalized_value in {
            "application/vnd.apple.mpegurl",
            "application/x-mpegurl",
            "application/dash+xml",
        }:
            return True
    return False


def _host_matches(host: str, *domains: str) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


@dataclass(frozen=True)
class Route:
    engine: str
    reason: str
    # Media pages must never fall back to raw downloaders: those would save the
    # HTML page itself and report a successful download.
    fallbacks: tuple[str, ...] = ()


class URLRouter:
    def route(
        self, url: str, *, engine: str = "auto", is_manifest: bool = False
    ) -> Route:
        if url.lower().startswith("magnet:"):
            return Route("aria2c", "Magnet link")
        if is_manifest or is_hls_manifest_url(url):
            return Route("yt-dlp", "HLS or DASH manifest", ("ffmpeg",))
        if engine != "auto":
            supported = {
                "yt-dlp", "aria2c", "spotdl", "gallery-dl",
                "streamlink", "wget", "builtin", "ffmpeg",
            }
            if engine not in supported:
                raise ValueError(f"Unsupported engine: {engine}")
            return Route(engine, "Explicitly selected engine", ())
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path.lower()
        if _host_matches(host, "spotify.com"):
            return Route("spotdl", "Spotify URL")
        if _host_matches(host, "instagram.com", "flickr.com", "pixiv.net", "reddit.com"):
            return Route("gallery-dl", "Gallery or social media page", ("yt-dlp",))
        if _host_matches(
            host,
            "youtube.com", "youtu.be", "vimeo.com", "twitch.tv",
            "tiktok.com", "x.com", "twitter.com", "facebook.com",
            "soundcloud.com",
        ):
            return Route("yt-dlp", "Supported media page")
        if path.endswith((".torrent", ".metalink", ".meta4")):
            return Route("aria2c", "Torrent or Metalink file", ("builtin",))
        return Route("builtin", "Direct URL", ("aria2c", "wget"))

