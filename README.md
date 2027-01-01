<p align="center">
  <img src="assets/icon.svg" width="128" height="128" alt="OmniPull Logo">
</p>

# OmniPull (التحميل الأقصى) — v1.0.0

[![Version](https://img.shields.io/badge/version-1.0.0-7357e8.svg)](https://github.com/ayadseghairi)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20Windows%20%7C%20macOS-lightgrey.svg)](#installation)

**Author:** [Ayad Seghiri](https://github.com/ayadseghairi)  
**License:** MIT  
**Supported systems:** Fedora, Arch, Debian, Ubuntu, Windows, and macOS

OmniPull is an open-source download queue and desktop companion. It routes supported URLs to optional command-line download engines, provides a persistent SQLite queue and a built-in HTTP(S) downloader, and lets browser extensions submit links through the browser's Native Messaging protocol.

> **Scope and availability:** OmniPull is an integration layer, not a reimplementation of every third-party service. Media and gallery support depends on the corresponding engine being installed and on that engine supporting the URL. No service access, DRM bypass, account access, or paid feature is included. Respect the source site's terms and applicable law.

## Features

- Six unified external engines—`yt-dlp`, `aria2c`, `spotDL`, `gallery-dl`, `Streamlink`, and `wget`—plus OmniPull's built-in HTTP(S) downloader.
- Translucent Fire-Red, IDM-style desktop UI with a GitHub-style chunk grid, live transfer telemetry, and a floating browser video download button.
- Plug-and-play JSON translations with runtime language switching and right-to-left layout support.
- Persistent SQLite queue with categories, priorities, import, scheduled starts, pause/resume, retryable failures, and interrupted-transfer recovery.
- Adaptive multi-connection HTTP(S) transfers: connections are added only while they raise the total speed, the best count is remembered per host, and idle connections take over slow ranges.
- Several downloads at once (three by default), a shared speed limit, and mirrors through `omnipull add URL --mirror OTHER_URL`, Metalink, or addresses announced by the server.
- Magnet links and `.torrent` URLs through aria2.
- SponsorBlock segment removal is optional and disabled by default.
- CLI, optional PySide6 desktop GUI, system tray, and systemd user timer.
- Chromium/Brave/Edge and Firefox extensions with an IDM-style confirmation window, media-page detection, optional download interception, and recent media URL detection.
- Page Grabber scans rendered pages with an optional Playwright/system-browser engine, filters discovered video, audio, image, document, and archive assets, and queues selected files with page-session headers held only in memory.
- HTTP(S), SOCKS5, and SOCKS5-with-remote-DNS proxy settings are shared with the built-in downloader and command-line engines that support the selected proxy protocol; credentials are masked in the GUI and never included in the queue database.
- Checksum verification from the desktop app. Archive extraction, EBU R128 normalization, audio tags, M3U and NFO output are available as Python library functions only.

## Screenshots

The illustrations below are clearly marked placeholders for release screenshots. Replace them with captured application images while retaining the same filenames.

| Download manager | Chunk grid | Browser integration |
| --- | --- | --- |
| ![OmniPull download manager screenshot placeholder](assets/screenshots/main-window.svg) | ![OmniPull chunk grid screenshot placeholder](assets/screenshots/chunk-grid.svg) | ![OmniPull browser integration screenshot placeholder](assets/screenshots/browser-button.svg) |

## Architecture

```text
  Chromium / Brave / Edge extension       Firefox extension
                 \                              /
                  \---- Native Messaging ------/
                               |
                      omnipull-native-host
                               |
                    SQLite-backed queue
                     /        |        \
                 CLI       PySide6 GUI   loopback RPC
                     \        |        /
                   URL router + SSRF checks
                 /      /     |     \       \
            yt-dlp   aria2c  spotDL gallery-dl Streamlink/wget
                               |
                    built-in ranged HTTP(S)
```

The optional local RPC server binds only to `127.0.0.1` by default and requires the bearer token stored in the user's OmniPull configuration.

## Installation

### Linux installer

```bash
cd omnipull
bash install.sh
```

This creates an isolated Python environment under `~/.local/share/omnipull`, installs the GUI/icon extras and the latest `yt-dlp` from PyPI, generates PNG assets, installs the launcher and hicolor icons under `/usr/local/share`, adds commands to `~/.local/bin`, and registers the Native Messaging host for detected Chromium-family browsers and Firefox. Ensure `~/.local/bin` is on `PATH`.

The SVG source is [assets/icon.svg](assets/icon.svg); `scripts/build_icons.py` creates the desktop-resolution and browser-extension PNG variants.

To install system tools (`aria2`, `ffmpeg`, and `wget`) using the detected package manager, run:

```bash
bash install.sh --system-deps
```

The installer supports Fedora (`dnf`), Debian/Ubuntu (`apt-get`), and Arch (`pacman`). It deliberately installs `yt-dlp` into OmniPull's virtual environment rather than using potentially stale distribution packages. `sudo` prompts for authorization only when a system-level install step is needed.

To also install `spotDL`, `gallery-dl`, and `Streamlink` into OmniPull's virtual environment:

```bash
bash install.sh --all-engines
```

Remove the application while preserving the queue/config:

```bash
bash uninstall.sh
```

To also delete the OmniPull config and queue database:

```bash
bash uninstall.sh --purge
```

### Python installation (Linux, macOS, Windows)

Python 3.10 or newer is required. Install the CLI and optional GUI from the project directory:

```bash
python -m pip install .
python -m pip install '.[gui]'
```

Install optional media engines separately using their official project instructions, or use `bash install.sh --all-engines` on Linux. OmniPull detects executables in its own virtual environment before searching `PATH`, so a system-installed older `yt-dlp` does not override the installer-managed version. `ffmpeg` enables audio normalization and is used by some media engines. The installer includes the optional Playwright Python package, but does not download browser binaries; Page Grabber uses an installed Chromium-compatible browser when available and otherwise falls back to ordinary HTML parsing.

### Browser extensions

**Firefox (140 or newer):** install [OmniPull — Download Companion](https://addons.mozilla.org/firefox/addon/omnipull-download-companion/) from Mozilla Add-ons.

**Chromium, Brave, Edge:** load `extensions/chromium` as an unpacked extension. The Linux installer registers the Native Messaging host. Choosing a link or detected stream opens a confirmation dialog where the filename, format, category, destination, and start/queue action can be reviewed. Optional browser-download interception is off by default; when enabled, the browser transfer is canceled once OmniPull opens its dialog (canceling the dialog cancels the download), and resumes in the browser if OmniPull cannot be reached.

The Linux installer copies both extension bundles to `$XDG_DATA_HOME/omnipull/extensions` (or `~/.local/share/omnipull/extensions` when unset); the GUI's **Browser extension** action offers the Mozilla Add-ons page or that installed directory.

The Chromium manifest includes a pinned public key, so unpacked installs always use extension ID `abfemncgkgieoafaedcgdjlgaalmaied`; the Linux installer registers that ID automatically. If you install the extension manually and need native messaging, run `omnipull --register-browser abfemncgkgieoafaedcgdjlgaalmaied`, then restart the browser. The GUI Settings dialog also provides a registration button.

The browser bridge sends a video URL only after the user clicks its in-page download button and confirms the desktop dialog. The extension sends the selected URL, title, referer, and available size/range metadata; it does not read or forward browser cookies, passwords, or page contents. Separately, when the user explicitly scans a page in the desktop Page Grabber, its local browser session may provide matching cookies to the selected download; those headers remain in memory and are not written to the queue database. Page discovery does not solve challenges or bypass access controls.

## Usage

```bash
omnipull --version
omnipull add "https://example.org/archive.zip"
omnipull add "https://example.org/video.mp4" --category Video --priority 5
omnipull import urls.txt
omnipull list
omnipull run
omnipull pause DOWNLOAD_ID
omnipull resume DOWNLOAD_ID
omnipull retry DOWNLOAD_ID
omnipull priority DOWNLOAD_ID 10
omnipull remove DOWNLOAD_ID
omnipull-gui
```

`omnipull -S` starts an interactive YouTube search (requires `yt-dlp`). `omnipull -w` watches the system clipboard until Ctrl+C (requires a clipboard utility on Linux). Presets are available with `--preset music` (uses the Music category), `--preset mobile` (uses two HTTP segments), and `--preset archive` (uses four HTTP segments). On systemd Linux, `omnipull --install-timer` installs a user timer that processes the queue periodically. Install `.[terminal]` to render `omnipull list` as a Rich terminal table.

The local RPC server is available with `omnipull --serve`. Its generated token is in the configuration file; authenticated clients send `Authorization: Bearer TOKEN`.

## Contributing Translations / إضافة لغة جديدة

OmniPull discovers locale JSON files in the bundled `omnipull/locales/` directory and the per-user `~/.config/omnipull/locales/` directory (or `$XDG_CONFIG_HOME/omnipull/locales/`). A user locale overrides the bundled file with the same language code. The GUI language menu is built from the discovered files, so adding a translation does not require Python changes.

To contribute a language:

1. Copy `omnipull/locales/en.json` to `omnipull/locales/<code>.json` (for example, `fr.json`).
2. Update `_meta.code`, `_meta.name`, `_meta.direction` (`ltr` or `rtl`), and `_meta.author`. Translate every value while preserving JSON keys and formatting tokens such as `{count}` and `{version}`.
3. Run `omnipull --check-locales` from an installed environment, or `python -m omnipull.cli.main --check-locales` from the repository. The command reports invalid JSON, missing keys, and extra keys.
4. Open a pull request with the new locale file.

For private or experimental translations, place the JSON file in `~/.config/omnipull/locales/` instead. User locale files are loaded without modifying the installed package.

تُحمّل OmniPull ملفات الترجمة من `omnipull/locales/` ومن مجلد المستخدم `~/.config/omnipull/locales/` أو `$XDG_CONFIG_HOME/omnipull/locales/`. لإضافة لغة للمشروع، انسخ `en.json` إلى ملف باسم رمز اللغة مثل `fr.json`، وحدّث بيانات `_meta` ثم ترجم القيم مع إبقاء المفاتيح ومتغيرات التنسيق كما هي. شغّل `omnipull --check-locales` للتحقق من JSON والمفاتيح الناقصة، ثم أرسل الملف ضمن طلب سحب على GitHub. يمكن وضع الترجمات الشخصية في مجلد المستخدم دون صلاحيات إدارية.

## Configuration and security

Configuration is stored in the platform's user configuration directory:

- Linux: `~/.config/omnipull/config.json` (or `$XDG_CONFIG_HOME/omnipull/config.json`)
- macOS: `~/Library/Application Support/omnipull/config.json`
- Windows: `%APPDATA%\\omnipull\\config.json`

OmniPull validates every submitted URL as absolute HTTP(S), rejects embedded credentials, localhost, and hosts resolving to non-public IP addresses. The built-in downloader and Page Grabber also check redirect/request targets. External engines handle their own redirects and may make additional requests, so their redirect destinations cannot be fully constrained by OmniPull; only queue URLs from sources you trust and run with ordinary user privileges. Configure HTTP(S) or SOCKS5 proxy settings in **Settings → Network**; legacy proxy values are migrated when saved. Proxy credentials are stored in the user configuration file, which OmniPull restricts to owner-only permissions on Unix-like systems. Never expose the RPC port to a network interface or share the bearer token.

Browser download interception is opt-in and disabled initially. Built-in ranged HTTP transfers persist their partial chunks and validators for resume; aria2 and yt-dlp use their own continuation files/options. The GUI displays live progress and chunk states when provided by the selected engine. Scheduled queue items start automatically at their selected time while ordinary queued items remain idle until started. Media detection retains recent media URLs locally in extension storage. The included native-host installer registers Linux browser locations; macOS/Windows users must register the Native Messaging manifest using their browser's platform-specific conventions.

## Development

```bash
python -m pip install '.[test]'
python -m pytest
```

The core and CLI use the Python standard library. The GUI requires the `gui` extra; audio tags use `audio`; 7z extraction uses `archive-7z`.

## بالعربية

**OmniPull (التحميل الأقصى)** مدير تنزيلات مفتوح المصدر يوفر قائمة تنزيلات دائمة، وواجهة سطر أوامر، وواجهة رسومية اختيارية، وإضافات للمتصفحات. يوجّه الروابط إلى الأدوات الخارجية المثبتة مثل `yt-dlp` و`aria2c`، كما يحتوي على أداة تنزيل HTTP/HTTPS مدمجة تدعم تقسيم الملفات عند دعم الخادم لذلك.

### التثبيت والاستخدام

على Fedora أو Arch أو Debian أو Ubuntu:

```bash
cd omnipull
bash install.sh
omnipull add "https://example.org/file.zip"
omnipull list
omnipull run
omnipull-gui
```

يتطلب المشروع Python 3.10 أو أحدث. تثبّت أدوات الوسائط الخارجية اختيارياً وبشكل منفصل. ثبّت إضافة Firefox من [متجر Mozilla](https://addons.mozilla.org/firefox/addon/omnipull-download-companion/)، أو حمّل مجلد `extensions/chromium` كإضافة غير مضغوطة في Chromium/Brave/Edge؛ يقوم المثبّت بتسجيل Native Messaging على Linux. لا ترسل الإضافات ملفات تعريف الارتباط أو كلمات المرور إلى OmniPull.

يرفض التحقق الافتراضي عناوين localhost والشبكات الخاصة، ويقبل روابط HTTP وHTTPS العامة فقط. استخدم البرنامج للروابط التي تملك حق تنزيلها، والتزم بشروط المواقع والقوانين المعمول بها. راجع الأقسام الإنجليزية أعلاه لمزيد من التفاصيل والخيارات.

## License

MIT — see [LICENSE](LICENSE).
