"""Unit tests for scripts/download_facebook_page_videos.py.

Everything here is hermetic: no network, no browser, no yt-dlp process.
"""

import asyncio
import json
import subprocess
from pathlib import Path

import playwright.async_api
import pytest

import download_facebook_page_videos as fb


# ---------------------------------------------------------------------------
# URL canonicalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://www.facebook.com/santebio237officiel/",
            "https://www.facebook.com/santebio237officiel",
        ),
        (
            "https://www.facebook.com/santebio237officiel?rdid=abc&share_url=x",
            "https://www.facebook.com/santebio237officiel",
        ),
        (
            "https://www.facebook.com/profile.php?id=100083419294949&sk=videos",
            "https://www.facebook.com/profile.php?id=100083419294949",
        ),
        (
            "https://m.facebook.com/somepage/",
            "https://m.facebook.com/somepage",
        ),
    ],
)
def test_canonicalize_page_url(raw, expected):
    assert fb.canonicalize_page_url(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://www.facebook.com/santebio237officiel/videos",
            "https://www.facebook.com/santebio237officiel",
        ),
        (
            "https://www.facebook.com/santebio237officiel/reels/",
            "https://www.facebook.com/santebio237officiel",
        ),
        (
            "https://www.facebook.com/santebio237officiel/videos/257585767070565/",
            "https://www.facebook.com/santebio237officiel",
        ),
        (
            "https://www.facebook.com/profile.php?id=42&sk=reels_tab",
            "https://www.facebook.com/profile.php?id=42",
        ),
    ],
)
def test_canonicalize_page_url_strips_tab_and_media_paths(raw, expected):
    assert fb.canonicalize_page_url(raw) == expected


def test_resolve_page_url_uses_curl_effective_url(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert cmd[0] == "curl"
        assert cmd[-1] == "https://www.facebook.com/share/1GGaUUuc87/"
        return subprocess.CompletedProcess(
            cmd, 0, stdout="https://www.facebook.com/santebio237officiel?rdid=1\n"
        )

    monkeypatch.setattr(fb.subprocess, "run", fake_run)
    assert fb.resolve_page_url("https://www.facebook.com/share/1GGaUUuc87/") == (
        "https://www.facebook.com/santebio237officiel"
    )


@pytest.mark.parametrize("auth_path", ["login", "login.php", "checkpoint"])
def test_resolve_page_url_recovers_page_from_login_redirect(monkeypatch, auth_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                f"https://www.facebook.com/{auth_path}/?next=https%3A%2F%2Fwww.facebook.com"
                "%2Fsantebio237officiel%3Frdid%3D1%26share_url%3Dx\n"
            ),
        )

    monkeypatch.setattr(fb.subprocess, "run", fake_run)
    assert fb.resolve_page_url("https://www.facebook.com/share/1GGaUUuc87/") == (
        "https://www.facebook.com/santebio237officiel"
    )


def test_resolve_page_url_recovers_page_from_relative_login_next(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="https://www.facebook.com/login/?next=%2Fsantebio237officiel\n"
        )

    monkeypatch.setattr(fb.subprocess, "run", fake_run)
    assert fb.resolve_page_url("https://www.facebook.com/share/x/") == (
        "https://www.facebook.com/santebio237officiel"
    )


def test_resolve_page_url_falls_back_to_input_on_error(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise OSError("curl missing")

    monkeypatch.setattr(fb.subprocess, "run", fake_run)
    assert fb.resolve_page_url("https://www.facebook.com/santebio237officiel/") == (
        "https://www.facebook.com/santebio237officiel"
    )


def test_page_tab_urls_standard_page():
    assert fb.page_tab_urls("https://www.facebook.com/example") == [
        "https://www.facebook.com/example/videos",
        "https://www.facebook.com/example/reels",
    ]


def test_page_tab_urls_profile_php():
    assert fb.page_tab_urls("https://www.facebook.com/profile.php?id=42") == [
        "https://www.facebook.com/profile.php?id=42&sk=videos",
        "https://www.facebook.com/profile.php?id=42&sk=reels_tab",
    ]


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("https://www.facebook.com/santebio237officiel", "santebio237officiel"),
        ("https://www.facebook.com/profile.php?id=42", "profile_42"),
        ("https://www.facebook.com/", "facebook-page"),
        ("https://www.facebook.com/some page!!/", "some_page"),
    ],
)
def test_slug_for_url(url, slug):
    assert fb.slug_for_url(url) == slug


# ---------------------------------------------------------------------------
# Media link extraction
# ---------------------------------------------------------------------------


def test_extract_reel():
    item = fb.extract_id_and_kind("https://www.facebook.com/reel/123456/?s=abc")
    assert item == fb.MediaItem("123456", "reel", "https://www.facebook.com/reel/123456/")


def test_extract_owner_video():
    item = fb.extract_id_and_kind(
        "https://www.facebook.com/100083419294949/videos/257585767070565/?locale=fr_FR"
    )
    assert item.kind == "video"
    assert item.id == "257585767070565"
    assert item.url == "https://www.facebook.com/100083419294949/videos/257585767070565/"


def test_extract_plain_video():
    item = fb.extract_id_and_kind("https://www.facebook.com/videos/987654321/")
    assert item == fb.MediaItem(
        "987654321", "video", "https://www.facebook.com/videos/987654321/"
    )


