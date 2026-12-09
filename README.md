# Archive Downloader (ZIP / RAR / 7z / TAR)

A lightweight Python desktop and CLI tool for downloading `.zip`, `.rar`, `.7z`, and `.tar*` archives from the internet into your computer.

## Features

- **Desktop GUI & CLI** (`tkinter` GUI + `argparse` command-line interface)
- **Multi-format support**: `.zip` & `.tar*` (built-in `zipfile`/`tarfile`), `.rar` (`UnRAR.exe` or `7z.exe`), and `.7z` (`7z.exe`)
- **Batch & multi-part downloads (60–100+ parts)**: paste URLs (one per line) or load a `.txt` file (`Load .txt...` / `-f urls.txt`). Downloads run in parallel (default `4` workers), show live combined speed & ETA, skip already-downloaded valid parts (`--skip-existing`), and let you retry only failed links (`Retry Failed`).
- **Byte-level HTTP Range resume**: resumes interrupted large downloads from `.part` files when the server supports `Range` requests
- **Password support**: optional archive password (`-p` / GUI password field) for verification and extraction
- **HTML landing-page link resolution**: resolves direct download links from plain HTML/JS landing pages (`<a href>`, `window.open`, meta refresh)
- **Browser-assisted CAPTCHA queue (`Browser assist on CAPTCHA`)**: when a link requires human verification (CAPTCHA / Cloudflare), the GUI opens each challenged link **one by one** in your default browser, waits for your browser download to finish in `Downloads`, moves it into your destination folder, and opens the next link automatically (or lets you click `Skip Link`)
- **Session cookies & local verification**: supports Netscape `cookies.txt` (`--cookie-file`) and `--header`, plus a `Verify & Extract Local...` button in the GUI

## Usage

### Desktop GUI

```powershell
python downloader.py
```

### Command Line (CLI)

```powershell
python downloader.py -f urls.txt --skip-existing --extract --verify -w 4
```

Useful flags:

- `-o, --output <folder>`: destination folder (defaults to `Downloads`)
- `-f, --file <path>`: read URLs (one per line) from a text file
- `-w, --workers <n>`: parallel downloads in batch mode (default `4`)
- `-x, --extract`: extract the archive after downloading
- `--verify`: run a full integrity check
- `-p, --password <pwd>`: password for encrypted archives
- `--cookie-file <path>`: Netscape `cookies.txt` file
- `--header "Key: Value"`: extra HTTP header (repeatable)
- `--skip-existing`: skip valid archives already present in the destination folder
- `--no-resume`: disable HTTP `Range` resume
- `--overwrite`: overwrite existing files instead of auto-numbering

## Running Tests

```powershell
python -m unittest test_downloader.py -v
```
