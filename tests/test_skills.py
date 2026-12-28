from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import skills


class ChangedFilesTests(unittest.TestCase):
    def test_a_mode_change_counts_as_a_changed_file(self) -> None:
        old = {"files": {"skills/a/run.sh": "100644 x"}}
        new = {"files": {"skills/a/run.sh": "100755 x"}}
        self.assertEqual(skills.changed_files(old, new), ["skills/a/run.sh"])


if __name__ == "__main__":
    unittest.main()