def test_extract_watch():
    item = fb.extract_id_and_kind("https://www.facebook.com/watch/?v=555&ref=page")
    assert item == fb.MediaItem(
        "555", "video", "https://www.facebook.com/watch/?v=555"
    )


def test_extract_video_php():
    item = fb.extract_id_and_kind("https://www.facebook.com/video.php?v=777")
    assert item == fb.MediaItem(
        "777", "video", "https://www.facebook.com/watch/?v=777"
    )


def test_extract_relative_href():
    item = fb.extract_id_and_kind("/reel/42/")
    assert item == fb.MediaItem("42", "reel", "https://www.facebook.com/reel/42/")


@pytest.mark.parametrize(
    "href",
    [
        "",
        "https://www.facebook.com/santebio237officiel",
        "https://www.facebook.com/santebio237officiel/photos/123",
        "https://www.facebook.com/watch",
        "https://example.com/reel/123",
        "https://www.facebook.com/reel/not-a-number/",
    ],
)
def test_extract_ignores_non_media(href):
    assert fb.extract_id_and_kind(href) is None


# ---------------------------------------------------------------------------
# Merge + sort
# ---------------------------------------------------------------------------


def test_merge_deduplicates_by_id():
    items = {}
    assert fb.merge_item(items, fb.MediaItem("1", "video", "https://x/videos/1/"))
    assert not fb.merge_item(items, fb.MediaItem("1", "video", "https://x/videos/1/"))
    assert len(items) == 1


def test_merge_prefers_reel_url():
    items = {}
    fb.merge_item(items, fb.MediaItem("1", "video", "https://x/videos/1/", "videos-tab"))
    assert fb.merge_item(items, fb.MediaItem("1", "reel", "https://x/reel/1/", "reels-tab"))
    assert items["1"].kind == "reel"
    assert items["1"].url == "https://x/reel/1/"
    # The original tab provenance is preserved.
    assert items["1"].source_tab == "videos-tab"


def test_merge_keeps_reel_when_video_arrives_later():
    items = {"1": fb.MediaItem("1", "reel", "https://x/reel/1/")}
    assert not fb.merge_item(items, fb.MediaItem("1", "video", "https://x/videos/1/"))
    assert items["1"].kind == "reel"


def test_sort_items_newest_first_with_non_numeric_last():
    items = [
        fb.MediaItem("12", "reel", "u12"),
        fb.MediaItem("abc", "video", "uabc"),
        fb.MediaItem("3", "reel", "u3"),
    ]
    assert [item.id for item in fb.sort_items(items)] == ["12", "3", "abc"]


# ---------------------------------------------------------------------------
# Listing outputs
# ---------------------------------------------------------------------------


def test_write_listing_outputs_urls_and_manifest(tmp_path):
    items = [
        fb.MediaItem("2", "reel", "https://x/reel/2/", "tab"),
        fb.MediaItem("1", "video", "https://x/videos/1/", "tab"),
    ]
    manifest = fb.write_listing(
        tmp_path, "https://share/", "https://page", items
    )

    assert (tmp_path / "urls.txt").read_text() == "https://x/reel/2/\nhttps://x/videos/1/\n"
    on_disk = json.loads((tmp_path / "manifest.json").read_text())
    assert on_disk == manifest
    assert manifest["source_url"] == "https://share/"
    assert manifest["canonical_url"] == "https://page"
    assert manifest["total_discovered"] == 2
    assert manifest["items"][0] == {
        "id": "2",
        "kind": "reel",
        "url": "https://x/reel/2/",
        "source_tab": "tab",
    }
    assert not list(tmp_path.glob("*.tmp"))


def test_write_listing_handles_empty_items(tmp_path):
    manifest = fb.write_listing(tmp_path, "src", "canonical", [])
    assert (tmp_path / "urls.txt").read_text() == ""
    assert manifest["items"] == []


# ---------------------------------------------------------------------------
# yt-dlp command + download result
# ---------------------------------------------------------------------------


def test_build_yt_dlp_command_writes_info_json_without_download_archive(tmp_path):
    item = fb.MediaItem("42", "reel", "https://x/reel/42/")
    cmd = fb.build_yt_dlp_command(item, tmp_path, cookies=tmp_path / "cookies.txt")
    assert cmd[0] == "yt-dlp"
    assert cmd[-1] == "https://x/reel/42/"
    assert "--download-archive" not in cmd
    assert "--write-info-json" in cmd
    assert cmd[cmd.index("-o") + 1] == str(tmp_path / "%(id)s.%(ext)s")
    assert cmd[cmd.index("--cookies") + 1] == str(tmp_path / "cookies.txt")


def test_build_yt_dlp_command_without_cookies(tmp_path):
    cmd = fb.build_yt_dlp_command(
        fb.MediaItem("42", "reel", "https://x/reel/42/"), tmp_path
    )
    assert "--cookies" not in cmd


def test_find_media_file_ignores_format_temp_and_info_files(tmp_path):
    (tmp_path / "42.f137.mp4").write_bytes(b"temp-format")
    (tmp_path / "42.info.json").write_text("{}")
    (tmp_path / "42.mp4.part").write_bytes(b"partial")
    assert fb.find_media_file(tmp_path, "42") is None

    (tmp_path / "42.mp4").write_bytes(b"done")
    assert fb.find_media_file(tmp_path, "42") == tmp_path / "42.mp4"


