"""OmniPull command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from omnipull import __version__
from omnipull.core.config import ConfigStore
from omnipull.core.engines import engine_executable
from omnipull.core.i18n import I18nManager
from omnipull.core.ipc_server import serve
from omnipull.core.native_host import register_browser_hosts
from omnipull.core.queue_manager import QueueManager

CATEGORY_TRANSLATION_KEYS = {
    "Video": "video",
    "Music": "music",
    "Software": "software",
    "Documents": "documents",
    "Torrents": "torrents",
}


def _clipboard(i18n: I18nManager | None = None) -> str:
    i18n = i18n or I18nManager()
    commands = []
    if sys.platform == "darwin":
        commands = [["pbpaste"]]
    elif os.name == "nt":
        commands = [["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"]]
    else:
        commands = [["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]]
    for command in commands:
        if shutil.which(command[0]):
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode == 0:
                return result.stdout.strip()
    raise RuntimeError(i18n.t("cli.clipboard_tools"))


def _youtube_search(i18n: I18nManager) -> str:
    query = input(i18n.t("cli.search_prompt") + " ").strip()
    if not query:
        raise ValueError(i18n.t("cli.search_empty"))
    executable = engine_executable("yt-dlp")
    if not executable:
        raise RuntimeError(i18n.t("cli.search_requires_engine"))
    result = subprocess.run(
        [executable, "--flat-playlist", "--dump-single-json", f"ytsearch10:{query}"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or i18n.t("cli.search_failed"))
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(i18n.t("cli.search_invalid")) from exc
    entries = data.get("entries", [])
    for index, entry in enumerate(entries, start=1):
        print(f"{index}. {entry.get('title') or i18n.t('cli.untitled')} — {entry.get('url', '')}")
    if not entries:
        raise RuntimeError(i18n.t("cli.search_no_results"))
    selection = int(input(i18n.t("cli.search_choose") + " "))
    if selection < 1 or selection > len(entries):
        raise ValueError(i18n.t("cli.selection_invalid"))
    item = entries[selection - 1]
    return item.get("webpage_url") or item.get("url") or f"https://www.youtube.com/watch?v={item['id']}"


def _install_timer(i18n: I18nManager) -> None:
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        raise RuntimeError(i18n.t("cli.timer_systemd"))
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    executable = shutil.which("omnipull")
    if not executable:
        raise RuntimeError(i18n.t("cli.timer_path"))
    service = unit_dir / "omnipull-queue.service"
    timer = unit_dir / "omnipull-queue.timer"
    service.write_text(
        "[Unit]\nDescription=Process OmniPull download queue\n\n"
        "[Service]\nType=oneshot\nExecStart=" + executable + " run\n",
        encoding="utf-8",
    )
    timer.write_text(
        "[Unit]\nDescription=Periodically process the OmniPull queue\n\n"
        "[Timer]\nOnBootSec=2min\nOnUnitActiveSec=15min\nPersistent=true\n"
        "Unit=omnipull-queue.service\n\n[Install]\nWantedBy=timers.target\n",
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", timer.name], check=True)
    print(i18n.t("cli.timer_enabled", path=timer))


def build_parser(i18n: I18nManager | None = None) -> argparse.ArgumentParser:
    i18n = i18n or I18nManager()
    parser = argparse.ArgumentParser(prog="omnipull", description=i18n.t("cli.description"))
    parser.add_argument("--version", action="version", version=f"OmniPull {__version__}")
    parser.add_argument("-w", "--watch-clipboard", action="store_true", help=i18n.t("cli.watch_help"))
    parser.add_argument("-S", "--search", action="store_true", help=i18n.t("cli.search_help"))
    parser.add_argument("--install-timer", action="store_true", help=i18n.t("cli.timer_help"))
    parser.add_argument("--serve", action="store_true", help=i18n.t("cli.serve_help"))
    parser.add_argument("--preset", choices=("music", "mobile", "archive"), help=i18n.t("cli.preset_help"))
    parser.add_argument("--check-locales", action="store_true", help=i18n.t("cli.check_locales_help"))
    parser.add_argument(
        "--register-browser",
        metavar="EXTENSION_ID",
        help=i18n.t("cli.register_browser_help"),
    )
    subparsers = parser.add_subparsers(dest="command")
    add = subparsers.add_parser("add", help=i18n.t("cli.add_help"))
    add.add_argument("urls", nargs="+")
    add.add_argument("--category", help=i18n.t("cli.category_help"))
    add.add_argument("--directory", help=i18n.t("cli.directory_help"))
    add.add_argument("--engine", default="auto", help=i18n.t("cli.engine_help"))
    add.add_argument("--priority", type=int, default=0, help=i18n.t("cli.priority_help"))
    add.add_argument("--mirror", action="append", default=[], help=i18n.t("cli.mirror_help"))
    subparsers.add_parser("list", help=i18n.t("cli.list_help"))
    subparsers.add_parser("run", help=i18n.t("cli.run_help"))
    subparsers.add_parser("run-once", help=i18n.t("cli.run_once_help"))
    for command in ("pause", "resume", "remove", "retry"):
        item = subparsers.add_parser(command, help=i18n.t(f"cli.{command}_help"))
        item.add_argument("id")
    reorder = subparsers.add_parser("priority", help=i18n.t("cli.priority_command_help"))
    reorder.add_argument("id")
    reorder.add_argument("value", type=int)
    batch = subparsers.add_parser("import", help=i18n.t("cli.import_help"))
    batch.add_argument("file", type=Path)
    return parser


def _load_manager(preset: str | None = None, config=None) -> QueueManager:
    config = config or ConfigStore().load()
    if preset:
        if preset == "mobile":
            config.max_segments = 2
        elif preset == "archive":
            config.max_segments = 4
    return QueueManager(config.database_path, config)


def _watch(manager: QueueManager, i18n: I18nManager) -> int:
    print(i18n.t("cli.clipboard_watcher"))
    previous = ""
    try:
        while True:
            current = _clipboard(i18n)
            if current != previous and current.startswith(("http://", "https://", "magnet:")):
                try:
                    identifier = manager.enqueue(current)
                    print(i18n.t("cli.clipboard_queued", id=identifier, url=current))
                except ValueError as exc:
                    print(i18n.t("cli.clipboard_rejected", error=exc), file=sys.stderr)
                previous = current
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--check-locales" in arguments:
        errors, count = I18nManager.validate_bundled_locales()
        if errors:
            print(f"Locale validation failed ({len(errors)} issue(s)):", file=sys.stderr)
            for error in errors:
                print(error, file=sys.stderr)
            return 1
        print(I18nManager().t("cli.check_passed", count=count))
        return 0
    i18n = I18nManager()
    store = ConfigStore()
    try:
        if store.path.is_file():
            try:
                i18n.set_language(store.load().language)
            except (OSError, ValueError):
                if not any(option in arguments for option in ("-h", "--help", "--version")):
                    raise
        parser = build_parser(i18n)
        args = parser.parse_args(arguments)
        config = store.load()
        if args.register_browser:
            paths = register_browser_hosts(args.register_browser)
            print(i18n.t("cli.registered_browser", count=len(paths)))
            for path in paths:
                print(path)
            return 0
        if args.install_timer:
            _install_timer(i18n)
            return 0
        if args.serve:
            serve()
            return 0
        manager = _load_manager(args.preset, config)
        if args.search:
            url = _youtube_search(i18n)
            identifier = manager.enqueue(url)
            print(i18n.t("cli.queued", id=identifier, url=url))
            return 0
        if args.watch_clipboard:
            return _watch(manager, i18n)
        if args.command == "add":
            if args.mirror and len(args.urls) > 1:
                raise ValueError(i18n.t("cli.mirror_single"))
            for url in args.urls:
                identifier = manager.enqueue(
                    url,
                    category=args.category or ("Music" if args.preset == "music" else None),
                    destination=args.directory,
                    engine=args.engine, priority=args.priority, mirrors=args.mirror,
                )
                print(i18n.t("cli.queued", id=identifier, url=url))
            return 0
        if args.command == "import":
            rejected: list[tuple[str, str]] = []
            identifiers = manager.import_urls(
                args.file.read_text(encoding="utf-8").splitlines(), rejected=rejected
            )
            for url, error in rejected:
                print(i18n.t("cli.command_error", error=f"{url}: {error}"), file=sys.stderr)
            print(i18n.t("cli.imported", count=len(identifiers)))
            return 1 if rejected else 0
        if args.command == "list":
            items = manager.list()
            try:
                from rich.console import Console
                from rich.table import Table
            except ImportError:
                for item in items:
                    status = i18n.t(f"states.{item['status']}")
                    category_key = CATEGORY_TRANSLATION_KEYS.get(item["category"])
                    category = (
                        i18n.t(f"category.{category_key}")
                        if category_key
                        else item["category"]
                    )
                    print(f"{item['id']}  {status:11} {category:10} {item['title']} {item['error'] or ''}")
            else:
                table = Table(title=i18n.t("cli.queue_title"))
                for key in ("id_heading", "status_heading", "category_heading", "title_heading", "error_heading"):
                    table.add_column(i18n.t(f"cli.{key}"))
                for item in items:
                    category_key = CATEGORY_TRANSLATION_KEYS.get(item["category"])
                    table.add_row(
                        item["id"], i18n.t(f"states.{item['status']}"),
                        i18n.t(f"category.{category_key}") if category_key else item["category"],
                        item["title"], item["error"] or ""
                    )
                Console().print(table)
            return 0
        if args.command in {"run", "run-once"}:
            manager.recover_interrupted()
            results = asyncio.run(manager.run_queue() if args.command == "run" else _run_one(manager))
            failed = [item for item in results if item["status"] == "failed"]
            for item in failed:
                print(
                    i18n.t("cli.command_error", error=f"{item['title']}: {item['error']}"),
                    file=sys.stderr,
                )
            completed = sum(item["status"] == "completed" for item in results)
            print(i18n.t("cli.completed", count=completed))
            return 1 if failed else 0
        if args.command in {"pause", "resume", "remove"}:
            if args.command == "remove":
                manager.remove(args.id)
            else:
                manager.set_status(args.id, "paused" if args.command == "pause" else "queued")
            return 0
        if args.command == "retry":
            manager.retry(args.id)
            return 0
        if args.command == "priority":
            manager.reorder(args.id, args.value)
            return 0
        parser.print_help()
        return 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        message = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(i18n.t("cli.command_error", error=message), file=sys.stderr)
        return 1


async def _run_one(manager: QueueManager):
    result = await manager.run_next()
    return [result] if result else []


if __name__ == "__main__":
    raise SystemExit(main())

