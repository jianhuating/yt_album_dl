# yt_album_dl

Workspace Antigravity skill ([`.agents/skills/yt-album-dl/`](.agents/skills/yt-album-dl/SKILL.md)) and standalone Python CLI tools to download a music album from a YouTube or YouTube Music playlist into a clean, tagged album folder with square cover art (`folder.jpg`).

## Features & Defaults

- **Audio format**: MP3 320 kbps CBR by default (overridable with `--format mp3|m4a|opus|flac` and `--bitrate`)
- **Output layout**: `./downloads/<Artist> - <Album> (<Year>)/<01> - <Title>.mp3` (falls back to `<Artist> - <Album>/` when no release year is available; base directory overridable with `--output`)
- **Metadata & cover art**:
  - Writes ID3v2.3 tags (`title`, `artist`, `album`, `album_artist`, `date`, `track N/Total`) for MP3, plus container-appropriate tags for M4A, FLAC, and Opus
  - Cleans YouTube noise (`" - Topic"`, `"Album - "`, `"(Official Audio)"`, etc.) while keeping musical qualifiers like `(Live)`, `(Acoustic)`, and `(Remix)`
  - Crops/scales cover art into a square baseline JPEG saved as `folder.jpg` and embedded in every track (no extra companion files)
  - Supports manual overrides (`--artist`, `--album-artist`, `--album`, `--year`)
- **Resilient & resumable**:
  - Dry-run inspection (`--dry-run`, `--json`) to check metadata before downloading
  - Skips unavailable/private tracks (and reports them in the summary)
  - Skips already-downloaded tracks and reuses `folder.jpg` on re-run (`--force` to re-download and overwrite)
  - Unauthenticated by default, with optional `--cookies-from-browser` and `--cookies`
  - Automatic post-download `ffprobe` verification (`--no-verify` to skip)

## Prerequisites

Requires the following tools on `PATH` (no third-party Python packages needed):

- `python3`
- `yt-dlp`
- `ffmpeg`
- `ffprobe`

## Quick Start

### 1. Inspect metadata (dry run)

```bash
python3 .agents/skills/yt-album-dl/scripts/download_album.py --dry-run --json \
  'https://www.youtube.com/playlist?list=OLAK5uy_noyX_hKpvpfgUsuAsQEd59SyUp24H_UbQ'
```

### 2. Download, tag, and verify

```bash
python3 .agents/skills/yt-album-dl/scripts/download_album.py \
  'https://www.youtube.com/playlist?list=OLAK5uy_noyX_hKpvpfgUsuAsQEd59SyUp24H_UbQ'
```

### 3. Common overrides

```bash
# Save to ~/Music as M4A (AAC 256k) with explicit metadata overrides
python3 .agents/skills/yt-album-dl/scripts/download_album.py \
  --output ~/Music \
  --format m4a \
  --bitrate 256k \
  --album-artist "Artist Name" \
  --album "Album Title" \
  --year 2020 \
  '<PLAYLIST_URL>'

# Force re-download/re-tag or use browser cookies for private/Premium playlists
python3 .agents/skills/yt-album-dl/scripts/download_album.py \
  --force \
  --cookies-from-browser chrome \
  '<PLAYLIST_URL>'
```

### 4. Standalone album verification

```bash
python3 .agents/skills/yt-album-dl/scripts/verify_album.py \
  'downloads/Andy Timmons - The Spoken and the Unspoken (2010)' \
  --format mp3 --expected-tracks 11 --expected-bitrate 320k --expect-year 2010
```

## Repository Structure

```text
.
├── .agents/
│   └── skills/
│       └── yt-album-dl/
│           ├── SKILL.md
│           └── scripts/
│               ├── download_album.py
│               └── verify_album.py
├── .gitignore
├── LICENSE
└── README.md
```

## License

Released under the [MIT License](LICENSE). Intended for personal, lawful use in compliance with applicable copyright laws and YouTube's Terms of Service.