def test_find_media_file_accepts_other_container(tmp_path):
    (tmp_path / "42.webm").write_bytes(b"done")
    assert fb.find_media_file(tmp_path, "42") == tmp_path / "42.webm"


def _fake_yt_dlp_run(media_dir: Path, media_id: str, calls: list):
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        (media_dir / f"{media_id}.mp4").write_bytes(b"video-bytes")
        (media_dir / f"{media_id}.info.json").write_text(
            json.dumps({"title": "A title", "duration": 12.5, "view_count": 99})
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def test_download_item_success(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    calls = []
    monkeypatch.setattr(
        fb.subprocess, "run", _fake_yt_dlp_run(media_dir, "42", calls)
    )

    result = fb.download_item(
        fb.MediaItem("42", "reel", "https://x/reel/42/"),
        media_dir,
    )

    assert result["status"] == "ok"
    assert result["attempts"] == 1
    assert result["title"] == "A title"
    assert result["duration"] == 12.5
    assert result["view_count"] == 99
    assert result["size_bytes"] == len(b"video-bytes")
    assert result["file"].endswith("42.mp4")
    assert len(calls) == 1


def test_download_item_retries_then_succeeds(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    attempts = {"n": 0}

    def flaky_run(cmd, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient")
        return _fake_yt_dlp_run(media_dir, "42", [])(cmd, **kwargs)

    monkeypatch.setattr(fb.subprocess, "run", flaky_run)
    result = fb.download_item(
        fb.MediaItem("42", "reel", "https://x/reel/42/"),
        media_dir,
        retries=2,
    )

    assert result["status"] == "ok"
    assert result["attempts"] == 2


def test_download_item_reports_failure(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setattr(
        fb.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="ERROR: private video"
        ),
    )

    result = fb.download_item(
        fb.MediaItem("42", "reel", "https://x/reel/42/"),
        media_dir,
        retries=1,
    )

    assert result["status"] == "failed"
    assert result["file"] is None
    assert "private video" in result["error"]


def test_download_item_success_when_file_exists_despite_nonzero_exit(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()

    def run_but_file(cmd, **kwargs):
        (media_dir / "42.mp4").write_bytes(b"x")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="postprocessing warning")

    monkeypatch.setattr(fb.subprocess, "run", run_but_file)
    result = fb.download_item(
        fb.MediaItem("42", "reel", "https://x/reel/42/"),
        media_dir,
        retries=1,
    )
    assert result["status"] == "ok"


def test_download_item_handles_missing_binary(tmp_path, monkeypatch):
    def raise_oserror(cmd, **kwargs):
        raise OSError("no such file")

    monkeypatch.setattr(fb.subprocess, "run", raise_oserror)
    result = fb.download_item(
        fb.MediaItem("42", "reel", "https://x/reel/42/"),
        tmp_path / "media",
        retries=1,
    )
    assert result["status"] == "failed"
    assert "no such file" in result["error"]


def test_load_manifest_items_round_trips(tmp_path):
    items = [
        fb.MediaItem("2", "reel", "https://x/reel/2/", "tab"),
        fb.MediaItem("1", "video", "https://x/videos/1/"),
    ]
    fb.write_listing(tmp_path, "src", "canonical", items)
    loaded = fb.load_manifest_items(tmp_path / "manifest.json")
    assert loaded == fb.sort_items(items)


def test_load_manifest_items_tolerates_missing_optional_fields(tmp_path):
    payload = {"items": [{"id": 7, "url": "https://x/reel/7/"}]}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    assert fb.load_manifest_items(path) == [
        fb.MediaItem("7", "video", "https://x/reel/7/")
    ]


def test_load_manifest_items_returns_nothing_for_missing_or_corrupt_input(tmp_path):
    assert fb.load_manifest_items(tmp_path / "absent.json") == []
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json")
    assert fb.load_manifest_items(corrupt) == []
    assert fb.load_manifest_items(tmp_path) == []


def test_load_manifest_items_skips_rows_without_an_id_or_url(tmp_path):
    payload = {
        "items": [
            {"id": 2, "url": "https://x/reel/2/", "kind": "reel"},
            {"url": "https://x/reel/3/"},
            {"id": 4},
            "not-a-row",
        ]
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    assert fb.load_manifest_items(path) == [
        fb.MediaItem("2", "reel", "https://x/reel/2/")
    ]


def test_load_manifest_items_skips_rows_with_unusable_field_types(tmp_path):
    payload = {
        "items": [
            {"id": 2, "url": "https://x/reel/2/"},
            {"id": 3, "url": 98765},
            {"id": 4, "url": "--exec=touch /tmp/pwned"},
            {"id": 5, "url": "/reel/5/"},
            {"id": 6, "url": "https://x/reel/6/", "kind": 7},
            {"id": 8, "url": "https://x/reel/8/", "source_tab": ["videos"]},
        ]
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    assert fb.load_manifest_items(path) == [
        fb.MediaItem("2", "video", "https://x/reel/2/")
    ]


# ---------------------------------------------------------------------------
# main() integration (discovery mocked, download skipped)
# ---------------------------------------------------------------------------


def _ok_row(item, media_dir):
    return {
        **fb.asdict(item),
        "status": "ok",
        "file": str(media_dir / f"{item.id}.mp4"),
        "size_bytes": 4,
        "title": "",
        "duration": None,
        "view_count": None,
        "attempts": 1,
        "error": "",
    }


def test_main_list_only(tmp_path, monkeypatch):
    async def fake_discover(canonical_url, **kwargs):
        assert canonical_url == "https://www.facebook.com/santebio237officiel"
        assert kwargs["max_scrolls"] == 3
        return [
            fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/"),
            fb.MediaItem("1", "video", "https://www.facebook.com/videos/1/"),
        ], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/santebio237officiel")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)

    code = fb.main([str(tmp_path / "share"), "--out-dir", str(tmp_path / "out"), "--max-scrolls", "3", "--list-only"])

    assert code == 0
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["total_discovered"] == 2
    assert (tmp_path / "out" / "urls.txt").read_text().splitlines() == [
        "https://www.facebook.com/reel/2/",
        "https://www.facebook.com/videos/1/",
    ]


def test_main_from_manifest_skips_discovery(tmp_path, monkeypatch):
    source = tmp_path / "source-manifest.json"
    fb.write_listing(
        tmp_path,
        "src",
        "https://www.facebook.com/example",
        [fb.MediaItem("5", "reel", "https://www.facebook.com/reel/5/")],
    )
    source = tmp_path / "manifest.json"

    async def boom(*args, **kwargs):
        raise AssertionError("discovery must not run with --from-manifest")

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", boom)

    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(tmp_path / "out"),
            "--from-manifest",
            str(source),
            "--list-only",
        ]
    )

    assert code == 0
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["total_discovered"] == 1
    assert manifest["items"][0]["id"] == "5"


def test_main_downloads_and_records_results(tmp_path, monkeypatch):
    async def fake_discover(canonical_url, **kwargs):
        return [fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/")], []

    def fake_download(item, media_dir, **kwargs):
        (media_dir / f"{item.id}.mp4").write_bytes(b"ten bytes!")
        (media_dir / f"{item.id}.info.json").write_text(
            json.dumps({"title": "t", "duration": 1, "view_count": 2})
        )
        return _ok_row(item, media_dir)

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(tmp_path / "out")])

    assert code == 0
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["ok_count"] == 1
    assert manifest["failed_count"] == 0
    assert manifest["results"][0]["id"] == "2"


def test_main_returns_failure_when_a_download_fails(tmp_path, monkeypatch):
    async def fake_discover(canonical_url, **kwargs):
        return [fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/")], []

    def fake_download(item, media_dir, **kwargs):
        return {
            **fb.asdict(item),
            "status": "failed",
            "file": None,
            "size_bytes": 0,
            "title": "",
            "duration": None,
            "view_count": None,
            "attempts": 1,
            "error": "boom",
        }

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(tmp_path / "out")])

    assert code == 1
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["failed_count"] == 1


def test_main_forwards_timeout_to_download_item(tmp_path, monkeypatch):
    async def fake_discover(canonical_url, **kwargs):
        return [fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/")], []

    seen = {}

    def fake_download(item, media_dir, **kwargs):
        seen.update(kwargs)
        (media_dir / f"{item.id}.mp4").write_bytes(b"done")
        return _ok_row(item, media_dir)

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(tmp_path / "out"),
            "--timeout",
            "60",
        ]
    )

    assert code == 0
    assert seen["timeout"] == 60


def test_main_fails_without_listing_when_discovery_finds_nothing(tmp_path, monkeypatch):
    async def empty_discover(canonical_url, **kwargs):
        return [], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/watch")
    monkeypatch.setattr(fb, "discover_page_items", empty_discover)

    out = tmp_path / "out"
    code = fb.main(["https://www.facebook.com/watch?v=123", "--out-dir", str(out)])

    assert code != 0
    assert not (out / "manifest.json").exists()
    assert not (out / "urls.txt").exists()


def test_main_rejects_an_unloadable_from_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")

    async def boom(*args, **kwargs):
        raise AssertionError("discovery must not run with --from-manifest")

    monkeypatch.setattr(fb, "discover_page_items", boom)

    out = tmp_path / "out"
    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(out),
            "--from-manifest",
            str(tmp_path / "missing.json"),
        ]
    )

    assert code == 2
    assert not (out / "manifest.json").exists()
    assert not (out / "urls.txt").exists()


