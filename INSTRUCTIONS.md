# Substack Archive Downloader

## Overview

Build a CLI tool that downloads the full archive of a Substack publication as PDFs. The user has paid subscriptions to some of these Substacks, so the tool must authenticate using Chrome browser cookies to access paywalled content.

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

This should:
1. Create a folder `./downloads/samkriss/` (derived from the subdomain)
2. Fetch all posts from the archive
3. Download each post as PDF and/or EPUB into that folder
4. Name files as `YYYY-MM-DD - Title.pdf` / `YYYY-MM-DD - Title.epub` (sanitize the title for filesystem safety)

If the output folder already exists, prompt the user: `"downloads/samkriss/ already exists. Overwrite? (y/n)"`. If yes, delete and recreate. If no, exit.

### Batch mode — all subscriptions
```bash
python download.py --subscriptions https://substack.com/@mj97/reads
python download.py --subscriptions https://substack.com/@mj97/reads --format epub
```

This should:
1. Navigate to the user's subscriptions page using authenticated Playwright
2. Scroll/paginate to load all subscriptions
3. Extract each publication's homepage URL
4. Run the single-publication download flow for each one, sequentially
5. Print a summary at the end: how many publications processed, total posts downloaded, any failures

## Technical Approach

### Stack
- **Python 3.10+**
- **Playwright** (with Chromium) for rendering pages and printing to PDF
- **browser-cookie3** for extracting Substack cookies from the user's Chrome browser
- **ebooklib** for generating EPUB files
- **beautifulsoup4** for parsing post HTML content (used for EPUB generation)
- Standard library for everything else (argparse, pathlib, re, time, json)

### Step-by-step logic

#### 1. Parse input
- Accept either:
  - A single publication URL like `https://samkriss.substack.com/`
  - `--subscriptions URL` where URL is like `https://substack.com/@mj97/reads`
- Accept `--format` flag: `pdf` (default), `epub`, or both (`--format pdf epub`)
- Extract the subdomain (e.g., `samkriss`) to use as the folder name
- Normalize the base URL (ensure trailing slash stripped, etc.)

#### 2. Extract cookies from Chrome
- Use `browser-cookie3` to get cookies for `.substack.com` from the user's Chrome browser
- These cookies contain the session token that grants access to paid content
- If cookie extraction fails, print a helpful error telling the user to make sure Chrome is closed (some OS's lock the cookie DB while Chrome is running) or to check that they're logged into Substack in Chrome

#### 3. Fetch the archive index
- Substack exposes an API at `{base_url}/api/v1/archive?sort=new&offset={offset}&limit=50`
- Fetch this endpoint using `requests` (or `urllib`), passing the extracted cookies
- Paginate by incrementing offset until the response returns an empty list
- Each item in the response includes at minimum: `title`, `slug`, `post_date`, `canonical_url`
- Collect all post URLs

#### 4. Download each post
- Launch a **single** Playwright Chromium browser instance (headful not needed — use headless)
- Inject the extracted cookies into the Playwright browser context
- For each post URL:
  - Navigate to the post
  - Wait for the content to fully load (`networkidle` or a reasonable wait)
  - **If PDF format requested:** Use `page.pdf()` to print to PDF. Save to `./downloads/{subdomain}/YYYY-MM-DD - {sanitized_title}.pdf`
  - **If EPUB format requested:** Extract the post's main content HTML (the article body — look for the `.post-content` or similar container, or use the Substack API's `body_html` field from the archive response if available). Build an EPUB file using `ebooklib`:
    - Set the title as the post title
    - Set the author as the publication/author name
    - Set the publication date
    - Create a single chapter containing the post's HTML content
    - Embed images: download any `<img>` sources referenced in the HTML, embed them in the EPUB, and rewrite the `src` attributes to point to the embedded files
    - Save to `./downloads/{subdomain}/YYYY-MM-DD - {sanitized_title}.epub`
  - Print progress: `[3/47] Saved: 2023-05-12 - Some Post Title.pdf`
  - Wait 2 seconds before the next post (rate limiting)

#### 5. Batch mode (--subscriptions)
- Use Playwright (with cookies injected) to navigate to the subscriptions page (e.g., `https://substack.com/@mj97/reads`)
- The page likely lazy-loads subscriptions. Scroll down repeatedly until no new subscriptions appear, or look for an API endpoint that returns the list.
- Extract each publication's homepage URL from the page (these will be links like `https://samkriss.substack.com` or custom domains like `https://www.slowboring.com`)
- For non-`.substack.com` domains, verify they are Substack publications by probing the `/api/v1/archive` endpoint
- For custom domain publications, inject Substack auth cookies for that domain into the Playwright context
- Print the full list of discovered subscriptions and ask the user to confirm: `"Found 23 subscriptions. Proceed? (y/n)"`
- For each publication, run the full single-publication flow (steps 3-4)
- For the overwrite prompt in batch mode: if a publication folder already exists, skip it and note it was skipped (don't prompt for each one — that would be tedious). Print a message like `"Skipping samkriss (already exists). Use --overwrite to re-download all."`
- Add a `--overwrite` flag that forces re-download without prompts in batch mode
- Print a final summary:
  ```
  Done. 23 publications, 412 posts downloaded, 3 failures.
  Skipped: publication1 (already existed)
  Failed posts:
    - samkriss: "Post Title" (timeout)
    - othersub: "Another Post" (navigation error)
  ```

#### 6. Handle edge cases
- If a post is paywalled and the cookies don't grant access, the page will likely show a truncated post with a paywall banner. Don't try to detect this — just save whatever renders. The user can check manually.
- If `page.pdf()` or navigation fails for a specific post, log the error and continue to the next post. Print a summary of failures at the end.
- Sanitize filenames: remove characters not safe for filesystems (`/ \ : * ? " < > |`), and truncate overly long titles to ~100 chars.

### Project structure

```
substack-downloader/
├── INSTRUCTIONS.md       # this file
├── download.py           # main script (single file is fine)
├── requirements.txt      # playwright, browser-cookie3
└── downloads/            # created at runtime
    └── samkriss/
        ├── 2024-01-15 - Some Post.pdf
        └── ...
```

### Setup (document in a README.md)
```bash
pip install -r requirements.txt
playwright install chromium
```

### requirements.txt
```
playwright
browser-cookie3
requests
ebooklib
beautifulsoup4
```

## Important notes

- **Single file implementation preferred.** Keep it in one `download.py` unless complexity demands otherwise.
- **No over-engineering.** No database, no config files, no async unless needed. This is a simple scraper.
- **Print clearly to stdout.** The user should see what's happening at every step: how many posts found, download progress, any errors.
- **Cookies note for macOS:** `browser-cookie3` may require that Chrome is fully quit (not just backgrounded) to read the cookie database. Document this in the README.
- **Do not hardcode any credentials or tokens.**

## Future ideas (do NOT implement now)
- Incremental sync (only download new posts since last run, rather than overwrite)
- Markdown output format
- Bundling an entire publication into a single EPUB (like a book)
