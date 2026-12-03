import hashlib
import os
import ssl
import sys
import json
import time
import urllib.error
import urllib.request
import subprocess
from typing import Dict, Optional, Tuple

from PyQt6.QtCore import QThread, pyqtSignal, Qt
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QProgressBar, QPushButton,
    QApplication, QWidget
)

from src.gui.styles import apply_dialog_theme, set_window_titlebar_theme

DEFAULT_REPO = "Flacozyabra/DICOM_TPS_Harmonizer"
PYINSTALLER_COOKIE = b"MEI\x0c\x0b\x0a\x0b\x0e"
MIN_EXE_SIZE_BYTES = 1024 * 1024
_active_workers = set()
_LAST_ASSET_DIGESTS: Dict[str, str] = {}
_ASSET_SIZES: Dict[str, int] = {}
_update_in_progress = False


def _open_url_with_tls_fallback(req: urllib.request.Request, timeout: int):
    """Open URL with strict TLS verification, falling back to CERT_NONE only on SSLError."""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except ssl.SSLError:
        pass
    except urllib.error.URLError as exc:
        if not isinstance(getattr(exc, "reason", None), ssl.SSLError):
            raise

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.urlopen(req, timeout=timeout, context=ctx)


def verify_file_sha256(file_path: str, expected_hex: str) -> bool:
    """Verify that the SHA-256 digest of ``file_path`` matches ``expected_hex``."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower() == expected_hex.strip().lower()


def tr(parent: QWidget, key: str, default_ru: str, default_en: str, *args) -> str:
    """Helper for localized strings with safe fallback."""
    if parent and hasattr(parent, "loc"):
        try:
            val = parent.loc(key, *args)
            if val and val != key:
                return val
        except Exception:
            pass

    lang = "ru"
    if parent and hasattr(parent, "current_lang"):
        lang = parent.current_lang

    text = default_ru if lang == "ru" else default_en
    if args:
        try:
            return text.format(*args)
        except Exception:
            pass
    return text


def cleanup_old_exe() -> None:
    """Removes leftover _old_*.exe, temporary bat scripts, and incomplete download files."""
    try:
        current_exe_path = sys.executable
        dest_dir = os.path.dirname(current_exe_path)
        if not os.path.exists(dest_dir):
            return

        for filename in os.listdir(dest_dir):
            if (
                (filename.startswith("_old_") and filename.endswith(".exe"))
                or filename in ("_restart_update.bat", "update_new.tmp")
            ):
                old_path = os.path.join(dest_dir, filename)
                try:
                    os.remove(old_path)
                except Exception:
                    pass
    except Exception:
        pass


def check_github_updates(repo_name: str = DEFAULT_REPO) -> tuple:
    """Queries GitHub Releases API for the latest release.
    
    Returns (latest_tag_name, html_url, assets_dict) or (None, None, None).
    """
    url = f"https://api.github.com/repos/{repo_name}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": "PyQt-App-Updater"})

    try:
        with _open_url_with_tls_fallback(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            tag_name = data.get("tag_name", "")
            html_url = data.get("html_url", f"https://github.com/{repo_name}/releases")

            assets_dict = {}
            for asset in data.get("assets", []):
                name = asset.get("name", "")
                download_url = asset.get("browser_download_url", "")
                if name and download_url:
                    assets_dict[name] = download_url
                    digest_str = asset.get("digest", "")
                    if isinstance(digest_str, str) and digest_str.lower().startswith("sha256:"):
                        _LAST_ASSET_DIGESTS[download_url] = digest_str.split(":", 1)[1].strip().lower()
                    try:
                        size_val = int(asset.get("size") or 0)
                        if size_val > 0:
                            _ASSET_SIZES[download_url] = size_val
                    except (TypeError, ValueError):
                        pass

            return tag_name, html_url, assets_dict
    except Exception as e:
        print(f"Error checking for updates: {e}", file=sys.stderr)
        return None, None, None


def is_newer_version(current_version: str, latest_version: str) -> bool:
    """Compares two version strings (e.g. 'v2.1.0' and '2.2.0')."""
    if not latest_version:
        return False
    curr = current_version.lower().lstrip("v")
    late = latest_version.lower().lstrip("v")
    try:
        curr_parts = [int(p) for p in curr.split(".")]
        late_parts = [int(p) for p in late.split(".")]
        max_len = max(len(curr_parts), len(late_parts))
        curr_parts += [0] * (max_len - len(curr_parts))
        late_parts += [0] * (max_len - len(late_parts))
        return late_parts > curr_parts
    except ValueError:
        return late > curr


class UpdateCheckWorker(QThread):
    """Background thread to query GitHub releases without blocking the UI."""
    finished = pyqtSignal(str, str, object)

    def __init__(self, repo_name: str = DEFAULT_REPO, parent: QWidget = None):
        super().__init__(parent)
        self.repo_name = repo_name

    def run(self):
        tag, url, assets = check_github_updates(self.repo_name)
        self.finished.emit(tag or "", url or "", assets or {})


def get_clean_env() -> dict:
    """Returns a cleaned environment copy stripped of PyInstaller runtime variables."""
    env = os.environ.copy()
    meipass = getattr(sys, "_MEIPASS", None)

    for key in list(env.keys()):
        key_upper = key.upper()
        if "MEI" in key_upper or "PYI" in key_upper or key_upper in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)

    if "PATH" in env:
        path_list = env["PATH"].split(os.pathsep)
        cleaned_paths = [
            p for p in path_list
            if "_mei" not in p.lower() and (not meipass or os.path.normpath(p) != os.path.normpath(meipass))
        ]
        env["PATH"] = os.path.sep.join(cleaned_paths)

    return env


def get_build_type() -> str:
    """Determines whether running from source or as legacy / pyqt5 / pyqt6 frozen executable."""
    if not hasattr(sys, "frozen"):
        return "source"

    if sys.version_info[:2] == (3, 8):
        return "legacy"

    try:
        from PyQt6.QtWidgets import QApplication
        if "PyQt5" in QApplication.__module__:
            return "legacy" if "legacy" in os.path.basename(sys.executable).lower() else "pyqt5"
        return "pyqt6"
    except Exception:
        pass

    exe_name = os.path.basename(sys.executable).lower()
    if "legacy" in exe_name:
        return "legacy"
    if "pyqt5" in exe_name:
        return "pyqt5"
    return "pyqt6"


def find_matching_asset(assets: dict, build_type: str = "pyqt6", latest_version: str = "") -> tuple:
    """Finds the matching executable asset from GitHub release assets dictionary."""
    if not assets:
        return None, None

    exe_assets = [(name, url) for name, url in assets.items() if name.lower().endswith(".exe")]

    if build_type == "legacy":
        for name, url in exe_assets:
            if "legacy" in name.lower():
                return name, url
        return None, None

    if build_type == "pyqt5":
        for name, url in exe_assets:
            nl = name.lower()
            if "pyqt5" in nl and "legacy" not in nl:
                return name, url
        for name, url in exe_assets:
            if "legacy" in name.lower():
                return name, url
        return None, None

    # Modern PyQt6 build
    for name, url in exe_assets:
        nl = name.lower()
        if "legacy" not in nl and "pyqt5" not in nl and any(k in nl for k in ("harmonizer", "dicom_tps", "pyqt6")):
            return name, url

    for name, url in exe_assets:
        nl = name.lower()
        if "legacy" not in nl and "pyqt5" not in nl:
            return name, url

    return None, None


class DownloadProgressDialog(QDialog):
    """Modal download progress dialog matching the active application theme."""
    canceled = pyqtSignal()

    def __init__(self, parent: QWidget = None):
        super().__init__(parent)
        self.parent_widget = parent
        title = tr(parent, "update_download_title", "Обновление программы", "Software Update")
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        self.setModal(True)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowCloseButtonHint)

        # Apply program theme and styling
        apply_dialog_theme(self, parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        init_status = tr(parent, "update_downloading", "Скачивание обновления...", "Downloading update...")
        self.label = QLabel(init_status)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setWordWrap(True)
        layout.addWidget(self.label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(20)
        layout.addWidget(self.progress)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        cancel_text = tr(parent, "dialog_scan_cancel", "Отмена", "Cancel")
        self.cancel_btn = QPushButton(cancel_text)
        self.cancel_btn.setObjectName("cancelBtn")
        self.cancel_btn.clicked.connect(self.on_cancel_clicked)
        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addStretch()

        layout.addLayout(btn_layout)

    def on_cancel_clicked(self):
        self.canceled.emit()
        self.reject()

    def set_progress(self, percent: int, label_text: str):
        self.progress.setValue(percent)
        self.label.setText(label_text)

    def showEvent(self, event):
        super().showEvent(event)
        set_window_titlebar_theme(self)


class ThemedMessageDialog(QDialog):
    """Themed message dialog replacing default QMessageBox to maintain consistent theme appearance."""
    def __init__(self, parent: QWidget, title: str, message: str, is_question: bool = False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        self.setModal(True)
        self.result_value = False

        apply_dialog_theme(self, parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)

        lbl = QLabel(message)
        lbl.setWordWrap(True)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet("font-size: 13px; line-height: 1.4;")
        layout.addWidget(lbl)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)
        btn_layout.addStretch()

        if is_question:
            yes_text = tr(parent, "yes", "Да", "Yes")
            no_text = tr(parent, "no", "Нет", "No")

            btn_yes = QPushButton(yes_text)
            btn_yes.setObjectName("primaryBtn")
            btn_yes.clicked.connect(self.on_yes)
            btn_layout.addWidget(btn_yes)

            btn_no = QPushButton(no_text)
            btn_no.clicked.connect(self.on_no)
            btn_layout.addWidget(btn_no)
        else:
            ok_text = tr(parent, "ok", "OK", "OK")
            btn_ok = QPushButton(ok_text)
            btn_ok.setObjectName("primaryBtn")
            btn_ok.clicked.connect(self.accept)
            btn_layout.addWidget(btn_ok)

        btn_layout.addStretch()
        layout.addLayout(btn_layout)

    def on_yes(self):
        self.result_value = True
        self.accept()

    def on_no(self):
        self.result_value = False
        self.reject()

    def showEvent(self, event):
        super().showEvent(event)
        set_window_titlebar_theme(self)


def show_themed_message(parent: QWidget, title: str, message: str) -> None:
    """Shows an informational modal dialog styled according to active theme."""
    dlg = ThemedMessageDialog(parent, title, message, is_question=False)
    dlg.exec()


def ask_themed_question(parent: QWidget, title: str, message: str) -> bool:
    """Shows a confirmation modal dialog styled according to active theme. Returns True if confirmed."""
    dlg = ThemedMessageDialog(parent, title, message, is_question=True)
    return dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_value


def _parse_content_range(header_val: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """Parses HTTP Content-Range header ('bytes start-end/total') into (start, end, total) or None."""
    if not header_val:
        return None
    val = header_val.strip()
    if not val.lower().startswith("bytes "):
        return None
    try:
        span_part, total_part = val[6:].split("/", 1)
        start_s, end_s = span_part.split("-", 1)
        start = int(start_s)
        end = int(end_s)
        if start < 0 or end < start:
            return None
        total = int(total_part) if total_part.isdigit() else 0
        return start, end, total
    except (ValueError, IndexError):
        return None


def validate_downloaded_executable(
    file_path: str,
    expected_size: int = 0,
    parent: Optional[QWidget] = None,
) -> Tuple[bool, str]:
    """Verifies that the downloaded update file is a complete PyInstaller Windows executable."""
    if not file_path or not os.path.exists(file_path):
        return False, tr(
            parent,
            "update_file_missing",
            "Файл обновления не найден.",
            "Update file not found.",
        )

    actual_size = os.path.getsize(file_path)
    if expected_size > 0 and actual_size != expected_size:
        return False, tr(
            parent,
            "update_incomplete_size",
            "Файл скачан не полностью ({} из {} байт).",
            "Incomplete download ({} of {} bytes).",
            actual_size,
            expected_size,
        )

    if actual_size < MIN_EXE_SIZE_BYTES:
        return False, tr(
            parent,
            "update_too_small",
            "Подозрительно маленький размер файла обновления ({} байт).",
            "Downloaded update file is unexpectedly small ({} bytes).",
            actual_size,
        )

    try:
        with open(file_path, "rb") as f:
            if f.read(2) != b"MZ":
                return False, tr(
                    parent,
                    "update_invalid_pe",
                    "Скачанный файл не является корректным исполняемым файлом Windows.",
                    "Downloaded file is not a valid Windows executable (missing MZ header).",
                )
            tail_len = min(actual_size, 4096)
            f.seek(actual_size - tail_len)
            tail = f.read(tail_len)
            if PYINSTALLER_COOKIE not in tail:
                return False, tr(
                    parent,
                    "update_corrupted_pyi",
                    "Файл обновления повреждён или недокачан (отсутствует архив PyInstaller).",
                    "Downloaded update is corrupted or truncated (missing PyInstaller archive).",
                )
    except OSError as e:
        return False, str(e)

    return True, ""


class FileDownloadWorker(QThread):
    """Background download worker with HTTP Range resume, retries, and integrity checks."""
    progress = pyqtSignal(int, str, int, int)
    finished = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(
        self,
        url: str,
        dest_path: str,
        parent: Optional[QWidget] = None,
        expected_sha256: Optional[str] = None,
        expected_size: int = 0,
    ):
        super().__init__(parent)
        self.url = url
        self.dest_path = dest_path
        self.expected_sha256 = expected_sha256
        self.expected_size = int(expected_size or 0)
        self.is_cancelled = False

    def cancel(self) -> None:
        self.is_cancelled = True

    def _cleanup_partial(self) -> None:
        try:
            if os.path.exists(self.dest_path):
                os.remove(self.dest_path)
        except OSError:
            pass

    def run(self):
        ui_parent = self.parent() if isinstance(self.parent(), QWidget) else None
        max_retries = 5
        block_size = 64 * 1024

        # Always start cleanly; HTTP Range resume applies across retries within this session.
        self._cleanup_partial()
        expected_total = self.expected_size
        etag = ""

        for attempt in range(max_retries):
            if self.is_cancelled:
                self._cleanup_partial()
                return
            try:
                resume_offset = 0
                if attempt > 0 and os.path.exists(self.dest_path):
                    resume_offset = os.path.getsize(self.dest_path)

                if expected_total > 0 and resume_offset > expected_total:
                    self._cleanup_partial()
                    resume_offset = 0
                elif expected_total > 0 and resume_offset == expected_total:
                    ok, _ = validate_downloaded_executable(
                        self.dest_path, expected_size=expected_total, parent=ui_parent
                    )
                    sha_ok = not self.expected_sha256 or verify_file_sha256(
                        self.dest_path, self.expected_sha256
                    )
                    if ok and sha_ok:
                        self.progress.emit(
                            100,
                            tr(ui_parent, "update_status_done", "готово", "done"),
                            resume_offset,
                            expected_total,
                        )
                        self.finished.emit(self.dest_path)
                        return
                    self._cleanup_partial()
                    resume_offset = 0

                headers = {"User-Agent": "PyQt-App-Updater"}
                if resume_offset > 0:
                    headers["Range"] = f"bytes={resume_offset}-"
                    if etag:
                        headers["If-Range"] = etag

                req = urllib.request.Request(self.url, headers=headers)
                with _open_url_with_tls_fallback(req, timeout=45) as response:
                    status = getattr(response, "status", None)
                    if status is None and hasattr(response, "getcode"):
                        status = response.getcode()
                    info = response.info()
                    resp_len = int(info.get("Content-Length") or 0)
                    resp_etag = (info.get("ETag") or "").strip()

                    file_mode = "wb"
                    bytes_downloaded = 0
                    total_size = resp_len

                    if resume_offset > 0 and status == 206:
                        cr = _parse_content_range(info.get("Content-Range"))
                        if cr and cr[0] == resume_offset and (
                            expected_total == 0 or cr[2] == expected_total
                        ):
                            file_mode = "ab"
                            bytes_downloaded = resume_offset
                            total_size = cr[2] if cr[2] > 0 else (resume_offset + resp_len)
                            if total_size > 0:
                                expected_total = total_size
                        else:
                            self._cleanup_partial()
                            raise IOError("Server returned mismatched Content-Range on resume.")
                    else:
                        if (
                            self.expected_size > 0
                            and total_size > 0
                            and total_size != self.expected_size
                        ):
                            self._cleanup_partial()
                            raise IOError(
                                f"Unexpected Content-Length: {total_size} != {self.expected_size}"
                            )
                        if total_size > 0:
                            expected_total = total_size
                        if resp_etag:
                            etag = resp_etag

                    start_time = time.time()
                    last_speed_time = start_time
                    last_emit_time = 0.0
                    last_bytes = bytes_downloaded
                    speed_str = tr(
                        ui_parent, "update_speed_calculating", "вычисляется...", "calculating..."
                    )

                    with open(self.dest_path, file_mode) as f:
                        while True:
                            if self.is_cancelled:
                                f.close()
                                self._cleanup_partial()
                                return

                            buffer = response.read(block_size)
                            if not buffer:
                                break
                            bytes_downloaded += len(buffer)
                            f.write(buffer)

                            current_time = time.time()
                            if current_time - last_speed_time >= 0.5:
                                duration = current_time - last_speed_time
                                bytes_diff = bytes_downloaded - last_bytes
                                speed_bytes_sec = bytes_diff / duration if duration > 0 else 0

                                if speed_bytes_sec < 1024:
                                    speed_str = f"{speed_bytes_sec:.1f} B/s"
                                elif speed_bytes_sec < 1024 * 1024:
                                    speed_str = f"{speed_bytes_sec / 1024:.1f} KB/s"
                                else:
                                    speed_str = f"{speed_bytes_sec / (1024 * 1024):.1f} MB/s"

                                last_speed_time = current_time
                                last_bytes = bytes_downloaded

                            if current_time - last_emit_time >= 0.15:
                                target_total = expected_total or total_size
                                percent = (
                                    int((bytes_downloaded / target_total) * 100)
                                    if target_total > 0
                                    else 0
                                )
                                self.progress.emit(
                                    min(percent, 99), speed_str, bytes_downloaded, target_total
                                )
                                last_emit_time = current_time

                check_expected = expected_total or total_size
                if check_expected > 0 and bytes_downloaded < check_expected:
                    raise IOError(
                        tr(
                            ui_parent,
                            "update_interrupted",
                            "Загрузка прервана на {} из {} байт.",
                            "Download interrupted at {} of {} bytes.",
                            bytes_downloaded,
                            check_expected,
                        )
                    )

                ok, reason = validate_downloaded_executable(
                    self.dest_path, expected_size=check_expected, parent=ui_parent
                )
                if not ok:
                    self._cleanup_partial()
                    raise IOError(reason)

                if self.expected_sha256 and not verify_file_sha256(
                    self.dest_path, self.expected_sha256
                ):
                    self._cleanup_partial()
                    raise IOError(
                        tr(
                            ui_parent,
                            "update_sha256_mismatch",
                            "Контрольная сумма SHA-256 скачанного обновления не совпадает.",
                            "SHA-256 checksum mismatch for downloaded update.",
                        )
                    )

                if not self.is_cancelled:
                    final_total = check_expected or bytes_downloaded
                    self.progress.emit(100, speed_str, bytes_downloaded, final_total)
                    self.finished.emit(self.dest_path)
                return
            except Exception as e:
                if isinstance(e, urllib.error.HTTPError) and e.code == 416:
                    self._cleanup_partial()
                if self.is_cancelled:
                    self._cleanup_partial()
                    return
                if attempt < max_retries - 1:
                    time.sleep(min(2 * (attempt + 1), 6))
                    continue
                self._cleanup_partial()
                self.error.emit(str(e))
                self.finished.emit("")


def run_auto_update(parent: QWidget, latest_version: str, assets: dict) -> None:
    """Orchestrates update download, seamless binary swap, batch restart, and app exit."""
    global _update_in_progress
    if _update_in_progress:
        return

    _update_in_progress = True
    handed_off = False
    try:
        build_type = get_build_type()

        if build_type == "source":
            show_themed_message(
                parent,
                tr(parent, "update_title", "Доступно обновление", "Update Available"),
                tr(
                    parent,
                    "update_running_from_source",
                    "Доступна новая версия: {}.\n\nВы запустили приложение из исходного кода. Пожалуйста, обновите репозиторий вручную с помощью git pull.",
                    "Version {} is available.\n\nYou are running the application from source code. Please update the repository manually via git pull.",
                    latest_version
                )
            )
            return

        asset_name, download_url = find_matching_asset(assets, build_type, latest_version)
        if not download_url:
            show_themed_message(
                parent,
                tr(parent, "update_error_title", "Ошибка обновления", "Update Error"),
                tr(
                    parent,
                    "update_asset_not_found",
                    "Доступна новая версия {}, но не удалось найти подходящий исполняемый файл (.exe) среди ассетов релиза.\n\nПожалуйста, обновите программу вручную на GitHub.",
                    "Version {} is available, but no matching executable file (.exe) was found in the release assets.\n\nPlease download the update manually from GitHub.",
                    latest_version
                )
            )
            return

        current_exe_path = sys.executable
        dest_dir = os.path.dirname(current_exe_path)
        temp_exe_path = os.path.join(dest_dir, "update_new.tmp")

        progress_dialog = DownloadProgressDialog(parent)
        progress_dialog.show()

        expected_sha256 = _LAST_ASSET_DIGESTS.get(download_url)
        expected_size = _ASSET_SIZES.get(download_url, 0)
        worker = FileDownloadWorker(
            download_url,
            temp_exe_path,
            parent,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
        _active_workers.add(worker)
        state = {"error_shown": False}

        def on_progress(percent: int, speed: str, downloaded: int, total: int):
            downloaded_mb = downloaded / (1024 * 1024)
            if total > 0:
                total_mb = total / (1024 * 1024)
                label_text = tr(
                    parent,
                    "update_download_progress_full",
                    "Скачивание обновления...\nЗагружено: {:.1f} МБ из {:.1f} МБ\nСкорость: {}",
                    "Downloading update...\nDownloaded: {:.1f} MB of {:.1f} MB\nSpeed: {}",
                    downloaded_mb, total_mb, speed
                )
            else:
                label_text = tr(
                    parent,
                    "update_download_progress_bytes",
                    "Скачивание обновления...\nЗагружено: {:.1f} МБ\nСкорость: {}",
                    "Downloading update...\nDownloaded: {:.1f} MB\nSpeed: {}",
                    downloaded_mb, speed
                )
            progress_dialog.set_progress(percent, label_text)

        worker.progress.connect(on_progress)

        def on_finished(path: str):
            global _update_in_progress
            progress_dialog.close()
            _active_workers.discard(worker)
            if state["error_shown"] or worker.is_cancelled or not path or not os.path.exists(path):
                _update_in_progress = False
                return

            ok, validation_err = validate_downloaded_executable(
                path, expected_size=expected_size, parent=parent
            )
            if not ok:
                try:
                    os.remove(path)
                except OSError:
                    pass
                _update_in_progress = False
                show_themed_message(
                    parent,
                    tr(parent, "update_error_title", "Ошибка обновления", "Update Error"),
                    tr(
                        parent,
                        "update_integrity_error",
                        "Скачанный файл обновления не прошёл проверку целостности:\n{}",
                        "Downloaded update failed integrity check:\n{}",
                        validation_err,
                    ),
                )
                return

            exe_basename = os.path.basename(current_exe_path)
            old_exe_path = os.path.join(dest_dir, f"_old_{exe_basename}")

            try:
                if os.path.exists(old_exe_path):
                    os.remove(old_exe_path)
            except Exception:
                pass

            try:
                # Rename the running exe (allowed by Windows even when running)
                os.rename(current_exe_path, old_exe_path)
            except Exception as e:
                _update_in_progress = False
                show_themed_message(
                    parent,
                    tr(parent, "update_error_title", "Ошибка обновления", "Update Error"),
                    tr(
                        parent,
                        "update_rename_error",
                        "Не удалось подготовить файл к обновлению (ошибка переименования):\n{}",
                        "Failed to prepare file for update (rename error):\n{}",
                        str(e)
                    )
                )
                try:
                    os.remove(path)
                except Exception:
                    pass
                return

            try:
                # Atomically replace original executable with downloaded file
                os.replace(path, current_exe_path)
            except Exception as e:
                # Rollback old executable
                try:
                    os.rename(old_exe_path, current_exe_path)
                except Exception:
                    pass
                try:
                    os.remove(path)
                except Exception:
                    pass
                _update_in_progress = False
                show_themed_message(
                    parent,
                    tr(parent, "update_error_title", "Ошибка обновления", "Update Error"),
                    tr(
                        parent,
                        "update_replace_error",
                        "Не удалось применить новую версию:\n{}",
                        "Failed to apply new version:\n{}",
                        str(e)
                    )
                )
                return

            try:
                clean_env = get_clean_env()

                if sys.platform == "win32":
                    bat_path = os.path.join(dest_dir, "_restart_update.bat")
                    with open(bat_path, "w", encoding="utf-8", errors="ignore") as f:
                        f.write("@echo off\n")
                        f.write("chcp 65001 > nul\n")
                        f.write('set "_MEIPASS="\n')
                        f.write('set "_MEIPASS2="\n')
                        f.write('set "_PYI_ARCHIVE_FILE="\n')
                        f.write('set "_PYI_APPLICATION_HOME_DIR="\n')
                        f.write('set "_PYI_PARENT_PROCESS_LEVEL="\n')
                        f.write('set "_PYI_SPLASH_IPC="\n')
                        f.write('set "PYINSTALLER_STRICT_UNPACK_MODE="\n')
                        f.write('set "PYTHONPATH="\n')
                        f.write('set "PYTHONHOME="\n')
                        f.write("for /l %%i in (1,1,15) do (\n")
                        f.write(f'    if exist "{old_exe_path}" (\n')
                        f.write(f'        del /f /q "{old_exe_path}" > nul 2>&1\n')
                        f.write(f'        if exist "{old_exe_path}" timeout /t 1 /nobreak > nul\n')
                        f.write("    )\n")
                        f.write(")\n")
                        f.write("timeout /t 1 /nobreak > nul\n")
                        f.write(f'start "" "{current_exe_path}"\n')
                        f.write('(goto) 2>nul & del "%~f0"\n')

                    subprocess.Popen(
                        ["cmd.exe", "/c", bat_path],
                        env=clean_env,
                        cwd=dest_dir,
                        creationflags=subprocess.CREATE_NO_WINDOW
                    )
                else:
                    subprocess.Popen([current_exe_path], env=clean_env, cwd=dest_dir)

                _update_in_progress = False
                QApplication.quit()
            except Exception as e:
                _update_in_progress = False
                show_themed_message(
                    parent,
                    tr(parent, "update_error_title", "Ошибка запуска", "Launch Error"),
                    tr(
                        parent,
                        "update_restart_error",
                        "Обновление успешно применилось, но не удалось автоматически перезапустить программу:\n{}\nПожалуйста, запустите её вручную.",
                        "Update applied successfully, but failed to restart application automatically:\n{}\nPlease launch it manually.",
                        str(e)
                    )
                )
                QApplication.quit()

        def on_error(err_msg: str):
            global _update_in_progress
            state["error_shown"] = True
            progress_dialog.close()
            _active_workers.discard(worker)
            _update_in_progress = False
            show_themed_message(
                parent,
                tr(parent, "update_error_title", "Ошибка скачивания", "Download Error"),
                tr(
                    parent,
                    "update_download_error",
                    "Произошла ошибка при загрузке обновления:\n{}",
                    "An error occurred while downloading the update:\n{}",
                    err_msg
                )
            )

        def on_cancel():
            global _update_in_progress
            worker.cancel()
            _active_workers.discard(worker)
            _update_in_progress = False

        worker.finished.connect(on_finished)
        worker.error.connect(on_error)
        progress_dialog.canceled.connect(on_cancel)

        handed_off = True
        worker.start()
    finally:
        if not handed_off:
            _update_in_progress = False