def test_main_rejects_a_manifest_whose_rows_have_unusable_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")

    async def boom(*args, **kwargs):
        raise AssertionError("discovery must not run with --from-manifest")

    monkeypatch.setattr(fb, "discover_page_items", boom)
    monkeypatch.setattr(
        fb, "download_item", lambda *args, **kwargs: pytest.fail("nothing to download")
    )

    source = tmp_path / "manifest.json"
    source.write_text(json.dumps({"items": [{"id": 12, "url": 98765}]}))
    out = tmp_path / "out"
    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(out),
            "--from-manifest",
            str(source),
        ]
    )

    assert code == 2
    assert not (out / "manifest.json").exists()
    assert not (out / "urls.txt").exists()


def test_main_resume_preserves_prior_results_and_skips_downloaded(tmp_path, monkeypatch):
    out = tmp_path / "out"
    items = [
        fb.MediaItem("3", "reel", "https://www.facebook.com/reel/3/"),
        fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/"),
    ]
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", items)
    manifest["results"] = [_ok_row(item, out) for item in items]
    manifest["ok_count"] = 2
    manifest["failed_count"] = 0
    (out / "manifest.json").write_text(json.dumps(manifest))
    for item in items:
        (out / f"{item.id}.mp4").write_bytes(b"done")

    async def boom(*args, **kwargs):
        raise AssertionError("discovery must not run with --from-manifest")

    def never_download(*args, **kwargs):
        raise AssertionError("already-downloaded items must not be re-targeted")

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", boom)
    monkeypatch.setattr(fb, "download_item", never_download)

    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(out),
            "--from-manifest",
            str(out / "manifest.json"),
        ]
    )

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert sorted(row["id"] for row in on_disk["results"]) == ["2", "3"]
    assert on_disk["ok_count"] == 2
    assert on_disk["failed_count"] == 0


