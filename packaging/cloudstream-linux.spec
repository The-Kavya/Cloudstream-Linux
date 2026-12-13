%global _binaries_in_noarch_packages_terminate_build 0

Name:           cloudstream-linux
Version:        %{?_version}%{!?_version:1.0.0}
Release:        1%{?dist}
Summary:        Lightweight CloudStream desktop client for Linux
License:        GPL-3.0-or-later
URL:            https://github.com/The-Kavya/Cloudstream-Linux
BuildArch:      noarch

Requires:       python3
Requires:       python3-gobject
Requires:       gtk3
Requires:       gdk-pixbuf2
Requires:       python3-requests
Requires:       mpv
Requires:       mpv-libs
Requires:       java-17-openjdk-headless

%description
Native GTK 3 and libmpv Linux desktop client with a Kotlin/JVM .cs3 extension compatibility bridge.

%install
rm -rf %{buildroot}
mkdir -p %{buildroot}/opt/cloudstream-linux/cs3-bridge/dist \
         %{buildroot}/opt/cloudstream-linux/tools \
         %{buildroot}/usr/bin \
         %{buildroot}/usr/share/applications \
         %{buildroot}/usr/share/icons/hicolor/256x256/apps

cp -a %{_sourcedir}/app/cloudstream-linux.sh %{buildroot}/opt/cloudstream-linux/
cp -a %{_sourcedir}/app/ui %{buildroot}/opt/cloudstream-linux/
find %{buildroot}/opt/cloudstream-linux/ui -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
cp -a %{_sourcedir}/app/cs3-bridge/dist/libs %{buildroot}/opt/cloudstream-linux/cs3-bridge/dist/
cp -a %{_sourcedir}/app/tools/dex-tools-v2.4 %{buildroot}/opt/cloudstream-linux/tools/
for doc in LICENSE DMCA.md EUCD.md THIRD_PARTY_NOTICES.md; do
  [ -f "%{_sourcedir}/app/${doc}" ] && cp -a "%{_sourcedir}/app/${doc}" %{buildroot}/opt/cloudstream-linux/
done
chmod 0755 %{buildroot}/opt/cloudstream-linux/cloudstream-linux.sh
ln -s /opt/cloudstream-linux/cloudstream-linux.sh %{buildroot}/usr/bin/cloudstream-linux
cp -a %{_sourcedir}/app/ui/icons/cloudstream-linux.png %{buildroot}/usr/share/icons/hicolor/256x256/apps/cloudstream-linux.png

cat > %{buildroot}/usr/share/applications/cloudstream-linux.desktop <<'EOF'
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

%files
/opt/cloudstream-linux
/usr/bin/cloudstream-linux
/usr/share/applications/cloudstream-linux.desktop
/usr/share/icons/hicolor/256x256/apps/cloudstream-linux.png
