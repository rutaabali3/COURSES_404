# Drive to WebM - Architecture & Flow Diagrams

## The big picture

```
                 ┌─────────────────────────────────────────┐
                 │           CATALOG & MANUAL INPUT         │
                 │  · links.txt: manual Google Drive URLs   │
                 │  · COURSE_API: auto-fed every 2 hours    │
                 │  (triggers: push links.txt, manual, cron)│
                 └────────────────────┬────────────────────┘
                                      │
                                      ▼
                 ┌─────────────────────────────────────────┐
                 │     STAGE 1: plan (dedup & batching)    │
                 │  · merges api-progress.json + live      │
                 │    GitHub Releases + COURSE_API         │
                 │  · deduplicates by id, drive_id, title  │
                 │  · emits up to BATCH_SIZE=15 matrix     │
                 └────────────────────┬────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│          STAGE 2: process-course (up to 12 parallel runners)            │
│                    timeout: 120 min per course runner                   │
│                                                                         │
│   downloads/                        encoded/                            │
│   ┌───────────────────┐   ffprobe   ┌───────────────────┐               │
│   │ Verified Drive    │ ──────────▶ │ .mp4 / .webm      │ copy / x264   │
│   │ course videos     │   +ffmpeg   └─────────┬─────────┘ (or VP9/Opus) │
│   └────────▲──────────┘                       │                         │
│            │                            openssl AES-256-CTR             │
│            │                            (PBKDF2 600,000 iters)          │
│   3-layer download:                           ▼                         │
│   (1) gdown bulk/single               .mp4.enc / .webm.enc              │
│   (2) per-file folder listing         (<= 1950 MiB, sanitized labels)   │
│       (skips docs/images/PDFs)                │                         │
│   (3) cookie + form curl fallback             ▼                         │
│   * aborts if ANY required            DRAFT release `drive-<drive_id>`   │
│     video fails or 0 videos           → verify all remote assets ready  │
│                                       → publish ONLY if 100% complete   │
│                                       → delete draft on any error       │
└────────────┬────────────────────────────────────────────┬───────────────┘
             │                                            │
             ▼                                            ▼
┌───────────────────────────────┐        ┌────────────────────────────────┐
│        GITHUB RELEASES        │        │       STAGE 3: finalize        │
│    Tag: drive-<drive_id>      │        │  · deploys Cloudflare Worker   │
│  · atomic complete releases   │        │  · generates docs/ config/SEO  │
│  · .mp4.enc / .webm.enc       │        │  · merges plan + result-*.json │
│  · <= 2 GiB per release asset │        │  · updates api-progress.json   │
└────────────┬──────────────────┘        │  · prunes done links on cron   │
             │                           │  · pushes 1 atomic commit      │
             │ live GitHub API +         └────────────────────────────────┘
             │ optional Cloudflare Worker
             │ CORS / Range proxy
             ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                       PUBLIC STATIC SITE (docs/)                        │
│              https://OWNER.github.io/REPO/ (Pages or Vercel)            │
│                                                                         │
│  · index.html        SEO landing page (JSON-LD + OpenGraph)             │
│  · library.html      fetches up to 100 release pages, filters drafts,   │
│                      normalizes titles, tracks local progress           │
│  · course.html       course curriculum + in-browser WebCrypto playback  │
│  · player-engine.js  AES-256-CTR decrypt + MP4/WebM header detection    │
└─────────────────────────────────────────────────────────────────────────┘
```

## One batch run, step by step

```
┌──────────────────────────────────────────────────────────────────────────┐
│  1. plan            Fetch api-progress.json, Releases, and COURSE_API;   │
│                     deduplicate and pick up to BATCH_SIZE=15 courses     │
│  2. download        gdown + per-file salvage (skip docs/PDFs; retry      │
│                     with Drive cookies/form tokens; fail on any gap)     │
│  3. probe & remux   ffprobe each file; drop non-videos; stream-copy      │
│                     H.264/MP4 or WebM, else libx264 (or VP9 if webm);    │
│                     shrink any asset over 1950 MiB to fit under 2 GiB    │
│  4. encrypt         openssl enc -aes-256-ctr -pbkdf2 -iter 600000        │
│  5. atomic publish  Upload to draft drive-<drive_id>, verify remote      │
│                     assets match task count, then publish (else delete)  │
│  6. finalize        Deploy Worker proxy, refresh docs/ config & SEO,     │
│                     commit unified api-progress.json (and links.txt)     │
└──────────────────────────────────────────────────────────────────────────┘
```

## Release cleanup & re-queue flow (`cleanup-releases.yml`)

```
  Actions -> Cleanup Duplicate & Incomplete Releases (workflow_dispatch)
    inputs: dry_run | purge_incomplete | requeue_missing | requeue_failed
                                      │
                                      ▼
  ┌──────────────────────────────────────────────────────────────────────┐
  │  1. Audit all Releases: flag drafts, 0-asset releases, and legacy    │
  │     webm-* incomplete markers (stale uploading / partial download)   │
  │  2. Group valid releases by normalized title; keep best release      │
  │     (assets -> total bytes -> drive-* tag -> newest); flag extras    │
  │  3. When dry_run=false:                                              │
  │     · delete flagged releases & tags                                 │
  │     · reset `done` entries missing a valid release (requeue_missing) │
  │     · optionally reset `failed` entries (requeue_failed)             │
  │     · commit updated api-progress.json to main                       │
  └──────────────────────────────────────────────────────────────────────┘
```

## Why it is built this way

```
┌──────────────────────────────┐   ┌──────────────────────────────────────┐
│  Media lives in Releases     │   │  Git stays clean (~40 KB + state)    │
│  (2 GiB/asset limit, CDN,    │   │  Only workflows, static docs/,       │
│   direct HTTPS downloads)    │   │  links.txt, and api-progress.json    │
└──────────────────────────────┘   └──────────────────────────────────────┘
┌──────────────────────────────┐   ┌──────────────────────────────────────┐
│  Draft-before-publish gate   │   │  Zero partial or duplicate courses   │
│  Incomplete courses delete   │   │  plan + cleanup-releases share       │
│  their draft automatically   │   │  ID, Drive ID, and title keys        │
└──────────────────────────────┘   └──────────────────────────────────────┘
┌──────────────────────────────┐   ┌──────────────────────────────────────┐
│  Stream-copy by default      │   │  Client-side WebCrypto decryption    │
│  Compatible MP4/WebM assets  │   │  Ciphertext (.mp4.enc / .webm.enc)   │
│  process in seconds without  │   │  decrypts in the visitor's browser   │
│  slow CPU re-encoding        │   │  using SITE_ID + SITE_PASSWORD       │
└──────────────────────────────┘   └──────────────────────────────────────┘