def test_main_resume_limit_targets_undownloaded_items(tmp_path, monkeypatch):
    out = tmp_path / "out"
    items = [
        fb.MediaItem("3", "reel", "https://www.facebook.com/reel/3/"),
        fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/"),
        fb.MediaItem("1", "reel", "https://www.facebook.com/reel/1/"),
    ]
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", items)
    manifest["results"] = [_ok_row(items[0], out)]
    manifest["ok_count"] = 1
    manifest["failed_count"] = 0
    (out / "manifest.json").write_text(json.dumps(manifest))
    (out / "3.mp4").write_bytes(b"done")

    downloaded = []

    def fake_download(item, media_dir, **kwargs):
        downloaded.append(item.id)
        (media_dir / f"{item.id}.mp4").write_bytes(b"new")
        return _ok_row(item, media_dir)

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(out),
            "--from-manifest",
            str(out / "manifest.json"),
            "--limit",
            "1",
        ]
    )

    assert downloaded == ["2"]
    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert sorted(row["id"] for row in on_disk["results"]) == ["2", "3"]
    assert on_disk["ok_count"] == 2


def test_reconcile_results_requires_a_media_file_for_ok_rows(tmp_path):
    item = fb.MediaItem("1", "reel", "https://www.facebook.com/reel/1/")
    claimed = _ok_row(item, tmp_path)

    assert fb.reconcile_results([item], {}, [claimed], tmp_path) == []

    (tmp_path / "1.mp4").write_bytes(b"abc")
    (tmp_path / "1.info.json").write_text(json.dumps({"title": "T"}))
    [row] = fb.reconcile_results([item], {}, [claimed], tmp_path)
    assert row["status"] == "ok"
    assert row["title"] == "T"
    assert row["size_bytes"] == 3


def test_main_records_downloads_left_by_an_interrupted_run(tmp_path, monkeypatch):
    out = tmp_path / "out"
    items = [
        fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/"),
        fb.MediaItem("1", "video", "https://www.facebook.com/videos/1/"),
    ]
    fb.write_listing(out, "src", "https://www.facebook.com/example", items)
    for item in items:
        (out / f"{item.id}.mp4").write_bytes(b"done")

    def never_download(*args, **kwargs):
        raise AssertionError("items whose media file exists must not be re-targeted")

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "download_item", never_download)

    code = fb.main(
        [
            "https://www.facebook.com/share/x",
            "--out-dir",
            str(out),
            "--from-manifest",
            str(out / "manifest.json"),
        ]
    )

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert sorted(row["id"] for row in on_disk["results"]) == ["1", "2"]
    assert on_disk["ok_count"] == 2
    assert on_disk["failed_count"] == 0


def test_main_drops_results_for_videos_removed_from_the_page(tmp_path, monkeypatch):
    out = tmp_path / "out"
    prior_items = [
        fb.MediaItem("3", "reel", "https://www.facebook.com/reel/3/"),
        fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/"),
        fb.MediaItem("1", "reel", "https://www.facebook.com/reel/1/"),
    ]
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", prior_items)
    manifest["results"] = [_ok_row(item, out) for item in prior_items]
    manifest["ok_count"] = 3
    manifest["failed_count"] = 0
    (out / "manifest.json").write_text(json.dumps(manifest))
    for item in prior_items:
        (out / f"{item.id}.mp4").write_bytes(b"done")

    remaining = [prior_items[1], prior_items[2]]

    async def fake_discover(canonical_url, **kwargs):
        return remaining, []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(
        fb, "download_item", lambda *args, **kwargs: pytest.fail("nothing to download")
    )

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert on_disk["total_discovered"] == 2
    assert sorted(row["id"] for row in on_disk["results"]) == ["1", "2"]
    assert on_disk["ok_count"] == 2
    assert on_disk["failed_count"] == 0


def test_main_clears_a_stale_failure_when_the_file_exists(tmp_path, monkeypatch):
    out = tmp_path / "out"
    item = fb.MediaItem("7", "reel", "https://www.facebook.com/reel/7/")
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", [item])
    manifest["results"] = [
        {
            **fb.asdict(item),
            "status": "failed",
            "file": None,
            "size_bytes": 0,
            "title": "",
            "duration": None,
            "view_count": None,
            "attempts": 2,
            "error": "timed out",
        }
    ]
    manifest["ok_count"] = 0
    manifest["failed_count"] = 1
    (out / "manifest.json").write_text(json.dumps(manifest))
    (out / "7.mp4").write_bytes(b"done")

    async def fake_discover(canonical_url, **kwargs):
        return [item], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert on_disk["ok_count"] == 1
    assert on_disk["failed_count"] == 0
    assert on_disk["results"][0]["status"] == "ok"
    assert on_disk["results"][0]["attempts"] == 2


