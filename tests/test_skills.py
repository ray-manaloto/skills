from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import skills


class ChangedFilesTests(unittest.TestCase):
    def test_a_mode_change_counts_as_a_changed_file(self) -> None:
        old = {"files": {"skills/a/run.sh": "100644 x"}}
        new = {"files": {"skills/a/run.sh": "100755 x"}}
        self.assertEqual(skills.changed_files(old, new), ["skills/a/run.sh"])

    def test_only_a_sync_without_changed_files_merges_by_itself(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flag = root / "auto-merge"
            text = "old\n"

            def build(_sources: object, _commits: object, out: Path, _work: Path) -> dict:
                (out / "a").mkdir(parents=True)
                (out / "a" / "LICENSE").write_text(text, encoding="utf-8")
                return {}

            source = {"name": "s", "repo": "o/s", "branch": "main", "path": "skills", "skills": ["a"], "spdx": "MIT"}
            with (
                mock.patch.multiple(
                    skills,
                    SKILLS_DIR=root / "skills",
                    LOCK_FILE=root / "lock.json",
                    NOTICE_FILE=root / "NOTICE.md",
                    load_sources=lambda: [source],
                    build=build,
                    check_manifests=lambda: None,
                ),
                mock.patch.object(skills, "resolve_branch", side_effect=["1" * 40, "2" * 40, "3" * 40]),
            ):
                skills.cmd_update(None, None)
                skills.cmd_update(None, flag)
                self.assertEqual(flag.read_text(encoding="utf-8"), "true\n")
                text = "new\n"
                skills.cmd_update(None, flag)
                self.assertEqual(flag.read_text(encoding="utf-8"), "false\n")


if __name__ == "__main__":
    unittest.main()
