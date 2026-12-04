import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from scripts.verify_package import ENTRY_POINTS, REQUIRED_FILES, inspect_wheel


class WheelContents(unittest.TestCase):
    def wheel(self, folder, omit=None, name="ashare-opening-monitor", entries=None):
        path = Path(folder) / "fixture.whl"
        with ZipFile(path, "w") as archive:
            for item in REQUIRED_FILES - {omit}:
                archive.writestr(item, "fixture")
            archive.writestr("fixture.dist-info/METADATA", "Metadata-Version: 2.4\nName: %s\nVersion: 1.0.0\n" % name)
            archive.writestr("fixture.dist-info/entry_points.txt", "[console_scripts]\n" +
                             "\n".join(key + " = " + value for key, value in (ENTRY_POINTS if entries is None else entries).items()))
        return path

    def test_complete_wheel_metadata_and_assets(self):
        with tempfile.TemporaryDirectory() as folder:
            result = inspect_wheel(self.wheel(folder))
            self.assertEqual(result["name"], "ashare-opening-monitor")
            self.assertTrue(result["required_resources_present"])

    def test_rejects_unknown_package_from_obsolete_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "Wrong package metadata"):
                inspect_wheel(self.wheel(folder, name="UNKNOWN"))

    def test_rejects_missing_frontend_asset(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "app.js"):
                inspect_wheel(self.wheel(folder, omit="ashare_monitor/web_static/app.js"))

    def test_rejects_missing_entrypoint(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "console entry point"):
                inspect_wheel(self.wheel(folder, entries={}))


if __name__ == "__main__":
    unittest.main()
