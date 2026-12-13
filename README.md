# CloudStream Linux

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Platform: Linux](https://img.shields.io/badge/Platform-Linux-1793d1.svg)](https://github.com/The-Kavya/Cloudstream-Linux)
[![GitHub Releases](https://img.shields.io/github/v/release/The-Kavya/Cloudstream-Linux?label=Download&color=10b981)](https://github.com/The-Kavya/Cloudstream-Linux/releases)

> **Warning**
>
> CloudStream Linux does not come with any built-in video sources or preinstalled extensions. Any third-party repositories, plugins, or streams must be added by the user. See [DMCA](DMCA.md) and [EUCD](EUCD.md) for legal notices.

## Table of Contents

- [About](#about)
  - [Copyright Notice](#copyright-notice)
- [Features](#features)
- [Architecture](#architecture)
- [Installation](#installation)
  - [Debian / Ubuntu / Linux Mint (`.deb`)](#debian--ubuntu--linux-mint-deb)
  - [Portable Archive (`.tar.gz`)](#portable-archive-tar-gz)
  - [Fedora / RHEL (`.rpm`)](#fedora--rhel-rpm)
  - [AppImage](#appimage)
  - [Arch Linux (`PKGBUILD`)](#arch-linux-pkgbuild)
  - [Run from Source](#run-from-source)
- [Legal & Compliance](#legal--compliance)
- [Contributing](#contributing)
  - [Issues & Feature Requests](#issues--feature-requests)
- [Overview Graph](#overview-graph)

## About

**CloudStream Linux** is a native, lightweight Linux desktop client inspired by [recloudstream/cloudstream](https://github.com/recloudstream/cloudstream). Built with **GTK 3** and **libmpv** on the frontend and a **Kotlin/JVM `.cs3` plugin bridge** (`cs3-bridge`) powered by `dex2jar` + Android compatibility shims on the backend, it runs smoothly even on older or low-memory laptops without Android emulation overhead.

### Copyright Notice

CloudStream Linux does not store, host, index, or distribute any media content. All extensions loaded into the application are developed and hosted independently by third parties. Please read our [DMCA](DMCA.md), [EUCD](EUCD.md), [GPL-3.0 License](LICENSE), and [Third-Party Notices](THIRD_PARTY_NOTICES.md).

## Features

- **Native Lightweight GTK 3 UI:** Fast startup, low memory footprint, collapsible sidebar, customizable accent colors, posters & crew metadata enrichment.
- **Compatible with `.cs3` Extensions & Repos:** Supports adding CloudStream extension repositories (including shortcodes and URLs), searching across all installed providers or a single provider, and managing enabled plugins.
- **Built-in `libmpv` Media Player:**
  - VLC-inspired minimal bottom controls, source/quality picker, subtitle picker, audio track selector, speed & aspect-ratio controls, screen lock, fullscreen auto-hide HUD, and configurable keyboard seek shortcuts.
  - **Intro / Outro Skip & Auto-Next Episode:** Automatic timestamp lookups via AniSkip, IntroDB, and TheIntroDB with synchronized progress markers.
- **Downloads & Library:** Concurrent media + subtitle downloading to your chosen folder, Continue Watching tracking, Watch History, Bookmarks/Library categories, and Backup/Restore.
- **External Subtitles & Trackers:** OpenSubtitles lookup and AniList tracker sync.
- **Search UX:** Search suggestions, per-provider grouped results, media-type filters, and removable search history.

## Architecture

- `ui/` — Python 3 + PyGObject (GTK 3 / Cairo / `libmpv` bindings) desktop interface, local SQLite state, download manager, and tracker clients.
- `cs3-bridge/` — Kotlin + Java JVM daemon translating Android `.cs3` bytecode via `tools/dex-tools-v2.4/` and exposing CloudStream provider/extractor APIs over local JSON IPC.
- `packaging/` & `build-releases.sh` — Packaging definitions for `.deb`, `.tar.gz`, `.rpm`, `AppImage`, and Arch `PKGBUILD`.

## Installation

Grab the latest release from [GitHub Releases](https://github.com/The-Kavya/Cloudstream-Linux/releases), or install from source.

### Debian / Ubuntu / Linux Mint (`.deb`)

```bash
sudo apt update
sudo apt install ./cloudstream-linux_*.deb
```

Launch from your application menu (`CloudStream Linux`) or run `cloudstream-linux` in a terminal.

### Portable Archive (`.tar.gz`)

```bash
tar -xzf cloudstream-linux-*-linux-x86_64.tar.gz
cd cloudstream-linux-*/
./install.sh --local   # installs to ~/.local/opt/cloudstream-linux + desktop entry
```

Or run directly in portable mode without installing:

```bash
./cloudstream-linux.sh
```

### Fedora / RHEL (`.rpm`)

```bash
sudo dnf install ./cloudstream-linux-*.rpm
```

### AppImage

```bash
chmod +x CloudStream-Linux-*.AppImage
./CloudStream-Linux-*.AppImage
```

*(Ensure `mpv`/`libmpv`, `python3-gi`, and Java 17 are installed on your host system if your distro does not bundle them.)*

### Arch Linux (`PKGBUILD`)

```bash
cd packaging
makepkg -si
```

### Run from Source

Runtime dependencies (Ubuntu / Debian / Linux Mint):

```bash
sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 python3-requests libmpv2 mpv openjdk-17-jre
```

*(On older Ubuntu/Debian releases, use `libmpv1` instead of `libmpv2`.)*

Build the Kotlin bridge (`cs3-bridge/dist/libs`) and launch:

```bash
cd cs3-bridge
./gradlew distLibs
cd ..
./cloudstream-linux.sh
```

## Documentation & Wiki

Full setup guides, player shortcuts, storage paths, and troubleshooting notes live in the [Project Wiki](https://github.com/The-Kavya/Cloudstream-Linux/wiki).

## Legal & Security

- [LICENSE](LICENSE) — GNU General Public License v3.0 (GPL-3.0)
- [SECURITY.md](SECURITY.md) — Vulnerability disclosure & supported versions
- [DMCA.md](DMCA.md) — Digital Millennium Copyright Act notice
- [EUCD.md](EUCD.md) — European Union Copyright Directive notice
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) — Attribution for `recloudstream/cloudstream`, `dex2jar`, and runtime libraries

## Contributing

Contributions, bug fixes, packaging improvements, and UI polish are welcome via Pull Requests. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and our [Code of Conduct](CODE_OF_CONDUCT.md) before getting started.

### Issues & Feature Requests

We welcome bug reports and feature suggestions through our [Issue Chooser](https://github.com/The-Kavya/Cloudstream-Linux/issues/new/choose). Before opening a new ticket:

1. Search [existing issues](https://github.com/The-Kavya/Cloudstream-Linux/issues) to avoid duplicates.
2. Remember that broken third-party `.cs3` sites or provider requests belong to third-party extension authors, not this client repository.
3. Include your Linux distribution, installation method, and terminal output when reporting bugs.

- [Bug Report Template](https://github.com/The-Kavya/Cloudstream-Linux/issues/new?labels=bug&template=bug_report.yml)
- [Feature Request Template](https://github.com/The-Kavya/Cloudstream-Linux/issues/new?labels=enhancement&template=feature_request.yml)

## Overview Graph

<p align="center">
  <img src="assets/cloudstream-linux-graph.svg" alt="CloudStream Linux Platform Overview" width="100%"/>
</p>
