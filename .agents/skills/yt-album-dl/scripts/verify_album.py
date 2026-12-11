#!/usr/bin/env python3
"""Verify a downloaded music album directory using ffprobe.

Checks:
- folder.jpg exists, is valid JPEG, and is square (1:1)
- No stray/temporary files exist in the album directory
- Every audio track has valid audio, expected codec/bitrate, required metadata tags,
  no leftover YouTube noise (" - Topic", "Album - "), and embedded cover art
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".opus", ".flac"}
FORMAT_TO_CODEC = {
    "mp3": "mp3",
    "m4a": "aac",
    "opus": "opus",
    "flac": "flac",
}


def run_ffprobe(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"ffprobe failed for {path.name}: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def parse_bitrate_bps(spec: str | None) -> int | None:
    if not spec:
        return None
    s = spec.strip().lower()
    if s.startswith("v") or s == "copy":
        return None
    m = re.fullmatch(r"(\d+)\s*k?", s)
    if not m:
        return None
    val = int(m.group(1))
    return val * 1000 if val < 10000 else val


def collect_tags(probe: dict[str, Any]) -> dict[str, str]:
    tags: dict[str, str] = {}
    fmt_tags = probe.get("format", {}).get("tags") or {}
    for k, v in fmt_tags.items():
        if v is not None:
            tags[k.lower()] = str(v)
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "audio":
            for k, v in (stream.get("tags") or {}).items():
                if v is not None and k.lower() not in tags:
                    tags[k.lower()] = str(v)
            break
    return tags


def verify_album(
    album_dir: Path,
    expected_format: str | None = None,
    expected_tracks: int | None = None,
    expected_bitrate: str | None = None,
    expect_year: str | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    track_reports: list[dict[str, Any]] = []
    cover_report: dict[str, Any] = {"path": str(album_dir / "folder.jpg"), "ok": False}

    if not shutil.which("ffprobe"):
        return {
            "ok": False,
            "album_dir": str(album_dir),
            "errors": ["ffprobe not found on PATH"],
            "warnings": [],
            "cover": cover_report,
            "tracks": [],
        }

    if not album_dir.is_dir():
        return {
            "ok": False,
            "album_dir": str(album_dir),
            "errors": [f"Album directory does not exist: {album_dir}"],
            "warnings": [],
            "cover": cover_report,
            "tracks": [],
        }

    # 1. Inspect directory contents for cleanliness
    all_entries = sorted(p for p in album_dir.iterdir() if p.name != ".DS_Store")
    audio_files: list[Path] = []
    stray_files: list[str] = []
    for entry in all_entries:
        if entry.name == "folder.jpg" and entry.is_file():
            continue
        if entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS:
            audio_files.append(entry)
        else:
            stray_files.append(entry.name)

    if stray_files:
        errors.append(f"Unexpected extra files in album directory: {', '.join(stray_files)}")

    # 2. Verify folder.jpg
    cover_path = album_dir / "folder.jpg"
    if not cover_path.is_file():
        errors.append("Missing cover art file: folder.jpg")
    else:
        try:
            cprobe = run_ffprobe(cover_path)
            vstreams = [s for s in cprobe.get("streams", []) if s.get("codec_type") == "video"]
            if not vstreams:
                errors.append("folder.jpg has no image stream")
            else:
                vs = vstreams[0]
                w = int(vs.get("width") or 0)
                h = int(vs.get("height") or 0)
                codec = vs.get("codec_name", "")
                size_bytes = cover_path.stat().st_size
                cover_report.update(
                    {
                        "codec": codec,
                        "width": w,
                        "height": h,
                        "size_bytes": size_bytes,
                    }
                )
                cover_ok = True
                if codec != "mjpeg":
                    errors.append(f"folder.jpg is not JPEG (codec={codec})")
                    cover_ok = False
                if w <= 0 or h <= 0:
                    errors.append("folder.jpg has invalid dimensions")
                    cover_ok = False
                elif w != h:
                    errors.append(f"folder.jpg is not square ({w}x{h})")
                    cover_ok = False
                elif w < 300:
                    warnings.append(f"folder.jpg resolution is low ({w}x{h})")
                cover_report["ok"] = cover_ok
        except Exception as exc:
            errors.append(f"Failed to probe folder.jpg: {exc}")

    # 3. Verify track count
    if not audio_files:
        errors.append("No audio files found in album directory")
    if expected_tracks is not None and len(audio_files) != expected_tracks:
        errors.append(
            f"Track count mismatch: found {len(audio_files)}, expected {expected_tracks}"
        )

    expected_codec = FORMAT_TO_CODEC.get(expected_format.lower()) if expected_format else None
    expected_bps = parse_bitrate_bps(expected_bitrate)

    # 4. Probe every audio track
    for track_path in audio_files:
        t_errors: list[str] = []
        t_warnings: list[str] = []
        rep: dict[str, Any] = {
            "file": track_path.name,
            "ok": False,
        }
        try:
            probe = run_ffprobe(track_path)
        except Exception as exc:
            t_errors.append(str(exc))
            rep["errors"] = t_errors
            track_reports.append(rep)
            errors.append(f"{track_path.name}: {exc}")
            continue

        fmt = probe.get("format", {})
        streams = probe.get("streams", [])
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        attached_pics = [
            s
            for s in streams
            if s.get("codec_type") == "video"
            and (s.get("disposition") or {}).get("attached_pic") == 1
        ]

        if not audio_streams:
            t_errors.append("No audio stream")
        else:
            astream = audio_streams[0]
            codec = astream.get("codec_name", "")
            duration = float(fmt.get("duration") or astream.get("duration") or 0.0)
            bit_rate_raw = astream.get("bit_rate") or fmt.get("bit_rate")
            bit_rate = int(bit_rate_raw) if bit_rate_raw else None
            rep.update(
                {
                    "codec": codec,
                    "duration": round(duration, 2),
                    "bit_rate": bit_rate,
                    "embedded_art": bool(attached_pics),
                }
            )
            if duration <= 0:
                t_errors.append("Duration is 0")
            if expected_codec and codec != expected_codec:
                t_errors.append(f"Codec is {codec}, expected {expected_codec}")
            if expected_format and track_path.suffix.lower() != f".{expected_format.lower()}":
                t_errors.append(
                    f"Extension is {track_path.suffix}, expected .{expected_format.lower()}"
                )
            if expected_bps and codec == "mp3" and bit_rate is not None:
                # Allow slight frame/header tolerance (~5%)
                if bit_rate < int(expected_bps * 0.94):
                    t_errors.append(
                        f"Bitrate is {bit_rate // 1000} kbps, expected ~{expected_bps // 1000} kbps"
                    )

        if not attached_pics:
            t_errors.append("Missing embedded album cover art (attached_pic)")

        tags = collect_tags(probe)
        title = tags.get("title", "").strip()
        artist = tags.get("artist", "").strip()
        album = tags.get("album", "").strip()
        album_artist = (tags.get("album_artist") or tags.get("albumartist") or "").strip()
        track_num = (tags.get("track") or tags.get("tracknumber") or "").strip()
        date = (tags.get("date") or tags.get("year") or "").strip()

        rep["tags"] = {
            "title": title,
            "artist": artist,
            "album": album,
            "album_artist": album_artist,
            "track": track_num,
            "date": date,
        }

        for field_name, val in [
            ("title", title),
            ("artist", artist),
            ("album", album),
            ("album_artist", album_artist),
            ("track", track_num),
        ]:
            if not val:
                t_errors.append(f"Missing required tag: {field_name}")

        if artist.lower().endswith(" - topic"):
            t_errors.append(f"Uncleaned Topic artist tag: {artist!r}")
        if album_artist.lower().endswith(" - topic"):
            t_errors.append(f"Uncleaned Topic album_artist tag: {album_artist!r}")
        if re.match(r"^(?:album|ep|single)\s*[-–—:]\s*", album, flags=re.I):
            t_warnings.append(f"Album tag still has prefix: {album!r}")
        if expect_year and not date.startswith(str(expect_year)):
            t_errors.append(f"Date tag is {date!r}, expected {expect_year!r}")

        rep["ok"] = len(t_errors) == 0
        if t_errors:
            rep["errors"] = t_errors
            for e in t_errors:
                errors.append(f"{track_path.name}: {e}")
        if t_warnings:
            rep["warnings"] = t_warnings
            for w in t_warnings:
                warnings.append(f"{track_path.name}: {w}")
        track_reports.append(rep)

    return {
        "ok": len(errors) == 0,
        "album_dir": str(album_dir),
        "track_count": len(audio_files),
        "cover": cover_report,
        "tracks": track_reports,
        "errors": errors,
        "warnings": warnings,
    }


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    m, s = divmod(total, 60)
    return f"{m}:{s:02d}"


def print_human_report(report: dict[str, Any]) -> None:
    status = "PASS" if report["ok"] else "FAIL"
    print(f"Verification: {status}")
    print(f"Directory:    {report['album_dir']}")
    cov = report.get("cover", {})
    if cov.get("ok"):
        kb = cov.get("size_bytes", 0) / 1024
        print(
            f"Cover art:    folder.jpg ({cov.get('width')}x{cov.get('height')} "
            f"{cov.get('codec')}, {kb:.1f} KB) [OK]"
        )
    else:
        print("Cover art:    folder.jpg [FAIL]")

    tracks = report.get("tracks", [])
    print(f"Tracks:       {len(tracks)}")
    for t in tracks:
        mark = "OK" if t["ok"] else "FAIL"
        dur = format_duration(t.get("duration", 0.0))
        kbps = f"{t['bit_rate'] // 1000}k" if t.get("bit_rate") else "?"
        art = "art" if t.get("embedded_art") else "NO-ART"
        tags = t.get("tags") or {}
        trk = tags.get("track", "?")
        print(
            f"  [{mark}] {t['file']} | {t.get('codec', '?')} {kbps} | {dur} | "
            f"trk={trk} | date={tags.get('date') or '-'} | {art} | "
            f"{tags.get('artist') or '?'} - {tags.get('title') or '?'}"
        )
        for e in t.get("errors", []):
            print(f"         ERROR: {e}")
        for w in t.get("warnings", []):
            print(f"         WARN:  {w}")

    if report.get("warnings"):
        print("Warnings:")
        for w in report["warnings"]:
            print(f"  - {w}")
    if report.get("errors"):
        print("Errors:")
        for e in report["errors"]:
            print(f"  - {e}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify downloaded album folder, folder.jpg, and audio track tags."
    )
    parser.add_argument("album_dir", help="Path to the downloaded album directory")
    parser.add_argument(
        "--format",
        choices=["mp3", "m4a", "opus", "flac"],
        default=None,
        help="Expected audio format",
    )
    parser.add_argument(
        "--expected-tracks",
        type=int,
        default=None,
        help="Expected number of audio tracks",
    )
    parser.add_argument(
        "--expected-bitrate",
        default=None,
        help="Expected audio bitrate (e.g. 320k, 192k, v0)",
    )
    parser.add_argument(
        "--expect-year",
        default=None,
        help="Expected release year in date tag",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit verification result as JSON",
    )
    args = parser.parse_args(argv)

    report = verify_album(
        album_dir=Path(args.album_dir).expanduser().resolve(),
        expected_format=args.format,
        expected_tracks=args.expected_tracks,
        expected_bitrate=args.expected_bitrate,
        expect_year=args.expect_year,
    )

    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_human_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
