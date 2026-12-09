"""Unit tests for downloader.py using a local HTTP test server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile

from downloader import (
    RAR5_MAGIC,
    BatchProgress,
    ChallengeRequiredError,
    DownloadCancelled,
    DownloadError,
    DownloadProgress,
    detect_archive_kind,
    download_archive,
    download_batch,
    download_zip,
    parse_urls,
    safe_extract_tar,
    safe_extract_zip,
    snapshot_archive_files,
    wait_for_new_archive,
)


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_tar_gz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_rar_bytes(password: str | None = None) -> bytes | None:
    """Create a real RAR archive using WinRAR/Rar CLI if installed."""
    winrar = Path(r"C:\Program Files\WinRAR\Rar.exe")
    if not winrar.is_file():
        winrar = Path(r"C:\Program Files\WinRAR\WinRAR.exe")
    if not winrar.is_file():
        return None

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        sample_file = tmp_path / "hello.txt"
        sample_file.write_bytes(b"hello rar world")
        rar_file = tmp_path / "sample.rar"
        cmd = [str(winrar), "a", "-ep1"]
        if password:
            cmd.append(f"-p{password}")
        cmd.extend([str(rar_file), str(sample_file)])
        kwargs: dict[str, object] = {"capture_output": True, "cwd": str(tmp_path)}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd, **kwargs)  # type: ignore[arg-type]
        if proc.returncode == 0 and rar_file.is_file():
            return rar_file.read_bytes()
    return None


class _MockServerHandler(BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}

    def do_GET(self) -> None:  # noqa: N802
        if self.path not in self.routes:
            self.send_response(404)
            self.end_headers()
            return

        status, headers, body = self.routes[self.path]
        if self.path == "/cookie-protected":
            cookie_hdr = self.headers.get("Cookie", "")
            custom_hdr = self.headers.get("X-Test-Header", "")
            if "session=ok123" not in cookie_hdr or custom_hdr != "yes":
                self.send_response(403)
                self.end_headers()
                return

        range_header = self.headers.get("Range")
        if status == 200 and range_header and range_header.startswith("bytes="):
            spec = range_header[len("bytes=") :].split("-", 1)[0]
            if spec.isdigit():
                start = int(spec)
                if start >= len(body):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(body)}")
                    self.end_headers()
                    return
                sliced = body[start:]
                self.send_response(206)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
                self.send_header("Content-Length", str(len(sliced)))
                self.end_headers()
                self.wfile.write(sliced)
                return

        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class TestZipDownloader(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sample_zip = _make_zip_bytes({"hello.txt": b"hello world", "sub/a.txt": b"nested"})
        cls.sample_zip = sample_zip
        cls.sample_tar_gz = _make_tar_gz_bytes({"tar_hello.txt": b"hello tar"})
        cls.sample_rar = _make_rar_bytes()
        cls.sample_rar_pw = _make_rar_bytes(password="secret123")
        _MockServerHandler.routes = {
            "/sample.zip": (200, {"Content-Type": "application/zip"}, sample_zip),
            "/sample.tar.gz": (200, {"Content-Type": "application/gzip"}, cls.sample_tar_gz),
            "/attachment": (
                200,
                {
                    "Content-Type": "application/zip",
                    "Content-Disposition": 'attachment; filename="from-header.zip"',
                },
                sample_zip,
            ),
            "/not-a-zip.zip": (200, {"Content-Type": "text/plain"}, b"plain text, not a zip"),
        }
        if cls.sample_rar is not None:
            _MockServerHandler.routes["/sample.rar"] = (
                200,
                {"Content-Type": "application/vnd.rar"},
                cls.sample_rar,
            )
            _MockServerHandler.routes["/no-ext-rar"] = (
                200,
                {"Content-Type": "application/octet-stream"},
                cls.sample_rar,
            )
        if cls.sample_rar_pw is not None:
            _MockServerHandler.routes["/sample-pw.rar"] = (
                200,
                {"Content-Type": "application/vnd.rar"},
                cls.sample_rar_pw,
            )
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockServerHandler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_download_and_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            updates: list[DownloadProgress] = []
            result = download_zip(
                self._url("/sample.zip"),
                dest_dir=tmp,
                verify_crc=True,
                progress_callback=updates.append,
            )
            self.assertTrue(result.zip_path.exists())
            self.assertEqual(result.zip_path.name, "sample.zip")
            self.assertEqual(result.bytes_downloaded, len(self.sample_zip))
            self.assertGreaterEqual(len(updates), 1)
            self.assertEqual(updates[-1].percent, 100.0)

    def test_content_disposition_and_duplicate_naming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = download_zip(self._url("/attachment"), dest_dir=tmp)
            second = download_zip(self._url("/attachment"), dest_dir=tmp)
            self.assertEqual(first.zip_path.name, "from-header.zip")
            self.assertEqual(second.zip_path.name, "from-header (1).zip")

    def test_rejects_non_zip_and_cleans_up_part_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DownloadError):
                download_zip(self._url("/not-a-zip.zip"), dest_dir=tmp)
            leftovers = list(Path(tmp).iterdir())
            self.assertEqual(leftovers, [])

    def test_rejects_invalid_url_scheme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DownloadError):
                download_zip("ftp://example.com/file.zip", dest_dir=tmp)

    def test_extract_and_zip_slip_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = download_zip(self._url("/sample.zip"), dest_dir=tmp, extract=True)
            self.assertIsNotNone(result.extracted_dir)
            assert result.extracted_dir is not None
            self.assertEqual((result.extracted_dir / "hello.txt").read_bytes(), b"hello world")
            self.assertEqual((result.extracted_dir / "sub" / "a.txt").read_bytes(), b"nested")

            unsafe_zip = Path(tmp) / "unsafe.zip"
            unsafe_zip.write_bytes(_make_zip_bytes({"../escape.txt": b"bad"}))
            with self.assertRaises(DownloadError):
                safe_extract_zip(unsafe_zip, Path(tmp) / "out")

    def test_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(DownloadCancelled):
                download_zip(self._url("/sample.zip"), dest_dir=tmp, cancel_event=cancel)

    def test_rar_magic_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_rar = Path(tmp) / "header.rar"
            fake_rar.write_bytes(RAR5_MAGIC + b"\x00\x00")
            self.assertEqual(detect_archive_kind(fake_rar), "rar")

    def test_download_verify_and_extract_rar(self) -> None:
        if self.sample_rar is None:
            self.skipTest("WinRAR/Rar CLI not installed to generate test RAR")
        with tempfile.TemporaryDirectory() as tmp:
            result = download_archive(
                self._url("/sample.rar"),
                dest_dir=tmp,
                verify_crc=True,
                extract=True,
            )
            self.assertEqual(result.archive_kind, "rar")
            self.assertEqual(result.zip_path.name, "sample.rar")
            self.assertIsNotNone(result.extracted_dir)
            assert result.extracted_dir is not None
            self.assertEqual((result.extracted_dir / "hello.txt").read_bytes(), b"hello rar world")

            auto_ext = download_archive(self._url("/no-ext-rar"), dest_dir=tmp)
            self.assertEqual(auto_ext.zip_path.name, "no-ext-rar.rar")

    def test_parse_urls_and_batch_download(self) -> None:
        raw = """
        # comment line
        https://example.com/a.zip#part1

        https://example.com/b.rar
        https://example.com/a.zip#part1
        """
        self.assertEqual(
            parse_urls(raw),
            ["https://example.com/a.zip#part1", "https://example.com/b.rar"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            urls = [
                self._url("/sample.zip"),
                self._url("/not-a-zip.zip"),
                self._url("/attachment"),
            ]
            batch = download_batch(urls, dest_dir=tmp, verify_crc=True, extract=True)
            self.assertEqual(len(batch.succeeded), 2)
            self.assertEqual(len(batch.failed), 1)
            self.assertEqual(len(batch.extracted_dirs), 2)

    def test_skip_existing_and_parallel_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = download_archive(self._url("/sample.zip"), dest_dir=tmp)
            self.assertFalse(first.skipped)

            skipped = download_archive(
                self._url("/sample.zip"), dest_dir=tmp, skip_existing=True
            )
            self.assertTrue(skipped.skipped)
            self.assertEqual(skipped.zip_path, first.zip_path)

            for i in range(12):
                _MockServerHandler.routes[f"/part{i:02d}.zip"] = (
                    200,
                    {"Content-Type": "application/zip"},
                    self.sample_zip,
                )
            many_urls = [self._url(f"/part{i:02d}.zip") for i in range(12)]
            batch = download_batch(
                many_urls,
                dest_dir=tmp,
                max_workers=4,
                skip_existing=True,
                verify_crc=True,
            )
            self.assertEqual(len(batch.succeeded), 12)
            self.assertEqual(len(batch.failed), 0)
            leftover_parts = list(Path(tmp).glob("*.part"))
            self.assertEqual(leftover_parts, [])

    def test_html_landing_page_resolution_and_bot_gate_error(self) -> None:
        html_with_js_dl = (
            b"<html><body>"
            b'<a href="/login">Login</a>'
            b'<button onclick="window.open(\'/dl/raw_blob\')">DOWNLOAD</button>'
            b"</body></html>"
        )
        html_with_captcha = (
            b'<html><body><div class="cf-turnstile"></div></body></html>'
        )
        _MockServerHandler.routes["/landing"] = (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            html_with_js_dl,
        )
        _MockServerHandler.routes["/dl/raw_blob"] = (
            200,
            {"Content-Type": "application/octet-stream"},
            self.sample_zip,
        )
        _MockServerHandler.routes["/captcha"] = (
            200,
            {"Content-Type": "text/html; charset=utf-8"},
            html_with_captcha,
        )

        with tempfile.TemporaryDirectory() as tmp:
            result = download_archive(
                self._url("/landing#Game_Part01.zip"),
                dest_dir=tmp,
                retries=0,
            )
            self.assertEqual(result.zip_path.name, "Game_Part01.zip")
            self.assertTrue(result.zip_path.exists())

            with self.assertRaises(DownloadError) as ctx:
                download_archive(self._url("/captcha"), dest_dir=tmp, retries=0)
            self.assertIn("CAPTCHA", str(ctx.exception))

    def test_http_range_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            part_file = Path(tmp) / ".sample.zip.part"
            half = len(self.sample_zip) // 2
            part_file.write_bytes(self.sample_zip[:half])

            result = download_archive(
                self._url("/sample.zip"),
                dest_dir=tmp,
                resume=True,
                verify_crc=True,
                extract=True,
            )
            self.assertTrue(result.resumed)
            self.assertEqual(result.zip_path.read_bytes(), self.sample_zip)
            self.assertIsNotNone(result.extracted_dir)
            assert result.extracted_dir is not None
            self.assertEqual((result.extracted_dir / "hello.txt").read_bytes(), b"hello world")

    def test_tar_gz_and_batch_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bp_updates: list[BatchProgress] = []
            batch = download_batch(
                [self._url("/sample.tar.gz"), self._url("/sample.zip")],
                dest_dir=tmp,
                verify_crc=True,
                extract=True,
                batch_progress_callback=bp_updates.append,
            )
            self.assertEqual(len(batch.succeeded), 2)
            self.assertEqual(len(batch.failed), 0)
            tar_results = [r for r in batch.succeeded if r.archive_kind == "tar"]
            self.assertEqual(len(tar_results), 1)
            self.assertIsNotNone(tar_results[0].extracted_dir)
            assert tar_results[0].extracted_dir is not None
            self.assertTrue((tar_results[0].extracted_dir / "tar_hello.txt").exists())
            self.assertGreaterEqual(len(bp_updates), 1)
            self.assertEqual(bp_updates[-1].completed_files, 2)

            unsafe_tar = Path(tmp) / "unsafe.tar.gz"
            unsafe_tar.write_bytes(_make_tar_gz_bytes({"../escape.txt": b"bad"}))
            with self.assertRaises(DownloadError):
                safe_extract_tar(unsafe_tar, Path(tmp) / "out")

    def test_password_protected_rar(self) -> None:
        if self.sample_rar_pw is None:
            self.skipTest("WinRAR/Rar CLI not installed to generate encrypted test RAR")
        with tempfile.TemporaryDirectory() as tmp:
            result = download_archive(
                self._url("/sample-pw.rar"),
                dest_dir=tmp,
                verify_crc=True,
                extract=True,
                password="secret123",
            )
            self.assertIsNotNone(result.extracted_dir)
            assert result.extracted_dir is not None
            self.assertEqual((result.extracted_dir / "hello.txt").read_bytes(), b"hello rar world")

    def test_challenge_detection_cookies_and_folder_watcher(self) -> None:
        _MockServerHandler.routes["/cf-403"] = (
            403,
            {"Content-Type": "text/html"},
            b"<html><title>Just a moment...</title></html>",
        )
        _MockServerHandler.routes["/cookie-protected"] = (
            200,
            {"Content-Type": "application/zip"},
            self.sample_zip,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with self.assertRaises(ChallengeRequiredError):
                download_archive(self._url("/cf-403"), dest_dir=tmp_path, retries=0)

            batch = download_batch(
                [self._url("/cf-403"), self._url("/sample.zip")],
                dest_dir=tmp_path,
                retries=0,
            )
            self.assertEqual(batch.challenged_urls, [self._url("/cf-403")])
            self.assertEqual(len(batch.succeeded), 1)

            cookie_file = tmp_path / "cookies.txt"
            cookie_file.write_text(
                "# Netscape HTTP Cookie File\n"
                "127.0.0.1\tFALSE\t/\tFALSE\t4102444800\tsession\tok123\n",
                encoding="utf-8",
            )
            res = download_archive(
                self._url("/cookie-protected"),
                dest_dir=tmp_path,
                cookie_file=cookie_file,
                extra_headers={"X-Test-Header": "yes"},
                retries=0,
            )
            self.assertTrue(res.zip_path.exists())

            watch_dir = tmp_path / "watch"
            watch_dir.mkdir()
            baseline = snapshot_archive_files([watch_dir])
            cancel = threading.Event()

            def drop_file() -> None:
                time.sleep(0.15)
                (watch_dir / "browser_part01.zip").write_bytes(self.sample_zip)

            threading.Thread(target=drop_file, daemon=True).start()
            found = wait_for_new_archive(
                [watch_dir], baseline=baseline, cancel_event=cancel, poll_interval=0.1
            )
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.name, "browser_part01.zip")


if __name__ == "__main__":
    unittest.main()
