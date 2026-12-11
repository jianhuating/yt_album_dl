---
name: yt-album-dl
description: >-
  Downloads a music album from a YouTube or YouTube Music playlist into a clean,
  tagged album folder with embedded square cover art and folder.jpg. Use this
  skill whenever the user asks to download a music album, rip an album playlist,
  or fetch audio tracks with metadata and cover art from a YouTube or YouTube
  Music playlist URL (such as OLAK5uy_ album playlists or curated album playlists).
---

# YouTube Album Downloader (`yt-album-dl`)

Downloads YouTube and YouTube Music album playlists into clean, portable album folders ready for desktop players, USB drives, DAPs, and car stereos.

## Defaults & Output Layout

- **Audio format**: MP3 320 kbps CBR (`--format mp3|m4a|opus|flac`, `--bitrate 320k|v0|192k|...`)
- **Output base**: `./downloads` (overridable via `--output <DIR>`)
- **Album folder**: `<Artist> - <Album> (<Year>)/` (falls back to `<Artist> - <Album>/` when no release year is available)
- **Track filenames**: `<01> - <Title>.mp3` (zero-padded, FAT32/macOS/Windows safe)
- **Cover art**: Square baseline JPEG saved as `folder.jpg` and embedded in every track (no extra companion files)
- **Metadata**: Full ID3v2.3 tags (`title`, `artist`, `album`, `album_artist`, `date`, `track N/Total`) with automatic YouTube noise cleanup (`" - Topic"`, `"Album - "`, `"(Official Audio)"`, etc.) while preserving musical qualifiers like `(Live)`, `(Acoustic)`, `(Remix)`
- **Resilience**: Skips unavailable/private tracks (reporting them at the end) and skips already-downloaded tracks on re-run (`--force` to overwrite)
- **Authentication**: Unauthenticated by default; supports `--cookies-from-browser <BROWSER>` and `--cookies <FILE>` when needed

## Prerequisites

Requires `python3`, `yt-dlp`, `ffmpeg`, and `ffprobe` on `PATH` (no third-party Python packages needed).

## Workflow

Follow this smart auto-proceed procedure whenever downloading an album playlist:

### 1. Inspect Metadata First (Dry Run)

Run [download_album.py](./scripts/download_album.py) with `--dry-run --json` to inspect the playlist without downloading audio:

```bash
python3 .agents/skills/yt-album-dl/scripts/download_album.py --dry-run --json '<PLAYLIST_URL>'
```

Pass any flags the user already specified (`--output`, `--format`, `--bitrate`, `--artist`, `--album-artist`, `--album`, `--year`, `--cookies-from-browser`, `--cookies`).

Inspect `metadata_status` in the JSON response:

- **`"clean"`** (typical for YouTube Music `OLAK5uy_...` album playlists): proceed directly to **Step 2** without pausing for confirmation.
- **`"needs_review"`** (e.g., missing release year, `"Unknown Artist"`, unconfirmed `"Various Artists"` compilation, or messy user-curated playlist): show the user the detected `album_artist`, `album`, `year`, target `folder_name`, `review_reasons`, and track list, and ask for confirmation or overrides (`--artist`, `--album-artist`, `--album`, `--year`) before downloading.

### 2. Download, Tag, and Auto-Verify

Run [download_album.py](./scripts/download_album.py) without `--dry-run`:

```bash
python3 .agents/skills/yt-album-dl/scripts/download_album.py '<PLAYLIST_URL>'
```

Useful options:

| Flag | Purpose | Default |
| :--- | :--- | :--- |
| `--output DIR`, `-o DIR` | Base output directory | `./downloads` |
| `--format {mp3,m4a,opus,flac}`, `-f` | Target audio format | `mp3` |
| `--bitrate RATE`, `-b RATE` | Bitrate/quality (`320k`, `v0`, `192k`, `256k`, `copy`) | `320k` (MP3), `256k` (M4A), `copy` (Opus) |
| `--artist NAME` | Override track artist (and album artist if `--album-artist` unset) | Auto-detected |
| `--album-artist NAME` | Override album artist and folder artist name | Auto-detected |
| `--album NAME` | Override album title and folder album name | Auto-detected |
| `--year YYYY` | Override release year (pass `none` to omit year) | Auto-detected |
| `--force` | Re-download and overwrite existing tracks and `folder.jpg` | Off (resume/skip existing) |
| `--cookies-from-browser NAME` | Use browser cookies (`chrome`, `safari`, `firefox`, `brave`) | Unauthenticated |
| `--cookies FILE` | Use a Netscape `cookies.txt` file | Unauthenticated |
| `--concurrency N` | Parallel track downloads (1–4) | `1` |
| `--json` | Emit machine-readable JSON summary to stdout | Human-readable |
| `--no-verify` | Skip built-in post-download verification | Verification enabled |

The script isolates all downloads and transcodes in temporary directories and moves finished tracks atomically into the album folder, so interrupted runs never leave `.part` or corrupted audio files behind.

### 3. Standalone Verification (Optional / Re-check)

`download_album.py` automatically runs [verify_album.py](./scripts/verify_album.py) after downloading. To re-verify any album directory independently:

```bash
python3 .agents/skills/yt-album-dl/scripts/verify_album.py '<ALBUM_DIR>' --format mp3 --expected-bitrate 320k
```

Verification confirms:
- `folder.jpg` exists, is valid JPEG, and is 1:1 square
- Only audio tracks and `folder.jpg` exist in the folder (no stray/temp files)
- Every track has valid audio, expected codec/bitrate, non-zero duration, clean tags (`title`, `artist`, `album`, `album_artist`, `track`, `date`), no `" - Topic"` leftovers, and embedded cover art (`attached_pic`)

### 4. Report Results

Report a concise summary to the user including:
- Album folder path (linked)
- Audio format and bitrate
- Cover art dimensions (`folder.jpg` + embedded status)
- Track counts (downloaded, skipped existing, unavailable, failed) and any skipped/failed track details
- Verification pass/fail result

## Troubleshooting

- **Private, age-restricted, or YouTube Music Premium tracks**: Re-run with `--cookies-from-browser chrome` (or `safari`/`firefox`) or `--cookies /path/to/cookies.txt`.
- **Personal `yt-dlp` config conflicts**: Handled automatically — the script always passes `--ignore-config` so global video configs in `~/.config/yt-dlp/config` never interfere.
- **Corporate/local HTTPS proxies**: Handled automatically — the script passes `--compat-options no-certifi` so `yt-dlp` uses system/`SSL_CERT_FILE` CA bundles, falling back to `certifi` only if needed.
- **Re-tagging or changing format**: Re-run with `--force` (and/or `--format`, `--artist`, `--album`, `--year`) to regenerate files cleanly.
