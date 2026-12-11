"""URL-to-engine routing."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Route:
    engine: str
    reason: str
    fallbacks: tuple[str, ...] = ("aria2c", "wget", "builtin")


class URLRouter:
    def route(self, url: str, *, engine: str = "auto") -> Route:
        if engine != "auto":
            supported = {"yt-dlp", "aria2c", "spotdl", "gallery-dl", "streamlink", "wget", "builtin"}
            if engine not in supported:
                raise ValueError(f"Unsupported engine: {engine}")
            return Route(engine, "Explicitly selected engine", ())
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path.lower()
        if host in {"open.spotify.com", "spotify.com"} or host.endswith(".spotify.com"):
            return Route("spotdl", "Spotify URL")
        if any(path.endswith(suffix) for suffix in (".m3u8", ".mpd")):
            return Route("streamlink", "Streaming playlist")
        if any(host.endswith(domain) for domain in ("instagram.com", "flickr.com", "pixiv.net", "reddit.com")):
            return Route("gallery-dl", "Gallery or social media page")
        if any(host.endswith(domain) for domain in ("youtube.com", "youtu.be", "vimeo.com", "twitch.tv")):
            return Route("yt-dlp", "Supported media page")
        return Route("aria2c", "Direct URL", ("wget", "builtin"))

