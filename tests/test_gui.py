"""Tests against a real, offscreen main window."""

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QProgressBar

from omnipull.core import queue_manager as queue_module
from omnipull.core.config import AppConfig
from omnipull.core.i18n import I18nManager
from omnipull.core.queue_manager import QueueManager
from omnipull.gui import app as app_module
from omnipull.gui.download_dialog import DownloadConfirmDialog
from omnipull.gui.theme import APP_STYLESHEET


def process(seconds=0.05):
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec()


@pytest.fixture(params=["ar", "en"])
def window(request, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(queue_module, "validate_download_url", lambda value: value)
    application = QApplication.instance() or QApplication([])
    application.setStyleSheet(APP_STYLESHEET)
    config = AppConfig(
        database_path=str(tmp_path / "queue.sqlite3"),
        download_directory=str(tmp_path), rpc_port=49797, language=request.param,
    )
    instance = app_module.OmniPullWindow(config=config, i18n=I18nManager(request.param))
    instance.show()
    process()
    yield instance
    instance.close()


def add_completed(window, name, *, exists=True):
    identifier = window.manager.enqueue(f"https://example.org/{name}", filename=name)
    with window.manager._connect() as db:
        db.execute(
            "UPDATE downloads SET status='completed',destination=? WHERE id=?",
            (window.config.download_directory, identifier),
        )
    if exists:
        with open(os.path.join(window.config.download_directory, name), "wb") as output:
            output.write(b"data")
    window.refresh()
    return identifier


def test_double_click_opens_the_existing_file(window, monkeypatch):
    opened = []
    monkeypatch.setattr(
        app_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True
    )
    add_completed(window, "first.mkv")
    add_completed(window, "فيديو عربي ؟.mkv")
    window._open_file_on_double_click(window.download_table.item(1, 0))
    assert [os.path.basename(path) for path in opened] == ["فيديو عربي ؟.mkv"]


def test_right_click_shows_an_enabled_menu(window, monkeypatch):
    shown = []

    class RecordingMenu(QMenu):
        def exec(self, *_args):
            shown.append([action.text() for action in self.actions() if action.isEnabled()])

    monkeypatch.setattr(app_module, "QMenu", RecordingMenu)
    add_completed(window, "file.zip")
    cell = window.download_table.visualItemRect(window.download_table.item(0, 0))
    window.download_table.customContextMenuRequested.emit(cell.center())
    assert window.i18n.t("context_menu.open_file") in shown[0]
    assert window.i18n.t("context_menu.redownload") in shown[0]


def test_moved_file_offers_to_download_again(window, monkeypatch):
    identifier = add_completed(window, "gone.zip", exists=False)
    started = []
    monkeypatch.setattr(window, "start_queue", lambda: started.append(True))

    class AcceptingBox(QMessageBox):
        def exec(self):
            return 0

        def clickedButton(self):
            return next(
                button for button in self.buttons()
                if self.buttonRole(button) == QMessageBox.ButtonRole.AcceptRole
            )

    monkeypatch.setattr(app_module, "QMessageBox", AcceptingBox)
    window._open_file_on_double_click(window.download_table.item(0, 0))
    assert started == [True]
    item = window.manager.list()[0]
    assert (item["id"], item["status"], item["start_requested"]) == (identifier, "queued", 1)


def test_progress_bar_appears_and_final_state_is_shown(window, monkeypatch):
    window.manager.enqueue("https://example.org/a.zip")
    window.refresh()
    seen = []

    async def run_queue(progress, chunk_progress, on_result, **_options):
        import asyncio

        item = window.manager.list()[0]
        for status in ("downloading", "completed"):
            with window.manager._connect() as db:
                db.execute("UPDATE downloads SET status=?", (status,))
            if status == "downloading":
                progress(item["id"], 10, 100, 5.0)
                await asyncio.sleep(0.2)
        on_result({**item, "status": "completed"})
        return []

    monkeypatch.setattr(window.manager, "run_queue", run_queue)
    window.start_queue()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and window.manager.list()[0]["status"] != "completed":
        process(0.02)
        seen.append(isinstance(window.download_table.cellWidget(0, 2), QProgressBar))
    process(0.2)
    assert any(seen)
    assert window.download_table.cellWidget(0, 2) is None
    assert window.download_table.item(0, 2).text() == window.i18n.t("states.completed")


def test_changes_from_another_process_appear(window):
    other = QueueManager(window.manager.database, window.config)
    other.enqueue("https://example.org/from-cli.zip")
    window._sync_external_changes()
    assert window.download_table.rowCount() == 1


def test_dialog_suggests_the_matching_category(window, monkeypatch):
    chosen = {}

    def execute(dialog):
        chosen[dialog.filename.text()] = (
            dialog.category.currentData(), dialog.form.isRowVisible(dialog.format_selector),
        )
        return 0

    monkeypatch.setattr(DownloadConfirmDialog, "exec", execute)
    for name in ("a.zip", "song.mp3", "paper.pdf"):
        window.confirm_download({"url": f"https://example.org/{name}"})
    assert chosen == {
        "a.zip": ("Compressed", False), "song.mp3": ("Music", False),
        "paper.pdf": ("Documents", False),
    }


def test_closing_during_a_download_asks_first(window, monkeypatch):
    monkeypatch.setattr(window, "_worker_running", lambda: True)
    monkeypatch.setattr(window, "_confirm_quit", lambda: False)
    assert window.close() is False
    assert window.isVisible()
    monkeypatch.setattr(window, "_worker_running", lambda: False)


def test_downloaded_folder_can_be_opened(window, monkeypatch):
    opened = []
    monkeypatch.setattr(
        app_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True
    )
    add_completed(window, "Torrent folder", exists=False)
    os.mkdir(os.path.join(window.config.download_directory, "Torrent folder"))
    window._open_file_on_double_click(window.download_table.item(0, 0))
    assert [os.path.basename(path) for path in opened] == ["Torrent folder"]


def test_magnet_link_is_accepted_as_plain_argument():
    magnet = "magnet:?xt=urn:btih:" + "a" * 40
    arguments, rest = app_module._arguments([magnet])
    assert arguments.link == magnet and not rest


def test_settings_save_queue_options(window):
    from omnipull.gui.widgets import SettingsDialog

    dialog = SettingsDialog(
        window.config.download_directory, 8, window._save_settings, window,
        i18n=window.i18n, config=window.config,
    )
    dialog.concurrent.setValue(5)
    dialog.speed_limit.setValue(256)
    dialog.sponsorblock.setChecked(True)
    dialog._save()
    saved = window.store.load()
    assert (saved.max_concurrent, saved.speed_limit_bytes, saved.sponsorblock) == (5, 262144, True)
    assert window.manager.http.limiter.limit == 262144


def grid(window):
    return [state.status for state in window.chunk_grid._states]


def test_chunk_panel_follows_a_running_media_download(window, monkeypatch):
    """Engines without real pieces, such as yt-dlp, must still move the cells."""
    add_completed(window, "older.zip")
    window._select_row(0)
    manager = window.manager
    identifier = manager.enqueue("https://youtu.be/example", filename="clip.mkv")
    manager.request_start(identifier)
    target = os.path.join(window.config.download_directory, "clip.mkv")

    async def download(_engine, _url, _directory, *, progress, **_options):
        import asyncio
        from pathlib import Path

        for received in (1000, 8000, 12000):
            progress(received, 16000, 500.0)
            await asyncio.sleep(0.15)
        Path(target).write_bytes(b"x" * 16000)
        return Path(target)

    monkeypatch.setattr(manager.engines, "available", lambda _engine: True)
    monkeypatch.setattr(manager.engines, "download", download)
    seen = []
    window.start_queue()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and manager.list()[-1]["status"] != "completed":
        process(0.02)
        if window._selected_id() == identifier:
            seen.append((grid(window).count("completed"), "downloading" in grid(window)))
    process(0.2)
    assert (8, True) in seen and (12, True) in seen
    assert window._selected_id() == identifier
    assert set(grid(window)) == {"completed"}
    assert window.threads_table.item(0, 1).text() == window.i18n.t("states.completed")


def test_old_completed_items_show_completed_cells(window):
    add_completed(window, "older.zip")
    window._select_row(0)
    assert set(grid(window)) == {"completed"}


def test_selection_follows_the_item_when_rows_move(window):
    add_completed(window, "one.zip")
    watched = add_completed(window, "two.zip")
    window._select_id(watched)
    window.manager.enqueue("https://example.org/first.zip", priority=9)
    window.refresh()
    assert window._selected_id() == watched


def test_deleting_a_running_download_removes_its_data(window, monkeypatch):
    import asyncio

    manager = window.manager
    identifier = manager.enqueue("https://youtu.be/example", filename="clip.mkv")
    manager.request_start(identifier)
    folder = window.config.download_directory

    async def download(_engine, _url, _directory, *, workdir, progress, control, **_options):
        workdir.mkdir(parents=True)
        (workdir / "clip.f401.mp4.part").write_bytes(b"partial")
        while not control.paused:
            progress(10, 100, 1.0)
            await asyncio.sleep(0.05)
        raise app_engines.DownloadPaused("paused")

    from omnipull.core import engines as app_engines

    monkeypatch.setattr(manager.engines, "available", lambda _engine: True)
    monkeypatch.setattr(manager.engines, "download", download)
    window.start_queue()
    process(0.4)
    window._select_id(identifier)
    window.delete_selected()
    process(0.8)
    assert manager.list() == []
    assert [name for _root, _dirs, names in os.walk(os.path.join(folder, "Video")) for name in names] == []


def test_extension_menu_links_to_the_published_firefox_addon(window, monkeypatch):
    opened = []
    monkeypatch.setattr(
        app_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True
    )

    class FirstChoiceMenu(QMenu):
        def exec(self, *_args):
            self.actions()[0].trigger()

    monkeypatch.setattr(app_module, "QMenu", FirstChoiceMenu)
    window.empty_state.extension.click()
    assert opened == ["https://addons.mozilla.org/firefox/addon/omnipull-download-companion/"]
