"""Core archive downloader (ZIP, RAR, 7z, TAR) with resume, parallel batching, and safe extraction."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser
from http.cookiejar import MozillaCookieJar
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from typing import Callable, Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
import zipfile

CHUNK_SIZE = 64 * 1024  # 64 KiB
DEFAULT_TIMEOUT = 30
DEFAULT_WORKERS = 4
DEFAULT_RETRIES = 2
MAX_HTML_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_HTML_HOPS = 2
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SUPPORTED_EXTENSIONS = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tgz",
    ".txz",
    ".tbz2",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
)
RAR4_MAGIC = b"Rar!\x1a\x07\x00"
RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
SEVEN_Z_MAGIC = b"7z\xbc\xaf\x27\x1c"
MULTIPART_RAR_RE = re.compile(r"^(?P<prefix>.+)\.part(?P<part>\d+)\.rar$", re.IGNORECASE)
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)

ArchiveKind = Literal["zip", "rar", "7z", "tar"]


class DownloadError(Exception):
    """Raised when downloading, validating, or extracting an archive fails."""


class DownloadCancelled(DownloadError):
    """Raised when a download is cancelled by the user."""


class ChallengeRequiredError(DownloadError):
    """Raised when a page requires human verification (CAPTCHA / anti-bot gate) in a browser."""

    def __init__(self, url: str, message: Optional[str] = None) -> None:
        self.url = url
        super().__init__(
            message
            or "Page is gated by a CAPTCHA or anti-bot check; please complete it in your browser."
        )


@dataclass
class DownloadProgress:
    """Progress snapshot passed to single-file progress callbacks."""

    bytes_downloaded: int
    total_bytes: Optional[int]
    speed_bps: float

    @property
    def percent(self) -> Optional[float]:
        if self.total_bytes and self.total_bytes > 0:
            return min(100.0, (self.bytes_downloaded / self.total_bytes) * 100.0)
        return None


@dataclass
class BatchProgress:
    """Aggregate progress snapshot across all workers in a batch."""

    completed_files: int
    total_files: int
    bytes_downloaded: int
    total_bytes: Optional[int]
    speed_bps: float
    eta_seconds: Optional[float]


@dataclass
class DownloadResult:
    """Result returned after a successful archive download."""

    url: str
    zip_path: Path
    bytes_downloaded: int
    archive_kind: ArchiveKind = "zip"
    extracted_dir: Optional[Path] = None
    skipped: bool = False
    resumed: bool = False


@dataclass
class BatchItemStatus:
    """Status update emitted while processing a batch of URLs."""

    index: int
    total: int
    completed: int
    url: str
    state: Literal["downloading", "verifying", "extracting", "done", "skipped", "failed"]
    message: str = ""


@dataclass
class BatchDownloadResult:
    """Summary returned after a batch download finishes."""

    succeeded: list[DownloadResult]
    failed: list[tuple[str, str]]
    extracted_dirs: list[Path]
    challenged_urls: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.challenged_urls is None:
            self.challenged_urls = []


ProgressCallback = Callable[[DownloadProgress], None]
BatchProgressCallback = Callable[[BatchProgress], None]
BatchItemCallback = Callable[[BatchItemStatus], None]

_PATH_LOCK = threading.Lock()


def parse_urls(raw_text: str) -> list[str]:
    """Parse one-per-line URLs from text, ignoring blank lines and leading # comments."""
    urls: list[str] = []
    seen: set[str] = set()
    for line in raw_text.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def default_downloads_dir() -> Path:
    """Return the user's Downloads directory (falling back to home)."""
    downloads = Path.home() / "Downloads"
    return downloads if downloads.exists() else Path.home()


