import contextlib
import csv
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from find_duplicate_photos import folder_pair, main


class DuplicateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def run_main(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main([str(arg) for arg in args]), code)
        return out.getvalue()

    def groups(self, *args):
        report = self.root / "report.csv"
        report.unlink(missing_ok=True)
        self.run_main(*args, "--csv", report)
        found = {}
        with report.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                found.setdefault(row["group"], []).append(str(Path(row["path"]).relative_to(self.root)))
        return sorted(found.values())

    def test_same_content_with_different_names_and_folders(self):
        self.write("a/一.jpg", b"same")
        self.write("b/deep/two.JPG", b"same")
        self.write("b/three.png", b"same")
        self.write("a/other.jpg", b"diff")
        self.assertEqual(self.groups(self.root), [["a/一.jpg", "b/deep/two.JPG", "b/three.png"]])

    def test_difference_in_the_middle_needs_full_comparison(self):
        head, tail = b"h" * 100_000, b"t" * 100_000
        for name, middle in (("a.jpg", b"1"), ("b.jpg", b"2"), ("c.jpg", b"1")):
            self.write(name, head + middle * 1000 + tail)
        self.assertEqual(self.groups(self.root), [["a.jpg", "c.jpg"]])
        self.assertEqual(self.groups(self.root, "--quick"), [["a.jpg", "b.jpg", "c.jpg"]])

    def test_difference_just_past_the_first_sample(self):
        self.write("a.jpg", b"x" * 65_536 + b"1" + b"x" * 40_000)
        self.write("b.jpg", b"x" * 65_536 + b"2" + b"x" * 40_000)
        self.assertEqual(self.groups(self.root), [])

    def test_ignored_files_and_overlapping_arguments(self):
        original = self.write("a/one.jpg", b"same")
        for name in ("a/._one.jpg", "a/@eaDir/one.jpg", "a/one.txt", "a/clip.mp4"):
            self.write(name, b"same")
        (self.root / "a/link.jpg").symlink_to(original)
        os.link(original, self.root / "a/hard.jpg")
        self.write("a/empty1.jpg", b"")
        self.write("a/empty2.jpg", b"")
        self.assertEqual(self.groups(self.root, self.root / "a"), [])
        self.assertEqual(self.groups(self.root, "--include-videos"), [["a/clip.mp4", "a/hard.jpg"]])

    def test_copied_tree_is_summarised_as_one_pair(self):
        for year in ("2016", "2018"):
            for folder in ("x", "y"):
                self.write(f"{year}/trip/{folder}/{folder}.jpg", folder.encode())
        text = self.run_main(self.root)
        self.assertIn(f"2 組  {self.root}/2016/trip\n        ↔ {self.root}/2018/trip", text)
        self.assertEqual(folder_pair(Path("/r/a/1.jpg"), Path("/r/a/2.jpg")), (Path("/r/a"), Path("/r/a")))

    def test_files_are_untouched_and_csv_is_not_overwritten(self):
        self.write("a.jpg", b"same")
        self.write("b.jpg", b"same")
        existing = self.write("old.csv", b"keep")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            main([str(self.root), "--csv", str(existing)])
        self.run_main(self.root)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["a.jpg", "b.jpg", "old.csv"])
        self.assertEqual(existing.read_bytes(), b"keep")

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_file_is_reported(self):
        self.write("a.jpg", b"same")
        blocked = self.write("b.jpg", b"same")
        blocked.chmod(0)
        self.assertIn("無法讀取", self.run_main(self.root, code=1))


if __name__ == "__main__":
    unittest.main()
