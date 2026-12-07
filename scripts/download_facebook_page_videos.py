#!/usr/bin/env python3
"""
Zero-Apify Facebook Page Videos & Reels Lister and Downloader.

Lists every public video and reel of a Facebook page by scrolling the rendered
/videos and /reels tabs with headless Playwright Chromium, deduplicates the
media IDs, and downloads each item concurrently with yt-dlp.

No Apify token, Actor, or credit is used anywhere in this pipeline.

Pipeline:
1. Resolve /share/... short links to the canonical page URL (curl redirect);
   a login redirect is unwrapped through its one-level ``next`` page.
2. Scroll /videos and /reels in headless Chromium until no new links appear.
3. Write urls.txt + manifest.json (one entry per unique video/reel ID).
4. Download .mp4 + .info.json per item via yt-dlp, resumable through the
   media files already on disk, with a bounded retry per item.
5. Record per-item results back into manifest.json.

Usage:
    python3 scripts/download_facebook_page_videos.py \
        "https://www.facebook.com/share/1GGaUUuc87/" \
        --out-dir /root/facebook-downloads/santebio237officiel

    # List only, no download:
    python3 scripts/download_facebook_page_videos.py <page-url> --list-only

Requires: playwright (with Chromium installed) and the yt-dlp binary.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
FACEBOOK_ORIGIN = "https://www.facebook.com"
DEFAULT_OUTPUT_ROOT = Path("/root/facebook-downloads")
BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
MODAL_CLOSE_SELECTORS = [
    'div[aria-label="Close"]',
    'button[aria-label="Close"]',
    '[role="dialog"] [aria-label="Close"]',
    'div[aria-label="Fermer"]',
    'div[aria-label="Fermer"] [role="button"]',
]
DEFAULT_FORMAT = "best[ext=mp4]/best"
TAB_PATH_SEGMENTS = {"videos", "reels", "reels_tab"}


@dataclass(frozen=True)
class MediaItem:
    """One unique Facebook video or reel discovered on a page."""

    id: str
    kind: str  # "reel" | "video"
    url: str
    source_tab: str = ""


def timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def log(message: str) -> None:
    print(f"[{timestamp()}] {message}", flush=True)


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------


def canonicalize_page_url(url: str) -> str:
    """Strip share/query noise and keep the canonical page path.

    ``profile.php?id=...`` pages keep their id parameter because the id is the
    page identity; a trailing tab or media segment (``/videos``, ``/reels``,
    ``/videos/<id>``) is dropped so the page root is what remains.
    """
    parsed = urlparse(url.strip())
    scheme = parsed.scheme or "https"
    host = parsed.netloc or urlparse(FACEBOOK_ORIGIN).netloc
    path = parsed.path.rstrip("/")
    if path.endswith("/profile.php"):
        ids = parse_qs(parsed.query).get("id")
        if ids:
            return f"{scheme}://{host}/profile.php?id={ids[0]}"
    segments = [segment for segment in path.split("/") if segment]
    if len(segments) > 1 and segments[1] in TAB_PATH_SEGMENTS:
        segments = segments[:1]
    page_path = "/" + "/".join(segments) if segments else ""
    return f"{scheme}://{host}{page_path}"


FACEBOOK_AUTH_PATH_SEGMENTS = {"login", "login.php", "checkpoint", "checkpoint_block"}


def unwrap_facebook_login_redirect(url: str) -> str:
    """Return the page URL carried in the ``next`` param of a login redirect.

    Anonymous visits to a page URL are redirected to
    ``/login/?next=<page>``; the page identity lives only in ``next``. Only one
    level is unwrapped, and only to another Facebook URL, so a nested login
    redirect cannot loop.
    """
    parsed = urlparse(url)
    segments = [segment for segment in parsed.path.split("/") if segment]
    if not segments or segments[0] not in FACEBOOK_AUTH_PATH_SEGMENTS:
        return url
    next_values = parse_qs(parsed.query).get("next")
    if not next_values:
        return url
    candidate = urljoin(url, next_values[0].strip())
    host = urlparse(candidate).netloc
    if host != "facebook.com" and not host.endswith(".facebook.com"):
        return url
    return candidate


def resolve_page_url(url: str, curl_bin: str = "curl", timeout: int = 15) -> str:
    """Resolve /share/... redirects to the canonical Facebook page URL."""
    try:
        result = subprocess.run(
            [
                curl_bin,
                "-sIL",
                "-m",
                str(timeout),
                "-o",
                "/dev/null",
                "-w",
                "%{url_effective}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 5,
            check=False,
        )
        effective = (result.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        effective = ""
    effective = unwrap_facebook_login_redirect(effective)
    if "facebook.com" not in effective:
        effective = url
    return canonicalize_page_url(effective)


def page_tab_urls(canonical_url: str) -> list[str]:
    """Return the /videos and /reels tab URLs for a canonical page URL."""
    if "profile.php?id=" in canonical_url:
        return [
            f"{canonical_url}&sk=videos",
            f"{canonical_url}&sk=reels_tab",
        ]
    base = canonical_url.rstrip("/")
    return [f"{base}/videos", f"{base}/reels"]


def slug_for_url(url: str) -> str:
    """Derive a filesystem-friendly slug from a page URL."""
    parsed = urlparse(url)
    if parsed.path.rstrip("/").endswith("/profile.php"):
        ids = parse_qs(parsed.query).get("id")
        if ids:
            return f"profile_{ids[0]}"
    segment = parsed.path.strip("/").split("/")[-1]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", segment).strip("._-")
    return slug or "facebook-page"


def extract_id_and_kind(href: str) -> MediaItem | None:
    """Parse a Facebook href into a :class:`MediaItem`.

    Supports /reel/<id>, /videos/<id>, /<owner>/videos/<id>, /watch/?v=<id>,
    and /video.php?v=<id>. Query strings and fragments are ignored.
    """
    if not href:
        return None
    if href.startswith("/"):
        href = FACEBOOK_ORIGIN + href
    if not urlparse(href).netloc.endswith("facebook.com"):
        return None
    clean = href.split("#")[0].split("?")[0].rstrip("/")

    match = re.search(r"/reel/(\d+)$", clean)
    if match:
        media_id = match.group(1)
        return MediaItem(media_id, "reel", f"{FACEBOOK_ORIGIN}/reel/{media_id}/")

    match = re.search(r"/videos/(?:[^/]+/)?(\d+)$", clean)
    if match:
        media_id = match.group(1)
        return MediaItem(media_id, "video", clean + "/")

    for pattern in (r"[?&]v=(\d+)",):
        match = re.search(pattern, href)
        if match and ("/watch" in href or "/video.php" in href):
            media_id = match.group(1)
            return MediaItem(media_id, "video", f"{FACEBOOK_ORIGIN}/watch/?v={media_id}")

    return None


def merge_item(items: dict[str, MediaItem], item: MediaItem) -> bool:
    """Insert ``item`` into ``items``; return True when the mapping changed.

    A reel URL is preferred over a video URL for the same media ID because the
    reel permalink is the canonical short form.
    """
    existing = items.get(item.id)
    if existing is None:
        items[item.id] = item
        return True
    if existing.kind != "reel" and item.kind == "reel":
        items[item.id] = replace(item, source_tab=existing.source_tab or item.source_tab)
        return True
    return False


def sort_items(items: list[MediaItem]) -> list[MediaItem]:
    """Newest first: numeric IDs descending, non-numeric IDs last."""

    def key(item: MediaItem) -> tuple[int, int, str]:
        if item.id.isdigit():
            return (0, -int(item.id), "")
        return (1, 0, item.id)

    return sorted(items, key=key)


def sort_results(results: list[dict]) -> list[dict]:
    """Newest first, mirroring :func:`sort_items`."""

    def key(result: dict) -> tuple[int, int, str]:
        media_id = str(result.get("id", ""))
        if media_id.isdigit():
            return (0, -int(media_id), "")
        return (1, 0, media_id)

    return sorted(results, key=key)


def index_results(results: list) -> dict[str, dict]:
    """Key well-formed result rows by media id, skipping malformed entries."""
    return {
        str(row["id"]): row
        for row in results
        if isinstance(row, dict) and row.get("id") is not None
    }


def record_results(
    manifest: dict, results: list[dict], prior_manifest: dict | None = None
) -> dict:
    """Record reconciled result rows and refresh ``downloaded_at``.

    The timestamp only advances when the recorded rows changed, so a listing
    or nothing-left-to-download run keeps the original download time.
    """
    prior_manifest = prior_manifest or {}
    prior_downloaded_at = prior_manifest.get("downloaded_at")
    ok_count = sum(1 for result in results if result.get("status") == "ok")
    manifest["ok_count"] = ok_count
    manifest["failed_count"] = len(results) - ok_count
    manifest["results"] = results
    if results != (prior_manifest.get("results") or []):
        manifest["downloaded_at"] = datetime.now(timezone.utc).isoformat()
    elif isinstance(prior_downloaded_at, str) and prior_downloaded_at:
        manifest["downloaded_at"] = prior_downloaded_at
    return manifest


def build_manifest(
    source_url: str, canonical_url: str, items: list[MediaItem]
) -> dict:
    return {
        "source_url": source_url,
        "canonical_url": canonical_url,
        "discovered_at": datetime.now(timezone.utc).isoformat(),
        "total_discovered": len(items),
        "items": [asdict(item) for item in items],
    }


def write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def write_listing(
    out_dir: Path,
    source_url: str,
    canonical_url: str,
    items: list[MediaItem],
) -> dict:
    """Write urls.txt + manifest.json and return the manifest."""
    out_dir.mkdir(parents=True, exist_ok=True)
    urls = "\n".join(item.url for item in items)
    (out_dir / "urls.txt").write_text(urls + ("\n" if urls else ""), encoding="utf-8")
    manifest = build_manifest(source_url, canonical_url, items)
    write_json_atomic(out_dir / "manifest.json", manifest)
    return manifest


def build_yt_dlp_command(
    item: MediaItem,
    media_dir: Path,
    yt_dlp_bin: str = "yt-dlp",
    cookies: Path | None = None,
    video_format: str = DEFAULT_FORMAT,
) -> list[str]:
    """Build the yt-dlp argv for one media item."""
    command = [
        yt_dlp_bin,
        "--no-warnings",
        "--no-update",
        "--no-playlist",
        "--retries",
        "3",
        "--fragment-retries",
        "3",
        "-f",
        video_format,
        "--merge-output-format",
        "mp4",
        "--write-info-json",
        "-o",
        str(media_dir / "%(id)s.%(ext)s"),
    ]
    if cookies is not None:
        command += ["--cookies", str(cookies)]
    command.append(item.url)
    return command


MEDIA_EXTENSIONS = (".mp4", ".mkv", ".webm", ".mov", ".m4v")


def find_media_file(media_dir: Path, media_id: str) -> Path | None:
    """Return the finished media file for ``media_id``, if any.

    Only exact ``<id><media-extension>`` names count: yt-dlp's intermediate
    ``<id>.f137.mp4`` format files must never be mistaken for a finished item.
    """
    for extension in MEDIA_EXTENSIONS:
        candidate = media_dir / f"{media_id}{extension}"
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def read_info_json(media_dir: Path, media_id: str) -> dict:
    info_path = media_dir / f"{media_id}.info.json"
    try:
        payload = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def completed_result(item: MediaItem, media_file: Path, attempts: int = 1) -> dict:
    """Build the manifest row for an item whose media file is on disk."""
    info = read_info_json(media_file.parent, item.id)
    title = info.get("title")
    duration = info.get("duration")
    view_count = info.get("view_count")
    return {
        **asdict(item),
        "status": "ok",
        "file": str(media_file),
        "size_bytes": media_file.stat().st_size,
        "title": title if isinstance(title, str) else "",
        "duration": duration if isinstance(duration, (int, float)) else None,
        "view_count": view_count if isinstance(view_count, int) else None,
        "attempts": attempts,
        "error": "",
    }


def download_item(
    item: MediaItem,
    media_dir: Path,
    *,
    yt_dlp_bin: str = "yt-dlp",
    cookies: Path | None = None,
    video_format: str = DEFAULT_FORMAT,
    timeout: int = 600,
    retries: int = 2,
) -> dict:
    """Download one item with yt-dlp, retrying transient failures."""
    media_dir.mkdir(parents=True, exist_ok=True)
    command = build_yt_dlp_command(
        item, media_dir, yt_dlp_bin, cookies, video_format
    )
    last_error = ""
    attempts = 0
    for attempt in range(1, max(1, retries) + 1):
        attempts = attempt
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout, check=False
            )
            last_error = (result.stderr or result.stdout or "").strip()[-500:]
        except subprocess.TimeoutExpired:
            last_error = f"yt-dlp timed out after {timeout}s"
        except OSError as exc:
            last_error = f"failed to execute {yt_dlp_bin}: {exc}"
        media_file = find_media_file(media_dir, item.id)
        if media_file is not None:
            return completed_result(item, media_file, attempts)
    return {
        **asdict(item),
        "status": "failed",
        "file": None,
        "size_bytes": 0,
        "title": "",
        "duration": None,
        "view_count": None,
        "attempts": attempts,
        "error": last_error,
    }


def reconcile_results(
    items: list[MediaItem],
    prior: dict[str, dict],
    current: list[dict],
    media_dir: Path,
) -> list[dict]:
    """Result rows describing the media files that actually exist.

    Every row belongs to an item of ``items``: an item is ``ok`` exactly when
    its media file is on disk, a failure keeps its last recorded error, and
    items that were never attempted stay without a row.
    """
    latest = {**prior, **index_results(current)}
    rows: list[dict] = []
    for item in items:
        row = latest.get(item.id)
        media_file = find_media_file(media_dir, item.id)
        if media_file is not None:
            attempts = 0
            if row is not None:
                try:
                    attempts = int(row.get("attempts") or 0)
                except (TypeError, ValueError):
                    attempts = 0
            rows.append(completed_result(item, media_file, attempts))
        elif row is not None and row.get("status") != "ok":
            rows.append({**row, **asdict(item)})
    return sort_results(rows)


# ---------------------------------------------------------------------------
# Browser discovery
# ---------------------------------------------------------------------------


async def dismiss_modals(page) -> None:
    for selector in MODAL_CLOSE_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.is_visible(timeout=400):
                await locator.click()
                await page.wait_for_timeout(500)
        except Exception:
            pass


async def _route_block_heavy(route) -> None:
    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
        await route.abort()
    else:
        await route.continue_()


async def scrape_tab(
    context,
    tab_url: str,
    max_scrolls: int,
    stagnant_limit: int,
    scroll_pause_ms: int = 2000,
    prior_has_items: bool = False,
) -> tuple[dict[str, MediaItem], bool]:
    """Scroll one tab until ``stagnant_limit`` consecutive scrolls add nothing.

    Returns the items found and whether the tab failed to load or scrape fully.
    A tab that yields nothing although an earlier manifest listed media from it
    is treated as failed: that is how a login or checkpoint wall served with
    HTTP 200 presents itself.
    """
    page = await context.new_page()
    await page.route("**/*", _route_block_heavy)
    found: dict[str, MediaItem] = {}
    failed = False
    log(f"[discover] Opening {tab_url}")
    try:
        await page.goto(tab_url, wait_until="domcontentloaded", timeout=35000)
    except Exception as exc:  # navigation errors are non-fatal; scrape what loaded
        log(f"[discover] Warning loading {tab_url}: {exc}")
        failed = True

    stagnant = 0
    try:
        await page.wait_for_timeout(3500)
        await dismiss_modals(page)
        for step in range(max_scrolls):
            hrefs = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
            added = 0
            for href in hrefs:
                item = extract_id_and_kind(href)
                if item is not None and merge_item(found, replace(item, source_tab=tab_url)):
                    added += 1

            stagnant = 0 if added else stagnant + 1
            if step % 5 == 0 or added:
                log(
                    f"[discover] {tab_url} step={step} total={len(found)} "
                    f"(+{added}, stagnant={stagnant}/{stagnant_limit})"
                )
            if stagnant >= stagnant_limit:
                break

            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(scroll_pause_ms)
            if step % 4 == 0:
                await dismiss_modals(page)
        else:
            log(
                f"[discover] Warning: {tab_url} reached max_scrolls={max_scrolls} "
                "before the feed stopped growing; the listing may be truncated "
                "(raise --max-scrolls to scrape further)."
            )
    except Exception as exc:
        log(f"[discover] Warning scraping {tab_url} after {len(found)} items: {exc}")
        failed = True
    finally:
        try:
            await page.close()
        except Exception as exc:
            log(f"[discover] Warning closing {tab_url}: {exc}")
    if not failed and not found and prior_has_items:
        log(
            f"[discover] Warning: {tab_url} yielded no items although the previous "
            "manifest listed media from it; treating the tab as failed."
        )
        failed = True
    return found, failed


async def discover_page_items(
    canonical_url: str,
    *,
    max_scrolls: int = 80,
    stagnant_limit: int = 6,
    headed: bool = False,
    prior_source_tabs: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[MediaItem], list[str]]:
    """Scroll every media tab of a page and return unique items, newest first.

    The second value lists the tab URLs that failed to load or scrape fully, so
    callers can refuse to treat a partial listing as the page's complete one.
    ``prior_source_tabs`` is the set of tab URLs an earlier manifest recorded
    media from; a tab in it that now yields nothing is reported as failed.
    """
    from playwright.async_api import async_playwright

    merged: dict[str, MediaItem] = {}
    failed_tabs: list[str] = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=not headed, args=["--no-sandbox"])
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        try:
            for tab_url in page_tab_urls(canonical_url):
                tab_items, tab_failed = await scrape_tab(
                    context,
                    tab_url,
                    max_scrolls=max_scrolls,
                    stagnant_limit=stagnant_limit,
                    prior_has_items=tab_url in prior_source_tabs,
                )
                if tab_failed:
                    failed_tabs.append(tab_url)
                for item in tab_items.values():
                    merge_item(merged, item)
        finally:
            await browser.close()

    return sort_items(list(merged.values())), failed_tabs


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def read_manifest(path: Path) -> dict:
    """Read a manifest.json payload written by this tool; empty when absent."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def is_http_url(value: object) -> bool:
    """True when ``value`` is an absolute http(s) URL usable as an argv token."""
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def manifest_source_tabs(payload: dict) -> set[str]:
    """Tab URLs that the manifest recorded at least one media item from."""
    rows = payload.get("items")
    if not isinstance(rows, list):
        return set()
    tabs: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        source_tab = row.get("source_tab")
        if isinstance(source_tab, str) and source_tab:
            tabs.add(source_tab)
    return tabs


