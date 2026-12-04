"""离线单元测试：解析、文件名、原子写入、配置迁移、取消机制。

运行：python -m unittest discover -s tests -v
"""
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import JLC3DDownload as app  # noqa: E402


class ModelParsingTests(unittest.TestCase):
    def test_reads_svgnode_model(self):
        shape = "SVGNODE~" + json.dumps({
            "attrs": {"c_etype": "outline3D", "uuid": "abc123", "title": "R0603"},
        })
        package = {
            "title": "R0603",
            "dataStr": json.dumps({
                "head": {"c_para": {"3DModel": "R0603"}},
                "shape": ["PAD~1", shape],
            }),
        }
        model, name = app.find_package_model({"packageDetail": package})
        self.assertEqual(model, "abc123")
        self.assertEqual(name, "R0603")

    def test_accepts_already_parsed_document(self):
        package = {"dataStr": {"shape": [
            "SVGNODE~" + json.dumps({"attrs": {"c_etype": "outline3D", "uuid": "dict-id"}}),
        ]}}
        self.assertEqual(app.find_package_model({"packageDetail": package})[0], "dict-id")

    def test_ignores_non_3d_nodes(self):
        package = {"dataStr": {"shape": [
            "SVGNODE~" + json.dumps({"attrs": {"c_etype": "outline", "uuid": "not-a-model"}}),
        ]}}
        self.assertEqual(app.find_package_model({"packageDetail": package}), (None, None))

    def test_rejects_invalid_model_ids(self):
        package = {"dataStr": {"shape": [
            "SVGNODE~" + json.dumps({"attrs": {"c_etype": "outline3D", "uuid": "../../etc/passwd"}}),
        ]}}
        self.assertEqual(app.find_package_model({"packageDetail": package}), (None, None))

    def test_reads_library_id_from_package_head(self):
        package = {"dataStr": {"head": {"uuid_3d": "lib-1"}}}
        self.assertEqual(app.find_library_id({"packageDetail": package}), "lib-1")

    def test_reads_library_id_from_symbol_document(self):
        result = {"dataStr": json.dumps({"head": {"uuid_3d": "lib-2"}})}
        self.assertEqual(app.find_library_id(result), "lib-2")

    def test_missing_package_is_not_an_error(self):
        self.assertEqual(app.find_package_model({}), (None, None))
        self.assertIsNone(app.find_library_id({}))


class FilenameTests(unittest.TestCase):
    def test_keeps_normal_code(self):
        self.assertEqual(app.safe_filename("C8734"), "C8734")

    def test_strips_path_separators(self):
        cleaned = app.safe_filename("..\\..\\evil")
        self.assertNotIn("\\", cleaned)
        self.assertNotIn("/", cleaned)
        self.assertTrue(cleaned)

    def test_escapes_windows_device_names(self):
        self.assertEqual(app.safe_filename("CON"), "_CON")


class AtomicWriteTests(unittest.TestCase):
    def test_writes_and_replaces_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "C8734.step"
            app.atomic_write(target, b"first")
            self.assertEqual(target.read_bytes(), b"first")
            app.atomic_write(target, b"second")
            self.assertEqual(target.read_bytes(), b"second")
            leftovers = [p.name for p in target.parent.iterdir() if p.name != target.name]
            self.assertEqual(leftovers, [])

    def test_reports_unusable_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x", encoding="utf-8")
            with self.assertRaises(app.JlcError):
                app.atomic_write(blocker / "C8734.step", b"data")


class CodeValidationTests(unittest.TestCase):
    def test_rejects_non_lcsc_code_before_network(self):
        client = app.JlcClient()
        with self.assertRaises(app.JlcError):
            client.resolve_model("STM32")
        with self.assertRaises(app.JlcError):
            client.resolve_model("")


class CancellationTests(unittest.TestCase):
    class SlowResponse:
        status_code = 200
        headers = {"Content-Length": "1000"}

        def iter_content(self, size):
            for _ in range(20):
                time.sleep(0.02)
                yield b"x" * 50

        def close(self):
            pass

    def test_download_stops_when_cancelled(self):
        client = app.JlcClient()
        cancelled = threading.Event()
        info = app.ModelInfo(code="C1", title="t", model_id="model-1")

        def fake_send(url, method="GET", data=None, stream=False):
            return self.SlowResponse()

        with mock.patch.object(client, "_send", side_effect=fake_send):
            timer = threading.Timer(0.1, cancelled.set)
            timer.start()
            with self.assertRaises(app.Cancelled):
                client.download_step(info, cancelled=cancelled)
            timer.cancel()


