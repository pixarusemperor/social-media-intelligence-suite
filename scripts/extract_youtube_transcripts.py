#!/usr/bin/env python3
"""
extract_youtube_transcripts.py - Zero-Cost YouTube Transcript & Caption Harvester

Extracts transcripts and captions for every video of any YouTube channel for $0.00
using local unmetered Tor+Privoxy gateway + Chrome TLS impersonation (curl_cffi).
No paid proxies. No Apify.

Outputs for each video:
  - transcript.txt  (clean human-readable text with [HH:MM:SS] timestamps)
  - transcript.srt  (standard SubRip subtitle format)
  - transcript.json (structured timestamps, duration, text segments)
  - metadata.json   (video metadata: title, duration, view count, etc.)

NETWORK RECIPE (why this works from a datacenter IP)
----------------------------------------------------
YouTube refuses datacenter addresses well before the TLS cipher matters: the
watch page answers 429 / "Sign in to confirm you're not a bot" and /api/timedtext
returns HTTP 429 even with a perfect browser fingerprint. The proven recipe is:

1. Route every request through Privoxy at http://127.0.0.1:8118, which forwards
   to the local Tor SOCKS5 listener on 127.0.0.1:9050. Use curl_cffi with
   impersonate="chrome124" so the TLS JA3/JA4 and HTTP/2 fingerprint match a
   real Chrome browser.
2. Read the player response with the InnerTube VISIONOS client instead of the
   plain watch page. That client still returns playabilityStatus "OK" plus
   captionTracks from a Tor exit, where the web client demands a login.
3. When YouTube does block (HTTP 429, a body containing "Sign in to confirm
   you're not a bot", or playabilityStatus LOGIN_REQUIRED), ask Tor for a fresh
   identity: connect to the control port 127.0.0.1:9051, authenticate with the
   hex-encoded cookie at /run/tor/control.authcookie, send SIGNAL NEWNYM, close,
   wait a few seconds, then retry. Attempts are bounded.
4. Tor circuits are short-lived by design: MaxCircuitDirtiness defaults to 900
   seconds (15 minutes), so one exit cannot carry a whole channel crawl. Do not
   pin an identity - rotate per video or per retry, as this script does.

A missing control port or cookie never aborts a run: rotation degrades to a
clear log line and the request simply retries on the current circuit.
"""

import re
import json
import time
import socket
import argparse
import subprocess
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from curl_cffi import requests

DEFAULT_PROXY = "http://127.0.0.1:8118"
BASE_DIR = Path("/root/Apify")

# Tor control port: the identity-rotation channel (stdlib socket, no extra deps).
TOR_CONTROL_HOST = "127.0.0.1"
TOR_CONTROL_PORT = 9051
TOR_COOKIE_PATH = "/run/tor/control.authcookie"
TOR_NEWNYM_WAIT = 5.0

# InnerTube VISIONOS client, proven to return playabilityStatus OK + caption
# tracks from Tor exits where the web watch page demands a login.
INNERTUBE_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player"
VISIONOS_CLIENT_NAME = "101"
VISIONOS_CLIENT_VERSION = "1.02"
VISIONOS_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/26.0 Safari/605.1.15"
)
# Public visitor id used by the VISIONOS InnerTube client (not a secret).
VISIONOS_VISITOR_DATA = (
    "CgtfM3FBR1JGNVFFOCiSybXXBjIKCgJJUhIEGgAgYWKqAgqnAkN0b0JDQVVTakFFQkRCNlBEQU1zQURo"
    "QlhFcFJmTl9NWnBOSmloTzBTOXM1ekNYeldDU1R3NVd6NnhRN0VNcVBXSFBLQnN6RlNqMkFRMlV1"
    "VlBoVmFuX3ZqRFZLRUpxc29KZ1d1R0UyTC1wSlVSd204bnpRY2VQTG82bE1VZHo2WURMZVJTWEVf"
    "dHdLTkVTbEV3NHVMYTNyM1ctQ0tJSWFNTnhSN3Q5cXA2bkpGdnJrZm83bmdXZkdqSEJZUTh4TDhq"
    "QlUzU2dGTWtVQkhGajFhbXFqTEw2d0pFRmpxVWJ2c2JBd1BGMTlDcFB2Y0hxUHdPVXdYcXNrVEJ0"
    "VzJpd1Z0RWZsRjVzS0FxVDVMNHVfUXJYaWNiVDhEa0N5andBN0tkaDJ6Z0k%3D"
)

