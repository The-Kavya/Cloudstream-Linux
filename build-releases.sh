#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
VERSION="${1:-1.0.0}"
OUT_DIR="$ROOT_DIR/dist-releases"
STAGE_ROOT="$(mktemp -d)"
trap 'rm -rf "$STAGE_ROOT"' EXIT

mkdir -p "$OUT_DIR"

if [ ! -d "$ROOT_DIR/cs3-bridge/dist/libs" ]; then
  echo "Building cs3-bridge..."
  (cd "$ROOT_DIR/cs3-bridge" && ./gradlew distLibs)
fi

copy_runtime() {
  local dest="$1"
  mkdir -p "$dest/cs3-bridge/dist" "$dest/tools"
  cp -a "$ROOT_DIR/cloudstream-linux.sh" "$dest/"
  cp -a "$ROOT_DIR/ui" "$dest/"
  find "$dest/ui" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
  cp -a "$ROOT_DIR/cs3-bridge/dist/libs" "$dest/cs3-bridge/dist/"
  cp -a "$ROOT_DIR/tools/dex-tools-v2.4" "$dest/tools/"
  for doc in LICENSE DMCA.md EUCD.md THIRD_PARTY_NOTICES.md; do
    [ -f "$ROOT_DIR/$doc" ] && cp -a "$ROOT_DIR/$doc" "$dest/"
  done
  chmod +x "$dest/cloudstream-linux.sh"
}

# 1. Build portable .tar.gz
TAR_NAME="cloudstream-linux-${VERSION}-linux-x86_64"
TAR_STAGE="$STAGE_ROOT/$TAR_NAME"
copy_runtime "$TAR_STAGE"
cp -a "$ROOT_DIR/install.sh" "$TAR_STAGE/"
cp -a "$ROOT_DIR/README.md" "$TAR_STAGE/"
chmod +x "$TAR_STAGE/install.sh"
tar -C "$STAGE_ROOT" -czf "$OUT_DIR/${TAR_NAME}.tar.gz" "$TAR_NAME"
echo "Built $OUT_DIR/${TAR_NAME}.tar.gz"

# 2. Build Debian/Ubuntu/Mint .deb
if command -v dpkg-deb >/dev/null 2>&1; then
  DEB_STAGE="$STAGE_ROOT/deb"
  mkdir -p "$DEB_STAGE/DEBIAN" \
           "$DEB_STAGE/opt/cloudstream-linux" \
           "$DEB_STAGE/usr/bin" \
           "$DEB_STAGE/usr/share/applications" \
           "$DEB_STAGE/usr/share/icons/hicolor/256x256/apps"
  copy_runtime "$DEB_STAGE/opt/cloudstream-linux"
  ln -s "/opt/cloudstream-linux/cloudstream-linux.sh" "$DEB_STAGE/usr/bin/cloudstream-linux"
  cp -a "$ROOT_DIR/ui/icons/cloudstream-linux.png" \
        "$DEB_STAGE/usr/share/icons/hicolor/256x256/apps/cloudstream-linux.png"

  cat > "$DEB_STAGE/usr/share/applications/cloudstream-linux.desktop" <<'EOF'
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

  INSTALLED_KB="$(du -sk "$DEB_STAGE/opt" "$DEB_STAGE/usr" | awk '{s+=$1} END{print s}')"
  cat > "$DEB_STAGE/DEBIAN/control" <<EOF
Package: cloudstream-linux
Version: ${VERSION}
Section: video
Priority: optional
Architecture: all
Installed-Size: ${INSTALLED_KB}
Maintainer: Kavya <https://github.com/The-Kavya/Cloudstream-Linux>
Depends: python3, python3-gi, python3-gi-cairo, gir1.2-gtk-3.0, gir1.2-gdkpixbuf-2.0, python3-requests, libmpv2 | libmpv1, mpv, openjdk-17-jre | java17-runtime
Recommends: yt-dlp, libva2
Description: Lightweight CloudStream client for Linux
 Native GTK 3 and libmpv Linux desktop client with a Kotlin/JVM .cs3
 extension compatibility bridge.
Homepage: https://github.com/The-Kavya/Cloudstream-Linux
EOF

  chmod 0755 "$DEB_STAGE/DEBIAN"
  chmod 0644 "$DEB_STAGE/DEBIAN/control"
  find "$DEB_STAGE" -type d -exec chmod 0755 {} +
  DEB_OUT="$OUT_DIR/cloudstream-linux_${VERSION}_all.deb"
  dpkg-deb --build --root-owner-group "$DEB_STAGE" "$DEB_OUT"
  echo "Built $DEB_OUT"
else
  echo "Skipping .deb (dpkg-deb not found)"
fi
