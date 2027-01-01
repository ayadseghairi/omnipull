#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-python3}"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/omnipull"
BIN_DIR="${HOME}/.local/bin"
NATIVE_HOST="${BIN_DIR}/omnipull-native-host"
SYSTEM_BIN_DIR="/usr/local/bin"
SYSTEM_NATIVE_HOST="${SYSTEM_BIN_DIR}/omnipull-native-host"
SYSTEM_APPLICATIONS_DIR="/usr/local/share/applications"
SYSTEM_ICON_THEME_DIR="/usr/local/share/icons/hicolor"
SYSTEM_DEPS=0
ALL_ENGINES=0

run_sudo() {
  if [[ -n "${SUDO_ASKPASS:-}" ]]; then
    sudo -A "$@"
  else
    sudo "$@"
  fi
}

for argument in "$@"; do
  case "$argument" in
    --system-deps) SYSTEM_DEPS=1 ;;
    --all-engines) ALL_ENGINES=1 ;;
    *)
      echo "Unknown installer option: $argument" >&2
      exit 2
      ;;
  esac
done
if [[ "$(uname -s)" != "Linux" ]]; then
  echo "install.sh supports Linux; use pip to install on Windows and macOS." >&2
  exit 1
fi

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Python 3 is required." >&2
  exit 1
fi
"$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' || {
  echo "Python 3.10 or newer is required." >&2
  exit 1
}

if (( SYSTEM_DEPS )); then
  if command -v dnf >/dev/null 2>&1; then
    run_sudo dnf install -y aria2 ffmpeg wget
  elif command -v apt-get >/dev/null 2>&1; then
    run_sudo apt-get update
    run_sudo apt-get install -y aria2 ffmpeg wget
  elif command -v pacman >/dev/null 2>&1; then
    run_sudo pacman -Sy --needed aria2 ffmpeg wget
  else
    echo "No supported package manager found (dnf, apt-get, or pacman)." >&2
    exit 1
  fi
fi

if [[ -e "$SYSTEM_BIN_DIR/omnipull-gui" ]] &&
   [[ ! -L "$SYSTEM_BIN_DIR/omnipull-gui" ||
      "$(readlink -- "$SYSTEM_BIN_DIR/omnipull-gui")" != "$APP_DIR/venv/bin/omnipull-gui" ]]; then
  echo "Refusing to replace an unrelated $SYSTEM_BIN_DIR/omnipull-gui." >&2
  exit 1
fi
if [[ -e "$SYSTEM_NATIVE_HOST" ]] &&
   [[ ! -L "$SYSTEM_NATIVE_HOST" ||
      "$(readlink -- "$SYSTEM_NATIVE_HOST")" != "$APP_DIR/venv/bin/omnipull-native-host" ]]; then
  echo "Refusing to replace an unrelated $SYSTEM_NATIVE_HOST." >&2
  exit 1
fi

mkdir -p "$APP_DIR" "$BIN_DIR"
"$PYTHON" -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/python" -m pip install --upgrade pip
"$APP_DIR/venv/bin/python" -m pip install "${ROOT}[gui,icons,browser-js]"
"$APP_DIR/venv/bin/python" -m pip install --upgrade yt-dlp
if (( ALL_ENGINES )); then
  "$APP_DIR/venv/bin/python" -m pip install --upgrade spotdl gallery-dl streamlink
fi
"$APP_DIR/venv/bin/omnipull" --check-locales
"$APP_DIR/venv/bin/python" "$ROOT/scripts/build_icons.py"
if [[ ! -x "$APP_DIR/venv/bin/omnipull-native-host" ]]; then
  echo "The installed native messaging host is not executable." >&2
  exit 1
fi
install -d "$APP_DIR/extensions"
cp -R -- "$ROOT/extensions/chromium" "$ROOT/extensions/firefox" \
  "$APP_DIR/extensions/"
ln -sf "$APP_DIR/venv/bin/omnipull" "$BIN_DIR/omnipull"
ln -sf "$APP_DIR/venv/bin/omnipull-gui" "$BIN_DIR/omnipull-gui"
ln -sf "$APP_DIR/venv/bin/omnipull-native-host" "$NATIVE_HOST"
mkdir -p "$HOME/.mozilla/native-messaging-hosts"
"$BIN_DIR/omnipull" --register-browser abfemncgkgieoafaedcgdjlgaalmaied
install -D -m 0644 "$ROOT/packaging/omnipull.desktop" \
  "$HOME/.local/share/applications/omnipull.desktop"
install -D -m 0644 "$ROOT/assets/icon.svg" \
  "$HOME/.local/share/icons/hicolor/scalable/apps/omnipull.svg"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$HOME/.local/share/applications"
fi

run_sudo ln -sfn "$APP_DIR/venv/bin/omnipull-gui" "$SYSTEM_BIN_DIR/omnipull-gui"
run_sudo ln -sfn "$APP_DIR/venv/bin/omnipull-native-host" "$SYSTEM_NATIVE_HOST"
run_sudo install -D -m 0644 "$ROOT/packaging/omnipull.desktop" \
  "$SYSTEM_APPLICATIONS_DIR/omnipull.desktop"
run_sudo install -D -m 0644 "$ROOT/assets/icon.svg" \
  "$SYSTEM_ICON_THEME_DIR/scalable/apps/omnipull.svg"
if [[ ! -f "$SYSTEM_ICON_THEME_DIR/index.theme" ]]; then
  if [[ -f /usr/share/icons/hicolor/index.theme ]]; then
    run_sudo install -D -m 0644 /usr/share/icons/hicolor/index.theme \
      "$SYSTEM_ICON_THEME_DIR/index.theme"
  else
    run_sudo install -D -m 0644 "$ROOT/packaging/hicolor.index.theme" \
      "$SYSTEM_ICON_THEME_DIR/index.theme"
  fi
fi
for size in 16 32 48 64 128 256 512; do
  run_sudo install -D -m 0644 "$ROOT/assets/icons/icon-${size}.png" \
    "$SYSTEM_ICON_THEME_DIR/${size}x${size}/apps/omnipull.png"
done
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  run_sudo gtk-update-icon-cache -f -t "$SYSTEM_ICON_THEME_DIR"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  run_sudo update-desktop-database "$SYSTEM_APPLICATIONS_DIR"
fi
if [[ -d /usr/lib64/mozilla ]]; then
  run_sudo install -D -m 0644 \
    "$HOME/.mozilla/native-messaging-hosts/com.ayadseghairi.omnipull.json" \
    /usr/lib64/mozilla/native-messaging-hosts/com.ayadseghairi.omnipull.json
fi

echo "OmniPull installed. Ensure ${BIN_DIR} is on PATH, then run: omnipull-gui"
if (( ALL_ENGINES )); then
  echo "All optional Python media engines were installed in the OmniPull environment."
else
  echo "yt-dlp was installed in the OmniPull environment. Use --all-engines for spotDL, gallery-dl, and Streamlink."
fi
echo "Firefox extension: https://addons.mozilla.org/firefox/addon/omnipull-download-companion/"
echo "Chromium, Brave, Edge: load extensions/chromium as an unpacked extension."
