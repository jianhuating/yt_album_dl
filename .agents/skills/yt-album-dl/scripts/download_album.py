#!/usr/bin/env python3
"""Download a YouTube / YouTube Music album playlist into a clean tagged folder.

Defaults:
- Output directory: ./downloads/<Artist> - <Album> (<Year>)/
- Track filenames:  <01> - <Title>.mp3
- Audio encoding:   MP3 320 kbps CBR with ID3v2.3 tags
- Album artwork:    Square baseline JPEG saved as folder.jpg and embedded in every track
- Companion files:  None (tracks + folder.jpg only)
- Auth:             Unauthenticated by default (optional --cookies-from-browser / --cookies)

Uses only Python 3 standard library plus yt-dlp, ffmpeg, and ffprobe on PATH.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from verify_album import verify_album  # noqa: E402

UNAVAILABLE_TITLES = {
    "[private video]",
    "[deleted video]",
    "[unavailable video]",
    "private video",
    "deleted video",
}

NOISE_PAREN_PATTERN = re.compile(
    r"\s*[\(\[]"
    r"(?:"
    r"official\s+(?:music\s+|lyric\s+|lyrics\s+|audio\s+|video\s+|visualizer\s*|visualiser\s*|hd\s+video\s*)*"
    r"|official\s+(?:audio|video|music\s+video|lyric\s+video|visualizer|visualiser|mv|m/v)"
    r"|music\s+video"
    r"|lyric\s+video"
    r"|lyrics?"
    r"|audio\s+only"
    r"|audio"
    r"|visualizer|visualiser"
    r"|hd|hq|4k|8k|1080p|720p"
    r"|full\s+song"
    r")"
    r"[\)\]]",
    flags=re.IGNORECASE,
)

ALBUM_PREFIX_PATTERN = re.compile(
    r"^(?:album|ep|single)\s*[-–—:]\s*", flags=re.IGNORECASE
)
ALBUM_SUFFIX_PATTERN = re.compile(
    r"\s*(?:[\(\[]\s*full\s+album\s*[\)\]]|[-–—]\s*full\s+album|\bfull\s+album)$",
    flags=re.IGNORECASE,
)
YEAR_IN_PARENS_PATTERN = re.compile(r"\s*[\(\[](\d{4})[\)\]]\s*$")


def log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(msg, file=sys.stderr, flush=True)


def check_dependencies() -> None:
    missing = [bin_name for bin_name in ("yt-dlp", "ffmpeg", "ffprobe") if not shutil.which(bin_name)]
    if missing:
        raise RuntimeError(
            f"Missing required tools on PATH: {', '.join(missing)}. "
            "Install them (e.g., `brew install yt-dlp ffmpeg`)."
        )


def normalize_playlist_url(raw_url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlparse(raw_url.strip())
    if not parsed.scheme:
        raise ValueError(f"Invalid URL (missing scheme): {raw_url}")
    qs = urllib.parse.parse_qs(parsed.query)
    list_ids = qs.get("list")
    if not list_ids or not list_ids[0].strip():
        raise ValueError(
            f"URL does not contain a playlist 'list=' parameter: {raw_url}\n"
            "Pass a YouTube or YouTube Music playlist URL such as "
            "https://www.youtube.com/playlist?list=OLAK5uy_..."
        )
    list_id = list_ids[0].strip()
    return f"https://www.youtube.com/playlist?list={list_id}", list_id


def build_yt_dlp_base_cmd(
    *,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
    use_system_certs: bool = True,
) -> list[str]:
    cmd = [
        "yt-dlp",
        "--ignore-config",
        "--no-update",
        "--retries",
        "5",
        "--fragment-retries",
        "5",
        "--socket-timeout",
        "30",
    ]
    if use_system_certs:
        cmd.extend(["--compat-options", "no-certifi"])
    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])
    if cookies:
        cmd.extend(["--cookies", cookies])
    return cmd


def run_yt_dlp(
    extra_args: list[str],
    *,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
    verbose: bool = False,
) -> subprocess.CompletedProcess[str]:
    for attempt_system_certs in (True, False):
        cmd = (
            build_yt_dlp_base_cmd(
                cookies_from_browser=cookies_from_browser,
                cookies=cookies,
                use_system_certs=attempt_system_certs,
            )
            + extra_args
        )
        if verbose:
            log(f"[yt-dlp] {' '.join(cmd)}")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            return proc
        if attempt_system_certs and "CERTIFICATE_VERIFY_FAILED" in (proc.stderr or ""):
            log("System CA verification failed in yt-dlp; retrying with certifi bundle...")
            continue
        return proc
    return proc


def clean_artist_name(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    s = re.sub(r"\s*[-–—]\s*Topic$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_album_title(raw: str | None, *, is_official_album_field: bool = False) -> tuple[str, str | None]:
    if not raw:
        return "", None
    s = re.sub(r"\s+", " ", raw.strip())
    extracted_year: str | None = None
    if not is_official_album_field:
        s = ALBUM_PREFIX_PATTERN.sub("", s).strip()
        s = ALBUM_SUFFIX_PATTERN.sub("", s).strip()
        m = YEAR_IN_PARENS_PATTERN.search(s)
        if m:
            yr = int(m.group(1))
            prefix = s[: m.start()].strip()
            if prefix and 1900 <= yr <= 2099:
                extracted_year = str(yr)
                s = prefix
    return s, extracted_year


def clean_track_title(
    raw: str | None,
    *,
    artist: str | None = None,
    track_index: int | None = None,
    is_official_track_field: bool = False,
) -> str:
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", raw.strip())
    if is_official_track_field:
        return s

    # Strip known video-noise parenthetical/bracketed tags without touching (Live), (Remix), etc.
    prev = None
    while prev != s:
        prev = s
        s = NOISE_PAREN_PATTERN.sub("", s).strip()

    # Strip redundant leading "Artist - " and/or leading track number in either order
    prev = None
    while prev != s:
        prev = s
        if artist:
            escaped = re.escape(artist.strip())
            m = re.match(rf"^{escaped}\s*[-–—:]\s+(.+)$", s, flags=re.IGNORECASE)
            if m and m.group(1).strip():
                s = m.group(1).strip()
        if track_index is not None:
            m = re.match(rf"^0?{track_index}\s*(?:\.|\)|[-–—])\s+(.+)$", s)
            if m and m.group(1).strip():
                s = m.group(1).strip()

    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_year(info: dict[str, Any]) -> str | None:
    ry = info.get("release_year")
    if ry is not None:
        m = re.fullmatch(r"(19\d{2}|20\d{2})", str(ry).strip())
        if m:
            return m.group(1)

    rd = info.get("release_date")
    if rd:
        m = re.match(r"^(19\d{2}|20\d{2})", str(rd).strip())
        if m:
            return m.group(1)

    desc = info.get("description") or ""
    if desc:
        m = re.search(r"Released on:\s*(19\d{2}|20\d{2})", desc, flags=re.IGNORECASE)
        if m:
            return m.group(1)
        m = re.search(r"[℗©]\s*(19\d{2}|20\d{2})", desc)
        if m:
            return m.group(1)

    return None


def extract_track_artists(info: dict[str, Any]) -> list[str]:
    result: list[str] = []
    artists = info.get("artists")
    if isinstance(artists, list):
        for a in artists:
            cleaned = clean_artist_name(str(a))
            if cleaned and cleaned not in result:
                result.append(cleaned)
    if not result and info.get("artist"):
        for part in re.split(r"\s*,\s*", str(info["artist"])):
            cleaned = clean_artist_name(part)
            if cleaned and cleaned not in result:
                result.append(cleaned)
    if not result:
        for key in ("creator", "channel", "uploader"):
            cleaned = clean_artist_name(info.get(key))
            if cleaned:
                result.append(cleaned)
                break
    return result


def sanitize_filename(name: str, max_len: int = 160) -> str:
    s = name.strip()
    # Replace filesystem-unsafe characters cleanly (macOS, Linux, Windows/FAT32 USB)
    s = s.replace(": ", " - ").replace(":", " - ")
    s = s.replace("/", "-").replace("\\", "-")
    s = s.replace('"', "'")
    s = re.sub(r"[*?<>|]", "", s)
    s = re.sub(r"[\x00-\x1f\x7f]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Strip trailing dots/spaces (invalid on FAT32/Windows)
    s = s.rstrip(". ").lstrip(".")
    if len(s) > max_len:
        s = s[:max_len].rstrip(". ")
    return s or "Unknown"


def is_entry_unavailable(entry: dict[str, Any] | None, *, has_cookies: bool) -> tuple[bool, str | None]:
    if not entry:
        return True, "empty playlist entry"
    vid = entry.get("id")
    title = (entry.get("title") or "").strip()
    title_l = title.lower()
    avail = (entry.get("availability") or "").lower()

    if not vid:
        return True, "missing video id"
    if title_l in ("[deleted video]", "deleted video", "[unavailable video]"):
        return True, title
    if title_l in ("[private video]", "private video") and not has_cookies:
        return True, title
    if avail in ("private", "needs_auth", "premium_only", "subscriber_only") and not has_cookies:
        return True, f"availability={avail}"
    return False, None


def fetch_flat_playlist(
    url: str,
    *,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    proc = run_yt_dlp(
        ["--dump-single-json", "--flat-playlist", "--ignore-errors", url],
        cookies_from_browser=cookies_from_browser,
        cookies=cookies,
        verbose=verbose,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(
            f"Failed to fetch playlist metadata from {url}:\n{proc.stderr.strip()}"
        )
    data = json.loads(proc.stdout)
    if not isinstance(data, dict) or "entries" not in data:
        raise RuntimeError("yt-dlp did not return a playlist object for the given URL.")
    return data


def probe_video_metadata(
    video_url: str,
    *,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
    verbose: bool = False,
) -> dict[str, Any] | None:
    proc = run_yt_dlp(
        ["--dump-single-json", "--no-playlist", "--skip-download", video_url],
        cookies_from_browser=cookies_from_browser,
        cookies=cookies,
        verbose=verbose,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def collect_thumbnail_candidates(
    playlist_data: dict[str, Any],
    probed_tracks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return ordered list of thumbnail dicts, preferring native square high-res playlist covers."""
    candidates: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    seen_urls: set[str] = set()

    def add_list(thumbs: list[dict[str, Any]] | None, source_priority: int) -> None:
        if not thumbs:
            return
        for t in thumbs:
            url = t.get("url")
            if not url or url in seen_urls:
                continue
            if "/sb/" in url:  # skip storyboards
                continue
            seen_urls.add(url)
            w = int(t.get("width") or 0)
            h = int(t.get("height") or 0)
            is_square = 1 if (w > 0 and h > 0 and 0.95 <= (w / h) <= 1.05) else 0
            min_dim = min(w, h) if (w and h) else 0
            # Give a modest boost to known maxres/sddefault URLs when dimensions aren't listed
            url_hint = 0
            if "maxresdefault" in url:
                url_hint = 1000
            elif "sddefault" in url:
                url_hint = 640
            elif "hq720" in url:
                url_hint = 720
            elif "hqdefault" in url:
                url_hint = 480
            score = (is_square, source_priority, min_dim or url_hint, w * h)
            candidates.append((score, {"url": url, "width": w or None, "height": h or None, "square": bool(is_square)}))

    add_list(playlist_data.get("thumbnails"), source_priority=2)
    for track in probed_tracks:
        add_list(track.get("thumbnails"), source_priority=1)
        if track.get("thumbnail") and track["thumbnail"] not in seen_urls:
            seen_urls.add(track["thumbnail"])
            candidates.append(
                ((0, 0, 500, 0), {"url": track["thumbnail"], "width": None, "height": None, "square": False})
            )

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [c for _, c in candidates]


