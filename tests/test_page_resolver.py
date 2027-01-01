import asyncio

import pytest

from omnipull.core.config import AppConfig, ConfigStore
from omnipull.core.page_resolver import (
    _PageAssetParser,
    _asset_category,
    _is_downloadable,
    PageResolver,
)
from omnipull.core.queue_manager import QueueManager


def test_proxy_settings_quote_credentials_and_mask_password():
    config = AppConfig(
        proxy_enabled=True,
        proxy_type="socks5h",
        proxy_host="127.0.0.1",
        proxy_port=9050,
        proxy_username="user@name",
        proxy_password="p:ss",
    )

    assert config.get_proxy_url() == "socks5h://user%40name:p%3Ass@127.0.0.1:9050"
    assert config.get_masked_proxy_url() == "socks5h://****:****@127.0.0.1:9050"


def test_proxy_settings_validation_rejects_header_injection():
    config = AppConfig(proxy_enabled=True, proxy_host="proxy.example\nHost:evil")

    with pytest.raises(ValueError, match="invalid characters"):
        ConfigStore.validate(config)


def test_page_asset_parser_finds_resources_and_filters_stream_segments():
    parser = _PageAssetParser()
    parser.feed(
        '<video poster="/cover.jpg"><source src="/master.m3u8">'
        '<a href="/manual.pdf">manual</a><source src="/seg-12.m4s"></video>'
    )

    urls = set(parser.urls)
    assert {"/cover.jpg", "/master.m3u8", "/manual.pdf", "/seg-12.m4s"} <= urls
    assert _is_downloadable("https://cdn.example/master.m3u8")
    assert _is_downloadable(
        "https://cdn.example/manifest?id=1", "application/vnd.apple.mpegurl"
    )
    assert not _is_downloadable("https://cdn.example/seg-12.m4s")
    assert not _is_downloadable("https://cdn.example/audio.aac")
    assert _asset_category("https://cdn.example/master.m3u8", "") == "Video"


def test_html_fallback_returns_typed_assets_and_page_headers(monkeypatch):
    class FakeResponse:
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return (
                b"<title>Page title</title><video><source src='/movie.mp4'>"
                b"<source src='/manifest.m3u8'><source src='/seg-1.ts'>"
                b"</video><a href='/report.pdf'>Report</a>"
            )

        def geturl(self):
            return "https://example.org/page"

    class FakeOpener:
        def open(self, _request, timeout):
            assert timeout == 15
            return FakeResponse()

    monkeypatch.setattr(
        "omnipull.core.page_resolver.validate_download_url", lambda value: value
    )
    monkeypatch.setattr(
        "omnipull.core.page_resolver.build_url_opener", lambda _proxy: FakeOpener()
    )

    resolution = PageResolver()._scan_html("https://example.org/page", "All")

    assert resolution.page_title == "Page title"
    assert {asset.filename for asset in resolution.assets} == {
        "movie.mp4", "manifest.m3u8", "report.pdf",
    }
    manifest = next(asset for asset in resolution.assets if asset.is_manifest)
    assert manifest.category == "Video"
    assert manifest.request_headers["Referer"] == "https://example.org/page"


def test_page_grabber_request_headers_are_transient_and_expire_on_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "omnipull.core.queue_manager.validate_download_url", lambda value: value
    )
    config = AppConfig(database_path=str(tmp_path / "queue.sqlite3"))
    manager = QueueManager(config.database_path, config)
    identifier = manager.enqueue(
        "https://cdn.example/video.mp4",
        filename="video.mp4",
        request_headers={"Cookie": "session=secret"},
    )

    item = manager.list()[0]
    assert item["headers_required"] == 1
    assert "session=secret" not in repr(item)
    assert manager._request_headers[identifier] == {"Cookie": "session=secret"}

    restarted = QueueManager(config.database_path, config)
    with pytest.raises(RuntimeError, match="session headers are no longer available"):
        asyncio.run(restarted.run_next())
    assert restarted.list()[0]["status"] == "failed"


def test_builtin_queue_download_receives_browser_headers(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "omnipull.core.queue_manager.validate_download_url", lambda value: value
    )
    config = AppConfig(
        database_path=str(tmp_path / "queue.sqlite3"),
        download_directory=str(tmp_path / "downloads"),
    )
    manager = QueueManager(config.database_path, config)
    received = {}

    class FakeDownloader:
        def download(self, _url, directory, *, filename, **kwargs):
            received.update(kwargs)
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / filename
            target.write_bytes(b"downloaded")
            return target

    manager.http = FakeDownloader()
    manager.enqueue(
        "https://cdn.example/file.mp4",
        filename="file.mp4",
        engine="builtin",
        request_headers={
            "Cookie": "session=secret",
            "Referer": "https://example.org/page",
        },
    )

    result = asyncio.run(manager.run_next())

    assert result["status"] == "completed"
    assert received["headers"] == {
        "Cookie": "session=secret",
        "Referer": "https://example.org/page",
    }


def test_socks5h_direct_urls_use_builtin_downloader_but_manifests_use_ytdlp(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "omnipull.core.queue_manager.validate_download_url", lambda value, **_options: value
    )
    config = AppConfig(
        database_path=str(tmp_path / "queue.sqlite3"),
        proxy_enabled=True,
        proxy_type="socks5h",
    )
    manager = QueueManager(config.database_path, config)

    direct_id = manager.enqueue("https://cdn.example/video.mp4")
    manifest_id = manager.enqueue("https://cdn.example/master.m3u8")
    items = {item["id"]: item for item in manager.list()}

    assert items[direct_id]["engine"] == "builtin"
    assert items[manifest_id]["engine"] == "yt-dlp"