class SettingsTests(unittest.TestCase):
    def test_roundtrip_and_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            app_dir = tmp / "app"
            config = app_dir / "config.ini"
            legacy = tmp / "legacy" / "config.ini"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("[PATH]\nDownloadPath = " + str(tmp) + "\n", encoding="utf-8")

            with mock.patch.object(app, "APP_DIR", app_dir), \
                    mock.patch.object(app, "CONFIG_FILE", config), \
                    mock.patch.object(app, "LEGACY_CONFIG", legacy):
                settings = app.load_settings()
                self.assertEqual(settings["download_path"], str(tmp))
                self.assertTrue(config.exists())

                app.save_settings(tmp / "other")
                self.assertEqual(app.load_settings()["download_path"], str(tmp / "other"))


class UpdateTests(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(app.parse_version("v2.1.1"), (2, 1, 1))
        self.assertEqual(app.parse_version("JLC3D-Downloader v10.0.3"), (10, 0, 3))
        self.assertIsNone(app.parse_version("nightly"))

    def test_format_version(self):
        self.assertEqual(app.format_version((2, 1, 1)), "2.1.1")

    def test_update_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "update.json"
            with mock.patch.object(app, "UPDATE_STATE_FILE", state_file):
                app.save_update_state(last_check=123456)
                self.assertEqual(app.load_update_state()["last_check"], 123456)

    def test_skip_version_only_affects_automatic_checks(self):
        info = app.ReleaseInfo(version=(2, 2, 1), tag="v2.2.1", title="", notes="",
                               asset_name="", asset_url="", asset_size=0, sha256=None, page_url="")
        current = (2, 2, 0)
        skipped = {"skipped_version": "v2.2.1"}
        self.assertFalse(app.should_notify_update(info, current, skipped, manual=False))
        self.assertTrue(app.should_notify_update(info, current, skipped, manual=True))
        self.assertTrue(app.should_notify_update(info, current, {}, manual=False))

    def test_no_notification_for_same_or_older(self):
        current = (2, 2, 1)
        same = app.ReleaseInfo(version=(2, 2, 1), tag="v2.2.1", title="", notes="",
                               asset_name="", asset_url="", asset_size=0, sha256=None, page_url="")
        older = app.ReleaseInfo(version=(2, 2, 0), tag="v2.2.0", title="", notes="",
                                asset_name="", asset_url="", asset_size=0, sha256=None, page_url="")
        self.assertFalse(app.should_notify_update(same, current, {}, manual=True))
        self.assertFalse(app.should_notify_update(older, current, {}, manual=True))


class UpdateArchiveTests(unittest.TestCase):
    def test_prefers_zip_asset(self):
        assets = [
            {"name": "JLC3D-Downloader-v1-win64.exe"},
            {"name": "JLC3D-Downloader-v1-win64.zip"},
        ]
        asset, kind = app.select_asset(assets)
        self.assertEqual(kind, "zip")
        self.assertTrue(asset["name"].endswith(".zip"))

    def test_falls_back_to_exe_asset(self):
        asset, kind = app.select_asset([{"name": "JLC3D-Downloader-v1-win64.exe"}])
        self.assertEqual(kind, "exe")
        self.assertTrue(asset["name"].endswith(".exe"))

    def test_extract_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            archive = tmp / "update.zip"
            payload = b"MZ" + b"x" * 4096
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("JLC3D-Downloader.exe", payload)
            target = app.extract_update(archive, tmp / "out" / "app.exe")
            self.assertEqual(target.read_bytes(), payload)

    def test_extract_ignores_member_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            archive = tmp / "update.zip"
            payload = b"MZ" + b"y" * 1024
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("../../evil.exe", payload)
            target = app.extract_update(archive, tmp / "app.exe")
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse((tmp.parent / "evil.exe").exists())

    def test_extract_rejects_multiple_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "update.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("a.exe", b"a")
                bundle.writestr("b.exe", b"b")
            with self.assertRaises(app.JlcError):
                app.extract_update(archive, Path(tmp) / "app.exe")


if __name__ == "__main__":
    unittest.main()