def download_and_prepare_cover(
    candidates: list[dict[str, Any]],
    dest_path: Path,
    *,
    force: bool = False,
    verbose: bool = False,
) -> dict[str, Any] | None:
    if dest_path.is_file() and dest_path.stat().st_size > 1024 and not force:
        probe = run_ffprobe_quiet(dest_path)
        if probe:
            vstreams = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
            if vstreams:
                return {
                    "path": str(dest_path),
                    "width": int(vstreams[0].get("width") or 0),
                    "height": int(vstreams[0].get("height") or 0),
                    "reused": True,
                }

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        )
    }

    with tempfile.TemporaryDirectory(prefix="yt_album_art_") as tmpdir:
        raw_path = Path(tmpdir) / "raw_cover"
        out_tmp = Path(tmpdir) / "folder.jpg"

        for cand in candidates[:12]:
            url = cand["url"]
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = resp.read()
                if len(data) < 512:
                    continue
                raw_path.write_bytes(data)
            except Exception as exc:
                if verbose:
                    log(f"[cover] failed {url}: {exc}")
                continue

            probe = run_ffprobe_quiet(raw_path)
            if not probe:
                continue
            vstreams = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
            if not vstreams:
                continue
            w = int(vstreams[0].get("width") or 0)
            h = int(vstreams[0].get("height") or 0)
            if w <= 0 or h <= 0:
                continue

            vf_parts: list[str] = []
            if w != h:
                vf_parts.append(r"crop=min(iw\,ih):min(iw\,ih)")
            vf_parts.append("scale='min(1200,iw)':'min(1200,ih)':flags=lanczos")
            vf = ",".join(vf_parts)

            cmd = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(raw_path),
                "-frames:v",
                "1",
                "-vf",
                vf,
                "-q:v",
                "2",
                str(out_tmp),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0 or not out_tmp.is_file() or out_tmp.stat().st_size < 512:
                if verbose:
                    log(f"[cover] ffmpeg normalize failed for {url}: {proc.stderr.strip()}")
                continue

            final_probe = run_ffprobe_quiet(out_tmp)
            fw = fh = 0
            if final_probe:
                fvs = [s for s in final_probe.get("streams", []) if s.get("codec_type") == "video"]
                if fvs:
                    fw = int(fvs[0].get("width") or 0)
                    fh = int(fvs[0].get("height") or 0)

            atomic_move(out_tmp, dest_path)
            return {
                "path": str(dest_path),
                "source_url": url,
                "source_dimensions": f"{w}x{h}",
                "width": fw,
                "height": fh,
                "size_bytes": dest_path.stat().st_size,
                "reused": False,
            }

    return None