def load_manifest_items(path: Path) -> list[MediaItem]:
    """Read media items back from a manifest.json written by this tool.

    A missing, unreadable, or malformed manifest yields no items rather than an
    exception; rows whose id, url, kind, or source_tab cannot be used as typed
    :class:`MediaItem` fields are skipped.
    """
    payload = read_manifest(path)
    rows = payload.get("items")
    if not isinstance(rows, list):
        return []
    items: list[MediaItem] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        media_id = row.get("id")
        url = row.get("url")
        kind = row.get("kind")
        source_tab = row.get("source_tab")
        if media_id in (None, "") or not is_http_url(url):
            continue
        if (kind is not None and not isinstance(kind, str)) or (
            source_tab is not None and not isinstance(source_tab, str)
        ):
            continue
        items.append(
            MediaItem(
                id=str(media_id),
                kind=kind or "video",
                url=url,
                source_tab=source_tab or "",
            )
        )
    return sort_items(items)


def run_downloads(
    items: list[MediaItem],
    media_dir: Path,
    *,
    workers: int,
    yt_dlp_bin: str,
    cookies: Path | None,
    video_format: str,
    timeout: int,
    retries: int,
) -> list[dict]:
    results: list[dict] = []
    log(f"[download] Starting {len(items)} downloads with {workers} workers...")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                download_item,
                item,
                media_dir,
                yt_dlp_bin=yt_dlp_bin,
                cookies=cookies,
                video_format=video_format,
                timeout=timeout,
                retries=retries,
            ): item
            for item in items
        }
        for index, future in enumerate(as_completed(futures), 1):
            result = future.result()
            results.append(result)
            size_mb = result["size_bytes"] / (1024 * 1024)
            detail = f"{size_mb:.1f} MB" if result["status"] == "ok" else result["error"][-120:]
            log(
                f"[download] ({index}/{len(items)}) {result['id']} "
                f"[{result['kind']}] -> {result['status']} {detail}"
            )
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "List and download every public video and reel of a Facebook page "
            "with Playwright + yt-dlp, using zero Apify credits."
        )
    )
    parser.add_argument("url", help="Facebook page URL or /share/... short link")
    parser.add_argument(
        "--out-dir",
        default="",
        help=f"Output directory (default: {DEFAULT_OUTPUT_ROOT}/<page-slug>)",
    )
    parser.add_argument(
        "--from-manifest",
        default="",
        help=(
            "Reuse the items of an existing manifest.json instead of scrolling "
            "the page again (useful to resume downloads)"
        ),
    )
    parser.add_argument(
        "--max-scrolls", type=int, default=80, help="Max scroll steps per tab (default: 80)"
    )
    parser.add_argument(
        "--stagnant-limit",
        type=int,
        default=6,
        help="Stop a tab after N scrolls with no new items (default: 6)",
    )
    parser.add_argument(
        "--workers", type=int, default=4, help="Concurrent yt-dlp downloads (default: 4)"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help=(
            "Optional cap on items downloaded in this run "
            "(items whose media file already exists are skipped)"
        ),
    )
    parser.add_argument(
        "--list-only", action="store_true", help="Only list media; skip downloading"
    )
    parser.add_argument(
        "--headed", action="store_true", help="Show the Chromium window (debugging)"
    )
    parser.add_argument(
        "--cookies", default="", help="Optional cookies.txt file passed to yt-dlp"
    )
    parser.add_argument(
        "--video-format",
        default=DEFAULT_FORMAT,
        help=f"yt-dlp format selector (default: {DEFAULT_FORMAT!r})",
    )
    parser.add_argument(
        "--retries", type=int, default=2, help="yt-dlp attempts per item (default: 2)"
    )
    parser.add_argument(
        "--yt-dlp", default="yt-dlp", help="yt-dlp executable (default: yt-dlp)"
    )
    parser.add_argument(
        "--timeout", type=int, default=600, help="Per-attempt download timeout in seconds"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    canonical = resolve_page_url(args.url)
    slug = slug_for_url(canonical)
    out_dir = Path(args.out_dir) if args.out_dir else DEFAULT_OUTPUT_ROOT / slug
    media_dir = out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    cookies = Path(args.cookies) if args.cookies else None
    manifest_path = out_dir / "manifest.json"
    prior_manifest = read_manifest(manifest_path)
    prior_rows = prior_manifest.get("results")
    prior_results = index_results(prior_rows if isinstance(prior_rows, list) else [])

    log(f"[init] Input: {args.url} -> Canonical: {canonical}")
    log(f"[init] Output dir: {out_dir}")

    items: list[MediaItem]
    failed_tabs: list[str] = []
    if args.from_manifest:
        items = load_manifest_items(Path(args.from_manifest))
    else:
        items, failed_tabs = asyncio.run(
            discover_page_items(
                canonical,
                max_scrolls=args.max_scrolls,
                stagnant_limit=args.stagnant_limit,
                headed=args.headed,
                prior_source_tabs=manifest_source_tabs(prior_manifest),
            )
        )
    if args.from_manifest:
        log(f"[discover] Reused {len(items)} items from {args.from_manifest}")
    else:
        log(f"[discover] Total unique videos & reels found: {len(items)}")
    if not items:
        if args.from_manifest:
            log(
                f"[error] No loadable items in {args.from_manifest}. Expected a "
                "manifest.json written by this tool with an 'items' list."
            )
        else:
            log(
                f"[error] No videos or reels found for {canonical}. Use the page "
                "root URL (a /videos, /reels, or single-video URL is not a page) and "
                "make sure Facebook served the page instead of a login or blocked page."
            )
        return 2
    if failed_tabs:
        manifest = build_manifest(args.url, canonical, items)
        log(
            f"[error] Incomplete discovery: {', '.join(failed_tabs)} failed to load "
            f"fully. Leaving {manifest_path} and urls.txt untouched; continuing with "
            f"the {len(items)} item(s) found this run."
        )
    else:
        manifest = write_listing(out_dir, args.url, canonical, items)
    record_results(
        manifest,
        reconcile_results(items, prior_results, [], media_dir),
        prior_manifest,
    )
    if not failed_tabs:
        write_json_atomic(manifest_path, manifest)

    if args.list_only:
        if failed_tabs:
            log("[error] Partial discovery; listing not written.")
            return 1
        log(f"[done] List-only mode. Saved {out_dir / 'urls.txt'} and {manifest_path}")
        return 0

    pending = [item for item in items if find_media_file(media_dir, item.id) is None]
    targets = pending[: args.limit] if args.limit > 0 else pending
    results = run_downloads(
        targets,
        media_dir,
        workers=max(1, args.workers),
        yt_dlp_bin=args.yt_dlp,
        cookies=cookies,
        video_format=args.video_format,
        timeout=args.timeout,
        retries=args.retries,
    )

    record_results(
        manifest,
        reconcile_results(items, prior_results, results, media_dir),
        prior_manifest,
    )
    if not failed_tabs:
        write_json_atomic(manifest_path, manifest)

    if failed_tabs:
        log(
            f"[done] Partial run: {manifest['ok_count']}/{manifest['total_discovered']}"
            f" of the items discovered this run are downloaded "
            f"(failed={manifest['failed_count']}); {manifest_path} and urls.txt were "
            f"left untouched because {', '.join(failed_tabs)} did not load fully."
        )
        return 1
    log(
        f"[done] Collection: {manifest['ok_count']}/{manifest['total_discovered']} downloaded "
        f"(failed={manifest['failed_count']}); this run targeted {len(targets)} item(s). "
        f"Manifest: {manifest_path}"
    )
    return 0 if manifest["failed_count"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
