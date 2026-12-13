# Third-Party Notices

**CloudStream Linux** incorporates, links against, or interacts with third-party open-source software and external metadata services. We gratefully acknowledge the authors and contributors of each component below.

## 1. Bundled or Source-Included Open-Source Components

| Component | License | Usage | Reference |
| --- | --- | --- | --- |
| **CloudStream (`recloudstream/cloudstream`)** | GNU General Public License v3.0 (GPL-3.0) | Upstream multiplatform `library` plugin/extractor APIs (`commonMain`, `jvmCommonMain`, `jvmMain`) and application icon | https://github.com/recloudstream/cloudstream |
| **dex2jar / dex-tools (`pxb1988/dex2jar`)** | Apache License 2.0 | Converts Android `.dex` bytecode inside `.cs3` archives to JVM `.jar` bytecode at runtime (`tools/dex-tools-v2.4/`) | `tools/dex-tools-v2.4/LICENSE.txt`, `tools/dex-tools-v2.4/NOTICE.txt` |

### Upstream JVM Dependencies Resolved by `cs3-bridge`
`cs3-bridge` uses Gradle to resolve standard open-source libraries including Kotlin stdlib/coroutines/serialization/datetime, Ktor, NiceHttp (`com.github.Blatzar:NiceHttp`), Jsoup / Ksoup, Jackson, Mozilla Rhino (`org.mozilla:rhino`), NewPipeExtractor (`com.github.teamnewpipe:NewPipeExtractor`), AndroidX Annotation, and cryptography-kotlin. Each library remains governed by its respective upstream open-source license.

## 2. Linux System Runtime Dependencies

| Dependency | Typical License | Role |
| --- | --- | --- |
| **Python 3 + PyGObject (GTK 3 / Cairo / GdkPixbuf)** | PSF / LGPL-2.1+ | Native lightweight Linux desktop UI (`ui/`) |
| **libmpv / mpv (`libmpv2` / `libmpv1`)** | GPL-2.0+ / LGPL-2.1+ | Embedded hardware-accelerated video playback, subtitles, audio tracks, and seeking |
| **yt-dlp** | Unlicense | Fallback media/trailer resolution |
| **OpenJDK 17+** | GPL-2.0 with Classpath Exception | Runs the local `cs3-bridge` JVM host for `.cs3` plugins |
| **python3-requests** | Apache License 2.0 | HTTP requests for tracker, subtitle, and bridge communication |

## 3. Optional External APIs (Runtime Network Services)

When used, optional metadata, subtitle, intro-skip, or tracker features query third-party public APIs directly from the user's machine:

- **AniList GraphQL API** (library sync & search suggestions)
- **MyAnimeList (Jikan) / Cinemeta / TVMaze** (metadata & episode enrichment)
- **OpenSubtitles REST / Stremio subtitle endpoints** (external subtitle lookup)
- **AniSkip / IntroDB / TheIntroDB** (community intro/outro timestamps)

Users are responsible for respecting the Terms of Service of any external API they choose to use.