def run_ffprobe_quiet(path: Path) -> dict[str, Any] | None:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def atomic_move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.parent / f".tmp_{os.getpid()}_{dst.name}"
    try:
        shutil.copy2(src, tmp_dst)
        os.replace(tmp_dst, dst)
    finally:
        if tmp_dst.exists():
            tmp_dst.unlink(missing_ok=True)


def build_opus_picture_tag(cover_path: Path, tmpdir: Path) -> str:
    """Create a base64-encoded FLAC METADATA_BLOCK_PICTURE for Ogg Opus embedding."""
    art_path = cover_path
    # Keep Opus metadata block reasonably sized (<350 KB) to avoid CLI ARG_MAX issues
    if cover_path.stat().st_size > 350_000:
        smaller = tmpdir / "opus_cover.jpg"
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(cover_path),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(800,iw)':'min(800,ih)':flags=lanczos",
                "-q:v",
                "4",
                str(smaller),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and smaller.is_file():
            art_path = smaller

    probe = run_ffprobe_quiet(art_path)
    w = h = 0
    if probe:
        vs = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
        if vs:
            w = int(vs[0].get("width") or 0)
            h = int(vs[0].get("height") or 0)

    img_bytes = art_path.read_bytes()
    mime = b"image/jpeg"
    desc = b"Cover (front)"
    block = (
        struct.pack(">II", 3, len(mime))
        + mime
        + struct.pack(">I", len(desc))
        + desc
        + struct.pack(">IIIII", w, h, 24, 0, len(img_bytes))
        + img_bytes
    )
    return base64.b64encode(block).decode("ascii")