def _recorded_manifest(out, item, downloaded_at):
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", [item])
    manifest["results"] = [_ok_row(item, out)]
    manifest["ok_count"] = 1
    manifest["failed_count"] = 0
    manifest["downloaded_at"] = downloaded_at
    (out / "manifest.json").write_text(json.dumps(manifest))
    (out / f"{item.id}.mp4").write_bytes(b"done")
    return manifest


def test_main_list_only_keeps_the_recorded_download_time(tmp_path, monkeypatch):
    out = tmp_path / "out"
    item = fb.MediaItem("9", "reel", "https://www.facebook.com/reel/9/")
    _recorded_manifest(out, item, "2026-01-01T00:00:00+00:00")

    async def fake_discover(canonical_url, **kwargs):
        return [item], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out), "--list-only"])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert on_disk["downloaded_at"] == "2026-01-01T00:00:00+00:00"
    assert on_disk["ok_count"] == 1


def test_main_keeps_the_download_time_when_nothing_is_left_to_download(
    tmp_path, monkeypatch
):
    out = tmp_path / "out"
    item = fb.MediaItem("9", "reel", "https://www.facebook.com/reel/9/")
    _recorded_manifest(out, item, "2026-01-01T00:00:00+00:00")

    async def fake_discover(canonical_url, **kwargs):
        return [item], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(
        fb, "download_item", lambda *args, **kwargs: pytest.fail("nothing to download")
    )

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert on_disk["downloaded_at"] == "2026-01-01T00:00:00+00:00"
    assert on_disk["ok_count"] == 1


@pytest.mark.parametrize(
    "prior_results",
    [["oops"], {"9": {"id": "9"}}, "nope", 7],
    ids=["string-entry", "object-container", "string-container", "number-container"],
)
def test_main_ignores_malformed_prior_results(tmp_path, monkeypatch, prior_results):
    out = tmp_path / "out"
    item = fb.MediaItem("9", "reel", "https://www.facebook.com/reel/9/")
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", [item])
    manifest["results"] = prior_results
    (out / "manifest.json").write_text(json.dumps(manifest))
    (out / "9.mp4").write_bytes(b"done")

    async def fake_discover(canonical_url, **kwargs):
        return [item], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(
        fb, "download_item", lambda *args, **kwargs: pytest.fail("nothing to download")
    )

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert [row["id"] for row in on_disk["results"]] == ["9"]
    assert on_disk["results"][0]["status"] == "ok"
    assert on_disk["ok_count"] == 1


def test_main_coerces_a_non_numeric_prior_attempt_count(tmp_path, monkeypatch):
    out = tmp_path / "out"
    item = fb.MediaItem("9", "reel", "https://www.facebook.com/reel/9/")
    manifest = fb.write_listing(out, "src", "https://www.facebook.com/example", [item])
    manifest["results"] = [
        {
            **fb.asdict(item),
            "status": "failed",
            "file": None,
            "size_bytes": 0,
            "attempts": "many",
            "error": "timed out",
        }
    ]
    (out / "manifest.json").write_text(json.dumps(manifest))
    (out / "9.mp4").write_bytes(b"done")

    async def fake_discover(canonical_url, **kwargs):
        return [item], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    [row] = on_disk["results"]
    assert row["status"] == "ok"
    assert row["attempts"] == 0


class _FakePage:
    def __init__(self, href_batches, fail_on_eval_call=None, fail_on_goto=False):
        self.href_batches = list(href_batches)
        self.fail_on_eval_call = fail_on_eval_call
        self.fail_on_goto = fail_on_goto
        self.eval_calls = 0
        self.closed = False

    async def route(self, pattern, handler):
        self.route_pattern = pattern

    async def goto(self, url, **kwargs):
        self.goto_url = url
        if self.fail_on_goto:
            raise RuntimeError("net::ERR_TIMED_OUT")

    async def wait_for_timeout(self, milliseconds):
        return None

    async def eval_on_selector_all(self, selector, script):
        self.eval_calls += 1
        if self.fail_on_eval_call == self.eval_calls:
            raise RuntimeError("Execution context was destroyed")
        return self.href_batches.pop(0) if self.href_batches else []

    async def evaluate(self, script):
        return None

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


class _SequenceContext:
    def __init__(self, pages):
        self.pages = list(pages)

    async def new_page(self):
        return self.pages.pop(0)


class _FakeBrowser:
    def __init__(self, context):
        self.context = context
        self.closed = False

    async def new_context(self, **kwargs):
        return self.context

    async def close(self):
        self.closed = True


class _FakeChromium:
    def __init__(self, browser):
        self.browser = browser

    async def launch(self, **kwargs):
        return self.browser


class _FakePlaywright:
    def __init__(self, browser):
        self.chromium = _FakeChromium(browser)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


def _install_fake_playwright(monkeypatch, pages):
    browser = _FakeBrowser(_SequenceContext(pages))
    monkeypatch.setattr(
        playwright.async_api, "async_playwright", lambda: _FakePlaywright(browser)
    )
    return browser


