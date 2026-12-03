#!/usr/bin/env python3
"""Parallel course ingestion, transcoding, encryption, and release pipeline."""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
STILL_IMAGE_CODECS = {
    "mjpeg", "mjpegb", "png", "webp", "bmp", "gif", "tiff",
    "jpeg2000", "j2k", "jpx", "jpegls", "jpegxl", "dds",
}
VIDEO_ASSET_RE = re.compile(r"\.(webm|mp4|mkv|mov|m4v|ogv)(\.enc)?$", re.IGNORECASE)
NON_VIDEO_SKIP_EXT = {
    ".pdf", ".txt", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".csv", ".md", ".rtf", ".url", ".lnk", ".webloc", ".html", ".htm",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico",
    ".psd", ".ai", ".eps", ".srt", ".vtt", ".ass", ".sub", ".json", ".xml",
}
MAX_ASSET_BYTES = 1950 * 1024 * 1024  # keep margin below GitHub's 2 GiB cap
TARGET_FIT_BYTES = 1800 * 1024 * 1024


def log(msg: str) -> None:
    print(msg, flush=True)


def run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    try:
        return subprocess.run(
            cmd,
            env=merged_env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=check,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd,
            124,
            stdout=exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
            stderr=f"Command timed out after {timeout}s",
        )


def extract_drive_id(url: str) -> str:
    u = (url or "").strip()
    for pat in (
        r"[?&]id=([A-Za-z0-9_-]{10,})",
        r"/file/d/([A-Za-z0-9_-]{10,})",
        r"/folders/([A-Za-z0-9_-]{10,})",
        r"^([A-Za-z0-9_-]{20,})$",
    ):
        m = re.search(pat, u)
        if m:
            return m.group(1)
    return ""


def canonical_tag_for_url(url: str) -> str:
    did = extract_drive_id(url)
    if did:
        return f"drive-{did}"
    digest = hashlib.sha1((url or "").strip().encode("utf-8")).hexdigest()[:12]
    return f"link-{digest}"


