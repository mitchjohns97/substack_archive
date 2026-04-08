# Substack Archive Downloader

CLI tool to download the full archive of a Substack publication as PDF and/or EPUB files. Supports authenticated access to paywalled content via Chrome browser cookies.

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
```

## Usage

### Single publication

```bash
# PDF (default)
python download.py https://samkriss.substack.com/

# EPUB
python download.py https://samkriss.substack.com/ --format epub

# Both
python download.py https://samkriss.substack.com/ --format pdf epub
```

### Batch mode — all subscriptions

```bash
python download.py --subscriptions https://substack.com/@mj97/reads
python download.py --subscriptions https://substack.com/@mj97/reads --format epub
python download.py --subscriptions https://substack.com/@mj97/reads --overwrite
```

## Output

Files are saved to `./downloads/{subdomain}/` with the naming pattern:

```
YYYY-MM-DD - Post Title.pdf
YYYY-MM-DD - Post Title.epub
```

## Notes

- **macOS users:** Chrome must be fully quit (not just backgrounded) before running. The cookie database is locked while Chrome is running.
- **Authentication:** Log into Substack in Chrome first. The tool reads your session cookies to access paid content.
- Paywalled posts you don't have access to will be saved as-is (truncated with paywall banner). The tool does not attempt to bypass paywalls.
- A 2-second delay is added between downloads to avoid rate limiting.
