from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import skills


class ReviewFreeTests(unittest.TestCase):
    def test_only_licenses_or_nothing_merge_without_review(self) -> None:
        for changed, expected in (
            ([], True),
            (["skills/a/LICENSE", "skills/a/LICENSE.txt"], True),
            (["skills/a/SKILL.md"], False),
            (["skills/a/LICENSE", "skills/a/references/x.md"], False),
            (["skills/a/run.sh"], False),
        ):
            with self.subTest(changed=changed):
                self.assertIs(skills.is_review_free(changed), expected)

    def test_a_mode_change_counts_as_a_changed_file(self) -> None:
        old = {"files": {"skills/a/run.sh": "100644 x"}}
        new = {"files": {"skills/a/run.sh": "100755 x"}}
        self.assertEqual(skills.changed_files(old, new), ["skills/a/run.sh"])


if __name__ == "__main__":
    unittest.main()
