#!/usr/bin/env python3
"""Exercise the checks that gate packaging and publishing Bcachefs."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("verify_bcachefs", Path(__file__).with_name("verify-bcachefs.py"))
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class BcachefsVerificationTests(unittest.TestCase):
    def test_release_module_checks(self):
        source = {"version": "1.40.2", "url": "https://example.test/bcachefs", "sha256": "a" * 64}
        abi = "7.3.10-uflinux-ppc64le"
        metadata = {"target": "ppc64le", "abi": abi, "bcachefs": {**source, "module": checker.MODULE}}
        fields = {"version": source["version"], "vermagic": f"{abi} SMP", "signer": "test key"}
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            modules = root / "lib/modules" / abi
            module = modules / checker.MODULE
            module.parent.mkdir(parents=True)
            with self.assertRaisesRegex(SystemExit, "exactly one"):
                checker.verify(root, metadata, source, root / "certificate", signed=True)
            module.touch()
            deps = modules / "modules.dep"
            deps.write_text(f"{checker.MODULE}:\n")
            with (patch.object(checker, "field", side_effect=lambda _, name, __: fields[name]),
                  patch.object(checker.subprocess, "check_output", return_value="subject=\n commonName = test key\n")):
                checker.verify(root, metadata, source, root / "certificate", signed=True)
                for name, value, message in (("version", "1.39.0", "version differs"),
                                             ("vermagic", "wrong SMP", "ABI differs"),
                                             ("signer", "wrong key", "wrong signer")):
                    with self.subTest(field=name), patch.dict(fields, {name: value}):
                        with self.assertRaisesRegex(SystemExit, message):
                            checker.verify(root, metadata, source, root / "certificate", signed=True)
                deps.write_text(f"{checker.MODULE}: kernel/lib/missing.ko.zst\n")
                with self.assertRaisesRegex(SystemExit, "dependencies are incomplete"):
                    checker.verify(root, metadata, source, root / "certificate", signed=True)


if __name__ == "__main__":
    unittest.main()
