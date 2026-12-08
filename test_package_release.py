"""Unit and isolated smoke tests for package_release.py."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

import package_release

ROOT = Path(__file__).resolve().parent


class TestPackageRelease(unittest.TestCase):
    def test_validate_release_inputs_detects_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_repo = Path(tmp)
            shutil.copyfile(ROOT / "compatibility.json", tmp_repo / "compatibility.json")
            shutil.copyfile(ROOT / "providers.json", tmp_repo / "providers.json")
            (tmp_repo / "VERSION").write_text("9.9.9\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                package_release.validate_release_inputs(tmp_repo)
            self.assertIn("Version mismatch", str(ctx.exception))

    def test_check_archive_members_rejects_forbidden_files(self) -> None:
        expected = sorted(package_release.RELEASE_FILES)
        top = "clhub-v0.5.0"
        members_with_log = [f"{top}/{rel}" for rel in expected] + [f"{top}/bridge_debug.log"]
        with self.assertRaises(RuntimeError):
            package_release._check_archive_members(members_with_log, top, expected)

        members_with_git = [f"{top}/{rel}" for rel in expected] + [f"{top}/.git/HEAD"]
        with self.assertRaises(RuntimeError):
            package_release._check_archive_members(members_with_git, top, expected)

    def test_build_and_verify_release_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "release-out"
            summary = package_release.build_release(repo_dir=ROOT, output_dir=out_dir)
            version = summary["version"]

            self.assertEqual(version, (ROOT / "VERSION").read_text(encoding="utf-8").strip())
            self.assertTrue((out_dir / f"clhub-v{version}.tar.gz").is_file())
            self.assertTrue((out_dir / f"clhub-v{version}.zip").is_file())
            self.assertTrue((out_dir / "compatibility.json").is_file())
            self.assertTrue((out_dir / "SHA256SUMS").is_file())
            self.assertTrue((out_dir / "release-manifest.json").is_file())

            meta = json.loads((out_dir / "release-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["file_count"], len(package_release.RELEASE_FILES))

            checks = package_release.verify_release(output_dir=out_dir, version=version)
            self.assertTrue(any("SHA256SUMS verified" in c for c in checks))
            self.assertTrue(any("test_governance_boundaries.py" in c for c in checks))


if __name__ == "__main__":
    unittest.main()