def validate_url(url: str) -> str:
    """Validate that the URL is an HTTP or HTTPS URL."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise DownloadError(f"Invalid URL (must start with http:// or https://): {url!r}")
    return cleaned


def _sanitize_filename(name: str, default_ext: Optional[str] = None) -> str:
    """Sanitize a filename for Windows/macOS/Linux filesystems."""
    base = Path(name.strip()).name
    base = INVALID_FILENAME_CHARS.sub("_", base).strip(". ")
    if not base:
        base = f"download{default_ext or '.zip'}"
    lower = base.lower()
    if not lower.endswith(SUPPORTED_EXTENSIONS) and default_ext:
        base = f"{base}{default_ext}"
    return base


def _filename_from_headers(headers: Message, url: str) -> str:
    """Determine a safe filename from Content-Disposition or the URL path."""
    content_disp = headers.get("Content-Disposition")
    if content_disp:
        msg = Message()
        msg["content-disposition"] = content_disp
        filename = msg.get_filename()
        if filename:
            return _sanitize_filename(unquote(filename))

    url_parsed = urlparse(url)
    candidate = unquote(Path(url_parsed.path).name)
    if candidate and candidate.lower().endswith(SUPPORTED_EXTENSIONS):
        return _sanitize_filename(candidate)

    fragment = unquote(Path(url_parsed.fragment).name) if url_parsed.fragment else ""
    if fragment and fragment.lower().endswith(SUPPORTED_EXTENSIONS):
        return _sanitize_filename(fragment)

    if candidate:
        return _sanitize_filename(candidate)
    return "download"


_BOT_GATE_MARKERS = (
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
    "challenges.cloudflare.com",
    "just a moment...",
    "verify you are human",
)
_WINDOW_OPEN_RE = re.compile(
    r"""(?:window\.open|location\.href\s*=|window\.location\s*=)\s*\(?\s*['"]([^'"]+)['"]""",
    re.IGNORECASE,
)
_META_REFRESH_RE = re.compile(
    r"""<meta[^>]+http-equiv\s*=\s*['"]?refresh['"]?[^>]+content\s*=\s*['"][^'"]*url\s*=\s*([^'">\s]+)""",
    re.IGNORECASE,
)
_SKIP_LINK_PATHS = ("/login", "/terms", "/privacy", "/help", "/contact", "/report", "/speed")


class _DownloadLinkHTMLParser(HTMLParser):
    """Collect candidate download links from <a> and <form> tags in an HTML page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._current_href: Optional[str] = None
        self._current_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self._current_href = href
                self._current_text = []
                onclick = attr_map.get("onclick", "")
                for match in _WINDOW_OPEN_RE.findall(onclick):
                    self.links.append((match.strip(), "onclick"))
        elif tag.lower() == "form":
            action = attr_map.get("action", "").strip()
            method = attr_map.get("method", "get").strip().lower()
            if action and method == "get":
                self.links.append((action, "form"))

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._current_href is not None:
            text = " ".join(self._current_text).strip()
            self.links.append((self._current_href, text))
            self._current_href = None
            self._current_text = []


def _score_candidate_url(candidate_url: str, label: str, page_host: str) -> int:
    """Rank candidate URLs extracted from an HTML landing page."""
    parsed = urlparse(candidate_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return -100
    path_lower = parsed.path.lower()
    if any(path_lower.startswith(skip) for skip in _SKIP_LINK_PATHS):
        return -50

    score = 0
    if parsed.netloc.lower() == page_host.lower():
        score += 20
    if path_lower.endswith(SUPPORTED_EXTENSIONS):
        score += 40
    if "/dl/" in path_lower or "download" in path_lower:
        score += 25
    if "download" in label.lower() or label == "onclick":
        score += 15
    return score


def _resolve_html_download_url(html_text: str, page_url: str) -> Optional[str]:
    """Extract a direct download URL from an HTML landing page, or raise on bot/CAPTCHA gates."""
    lowered = html_text.lower()
    if any(marker in lowered for marker in _BOT_GATE_MARKERS):
        raise ChallengeRequiredError(page_url)

    page_host = urlparse(page_url).netloc
    candidates: list[tuple[str, str]] = []

    for match in _WINDOW_OPEN_RE.findall(html_text):
        candidates.append((match.strip(), "onclick"))

    parser = _DownloadLinkHTMLParser()
    parser.feed(html_text)
    candidates.extend(parser.links)

    for match in _META_REFRESH_RE.findall(html_text):
        candidates.append((match.strip(), "meta"))

    best_url: Optional[str] = None
    best_score = 0
    for raw_link, label in candidates:
        if not raw_link or raw_link.startswith(("#", "javascript:", "mailto:")):
            continue
        absolute = urljoin(page_url, raw_link)
        score = _score_candidate_url(absolute, label, page_host)
        if score > best_score:
            best_score = score
            best_url = absolute

    return best_url


def _strip_archive_suffix(path: Path) -> Path:
    """Strip compound (.tar.gz) or single (.zip/.rar/.7z) archive extensions."""
    lower = path.name.lower()
    for ext in SUPPORTED_EXTENSIONS:
        if lower.endswith(ext):
            return path.with_name(path.name[: -len(ext)])
    return path.with_suffix("")


def _unique_path(path: Path) -> Path:
    """Return a non-colliding path by appending ' (N)' before the suffix if needed."""
    if not path.exists():
        return path
    lower = path.name.lower()
    suffix = path.suffix
    stem = path.stem
    for ext in SUPPORTED_EXTENSIONS:
        if lower.endswith(ext):
            suffix = path.name[-len(ext) :]
            stem = path.name[: -len(ext)]
            break
    parent = path.parent
    counter = 1
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def detect_archive_kind(file_path: Path) -> Optional[ArchiveKind]:
    """Detect whether file_path is a valid ZIP, RAR, 7z, or TAR archive by signature."""
    if zipfile.is_zipfile(file_path):
        return "zip"
    try:
        with open(file_path, "rb") as handle:
            header = handle.read(8)
    except OSError:
        return None
    if header.startswith(RAR5_MAGIC) or header.startswith(RAR4_MAGIC):
        return "rar"
    if header.startswith(SEVEN_Z_MAGIC):
        return "7z"
    if tarfile.is_tarfile(file_path):
        return "tar"
    return None


def _find_unrar() -> Optional[str]:
    for candidate in (
        shutil.which("unrar"),
        shutil.which("UnRAR"),
        r"C:\Program Files\WinRAR\UnRAR.exe",
        r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def _find_7z() -> Optional[str]:
    for candidate in (
        shutil.which("7z"),
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def _find_rar_tool() -> tuple[str, str]:
    """Locate UnRAR or 7-Zip on the system, returning (tool_kind, executable_path)."""
    unrar = _find_unrar()
    if unrar:
        return ("unrar", unrar)
    seven_z = _find_7z()
    if seven_z:
        return ("7z", seven_z)
    raise DownloadError(
        "RAR support for verification/extraction requires WinRAR (UnRAR.exe) or 7-Zip (7z.exe)."
    )


def _run_tool(cmd: list[str], error_prefix: str) -> str:
    """Run an external archive tool without flashing a console window on Windows."""
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, **kwargs)  # type: ignore[arg-type]
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DownloadError(f"{error_prefix}: {detail or f'exit code {proc.returncode}'}")
    return proc.stdout


def _verify_rar_integrity(rar_path: Path, password: Optional[str] = None) -> None:
    """Test RAR archive integrity using UnRAR or 7-Zip."""
    tool_kind, exe = _find_rar_tool()
    pwd_flag = f"-p{password}" if password else ("-p-" if tool_kind == "unrar" else "-p")
    _run_tool([exe, "t", pwd_flag, "-y", str(rar_path)], "RAR integrity check failed")


def _verify_7z_integrity(seven_z_path: Path, password: Optional[str] = None) -> None:
    """Test 7z archive integrity using 7z.exe."""
    exe = _find_7z()
    if not exe:
        raise DownloadError("7z verification/extraction requires 7-Zip (7z.exe).")
    pwd_flag = f"-p{password}" if password else "-p"
    _run_tool([exe, "t", pwd_flag, "-y", str(seven_z_path)], "7z integrity check failed")


def _verify_tar_integrity(tar_path: Path) -> None:
    """Verify a TAR (or .tar.gz/.tar.xz/.tar.bz2) stream can be read cleanly."""
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            for member in tf:
                if member.isfile():
                    stream = tf.extractfile(member)
                    if stream is not None:
                        while stream.read(CHUNK_SIZE):
                            pass
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise DownloadError(f"TAR integrity check failed: {exc}") from exc


def _verify_archive_integrity(
    archive_path: Path, archive_kind: ArchiveKind, password: Optional[str] = None
) -> None:
    if archive_kind == "zip":
        pwd_bytes = password.encode("utf-8") if password else None
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                if pwd_bytes:
                    zf.setpassword(pwd_bytes)
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise DownloadError(f"Corrupt ZIP entry detected: {bad_member}")
        except RuntimeError as exc:
            raise DownloadError(f"ZIP integrity check failed: {exc}") from exc
    elif archive_kind == "rar":
        _verify_rar_integrity(archive_path, password=password)
    elif archive_kind == "7z":
        _verify_7z_integrity(archive_path, password=password)
    elif archive_kind == "tar":
        _verify_tar_integrity(archive_path)


def _assert_safe_member(target_dir: Path, entry_name: str, kind_label: str) -> None:
    member_path = (target_dir / entry_name).resolve()
    if member_path != target_dir and target_dir not in member_path.parents:
        raise DownloadError(
            f"Blocked unsafe {kind_label} entry outside target directory: {entry_name}"
        )


def safe_extract_zip(
    zip_path: Path, target_dir: Path, password: Optional[str] = None
) -> Path:
    """Extract a ZIP archive into target_dir while blocking Zip Slip path traversal."""
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    pwd_bytes = password.encode("utf-8") if password else None

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                _assert_safe_member(target_dir, member.filename, "ZIP")
            zf.extractall(target_dir, pwd=pwd_bytes)
    except RuntimeError as exc:
        raise DownloadError(f"Failed to extract ZIP archive: {exc}") from exc

    return target_dir


def safe_extract_rar(
    rar_path: Path, target_dir: Path, password: Optional[str] = None
) -> Path:
    """Extract a RAR archive into target_dir after checking entries for path traversal."""
    tool_kind, exe = _find_rar_tool()
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    if tool_kind == "unrar":
        pwd_flag = f"-p{password}" if password else "-p-"
        listing = _run_tool([exe, "lb", pwd_flag, str(rar_path)], "Failed to inspect RAR archive")
        for line in listing.splitlines():
            entry = line.strip()
            if entry:
                _assert_safe_member(target_dir, entry, "RAR")
        _run_tool(
            [exe, "x", "-o+", pwd_flag, "-y", str(rar_path), f"{target_dir}{os.sep}"],
            "Failed to extract RAR archive",
        )
    else:
        pwd_flag = f"-p{password}" if password else "-p"
        _run_tool(
            [exe, "x", "-aoa", pwd_flag, "-y", f"-o{target_dir}", str(rar_path)],
            "Failed to extract RAR archive",
        )

    return target_dir


def safe_extract_7z(
    seven_z_path: Path, target_dir: Path, password: Optional[str] = None
) -> Path:
    """Extract a 7z archive into target_dir using 7z.exe with path-traversal checks."""
    exe = _find_7z()
    if not exe:
        raise DownloadError("7z extraction requires 7-Zip (7z.exe).")
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    pwd_flag = f"-p{password}" if password else "-p"

    listing = _run_tool([exe, "l", "-slt", pwd_flag, str(seven_z_path)], "Failed to inspect 7z")
    for line in listing.splitlines():
        if line.startswith("Path = "):
            entry = line[7:].strip()
            if entry and entry != str(seven_z_path):
                _assert_safe_member(target_dir, entry, "7z")

    _run_tool(
        [exe, "x", "-aoa", pwd_flag, "-y", f"-o{target_dir}", str(seven_z_path)],
        "Failed to extract 7z archive",
    )
    return target_dir


def safe_extract_tar(tar_path: Path, target_dir: Path) -> Path:
    """Extract a TAR archive into target_dir while blocking path traversal."""
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(tar_path, "r:*") as tf:
            members = tf.getmembers()
            for member in members:
                _assert_safe_member(target_dir, member.name, "TAR")
            tf.extractall(target_dir, members=members, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise DownloadError(f"Failed to extract TAR archive: {exc}") from exc

    return target_dir


def safe_extract_archive(
    archive_path: Path, target_dir: Path, password: Optional[str] = None
) -> Path:
    """Extract a ZIP, RAR, 7z, or TAR archive into target_dir."""
    kind = detect_archive_kind(archive_path)
    if kind == "zip":
        return safe_extract_zip(archive_path, target_dir, password=password)
    if kind == "rar":
        return safe_extract_rar(archive_path, target_dir, password=password)
    if kind == "7z":
        return safe_extract_7z(archive_path, target_dir, password=password)
    if kind == "tar":
        return safe_extract_tar(archive_path, target_dir)
    raise DownloadError(f"Unsupported or invalid archive: {archive_path}")


def verify_and_extract_local(
    archive_path: Path,
    verify_crc: bool = True,
    extract: bool = True,
    overwrite: bool = False,
    password: Optional[str] = None,
) -> Optional[Path]:
    """Verify and/or extract a local archive (including multi-part RARs)."""
    kind = detect_archive_kind(archive_path)
    if kind is None:
        raise DownloadError(f"Not a valid ZIP, RAR, 7z, or TAR archive: {archive_path}")

    if verify_crc:
        _verify_archive_integrity(archive_path, kind, password=password)

    if not extract:
        return None

    match = MULTIPART_RAR_RE.match(archive_path.name)
    if kind == "rar" and match:
        target = archive_path.parent / match.group("prefix")
    else:
        target = _strip_archive_suffix(archive_path)
    if not overwrite:
        target = _unique_path(target)
    return safe_extract_archive(archive_path, target, password=password)


def _is_retryable_http(code: int) -> bool:
    return code in (408, 429) or 500 <= code < 600


def _parse_total_bytes(headers: Message, existing_offset: int, status: int) -> Optional[int]:
    if status == 206:
        content_range = headers.get("Content-Range", "")
        match = CONTENT_RANGE_RE.match(content_range.strip())
        if match and match.group(3) != "*":
            return int(match.group(3))
    cl_raw = headers.get("Content-Length")
    if cl_raw and cl_raw.isdigit():
        return int(cl_raw) + (existing_offset if status == 206 else 0)
    return None


def _build_url_opener(cookie_file: Optional[Path | str]):
    if not cookie_file:
        return urlopen
    jar = MozillaCookieJar(str(cookie_file))
    jar.load(ignore_discard=True, ignore_expires=True)
    opener = build_opener(HTTPCookieProcessor(jar))
    return opener.open


def snapshot_archive_files(watch_dirs: list[Path]) -> dict[Path, tuple[int, float]]:
    """Record existing archive files and their (size, mtime) in watch_dirs."""
    snapshot: dict[Path, tuple[int, float]] = {}
    for folder in watch_dirs:
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if not entry.is_file():
                continue
            if entry.name.lower().endswith(SUPPORTED_EXTENSIONS):
                try:
                    stat = entry.stat()
                    snapshot[entry.resolve()] = (stat.st_size, stat.st_mtime)
                except OSError:
                    pass
    return snapshot


def wait_for_new_archive(
    watch_dirs: list[Path],
    baseline: dict[Path, tuple[int, float]],
    cancel_event: threading.Event,
    skip_event: Optional[threading.Event] = None,
    poll_interval: float = 0.5,
) -> Optional[Path]:
    """Wait until a new, complete archive file appears in watch_dirs, or return None if skipped."""
    last_sizes: dict[Path, int] = {}
    while not cancel_event.is_set():
        if skip_event is not None and skip_event.is_set():
            return None

        for folder in watch_dirs:
            if not folder.is_dir():
                continue
            for entry in folder.iterdir():
                if not entry.is_file():
                    continue
                lower = entry.name.lower()
                if lower.endswith((".crdownload", ".part", ".tmp", ".opdownload")):
                    continue
                if not lower.endswith(SUPPORTED_EXTENSIONS):
                    continue
                resolved = entry.resolve()
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                prev = baseline.get(resolved)
                if prev is not None and prev == (stat.st_size, stat.st_mtime):
                    continue
                if stat.st_size == 0:
                    continue
                if last_sizes.get(resolved) == stat.st_size and detect_archive_kind(resolved) is not None:
                    return resolved
                last_sizes[resolved] = stat.st_size

        time.sleep(poll_interval)
    raise DownloadCancelled("Download cancelled by user.")


def download_archive(
    url: str,
    dest_dir: Optional[Path | str] = None,
    filename: Optional[str] = None,
    overwrite: bool = False,
    skip_existing: bool = False,
    resume: bool = True,
    extract: bool = False,
    verify_crc: bool = False,
    password: Optional[str] = None,
    cookie_file: Optional[Path | str] = None,
    extra_headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> DownloadResult:
    """Download an archive from url into dest_dir with optional Range resume, validation, and extraction."""
    clean_url = validate_url(url)
    original_url = clean_url
    output_dir = Path(dest_dir) if dest_dir else default_downloads_dir()
    output_dir.mkdir(parents=True, exist_ok=True)
    open_url = _build_url_opener(cookie_file)

    last_error: Optional[DownloadError] = None
    max_attempts = max(1, retries + 1)
    network_attempt = 0
    visited_html_urls: set[str] = set()
    html_hops = 0

    while network_attempt < max_attempts:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("Download cancelled by user.")

        # Determine provisional .part path for Range resume when filename is already known.
        provisional_name = (
            _sanitize_filename(filename)
            if filename
            else _filename_from_headers(Message(), clean_url)
        )
        if not filename and not provisional_name.lower().endswith(SUPPORTED_EXTENSIONS):
            orig_name = _filename_from_headers(Message(), original_url)
            if orig_name.lower().endswith(SUPPORTED_EXTENSIONS):
                provisional_name = orig_name

        resume_part_path = output_dir / f".{provisional_name}.part"
        existing_offset = 0
        if resume and not overwrite and resume_part_path.is_file():
            existing_offset = resume_part_path.stat().st_size

        headers: dict[str, str] = {
            "User-Agent": USER_AGENT,
            "Referer": original_url,
        }
        if extra_headers:
            headers.update(extra_headers)
        if existing_offset > 0:
            headers["Range"] = f"bytes={existing_offset}-"

        request = Request(clean_url, headers=headers)
        try:
            response = open_url(request, timeout=timeout)
        except HTTPError as exc:
            if exc.code == 416 and existing_offset > 0:
                resume_part_path.unlink(missing_ok=True)
                continue
            if exc.code in (403, 503):
                try:
                    err_body = exc.read(MAX_HTML_BYTES).decode("utf-8", errors="replace").lower()
                except OSError:
                    err_body = ""
                finally:
                    exc.close()
                if any(marker in err_body for marker in _BOT_GATE_MARKERS):
                    raise ChallengeRequiredError(original_url) from exc
            exc.close()
            err = DownloadError(f"Server returned HTTP {exc.code}: {exc.reason}")
            network_attempt += 1
            if _is_retryable_http(exc.code) and network_attempt < max_attempts:
                last_error = err
                time.sleep(min(2 ** (network_attempt - 1), 5))
                continue
            raise err from exc
        except (URLError, OSError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            err = DownloadError(f"Network error: {reason}")
            network_attempt += 1
            if network_attempt < max_attempts:
                last_error = err
                time.sleep(min(2 ** (network_attempt - 1), 5))
                continue
            raise err from exc

        with response:
            status_code = getattr(response, "status", 200)
            content_type = (response.headers.get("Content-Type") or "").lower()
            effective_url = response.geturl() or clean_url

            if "text/html" in content_type or "application/xhtml+xml" in content_type:
                html_bytes = response.read(MAX_HTML_BYTES)
                html_text = html_bytes.decode("utf-8", errors="replace")
                if html_hops >= MAX_HTML_HOPS:
                    raise DownloadError(
                        "Page returned HTML instead of an archive file (too many redirects)."
                    )
                next_url = _resolve_html_download_url(html_text, effective_url)
                if not next_url or next_url in visited_html_urls:
                    raise DownloadError(
                        "Could not find a direct download link on the HTML page."
                    )
                visited_html_urls.add(clean_url)
                clean_url = next_url
                html_hops += 1
                continue

            resolved_name = (
                _sanitize_filename(filename)
                if filename
                else _filename_from_headers(response.headers, effective_url)
            )
            if not filename and not resolved_name.lower().endswith(SUPPORTED_EXTENSIONS):
                orig_fragment_name = _filename_from_headers(response.headers, original_url)
                if orig_fragment_name.lower().endswith(SUPPORTED_EXTENSIONS):
                    resolved_name = orig_fragment_name

            if skip_existing and resolved_name.lower().endswith(SUPPORTED_EXTENSIONS):
                existing_candidate = output_dir / resolved_name
                if existing_candidate.is_file():
                    existing_kind = detect_archive_kind(existing_candidate)
                    if existing_kind is not None:
                        return DownloadResult(
                            url=clean_url,
                            zip_path=existing_candidate,
                            bytes_downloaded=existing_candidate.stat().st_size,
                            archive_kind=existing_kind,
                            skipped=True,
                        )

            resumed_transfer = status_code == 206 and existing_offset > 0
            part_path = output_dir / f".{resolved_name}.part"
            if resumed_transfer and part_path != resume_part_path and resume_part_path.is_file():
                shutil.move(str(resume_part_path), str(part_path))

            total_bytes = _parse_total_bytes(response.headers, existing_offset, status_code)
            bytes_downloaded = existing_offset if resumed_transfer else 0
            session_bytes = 0
            start_time = time.monotonic()
            file_mode = "ab" if resumed_transfer else "wb"

            try:
                with open(part_path, file_mode) as handle:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise DownloadCancelled("Download cancelled by user.")

                        chunk = response.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        handle.write(chunk)
                        chunk_len = len(chunk)
                        bytes_downloaded += chunk_len
                        session_bytes += chunk_len

                        if progress_callback is not None:
                            elapsed = max(time.monotonic() - start_time, 1e-6)
                            progress_callback(
                                DownloadProgress(
                                    bytes_downloaded=bytes_downloaded,
                                    total_bytes=total_bytes,
                                    speed_bps=session_bytes / elapsed,
                                )
                            )

                archive_kind = detect_archive_kind(part_path)
                if archive_kind is None:
                    part_path.unlink(missing_ok=True)
                    raise DownloadError(
                        "Downloaded file is not a valid ZIP, RAR, 7z, or TAR archive."
                    )

                if not resolved_name.lower().endswith(SUPPORTED_EXTENSIONS):
                    resolved_name = f"{resolved_name}.{archive_kind}"

                with _PATH_LOCK:
                    final_path = output_dir / resolved_name
                    if skip_existing and final_path.is_file() and detect_archive_kind(final_path):
                        part_path.unlink(missing_ok=True)
                        return DownloadResult(
                            url=clean_url,
                            zip_path=final_path,
                            bytes_downloaded=final_path.stat().st_size,
                            archive_kind=archive_kind,
                            skipped=True,
                        )
                    if not overwrite:
                        final_path = _unique_path(final_path)
                    if final_path.exists() and overwrite:
                        final_path.unlink()
                    shutil.move(str(part_path), str(final_path))
            except DownloadCancelled:
                if not resume:
                    part_path.unlink(missing_ok=True)
                raise
            except (URLError, OSError) as exc:
                if not resume:
                    part_path.unlink(missing_ok=True)
                err = DownloadError(f"Download interrupted: {exc}")
                network_attempt += 1
                if network_attempt < max_attempts:
                    last_error = err
                    time.sleep(min(2 ** (network_attempt - 1), 5))
                    continue
                raise err from exc

        if verify_crc:
            _verify_archive_integrity(final_path, archive_kind, password=password)

        extracted_dir: Optional[Path] = None
        if extract:
            extract_target = _strip_archive_suffix(final_path)
            if not overwrite:
                extract_target = _unique_path(extract_target)
            extracted_dir = safe_extract_archive(final_path, extract_target, password=password)

        return DownloadResult(
            url=clean_url,
            zip_path=final_path,
            bytes_downloaded=bytes_downloaded,
            archive_kind=archive_kind,
            extracted_dir=extracted_dir,
            resumed=resumed_transfer,
        )

    assert last_error is not None
    raise last_error


def download_zip(
    url: str,
    dest_dir: Optional[Path | str] = None,
    filename: Optional[str] = None,
    overwrite: bool = False,
    extract: bool = False,
    verify_crc: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> DownloadResult:
    """Backward-compatible alias for download_archive."""
    return download_archive(
        url=url,
        dest_dir=dest_dir,
        filename=filename,
        overwrite=overwrite,
        extract=extract,
        verify_crc=verify_crc,
        timeout=timeout,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
    )


def download_batch(
    urls: list[str],
    dest_dir: Optional[Path | str] = None,
    overwrite: bool = False,
    skip_existing: bool = False,
    resume: bool = True,
    extract: bool = False,
    verify_crc: bool = False,
    password: Optional[str] = None,
    cookie_file: Optional[Path | str] = None,
    extra_headers: Optional[dict[str, str]] = None,
    defer_multipart: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    max_workers: int = DEFAULT_WORKERS,
    progress_callback: Optional[ProgressCallback] = None,
    batch_progress_callback: Optional[BatchProgressCallback] = None,
    item_callback: Optional[BatchItemCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> BatchDownloadResult:
    """Download multiple archive URLs in parallel, reporting aggregate speed/ETA and handling multi-part RARs."""
    succeeded: list[DownloadResult] = []
    failed: list[tuple[str, str]] = []
    challenged_urls: list[str] = []
    extracted_dirs: list[Path] = []
    multipart_groups: dict[str, list[tuple[int, Path]]] = {}
    total = len(urls)
    if total == 0:
        return BatchDownloadResult(
            succeeded=succeeded,
            failed=failed,
            extracted_dirs=extracted_dirs,
            challenged_urls=challenged_urls,
        )

    state_lock = threading.Lock()
    completed_count = 0
    worker_count = max(1, min(max_workers, total))
    worker_progress: dict[int, tuple[int, Optional[int]]] = {}
    batch_start = time.monotonic()
    last_emit = 0.0

    def _emit_batch_progress(force: bool = False) -> None:
        nonlocal last_emit
        if batch_progress_callback is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 0.1:
            return
        last_emit = now

        downloaded_sum = sum(item[0] for item in worker_progress.values())
        known_totals = [item[1] for item in worker_progress.values() if item[1] is not None]
        total_sum = sum(known_totals) if len(known_totals) == total else None

        elapsed = max(now - batch_start, 1e-6)
        speed_bps = downloaded_sum / elapsed
        eta: Optional[float] = None
        if speed_bps > 0:
            if total_sum is not None and total_sum > downloaded_sum:
                eta = (total_sum - downloaded_sum) / speed_bps
            elif completed_count > 0 and completed_count < total:
                avg_per_file = elapsed / completed_count
                eta = avg_per_file * (total - completed_count)

        batch_progress_callback(
            BatchProgress(
                completed_files=completed_count,
                total_files=total,
                bytes_downloaded=downloaded_sum,
                total_bytes=total_sum,
                speed_bps=speed_bps,
                eta_seconds=eta,
            )
        )

    def process_one(idx: int, url: str) -> None:
        nonlocal completed_count
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("Download cancelled by user.")

        def on_worker_progress(prog: DownloadProgress) -> None:
            with state_lock:
                worker_progress[idx] = (prog.bytes_downloaded, prog.total_bytes)
                _emit_batch_progress(force=False)
            if progress_callback is not None and total == 1:
                progress_callback(prog)

        if item_callback is not None:
            with state_lock:
                item_callback(
                    BatchItemStatus(
                        index=idx,
                        total=total,
                        completed=completed_count,
                        url=url,
                        state="downloading",
                        message=f"Downloading {idx} of {total}...",
                    )
                )

        try:
            result = download_archive(
                url=url,
                dest_dir=dest_dir,
                overwrite=overwrite,
                skip_existing=skip_existing,
                resume=resume,
                extract=False,
                verify_crc=False,
                password=password,
                cookie_file=cookie_file,
                extra_headers=extra_headers,
                timeout=timeout,
                retries=retries,
                progress_callback=on_worker_progress,
                cancel_event=cancel_event,
            )

            with state_lock:
                worker_progress[idx] = (result.bytes_downloaded, result.bytes_downloaded)

            match = MULTIPART_RAR_RE.match(result.zip_path.name)
            if result.archive_kind == "rar" and match:
                group_key = str(result.zip_path.parent / match.group("prefix")).lower()
                with state_lock:
                    multipart_groups.setdefault(group_key, []).append(
                        (int(match.group("part")), result.zip_path)
                    )
            else:
                if verify_crc:
                    if item_callback is not None:
                        with state_lock:
                            item_callback(
                                BatchItemStatus(
                                    index=idx,
                                    total=total,
                                    completed=completed_count,
                                    url=url,
                                    state="verifying",
                                    message=f"Verifying {result.zip_path.name}...",
                                )
                            )
                    _verify_archive_integrity(
                        result.zip_path, result.archive_kind, password=password
                    )

                if extract:
                    if item_callback is not None:
                        with state_lock:
                            item_callback(
                                BatchItemStatus(
                                    index=idx,
                                    total=total,
                                    completed=completed_count,
                                    url=url,
                                    state="extracting",
                                    message=f"Extracting {result.zip_path.name}...",
                                )
                            )
                    with _PATH_LOCK:
                        extract_target = _strip_archive_suffix(result.zip_path)
                        if not overwrite:
                            extract_target = _unique_path(extract_target)
                    result.extracted_dir = safe_extract_archive(
                        result.zip_path, extract_target, password=password
                    )
                    with state_lock:
                        extracted_dirs.append(result.extracted_dir)

            with state_lock:
                succeeded.append(result)
                completed_count += 1
                done_so_far = completed_count
                _emit_batch_progress(force=True)

            if item_callback is not None:
                state_name: Literal["done", "skipped"] = "skipped" if result.skipped else "done"
                if result.skipped:
                    verb = "Skipped existing"
                elif result.resumed:
                    verb = "Resumed & saved"
                else:
                    verb = "Saved"
                with state_lock:
                    item_callback(
                        BatchItemStatus(
                            index=idx,
                            total=total,
                            completed=done_so_far,
                            url=url,
                            state=state_name,
                            message=f"{verb} {result.zip_path.name}",
                        )
                    )
        except DownloadCancelled:
            raise
        except ChallengeRequiredError as exc:
            with state_lock:
                challenged_urls.append(url)
                failed.append((url, str(exc)))
                completed_count += 1
                done_so_far = completed_count
                _emit_batch_progress(force=True)
            if item_callback is not None:
                with state_lock:
                    item_callback(
                        BatchItemStatus(
                            index=idx,
                            total=total,
                            completed=done_so_far,
                            url=url,
                            state="failed",
                            message=str(exc),
                        )
                    )
        except DownloadError as exc:
            with state_lock:
                failed.append((url, str(exc)))
                completed_count += 1
                done_so_far = completed_count
                _emit_batch_progress(force=True)
            if item_callback is not None:
                with state_lock:
                    item_callback(
                        BatchItemStatus(
                            index=idx,
                            total=total,
                            completed=done_so_far,
                            url=url,
                            state="failed",
                            message=str(exc),
                        )
                    )

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [
            executor.submit(process_one, idx, url)
            for idx, url in enumerate(urls, start=1)
        ]
        for future in as_completed(futures):
            future.result()

    for parts in multipart_groups.values():
        if not defer_multipart:
            break
        parts.sort(key=lambda item: item[0])
        first_part = parts[0][1]
        try:
            if verify_crc:
                if item_callback is not None:
                    item_callback(
                        BatchItemStatus(
                            index=total,
                            total=total,
                            completed=completed_count,
                            url=str(first_part),
                            state="verifying",
                            message=f"Verifying multi-part RAR ({first_part.name})...",
                        )
                    )
                _verify_rar_integrity(first_part, password=password)

            if extract:
                if item_callback is not None:
                    item_callback(
                        BatchItemStatus(
                            index=total,
                            total=total,
                            completed=completed_count,
                            url=str(first_part),
                            state="extracting",
                            message=f"Extracting multi-part RAR ({first_part.name})...",
                        )
                    )
                base_name = MULTIPART_RAR_RE.match(first_part.name).group("prefix")  # type: ignore[union-attr]
                extract_target = first_part.parent / base_name
                if not overwrite:
                    extract_target = _unique_path(extract_target)
                extracted_dirs.append(
                    safe_extract_rar(first_part, extract_target, password=password)
                )
        except DownloadError as exc:
            failed.append((str(first_part), str(exc)))

    return BatchDownloadResult(
        succeeded=succeeded,
        failed=failed,
        extracted_dirs=extracted_dirs,
        challenged_urls=challenged_urls,
    )


def format_bytes(num_bytes: float) -> str:
    """Format a byte count as a human-readable string."""
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(num_bytes)
    for unit in units[:-1]:
        if value < 1024.0:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} {units[-1]}"


def format_eta(seconds: Optional[float]) -> str:
    """Format an ETA in seconds as a compact human-readable string."""
    if seconds is None or seconds < 0:
        return "--"
    secs = int(round(seconds))
    mins, secs = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _cli_progress(progress: DownloadProgress) -> None:
    """Print a single-line progress indicator for CLI downloads."""
    downloaded = format_bytes(progress.bytes_downloaded)
    speed = format_bytes(progress.speed_bps)
    if progress.percent is not None and progress.total_bytes is not None:
        total = format_bytes(progress.total_bytes)
        line = f"\rDownloading: {progress.percent:5.1f}% ({downloaded} / {total}) at {speed}/s   "
    else:
        line = f"\rDownloading: {downloaded} at {speed}/s   "
    sys.stdout.write(line)
    sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Download ZIP, RAR, 7z, and TAR files with resume, validation, and extraction."
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="One or more HTTP/HTTPS URLs of archive files to download.",
    )
    parser.add_argument(
        "-f",
        "--file",
        type=Path,
        default=None,
        help="Path to a text file containing one URL per line.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help=f"Destination folder (default: {default_downloads_dir()}).",
    )
    parser.add_argument("-n", "--name", default=None, help="Custom output filename.")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing files instead of appending (1), (2), ...",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip downloading files that already exist and are valid archives.",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Disable HTTP Range byte-level resume for partial downloads.",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Parallel downloads for batch mode (default: {DEFAULT_WORKERS}).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"Retry count on transient network errors (default: {DEFAULT_RETRIES}).",
    )
    parser.add_argument(
        "-x",
        "--extract",
        action="store_true",
        help="Extract the archive after downloading.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run a full integrity check on every entry in the archive.",
    )
    parser.add_argument(
        "-p",
        "--password",
        default=None,
        help="Optional password for encrypted archives.",
    )
    parser.add_argument(
        "--cookie-file",
        type=Path,
        default=None,
        help="Path to a Netscape-format cookies.txt file.",
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        help="Extra HTTP header in 'Key: Value' format (repeatable).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Network timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Launch the graphical user interface.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point; launches the GUI if no URL is supplied or --gui is passed."""
    parser = build_parser()
    args = parser.parse_args(argv)

    urls = list(args.urls)
    if args.file:
        if not args.file.is_file():
            print(f"Error: URL file not found: {args.file}", file=sys.stderr)
            return 1
        urls.extend(parse_urls(args.file.read_text(encoding="utf-8")))

    if args.gui or not urls:
        from gui import launch_gui

        launch_gui()
        return 0

    extra_headers: dict[str, str] = {}
    for raw_hdr in args.header:
        if ":" in raw_hdr:
            k, v = raw_hdr.split(":", 1)
            extra_headers[k.strip()] = v.strip()

    if len(urls) == 1:
        try:
            result = download_archive(
                url=urls[0],
                dest_dir=args.output,
                filename=args.name,
                overwrite=args.overwrite,
                skip_existing=args.skip_existing,
                resume=not args.no_resume,
                extract=args.extract,
                verify_crc=args.verify,
                password=args.password,
                cookie_file=args.cookie_file,
                extra_headers=extra_headers or None,
                timeout=args.timeout,
                retries=args.retries,
                progress_callback=_cli_progress,
            )
        except DownloadError as exc:
            sys.stdout.write("\n")
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        sys.stdout.write("\n")
        print(f"Saved: {result.zip_path} ({format_bytes(result.bytes_downloaded)})")
        if result.extracted_dir is not None:
            print(f"Extracted to: {result.extracted_dir}")
        return 0

    def on_item(status: BatchItemStatus) -> None:
        if status.state == "downloading":
            print(f"[{status.index}/{status.total}] Starting {status.url}")
        elif status.state in ("verifying", "extracting", "done", "skipped"):
            print(f"[{status.completed}/{status.total}] {status.message}")
        elif status.state == "failed":
            print(f"[{status.completed}/{status.total}] Failed: {status.message}", file=sys.stderr)

    try:
        batch = download_batch(
            urls=urls,
            dest_dir=args.output,
            overwrite=args.overwrite,
            skip_existing=args.skip_existing,
            resume=not args.no_resume,
            extract=args.extract,
            verify_crc=args.verify,
            password=args.password,
            cookie_file=args.cookie_file,
            extra_headers=extra_headers or None,
            timeout=args.timeout,
            retries=args.retries,
            max_workers=args.workers,
            progress_callback=_cli_progress,
            item_callback=on_item,
        )
    except DownloadCancelled as exc:
        sys.stdout.write("\n")
        print(f"Cancelled: {exc}", file=sys.stderr)
        return 1

    print(f"\nFinished: {len(batch.succeeded)} succeeded, {len(batch.failed)} failed.")
    for extracted in batch.extracted_dirs:
        print(f"Extracted to: {extracted}")
    return 1 if batch.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