def test_discover_page_items_flags_a_zero_item_tab_only_with_prior_evidence(
    monkeypatch,
):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    canonical = "https://www.facebook.com/example"

    def discover(prior_tabs):
        _install_fake_playwright(
            monkeypatch,
            [
                _FakePage([["https://www.facebook.com/reel/1/"]]),
                _FakePage([]),
            ],
        )
        return asyncio.run(
            fb.discover_page_items(canonical, prior_source_tabs=prior_tabs)
        )

    items, failed_tabs = discover(frozenset())
    assert [item.id for item in items] == ["1"]
    assert failed_tabs == []

    items, failed_tabs = discover({f"{canonical}/reels"})
    assert [item.id for item in items] == ["1"]
    assert failed_tabs == [f"{canonical}/reels"]


def test_scrape_tab_keeps_collected_items_when_page_errors(monkeypatch):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    page = _FakePage(
        [["https://www.facebook.com/reel/42/"]], fail_on_eval_call=2
    )

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/videos",
            max_scrolls=5,
            stagnant_limit=1,
        )
    )

    assert list(found) == ["42"]
    assert failed
    assert page.closed


def test_scrape_tab_reports_failure_when_navigation_fails(monkeypatch):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    page = _FakePage([], fail_on_goto=True)

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/videos",
            max_scrolls=5,
            stagnant_limit=1,
        )
    )

    assert found == {}
    assert failed
    assert page.closed


def test_scrape_tab_reports_success_after_a_clean_scroll(monkeypatch):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    page = _FakePage([["https://www.facebook.com/reel/42/"]])

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/videos",
            max_scrolls=5,
            stagnant_limit=1,
        )
    )

    assert list(found) == ["42"]
    assert not failed


def test_scrape_tab_treats_a_zero_item_tab_as_failed_when_prior_items_exist(
    monkeypatch,
):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    page = _FakePage([])

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/reels",
            max_scrolls=5,
            stagnant_limit=1,
            prior_has_items=True,
        )
    )

    assert found == {}
    assert failed


def test_scrape_tab_accepts_a_zero_item_tab_without_prior_items(monkeypatch):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    page = _FakePage([])

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/reels",
            max_scrolls=5,
            stagnant_limit=1,
        )
    )

    assert found == {}
    assert not failed


def test_scrape_tab_warns_when_the_scroll_cap_is_exhausted(monkeypatch):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    messages = []
    monkeypatch.setattr(fb, "log", messages.append)
    page = _FakePage(
        [["https://www.facebook.com/reel/1/"], ["https://www.facebook.com/reel/2/"]]
    )

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/reels",
            max_scrolls=2,
            stagnant_limit=5,
        )
    )

    assert list(found) == ["1", "2"]
    assert not failed
    assert any("max_scrolls=2" in message for message in messages)


def test_scrape_tab_does_not_warn_when_the_feed_goes_stagnant(monkeypatch):
    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    messages = []
    monkeypatch.setattr(fb, "log", messages.append)
    page = _FakePage([["https://www.facebook.com/reel/1/"]])

    found, failed = asyncio.run(
        fb.scrape_tab(
            _FakeContext(page),
            "https://www.facebook.com/example/reels",
            max_scrolls=10,
            stagnant_limit=1,
        )
    )

    assert list(found) == ["1"]
    assert not failed
    assert not any("max_scrolls=" in message for message in messages)


def test_main_keeps_the_prior_manifest_when_a_tab_fails(tmp_path, monkeypatch):
    out = tmp_path / "out"
    prior_items = [
        fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/"),
        fb.MediaItem("1", "reel", "https://www.facebook.com/reel/1/"),
    ]
    prior = fb.write_listing(out, "src", "https://www.facebook.com/example", prior_items)
    prior["results"] = [_ok_row(item, out) for item in prior_items]
    prior["ok_count"] = 2
    prior["failed_count"] = 0
    (out / "manifest.json").write_text(json.dumps(prior, indent=2))
    (out / "urls.txt").write_text("prior urls\n")
    for item in prior_items:
        (out / f"{item.id}.mp4").write_bytes(b"done")
    manifest_before = (out / "manifest.json").read_text()
    urls_before = (out / "urls.txt").read_text()

    new_item = fb.MediaItem("3", "reel", "https://www.facebook.com/reel/3/")
    failed_tab = "https://www.facebook.com/example/videos"

    async def partial_discover(canonical_url, **kwargs):
        return [new_item], [failed_tab]

    downloaded = []

    def fake_download(item, media_dir, **kwargs):
        downloaded.append(item.id)
        (media_dir / f"{item.id}.mp4").write_bytes(b"new")
        return _ok_row(item, media_dir)

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", partial_discover)
    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code != 0
    assert downloaded == ["3"]
    assert (out / "manifest.json").read_text() == manifest_before
    assert (out / "urls.txt").read_text() == urls_before
    assert (out / "3.mp4").is_file()


def test_main_does_not_write_a_listing_for_a_partial_list_only_run(tmp_path, monkeypatch):
    out = tmp_path / "out"

    async def partial_discover(canonical_url, **kwargs):
        return [fb.MediaItem("3", "reel", "https://www.facebook.com/reel/3/")], [
            "https://www.facebook.com/example/reels"
        ]

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", partial_discover)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out), "--list-only"])

    assert code != 0
    assert not (out / "manifest.json").exists()
    assert not (out / "urls.txt").exists()


