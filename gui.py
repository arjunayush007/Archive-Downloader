"""Tkinter desktop GUI for the ZIP, RAR, 7z, and TAR archive downloader."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Optional
import webbrowser

from downloader import (
    DEFAULT_WORKERS,
    MULTIPART_RAR_RE,
    BatchDownloadResult,
    BatchItemStatus,
    BatchProgress,
    DownloadCancelled,
    DownloadError,
    DownloadProgress,
    DownloadResult,
    default_downloads_dir,
    detect_archive_kind,
    download_batch,
    format_bytes,
    format_eta,
    parse_urls,
    snapshot_archive_files,
    verify_and_extract_local,
    wait_for_new_archive,
)


class ZipDownloaderApp:
    """Main desktop window for downloading and optionally extracting archives."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Archive Downloader (ZIP / RAR / 7z / TAR)")
        self.root.minsize(700, 540)
        self.root.resizable(True, True)

        self._cancel_event: Optional[threading.Event] = None
        self._skip_browser_event: Optional[threading.Event] = None
        self._last_saved_path: Optional[Path] = None
        self._failed_urls: list[str] = []
        self._batch_total: int = 0

        self.dest_var = tk.StringVar(value=str(default_downloads_dir()))
        self.cookie_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.extract_var = tk.BooleanVar(value=False)
        self.verify_var = tk.BooleanVar(value=True)
        self.skip_existing_var = tk.BooleanVar(value=True)
        self.resume_var = tk.BooleanVar(value=True)
        self.overwrite_var = tk.BooleanVar(value=False)
        self.browser_assist_var = tk.BooleanVar(value=True)
        self.workers_var = tk.IntVar(value=DEFAULT_WORKERS)
        self.url_count_var = tk.StringVar(value="URLs: 0")
        self.overall_var = tk.StringVar(value="Idle")
        self.status_var = tk.StringVar(
            value="Paste one or more archive URLs (one per line) or load a .txt file."
        )

        self._build_ui()

    def _build_ui(self) -> None:
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)
        frame.rowconfigure(8, weight=1)

        left_label = ttk.Frame(frame)
        left_label.grid(row=0, column=0, sticky=tk.NW, pady=(0, 8))
        ttk.Label(left_label, text="Archive URLs\n(one per line):").pack(anchor=tk.W)
        ttk.Label(
            left_label, textvariable=self.url_count_var, foreground="#555555"
        ).pack(anchor=tk.W, pady=(6, 0))

        url_box_frame = ttk.Frame(frame)
        url_box_frame.grid(row=0, column=1, sticky=tk.NSEW, padx=(8, 8), pady=(0, 8))
        url_box_frame.columnconfigure(0, weight=1)
        url_box_frame.rowconfigure(0, weight=1)

        self.url_text = tk.Text(url_box_frame, height=6, wrap=tk.NONE)
        self.url_text.grid(row=0, column=0, sticky=tk.NSEW)
        url_scroll = ttk.Scrollbar(
            url_box_frame, orient=tk.VERTICAL, command=self.url_text.yview
        )
        url_scroll.grid(row=0, column=1, sticky=tk.NS)
        self.url_text.configure(yscrollcommand=url_scroll.set)
        self.url_text.bind("<KeyRelease>", lambda _e: self._update_url_count())
        self.url_text.bind("<<Paste>>", lambda _e: self.root.after(10, self._update_url_count))
        self.url_text.focus_set()

        url_btns = ttk.Frame(frame)
        url_btns.grid(row=0, column=2, sticky=tk.N, pady=(0, 8))
        self.paste_btn = ttk.Button(
            url_btns, text="Paste", command=self._paste_urls, width=11
        )
        self.paste_btn.pack(pady=(0, 6))
        self.load_btn = ttk.Button(
            url_btns, text="Load .txt...", command=self._load_url_file, width=11
        )
        self.load_btn.pack(pady=(0, 6))
        self.clear_btn = ttk.Button(
            url_btns, text="Clear", command=self._clear_urls, width=11
        )
        self.clear_btn.pack()

        ttk.Label(frame, text="Save to:").grid(row=1, column=0, sticky=tk.W, pady=(0, 8))
        self.dest_entry = ttk.Entry(frame, textvariable=self.dest_var)
        self.dest_entry.grid(row=1, column=1, sticky=tk.EW, padx=(8, 8), pady=(0, 8))
        self.browse_btn = ttk.Button(
            frame, text="Browse...", command=self._choose_folder, width=11
        )
        self.browse_btn.grid(row=1, column=2, pady=(0, 8))

        ttk.Label(frame, text="Cookies (.txt):").grid(row=2, column=0, sticky=tk.W, pady=(0, 8))
        self.cookie_entry = ttk.Entry(frame, textvariable=self.cookie_var)
        self.cookie_entry.grid(row=2, column=1, sticky=tk.EW, padx=(8, 8), pady=(0, 8))
        self.cookie_btn = ttk.Button(
            frame, text="Select...", command=self._choose_cookie_file, width=11
        )
        self.cookie_btn.grid(row=2, column=2, pady=(0, 8))

        options = ttk.Frame(frame)
        options.grid(row=3, column=0, columnspan=3, sticky=tk.W, pady=(4, 6))
        ttk.Checkbutton(
            options, text="Extract after download", variable=self.extract_var
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            options, text="Verify integrity", variable=self.verify_var
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            options, text="Skip existing", variable=self.skip_existing_var
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            options, text="Resume partial", variable=self.resume_var
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            options, text="Overwrite", variable=self.overwrite_var
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            options, text="Browser assist on CAPTCHA", variable=self.browser_assist_var
        ).pack(side=tk.LEFT)

        perf_row = ttk.Frame(frame)
        perf_row.grid(row=4, column=0, columnspan=3, sticky=tk.W, pady=(0, 10))
        ttk.Label(perf_row, text="Parallel downloads:").pack(side=tk.LEFT, padx=(0, 6))
        self.workers_spin = ttk.Spinbox(
            perf_row, from_=1, to=8, width=4, textvariable=self.workers_var
        )
        self.workers_spin.pack(side=tk.LEFT, padx=(0, 20))
        ttk.Label(perf_row, text="Password (optional):").pack(side=tk.LEFT, padx=(0, 6))
        self.password_entry = ttk.Entry(
            perf_row, textvariable=self.password_var, show="*", width=22
        )
        self.password_entry.pack(side=tk.LEFT)

        ttk.Label(frame, textvariable=self.overall_var, font=("TkDefaultFont", 9, "bold")).grid(
            row=5, column=0, columnspan=3, sticky=tk.W, pady=(0, 4)
        )

        self.progress_bar = ttk.Progressbar(frame, mode="determinate", maximum=100.0)
        self.progress_bar.grid(row=6, column=0, columnspan=3, sticky=tk.EW, pady=(0, 6))

        ttk.Label(frame, textvariable=self.status_var, wraplength=660).grid(
            row=7, column=0, columnspan=3, sticky=tk.W, pady=(0, 8)
        )

        log_frame = ttk.Frame(frame)
        log_frame.grid(row=8, column=0, columnspan=3, sticky=tk.NSEW, pady=(0, 12))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = tk.Text(log_frame, height=7, state=tk.DISABLED, wrap=tk.WORD)
        self.log_text.grid(row=0, column=0, sticky=tk.NSEW)
        log_scroll = ttk.Scrollbar(
            log_frame, orient=tk.VERTICAL, command=self.log_text.yview
        )
        log_scroll.grid(row=0, column=1, sticky=tk.NS)
        self.log_text.configure(yscrollcommand=log_scroll.set)

        actions = ttk.Frame(frame)
        actions.grid(row=9, column=0, columnspan=3, sticky=tk.EW)

        self.local_btn = ttk.Button(
            actions, text="Verify & Extract Local...", command=self._process_local_file
        )
        self.local_btn.pack(side=tk.LEFT)

        right_actions = ttk.Frame(actions)
        right_actions.pack(side=tk.RIGHT)

        self.skip_link_btn = ttk.Button(
            right_actions, text="Skip Link", command=self._skip_current_browser_link, state=tk.DISABLED
        )
        self.skip_link_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.retry_failed_btn = ttk.Button(
            right_actions, text="Retry Failed", command=self._retry_failed, state=tk.DISABLED
        )
        self.retry_failed_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.open_folder_btn = ttk.Button(
            right_actions, text="Open Folder", command=self._open_folder, state=tk.DISABLED
        )
        self.open_folder_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.cancel_btn = ttk.Button(
            right_actions, text="Cancel", command=self._cancel_download, state=tk.DISABLED
        )
        self.cancel_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.download_btn = ttk.Button(
            right_actions, text="Download", command=self._start_download
        )
        self.download_btn.pack(side=tk.LEFT)

        self.root.bind("<Control-Return>", lambda _event: self._start_download())

    def _update_url_count(self) -> None:
        count = len(parse_urls(self.url_text.get("1.0", tk.END)))
        self.url_count_var.set(f"URLs: {count}")

    def _paste_urls(self) -> None:
        try:
            clipboard = self.root.clipboard_get().strip()
        except tk.TclError:
            return
        if not clipboard:
            return
        existing = self.url_text.get("1.0", tk.END).strip()
        if existing:
            self.url_text.insert(tk.END, f"\n{clipboard}")
        else:
            self.url_text.insert("1.0", clipboard)
        self._update_url_count()

    def _load_url_file(self) -> None:
        file_path = filedialog.askopenfilename(
            title="Select URL List (.txt)",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not file_path:
            return
        try:
            content = Path(file_path).read_text(encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Read Error", f"Could not read file: {exc}")
            return
        urls = parse_urls(content)
        if not urls:
            messagebox.showinfo("No URLs", "The selected file did not contain any URLs.")
            return
        existing = self.url_text.get("1.0", tk.END).strip()
        joined = "\n".join(urls)
        if existing:
            self.url_text.insert(tk.END, f"\n{joined}")
        else:
            self.url_text.insert("1.0", joined)
        self._update_url_count()

    def _clear_urls(self) -> None:
        self.url_text.delete("1.0", tk.END)
        self._update_url_count()

    def _retry_failed(self) -> None:
        if not self._failed_urls or self._cancel_event is not None:
            return
        self.url_text.delete("1.0", tk.END)
        self.url_text.insert("1.0", "\n".join(self._failed_urls))
        self._update_url_count()
        self._start_download()

    def _choose_cookie_file(self) -> None:
        file_path = filedialog.askopenfilename(
            title="Select cookies.txt (Netscape format)",
            filetypes=[("Cookie files", "*.txt"), ("All files", "*.*")],
        )
        if file_path:
            self.cookie_var.set(file_path)

    def _process_local_file(self) -> None:
        if self._cancel_event is not None:
            return
        file_path = filedialog.askopenfilename(
            initialdir=self.dest_var.get() or str(default_downloads_dir()),
            title="Select Archive to Verify / Extract",
            filetypes=[
                ("Archives", "*.zip *.rar *.7z *.tar *.tar.gz *.tgz *.tar.xz *.tar.bz2"),
                ("All files", "*.*"),
            ],
        )
        if not file_path:
            return

        archive = Path(file_path)
        password = self.password_var.get() or None
        verify = self.verify_var.get()
        extract = self.extract_var.get()
        overwrite = self.overwrite_var.get()
        self._set_busy(True)
        self.overall_var.set("Processing local archive...")
        self.status_var.set(str(archive.name))

        def run_local() -> None:
            try:
                extracted = verify_and_extract_local(
                    archive,
                    verify_crc=verify,
                    extract=extract,
                    overwrite=overwrite,
                    password=password,
                )
            except DownloadError as exc:
                self.root.after(0, self._on_local_done, None, str(exc))
            else:
                self.root.after(0, self._on_local_done, (archive, extracted), None)

        threading.Thread(target=run_local, daemon=True).start()

    def _on_local_done(
        self,
        outcome: Optional[tuple[Path, Optional[Path]]],
        error: Optional[str],
    ) -> None:
        self._set_busy(False)
        if error:
            self.overall_var.set("Local check failed")
            self.status_var.set(error)
            self._append_log(f"[LOCAL FAILED] {error}")
            messagebox.showerror("Local Archive Failed", error)
            return
        assert outcome is not None
        archive, extracted = outcome
        self._last_saved_path = archive
        self.open_folder_btn.configure(state=tk.NORMAL)
        msg = f"Verified {archive.name}"
        if extracted:
            msg += f" & extracted to {extracted}"
        self.overall_var.set("Local archive OK")
        self.status_var.set(msg)
        self._append_log(f"[LOCAL OK] {msg}")

    def _append_log(self, line: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"{line}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _choose_folder(self) -> None:
        selected = filedialog.askdirectory(
            initialdir=self.dest_var.get() or str(default_downloads_dir()),
            title="Choose Destination Folder",
        )
        if selected:
            self.dest_var.set(selected)

    def _open_folder(self) -> None:
        target = self._last_saved_path.parent if self._last_saved_path else Path(self.dest_var.get())
        if not target.exists():
            return
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            webbrowser.open(target.as_uri())

    def _set_busy(self, busy: bool) -> None:
        state = tk.DISABLED if busy else tk.NORMAL
        self.download_btn.configure(state=state)
        self.local_btn.configure(state=state)
        self.url_text.configure(state=state)
        self.paste_btn.configure(state=state)
        self.load_btn.configure(state=state)
        self.clear_btn.configure(state=state)
        self.dest_entry.configure(state=state)
        self.browse_btn.configure(state=state)
        self.cookie_entry.configure(state=state)
        self.cookie_btn.configure(state=state)
        self.workers_spin.configure(state=state)
        self.password_entry.configure(state=state)
        self.cancel_btn.configure(state=tk.NORMAL if busy else tk.DISABLED)
        if busy:
            self.open_folder_btn.configure(state=tk.DISABLED)
            self.retry_failed_btn.configure(state=tk.DISABLED)
        else:
            self.skip_link_btn.configure(state=tk.DISABLED)

    def _start_download(self) -> None:
        if self._cancel_event is not None:
            return

        urls = parse_urls(self.url_text.get("1.0", tk.END))
        dest = self.dest_var.get().strip()
        cookie_file = self.cookie_var.get().strip() or None
        if not urls:
            messagebox.showwarning(
                "Missing URL", "Please enter at least one archive URL."
            )
            return

        workers = max(1, min(8, int(self.workers_var.get() or DEFAULT_WORKERS)))
        password = self.password_var.get() or None
        self._batch_total = len(urls)
        self._failed_urls = []
        self._clear_log()
        self._cancel_event = threading.Event()
        self._set_busy(True)

        if self._batch_total == 1:
            self.progress_bar.configure(mode="indeterminate")
            self.progress_bar.start(12)
        else:
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate", value=0.0)

        self.overall_var.set(f"0 / {self._batch_total} completed (workers: {workers})")
        self.status_var.set("Starting...")

        worker = threading.Thread(
            target=self._run_batch,
            args=(
                urls,
                dest or None,
                cookie_file,
                self.extract_var.get(),
                self.verify_var.get(),
                self.skip_existing_var.get(),
                self.resume_var.get(),
                self.overwrite_var.get(),
                self.browser_assist_var.get(),
                password,
                workers,
                self._cancel_event,
            ),
            daemon=True,
        )
        worker.start()

    def _cancel_download(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self.status_var.set("Cancelling active downloads...")
            self.cancel_btn.configure(state=tk.DISABLED)
            self.skip_link_btn.configure(state=tk.DISABLED)

    def _skip_current_browser_link(self) -> None:
        if self._skip_browser_event is not None:
            self._skip_browser_event.set()

    def _run_batch(
        self,
        urls: list[str],
        dest: Optional[str],
        cookie_file: Optional[str],
        extract: bool,
        verify_crc: bool,
        skip_existing: bool,
        resume: bool,
        overwrite: bool,
        browser_assist: bool,
        password: Optional[str],
        workers: int,
        cancel_event: threading.Event,
    ) -> None:
        def on_progress(progress: DownloadProgress) -> None:
            self.root.after(0, self._update_progress, progress)

        def on_batch_progress(bp: BatchProgress) -> None:
            self.root.after(0, self._update_batch_progress, bp)

        def on_item(status: BatchItemStatus) -> None:
            self.root.after(0, self._on_item_status, status)

        try:
            result = download_batch(
                urls=urls,
                dest_dir=dest,
                overwrite=overwrite,
                skip_existing=skip_existing,
                resume=resume,
                extract=False if browser_assist else extract,
                verify_crc=False if browser_assist else verify_crc,
                password=password,
                cookie_file=cookie_file,
                defer_multipart=not browser_assist,
                max_workers=workers,
                progress_callback=on_progress,
                batch_progress_callback=on_batch_progress,
                item_callback=on_item,
                cancel_event=cancel_event,
            )

            if browser_assist and result.challenged_urls:
                self._run_browser_assist_sequence(
                    result=result,
                    dest_dir=Path(dest) if dest else default_downloads_dir(),
                    password=password,
                    verify_crc=verify_crc,
                    extract=extract,
                    overwrite=overwrite,
                    cancel_event=cancel_event,
                )
            elif browser_assist:
                self._finalize_post_batch(
                    result=result,
                    verify_crc=verify_crc,
                    extract=extract,
                    overwrite=overwrite,
                    password=password,
                )
        except DownloadCancelled as exc:
            self.root.after(0, self._on_cancelled, str(exc))
        except Exception as exc:
            self.root.after(0, self._on_error, f"Unexpected error: {exc}")
        else:
            self.root.after(0, self._on_batch_complete, result)

    def _run_browser_assist_sequence(
        self,
        result: BatchDownloadResult,
        dest_dir: Path,
        password: Optional[str],
        verify_crc: bool,
        extract: bool,
        overwrite: bool,
        cancel_event: threading.Event,
    ) -> None:
        """Open each challenged URL one-by-one in the user's browser and wait for its download."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        downloads_dir = default_downloads_dir()
        watch_dirs = [downloads_dir] if downloads_dir.resolve() == dest_dir.resolve() else [
            downloads_dir,
            dest_dir,
        ]
        challenged = list(result.challenged_urls)
        remaining_failed = [(u, e) for u, e in result.failed if u not in set(challenged)]

        total_ch = len(challenged)
        for idx, url in enumerate(challenged, start=1):
            if cancel_event.is_set():
                raise DownloadCancelled("Download cancelled by user.")

            self._skip_browser_event = threading.Event()
            baseline = snapshot_archive_files(watch_dirs)
            self.root.after(
                0,
                self._set_browser_wait_ui,
                idx,
                total_ch,
                url,
                True,
            )
            webbrowser.open(url)

            new_file = wait_for_new_archive(
                watch_dirs=watch_dirs,
                baseline=baseline,
                cancel_event=cancel_event,
                skip_event=self._skip_browser_event,
            )
            if new_file is None:
                remaining_failed.append((url, "Skipped by user during browser assist."))
                self.root.after(
                    0,
                    self._append_log,
                    f"[SKIP] Browser link {idx}/{total_ch}: {url}",
                )
                continue

            target_path = dest_dir / new_file.name
            if new_file.parent.resolve() != dest_dir.resolve():
                if target_path.exists() and overwrite:
                    target_path.unlink()
                if not target_path.exists():
                    shutil.move(str(new_file), str(target_path))
                else:
                    target_path = new_file

            kind = detect_archive_kind(target_path) or "zip"
            result.succeeded.append(
                DownloadResult(
                    url=url,
                    zip_path=target_path,
                    bytes_downloaded=target_path.stat().st_size,
                    archive_kind=kind,
                )
            )
            self.root.after(
                0,
                self._append_log,
                f"[BROWSER OK] ({idx}/{total_ch}) {target_path.name}",
            )

        self._skip_browser_event = None
        self.root.after(0, self._set_browser_wait_ui, total_ch, total_ch, "", False)
        result.failed = remaining_failed

        self._finalize_post_batch(
            result=result,
            verify_crc=verify_crc,
            extract=extract,
            overwrite=overwrite,
            password=password,
        )

    def _finalize_post_batch(
        self,
        result: BatchDownloadResult,
        verify_crc: bool,
        extract: bool,
        overwrite: bool,
        password: Optional[str],
    ) -> None:
        if not (verify_crc or extract):
            return

        multipart_firsts: dict[str, tuple[int, Path]] = {}
        standalone: list[DownloadResult] = []
        for item in result.succeeded:
            match = MULTIPART_RAR_RE.match(item.zip_path.name)
            if item.archive_kind == "rar" and match:
                key = str(item.zip_path.parent / match.group("prefix")).lower()
                part_num = int(match.group("part"))
                if key not in multipart_firsts or part_num < multipart_firsts[key][0]:
                    multipart_firsts[key] = (part_num, item.zip_path)
            else:
                standalone.append(item)

        for item in standalone:
            try:
                extracted = verify_and_extract_local(
                    item.zip_path,
                    verify_crc=verify_crc,
                    extract=extract,
                    overwrite=overwrite,
                    password=password,
                )
                if extracted is not None:
                    item.extracted_dir = extracted
                    result.extracted_dirs.append(extracted)
            except DownloadError as exc:
                result.failed.append((item.url, str(exc)))

        for _part_num, first_part in multipart_firsts.values():
            try:
                extracted = verify_and_extract_local(
                    first_part,
                    verify_crc=verify_crc,
                    extract=extract,
                    overwrite=overwrite,
                    password=password,
                )
                if extracted is not None:
                    result.extracted_dirs.append(extracted)
            except DownloadError as exc:
                result.failed.append((str(first_part), str(exc)))

    def _set_browser_wait_ui(self, idx: int, total: int, url: str, active: bool) -> None:
        if active:
            self.skip_link_btn.configure(state=tk.NORMAL)
            self.progress_bar.configure(mode="indeterminate")
            self.progress_bar.start(12)
            self.overall_var.set(f"Browser Assist: link {idx} of {total}")
            self.status_var.set(
                f"Opened in browser. Solve CAPTCHA & start download; waiting for file... ({url})"
            )
        else:
            self.skip_link_btn.configure(state=tk.DISABLED)

    def _on_item_status(self, status: BatchItemStatus) -> None:
        if status.state == "downloading":
            if self._batch_total == 1:
                self.status_var.set(f"Connecting to {status.url}")
        elif status.state in ("verifying", "extracting"):
            self.status_var.set(status.message)
        elif status.state in ("done", "skipped", "failed"):
            pct = (status.completed / status.total) * 100.0 if status.total else 0.0
            if self._batch_total > 1:
                self.progress_bar["value"] = pct
            self.overall_var.set(f"{status.completed} / {status.total} completed ({pct:.0f}%)")
            tag = {
                "done": "OK",
                "skipped": "SKIP",
                "failed": "FAILED",
            }[status.state]
            detail = (
                f"{status.url} -> {status.message}"
                if status.state == "failed"
                else status.message
            )
            self._append_log(f"[{tag}] ({status.completed}/{status.total}) {detail}")

    def _update_progress(self, progress: DownloadProgress) -> None:
        downloaded = format_bytes(progress.bytes_downloaded)
        speed = format_bytes(progress.speed_bps)
        if progress.percent is not None and progress.total_bytes is not None:
            if str(self.progress_bar["mode"]) != "determinate":
                self.progress_bar.stop()
                self.progress_bar.configure(mode="determinate")
            self.progress_bar["value"] = progress.percent
            total = format_bytes(progress.total_bytes)
            self.status_var.set(
                f"Downloading: {progress.percent:.1f}% ({downloaded} / {total}) at {speed}/s"
            )
        else:
            self.status_var.set(f"Downloading: {downloaded} at {speed}/s")

    def _update_batch_progress(self, bp: BatchProgress) -> None:
        if self._batch_total <= 1:
            return
        downloaded = format_bytes(bp.bytes_downloaded)
        speed = format_bytes(bp.speed_bps)
        eta_str = format_eta(bp.eta_seconds)
        if bp.total_bytes is not None and bp.total_bytes > 0:
            total = format_bytes(bp.total_bytes)
            self.status_var.set(
                f"Batch: {downloaded} / {total} at {speed}/s | ETA: {eta_str}"
            )
        else:
            self.status_var.set(f"Batch: {downloaded} at {speed}/s | ETA: {eta_str}")

    def _finish(self) -> None:
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate")
        self._cancel_event = None
        self._skip_browser_event = None
        self._set_busy(False)

    def _on_batch_complete(self, result: BatchDownloadResult) -> None:
        self._finish()
        self.progress_bar["value"] = 100.0 if result.succeeded else 0.0

        if result.succeeded:
            self._last_saved_path = result.succeeded[-1].zip_path
            self.open_folder_btn.configure(state=tk.NORMAL)

        self._failed_urls = [url for url, _err in result.failed if url.startswith(("http://", "https://"))]
        if self._failed_urls:
            self.retry_failed_btn.configure(state=tk.NORMAL)

        for extracted in result.extracted_dirs:
            self._append_log(f"[EXTRACTED] {extracted}")

        skipped_count = sum(1 for item in result.succeeded if item.skipped)
        downloaded_count = len(result.succeeded) - skipped_count
        summary = (
            f"Finished: {downloaded_count} downloaded, "
            f"{skipped_count} skipped, {len(result.failed)} failed."
        )
        self.overall_var.set(summary)
        self.status_var.set(summary)

        if result.failed and not result.succeeded:
            messagebox.showerror(
                "Download Failed", f"All {len(result.failed)} download(s) failed. See log."
            )

    def _on_cancelled(self, message: str) -> None:
        self._finish()
        self.progress_bar["value"] = 0.0
        self.overall_var.set("Cancelled")
        self.status_var.set(message)
        self._append_log(f"[CANCELLED] {message}")

    def _on_error(self, message: str) -> None:
        self._finish()
        self.progress_bar["value"] = 0.0
        self.overall_var.set("Error")
        self.status_var.set(f"Error: {message}")
        messagebox.showerror("Download Failed", message)


def launch_gui() -> None:
    """Start the Tkinter Archive Downloader application."""
    root = tk.Tk()
    ZipDownloaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch_gui()