BOT_WALL_MARKERS = (
    "sign in to confirm you're not a bot",
    "sign in to confirm you\u2019re not a bot",
    "unusual traffic",
)

# Guards the single shared Tor identity: concurrent workers must not stampede
# NEWNYM. The generation counter lets a blocked worker notice that another one
# already rotated and simply retry instead of rotating again.
_ROTATION_LOCK = threading.Lock()
_ROTATION_GENERATION = 0


def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Sanitizes strings for safe cross-platform directory and file naming."""
    clean = re.sub(r'[\\/*?:"<>|]', "", name)
    clean = re.sub(r'\s+', " ", clean).strip()
    return clean[:max_length]


def format_timestamp_txt(seconds: float) -> str:
    """Formats seconds into [HH:MM:SS] string."""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"[{h:02d}:{m:02d}:{s:02d}]"


def format_timestamp_srt(seconds: float) -> str:
    """Formats seconds into HH:MM:SS,mmm string for SRT subtitles."""
    millis = int(round((seconds - int(seconds)) * 1000))
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"


def _proxy_map(proxy: str) -> dict:
    """Builds the curl_cffi proxy mapping so http and https share Privoxy."""
    return {"http": proxy, "https": proxy}


def rotate_tor_identity(control_port: int = TOR_CONTROL_PORT,
                        cookie_path: str = TOR_COOKIE_PATH,
                        log=print) -> bool:
    """Asks Tor for a fresh circuit via SIGNAL NEWNYM on the control port.

    Tor's control protocol authenticates with the hex encoding of the cookie at
    /run/tor/control.authcookie. Tolerant by design: an unreachable control port
    or a missing cookie is a logged no-op returning False, never an exception, so
    a crawl keeps running on the current circuit. Returns True only when Tor
    acknowledged both AUTHENTICATE and SIGNAL NEWNYM.
    """
    try:
        cookie_hex = Path(cookie_path).read_bytes().hex()
    except OSError as exc:
        log(f"[!] Tor rotation skipped: cannot read control cookie {cookie_path} "
            f"({exc.strerror or exc})")
        return False

    try:
        with socket.create_connection((TOR_CONTROL_HOST, control_port), timeout=5) as sock:
            sock.sendall(
                f"AUTHENTICATE {cookie_hex}\r\nSIGNAL NEWNYM\r\nQUIT\r\n".encode("ascii")
            )
            sock.settimeout(5)
            replies = b""
            while True:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                replies += chunk
    except OSError as exc:
        log(f"[!] Tor rotation skipped: control port {TOR_CONTROL_HOST}:{control_port} "
            f"unreachable ({exc})")
        return False

    if replies.count(b"250 OK") < 2:
        detail = replies.decode("utf-8", "replace").strip().splitlines()
        log(f"[!] Tor rotation failed: {detail[0] if detail else 'no reply from control port'}")
        return False

    log(f"[*] Tor identity rotated (NEWNYM on {TOR_CONTROL_HOST}:{control_port})")
    return True


def is_bot_wall(status_code=None, body=None, playability_status=None) -> bool:
    """True when YouTube is refusing the current Tor identity, not the video.

    Covers the observed signatures: HTTP 429 (or 403), a body containing
    "Sign in to confirm you're not a bot", and playabilityStatus LOGIN_REQUIRED.
    """
    if playability_status and str(playability_status).upper() == "LOGIN_REQUIRED":
        return True
    if status_code in (403, 429):
        return True
    if body:
        lowered = body.lower()
        if any(marker in lowered for marker in BOT_WALL_MARKERS):
            return True
    return False


def _rotate_if_stale(generation: int, control_port: int, cookie_path: str,
                     wait_seconds: float, enabled: bool, log=print) -> bool:
    """Rotates the Tor identity once per blocked burst, then lets callers retry.

    If another worker already rotated since ``generation`` was observed, this is
    a no-op: the caller simply retries on the fresh circuit.
    """
    global _ROTATION_GENERATION

    if not enabled:
        return False

    with _ROTATION_LOCK:
        if _ROTATION_GENERATION != generation:
            return False
        rotated = rotate_tor_identity(control_port, cookie_path, log=log)
        if rotated:
            _ROTATION_GENERATION += 1

    # Give Tor time to build the new circuit before the retry. Done outside the
    # lock so workers waiting on the same rotation sleep concurrently.
    time.sleep(wait_seconds if rotated else min(wait_seconds, 2.0))
    return rotated


def request_with_rotation(send, label: str, *,
                          max_attempts: int = 3,
                          rotation_wait: float = TOR_NEWNYM_WAIT,
                          control_port: int = TOR_CONTROL_PORT,
                          cookie_path: str = TOR_COOKIE_PATH,
                          rotate: bool = True,
                          log=print):
    """Runs ``send()`` until it stops hitting a bot wall, rotating Tor between tries.

    ``send`` returns ``(status_code, body_text, payload)``. Network exceptions
    are treated as soft failures. No HTTP error is raised; the last triple is
    returned so the caller can report an accurate reason. Attempts are bounded
    by ``max_attempts`` and each retry waits for a fresh Tor identity.
    """
    last = (None, "", None)
    for attempt in range(1, max_attempts + 1):
        generation = _ROTATION_GENERATION
        try:
            last = send()
        except Exception as exc:
            last = (None, str(exc), None)

        status, body, payload = last
        playability = None
        if isinstance(payload, dict):
            playability = (payload.get("playabilityStatus") or {}).get("status")

        blocked = is_bot_wall(status, body, playability)
        if not blocked:
            if status is None and attempt < max_attempts:
                log(f"[!] {label}: network error ({body or 'unknown'}) - retrying "
                    f"[attempt {attempt}/{max_attempts}]")
                time.sleep(1)
                continue
            return last

        if attempt == max_attempts:
            break

        reason = f"HTTP {status}" if status is not None else "network error"
        if playability:
            reason += f", playability {playability}"
        log(f"[!] {label}: blocked ({reason}) - rotating Tor identity "
            f"[attempt {attempt}/{max_attempts}]")
        _rotate_if_stale(generation, control_port, cookie_path, rotation_wait, rotate, log)

    return last


def _player_payload(video_id: str) -> dict:
    """Builds the InnerTube player request body for the VISIONOS client."""
    return {
        "context": {
            "client": {
                "clientName": "VISIONOS",
                "clientVersion": VISIONOS_CLIENT_VERSION,
                "deviceMake": "Apple",
                "deviceModel": "RealityDevice17,1",
                "userAgent": VISIONOS_USER_AGENT,
                "osName": "visionOS",
                "osVersion": "26.5.23O471",
                "hl": "en",
                "gl": "US",
                "visitorData": VISIONOS_VISITOR_DATA,
            }
        },
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }


def _innertube_headers() -> dict:
    """Headers that make the InnerTube VISIONOS handshake match the client."""
    return {
        "X-YouTube-Client-Name": VISIONOS_CLIENT_NAME,
        "X-YouTube-Client-Version": VISIONOS_CLIENT_VERSION,
        "X-Goog-Visitor-Id": VISIONOS_VISITOR_DATA,
        "User-Agent": VISIONOS_USER_AGENT,
        "Content-Type": "application/json",
        "Origin": "https://www.youtube.com",
        "Accept-Language": "en-US,en;q=0.9",
    }


def fetch_player_response(video_id: str, proxy: str,
                          max_attempts: int = 3,
                          rotation_wait: float = TOR_NEWNYM_WAIT,
                          control_port: int = TOR_CONTROL_PORT,
                          cookie_path: str = TOR_COOKIE_PATH,
                          rotate: bool = True,
                          log=print):
    """Fetches the InnerTube player response for one video through Privoxy.

    Returns the decoded response dict, or None when YouTube kept refusing the
    identity after every rotation.
    """
    def send():
        response = requests.post(
            INNERTUBE_PLAYER_URL,
            json=_player_payload(video_id),
            headers=_innertube_headers(),
            impersonate="chrome124",
            proxies=_proxy_map(proxy),
            timeout=25,
        )
        payload = None
        try:
            payload = response.json()
        except Exception:
            pass
        return response.status_code, response.text, payload

    status, _body, payload = request_with_rotation(
        send, f"player response {video_id}",
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path,
        rotate=rotate, log=log,
    )
    if not isinstance(payload, dict):
        log(f"  [!] Player response unavailable for {video_id}: HTTP {status}")
        return None

    playability = payload.get("playabilityStatus") or {}
    if playability.get("status") not in (None, "OK"):
        reason = playability.get("reason") or ""
        log(f"  [!] Player response for {video_id}: {playability.get('status')} {reason}".strip())
        return None
    return payload


def select_caption_track(player_response):
    """Picks the best English track from an InnerTube player response.

    Manual (uploaded) subtitles win over auto-generated ASR tracks. Returns
    ``(track, track_type)`` or ``(None, None)`` when no English track exists.
    """
    tracks = (
        (player_response.get("captions") or {})
        .get("playerCaptionsTracklistRenderer", {})
        .get("captionTracks") or []
    )
    if not tracks:
        return None, None

    manual = [t for t in tracks if (t.get("kind") or "").lower() != "asr"]
    auto = [t for t in tracks if (t.get("kind") or "").lower() == "asr"]

    for pool, track_type in ((manual, "manual"), (auto, "auto")):
        for language in ("en", "en-US", "en-GB", "en-orig"):
            for track in pool:
                if (track.get("languageCode") or "").lower() == language.lower():
                    return track, track_type
    return None, None


def select_ytdlp_track(metadata: dict):
    """Picks the best English track from a yt-dlp metadata payload."""
    auto_subs = metadata.get("automatic_captions", {})
    manual_subs = metadata.get("subtitles", {})

    for lang in ["en", "en-US", "en-GB"]:
        if lang in manual_subs and manual_subs[lang]:
            return manual_subs[lang][0], "manual"

    for lang in ["en-orig", "en", "en-US"]:
        if lang in auto_subs and auto_subs[lang]:
            for item in auto_subs[lang]:
                if item.get("ext") == "json3":
                    return item, "auto"
            return auto_subs[lang][0], "auto"

    return None, None


def fetch_ytdlp_metadata(video_id: str, proxy: str,
                         max_attempts: int = 3,
                         rotation_wait: float = TOR_NEWNYM_WAIT,
                         control_port: int = TOR_CONTROL_PORT,
                         cookie_path: str = TOR_COOKIE_PATH,
                         rotate: bool = True,
                         log=print):
    """Reads rich video metadata via yt-dlp, rotating the identity on bot walls.

    yt-dlp fills fields InnerTube does not expose cheaply (like counts, publish
    date). Failures here are non-fatal: the caller still has the player response.
    """
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = ["yt-dlp", "--proxy", proxy, "--dump-json", video_url]

    def send():
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode == 0:
            try:
                return 200, result.stdout, json.loads(result.stdout)
            except json.JSONDecodeError:
                return 200, result.stdout, None
        message = result.stderr or ""
        status = 429 if "429" in message else 403 if is_bot_wall(None, message) else 500
        return status, message, None

    _status, _body, payload = request_with_rotation(
        send, f"yt-dlp metadata {video_id}",
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path,
        rotate=rotate, log=log,
    )
    return payload if isinstance(payload, dict) else None


def fetch_timedtext(caption_url: str, proxy: str, video_id: str,
                    max_attempts: int = 3,
                    rotation_wait: float = TOR_NEWNYM_WAIT,
                    control_port: int = TOR_CONTROL_PORT,
                    cookie_path: str = TOR_COOKIE_PATH,
                    rotate: bool = True,
                    log=print):
    """Downloads a json3 caption payload through Privoxy, rotating on 429."""
    def send():
        response = requests.get(
            caption_url,
            impersonate="chrome124",
            proxies=_proxy_map(proxy),
            timeout=20,
        )
        return response.status_code, response.text, None

    status, body, _payload = request_with_rotation(
        send, f"captions {video_id}",
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path,
        rotate=rotate, log=log,
    )
    if status != 200 or not body:
        return None, status
    return body, status


def _metadata_from_player(player_response: dict) -> dict:
    """Extracts the metadata available in an InnerTube player response."""
    details = player_response.get("videoDetails") or {}
    microformat = (
        (player_response.get("microformat") or {})
        .get("playerMicroformatRenderer", {})
        or {}
    )

    upload_date = ""
    for key in ("uploadDate", "publishDate"):
        digits = re.sub(r"\D", "", microformat.get(key) or "")
        if len(digits) >= 8:
            upload_date = digits[:8]
            break

    return {
        "title": details.get("title") or "",
        "duration": int(details.get("lengthSeconds") or 0),
        "upload_date": upload_date,
        "view_count": int(details.get("viewCount") or 0),
        "like_count": 0,
    }


def get_channel_inventory(channel_url: str, proxy: str, include_streams: bool = True,
                          include_shorts: bool = False,
                          max_attempts: int = 3,
                          rotation_wait: float = TOR_NEWNYM_WAIT,
                          control_port: int = TOR_CONTROL_PORT,
                          cookie_path: str = TOR_COOKIE_PATH,
                          rotate: bool = True):
    """
    Retrieves full inventory of videos for a YouTube channel via yt-dlp flat playlist.
    """
    endpoints = []
    base = channel_url.rstrip("/")
    endpoints.append((f"{base}/videos", "video"))
    if include_streams:
        endpoints.append((f"{base}/streams", "stream"))
    if include_shorts:
        endpoints.append((f"{base}/shorts", "short"))

    all_items = []
    seen_ids = set()

    for url, category in endpoints:
        print(f"[*] Discovering {category}s from: {url}")
        cmd = ["yt-dlp", "--proxy", proxy, "--flat-playlist", "--dump-json", url]

        result = None
        for attempt in range(1, max_attempts + 1):
            generation = _ROTATION_GENERATION
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if result.returncode == 0:
                break
            if not is_bot_wall(None, result.stderr or "") or attempt == max_attempts:
                break
            print(f"  [!] Playlist query blocked - rotating Tor identity "
                  f"[attempt {attempt}/{max_attempts}]")
            _rotate_if_stale(generation, control_port, cookie_path, rotation_wait, rotate)

        if result is None or result.returncode != 0:
            stderr = result.stderr[:120] if result is not None else "no result"
            print(f"  [!] Warning querying {url}: {stderr}")
            continue

        count = 0
        for line in result.stdout.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                vid_id = item.get("id")
                if vid_id and vid_id not in seen_ids:
                    seen_ids.add(vid_id)
                    item["_category"] = category
                    all_items.append(item)
                    count += 1
            except Exception:
                pass
        print(f"  [+] Found {count} {category}s")

    return all_items


def fetch_video_transcript(video_id: str, proxy: str,
                           max_attempts: int = 3,
                           rotation_wait: float = TOR_NEWNYM_WAIT,
                           control_port: int = TOR_CONTROL_PORT,
                           cookie_path: str = TOR_COOKIE_PATH,
                           rotate: bool = True):
    """
    Extracts transcript track URL via InnerTube/yt-dlp through Tor, then fetches
    the raw json3 payload using curl_cffi with Chrome TLS impersonation.

    Every request stays on the Privoxy gateway; 429s and bot walls trigger a Tor
    identity rotation and a bounded retry.
    """
    player = fetch_player_response(
        video_id, proxy,
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path, rotate=rotate,
    )
    metadata = fetch_ytdlp_metadata(
        video_id, proxy,
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path, rotate=rotate,
    )

    if not player and not metadata:
        return None, "Failed to retrieve video metadata from YouTube"

    info = _metadata_from_player(player) if player else {}
    title = (metadata or {}).get("title") or info.get("title") or f"video_{video_id}"
    duration = (metadata or {}).get("duration") or info.get("duration") or 0
    upload_date = (metadata or {}).get("upload_date") or info.get("upload_date") or ""
    view_count = (metadata or {}).get("view_count") or info.get("view_count") or 0
    like_count = (metadata or {}).get("like_count") or 0

    # The VISIONOS player response yields caption URLs that survive the Tor
    # egress; yt-dlp's are only a fallback when InnerTube is unavailable.
    track, track_type = select_caption_track(player) if player else (None, None)
    if not track and metadata:
        track, track_type = select_ytdlp_track(metadata)

    if not track:
        return None, "No English transcript track found on YouTube for this video"

    caption_url = track.get("baseUrl") or track.get("url") or ""
    if not caption_url:
        return None, "Caption track has no downloadable URL"

    # Ensure json3 format is requested
    if "fmt=" not in caption_url:
        caption_url += "&fmt=json3"
    elif "&fmt=" in caption_url and "fmt=json3" not in caption_url:
        caption_url = re.sub(r"&fmt=[^&]+", "&fmt=json3", caption_url)

    body, status = fetch_timedtext(
        caption_url, proxy, video_id,
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path, rotate=rotate,
    )
    if body is None:
        return None, f"HTTP {status} fetching transcript from timedtext"

    try:
        subs_json = json.loads(body)
    except Exception as e:
        return None, f"Failed to parse transcript JSON: {e}"

    events = subs_json.get("events", [])
    snippets = []
    full_text_parts = []

    for ev in events:
        start_ms = ev.get("tStartMs", 0)
        dur_ms = ev.get("dDurationMs", 0)
        segs = ev.get("segs", [])
        seg_text = "".join([s.get("utf8", "") for s in segs]).strip()
        if seg_text and seg_text != "\n":
            start_sec = start_ms / 1000.0
            dur_sec = dur_ms / 1000.0
            snippets.append({
                "start": round(start_sec, 2),
                "duration": round(dur_sec, 2),
                "text": seg_text
            })
            full_text_parts.append(seg_text)

    result = {
        "id": video_id,
        "title": title,
        "duration": duration,
        "upload_date": upload_date,
        "view_count": view_count,
        "like_count": like_count,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "track_type": track_type,
        "snippets_count": len(snippets),
        "snippets": snippets,
        "plain_text": " ".join(full_text_parts)
    }

    return result, None


def _has_transcript(folder: Path) -> bool:
    """True when a video folder already holds a usable transcript pair."""
    txt_file = folder / "transcript.txt"
    json_file = folder / "transcript.json"
    return txt_file.exists() and json_file.exists() and txt_file.stat().st_size > 50


def _find_existing_transcript(out_dir: Path, video_id: str):
    """Locates an already-downloaded folder for a video when its title is unknown."""
    for folder in out_dir.glob(f"*_{video_id}"):
        if _has_transcript(folder):
            return folder
    return None


def process_single_video(index: int, total: int, item: dict, out_dir: Path, proxy: str,
                         max_attempts: int = 3,
                         rotation_wait: float = TOR_NEWNYM_WAIT,
                         control_port: int = TOR_CONTROL_PORT,
                         cookie_path: str = TOR_COOKIE_PATH,
                         rotate: bool = True,
                         dry_run: bool = False):
    """Worker task: extracts, formats, and persists transcript for a single video."""
    video_id = item.get("id")
    category = item.get("_category", "video")
    inventory_title = item.get("title") or ""
    folder_name = None

    # Skip if already downloaded
    if inventory_title:
        folder_name = f"{index:03d}_{sanitize_filename(inventory_title)}_{video_id}"
        if _has_transcript(out_dir / folder_name):
            return {
                "status": "SKIPPED",
                "id": video_id,
                "title": inventory_title,
                "folder": folder_name,
                "category": category,
                "reason": "Already exists"
            }
    else:
        existing = _find_existing_transcript(out_dir, video_id)
        if existing:
            return {
                "status": "SKIPPED",
                "id": video_id,
                "title": existing.name,
                "folder": existing.name,
                "category": category,
                "reason": "Already exists"
            }

    data, err = fetch_video_transcript(
        video_id, proxy,
        max_attempts=max_attempts, rotation_wait=rotation_wait,
        control_port=control_port, cookie_path=cookie_path, rotate=rotate,
    )
    if err or not data:
        return {
            "status": "FAILED",
            "id": video_id,
            "title": inventory_title or f"video_{video_id}",
            "folder": folder_name or f"{index:03d}_{video_id}",
            "category": category,
            "error": err
        }

    title = inventory_title or data["title"] or f"video_{video_id}"
    folder_name = f"{index:03d}_{sanitize_filename(title)}_{video_id}"

    if dry_run:
        return {
            "status": "SUCCESS",
            "id": video_id,
            "title": title,
            "folder": folder_name,
            "category": category,
            "snippets_count": data["snippets_count"],
            "word_count": len(data["plain_text"].split()),
            "dry_run": True
        }

    target_dir = out_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    txt_file = target_dir / "transcript.txt"
    srt_file = target_dir / "transcript.srt"
    json_file = target_dir / "transcript.json"
    meta_file = target_dir / "metadata.json"

    # 1. Write transcript.txt (human-readable with timestamps)
    with open(txt_file, "w", encoding="utf-8") as f:
        f.write(f"# {title}\n")
        f.write(f"URL: {data['url']}\n")
        f.write(f"Category: {category}\n")
        f.write(f"Duration: {data['duration']}s\n")
        f.write(f"Published: {data['upload_date']}\n")
        f.write(f"Transcript Type: {data['track_type']}\n\n")
        f.write("=" * 60 + "\n\n")
        for snip in data["snippets"]:
            ts = format_timestamp_txt(snip["start"])
            f.write(f"{ts} {snip['text']}\n")

    # 2. Write transcript.srt (standard SubRip)
    with open(srt_file, "w", encoding="utf-8") as f:
        for idx, snip in enumerate(data["snippets"], 1):
            start_ts = format_timestamp_srt(snip["start"])
            end_ts = format_timestamp_srt(snip["start"] + snip["duration"])
            f.write(f"{idx}\n{start_ts} --> {end_ts}\n{snip['text']}\n\n")

    # 3. Write transcript.json
    with open(json_file, "w", encoding="utf-8") as f:
        json.dump(data["snippets"], f, indent=2, ensure_ascii=False)

    # 4. Write metadata.json
    meta = {
        "id": video_id,
        "title": title,
        "category": category,
        "duration": data["duration"],
        "upload_date": data["upload_date"],
        "view_count": data["view_count"],
        "like_count": data["like_count"],
        "url": data["url"],
        "track_type": data["track_type"],
        "snippets_count": data["snippets_count"],
        "word_count": len(data["plain_text"].split())
    }
    with open(meta_file, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)

    return {
        "status": "SUCCESS",
        "id": video_id,
        "title": title,
        "folder": folder_name,
        "category": category,
        "snippets_count": data["snippets_count"],
        "word_count": meta["word_count"]
    }


RECIPE_EPILOG = """\
network recipe (proven 2026-12-14):
  Datacenter IPs get HTTP 429 / "Sign in to confirm you're not a bot" from
  YouTube. This script routes every request through Privoxy 127.0.0.1:8118
  (forwarding to Tor SOCKS5 127.0.0.1:9050) with curl_cffi chrome124 TLS
  impersonation, reads the player response with the InnerTube VISIONOS client,
  and on a block sends SIGNAL NEWNYM to the Tor control port 127.0.0.1:9051
  (hex-encoded cookie at /run/tor/control.authcookie), waits, then retries a
  bounded number of times. Tor circuits last at most MaxCircuitDirtiness (900s
  by default), so identities are rotated per video or per retry rather than
  held for a whole channel crawl. A missing control port or cookie is a logged
  no-op, never a crash.