def test_main_keeps_the_prior_manifest_when_a_tab_yields_no_items(tmp_path, monkeypatch):
    out = tmp_path / "out"
    canonical = "https://www.facebook.com/example"
    videos_tab = f"{canonical}/videos"
    reels_tab = f"{canonical}/reels"
    prior_items = [
        fb.MediaItem("2", "reel", "https://www.facebook.com/reel/2/", reels_tab),
        fb.MediaItem("1", "video", "https://www.facebook.com/videos/1/", videos_tab),
    ]
    prior = fb.write_listing(out, "src", canonical, prior_items)
    prior["results"] = [_ok_row(item, out) for item in prior_items]
    prior["ok_count"] = 2
    prior["failed_count"] = 0
    (out / "manifest.json").write_text(json.dumps(prior, indent=2))
    (out / "urls.txt").write_text("prior urls\n")
    (out / "1.mp4").write_bytes(b"done")
    manifest_before = (out / "manifest.json").read_text()
    urls_before = (out / "urls.txt").read_text()

    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    _install_fake_playwright(
        monkeypatch,
        [
            _FakePage([["https://www.facebook.com/videos/1/"]]),
            _FakePage([]),
        ],
    )
    monkeypatch.setattr(fb, "resolve_page_url", lambda url: canonical)
    monkeypatch.setattr(
        fb, "download_item", lambda *args, **kwargs: pytest.fail("nothing to download")
    )

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 1
    assert (out / "manifest.json").read_text() == manifest_before
    assert (out / "urls.txt").read_text() == urls_before


def test_main_accepts_a_zero_item_tab_without_prior_items(tmp_path, monkeypatch):
    out = tmp_path / "out"
    canonical = "https://www.facebook.com/example"

    async def no_modals(page):
        return None

    monkeypatch.setattr(fb, "dismiss_modals", no_modals)
    _install_fake_playwright(
        monkeypatch,
        [
            _FakePage([["https://www.facebook.com/videos/1/"]]),
            _FakePage([]),
        ],
    )
    monkeypatch.setattr(fb, "resolve_page_url", lambda url: canonical)

    def fake_download(item, media_dir, **kwargs):
        (media_dir / f"{item.id}.mp4").write_bytes(b"new")
        return _ok_row(item, media_dir)

    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    assert on_disk["total_discovered"] == 1
    assert on_disk["ok_count"] == 1


def test_main_reports_a_partial_run_in_the_completion_summary(tmp_path, monkeypatch):
    out = tmp_path / "out"
    failed_tab = "https://www.facebook.com/example/reels"

    async def partial_discover(canonical_url, **kwargs):
        return [fb.MediaItem("3", "reel", "https://www.facebook.com/reel/3/")], [failed_tab]

    def fake_download(item, media_dir, **kwargs):
        (media_dir / f"{item.id}.mp4").write_bytes(b"new")
        return _ok_row(item, media_dir)

    messages = []
    monkeypatch.setattr(fb, "log", messages.append)
    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", partial_discover)
    monkeypatch.setattr(fb, "download_item", fake_download)

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 1
    assert not any(message.startswith("[done] Collection:") for message in messages)
    done = [message for message in messages if message.startswith("[done]")]
    assert len(done) == 1
    assert "Partial run" in done[0]
    assert "left untouched" in done[0]
    assert failed_tab in done[0]


def test_read_info_json_ignores_non_object_payloads(tmp_path):
    (tmp_path / "9.info.json").write_text("[1, 2, 3]")
    (tmp_path / "8.info.json").write_text('"oops"')
    (tmp_path / "7.info.json").write_bytes(b'{"title": "\xff"}')

    assert fb.read_info_json(tmp_path, "9") == {}
    assert fb.read_info_json(tmp_path, "8") == {}
    assert fb.read_info_json(tmp_path, "7") == {}


def test_completed_result_ignores_mistyped_info_fields(tmp_path):
    media_file = tmp_path / "9.mp4"
    media_file.write_bytes(b"done")
    (tmp_path / "9.info.json").write_text(
        json.dumps({"title": ["x"], "duration": "long", "view_count": "many"})
    )

    row = fb.completed_result(fb.MediaItem("9", "reel", "https://x/reel/9/"), media_file)

    assert row["status"] == "ok"
    assert row["title"] == ""
    assert row["duration"] is None
    assert row["view_count"] is None


def test_read_manifest_ignores_undecodable_bytes(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_bytes(b'{"items": [\xff\xfe\x00 nonsense')

    assert fb.read_manifest(path) == {}
    assert fb.load_manifest_items(path) == []


def test_main_tolerates_a_non_object_info_json_left_on_disk(tmp_path, monkeypatch):
    out = tmp_path / "out"
    item = fb.MediaItem("9", "reel", "https://www.facebook.com/reel/9/")
    fb.write_listing(out, "src", "https://www.facebook.com/example", [item])
    (out / "9.mp4").write_bytes(b"done")
    (out / "9.info.json").write_text("[1, 2, 3]")

    async def fake_discover(canonical_url, **kwargs):
        return [item], []

    monkeypatch.setattr(fb, "resolve_page_url", lambda url: "https://www.facebook.com/example")
    monkeypatch.setattr(fb, "discover_page_items", fake_discover)
    monkeypatch.setattr(
        fb, "download_item", lambda *args, **kwargs: pytest.fail("nothing to download")
    )

    code = fb.main(["https://www.facebook.com/share/x", "--out-dir", str(out)])

    assert code == 0
    on_disk = json.loads((out / "manifest.json").read_text())
    [row] = on_disk["results"]
    assert row["status"] == "ok"
    assert row["title"] == ""

