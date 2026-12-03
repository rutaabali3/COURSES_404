# DRIVE TO WEBM AUTOMATED ENCRYPTED VIDEO PIPELINE

<p align="center">
  <img src="https://img.shields.io/badge/Pipeline-Parallel%20Fan--Out-blue?style=for-the-badge&logo=githubactions" alt="Pipeline Parallel Fan-Out" />
  <img src="https://img.shields.io/badge/Encryption-AES--256--CTR-red?style=for-the-badge&logo=openssl" alt="Encryption AES-256-CTR" />
  <img src="https://img.shields.io/badge/Format-MP4%20%2B%20WebM-green?style=for-the-badge&logo=ffmpeg" alt="Format MP4 and WebM" />
  <img src="https://img.shields.io/badge/Decryption-Client--Side%20WebCrypto-orange?style=for-the-badge&logo=javascript" alt="Decryption WebCrypto" />
  <img src="https://img.shields.io/badge/Storage-Zero--Repo%20Footprint-purple?style=for-the-badge" alt="Storage Zero Repo Footprint" />
</p>

---

## OVERVIEW

This repository implements an automated, zero-repository-storage, end-to-end course video ingestion, processing, encryption, and delivery pipeline.

Git itself acts only as an **orchestration queue and static frontend host**. Scheduled every 2 hours (`17 */2 * * *`), GitHub Actions runs a 3-stage pipeline built on [pipeline.py](.github/scripts/pipeline.py):

1. **`plan`** fetches the catalog API (`COURSE_API`), manual `links.txt`, `api-progress.json`, and live GitHub Releases, deduplicates across all sources, and slices up to `BATCH_SIZE` (`15`) unique courses into a matrix (`12` runs/day x `15` = up to `180` course attempts/day, comfortably processing `50+` courses/day).
2. **`process-course`** fans out up to `12` parallel Ubuntu runners (1 course per runner, `120` minute timeout). Each runner downloads the full Google Drive folder or file, skips non-video companion documents during fallback salvage, verifies 100% of required videos succeeded, stream-copies or fast-encodes up to `VIDEO_WORKERS` (`3`) videos concurrently, encrypts with AES-256-CTR, uploads to a **draft** release (`drive-<drive_id>`), and publishes the release **only when every asset verifies clean**.
3. **`finalize`** deploys the optional Cloudflare Worker proxy, refreshes `docs/` site configuration and SEO files, merges all worker result artifacts into unified `api-progress.json`, prunes completed manual links from `links.txt`, and pushes a single atomic commit to `main`.

Visitors browse and stream courses directly from `docs/` via GitHub Pages or Vercel, where the W3C Web Crypto API decrypts `.mp4.enc` and `.webm.enc` assets client-side inside the browser.

---

## NAVIGATION

<details open>
<summary><b>Click to expand Table of Contents</b></summary>