"""


def main():
    parser = argparse.ArgumentParser(
        description="Extract transcripts of all YouTube videos for $0.00 without Apify.",
        epilog=RECIPE_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("channel", nargs="?", default="https://www.youtube.com/@markbuildsbrands",
                        help="Channel URL to process (default: @markbuildsbrands)")
    parser.add_argument("--output-dir", default=str(BASE_DIR / "transcripts" / "markbuildsbrands"),
                        help="Output directory for transcript folders")
    parser.add_argument("--proxy", default=DEFAULT_PROXY,
                        help="Local unmetered Privoxy proxy (default: http://127.0.0.1:8118)")
    parser.add_argument("--workers", type=int, default=6,
                        help="Parallel worker threads (default: 6)")
    parser.add_argument("--include-streams", action="store_true", default=True,
                        help="Include live streams tab (default: True)")
    parser.add_argument("--include-shorts", action="store_true", default=False,
                        help="Include shorts tab (default: False)")
    parser.add_argument("--video", action="append", metavar="VIDEO_ID",
                        help="Process only this video id (repeatable); skips channel discovery")
    parser.add_argument("--limit", type=int, default=None,
                        help="Process at most N discovered items")
    parser.add_argument("--dry-run", action="store_true",
                        help="Fetch and report transcripts without writing any files")
    parser.add_argument("--max-attempts", type=int, default=3,
                        help="Attempts per fetch before giving up; blocked attempts rotate "
                             "the Tor identity (default: 3)")
    parser.add_argument("--rotation-wait", type=float, default=TOR_NEWNYM_WAIT,
                        help="Seconds to wait after SIGNAL NEWNYM (default: 5)")
    parser.add_argument("--tor-control-port", type=int, default=TOR_CONTROL_PORT,
                        help="Tor control port for SIGNAL NEWNYM (default: 9051)")
    parser.add_argument("--tor-cookie", default=TOR_COOKIE_PATH,
                        help="Tor control auth cookie path "
                             "(default: /run/tor/control.authcookie)")
    parser.add_argument("--no-rotation", action="store_true",
                        help="Disable Tor identity rotation (single-identity best effort)")
    args = parser.parse_args()

    out_path = Path(args.output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    rotation_enabled = not args.no_rotation

    print("==================================================================")
    print(" ZERO-COST YOUTUBE TRANSCRIPT EXTRACTION ENGINE")
    print("==================================================================")
    print(f"Target Channel: {args.channel}")
    print(f"Proxy Gateway:  {args.proxy} (Tor + Privoxy: $0.00)")
    print(f"Tor Rotation:   {'enabled' if rotation_enabled else 'disabled'} "
          f"(control 127.0.0.1:{args.tor_control_port}, cookie {args.tor_cookie})")
    print(f"Concurrency:    {args.workers} worker threads")
    print(f"Destination:    {out_path}")
    print("==================================================================\n")

    # Step 1: Discover all videos (or use the explicit --video list)
    if args.video:
        items = [{"id": video_id, "_category": "video"} for video_id in args.video]
        print(f"[*] Single-video mode: {len(items)} explicit video id(s)")
    else:
        items = get_channel_inventory(
            args.channel, args.proxy,
            include_streams=args.include_streams,
            include_shorts=args.include_shorts,
            max_attempts=args.max_attempts,
            rotation_wait=args.rotation_wait,
            control_port=args.tor_control_port,
            cookie_path=args.tor_cookie,
            rotate=rotation_enabled,
        )
    if args.limit is not None:
        items = items[:args.limit]

    total = len(items)
    print(f"\n[+] Total items discovered: {total}\n")

    if total == 0:
        print("[!] No videos discovered. Check channel URL or proxy status.")
        return

    # Step 2: Extract transcripts concurrently
    results = []
    success_count = 0
    skipped_count = 0
    failed_count = 0

    print("Starting transcript extraction...\n")
    start_time = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_to_item = {
            executor.submit(
                process_single_video, idx, total, item, out_path, args.proxy,
                max_attempts=args.max_attempts,
                rotation_wait=args.rotation_wait,
                control_port=args.tor_control_port,
                cookie_path=args.tor_cookie,
                rotate=rotation_enabled,
                dry_run=args.dry_run,
            ): (idx, item)
            for idx, item in enumerate(items, 1)
        }

        for future in as_completed(future_to_item):
            idx, item = future_to_item[future]
            try:
                res = future.result()
                results.append(res)
                st = res["status"]
                vid_id = res["id"]
                title = res["title"][:45]

                if st == "SUCCESS":
                    success_count += 1
                    snips = res["snippets_count"]
                    words = res["word_count"]
                    suffix = " (dry run)" if res.get("dry_run") else ""
                    print(f"[{success_count + skipped_count}/{total}] [SUCCESS]{suffix} "
                          f"({snips} segments, {words} words) {vid_id} | {title}")
                elif st == "SKIPPED":
                    skipped_count += 1
                    print(f"[{success_count + skipped_count}/{total}] [SKIPPED] {vid_id} | {title}")
                else:
                    failed_count += 1
                    err = res.get("error", "Unknown error")
                    print(f"[{success_count + skipped_count + failed_count}/{total}] [FAILED]  "
                          f"{vid_id} | {err} | {title}")
            except Exception as e:
                failed_count += 1
                print(f"[ERROR] Worker error on {item.get('id')}: {e}")

    elapsed = time.time() - start_time
    print("\n==================================================================")
    print(" EXTRACTION COMPLETED")
    print("==================================================================")
    print(f"Total Videos Processed: {total}")
    print(f"Successfully Extracted: {success_count}")
    print(f"Skipped (Already Done): {skipped_count}")
    print(f"Failed / No Captions:   {failed_count}")
    print(f"Time Elapsed:           {elapsed:.1f} seconds (avg {elapsed/total:.2f}s per video)")
    print(f"Total Bandwidth Cost:   $0.00 (Unmetered)")
    print(f"Saved into:             {out_path}")
    print("==================================================================")

    # Save summary report
    summary_file = out_path / "extraction_summary.json"
    with open(summary_file, "w", encoding="utf-8") as f:
        json.dump({
            "channel": args.channel,
            "total_videos": total,
            "success": success_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "elapsed_seconds": round(elapsed, 1),
            "results": results
        }, f, indent=2)
    print(f"\nSummary JSON saved to: {summary_file}")


if __name__ == "__main__":
    main()
