# Security Policy

## Supported Versions

Security fixes and updates are applied to the latest release and `main` branch.

| Version | Supported |
| --- | --- |
| `v1.0.x` / `main` | Yes |
| Older local builds | No |

## Scope

In scope for security reports:
- Vulnerabilities in **CloudStream Linux** UI (`ui/`), IPC communication (`bridge_client.py`), download path handling (`downloader.py`), or local SQLite handling (`db.py`).
- Unsafe command execution, privilege escalation, or packaging issues in `install.sh`, `packaging/`, or `cs3-bridge/`.

Out of scope:
- Malicious code or broken endpoints inside unrelated **third-party `.cs3` extensions** installed manually by the user. Users should only install `.cs3` extensions from repositories they trust.

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub Issues.**

Instead, please use GitHub's private reporting feature:
- Open a private report at: **https://github.com/The-Kavya/Cloudstream-Linux/security/advisories/new**

Include:
1. A clear description of the vulnerability and potential impact.
2. Steps to reproduce or a minimal proof of concept.
3. Affected file paths, version, and Linux distribution.

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.
