#!/usr/bin/env python3
"""Exercise release validation without downloading driver sources."""

from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

import nvdriver
import resolve

site = runpy.run_path(str(Path(__file__).with_name("publish-site.py")))


class NvdriverRelease(unittest.TestCase):
    def test_resolver_reports_invalid_release_as_an_omission(self):
        with patch.object(resolve, "github", return_value={"tag_name": "master"}):
            info = resolve.nvdriver()
        self.assertIn("unexpected release tag", info["error"])
        self.assertNotIn("version", info)

    def test_publisher_requires_the_complete_stack(self):
        groups = site["packages_by_arch"]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            for target in groups.__globals__["TARGETS"]:
                for suffix in ("", "-modules"):
                    (path / f"linux-uflinux-{target}{suffix}-7.3.10-r1.apk").touch()
            self.assertEqual(len([apk for apk in groups(path)["x86_64"] if "nvdriver" in apk.name]), 2)
            for name in nvdriver.PACKAGES:
                (path / f"{name}-0.4.0-r1.apk").touch()
            self.assertEqual(len([apk for apk in groups(path)["x86_64"] if "nvdriver" in apk.name]), 5)
            (path / "uflinux-nvdriver-firmware-pre-gsp-0.4.0-r1.apk").unlink()
            with self.assertRaisesRegex(SystemExit, "mismatched NVDRIVER"):
                groups(path)


if __name__ == "__main__":
    unittest.main()
