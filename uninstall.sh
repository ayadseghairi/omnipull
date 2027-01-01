#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/omnipull"
BIN_DIR="${HOME}/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/omnipull"
BROWSER_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}"

run_sudo() {
  if [[ -n "${SUDO_ASKPASS:-}" ]]; then
    sudo -A "$@"
  else
    sudo "$@"
  fi
}

rm -f "$BIN_DIR/omnipull" "$BIN_DIR/omnipull-gui" "$BIN_DIR/omnipull-native-host"
rm -f "$HOME/.local/share/applications/omnipull.desktop"
rm -f "$HOME/.local/share/icons/hicolor/scalable/apps/omnipull.svg"
if [[ -L /usr/local/bin/omnipull-gui ]] &&
   [[ "$(readlink -- /usr/local/bin/omnipull-gui)" == "$APP_DIR/venv/bin/omnipull-gui" ]]; then
  run_sudo rm -f -- /usr/local/bin/omnipull-gui
fi
if [[ -L /usr/local/bin/omnipull-native-host ]] &&
   [[ "$(readlink -- /usr/local/bin/omnipull-native-host)" == "$APP_DIR/venv/bin/omnipull-native-host" ]]; then
  run_sudo rm -f -- /usr/local/bin/omnipull-native-host
fi
run_sudo rm -f -- /usr/local/share/applications/omnipull.desktop
run_sudo rm -f -- /usr/lib64/mozilla/native-messaging-hosts/com.ayadseghairi.omnipull.json
shopt -s nullglob
for icon in /usr/local/share/icons/hicolor/*/apps/omnipull.*; do
  run_sudo rm -f -- "$icon"
done
shopt -u nullglob
if [[ -d /usr/local/share/icons/hicolor ]] && command -v gtk-update-icon-cache >/dev/null 2>&1; then
  run_sudo gtk-update-icon-cache -f -t /usr/local/share/icons/hicolor
fi
if [[ -d /usr/local/share/applications ]] && command -v update-desktop-database >/dev/null 2>&1; then
  run_sudo update-desktop-database /usr/local/share/applications
fi
if [[ -d "$HOME/.local/share/applications" ]] && command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$HOME/.local/share/applications"
fi
for path in \
  "$BROWSER_CONFIG_DIR/google-chrome/NativeMessagingHosts/com.ayadseghairi.omnipull.json" \
  "$BROWSER_CONFIG_DIR/chromium/NativeMessagingHosts/com.ayadseghairi.omnipull.json" \
  "$BROWSER_CONFIG_DIR/BraveSoftware/Brave-Browser/NativeMessagingHosts/com.ayadseghairi.omnipull.json" \
  "$BROWSER_CONFIG_DIR/BraveSoftware/Brave-Origin/NativeMessagingHosts/com.ayadseghairi.omnipull.json" \
  "$BROWSER_CONFIG_DIR/microsoft-edge/NativeMessagingHosts/com.ayadseghairi.omnipull.json" \
  "$HOME/.mozilla/native-messaging-hosts/com.ayadseghairi.omnipull.json"; do
  rm -f "$path"
done
rm -rf -- "$APP_DIR"
if [[ "${1:-}" == "--purge" ]]; then
  rm -rf -- "$CONFIG_DIR"
  echo "OmniPull configuration, queue, and downloads settings were removed."
else
  echo "OmniPull removed. Configuration and download queue were preserved in ${CONFIG_DIR}."
fi
