#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
VERSION="${1:-1.0.0}"
OUT_DIR="$ROOT_DIR/dist-releases"
APPDIR="$(mktemp -d)/CloudStream-Linux.AppDir"
mkdir -p "$OUT_DIR" "$APPDIR/opt/cloudstream-linux/cs3-bridge/dist" "$APPDIR/opt/cloudstream-linux/tools" "$APPDIR/usr/share/icons/hicolor/256x256/apps"
trap 'rm -rf "$(dirname "$APPDIR")"' EXIT

if [ ! -d "$ROOT_DIR/cs3-bridge/dist/libs" ]; then
  (cd "$ROOT_DIR/cs3-bridge" && ./gradlew distLibs --no-daemon)
fi

cp -a "$ROOT_DIR/cloudstream-linux.sh" "$APPDIR/opt/cloudstream-linux/"
cp -a "$ROOT_DIR/ui" "$APPDIR/opt/cloudstream-linux/"
find "$APPDIR/opt/cloudstream-linux/ui" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
cp -a "$ROOT_DIR/cs3-bridge/dist/libs" "$APPDIR/opt/cloudstream-linux/cs3-bridge/dist/"
cp -a "$ROOT_DIR/tools/dex-tools-v2.4" "$APPDIR/opt/cloudstream-linux/tools/"
for doc in LICENSE DMCA.md EUCD.md THIRD_PARTY_NOTICES.md; do
  [ -f "$ROOT_DIR/$doc" ] && cp -a "$ROOT_DIR/$doc" "$APPDIR/opt/cloudstream-linux/"
done
chmod +x "$APPDIR/opt/cloudstream-linux/cloudstream-linux.sh"

cp -a "$ROOT_DIR/ui/icons/cloudstream-linux.png" "$APPDIR/cloudstream-linux.png"
cp -a "$ROOT_DIR/ui/icons/cloudstream-linux.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/cloudstream-linux.png"
ln -sf "cloudstream-linux.png" "$APPDIR/.DirIcon"

cat > "$APPDIR/cloudstream-linux.desktop" <<'EOF'
[Desktop Entry]
Name=CloudStream Linux
Comment=Lightweight CloudStream client for Linux
Exec=AppRun
Icon=cloudstream-linux
Terminal=false
Type=Application
Categories=AudioVideo;Video;Player;
StartupWMClass=cloudstream-linux
EOF

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
exec "$HERE/opt/cloudstream-linux/cloudstream-linux.sh" "$@"
EOF
chmod +x "$APPDIR/AppRun"

APPIMAGETOOL="${APPIMAGETOOL:-appimagetool}"
if ! command -v "$APPIMAGETOOL" >/dev/null 2>&1; then
  echo "appimagetool not found in PATH."
  exit 1
fi

ARCH=x86_64 "$APPIMAGETOOL" --no-appstream "$APPDIR" "$OUT_DIR/CloudStream-Linux-${VERSION}-x86_64.AppImage"
echo "Built $OUT_DIR/CloudStream-Linux-${VERSION}-x86_64.AppImage"