def normalize_title(title: str) -> str:
    """Normalize course/release titles for reliable cross-catalog deduplication."""
    s = unicodedata.normalize("NFKC", title or "").lower()
    s = re.sub(r"ahm7tech\.vercel\.app|ahm7tech", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bgoogle\s+drive(?:\s+google)?\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bgoogle\s*\.?\s*$", " ", s, flags=re.IGNORECASE)
    # Replace non-alphanumeric characters (keeping Unicode letters & digits) with spaces
    chars = [ch if ch.isalnum() else " " for ch in s]
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def clean_display_title(title: str) -> str:
    s = unicodedata.normalize("NFKC", title or "").strip()
    s = re.sub(r"\s*\|\s*(?:google>|ahm7tech(?:\.vercel\.app)?|@ahm7tech|or)[^|]*\|*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" ._-|")
    return s or "Untitled Course"


def sanitize_segment(text: str) -> str:
    """Clean spam suffixes and illegal filesystem/artifact/gh characters from a path part."""
    s = unicodedata.normalize("NFKC", text or "")
    s = re.sub(r"\|\s*(?:google>|ahm7tech(?:\.vercel\.app)?|@ahm7tech|or)[^|]*\|*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"ahm7tech\.vercel\.app|@?ahm7tech", " ", s, flags=re.IGNORECASE)
    s = s.replace("__", " ")
    # Also strip '#' because `gh release upload` treats `path#label` as a delimiter
    s = re.sub(r'[#<>:"/\\|?*\x00-\x1f]+', " ", s)
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"_+", "_", s).strip("._- ")
    return s or "Item"


def sanitize_video_stem(filename: str) -> str:
    """Extract a clean stem even when spam suffixes appear after .mp4/.mkv/etc."""
    s = unicodedata.normalize("NFKC", filename or "")
    s = re.sub(r"\|\s*(?:google>|ahm7tech(?:\.vercel\.app)?|@ahm7tech|or)[^|]*\|*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"ahm7tech\.vercel\.app|@?ahm7tech", " ", s, flags=re.IGNORECASE)
    s = s.strip(" |._-")
    m = re.match(r"^(.*)\.(mp4|mkv|webm|mov|m4v|avi|flv|wmv|ts|mpeg|mpg|3gp)$", s, flags=re.IGNORECASE)
    if m and m.group(1).strip():
        s = m.group(1)
    else:
        # Handle cases like "video.mp4 trailing_noise"
        s = re.sub(r"\.(mp4|mkv|webm|mov|m4v|avi|flv|wmv)\b", "", s, flags=re.IGNORECASE)
    return sanitize_segment(s)[:100]


def fetch_github_releases(repo: str) -> list[dict[str, Any]]:
    if not repo:
        return []
    proc = run_cmd(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"],
        timeout=120,
    )
    if proc.returncode != 0:
        log(f"::warning::Failed to fetch GitHub Releases: {proc.stderr.strip()}")
        return []
    try:
        pages = json.loads(proc.stdout or "[]")
        releases: list[dict[str, Any]] = []
        for item in pages:
            if isinstance(item, list):
                releases.extend(item)
            elif isinstance(item, dict):
                releases.append(item)
        return releases
    except Exception as exc:
        log(f"::warning::Could not parse releases JSON: {exc}")
        return []


def release_video_assets(rel: dict[str, Any]) -> list[dict[str, Any]]:
    assets = rel.get("assets") or []
    return [
        a for a in assets
        if a.get("state") != "draft" and VIDEO_ASSET_RE.search(a.get("name") or "")
    ]


def load_unified_progress(progress_file: str, legacy_glob: str) -> dict[str, Any]:
    """Load api-progress.json and merge any legacy api-progress-w*.json files."""
    by_id: dict[int, dict[str, Any]] = {}
    status_rank = {"done": 3, "duplicate": 2, "failed": 1}

    def merge_file(path: str) -> None:
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            log(f"::warning::Failed reading {path}: {exc}")
            return
        for rec in data.get("courses", []):
            cid = int(rec.get("id") or 0)
            if not cid:
                continue
            prev = by_id.get(cid)
            if not prev:
                by_id[cid] = dict(rec)
                continue
            merged = dict(prev)
            merged["attempts"] = max(int(prev.get("attempts") or 0), int(rec.get("attempts") or 0))
            if status_rank.get(rec.get("status", ""), 0) >= status_rank.get(prev.get("status", ""), 0):
                for k in ("status", "name", "url", "tag", "duplicate_of", "last_error", "assets"):
                    if rec.get(k) is not None:
                        merged[k] = rec[k]
            by_id[cid] = merged

    for legacy in sorted(glob.glob(legacy_glob)):
        merge_file(legacy)
    merge_file(progress_file)

    return {
        "courses": sorted(by_id.values(), key=lambda c: int(c.get("id") or 0)),
    }


def save_progress(progress_file: str, courses: list[dict[str, Any]]) -> None:
    payload = {"courses": sorted(courses, key=lambda c: int(c.get("id") or 0))}
    with open(progress_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
        f.write("\n")


def read_manual_links(links_file: str) -> list[str]:
    if not os.path.exists(links_file):
        return []
    links: list[str] = []
    seen: set[str] = set()
    for raw in Path(links_file).read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line not in seen:
            seen.add(line)
            links.append(line)
    return links


def fetch_catalog(catalog_url: str) -> list[dict[str, Any]]:
    if not catalog_url:
        return []
    for attempt in range(3):
        try:
            req = urllib.request.Request(catalog_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("courses") or []
        except Exception as exc:
            log(f"::warning::Catalog fetch attempt {attempt + 1} failed: {exc}")
            time.sleep(3 * (attempt + 1))
    return []


def cmd_plan(args: argparse.Namespace) -> None:
    progress = load_unified_progress(args.progress_file, args.legacy_glob)
    records = progress["courses"]
    by_id = {int(c["id"]): c for c in records if c.get("id")}

    releases = fetch_github_releases(args.repo)
    done_ids: set[int] = set()
    done_drive_ids: set[str] = set()
    done_titles: set[str] = set()
    exhausted_ids: set[int] = set()
    exhausted_drive_ids: set[str] = set()

    for rec in records:
        cid = int(rec.get("id") or 0)
        status = rec.get("status")
        did = extract_drive_id(rec.get("url") or "")
        nt = normalize_title(rec.get("name") or "")
        if status == "done":
            if cid:
                done_ids.add(cid)
            if did:
                done_drive_ids.add(did)
            if nt:
                done_titles.add(nt)
        elif status == "duplicate":
            if cid:
                done_ids.add(cid)
        elif status == "failed" and int(rec.get("attempts") or 0) >= args.max_attempts:
            if cid:
                exhausted_ids.add(cid)
            if did:
                exhausted_drive_ids.add(did)

    for rel in releases:
        if rel.get("draft"):
            continue
        if not release_video_assets(rel):
            continue
        tag = rel.get("tag_name") or ""
        if tag.startswith("drive-"):
            done_drive_ids.add(tag[len("drive-"):])
        nt = normalize_title(rel.get("name") or "")
        if nt:
            done_titles.add(nt)

    batch: list[dict[str, Any]] = []
    batch_drive_ids: set[str] = set()
    batch_titles: set[str] = set()
    duplicates_detected: list[dict[str, Any]] = []
    manual_skipped: list[str] = []

    # 1. Manual links from links.txt first
    for url in read_manual_links(args.links_file):
        did = extract_drive_id(url)
        tag = canonical_tag_for_url(url)
        if did and (did in done_drive_ids or did in batch_drive_ids):
            manual_skipped.append(url)
            continue
        if did:
            batch_drive_ids.add(did)
        batch.append({
            "id": 0,
            "name": "",
            "url": url,
            "drive_id": did,
            "tag": tag,
            "source": "manual",
            "worker_idx": len(batch),
        })

    # 2. Catalog API courses up to batch_size
    catalog = fetch_catalog(args.catalog_url)
    for c in catalog:
        if len(batch) >= args.batch_size:
            break
        cid = int(c.get("id") or 0)
        url = (c.get("url") or "").strip()
        name = (c.get("name") or "").strip()
        if not cid or "drive.google.com" not in url:
            continue
        if cid in done_ids or cid in exhausted_ids:
            continue

        did = extract_drive_id(url)
        nt = normalize_title(name)
        rec = by_id.get(cid)
        if rec and int(rec.get("attempts") or 0) >= args.max_attempts and rec.get("status") != "done":
            continue

        if did and did in done_drive_ids:
            duplicates_detected.append({"id": cid, "name": name, "url": url, "duplicate_of": f"drive:{did}"})
            continue
        if nt and nt in done_titles:
            duplicates_detected.append({"id": cid, "name": name, "url": url, "duplicate_of": f"title:{nt}"})
            continue
        if did and did in exhausted_drive_ids:
            duplicates_detected.append({"id": cid, "name": name, "url": url, "duplicate_of": f"failed_drive:{did}"})
            continue
        if (did and did in batch_drive_ids) or (nt and nt in batch_titles):
            duplicates_detected.append({"id": cid, "name": name, "url": url, "duplicate_of": "in_batch"})
            continue

        if did:
            batch_drive_ids.add(did)
        if nt:
            batch_titles.add(nt)

        batch.append({
            "id": cid,
            "name": name,
            "url": url,
            "drive_id": did,
            "tag": canonical_tag_for_url(url),
            "source": "api",
            "worker_idx": len(batch),
        })

    os.makedirs(args.plan_dir, exist_ok=True)
    plan_meta = {
        "batch": batch,
        "duplicates_detected": duplicates_detected,
        "manual_skipped": manual_skipped,
        "catalog_count": len(catalog),
        "release_count": len(releases),
    }
    with open(os.path.join(args.plan_dir, "plan-meta.json"), "w", encoding="utf-8") as f:
        json.dump(plan_meta, f, ensure_ascii=False, indent=2)

    has_work = "true" if (batch or duplicates_detected or manual_skipped) else "false"
    has_workers = "true" if batch else "false"
    matrix_json = json.dumps({"course": batch}, ensure_ascii=False)

    log(f"Catalog courses: {len(catalog)}, Releases: {len(releases)}")
    log(f"Selected {len(batch)} unique course(s); marked {len(duplicates_detected)} duplicate(s).")
    for item in batch:
        log(f"  - [{item['source']}] id={item['id']} tag={item['tag']} name={item['name'][:70]}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"has_work={has_work}\n")
            f.write(f"has_workers={has_workers}\n")
            f.write(f"matrix={matrix_json}\n")


def curl_download_file(file_id: str, dest: Path) -> bool:
    tmp = dest.with_suffix(dest.suffix + ".part")
    hdr = dest.with_suffix(dest.suffix + ".hdr")
    jar = dest.with_suffix(dest.suffix + ".cookies")
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    try:
        proc = run_cmd(
            [
                "curl", "-sL", "--fail", "--retry", "3", "--retry-delay", "5",
                "--max-time", "900", "-A", USER_AGENT, "-c", str(jar), "-b", str(jar),
                url, "-o", str(tmp), "-D", str(hdr),
            ],
            timeout=960,
        )
        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            return False
        head = tmp.read_bytes()[:4096]
        low = head.lstrip().lower()
        if low.startswith(b"<!doctype") or low.startswith(b"<html"):
            html = tmp.read_text(encoding="utf-8", errors="replace")
            # Follow Drive's hidden confirmation form (uuid / confirm / at) if present
            form_match = re.search(r'<form[^>]+action="([^"]+)"[^>]*>(.*?)</form>', html, re.S | re.I)
            if form_match:
                import html as html_mod
                import urllib.parse
                action = html_mod.unescape(form_match.group(1))
                inputs = re.findall(r'<input[^>]+type=["\']?hidden["\']?[^>]*>', form_match.group(2), re.I)
                params: dict[str, str] = {}
                for inp in inputs:
                    nm = re.search(r'name=["\']([^"\']+)["\']', inp, re.I)
                    vm = re.search(r'value=["\']([^"\']*)["\']', inp, re.I)
                    if nm:
                        params[nm.group(1)] = html_mod.unescape(vm.group(1) if vm else "")
                if params:
                    sep = "&" if "?" in action else "?"
                    confirm_url = action + sep + urllib.parse.urlencode(params)
                    tmp.unlink(missing_ok=True)
                    proc2 = run_cmd(
                        [
                            "curl", "-sL", "--fail", "--retry", "2", "--retry-delay", "5",
                            "--max-time", "900", "-A", USER_AGENT, "-b", str(jar),
                            confirm_url, "-o", str(tmp),
                        ],
                        timeout=960,
                    )
                    if proc2.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                        head2 = tmp.read_bytes()[:512].lstrip().lower()
                        if not head2.startswith(b"<!doctype") and not head2.startswith(b"<html"):
                            tmp.replace(dest)
                            return True
            return False
        tmp.replace(dest)
        return True
    finally:
        for p in (tmp, hdr, jar):
            if p.exists():
                p.unlink(missing_ok=True)


def download_single_entry(url: str, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return True
    for attempt in range(3):
        proc = run_cmd(["gdown", url, "-O", str(dest)], timeout=600)
        if proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
            return True
        did = extract_drive_id(url)
        if did and curl_download_file(did, dest):
            return True
        if attempt < 2:
            time.sleep(4 * (attempt + 1))
    return False


def is_skippable_non_video_path(rel_path: str) -> bool:
    ext = Path(rel_path).suffix.lower()
    return ext in NON_VIDEO_SKIP_EXT


def download_course(url: str, staging_dir: Path) -> tuple[bool, str, str]:
    """Download a Drive file or folder completely; returns (ok, root_name, error_reason)."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    if "/folders/" not in url:
        did = extract_drive_id(url)
        for attempt in range(3):
            proc = run_cmd(["gdown", url, "-O", f"{staging_dir}/"], timeout=600)
            files = [p for p in staging_dir.rglob("*") if p.is_file()]
            if proc.returncode == 0 and files:
                return True, "", ""
            if did:
                out_file = staging_dir / f"drive_{did}"
                if curl_download_file(did, out_file):
                    return True, "", ""
            if attempt < 2:
                time.sleep(10)
        return False, "", "single_file_download_failed"

    # Folder download
    proc = run_cmd(["gdown", "--folder", url, "-O", f"{staging_dir}/"], timeout=1500)
    if proc.returncode == 0:
        files = [p for p in staging_dir.rglob("*") if p.is_file()]
        top_dirs = [p for p in staging_dir.iterdir() if p.is_dir()]
        root_name = top_dirs[0].name if len(top_dirs) == 1 else ""
        if files:
            return True, root_name, ""
        return False, root_name, "empty_drive_folder"

    err_tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-500:]
    log(f"Bulk folder download incomplete — attempting per-file listing fallback.\n{err_tail}")

    # Query folder JSON metadata for salvage / verification
    jproc = run_cmd(["gdown", "--json", "--folder", url], timeout=180)
    if jproc.returncode != 0 or not (jproc.stdout or "").strip():
        reason = "drive_404_or_inaccessible"
        if "more than 50" in err_tail.lower() or "50 files" in err_tail.lower():
            reason = "drive_folder_over_50_files"
        return False, "", f"{reason}: {err_tail.splitlines()[-1] if err_tail else ''}".strip(": ")

    try:
        entries = json.loads(jproc.stdout)
    except Exception as exc:
        return False, "", f"gdown_json_parse_failed: {exc}"

    file_entries = [
        e for e in entries
        if e.get("url") and "/folders/" not in (e.get("url") or "") and e.get("path")
    ]
    if not file_entries:
        return False, "", "no_files_in_folder_listing"

    required_entries = [e for e in file_entries if not is_skippable_non_video_path(e["path"])]
    skipped_docs = len(file_entries) - len(required_entries)
    if skipped_docs > 0:
        log(f"Per-file fallback: targeting {len(required_entries)} video/media file(s), skipping {skipped_docs} doc/image file(s).")
    if not required_entries:
        return False, "", "no_videos_found_in_listing"

    top_dirs = [p for p in staging_dir.iterdir() if p.is_dir()]
    if len(top_dirs) == 1:
        root_dir = top_dirs[0]
        root_name = root_dir.name
    else:
        did = extract_drive_id(url) or "course"
        root_dir = staging_dir / f"folder_{did}"
        root_name = ""

    failed_paths: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(download_single_entry, e["url"], root_dir / e["path"]): e["path"]
            for e in required_entries
        }
        for fut in concurrent.futures.as_completed(futures):
            rel = futures[fut]
            try:
                ok = fut.result()
            except Exception:
                ok = False
            if not ok:
                failed_paths.append(rel)

    if failed_paths:
        log(f"::warning::Incomplete folder download: {len(failed_paths)}/{len(required_entries)} required file(s) failed.")
        for p in failed_paths[:10]:
            log(f"  missing: {p}")
        return False, root_name, f"incomplete_download ({len(failed_paths)}/{len(required_entries)} failed)"

    return True, root_name, ""


def probe_media(path: Path) -> dict[str, Any] | None:
    proc = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=format_name,duration,size:stream=codec_type,codec_name,pix_fmt,width,height",
            "-of", "json", str(path),
        ],
        timeout=60,
    )
    if proc.returncode != 0:
        return None
    try:
        info = json.loads(proc.stdout or "{}")
    except Exception:
        return None
    streams = info.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not vstream:
        return None
    vcodec = (vstream.get("codec_name") or "").lower()
    if not vcodec or vcodec in STILL_IMAGE_CODECS:
        return None
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = info.get("format") or {}
    return {
        "format_name": (fmt.get("format_name") or "").lower(),
        "duration": float(fmt.get("duration") or 0.0),
        "size": int(fmt.get("size") or path.stat().st_size),
        "vcodec": vcodec,
        "pix_fmt": (vstream.get("pix_fmt") or "").lower(),
        "width": int(vstream.get("width") or 0),
        "acodec": (astream.get("codec_name") or "").lower() if astream else "",
    }


def convert_and_encrypt_one(
    src_path: Path,
    rel_parts: tuple[str, ...],
    asset_stem: str,
    out_dir: Path,
    output_format: str,
    kdf_iter: str,
    enc_pass: str,
    vp9_crf: str,
    audio_kbps: str,
) -> tuple[bool, Path | None, str]:
    """Remux or fast-transcode one video, encrypt with AES-256-CTR, and delete plaintext."""
    meta = probe_media(src_path)
    if not meta:
        return False, None, "not_a_video"

    vcodec = meta["vcodec"]
    acodec = meta["acodec"]
    pix_fmt = meta["pix_fmt"]
    fmt_name = meta["format_name"]
    duration = meta["duration"]
    src_size = src_path.stat().st_size

    is_mp4_compat = (
        output_format == "auto"
        and vcodec == "h264"
        and pix_fmt in ("yuv420p", "yuvj420p", "nv12", "")
        and acodec in ("aac", "mp3", "")
        and any(x in fmt_name for x in ("mp4", "mov", "m4a", "3gp"))
        and src_size <= MAX_ASSET_BYTES
    )
    is_webm_compat = (
        vcodec in ("vp8", "vp9", "av1")
        and acodec in ("opus", "vorbis", "")
        and "webm" in fmt_name
        and src_size <= MAX_ASSET_BYTES
    )

    if output_format == "webm":
        ext = ".webm"
    elif is_webm_compat:
        ext = ".webm"
    else:
        ext = ".mp4"

    folder_part = "_".join(sanitize_segment(p) for p in rel_parts[:-1] if p)
    label_base = f"{folder_part}__{asset_stem}" if folder_part else asset_stem
    plain_path = out_dir / f"{label_base}{ext}"
    enc_path = out_dir / f"{label_base}{ext}.enc"
    plain_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Produce browser-ready video (stream-copy when already compatible)
    transcoded_ok = False
    if is_mp4_compat:
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_path), "-map", "0:v:0", "-map", "0:a:0?",
            "-c", "copy", "-movflags", "+faststart", str(plain_path),
        ]
        if run_cmd(cmd, timeout=600).returncode == 0 and plain_path.exists() and plain_path.stat().st_size > 0:
            transcoded_ok = True
        else:
            plain_path.unlink(missing_ok=True)
    elif is_webm_compat:
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_path), "-map", "0:v:0", "-map", "0:a:0?",
            "-c", "copy", str(plain_path),
        ]
        if run_cmd(cmd, timeout=600).returncode == 0 and plain_path.exists() and plain_path.stat().st_size > 0:
            transcoded_ok = True
        else:
            plain_path.unlink(missing_ok=True)

    if not transcoded_ok:
        if ext == ".webm":
            cmd = [
                "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src_path), "-map", "0:v:0", "-map", "0:a:0?",
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libvpx-vp9", "-crf", vp9_crf, "-b:v", "0",
                "-deadline", "realtime", "-cpu-used", "6", "-row-mt", "1",
                "-threads", "2", "-tile-columns", "2", "-pix_fmt", "yuv420p",
                "-c:a", "libopus", "-b:a", f"{audio_kbps}k", str(plain_path),
            ]
        else:
            cmd = [
                "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src_path), "-map", "0:v:0", "-map", "0:a:0?",
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                "-threads", "2", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-movflags", "+faststart",
                str(plain_path),
            ]
        proc = run_cmd(cmd, timeout=3600)
        if proc.returncode != 0 or not plain_path.exists() or plain_path.stat().st_size == 0:
            plain_path.unlink(missing_ok=True)
            return False, None, f"ffmpeg_failed: {proc.stderr.strip()[-240:]}"

    # Re-encode oversized (> ~1.9 GiB) assets so GitHub Releases accepts them
    if plain_path.stat().st_size > MAX_ASSET_BYTES:
        log(f"Asset {plain_path.name} exceeds 1.9 GiB — shrinking to fit GitHub Release 2 GiB cap...")
        shrunk = plain_path.with_name(plain_path.stem + ".fit" + ext)
        dur = max(10.0, duration)
        target_v_kbps = max(250, min(2500, int((TARGET_FIT_BYTES * 8) / (dur * 1000)) - int(audio_kbps)))
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(plain_path), "-vf", "scale='min(1280,iw)':-2",
            "-c:v", "libvpx-vp9" if ext == ".webm" else "libx264",
            *(["-deadline", "realtime", "-cpu-used", "6", "-row-mt", "1"] if ext == ".webm" else ["-preset", "veryfast"]),
            "-b:v", f"{target_v_kbps}k", "-maxrate", f"{int(target_v_kbps * 1.25)}k",
            "-bufsize", f"{target_v_kbps * 2}k", "-pix_fmt", "yuv420p",
            "-c:a", "libopus" if ext == ".webm" else "aac", "-b:a", f"{audio_kbps}k",
            *(["-movflags", "+faststart"] if ext == ".mp4" else []),
            str(shrunk),
        ]
        sproc = run_cmd(cmd, timeout=3600)
        if sproc.returncode != 0 or not shrunk.exists() or shrunk.stat().st_size > MAX_ASSET_BYTES:
            plain_path.unlink(missing_ok=True)
            shrunk.unlink(missing_ok=True)
            return False, None, "shrink_exceeded_2gb"
        shrunk.replace(plain_path)

    # 2. Encrypt with AES-256-CTR (PBKDF2 SHA-256)
    eproc = run_cmd(
        [
            "openssl", "enc", "-aes-256-ctr", "-pbkdf2", "-iter", str(kdf_iter),
            "-salt", "-in", str(plain_path), "-out", str(enc_path), "-pass", "env:ENC_PASS",
        ],
        env={"ENC_PASS": enc_pass},
        timeout=600,
    )
    plain_path.unlink(missing_ok=True)

    if (
        eproc.returncode != 0
        or not enc_path.exists()
        or enc_path.stat().st_size <= 32
        or enc_path.stat().st_size > MAX_ASSET_BYTES
    ):
        enc_path.unlink(missing_ok=True)
        return False, None, f"encrypt_failed: {eproc.stderr.strip()[-200:]}"

    with open(enc_path, "rb") as ef:
        if ef.read(8) != b"Salted__":
            enc_path.unlink(missing_ok=True)
            return False, None, "invalid_salted_header"

    # Free source disk space immediately after verified encryption
    src_path.unlink(missing_ok=True)
    return True, enc_path, ("copied" if transcoded_ok else "encoded")


def upload_asset_with_retry(tag: str, asset_path: Path) -> bool:
    spec = f"{asset_path}#{asset_path.name}" if "#" not in str(asset_path) else str(asset_path)
    for attempt in range(3):
        proc = run_cmd(
            ["gh", "release", "upload", tag, spec, "--clobber"],
            timeout=900,
        )
        if proc.returncode == 0:
            return True
        log(f"::warning::Upload attempt {attempt + 1} failed for {asset_path.name}: {proc.stderr.strip()}")
        time.sleep(5 * (attempt + 1))
    return False


def cmd_process(args: argparse.Namespace) -> None:
    course = json.loads(args.course_json)
    cid = int(course.get("id") or 0)
    raw_name = (course.get("name") or "").strip()
    url = (course.get("url") or "").strip()
    did = course.get("drive_id") or extract_drive_id(url)
    tag = course.get("tag") or canonical_tag_for_url(url)
    source = course.get("source") or "api"
    worker_idx = int(course.get("worker_idx") or 0)

    result_path = Path(args.result_dir) / f"result-{cid or tag}.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)

    def write_result(status: str, **extra: Any) -> None:
        payload = {
            "id": cid,
            "name": raw_name,
            "url": url,
            "drive_id": did,
            "tag": tag,
            "source": source,
            "status": status,
            **extra,
        }
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    site_id = os.environ.get("SITE_ID", "")
    site_pw = os.environ.get("SITE_PASSWORD", "")
    if not site_id or not site_pw:
        log("::error::SITE_ID / SITE_PASSWORD secrets are missing — refusing to publish unencrypted videos.")
        write_result("failed", error="missing_site_secrets")
        sys.exit(1)

    enc_pass = f"{site_id}:{site_pw}"

    # Gentle stagger so parallel workers don't burst Google Drive simultaneously
    if worker_idx > 0:
        time.sleep(min(25.0, worker_idx * 1.5))

    # Pre-flight duplicate check against live GitHub Releases
    releases = fetch_github_releases(args.repo)
    nt = normalize_title(raw_name)
    for rel in releases:
        if rel.get("draft"):
            continue
        if not release_video_assets(rel):
            continue
        rtag = rel.get("tag_name") or ""
        rnt = normalize_title(rel.get("name") or "")
        if rtag == tag or (nt and rnt == nt):
            log(f"Skipping duplicate — already released under tag '{rtag}' ({rel.get('name')}).")
            write_result("done", note="already_released", existing_tag=rtag)
            return

    work_root = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"work_{cid or tag}"
    staging_dir = work_root / "downloads"
    out_dir = work_root / "encoded"
    shutil.rmtree(work_root, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        log(f"=== Downloading course id={cid} tag={tag} ===")
        dl_ok, root_folder_name, dl_err = download_course(url, staging_dir)
        if not dl_ok:
            log(f"::warning::Download incomplete for {url}: {dl_err}")
            write_result("failed", error=dl_err or "download_failed")
            return

        course_title = clean_display_title(raw_name or root_folder_name or tag)

        # Collect all files & filter to verified video streams
        all_files = sorted([p for p in staging_dir.rglob("*") if p.is_file()])
        strip_single_root = (
            len([p for p in staging_dir.iterdir() if p.is_dir()]) == 1
            and not any(p.is_file() for p in staging_dir.iterdir())
        )

        videos: list[tuple[Path, tuple[str, ...]]] = []
        discarded = 0
        for f in all_files:
            if probe_media(f) is None:
                discarded += 1
                f.unlink(missing_ok=True)
                continue
            rel = f.relative_to(staging_dir).parts
            if strip_single_root and len(rel) > 1:
                rel = rel[1:]
            videos.append((f, rel))

        log(f"Verified {len(videos)} video(s); discarded {discarded} non-video file(s).")
        if not videos:
            write_result("failed", error="no_videos_found")
            return

        # Deduplicate sanitized stems within this release so assets never overwrite each other
        seen_labels: dict[str, int] = {}
        tasks: list[tuple[Path, tuple[str, ...], str]] = []
        for f, rel in videos:
            folder_key = "_".join(sanitize_segment(p) for p in rel[:-1] if p)
            stem = sanitize_video_stem(rel[-1])
            full_key = f"{folder_key}__{stem}" if folder_key else stem
            cnt = seen_labels.get(full_key, 0) + 1
            seen_labels[full_key] = cnt
            if cnt > 1:
                stem = f"{stem}_{cnt}"
            tasks.append((f, rel, stem))

        # Remove any stale draft release for this tag before starting atomic upload
        existing_check = run_cmd(["gh", "release", "view", tag, "--json", "isDraft"], timeout=30)
        if existing_check.returncode == 0:
            try:
                is_draft = json.loads(existing_check.stdout).get("isDraft")
                if is_draft:
                    run_cmd(["gh", "release", "delete", tag, "--yes", "--cleanup-tag"], timeout=60)
                else:
                    log(f"Release {tag} already published — skipping duplicate.")
                    write_result("done", note="already_published")
                    return
            except Exception:
                pass

        # Convert, encrypt, and upload to a DRAFT release sequentially/in-pool
        notes_file = work_root / "release_notes.md"
        notes_file.write_text(f"Uploading verified course `{course_title}`…\n", encoding="utf-8")
        draft_proc = run_cmd(
            ["gh", "release", "create", tag, "--draft", "--title", course_title, "--notes-file", str(notes_file)],
            timeout=60,
        )
        if draft_proc.returncode != 0:
            write_result("failed", error=f"draft_release_create_failed: {draft_proc.stderr.strip()[:200]}")
            return

        upload_lock = threading.Lock()
        uploaded_manifest: list[tuple[str, int]] = []
        errors: list[str] = []
        copied_n = 0
        encoded_n = 0

        def process_and_upload(item: tuple[Path, tuple[str, ...], str]) -> None:
            nonlocal copied_n, encoded_n
            src_f, rel, stem = item
            ok, enc_path, mode_or_err = convert_and_encrypt_one(
                src_f, rel, stem, out_dir,
                args.output_format, args.kdf_iter, enc_pass, args.vp9_crf, args.audio_kbps,
            )
            if not ok or enc_path is None:
                with upload_lock:
                    errors.append(f"{rel[-1]}: {mode_or_err}")
                return
            enc_size = enc_path.stat().st_size
            enc_name = enc_path.name
            up_ok = upload_asset_with_retry(tag, enc_path)
            enc_path.unlink(missing_ok=True)
            if not up_ok:
                with upload_lock:
                    errors.append(f"{enc_name}: upload_failed")
                return
            with upload_lock:
                if mode_or_err == "copied":
                    copied_n += 1
                else:
                    encoded_n += 1
                uploaded_manifest.append((enc_name, enc_size))

        max_workers = max(1, min(int(args.video_workers), len(tasks)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(process_and_upload, tasks))

        # Verify every single video converted, encrypted, and uploaded cleanly
        verify_ok = False
        if not errors and len(uploaded_manifest) == len(tasks):
            vproc = run_cmd(["gh", "release", "view", tag, "--json", "assets"], timeout=60)
            if vproc.returncode == 0:
                remote_assets = json.loads(vproc.stdout or "{}").get("assets") or []
                ready_assets = [
                    a for a in remote_assets
                    if a.get("state") == "uploaded" and int(a.get("size") or 0) > 32
                ]
                if len(ready_assets) == len(tasks):
                    verify_ok = True

        if not verify_ok:
            log(f"::warning::Aborting release {tag} due to incomplete processing/upload ({len(errors)} errors).")
            for e in errors[:10]:
                log(f"  error: {e}")
            run_cmd(["gh", "release", "delete", tag, "--yes", "--cleanup-tag"], timeout=60)
            write_result("failed", error=f"incomplete_processing ({len(errors)} failed)", name=course_title)
            return

        # Build final release notes and atomically publish draft -> live
        repo = args.repo
        owner, rname = repo.split("/", 1)
        lib_url = f"https://{owner.lower()}.github.io/{rname}/library.html"
        lines = [
            f"Verified complete course — {len(uploaded_manifest)} video(s) (copied: {copied_n}, transcoded: {encoded_n}).",
            "",
            "Files are **AES-256 encrypted** (`.enc`). Watch in the library:",
            lib_url,
            "",
            "| File | Size |",
            "|------|------|",
        ]
        total_bytes = 0
        for aname, asize in sorted(uploaded_manifest, key=lambda x: x[0].lower()):
            total_bytes += asize
            mb = asize / (1024 * 1024)
            lines.append(f"| `{aname}` | {mb:.1f} MB |")
        notes_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        pub_proc = run_cmd(
            ["gh", "release", "edit", tag, "--draft=false", "--notes-file", str(notes_file)],
            timeout=60,
        )
        if pub_proc.returncode != 0:
            run_cmd(["gh", "release", "delete", tag, "--yes", "--cleanup-tag"], timeout=60)
            write_result("failed", error=f"publish_failed: {pub_proc.stderr.strip()[:200]}", name=course_title)
            return

        log(f"Published complete release '{tag}' ({len(uploaded_manifest)} assets, {total_bytes / (1024*1024):.1f} MB).")
        write_result(
            "done",
            name=course_title,
            assets=len(uploaded_manifest),
            total_bytes=total_bytes,
            copied=copied_n,
            encoded=encoded_n,
        )
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def cmd_finalize(args: argparse.Namespace) -> None:
    progress = load_unified_progress(args.progress_file, args.legacy_glob)
    by_id = {int(c["id"]): c for c in progress["courses"] if c.get("id")}

    plan_meta_path = Path(args.plan_dir) / "plan-meta.json"
    plan_meta = json.loads(plan_meta_path.read_text(encoding="utf-8")) if plan_meta_path.exists() else {}

    for dup in plan_meta.get("duplicates_detected", []):
        cid = int(dup.get("id") or 0)
        if cid and cid not in by_id:
            by_id[cid] = {
                "id": cid,
                "name": dup.get("name", ""),
                "url": dup.get("url", ""),
                "status": "duplicate",
                "duplicate_of": dup.get("duplicate_of", ""),
                "attempts": 0,
            }

    results: list[dict[str, Any]] = []
    for rfile in sorted(glob.glob(os.path.join(args.results_dir, "**", "result-*.json"), recursive=True)):
        try:
            with open(rfile, encoding="utf-8") as rf:
                results.append(json.load(rf))
        except Exception as exc:
            log(f"::warning::Failed reading result file {rfile}: {exc}")

    failed_manual: list[str] = []
    done_manual: set[str] = set(plan_meta.get("manual_skipped", []))
    seen_result_keys: set[tuple[int, str]] = set()

    for r in results:
        cid = int(r.get("id") or 0)
        url = (r.get("url") or "").strip()
        seen_result_keys.add((cid, url))
        status = r.get("status")
        if r.get("source") == "manual":
            if status == "done":
                done_manual.add(url)
            else:
                failed_manual.append(url)
            continue
        if not cid:
            continue
        rec = by_id.get(cid, {
            "id": cid,
            "name": r.get("name") or "",
            "url": url,
            "attempts": 0,
        })
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["status"] = "done" if status == "done" else "failed"
        rec["tag"] = r.get("tag") or rec.get("tag")
        if r.get("error"):
            rec["last_error"] = r["error"]
        elif "last_error" in rec and status == "done":
            rec.pop("last_error", None)
        if r.get("assets"):
            rec["assets"] = r["assets"]
        by_id[cid] = rec

    # Ensure any scheduled batch course whose worker crashed/timed out still records an attempt
    for item in plan_meta.get("batch", []):
        cid = int(item.get("id") or 0)
        url = (item.get("url") or "").strip()
        if (cid, url) in seen_result_keys:
            continue
        if item.get("source") == "manual":
            failed_manual.append(url)
            continue
        if not cid:
            continue
        rec = by_id.get(cid, {
            "id": cid,
            "name": item.get("name") or "",
            "url": url,
            "attempts": 0,
        })
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["status"] = "failed"
        rec["last_error"] = "worker_aborted_or_timed_out"
        by_id[cid] = rec
        results.append({
            "id": cid,
            "name": item.get("name") or "",
            "url": url,
            "status": "failed",
            "error": "worker_aborted_or_timed_out",
        })

    save_progress(args.progress_file, list(by_id.values()))

    # Remove legacy shard files once unified progress is written
    for legacy in glob.glob(args.legacy_glob):
        if os.path.abspath(legacy) != os.path.abspath(args.progress_file):
            os.remove(legacy)

    # Update links.txt (manual queue only)
    if args.update_links and os.path.exists(args.links_file):
        remaining_manual = [
            u for u in read_manual_links(args.links_file)
            if u not in done_manual
        ]
        if remaining_manual:
            Path(args.links_file).write_text("\n".join(remaining_manual) + "\n", encoding="utf-8")
        else:
            Path(args.links_file).write_text(
                "# Google Drive links — one per line. Add links and push to main;\n"
                "# this file is emptied automatically after every successful run.\n",
                encoding="utf-8",
            )

    summary_lines = [
        "# Parallel Course Pipeline Summary",
        "",
        f"- Batch processed: **{len(results)}** course(s)",
        f"- Completed: **{sum(1 for r in results if r.get('status') == 'done')}**",
        f"- Failed (no partial release published): **{sum(1 for r in results if r.get('status') != 'done')}**",
        f"- Catalog duplicates skipped: **{len(plan_meta.get('duplicates_detected', []))}**",
        "",
        "| ID | Course | Status | Tag / Error |",
        "|----|--------|--------|-------------|",
    ]
    for r in results:
        detail = r.get("tag") if r.get("status") == "done" else (r.get("error") or "failed")
        if r.get("assets"):
            detail = f"{detail} ({r['assets']} files)"
        cname = (r.get("name") or r.get("url") or "")[:65].replace("|", " ")
        summary_lines.append(f"| {r.get('id') or '-'} | {cname} | {r.get('status')} | `{detail}` |")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as sf:
            sf.write("\n".join(summary_lines) + "\n")


def fetch_workflow_runs(repo: str) -> dict[str, dict[str, Any]]:
    """Fetch Drive to WebM workflow runs indexed by run_number."""
    if not repo:
        return {}
    proc = run_cmd(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/actions/workflows/drive-to-webm.yml/runs?per_page=100"],
        timeout=180,
    )
    if proc.returncode != 0:
        log(f"::warning::Failed to fetch workflow runs: {proc.stderr.strip()}")
        return {}
    try:
        pages = json.loads(proc.stdout or "[]")
    except Exception as exc:
        log(f"::warning::Could not parse workflow runs JSON: {exc}")
        return {}
    by_num: dict[str, dict[str, Any]] = {}
    for page in pages:
        items = page.get("workflow_runs") if isinstance(page, dict) else (page if isinstance(page, list) else [])
        for r in items or []:
            rn = str(r.get("run_number") or "")
            if rn:
                by_num[rn] = r
    return by_num


def fetch_run_jobs_map(repo: str, runs_by_num: dict[str, dict[str, Any]], run_nums: set[str]) -> dict[str, list[dict[str, Any]] | None]:
    """Fetch job lists in parallel for non-successful runs referenced by releases."""
    jobs_by_num: dict[str, list[dict[str, Any]] | None] = {}

    def fetch_one(rn: str) -> tuple[str, list[dict[str, Any]] | None]:
        run_obj = runs_by_num.get(rn)
        if not run_obj:
            return rn, None
        if run_obj.get("status") != "completed" or run_obj.get("conclusion") == "success":
            return rn, None
        proc = run_cmd(
            ["gh", "api", f"repos/{repo}/actions/runs/{run_obj['id']}/jobs?per_page=20"],
            timeout=60,
        )
        if proc.returncode != 0:
            return rn, None
        try:
            return rn, json.loads(proc.stdout or "{}").get("jobs") or []
        except Exception:
            return rn, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for rn, jobs in pool.map(fetch_one, sorted(run_nums)):
            jobs_by_num[rn] = jobs
    return jobs_by_num


def cmd_cleanup_releases(args: argparse.Namespace) -> None:
    releases = fetch_github_releases(args.repo)
    runs_by_num: dict[str, dict[str, Any]] = {}
    jobs_by_num: dict[str, list[dict[str, Any]] | None] = {}

    if args.purge_incomplete:
        runs_by_num = fetch_workflow_runs(args.repo)
        needed_runs: set[str] = set()
        for rel in releases:
            m = re.match(r"^webm-(\d+)-w(\d+)$", rel.get("tag_name") or "")
            if m and m.group(1) in runs_by_num:
                needed_runs.add(m.group(1))
        if needed_runs:
            jobs_by_num = fetch_run_jobs_map(args.repo, runs_by_num, needed_runs)

    incomplete_releases: list[tuple[dict[str, Any], str]] = []
    by_norm_title: dict[str, list[dict[str, Any]]] = {}

    for rel in releases:
        tag = rel.get("tag_name") or ""
        assets = release_video_assets(rel)
        body = rel.get("body") or ""

        if rel.get("draft"):
            incomplete_releases.append((rel, "incomplete_draft"))
            continue
        if not assets:
            incomplete_releases.append((rel, "empty_or_0_assets"))
            continue

        if args.purge_incomplete:
            m = re.match(r"^webm-(\d+)-w(\d+)$", tag)
            run_obj = runs_by_num.get(m.group(1)) if m else None
            is_running = bool(run_obj and run_obj.get("status") != "completed")
            if not is_running and re.search(r"uploading[….]+", body, re.IGNORECASE):
                incomplete_releases.append((rel, "incomplete_stale_uploading"))
                continue
            if re.search(r"failed to download", body, re.IGNORECASE):
                incomplete_releases.append((rel, "incomplete_partial_download"))
                continue
            if m and m.group(1) in jobs_by_num and jobs_by_num[m.group(1)]:
                worker = m.group(2)
                jobs = jobs_by_num[m.group(1)] or []
                job = next((j for j in jobs if (j.get("name") or "").endswith(f"({worker})")), None)
                if job:
                    conv_step = next(
                        (s for s in (job.get("steps") or []) if re.match(r"^Convert videos", s.get("name") or "", re.IGNORECASE)),
                        None,
                    )
                    if conv_step and conv_step.get("conclusion") != "success":
                        incomplete_releases.append((rel, f"incomplete_conv_{conv_step.get('conclusion')}"))
                        continue

        key = normalize_title(rel.get("name") or tag or "")
        if not key:
            continue
        by_norm_title.setdefault(key, []).append(rel)

    to_delete: list[tuple[dict[str, Any], str]] = list(incomplete_releases)
    kept_titles: set[str] = set()
    kept_drive_ids: set[str] = set()

    for key, group in sorted(by_norm_title.items()):
        ranked = sorted(
            group,
            key=lambda r: (
                len(release_video_assets(r)),
                sum(int(a.get("size") or 0) for a in release_video_assets(r)),
                1 if (r.get("tag_name") or "").startswith("drive-") else 0,
                r.get("created_at") or "",
            ),
            reverse=True,
        )
        keeper = ranked[0]
        kept_titles.add(key)
        ktag = keeper.get("tag_name") or ""
        if ktag.startswith("drive-"):
            kept_drive_ids.add(ktag[len("drive-"):])
        for dup in ranked[1:]:
            to_delete.append((dup, f"duplicate_of:{ktag}"))

    mode = "DRY RUN" if args.dry_run else "EXECUTE"
    log(
        f"[{mode}] Total releases: {len(releases)}, Complete unique kept: {len(kept_titles)}, "
        f"Flagged for deletion: {len(to_delete)} (incomplete={len(incomplete_releases)}, duplicates={len(to_delete) - len(incomplete_releases)})"
    )
    lines = [
        f"# Release Cleanup ({mode})",
        "",
        f"- Total releases scanned: **{len(releases)}**",
        f"- Clean unique courses kept: **{len(kept_titles)}**",
        f"- Incomplete releases flagged: **{len(incomplete_releases)}**",
        f"- Duplicate releases flagged: **{len(to_delete) - len(incomplete_releases)}**",
        f"- Total flagged for deletion: **{len(to_delete)}**",
        "",
        "| Tag | Title | Assets | Reason |",
        "|-----|-------|--------|--------|",
    ]
    for rel, reason in to_delete:
        tag = rel.get("tag_name") or ""
        title = (rel.get("name") or "").replace("|", " ")[:60]
        cnt = len(release_video_assets(rel))
        lines.append(f"| `{tag}` | {title} | {cnt} | `{reason}` |")
        if not args.dry_run and tag:
            proc = run_cmd(["gh", "release", "delete", tag, "--yes", "--cleanup-tag"], timeout=60)
            if proc.returncode != 0:
                log(f"::warning::Could not delete {tag}: {proc.stderr.strip()}")

    # Re-queue courses marked done that have no valid complete release, and optionally reset failed ones
    requeued_missing = 0
    requeued_failed = 0
    if args.requeue_missing or args.requeue_failed:
        progress = load_unified_progress(args.progress_file, args.legacy_glob)
        for rec in progress["courses"]:
            st = rec.get("status")
            nt = normalize_title(rec.get("name") or "")
            did = extract_drive_id(rec.get("url") or "")
            if args.requeue_missing and st == "done":
                if (nt not in kept_titles) and (not did or did not in kept_drive_ids):
                    rec["status"] = "pending_requeue"
                    rec["attempts"] = 0
                    rec.pop("last_error", None)
                    requeued_missing += 1
            elif args.requeue_failed and st == "failed":
                if (nt in kept_titles) or (did and did in kept_drive_ids):
                    rec["status"] = "done"
                else:
                    rec["status"] = "pending_requeue"
                    rec["attempts"] = 0
                    rec.pop("last_error", None)
                    requeued_failed += 1
        if not args.dry_run and (requeued_missing > 0 or requeued_failed > 0):
            save_progress(args.progress_file, progress["courses"])

    lines.append("")
    lines.append(f"- Incomplete/missing `done` courses re-queued: **{requeued_missing}**")
    lines.append(f"- Previously `failed` courses re-queued: **{requeued_failed}**")
    log(f"[{mode}] Requeue counts -> missing_done={requeued_missing}, failed={requeued_failed}")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as sf:
            sf.write("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="COURSES_404 parallel course pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("plan")
    sp.add_argument("--progress-file", default="api-progress.json")
    sp.add_argument("--legacy-glob", default="api-progress-w*.json")
    sp.add_argument("--catalog-url", default="")
    sp.add_argument("--links-file", default="links.txt")
    sp.add_argument("--batch-size", type=int, default=15)
    sp.add_argument("--max-attempts", type=int, default=2)
    sp.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    sp.add_argument("--plan-dir", default="plan_out")
    sp.set_defaults(func=cmd_plan)

    sr = sub.add_parser("process")
    sr.add_argument("--course-json", required=True)
    sr.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    sr.add_argument("--output-format", choices=("auto", "webm"), default="auto")
    sr.add_argument("--kdf-iter", default="600000")
    sr.add_argument("--vp9-crf", default="33")
    sr.add_argument("--audio-kbps", default="128")
    sr.add_argument("--video-workers", type=int, default=2)
    sr.add_argument("--result-dir", default="results_out")
    sr.set_defaults(func=cmd_process)

    sf = sub.add_parser("finalize")
    sf.add_argument("--progress-file", default="api-progress.json")
    sf.add_argument("--legacy-glob", default="api-progress-w*.json")
    sf.add_argument("--links-file", default="links.txt")
    sf.add_argument("--plan-dir", default="plan_in")
    sf.add_argument("--results-dir", default="results_in")
    sf.add_argument("--update-links", action="store_true")
    sf.set_defaults(func=cmd_finalize)

    sc = sub.add_parser("cleanup-releases")
    sc.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    sc.add_argument("--progress-file", default="api-progress.json")
    sc.add_argument("--legacy-glob", default="api-progress-w*.json")
    sc.add_argument("--dry-run", action="store_true")
    sc.add_argument("--purge-incomplete", action="store_true")
    sc.add_argument("--requeue-missing", action="store_true")
    sc.add_argument("--requeue-failed", action="store_true")
    sc.set_defaults(func=cmd_cleanup_releases)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
