import hashlib
import io
import json
import os
import ssl
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.utils.qt_compat import init_qt_backend

init_qt_backend()

from PyQt6.QtWidgets import QApplication, QWidget

from src.gui.app import (
    DEFAULT_CHECKBOX_SETTINGS,
    DicomSplitterApp,
    load_checkbox_settings,
    save_user_config,
)
from src.gui.widgets import DicomViewerPanel, HUVerticalSlider
from src.utils import updater
from src.utils.updater import (
    MIN_EXE_SIZE_BYTES,
    PYINSTALLER_COOKIE,
    FileDownloadWorker,
    _open_url_with_tls_fallback,
    check_github_updates,
    cleanup_old_exe,
    validate_downloaded_executable,
    verify_file_sha256,
)
from tests.helpers_dicom import build_enhanced_mr_dataset


class GuiAndUpdaterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_unused_threads_module_removed(self):
        threads_path = Path(__file__).resolve().parents[1] / "src" / "gui" / "threads.py"
        self.assertFalse(threads_path.exists())

    def test_checkbox_settings_persist_and_reload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"

            # Missing config returns all defaults True
            self.assertEqual(load_checkbox_settings(cfg_path), DEFAULT_CHECKBOX_SETTINGS)

            custom_settings = dict(DEFAULT_CHECKBOX_SETTINGS)
            custom_settings["new_uids"] = False
            custom_settings["explicit_vr"] = False
            custom_settings["exclude_localizers"] = False
            save_user_config(cfg_path, {"processing_settings": custom_settings, "theme": "cyber"})

            loaded = load_checkbox_settings(cfg_path)
            self.assertFalse(loaded["new_uids"])
            self.assertFalse(loaded["explicit_vr"])
            self.assertFalse(loaded["exclude_localizers"])
            self.assertTrue(loaded["split_multiframe"])

            # Corrupt JSON falls back cleanly to defaults
            cfg_path.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(load_checkbox_settings(cfg_path), DEFAULT_CHECKBOX_SETTINGS)

    def test_viewer_preserves_frame_idx_zero_width_and_slider_bounds(self):
        class _DummyParent(QWidget):
            project_root = Path(__file__).resolve().parents[1]

            def loc(self, key, *args):
                return key

        dummy = _DummyParent()
        panel = DicomViewerPanel(dummy)
        ds, _ = build_enhanced_mr_dataset(
            [
                {"position": (0.0, 0.0, 0.0), "orientation": (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)},
                {"position": (0.0, 0.0, 5.0), "orientation": (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)},
            ]
        )
        panel.sorted_files = [("dummy.dcm", 0), ("dummy.dcm", 1)]
        panel.current_index = 1
        panel.viewer.current_dataset = ds
        panel.window_width = 0.0  # must not raise ZeroDivisionError
        panel.window_center = 100.0

        with mock.patch.object(panel, "dicom_to_pixmap", wraps=panel.dicom_to_pixmap) as spy:
            panel.update_current_slice_pixels()
            spy.assert_called_once()
            self.assertEqual(spy.call_args[0][3], 1)

        pix = panel.dicom_to_pixmap(ds, 0.0, 100.0, frame_idx=1)
        self.assertIsNotNone(pix)

        slider = HUVerticalSlider()
        slider.set_range(-1000.0, 6000.0)
        slider.set_values(500.0, 5500.0)
        self.assertEqual(slider.upper_val, 5500.0)

    def test_app_persists_checkbox_toggle_to_config_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            with mock.patch.object(DicomSplitterApp, "get_config_path", return_value=cfg_path), \
                 mock.patch.object(DicomSplitterApp, "check_updates", return_value=None):
                win = DicomSplitterApp()
                self.assertTrue(win.cb_new_uids.isChecked())
                win.cb_new_uids.setChecked(False)
                win.cb_split_series.setChecked(False)

                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertFalse(saved["processing_settings"]["new_uids"])
                self.assertFalse(saved["processing_settings"]["split_series"])
                self.assertTrue(saved["processing_settings"]["split_multiframe"])
                win.close()

    def test_progress_bar_indeterminate_until_positive_progress(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            with mock.patch.object(DicomSplitterApp, "get_config_path", return_value=cfg_path), \
                 mock.patch.object(DicomSplitterApp, "check_updates", return_value=None):
                win = DicomSplitterApp()
                win.is_processing = True
                win._set_start_button_mode(True)
                win.progress_bar.setRange(0, 0)

                self.assertEqual(win.start_btn.objectName(), "stopBtn")
                self.assertEqual(win.progress_bar.minimum(), 0)
                self.assertEqual(win.progress_bar.maximum(), 0)

                # Zero progress keeps indeterminate marquee active while running
                win.update_progress(0, 40)
                self.assertEqual(win.progress_bar.maximum(), 0)

                # First positive update switches to deterministic percentage mode
                win.update_progress(10, 40)
                self.assertEqual(win.progress_bar.minimum(), 0)
                self.assertEqual(win.progress_bar.maximum(), 100)
                self.assertEqual(win.progress_bar.value(), 25)

                # Early abort while still indeterminate resets bar back to 0..100
                win.progress_bar.setRange(0, 0)
                win.on_processing_finished()
                self.assertFalse(win.is_processing)
                self.assertEqual(win.start_btn.objectName(), "startBtn")
                self.assertEqual(win.progress_bar.minimum(), 0)
                self.assertEqual(win.progress_bar.maximum(), 100)
                self.assertEqual(win.progress_bar.value(), 0)
                win.close()

    def test_gui_stores_scan_cache_and_invalidates_on_input_change(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            with mock.patch.object(DicomSplitterApp, "get_config_path", return_value=cfg_path), \
                 mock.patch.object(DicomSplitterApp, "check_updates", return_value=None):
                win = DicomSplitterApp()
                resolved = str(Path(tmpdir).resolve())
                win.on_tree_scanned({}, {Path(tmpdir) / "a.dcm": {"PatientName": "X"}}, resolved)
                self.assertEqual(len(win.scanned_header_cache), 1)
                self.assertEqual(win.scanned_input_dir, resolved)

                # Changing input folder clears stale cached headers
                win.input_entry.setText(str(Path(tmpdir) / "other"))
                self.assertEqual(win.scanned_header_cache, {})
                self.assertEqual(win.scanned_input_dir, "")
                win.close()

    def test_updater_sha256_and_tls_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sample = Path(tmpdir) / "update.tmp"
            payload = b"test binary payload"
            sample.write_bytes(payload)
            good_hash = hashlib.sha256(payload).hexdigest()
            self.assertTrue(verify_file_sha256(str(sample), good_hash))
            self.assertFalse(verify_file_sha256(str(sample), "0" * 64))

        req = mock.MagicMock()
        ok_resp = mock.MagicMock()

        # Falls back to CERT_NONE only when strict TLS raises SSLError
        with mock.patch("urllib.request.urlopen", side_effect=[ssl.SSLError("self signed"), ok_resp]) as m_open:
            resp = _open_url_with_tls_fallback(req, timeout=5)
            self.assertIs(resp, ok_resp)
            self.assertEqual(m_open.call_count, 2)
            self.assertIn("context", m_open.call_args_list[1][1])

        # Non-SSL URLError must propagate without disabling TLS verification
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("DNS error")) as m_open:
            with self.assertRaises(urllib.error.URLError):
                _open_url_with_tls_fallback(req, timeout=5)
            self.assertEqual(m_open.call_count, 1)

    @staticmethod
    def _build_valid_pyinstaller_payload(size: int = MIN_EXE_SIZE_BYTES) -> bytes:
        body_len = size - 2 - len(PYINSTALLER_COOKIE)
        return b"MZ" + (b"\x00" * body_len) + PYINSTALLER_COOKIE

    @staticmethod
    def _make_fake_response(chunks, status: int = 200, headers=None):
        hdrs = headers or {}

        class _FakeResp:
            def __init__(self):
                self.status = status
                self._iter = iter(chunks)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def getcode(self):
                return self.status

            def info(self):
                return hdrs

            def read(self, _n=-1):
                return next(self._iter, b"")

        return _FakeResp()

    def test_check_github_updates_stores_sizes_and_digests(self):
        release_json = {
            "tag_name": "v2.4.0",
            "html_url": "https://github.com/Flacozyabra/DICOM_TPS_Harmonizer/releases/tag/v2.4.0",
            "assets": [
                {
                    "name": "DICOM_TPS_Harmonizer.exe",
                    "browser_download_url": "https://example.invalid/modern.exe",
                    "size": 2097152,
                    "digest": "sha256:AABBCCDD",
                },
                {
                    "name": "DICOM_TPS_Harmonizer_Legacy.exe",
                    "browser_download_url": "https://example.invalid/legacy.exe",
                    "size": 1572864,
                },
            ],
        }
        api_resp = mock.MagicMock()
        api_resp.__enter__.return_value = api_resp
        api_resp.__exit__.return_value = False
        api_resp.read.return_value = json.dumps(release_json).encode("utf-8")

        with mock.patch.dict(updater._ASSET_SIZES, {}, clear=True), \
             mock.patch.dict(updater._LAST_ASSET_DIGESTS, {}, clear=True), \
             mock.patch("src.utils.updater._open_url_with_tls_fallback", return_value=api_resp):
            tag, html_url, assets = check_github_updates()
            self.assertEqual(tag, "v2.4.0")
            self.assertIn("releases/tag/v2.4.0", html_url)
            self.assertEqual(assets["DICOM_TPS_Harmonizer.exe"], "https://example.invalid/modern.exe")
            self.assertEqual(updater._ASSET_SIZES["https://example.invalid/modern.exe"], 2097152)
            self.assertEqual(updater._ASSET_SIZES["https://example.invalid/legacy.exe"], 1572864)
            self.assertEqual(updater._LAST_ASSET_DIGESTS["https://example.invalid/modern.exe"], "aabbccdd")

    def test_validate_downloaded_executable_checks_size_header_and_cookie(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            missing = root / "missing.exe"
            self.assertFalse(validate_downloaded_executable(str(missing))[0])

            valid_payload = self._build_valid_pyinstaller_payload(MIN_EXE_SIZE_BYTES)
            valid_exe = root / "valid.exe"
            valid_exe.write_bytes(valid_payload)
            self.assertEqual(validate_downloaded_executable(str(valid_exe), expected_size=MIN_EXE_SIZE_BYTES), (True, ""))
            self.assertFalse(validate_downloaded_executable(str(valid_exe), expected_size=MIN_EXE_SIZE_BYTES + 1)[0])

            small_exe = root / "small.exe"
            small_exe.write_bytes(b"MZ" + b"\x00" * 64 + PYINSTALLER_COOKIE)
            self.assertFalse(validate_downloaded_executable(str(small_exe))[0])

            non_mz = root / "non_mz.exe"
            non_mz.write_bytes(b"NO" + b"\x00" * (MIN_EXE_SIZE_BYTES - 2 - len(PYINSTALLER_COOKIE)) + PYINSTALLER_COOKIE)
            self.assertFalse(validate_downloaded_executable(str(non_mz))[0])

            no_cookie = root / "no_cookie.exe"
            no_cookie.write_bytes(b"MZ" + b"\x00" * (MIN_EXE_SIZE_BYTES - 2))
            self.assertFalse(validate_downloaded_executable(str(no_cookie))[0])

    def test_file_download_worker_resumes_with_range_and_verifies_sha256(self):
        payload = self._build_valid_pyinstaller_payload(MIN_EXE_SIZE_BYTES)
        total = len(payload)
        half = total // 2
        expected_sha = hashlib.sha256(payload).hexdigest()

        resp_attempt_1 = self._make_fake_response(
            [payload[:half], b""],
            status=200,
            headers={"Content-Length": str(total), "ETag": '"etag-v1"'},
        )
        resp_attempt_2 = self._make_fake_response(
            [payload[half:], b""],
            status=206,
            headers={
                "Content-Length": str(total - half),
                "Content-Range": f"bytes {half}-{total - 1}/{total}",
            },
        )
        seen_headers = []

        def fake_open(req, timeout=0):
            seen_headers.append(dict(req.headers))
            return resp_attempt_1 if len(seen_headers) == 1 else resp_attempt_2

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "update_new.tmp"
            worker = FileDownloadWorker(
                "https://example.invalid/DICOM_TPS_Harmonizer.exe",
                str(dest),
                expected_sha256=expected_sha,
                expected_size=total,
            )
            finished_paths = []
            errors = []
            progress_events = []
            worker.finished.connect(finished_paths.append)
            worker.error.connect(errors.append)
            worker.progress.connect(lambda p, s, d, t: progress_events.append((p, d, t)))

            with mock.patch("src.utils.updater._open_url_with_tls_fallback", side_effect=fake_open), \
                 mock.patch("src.utils.updater.time.sleep"):
                worker.run()

            self.assertEqual(errors, [])
            self.assertEqual(finished_paths, [str(dest)])
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(len(seen_headers), 2)
            self.assertNotIn("Range", seen_headers[0])
            self.assertEqual(seen_headers[1].get("Range"), f"bytes={half}-")
            self.assertEqual(seen_headers[1].get("If-range", seen_headers[1].get("If-Range")), '"etag-v1"')
            self.assertEqual(progress_events[-1], (100, total, total))

    def test_file_download_worker_resets_partial_on_http_416_and_retries(self):
        payload = self._build_valid_pyinstaller_payload(MIN_EXE_SIZE_BYTES)
        total = len(payload)
        half = total // 2

        resp_attempt_1 = self._make_fake_response(
            [payload[:half], b""],
            status=200,
            headers={"Content-Length": str(total)},
        )
        http_416 = urllib.error.HTTPError(
            "https://example.invalid/DICOM_TPS_Harmonizer.exe",
            416,
            "Range Not Satisfiable",
            {},
            io.BytesIO(b""),
        )
        resp_attempt_3 = self._make_fake_response(
            [payload, b""],
            status=200,
            headers={"Content-Length": str(total)},
        )
        seen_headers = []

        def fake_open(req, timeout=0):
            seen_headers.append(dict(req.headers))
            if len(seen_headers) == 1:
                return resp_attempt_1
            if len(seen_headers) == 2:
                raise http_416
            return resp_attempt_3

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "update_new.tmp"
            worker = FileDownloadWorker(
                "https://example.invalid/DICOM_TPS_Harmonizer.exe",
                str(dest),
                expected_size=total,
            )
            finished_paths = []
            errors = []
            worker.finished.connect(finished_paths.append)
            worker.error.connect(errors.append)

            with mock.patch("src.utils.updater._open_url_with_tls_fallback", side_effect=fake_open), \
                 mock.patch("src.utils.updater.time.sleep"):
                worker.run()

            self.assertEqual(errors, [])
            self.assertEqual(finished_paths, [str(dest)])
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(len(seen_headers), 3)
            self.assertIn("Range", seen_headers[1])
            self.assertNotIn("Range", seen_headers[2])

    def test_cleanup_old_exe_removes_stale_update_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            exe_path = root / "DICOM_TPS_Harmonizer.exe"
            exe_path.write_bytes(b"MZ")
            old_exe = root / "_old_DICOM_TPS_Harmonizer.exe"
            old_exe.write_bytes(b"old")
            bat = root / "_restart_update.bat"
            bat.write_text("@echo off", encoding="utf-8")
            tmp_file = root / "update_new.tmp"
            tmp_file.write_bytes(b"partial")
            keep = root / "keep_me.txt"
            keep.write_text("ok", encoding="utf-8")

            with mock.patch.object(sys, "executable", str(exe_path)):
                cleanup_old_exe()

            self.assertFalse(old_exe.exists())
            self.assertFalse(bat.exists())
            self.assertFalse(tmp_file.exists())
            self.assertTrue(exe_path.exists())
            self.assertTrue(keep.exists())

    def test_build_spec_excludes_unused_qt_opengl_binaries(self):
        from build_PyQt6 import _inject_spec_binary_exclusions

        sample_spec = (
            "# -*- mode: python ; coding: utf-8 -*-\n"
            "a = Analysis(['main.py'])\n"
            "pyz = PYZ(a.pure)\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            spec_path = Path(tmpdir) / "app.spec"
            spec_path.write_text(sample_spec, encoding="utf-8")
            _inject_spec_binary_exclusions(spec_path)
            patched = spec_path.read_text(encoding="utf-8")

            class _FakeAnalysis:
                binaries = [
                    ("PyQt5\\Qt5\\bin\\opengl32sw.dll", "x", "BINARY"),
                    ("PyQt6\\Qt6\\bin\\d3dcompiler_47.dll", "y", "BINARY"),
                    ("PyQt5\\Qt5\\bin\\Qt5Core.dll", "z", "BINARY"),
                    ("PyQt5/Qt5/plugins/platforms/qwindows.dll", "w", "BINARY"),
                ]
                pure = []

            ns = {
                "Analysis": lambda *args, **kwargs: _FakeAnalysis(),
                "PYZ": lambda pure: None,
            }
            exec(compile(patched, str(spec_path), "exec"), ns)
            kept = [item[0] for item in ns["a"].binaries]
            self.assertEqual(
                kept,
                [
                    "PyQt5\\Qt5\\bin\\Qt5Core.dll",
                    "PyQt5/Qt5/plugins/platforms/qwindows.dll",
                ],
            )


if __name__ == "__main__":
    unittest.main()
