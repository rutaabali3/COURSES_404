# Drive → WebM — How It Works

## The big picture

```
                 ┌─────────────────────────────────┐
                 │               YOU               │
                 │ links.txt = manual extras only  │
                 │ the catalog API feeds the queue │
                 │ by itself every 2 hours         │
                 └────────────────┬────────────────┘
                                  │   (runs on: links.txt push,
                                  │    manual trigger, 2-hourly cron)
                                  ▼
                 ┌─────────────────────────────────┐
                 │  STAGE 1: plan (dedup & slice)  │
                 │  checks api-progress.json +     │
                 │  live Releases -> BATCH_SIZE=15 │
                 └────────────────┬────────────────┘
                                  │
                                  ▼
┌─────────────────────────────────────────────────────────────────┐
│        STAGE 2: GITHUB ACTIONS RUNNERS (up to 12 parallel)      │
│                                                                 │
│   downloads/                   encoded/                         │
│   ┌───────────────┐   ffprobe  ┌───────────────┐                │
│   │  Drive files  │ ─────────▶ │  MP4 / WebM   │  copy / x264   │
│   │  (verified)   │   +ffmpeg  └───────┬───────┘                │
│   └───────▲───────┘                    │                        │
│           │                      openssl AES-256                │
│           │                            ▼                        │
│   3-layer download:            .mp4.enc / .webm.enc             │
│   (1) gdown                    → draft release `drive-<id>`     │
│   (2) direct endpoint          → published ONLY when 100%       │
│   (3) per-file salvage           of files succeed               │
└────────────┬────────────────────────────────────┬───────────────┘
             │                                    │
             ▼                                    ▼
┌───────────────────────────┐      ┌─────────────────────────────┐
│      GITHUB RELEASE       │      │      STAGE 3: finalize      │
│      drive-<drive_id>     │      │  · merges worker results    │
│  · permanent & atomic     │      │  · updates api-progress.json│
│  · AES-256 .mp4/.webm.enc │      │    & links.txt + docs/      │
│  · up to 2 GB per file    │      │  · 1 atomic commit to main  │
└─────────────┬─────────────┘      └─────────────────────────────┘
              │   read live via the GitHub API
              │   on every page visit (encrypted
              │   bytes fetched through an optional
              │   free Cloudflare Worker proxy)
              ▼
│                    THE PUBLIC SITE (docs/)                      │
│                 https://YOU.github.io/REPO/                     │
│ (Pages or Vercel serves the whole docs/ folder)                 │
│                                                                 │
│ landing page + free library — SEO-ready                         │
│    titles, descriptions, Course + FAQ schema, sitemap,          │
│    robots.txt, share image — URLs auto-filled by the run        │
│                                                                 │
│    ┌─────────────────────────────────────────────────────┐      │
│    │  docs/library.html — FREE LIBRARY (no login)        │      │
│    │  (salted hash baked from the GitHub secrets)        │      │
│    └───────────────────────┬─────────────────────────────┘      │
│                            ▼ auto-unlocked                       │
│    > Watch: video decrypted in the visitor's browser            │
│      (proxy: streamed+decrypted · no proxy: download            │
│       the .webm.enc, open it on its card — both work)           │
│    > save / copy-link buttons         [search] (refresh)        │
│      auto-updates itself                                        │
└─────────────────────────────────────────────────────────────────┘

                 ┌─────────────────────────────────┐
                 │  api-progress.json updates      │
                 │  links.txt empties itself —     │
                 │  ready for the next batch       │
                 └─────────────────────────────────┘

          * the repo itself never stores video — it stays ~40 KB
```

## One run, step by step

```
┌──────────────────────────────────────────────────────────────────┐
│  1. Plan batch        plan job deduplicates catalog + releases   │
│  2. Download          gdown → per-file salvage (0 errors req'd)  │
│  3. Convert / Copy    ffprobe → copy H.264/WebM or fast x264     │
│  4. Encrypt           openssl AES-256 → .mp4.enc / .webm.enc     │
│  5. Atomic publish    upload to draft → verify → publish live    │
│  6. Finalize          single commit updating api-progress.json,  │
│                        links.txt, auth.js, proxy.js, sitemap/SEO │
└──────────────────────────────────────────────────────────────────┘
```

## The daily loop

```
   ┌──▶ 1. paste links ──▶ 2. push ──▶ 3. auto-run ──▶ 4. gallery ─┐
   │                                    & release filled           │
   └──────────────── queue auto-empties, ready for next ◀──────────┘
```

## Why it's built this way

```
┌────────────────────────────┐   ┌─────────────────────────────────┐
│  videos live in Releases   │   │  the repo is only the queue     │
│  (2 GB/file, permanent,    │   │  (links.txt + workflow + page   │
│   CDN-fast, direct links)  │   │   ≈ 40 KB — clones stay fast)   │
└────────────────────────────┘   └─────────────────────────────────┘
┌────────────────────────────┐   ┌─────────────────────────────────┐
│  every video is uploaded   │   │  timeout-proof: re-run resumes  │
│  the moment it's done —    │   │  where it stopped (already-     │
│  a crash loses nothing     │   │  published videos are skipped)  │
└────────────────────────────┘   └─────────────────────────────────┘
┌────────────────────────────┐   ┌─────────────────────────────────┐
│  videos are AES-256        │   │  decryption happens in the      │
│  encrypted before they     │   │  visitor's browser — the key    │
│  leave the runner, so even │   │  never travels and the links    │
│  the direct links are just │   │  stay useless without the       │
│  noise                     │   │  ID + password                  │
└────────────────────────────┘   └─────────────────────────────────┘
```
