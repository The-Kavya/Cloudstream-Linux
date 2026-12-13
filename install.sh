#!/usr/bin/env bash
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
MODE="system"
SKIP_DEPS=0

for arg in "$@"; do
  case "$arg" in
    --local|--user) MODE="local" ;;
    --system) MODE="system" ;;
    --skip-deps) SKIP_DEPS=1 ;;
    -h|--help)
      echo "Usage: $0 [--system | --local] [--skip-deps]"
      exit 0
      ;;
  esac
done

install_deps() {
  if [ "$SKIP_DEPS" -eq 1 ]; then
    return 0
  fi
  if command -v apt-get >/dev/null 2>&1; then
    echo "Installing dependencies via apt..."
    sudo apt-get update -y
    local mpv_pkg="libmpv2"
    if ! apt-cache show libmpv2 >/dev/null 2>&1; then
      mpv_pkg="libmpv1"
    fi
    sudo apt-get install -y python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 python3-requests "$mpv_pkg" mpv openjdk-17-jre
  elif command -v dnf >/dev/null 2>&1; then
    echo "Installing dependencies via dnf..."
    sudo dnf install -y python3 python3-gobject gtk3 gdk-pixbuf2 python3-requests mpv mpv-libs java-17-openjdk-headless
  elif command -v pacman >/dev/null 2>&1; then
    echo "Installing dependencies via pacman..."
    sudo pacman -S --needed --noconfirm python python-gobject gtk3 gdk-pixbuf2 python-requests mpv jre17-openjdk
  fi
}

if [ ! -d "$SRC_DIR/cs3-bridge/dist/libs" ]; then
  echo "cs3-bridge JARs missing. Building with Gradle..."
  (cd "$SRC_DIR/cs3-bridge" && ./gradlew distLibs)
fi

if [ "$MODE" = "local" ]; then
  PREFIX_DIR="$HOME/.local/opt/cloudstream-linux"
  BIN_LINK="$HOME/.local/bin/cloudstream-linux"
  DESKTOP_FILE="$HOME/.local/share/applications/cloudstream-linux.desktop"
  ICON_DEST="$HOME/.local/share/icons/hicolor/256x256/apps/cloudstream-linux.png"

  install_deps
  mkdir -p "$PREFIX_DIR" "$(dirname "$BIN_LINK")" "$(dirname "$DESKTOP_FILE")" "$(dirname "$ICON_DEST")"
  rm -rf "$PREFIX_DIR/ui" "$PREFIX_DIR/cs3-bridge" "$PREFIX_DIR/tools"
  cp -a "$SRC_DIR/cloudstream-linux.sh" "$PREFIX_DIR/"
  cp -a "$SRC_DIR/ui" "$PREFIX_DIR/"
  find "$PREFIX_DIR/ui" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
  mkdir -p "$PREFIX_DIR/cs3-bridge/dist" "$PREFIX_DIR/tools"
  cp -a "$SRC_DIR/cs3-bridge/dist/libs" "$PREFIX_DIR/cs3-bridge/dist/"
  cp -a "$SRC_DIR/tools/dex-tools-v2.4" "$PREFIX_DIR/tools/"
  for doc in LICENSE DMCA.md EUCD.md THIRD_PARTY_NOTICES.md; do
    [ -f "$SRC_DIR/$doc" ] && cp -a "$SRC_DIR/$doc" "$PREFIX_DIR/"
  done
  chmod +x "$PREFIX_DIR/cloudstream-linux.sh"
  ln -sf "$PREFIX_DIR/cloudstream-linux.sh" "$BIN_LINK"
  cp -a "$SRC_DIR/ui/icons/cloudstream-linux.png" "$ICON_DEST"

  cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Name=CloudStream Linux
Comment=Lightweight CloudStream client for Linux
Exec=$PREFIX_DIR/cloudstream-linux.sh
Icon=$ICON_DEST
Terminal=false
Type=Application
Categories=AudioVideo;Video;Player;
StartupWMClass=cloudstream-linux
EOF
  echo "Installed locally to $PREFIX_DIR"
else
  PREFIX_DIR="/opt/cloudstream-linux"
  BIN_LINK="/usr/bin/cloudstream-linux"
  DESKTOP_FILE="/usr/share/applications/cloudstream-linux.desktop"
  ICON_DEST="/usr/share/icons/hicolor/256x256/apps/cloudstream-linux.png"

  install_deps
  sudo mkdir -p "$PREFIX_DIR" "$(dirname "$ICON_DEST")" "$(dirname "$DESKTOP_FILE")"
  sudo rm -rf "$PREFIX_DIR/ui" "$PREFIX_DIR/cs3-bridge" "$PREFIX_DIR/tools"
  sudo cp -a "$SRC_DIR/cloudstream-linux.sh" "$PREFIX_DIR/"
  sudo cp -a "$SRC_DIR/ui" "$PREFIX_DIR/"
  sudo find "$PREFIX_DIR/ui" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
  sudo mkdir -p "$PREFIX_DIR/cs3-bridge/dist" "$PREFIX_DIR/tools"
  sudo cp -a "$SRC_DIR/cs3-bridge/dist/libs" "$PREFIX_DIR/cs3-bridge/dist/"
  sudo cp -a "$SRC_DIR/tools/dex-tools-v2.4" "$PREFIX_DIR/tools/"
  for doc in LICENSE DMCA.md EUCD.md THIRD_PARTY_NOTICES.md; do
    [ -f "$SRC_DIR/$doc" ] && sudo cp -a "$SRC_DIR/$doc" "$PREFIX_DIR/"
  done
  sudo chmod +x "$PREFIX_DIR/cloudstream-linux.sh"
  sudo ln -sf "$PREFIX_DIR/cloudstream-linux.sh" "$BIN_LINK"
  sudo cp -a "$SRC_DIR/ui/icons/cloudstream-linux.png" "$ICON_DEST"

  sudo tee "$DESKTOP_FILE" >/dev/null <<EOF
[Desktop Entry]
Name=CloudStream Linux
Comment=Lightweight CloudStream client for Linux
Exec=/usr/bin/cloudstream-linux
Icon=cloudstream-linux
Terminal=false
Type=Application
Categories=AudioVideo;Video;Player;
StartupWMClass=cloudstream-linux
EOF
  sudo gtk-update-icon-cache -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
  echo "Installed system-wide to $PREFIX_DIR"
fi
