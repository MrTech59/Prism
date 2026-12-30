# Third-party notices and licence inventory

Prism is distributed under the MIT License in the repository's [LICENSE](../LICENSE) file. That licence applies to the Prism-authored material covered by it; it does not relicense third-party dependencies, model weights, voice models, scanner binaries, container base images or other downloaded assets.

This document is an initial inventory, not a completed software bill of materials (SBOM) and not a substitute for the licence texts shipped with each dependency. Before redistributing binaries, installers, container images or an app-store build, generate a version-pinned SBOM for the exact release, verify every component's licence and include required notices and source offers.

The repository's Security, Tests and SBOM workflow generates CycloneDX JSON artifacts for the resolved Python environment and Android Gradle dependency graph on pushes, pull requests, manual runs and published releases. Download and archive those artifacts from the corresponding GitHub Actions run. The generated SBOMs do not automatically cover every optional external service, user-installed MCP server, downloaded model/voice file or deployment-specific container; inventory those separately.

## Direct dependencies visible in the repository

The following are direct dependencies declared in the current `requirements.txt` and `android/app/build.gradle.kts` at the time this inventory was updated. Version ranges in `requirements.txt` are not lockfiles, so the exact installed versions can differ between installs. This list is not exhaustive: transitive dependencies are also included in installed builds.

### Python

| Package | Declared requirement | Licence verification |
|---|---|---|
| FastAPI | `fastapi>=0.115` | Verify exact resolved release and licence |
| Uvicorn | `uvicorn[standard]>=0.30` | Verify exact resolved release and licence |
| HTTPX | `httpx>=0.27` | Verify exact resolved release and licence |
| Pydantic Settings | `pydantic-settings>=2.5` | Verify exact resolved release and licence |
| python-multipart | `python-multipart>=0.0.9` | Verify exact resolved release and licence |
| pypdf | `pypdf>=4.0` | Verify exact resolved release and licence |
| Piper TTS | `piper-tts>=1.3` | Verify code and separately downloaded voice-model licences |
| MCP SDK | `mcp>=1.12,<2` | Verify exact resolved release and licence |
| websockets | `websockets>=12` | Verify exact resolved release and licence |
| PyMuPDF | `pymupdf>=1.24` | Review the exact PyMuPDF/MuPDF licence option and distribution obligations |
| pytesseract | `pytesseract>=0.3.10` | Verify exact resolved release and licence |
| Pillow | `Pillow>=12.0` | Verify exact resolved release and licence |
| FastEmbed | `fastembed>=0.4` | Verify package and downloaded model licences |
| qrcode | `qrcode>=7.4,<9` | Verify exact resolved release and licence |

### Android

| Dependency | Declared version | Licence verification |
|---|---|---|
| AndroidX Compose BOM | 2024.12.01 | Verify resolved artifacts and notices |
| AndroidX Activity Compose | 1.9.3 | Verify resolved artifact |
| AndroidX Lifecycle | 2.8.7 | Verify resolved artifacts |
| AndroidX Navigation Compose | 2.8.5 | Verify resolved artifact |
| OkHttp | 4.12.0 | Verify resolved artifact |
| kotlinx.serialization JSON | 1.7.3 | Verify resolved artifact |
| kotlinx.coroutines Android | 1.9.0 | Verify resolved artifact |
| Coil Compose | 2.7.0 | Verify resolved artifact |
| Markwon | 4.6.2 | Verify resolved artifact |
| AndroidX Camera | 1.4.2 | Verify resolved artifacts |
| Google ML Kit Barcode Scanning | 17.3.0 | Verify Google SDK terms and notices |

## Other components and assets to inventory

Also check and record the exact versions, source URLs, licence terms and required notices for:

- Tesseract OCR executable and language data, if installed or bundled by the operator.
- Piper voice model files downloaded or uploaded for use with the app.
- FastEmbed embedding model files (including bge-small) and any model tokenizer/config assets.
- Docker base images and the Prism audit / code-execution images.
- Semgrep, Gitleaks and OSV-Scanner binaries or images.
- Any Android SDK / Google Play services included in release builds.
- Fonts, icons, screenshots, sample documents and other media.
- Any MCP servers or plugins distributed alongside Prism.

## Release process

For each release:

1. Resolve and pin dependencies for the release environment.
2. Generate an SBOM (for example, CycloneDX or SPDX) covering Python, Android, containers and bundled assets.
3. Check the actual licence file and copyright notices for every component and transitive dependency.
4. Review copyleft, attribution, notice, source-disclosure and redistribution obligations with particular attention to binaries and bundled assets.
5. Include all required notices in source distributions, installer packages, container images and Android distributions as applicable.
6. Record the SBOM and review outcome against the release tag.

Do not describe Prism as “entirely MIT licensed” or “all permissive” unless this has been verified for the exact release and all bundled components.
