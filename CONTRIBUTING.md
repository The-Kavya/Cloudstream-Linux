# Contributing to CloudStream Linux

Thank you for helping improve **CloudStream Linux**! Please read these guidelines before opening an issue or submitting a pull request.

## Scope & Legal Rules

- This repository only hosts the **CloudStream Linux desktop client**, **`.cs3` JVM compatibility bridge**, and **Linux packaging scripts**.
- **Do not** submit pull requests or issues containing third-party `.cs3` extension source code, plugin repository URLs, shortcodes, or copyrighted media links.
- Follow our [Code of Conduct](CODE_OF_CONDUCT.md) and review [DMCA](DMCA.md) and [EUCD](EUCD.md).

## Project Layout

- `ui/` — Python 3 GTK 3 + Cairo UI (`app.py`, `player.py`, `db.py`, `bridge_client.py`, `downloader.py`, `trackers.py`, `style.css`).
- `cs3-bridge/` — Kotlin + Java JVM host (`Cs3BridgeMain.kt`, `lib-jvm/`, Android compatibility shims).
- `packaging/` & `build-releases.sh` — `.deb`, `.tar.gz`, `.rpm`, `AppImage`, and Arch `PKGBUILD` definitions.

## Development Setup

### 1. System Dependencies (Debian / Ubuntu / Linux Mint)

```bash
sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 python3-requests libmpv2 mpv openjdk-17-jdk
```

*(Use `libmpv1` on older Debian/Ubuntu releases if `libmpv2` is unavailable.)*

### 2. Build the `.cs3` JVM Bridge

```bash
cd cs3-bridge
./gradlew distLibs
cd ..
```

### 3. Run Locally

```bash
./cloudstream-linux.sh
```

To keep test data isolated from your personal config, set:

```bash
CLOUDSTREAM_DATA_DIR=/tmp/cs-dev-data ./cloudstream-linux.sh
```

## Verification Checklist Before Opening a PR

1. Compile-check Python modules:
   ```bash
   python3 -m py_compile ui/*.py
   ```
2. Rebuild the Kotlin/JVM bridge if you modified `cs3-bridge/`:
   ```bash
   cd cs3-bridge && ./gradlew distLibs && cd ..
   ```
3. Verify no personal paths (`/home/...`) or `data/` files are tracked:
   ```bash
   git status
   ```
4. Keep changes focused, clean, and well-scoped.

## Pull Request Process

1. Fork the repository and create a branch from `main`.
2. Make your changes and test on your Linux environment.
3. Fill out the [Pull Request Template](.github/PULL_REQUEST_TEMPLATE.md) clearly, listing test steps and screenshots/logs if relevant.
4. Keep commits clear and concise.