def transcode_and_tag(
    source_audio: Path,
    dest_path: Path,
    *,
    audio_format: str,
    bitrate: str | None,
    cover_path: Path | None,
    tags: dict[str, str],
    tmpdir: Path,
) -> None:
    src_probe = run_ffprobe_quiet(source_audio)
    src_codec = ""
    if src_probe:
        astreams = [s for s in src_probe.get("streams", []) if s.get("codec_type") == "audio"]
        if astreams:
            src_codec = (astreams[0].get("codec_name") or "").lower()

    out_tmp = tmpdir / f"tagged.{audio_format}"
    has_cover = bool(cover_path and cover_path.is_file())

    cmd: list[str] = ["ffmpeg", "-y", "-v", "error", "-i", str(source_audio)]
    if has_cover and audio_format in ("mp3", "m4a", "flac"):
        cmd.extend(["-i", str(cover_path), "-map", "0:a:0", "-map", "1:v:0"])
    else:
        cmd.extend(["-map", "0:a:0"])

    # Clear any stale metadata from source container before writing clean tags
    cmd.extend(["-map_metadata", "-1"])

    if audio_format == "mp3":
        spec = (bitrate or "320k").strip().lower()
        if re.fullmatch(r"v?[0-9]", spec):
            q = spec.lstrip("v")
            cmd.extend(["-c:a", "libmp3lame", "-q:a", q])
        else:
            b = spec if spec.endswith("k") else f"{spec}k"
            cmd.extend(["-c:a", "libmp3lame", "-b:a", b])
        if has_cover:
            cmd.extend(
                [
                    "-c:v",
                    "copy",
                    "-disposition:v:0",
                    "attached_pic",
                    "-metadata:s:v",
                    "title=Album cover",
                    "-metadata:s:v",
                    "comment=Cover (front)",
                ]
            )
        cmd.extend(["-id3v2_version", "3", "-write_id3v1", "0"])
        for k in ("title", "artist", "album", "album_artist", "date", "track"):
            if tags.get(k):
                cmd.extend(["-metadata", f"{k}={tags[k]}"])

    elif audio_format == "m4a":
        spec = (bitrate or "256k").strip().lower()
        if spec == "copy" and src_codec == "aac":
            cmd.extend(["-c:a", "copy"])
        else:
            b = "256k" if spec == "copy" else (spec if spec.endswith("k") else f"{spec}k")
            cmd.extend(["-c:a", "aac", "-b:a", b])
        if has_cover:
            cmd.extend(["-c:v", "copy", "-disposition:v:0", "attached_pic"])
        cmd.extend(["-movflags", "+faststart"])
        for k in ("title", "artist", "album", "album_artist", "date", "track"):
            if tags.get(k):
                cmd.extend(["-metadata", f"{k}={tags[k]}"])

    elif audio_format == "flac":
        cmd.extend(["-c:a", "flac", "-compression_level", "8"])
        if has_cover:
            cmd.extend(
                [
                    "-c:v",
                    "copy",
                    "-disposition:v:0",
                    "attached_pic",
                    "-metadata:s:v",
                    "comment=Cover (front)",
                ]
            )
        vorbis_map = {
            "TITLE": tags.get("title", ""),
            "ARTIST": tags.get("artist", ""),
            "ALBUM": tags.get("album", ""),
            "ALBUMARTIST": tags.get("album_artist", ""),
            "DATE": tags.get("date", ""),
            "TRACKNUMBER": tags.get("track_number", ""),
            "TRACKTOTAL": tags.get("track_total", ""),
        }
        for k, v in vorbis_map.items():
            if v:
                cmd.extend(["-metadata", f"{k}={v}"])

    elif audio_format == "opus":
        spec = (bitrate or "copy").strip().lower()
        if spec == "copy" and src_codec == "opus":
            cmd.extend(["-c:a", "copy"])
        else:
            b = "160k" if spec == "copy" else (spec if spec.endswith("k") else f"{spec}k")
            cmd.extend(["-c:a", "libopus", "-b:a", b])
        vorbis_map = {
            "TITLE": tags.get("title", ""),
            "ARTIST": tags.get("artist", ""),
            "ALBUM": tags.get("album", ""),
            "ALBUMARTIST": tags.get("album_artist", ""),
            "DATE": tags.get("date", ""),
            "TRACKNUMBER": tags.get("track_number", ""),
            "TRACKTOTAL": tags.get("track_total", ""),
        }
        for k, v in vorbis_map.items():
            if v:
                cmd.extend(["-metadata:s:a:0", f"{k}={v}"])
        if has_cover and cover_path is not None:
            b64_pic = build_opus_picture_tag(cover_path, tmpdir)
            cmd.extend(["-metadata:s:a:0", f"METADATA_BLOCK_PICTURE={b64_pic}"])
    else:
        raise ValueError(f"Unsupported format: {audio_format}")

    cmd.append(str(out_tmp))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_tmp.is_file():
        raise RuntimeError(f"ffmpeg failed for {dest_path.name}: {proc.stderr.strip()}")
    atomic_move(out_tmp, dest_path)