1. [Key Features](#key-features)
2. [Architecture Overview](#architecture-overview)
3. [How the Pipeline Works](#how-the-pipeline-works)
   - [Stage 1: Planning & Cross-Catalog Deduplication (`plan`)](#stage-1-planning--cross-catalog-deduplication-plan)
   - [Stage 2: 3-Layer Download & Completeness Gate (`process-course`)](#stage-2-3-layer-download--completeness-gate-process-course)
   - [Stage 3: Probe, Fast Remux / Transcode & Size Cap](#stage-3-probe-fast-remux--transcode--size-cap)
   - [Stage 4: AES-256 Encryption & Atomic Draft-to-Publish](#stage-4-aes-256-encryption--atomic-draft-to-publish)
   - [Stage 5: Single-Commit State & Site Finalization (`finalize`)](#stage-5-single-commit-state--site-finalization-finalize)
   - [Release Audit, Cleanup & Re-Queuing (`cleanup-releases.yml`)](#release-audit-cleanup--re-queuing-cleanup-releasesyml)
   - [Static Frontend & WebCrypto Playback (`docs/`)](#static-frontend--webcrypto-playback-docs)
4. [File System Map](#file-system-map)
5. [Step-by-Step Deployment Runbook](#step-by-step-deployment-runbook)
6. [Multi-Platform Hosting & Private Mode](#multi-platform-hosting--private-mode)
7. [Configuration Reference](#configuration-reference)
8. [SEO & Search Console Setup](#seo--search-console-setup)
9. [Troubleshooting Guide](#troubleshooting-guide)
10. [Course Sources & Community Channels](#course-sources--community-channels)
11. [Contributing & Licensing](#contributing--licensing)

</details>

---

## KEY FEATURES

- **Zero Storage Repository Footprint**: Git stores workflows, static `docs/` assets, `links.txt`, and unified `api-progress.json`. Binary media lives exclusively on GitHub Releases.
- **High-Throughput Parallel Fan-Out**: `plan` dispatches up to `12` concurrent `process-course` runners (`BATCH_SIZE: 15` every 2 hours), handling 50+ courses per day without runner collisions.
- **Atomic Zero-Partial-Release Gate**: Courses upload to draft `drive-<drive_id>` releases and publish only if 100% of required videos download, transcode, encrypt, and upload intact. Incomplete runs delete their draft and record `failed` for retry.
- **Cross-Catalog Deduplication**: Deduplicates by numeric course `id`, Google Drive folder/file `drive_id`, and normalized course title across `api-progress.json` and live published GitHub Releases.
- **Instant Stream-Copy + Fast Transcode**: In `OUTPUT_FORMAT: auto` (default), compatible H.264/AAC MP4 and VP8/VP9/AV1 WebM files stream-copy without re-encoding; incompatible codecs fast-transcode via `libx264` (`-preset veryfast -crf 24`), and assets over `1950 MiB` auto-shrink to fit GitHub's `2 GiB` release asset limit.
- **Automated Release Cleanup & Re-Queuing**: Dedicated [cleanup-releases.yml](.github/workflows/cleanup-releases.yml) workflow audits Releases with a `dry_run` preview, purges drafts/incomplete/duplicate releases, and resets affected courses to `pending_requeue`.
- **Zero-Login WebCrypto Playback**: Both `.mp4.enc` and `.webm.enc` assets decrypt in the browser using PBKDF2 SHA-256 (`600,000` iterations) + AES-256-CTR, with optional HTTP Byte-Range CORS streaming via Cloudflare Workers.

---

## ARCHITECTURE OVERVIEW

```
               CATALOG API (`COURSE_API`) + `links.txt` + `api-progress.json`
                                             |
                                             v
                   +----------------------------------------------------+
                   | Stage 1: `plan` (ubuntu-latest, 10m timeout)       |
                   | Deduplicate ID, drive_id, title vs live Releases   |
                   | Output matrix of up to `BATCH_SIZE` (15) courses   |
                   +-------------------------+--------------------------+
                                             |
                                             v
             +--------------------------------------------------------------+
             | Stage 2: `process-course` matrix (up to 12 parallel, 120m)   |
             +--------------------------------------------------------------+
             | 1. Download (gdown -> per-file video salvage + form curl)    |
             | 2. Gate: abort immediately if ANY required video fails       |
             | 3. `ffprobe` filter + stream-copy MP4/WebM or fast libx264   |
             | 4. Auto-shrink files > 1950 MiB; encrypt AES-256-CTR         |
             | 5. Upload to DRAFT `drive-<drive_id>`, verify count, publish |
             |    (delete draft & tag cleanly if any asset fails)           |
             +---------------+------------------------------+---------------+
                             |                              |
                             v                              v
         +-----------------------------------+  +----------------------------------+
         | GitHub Release (`drive-<id>`)     |  | Stage 3: `finalize` (15m)        |
         | Complete AES-256 `.mp4/.webm.enc` |  | Deploy CF Worker -> docs/proxy   |
         | Up to 2 GiB per encrypted asset   |  | Update auth/site-config/SEO      |
         +-------------------+---------------+  | Merge `result-*` -> 1 commit     |
                             |                  +----------------------------------+
                             | (GitHub Releases API + optional Cloudflare Range Proxy)
                             v
         +------------------------------------------------------------------+
         | Static Frontend (`docs/` on GitHub Pages or Vercel)              |
         | `index.html` -> `library.html` -> `course.html` +                |
         | `player-engine.js` (WebCrypto AES-256-CTR decrypt + playback)    |
         +------------------------------------------------------------------+

   Maintenance: `.github/workflows/cleanup-releases.yml` (manual `workflow_dispatch`)
     Audit -> purge drafts/incomplete/duplicates -> re-queue into `api-progress.json`
```

See [DIAGRAM.md](DIAGRAM.md) for detailed flow and lifecycle diagrams.

---

## HOW THE PIPELINE WORKS

### Stage 1: Planning & Cross-Catalog Deduplication (`plan`)

The `plan` job invokes `pipeline.py plan` and builds a collision-free matrix before any runner starts:

1. **Unified Progress State**: Loads `api-progress.json` (migrating any legacy `api-progress-w*.json` files automatically).
2. **Duplicate Exclusion Sets**: Builds skip sets for:
   - Courses already `done` or `duplicate` in `api-progress.json`.
   - Courses that reached `attempts >= MAX_ATTEMPTS` (`2` by default) while `status == "failed"`.
   - All live, non-draft GitHub Releases with at least one `.mp4.enc` or `.webm.enc` asset (matching `drive-<drive_id>` tag IDs and `normalize_title()` strings).
3. **Priority Queueing**:
   - Manual Google Drive URLs in `links.txt` are queued first (deduplicated against live `drive_id` values).
   - Remote catalog courses from `COURSE_API` fill the remaining slots up to `BATCH_SIZE` (`15`).
   - Catalog entries whose `drive_id`, normalized title, exhausted Drive ID, or batch entry collide with existing items are logged in `plan-meta.json` so `finalize` marks them `"duplicate"` in `api-progress.json`.
4. **Short-Circuit**: If `batch` is empty, `has_workers` is `false` so zero runner containers are spun up (`finalize` still runs if duplicate cleanup or manual `links.txt` pruning is needed).

### Stage 2: 3-Layer Download & Completeness Gate (`process-course`)

Up to `12` courses execute concurrently (`fail-fast: false`, `timeout-minutes: 120`):

1. **Layer 1 (`gdown`)**: Downloads single Drive files or full `--folder` directory trees (`1500s` timeout for folders).
2. **Layer 2 (Per-File Folder Salvage with Non-Video Filtering)**: When a bulk `--folder` download aborts partway (for example due to a corrupt attachment, 50-file bulk warning, or rate-limited asset), the worker runs `gdown --json --folder` to enumerate all files in the Drive folder and filters out companion non-video extensions (`NON_VIDEO_SKIP_EXT`, including `.pdf`, `.txt`, `.doc`, `.docx`, `.xls`, `.xlsx`, `.ppt`, `.pptx`, `.csv`, `.md`, `.url`, `.html`, `.jpg`, `.png`, `.srt`, `.vtt`, `.json`, `.xml`, etc.). Only video/media paths are downloaded with `max_workers=2`.
3. **Layer 3 (`curl` Cookie + Form Fallback)**: Each per-file attempt falls back from `gdown` to `curl_download_file`, targeting `drive.usercontent.google.com/download?id=...&export=download&confirm=t` with a persistent cookie jar (`-c`/`-b`) and HTML `<form>` parsing to extract Drive's hidden confirmation inputs (`uuid`, `confirm`, `at`) on large files.
4. **Strict Completeness Gate**: If **any** required video file fails across retries (e.g., `Google Drive - Quota exceeded` 24-hour download limit or Drive `404`), or zero valid video streams are found, the runner aborts before creating a GitHub Release and writes `status: "failed"` (`incomplete_download` / `no_videos_found`) to its `result-*.json` artifact.

### Stage 3: Probe, Fast Remux / Transcode & Size Cap

Every downloaded file is inspected with `ffprobe -show_streams`:

- **Non-Video Cleanup**: Files without a video stream, or still-image codecs (`mjpeg`, `png`, `webp`, etc.), are deleted immediately.
- **Filename Normalization**: Path segments are normalized with `sanitize_segment()` (stripping `@Ahm7Tech` spam markers, illegal characters, and `#` so `gh release upload` never misreads `path#label` delimiters) and de-duplicated within the release so same-named lessons in different subfolders never collide.
- **`OUTPUT_FORMAT: auto` (Default)**:
  - **Stream-copy MP4**: H.264 (`yuv420p`, `yuvj420p`, `nv12`, or unspecified) + AAC/MP3/no-audio in MP4/MOV/M4V/3GP containers remuxes via `-c copy -movflags +faststart` in ~1 second per file.
  - **Stream-copy WebM**: VP8/VP9/AV1 + Opus/Vorbis/no-audio in WebM containers remuxes via `-c copy`.
  - **Fast Transcode Fallback**: Other codecs/containers transcode to browser-playable MP4 via `libx264 -preset veryfast -crf 24` + `aac` (`AUDIO_KBPS`, default `128k`).
- **`OUTPUT_FORMAT: webm`**: Stream-copies compatible WebM or transcodes via `libvpx-vp9 -crf <VP9_CRF> -b:v 0 -deadline realtime -cpu-used 6 -row-mt 1` + `libopus`.
- **2 GiB Release Limit Guard**: If any output video exceeds `1950 MiB` (`MAX_ASSET_BYTES`), `pipeline.py` calculates a safe target bitrate for `1800 MiB` (`TARGET_FIT_BYTES`) and re-encodes (capping width at `1280px`) so the encrypted `.enc` asset stays safely under GitHub's `2 GiB` limit.

### Stage 4: AES-256 Encryption & Atomic Draft-to-Publish

Videos run through `VIDEO_WORKERS` (`3` concurrent threads per runner):

1. **Encryption**: Each video is encrypted via OpenSSL (`openssl enc -aes-256-ctr -pbkdf2 -iter 600000 -salt`) using `SITE_ID:SITE_PASSWORD` (refusing to run if secrets are unset). Plaintext files are deleted immediately after encryption and verified `Salted__` header check.
2. **Draft Release Creation**: Any leftover draft for `drive-<drive_id>` is removed (if an already-published non-draft release exists for that tag, the duplicate course skips cleanly). A fresh `--draft` release is created first.
3. **Upload & Remote Asset Verification**: Each `.mp4.enc` or `.webm.enc` asset is uploaded with retry (`upload_asset_with_retry`) using explicit `path#label` upload specs. Before publishing, the worker queries `gh release view <tag> --json assets` and verifies `len(ready_assets) == len(tasks)` (every asset in state `uploaded` with `size > 32`).
4. **Atomic Publish or Rollback**: Only when verification passes is `--draft=false` applied with a generated file manifest table. On any processing or upload error, `gh release delete <tag> --yes --cleanup-tag` deletes the incomplete draft cleanly.

### Stage 5: Single-Commit State & Site Finalization (`finalize`)

Running once after all matrix workers finish (`if: always()`):

1. **GitHub Pages & Cloudflare Worker Proxy**: Ensures GitHub Pages (`/docs` on `main`) is enabled on public repos; if `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` are set, deploys `cloudflare/media-proxy.js` and updates `docs/proxy.js`.
2. **Site & SEO Files**: Writes `docs/auth.js` (`window.SITE_AUTH`), `docs/site-config.js` (`window.SITE_REPO`), `docs/sitemap.xml`, `docs/robots.txt`, and replaces `__SITE_URL__` placeholders across `docs/*.html`.
3. **Unified State Merge**: Downloads `plan-meta` and all `result-*` artifacts, increments `attempts` and updates `api-progress.json` (`done`, `failed`, or `duplicate`; also catching any worker that crashed or timed out), removes legacy `api-progress-w*.json` shards if present, prunes completed manual URLs from `links.txt` on `push`/`schedule` runs (`--update-links`), writes a GitHub Step Summary table, and pushes one atomic commit to `main` (retrying with `git pull --rebase`).

### Release Audit, Cleanup & Re-Queuing (`cleanup-releases.yml`)

The manual **Cleanup Duplicate & Incomplete Releases** workflow (`pipeline.py cleanup-releases`) keeps GitHub Releases and `api-progress.json` synchronized:

- **Inputs** (`Actions -> Cleanup Duplicate & Incomplete Releases -> Run workflow`):
  - `dry_run` (default `true`): Prints full Markdown audit table to the workflow summary without deleting releases or modifying `api-progress.json`.
  - `purge_incomplete` (default `true`): Flags draft releases (`incomplete_draft`), 0-video releases (`empty_or_0_assets`), and legacy `webm-*` releases whose body shows stale uploading text / partial download errors or whose conversion step failed.
  - `requeue_missing` (default `true`): Resets any `done` course in `api-progress.json` that no longer matches a kept complete release (`pending_requeue`, `attempts: 0`).
  - `requeue_failed` (default `false`): Resets `failed` entries (`attempts >= MAX_ATTEMPTS`) back to `pending_requeue` (or marks them `done` if a complete release already exists). Useful after ~24 hours when Google Drive resets temporary `Quota exceeded` blocks.
- **Duplicate Selection Rule**: When multiple clean releases share the same normalized title, the keeper is chosen by:
  1. Highest number of `.mp4.enc`/`.webm.enc` video assets
  2. Largest total video byte size
  3. Canonical `drive-*` tag preference over legacy `webm-*` tags
  4. Newest creation timestamp

All other copies are flagged `duplicate_of:<keeper_tag>` and deleted with `--cleanup-tag` when `dry_run: false`.

### Static Frontend & WebCrypto Playback (`docs/`)

- [library.html](docs/library.html): Fetches up to `100` pages (`MAX_PAGES = 100`, 100 releases/page) via the GitHub Releases API, filters out drafts and empty releases, normalizes/deduplicates titles via `CourseEngine`, renders cards with search/filters/progress tracking in `localStorage`, and opens courses in `course.html`.
- [course.html](docs/course.html) & [player-engine.js](docs/player-engine.js): Parses curriculum sections from release asset names (`Folder__Lesson.mp4.enc` / `.webm.enc`), fetches ciphertext directly or via `docs/proxy.js` (supporting streaming/download progress), derives the AES-256-CTR key/counter in-browser with WebCrypto PBKDF2 (`600,000` iterations), detects `video/mp4` (`ftyp`) or `video/webm` (`1A 45 DF A3`) headers via `detectVideoFormat()`, and plays the Blob URL in HTML5 `<video>`. Supports `?demo=1` preview mode locally without secrets.

---

## FILE SYSTEM MAP

| Path / File | Type | Purpose & Operational Function |
| :--- | :--- | :--- |
| `.github/workflows/drive-to-webm.yml` | Workflow | 3-stage parallel pipeline (`plan` -> `process-course` matrix -> `finalize`), triggered on `links.txt` push, manual dispatch, and `17 */2 * * *` cron. |
| `.github/workflows/cleanup-releases.yml` | Workflow | Manual audit, incomplete/duplicate release purge, and `api-progress.json` re-queue workflow. |
| `.github/scripts/pipeline.py` | Script | Python orchestrator implementing `plan`, `process`, `finalize`, and `cleanup-releases`. |
| `api-progress.json` | State Tracking | Unified catalog progress JSON tracking `done`, `pending_requeue`, `failed` (`attempts`, `last_error`), and `duplicate` entries. |
| `links.txt` | Queue Input | Manual Google Drive URLs (one per line). Completed entries are removed automatically after `push`/`schedule` runs. |
| `docs/index.html` | Frontend | SEO landing page with JSON-LD structured data and OpenGraph metadata. |
| `docs/library.html` | Frontend | Course catalog browser loading published GitHub Releases (`MAX_PAGES = 100`), progress stats, and search. |
| `docs/course.html` | Frontend | Course player UI displaying folder sections, completion toggles, decryption status, and HTML5 video playback. |
| `docs/player-engine.js` | Frontend Lib | Shared WebCrypto AES-256-CTR decryption, `MP4`/`WebM` byte-signature detection, title normalization, and curriculum builder. |
| `docs/theme.css` | Stylesheet | Shared layout and dark UI styling for `docs/`. |
| `docs/auth.js` | Generated | Auto-generated site key configuration (`window.SITE_AUTH`) written by `finalize`. |
| `docs/proxy.js` | Generated | Auto-generated Cloudflare Worker endpoint (`window.MEDIA_PROXY`) written by `finalize`. |
| `docs/site-config.js` | Generated | Auto-generated `{ owner, repo }` config enabling deployment on external static hosts like Vercel. |
| `docs/sitemap.xml` | SEO | Auto-generated XML sitemap populated by `finalize`. |
| `docs/robots.txt` | SEO | Auto-generated crawler directives pointing to `sitemap.xml`. |
| `docs/assets/og-image.png` | Asset | Social share preview image. |
| `cloudflare/media-proxy.js` | Worker Script | Cloudflare Worker adding CORS headers, byte-range proxying, and optional private-repo `GH_TOKEN` auth. |
| `DIAGRAM.md` | Documentation | Structural ASCII diagrams of the batch pipeline and cleanup workflow. |
| `CONTRIBUTING.md` | Guidelines | Contributor rules, local static checks, and style guidelines. |
| `LICENSE` | Legal | MIT Open Source License. |

---

## STEP-BY-STEP DEPLOYMENT RUNBOOK

<details>
<summary><b>Step 1: Create the Repository</b></summary>

1. Navigate to `github.com/new`.
2. Name your repository (e.g., `COURSES_404`).
3. Set Visibility to **Public** (public repositories provide free GitHub Actions minutes on standard Ubuntu runners and free GitHub Pages hosting).
4. Leave "Add a README file" unchecked and click **Create repository**.

</details>

<details>
<summary><b>Step 2: Push the Source Files</b></summary>

```bash
git clone https://github.com/YOUR_USERNAME/YOUR_REPONAME.git
cd YOUR_REPONAME
cp -r /path/to/source/. .
git add -A
git commit -m "Initialize parallel Drive to WebM pipeline"
git branch -M main
git push -u origin main
```

</details>

<details>
<summary><b>Step 3: Configure Required Secrets</b></summary>

1. Go to **Settings -> Secrets and variables -> Actions -> New repository secret**.
2. Add `SITE_ID` (e.g., `courses404`).
3. Add `SITE_PASSWORD` (strong passphrase, 12+ characters).

*Changing `SITE_ID` or `SITE_PASSWORD` later alters the PBKDF2 key for all future encryptions; previously published releases encrypted under old secrets will fail client decryption unless deleted and re-processed.*

</details>

<details>
<summary><b>Step 4: Execute the Pipeline</b></summary>

`Drive to WebM` triggers automatically when `links.txt` changes on `main` or every 2 hours via cron (`17 */2 * * *`). To trigger manually:

1. Open the **Actions** tab on GitHub.
2. Select **Drive to WebM**.
3. Click **Run workflow**, optionally overriding `batch_size` (default `15`) or `output_format` (`auto` or `webm`), then click **Run workflow**.

Up to `12` `process-course` runners will process the selected batch in parallel, followed by `finalize`.

</details>

<details>
<summary><b>Step 5: Verification Checkpoints</b></summary>

| Verification Target | Expected Result |
| :--- | :--- |
| Actions Workflow Run | `plan`, all scheduled `process-course` jobs, and `finalize` show green checkmarks |
| Releases Page | Complete courses publish under `drive-<drive_id>` tags containing `.mp4.enc` / `.webm.enc` assets with `0` leftover drafts |
| Repository State | `api-progress.json` updates in a single `finalize` commit (`links.txt` prunes completed URLs on push/schedule runs) |
| Site Library (`docs/library.html`) | Loads published releases without login prompts and links each card to `course.html?id=...` |
| Sitemap (`docs/sitemap.xml`) | Contains your public repository Pages URL |

</details>

<details>
<summary><b>Step 6: Optional Cloudflare Worker Media Proxy</b></summary>

1. Create a Cloudflare account at `dash.cloudflare.com`.
2. Copy your **Account ID** from the Cloudflare Workers dashboard.
3. Create an API Token using the **Edit Cloudflare Workers** template.
4. Store `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` in GitHub Repository Secrets.
5. On the next `Drive to WebM` run, `finalize` deploys `cloudflare/media-proxy.js` with Wrangler, writes its URL to `docs/proxy.js`, and sets `GH_TOKEN` if `GH_READ_TOKEN` is configured.

</details>

---

## MULTI-PLATFORM HOSTING & PRIVATE MODE

### GitHub Pages

On public repositories, `finalize` automatically enables GitHub Pages serving `/docs` on `main` (`https://YOUR_USERNAME.github.io/YOUR_REPONAME/`).

### Hosting the Site on Vercel

The static frontend runs identically on Vercel:
1. Import the repository at `vercel.com/new`.
2. Set **Root Directory** to `./` and **Output Directory** to `docs`.
3. Deploy; pushes from `finalize` trigger automatic redeploys.

### Private Repository Mode

| Operational Metric | Public Repository | Private Repository |
| :--- | :--- | :--- |
| GitHub Actions Minutes | Unlimited (standard runners) | Included monthly quota (plan usage accordingly) |
| Recommended Schedule | `17 */2 * * *` (`BATCH_SIZE: 15`) | Lower frequency / manual dispatch |
| Site Hosting | GitHub Pages (automatic) | Vercel (static `docs/`) |
| Release Asset Access | Public GitHub API | `GH_READ_TOKEN` secret (`Contents: Read-Only`) proxied by Cloudflare Worker |

---

## CONFIGURATION REFERENCE

Workflow variables are configured under `env:` in [drive-to-webm.yml](.github/workflows/drive-to-webm.yml):

| Parameter / Setting | Default | Description & Impact |
| :--- | :--- | :--- |
| `COURSE_API` | `https://freeapi.pro/api/courses` | Catalog API endpoint (`""` disables API ingestion and processes `links.txt` only). |
| `BATCH_SIZE` | `15` | Maximum unique courses dispatched per run (overridable on manual dispatch). |
| `MAX_ATTEMPTS` | `2` | Maximum attempts for `failed` courses before skipping until re-queued. |
| `OUTPUT_FORMAT` | `auto` | `auto` stream-copies compatible MP4/WebM and fast-transcodes `libx264`; `webm` encodes VP9/Opus `.webm`. |
| `VP9_CRF` | `33` | Quality target (`0-63`) used when `OUTPUT_FORMAT` is `webm`. |
| `AUDIO_KBPS` | `128` | Audio bitrate (`k`) for transcoded audio streams. |
| `KDF_ITER` | `600000` | PBKDF2 SHA-256 iteration count (must match `KDF_ITER` in `docs/player-engine.js`). |
| `VIDEO_WORKERS` | `3` | Concurrent encode/encrypt/upload threads per `process-course` runner. |
| `max-parallel` / `timeout-minutes` | `12` / `120` | Matrix concurrency cap and per-course job timeout in `process-course`. |

---

## SEO & SEARCH CONSOLE SETUP

1. JSON-LD schemas (`WebSite`, `Course`, `FAQPage`) and OpenGraph headers (`docs/assets/og-image.png`) live in `docs/index.html`, with `__SITE_URL__` populated automatically by `finalize`.
2. Add your site in Google Search Console (`search.google.com/search-console`), copy your HTML verification token into `docs/index.html`, and submit `sitemap.xml`.

---

## TROUBLESHOOTING GUIDE

<details>
<summary><b>Worker fails immediately complaining `SITE_ID` or `SITE_PASSWORD` is missing</b></summary>

`process-course` refuses to upload unencrypted media. Add both `SITE_ID` and `SITE_PASSWORD` under **Settings -> Secrets and variables -> Actions** and re-run the workflow.

</details>

<details>
<summary><b>Browser displays decryption errors during playback</b></summary>

Encrypted `.enc` files are bound to the `SITE_ID:SITE_PASSWORD` pair active when they were uploaded. If secrets changed after a release was published, delete the outdated release(s), run **Cleanup Duplicate & Incomplete Releases** (`dry_run: false`, `purge_incomplete: true`, `requeue_missing: true`), and let the next batch re-encrypt them under the active secrets.

</details>

<details>
<summary><b>Courses fail with `incomplete_download` after Google Drive `Quota exceeded`</b></summary>

Public Google Drive folders shared heavily can hit Drive's temporary 24-hour download cap (`Too many users have viewed or downloaded this file recently`). Affected runs abort without creating broken releases and record `failed` (`attempts` incremented). After ~24 hours, run **Actions -> Cleanup Duplicate & Incomplete Releases** with `dry_run: false`, `purge_incomplete: false`, `requeue_missing: false`, and `requeue_failed: true` so the next scheduled run retries them.

</details>

<details>
<summary><b>Removing legacy partial or duplicate releases cleanly</b></summary>

Run **Actions -> Cleanup Duplicate & Incomplete Releases** first with `dry_run: true` to review flagged releases in the Actions summary, then re-run with `dry_run: false`, `purge_incomplete: true`, and `requeue_missing: true`.

</details>

---

## COURSE SOURCES & COMMUNITY CHANNELS

- **Primary Catalog**: [https://ahm7xmakki.com/courses](https://ahm7xmakki.com/courses)
- **WhatsApp Channel - AHM7 Tech**: [https://whatsapp.com/channel/0029VaOqbIr2P59sgcIri51d](https://whatsapp.com/channel/0029VaOqbIr2P59sgcIri51d)
- **WhatsApp Channel - Muhmmad Makki**: [https://whatsapp.com/channel/0029Vb901QrFy724Izy9Wn0m](https://whatsapp.com/channel/0029Vb901QrFy724Izy9Wn0m)
- **WhatsApp Channel - AHM7 Courses**: [https://whatsapp.com/channel/0029VaeW5vf05MUaVgitg30e](https://whatsapp.com/channel/0029VaeW5vf05MUaVgitg30e)
- **WhatsApp Channel - UDEMY AHM7**: [https://whatsapp.com/channel/0029Var82nZCxoAskPVlhM2T](https://whatsapp.com/channel/0029Var82nZCxoAskPVlhM2T)

---

## CONTRIBUTING & LICENSING

- **Contributions**: Read [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines, local testing instructions, and documentation rules.
- **License**: Released under the [MIT License](LICENSE).
