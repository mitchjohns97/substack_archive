# Substack Archive Downloader

CLI tool to download the full archive of a Substack publication as EPUB, JSON, PDF, or Markdown. Supports authenticated access to paywalled content via Chrome browser cookies.

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
```

## Usage

### Single publication

```bash
# EPUB + JSON (default)
python download.py https://samkriss.substack.com/

# PDF only
python download.py https://samkriss.substack.com/ --format pdf

# All formats
python download.py https://samkriss.substack.com/ --format epub json pdf markdown audio
```

### Batch mode — all subscriptions

```bash
# Standard run (epub + json, 1 pub at a time)
python download.py --subscriptions https://substack.com/@mj97/reads --yes

# Faster: 3 publications in parallel
python download.py --subscriptions https://substack.com/@mj97/reads --workers 3 --yes

# Maximum speed / minimum storage (JSON only)
python download.py --subscriptions https://substack.com/@mj97/reads --lean --workers 3 --yes

# EPUB slim mode (CDN images, not embedded — much smaller files)
python download.py --subscriptions https://substack.com/@mj97/reads --no-embed-images --workers 3 --yes
```

### Refresh — check for new posts

```bash
python download.py --refresh --subscriptions https://substack.com/@mj97/reads --yes
```

### Migrate index to SQLite

```bash
python download.py --migrate-db
```

## Format guide

| Flag | Formats | Speed | Storage | Best for |
|------|---------|-------|---------|----------|
| *(default)* | epub json | fast | medium | general archiving |
| `--lean` | json | fastest | smallest | large full-library runs, search/re-processing |
| `--format epub` | epub | fast | medium | reading on e-readers |
| `--format pdf` | pdf | slow | large | print-fidelity preservation |
| `--format markdown` | md | fast | small | Obsidian / note-taking apps |
| `--no-embed-images` | (modifies epub) | fast | very small | storage-constrained runs |

## Flags

| Flag | Description |
|------|-------------|
| `--format F [F ...]` | Output format(s): `epub json pdf markdown audio` |
| `--lean` | JSON-only shorthand — fastest, smallest |
| `--no-embed-images` | EPUB slim mode: link to CDN images instead of embedding |
| `--workers N` | Download N publications in parallel (default: 1; each uses ~200-400MB RAM) |
| `--yes` / `-y` | Skip confirmation prompts |
| `--overwrite` | Re-download and overwrite existing files |
| `--refresh` | Check for new posts and re-check paywalled previews |
| `--revalidate` | Re-download corrupt or rate-limited files |
| `--migrate-db` | Migrate `archive_index.csv` → `archive_index.db` (SQLite) |
| `--pub-timeout SEC` | Per-publication subprocess timeout in seconds (default: 7200) |

## Output

Files are saved to `./downloads/{subdomain}/`:

```
YYYY-MM-DD - Post Title.epub
YYYY-MM-DD - Post Title.json
YYYY-MM-DD - Post Title.md
```

An index is maintained at `./downloads/archive_index.db` (SQLite). A legacy `archive_index.csv` is also written for backward compatibility.

Batch runs save progress to `./downloads/batch_state.json` — if the process is interrupted, re-running the same command will skip already-completed publications.

## Notes

- **macOS users:** Chrome must be fully quit (not just backgrounded) before running. The cookie database is locked while Chrome is running.
- **Authentication:** Log into Substack in Chrome first. The tool reads your session cookies to access paid content.
- Paywalled posts you don't have access to will be saved as-is (truncated). The tool does not bypass paywalls.