def inspect_playlist(
    url: str,
    *,
    output_base: Path,
    audio_format: str,
    artist_override: str | None = None,
    album_artist_override: str | None = None,
    album_override: str | None = None,
    year_override: str | None = None,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    norm_url, list_id = normalize_playlist_url(url)
    is_ytm_album = list_id.startswith("OLAK5uy_")
    has_cookies = bool(cookies_from_browser or cookies)

    log(f"Inspecting playlist {list_id}...")
    flat = fetch_flat_playlist(
        norm_url,
        cookies_from_browser=cookies_from_browser,
        cookies=cookies,
        verbose=verbose,
    )

    raw_entries = flat.get("entries") or []
    if not raw_entries:
        raise RuntimeError("Playlist contains no entries.")

    total_tracks = len(raw_entries)
    num_width = max(2, len(str(total_tracks)))

    playable_indices: list[int] = []
    entries_meta: list[dict[str, Any]] = []
    unavailable_entries: list[dict[str, Any]] = []

    for idx, entry in enumerate(raw_entries, start=1):
        unavail, reason = is_entry_unavailable(entry, has_cookies=has_cookies)
        if unavail:
            unavailable_entries.append(
                {
                    "index": idx,
                    "id": (entry or {}).get("id"),
                    "title": (entry or {}).get("title") or "[Unavailable]",
                    "reason": reason,
                }
            )
            entries_meta.append(
                {
                    "index": idx,
                    "available": False,
                    "id": (entry or {}).get("id"),
                    "raw_title": (entry or {}).get("title") or "[Unavailable]",
                    "reason": reason,
                }
            )
            continue

        vid = entry["id"]
        entry_url = entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
        if not entry_url.startswith("http"):
            entry_url = f"https://www.youtube.com/watch?v={vid}"
        playable_indices.append(len(entries_meta))
        entries_meta.append(
            {
                "index": idx,
                "available": True,
                "id": vid,
                "url": entry_url,
                "raw_title": entry.get("title") or f"Track {idx}",
                "duration": entry.get("duration"),
            }
        )

    if not playable_indices:
        raise RuntimeError("No playable tracks found in this playlist.")

    # Probe up to 3 representative tracks (first, middle, last) in parallel to resolve album/artist/year
    sample_positions: list[int] = [playable_indices[0]]
    if len(playable_indices) >= 3:
        sample_positions.append(playable_indices[len(playable_indices) // 2])
    if len(playable_indices) >= 2:
        sample_positions.append(playable_indices[-1])
    sample_positions = list(dict.fromkeys(sample_positions))

    probed_by_pos: dict[int, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(sample_positions)) as pool:
        future_map = {
            pool.submit(
                probe_video_metadata,
                entries_meta[pos]["url"],
                cookies_from_browser=cookies_from_browser,
                cookies=cookies,
                verbose=verbose,
            ): pos
            for pos in sample_positions
        }
        for fut in concurrent.futures.as_completed(future_map):
            pos = future_map[fut]
            res = fut.result()
            if res:
                probed_by_pos[pos] = res

    probed_tracks = [probed_by_pos[pos] for pos in sample_positions if pos in probed_by_pos]

    # Resolve Album Artist
    primary_artists: list[str] = []
    structured_music_hits = 0
    for tr in probed_tracks:
        if tr.get("album") or tr.get("track") or tr.get("artist") or tr.get("artists"):
            structured_music_hits += 1
        t_artists = extract_track_artists(tr)
        if t_artists:
            primary_artists.append(t_artists[0])

    unique_primary = list(dict.fromkeys(a.lower() for a in primary_artists))
    detected_album_artist = ""
    if len(unique_primary) == 1 and primary_artists:
        detected_album_artist = primary_artists[0]
    elif len(unique_primary) > 1:
        detected_album_artist = "Various Artists"
    else:
        detected_album_artist = clean_artist_name(
            flat.get("channel") or flat.get("uploader") or ""
        )

    # Resolve Album Title & possible playlist-title year
    probed_albums = [
        clean_album_title(tr.get("album"), is_official_album_field=True)[0]
        for tr in probed_tracks
        if tr.get("album")
    ]
    playlist_title_clean, playlist_title_year = clean_album_title(
        flat.get("title"), is_official_album_field=False
    )
    if probed_albums:
        detected_album = Counter(probed_albums).most_common(1)[0][0]
    else:
        detected_album = playlist_title_clean

    # Resolve Release Year
    probed_years = [yr for tr in probed_tracks if (yr := extract_year(tr))]
    if probed_years:
        detected_year: str | None = Counter(probed_years).most_common(1)[0][0]
    else:
        detected_year = playlist_title_year

    # Apply explicit CLI overrides
    resolved_album_artist = (
        clean_artist_name(album_artist_override)
        or clean_artist_name(artist_override)
        or detected_album_artist
        or "Unknown Artist"
    )
    resolved_album = (album_override.strip() if album_override else "") or detected_album or "Unknown Album"
    if year_override is not None:
        yr_clean = year_override.strip().lower()
        resolved_year = None if yr_clean in ("", "none", "null") else year_override.strip()
    else:
        resolved_year = detected_year

    # Build folder name: "<Artist> - <Album> (<Year>)" or "<Artist> - <Album>"
    artist_fs = sanitize_filename(resolved_album_artist)
    album_fs = sanitize_filename(resolved_album)
    folder_name = f"{artist_fs} - {album_fs} ({resolved_year})" if resolved_year else f"{artist_fs} - {album_fs}"
    album_dir = (output_base / folder_name).resolve()

    # Plan track filenames & review flags
    review_reasons: list[str] = []
    warnings: list[str] = []

    if resolved_album_artist == "Unknown Artist":
        review_reasons.append("Could not determine album artist (pass --artist or --album-artist)")
    if resolved_album == "Unknown Album":
        review_reasons.append("Could not determine album title (pass --album)")
    if not resolved_year and year_override is None:
        review_reasons.append("Release year not found (pass --year YYYY or --year none to omit)")
    if (
        resolved_album_artist == "Various Artists"
        and not album_artist_override
        and not artist_override
        and not is_ytm_album
    ):
        review_reasons.append(
            "Multiple artists detected across sampled tracks in a non-YouTube-Music playlist "
            "(confirm Various Artists or pass --album-artist)"
        )
    if not is_ytm_album and structured_music_hits == 0 and not (album_override and (artist_override or album_artist_override)):
        review_reasons.append(
            "Playlist is not an official YouTube Music album and sampled tracks lack structured music metadata"
        )
    if unavailable_entries:
        warnings.append(
            f"{len(unavailable_entries)} track(s) in playlist appear unavailable and will be skipped"
        )

    hyphen_titles = 0
    for pos, item in enumerate(entries_meta):
        if not item["available"]:
            continue
        probed = probed_by_pos.get(pos)
        if probed and probed.get("track"):
            cleaned_title = clean_track_title(probed["track"], is_official_track_field=True)
        else:
            cleaned_title = clean_track_title(
                item["raw_title"],
                artist=resolved_album_artist if resolved_album_artist != "Various Artists" else None,
                track_index=item["index"],
                is_official_track_field=is_ytm_album,
            )
            if " - " in cleaned_title and not is_ytm_album:
                hyphen_titles += 1
        num_str = f"{item['index']:0{num_width}d}"
        filename = f"{num_str} - {sanitize_filename(cleaned_title)}.{audio_format}"
        item["planned_title"] = cleaned_title
        item["planned_filename"] = filename
        item["num_str"] = num_str
        if probed:
            item["probed_info"] = probed

    if not is_ytm_album and hyphen_titles >= max(3, len(playable_indices) // 2):
        review_reasons.append(
            f"{hyphen_titles} track titles still contain ' - ' (may include mixed artists or uncleaned video titles)"
        )

    cover_candidates = collect_thumbnail_candidates(flat, probed_tracks)
    if not cover_candidates:
        warnings.append("No album cover art thumbnails found in playlist metadata")

    return {
        "playlist_url": norm_url,
        "playlist_id": list_id,
        "is_ytm_album": is_ytm_album,
        "playlist_title_raw": flat.get("title"),
        "album_artist": resolved_album_artist,
        "album": resolved_album,
        "year": resolved_year,
        "total_tracks": total_tracks,
        "playable_count": len(playable_indices),
        "unavailable_count": len(unavailable_entries),
        "unavailable_entries": unavailable_entries,
        "num_width": num_width,
        "album_dir": str(album_dir),
        "folder_name": folder_name,
        "format": audio_format,
        "metadata_status": "clean" if not review_reasons else "needs_review",
        "review_reasons": review_reasons,
        "warnings": warnings,
        "cover_candidates": cover_candidates,
        "tracks": entries_meta,
    }


def find_existing_track(album_dir: Path, num_str: str, planned_filename: str, audio_format: str) -> Path | None:
    exact = album_dir / planned_filename
    if exact.is_file() and exact.stat().st_size > 1024:
        return exact
    prefix = f"{num_str} - "
    suffix = f".{audio_format}"
    if album_dir.is_dir():
        for p in sorted(album_dir.iterdir()):
            if p.is_file() and p.name.startswith(prefix) and p.name.endswith(suffix) and p.stat().st_size > 1024:
                return p
    return None


def download_single_track(
    item: dict[str, Any],
    *,
    plan: dict[str, Any],
    album_dir: Path,
    cover_path: Path | None,
    audio_format: str,
    bitrate: str | None,
    artist_override: str | None,
    force: bool,
    cookies_from_browser: str | None,
    cookies: str | None,
    verbose: bool,
) -> dict[str, Any]:
    idx = item["index"]
    total = plan["total_tracks"]
    num_str = item["num_str"]

    if not force:
        existing = find_existing_track(album_dir, num_str, item["planned_filename"], audio_format)
        if existing is not None:
            log(f"  [{num_str}/{total:0{plan['num_width']}d}] Skip (exists): {existing.name}")
            return {
                "index": idx,
                "status": "skipped_existing",
                "file": existing.name,
            }

    fmt_selector = "bestaudio/best"
    if audio_format == "opus":
        fmt_selector = "bestaudio[acodec=opus]/bestaudio/best"
    elif audio_format == "m4a" and (bitrate or "").strip().lower() == "copy":
        fmt_selector = "bestaudio[acodec^=mp4a]/bestaudio/best"

    with tempfile.TemporaryDirectory(prefix=f"yt_trk_{num_str}_") as tmp_str:
        tmpdir = Path(tmp_str)
        out_tmpl = str(tmpdir / "source.%(ext)s")

        log(f"  [{num_str}/{total:0{plan['num_width']}d}] Downloading: {item['planned_title']}")
        proc = run_yt_dlp(
            [
                "--no-playlist",
                "-f",
                fmt_selector,
                "--write-info-json",
                "--no-write-thumbnail",
                "-o",
                out_tmpl,
                item["url"],
            ],
            cookies_from_browser=cookies_from_browser,
            cookies=cookies,
            verbose=verbose,
        )
        if proc.returncode != 0:
            err_lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
            reason = err_lines[-1] if err_lines else f"yt-dlp exit code {proc.returncode}"
            log(f"  [{num_str}/{total:0{plan['num_width']}d}] FAILED: {item['planned_title']} ({reason})")
            return {
                "index": idx,
                "status": "failed",
                "id": item["id"],
                "title": item["planned_title"],
                "reason": reason,
            }

        info_json_path = tmpdir / "source.info.json"
        info: dict[str, Any] = {}
        if info_json_path.is_file():
            try:
                info = json.loads(info_json_path.read_text(encoding="utf-8"))
            except Exception:
                info = {}

        # Locate downloaded source media file (anything matching source.* except .info.json/.part)
        media_files = [
            p
            for p in tmpdir.iterdir()
            if p.is_file()
            and p.name.startswith("source.")
            and not p.name.endswith(".json")
            and not p.name.endswith(".part")
        ]
        if not media_files:
            return {
                "index": idx,
                "status": "failed",
                "id": item["id"],
                "title": item["planned_title"],
                "reason": "yt-dlp produced no audio file",
            }
        source_audio = media_files[0]

        # Resolve final per-track metadata from full track info.json
        if artist_override:
            track_artist = clean_artist_name(artist_override)
        else:
            t_artists = extract_track_artists(info)
            track_artist = ", ".join(t_artists) if t_artists else plan["album_artist"]

        if info.get("track"):
            track_title = clean_track_title(info["track"], is_official_track_field=True)
        else:
            track_title = clean_track_title(
                info.get("title") or item["raw_title"],
                artist=track_artist if track_artist != "Various Artists" else None,
                track_index=idx,
                is_official_track_field=plan["is_ytm_album"],
            )

        final_filename = f"{num_str} - {sanitize_filename(track_title)}.{audio_format}"
        dest_path = album_dir / final_filename

        if not force and dest_path.is_file() and dest_path.stat().st_size > 1024:
            log(f"  [{num_str}/{total:0{plan['num_width']}d}] Skip (exists): {dest_path.name}")
            return {
                "index": idx,
                "status": "skipped_existing",
                "file": dest_path.name,
            }

        tags = {
            "title": track_title,
            "artist": track_artist,
            "album": plan["album"],
            "album_artist": plan["album_artist"],
            "date": plan["year"] or "",
            "track": f"{idx}/{total}",
            "track_number": str(idx),
            "track_total": str(total),
        }

        transcode_and_tag(
            source_audio,
            dest_path,
            audio_format=audio_format,
            bitrate=bitrate,
            cover_path=cover_path,
            tags=tags,
            tmpdir=tmpdir,
        )
        size_mb = dest_path.stat().st_size / (1024 * 1024)
        log(f"  [{num_str}/{total:0{plan['num_width']}d}] Saved: {dest_path.name} ({size_mb:.1f} MB)")
        return {
            "index": idx,
            "status": "downloaded",
            "file": dest_path.name,
            "title": track_title,
            "artist": track_artist,
            "size_bytes": dest_path.stat().st_size,
        }


def print_dry_run(plan: dict[str, Any], effective_bitrate: str) -> None:
    print("=== Dry-Run Plan ===")
    print(f"Playlist URL:    {plan['playlist_url']}")
    print(f"Playlist type:   {'YouTube Music Album (OLAK5uy_)' if plan['is_ytm_album'] else 'Standard YouTube Playlist'}")
    print(f"Metadata status: {plan['metadata_status'].upper()}")
    print(f"Album Artist:    {plan['album_artist']}")
    print(f"Album:           {plan['album']}")
    print(f"Year:            {plan['year'] or '(none)'}")
    print(f"Format:          {plan['format'].upper()} ({effective_bitrate})")
    print(f"Output Folder:   {plan['album_dir']}")
    if plan["cover_candidates"]:
        top = plan["cover_candidates"][0]
        dims = f"{top['width']}x{top['height']}" if top.get("width") and top.get("height") else "unknown"
        sq = "square" if top.get("square") else "will center-crop to 1:1"
        print(f"Cover Art:       folder.jpg <- {dims} ({sq})")
    else:
        print("Cover Art:       (none found)")

    if plan["review_reasons"]:
        print("\nNeeds Review:")
        for r in plan["review_reasons"]:
            print(f"  - {r}")
    if plan["warnings"]:
        print("\nWarnings:")
        for w in plan["warnings"]:
            print(f"  - {w}")

    print(f"\nTracks ({plan['playable_count']} playable / {plan['total_tracks']} total):")
    for t in plan["tracks"]:
        if not t["available"]:
            print(f"  [{t['index']:0{plan['num_width']}d}] [UNAVAILABLE] {t['raw_title']} ({t.get('reason')})")
        else:
            dur = ""
            if t.get("duration"):
                m, s = divmod(int(round(t["duration"])), 60)
                dur = f" ({m}:{s:02d})"
            print(f"  [{t['num_str']}] {t['planned_filename']}{dur}")


def print_download_summary(result: dict[str, Any]) -> None:
    print("\n=== Album Download Summary ===")
    print(f"Album:        {result['album_artist']} - {result['album']}" + (f" ({result['year']})" if result.get("year") else ""))
    print(f"Directory:    {result['album_dir']}")
    print(f"Format:       {result['format'].upper()} ({result['effective_bitrate']})")
    cov = result.get("cover")
    if cov:
        print(f"Cover Art:    folder.jpg ({cov.get('width')}x{cov.get('height')})")
    else:
        print("Cover Art:    (missing)")
    print(
        f"Tracks:       {result['downloaded_count']} downloaded, "
        f"{result['skipped_existing_count']} skipped (already existed), "
        f"{result['unavailable_count']} unavailable, "
        f"{result['failed_count']} failed"
    )
    if result.get("failed_tracks"):
        print("Failed tracks:")
        for f in result["failed_tracks"]:
            print(f"  - #{f['index']} {f.get('title')}: {f.get('reason')}")
    if result.get("unavailable_entries"):
        print("Unavailable tracks:")
        for u in result["unavailable_entries"]:
            print(f"  - #{u['index']} {u.get('title')}: {u.get('reason')}")
    ver = result.get("verification")
    if ver is not None:
        print(f"Verification: {'PASS' if ver['ok'] else 'FAIL'}")
        for e in ver.get("errors", []):
            print(f"  ERROR: {e}")
        for w in ver.get("warnings", []):
            print(f"  WARN:  {w}")


def get_effective_bitrate_label(audio_format: str, bitrate: str | None) -> str:
    if audio_format == "flac":
        return "lossless"
    if audio_format == "mp3":
        spec = (bitrate or "320k").strip().lower()
        return f"VBR {spec.upper()}" if re.fullmatch(r"v?[0-9]", spec) else f"CBR {spec}"
    if audio_format == "m4a":
        return bitrate or "256k"
    if audio_format == "opus":
        return bitrate or "copy (native Opus) / 160k"
    return bitrate or "default"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download a YouTube / YouTube Music album playlist into a tagged folder."
    )
    parser.add_argument("url", help="YouTube or YouTube Music playlist URL")
    parser.add_argument(
        "--output",
        "-o",
        default="./downloads",
        help="Base output directory (default: ./downloads)",
    )
    parser.add_argument(
        "--format",
        "-f",
        choices=["mp3", "m4a", "opus", "flac"],
        default="mp3",
        help="Output audio format (default: mp3)",
    )
    parser.add_argument(
        "--bitrate",
        "-b",
        default=None,
        help="Audio bitrate/quality (mp3 default: 320k CBR, or v0..v9; m4a default: 256k; opus default: copy)",
    )
    parser.add_argument("--artist", default=None, help="Override track artist (and album artist if --album-artist unset)")
    parser.add_argument("--album-artist", default=None, help="Override album artist and folder artist name")
    parser.add_argument("--album", default=None, help="Override album title")
    parser.add_argument("--year", default=None, help="Override release year (e.g. 2010, or 'none' to omit)")
    parser.add_argument("--force", action="store_true", help="Re-download and overwrite existing tracks and folder.jpg")
    parser.add_argument("--dry-run", action="store_true", help="Inspect playlist metadata and print plan without downloading")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print structured JSON output to stdout")
    parser.add_argument("--no-verify", action="store_true", help="Skip automatic ffprobe verification after download")
    parser.add_argument("--cookies-from-browser", default=None, help="Browser name for yt-dlp --cookies-from-browser")
    parser.add_argument("--cookies", default=None, help="Path to Netscape cookies.txt file for yt-dlp --cookies")
    parser.add_argument("--concurrency", type=int, default=1, help="Number of concurrent track downloads (default: 1)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Print verbose diagnostic logs to stderr")
    args = parser.parse_args(argv)

    try:
        check_dependencies()
        output_base = Path(args.output).expanduser().resolve()
        plan = inspect_playlist(
            args.url,
            output_base=output_base,
            audio_format=args.format,
            artist_override=args.artist,
            album_artist_override=args.album_artist,
            album_override=args.album,
            year_override=args.year,
            cookies_from_browser=args.cookies_from_browser,
            cookies=args.cookies,
            verbose=args.verbose,
        )
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    effective_bitrate = get_effective_bitrate_label(args.format, args.bitrate)

    # Strip heavy raw probed_info before serializing
    slim_plan = {
        k: v
        for k, v in plan.items()
        if k not in ("tracks", "cover_candidates")
    }
    slim_plan["effective_bitrate"] = effective_bitrate
    slim_plan["cover_candidate"] = plan["cover_candidates"][0] if plan["cover_candidates"] else None
    slim_plan["tracks"] = [
        {k: v for k, v in t.items() if k != "probed_info"}
        for t in plan["tracks"]
    ]

    if args.dry_run:
        if args.as_json:
            print(json.dumps({"ok": True, "mode": "dry_run", **slim_plan}, indent=2, ensure_ascii=False))
        else:
            print_dry_run(plan, effective_bitrate)
        return 0

    album_dir = Path(plan["album_dir"])
    album_dir.mkdir(parents=True, exist_ok=True)
    cover_dest = album_dir / "folder.jpg"

    log(f"Target folder: {album_dir}")
    cover_info = download_and_prepare_cover(
        plan["cover_candidates"],
        cover_dest,
        force=args.force,
        verbose=args.verbose,
    )
    if cover_info:
        verb = "Reused" if cover_info.get("reused") else "Saved"
        log(f"{verb} cover art: folder.jpg ({cover_info.get('width')}x{cover_info.get('height')})")
    else:
        log("Warning: Could not obtain cover art; tracks will be tagged without embedded artwork.")

    playable_items = [t for t in plan["tracks"] if t["available"]]
    concurrency = max(1, min(args.concurrency, 4))
    track_results: list[dict[str, Any]] = []

    if concurrency == 1:
        for item in playable_items:
            res = download_single_track(
                item,
                plan=plan,
                album_dir=album_dir,
                cover_path=cover_dest if cover_dest.is_file() else None,
                audio_format=args.format,
                bitrate=args.bitrate,
                artist_override=args.artist,
                force=args.force,
                cookies_from_browser=args.cookies_from_browser,
                cookies=args.cookies,
                verbose=args.verbose,
            )
            track_results.append(res)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = [
                pool.submit(
                    download_single_track,
                    item,
                    plan=plan,
                    album_dir=album_dir,
                    cover_path=cover_dest if cover_dest.is_file() else None,
                    audio_format=args.format,
                    bitrate=args.bitrate,
                    artist_override=args.artist,
                    force=args.force,
                    cookies_from_browser=args.cookies_from_browser,
                    cookies=args.cookies,
                    verbose=args.verbose,
                )
                for item in playable_items
            ]
            for fut in futs:
                track_results.append(fut.result())

    downloaded = [r for r in track_results if r["status"] == "downloaded"]
    skipped_existing = [r for r in track_results if r["status"] == "skipped_existing"]
    failed = [r for r in track_results if r["status"] == "failed"]

    verification: dict[str, Any] | None = None
    if not args.no_verify:
        expected_present = len(downloaded) + len(skipped_existing)
        expected_br = args.bitrate or ("320k" if args.format == "mp3" else None)
        verification = verify_album(
            album_dir=album_dir,
            expected_format=args.format,
            expected_tracks=expected_present if expected_present > 0 else None,
            expected_bitrate=expected_br,
            expect_year=plan["year"],
        )

    ok = (len(downloaded) + len(skipped_existing) > 0) and (
        verification["ok"] if verification is not None else len(failed) == 0
    )

    result: dict[str, Any] = {
        "ok": ok,
        "mode": "download",
        "playlist_url": plan["playlist_url"],
        "album_artist": plan["album_artist"],
        "album": plan["album"],
        "year": plan["year"],
        "album_dir": str(album_dir),
        "format": args.format,
        "effective_bitrate": effective_bitrate,
        "cover": cover_info,
        "total_tracks": plan["total_tracks"],
        "downloaded_count": len(downloaded),
        "skipped_existing_count": len(skipped_existing),
        "unavailable_count": len(plan["unavailable_entries"]),
        "failed_count": len(failed),
        "unavailable_entries": plan["unavailable_entries"],
        "failed_tracks": failed,
        "tracks": track_results,
        "verification": verification,
    }

    if args.as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print_download_summary(result)

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
