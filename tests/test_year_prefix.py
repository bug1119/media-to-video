import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from media_to_video import main


class YearPrefixTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def outputs(self, directory, *extra):
        with (
            patch.object(sys, "argv", ["media_to_video.py", str(directory), "--audio-mode", "original", *extra]),
            patch("media_to_video.shutil.which", return_value="ffmpeg"),
            patch("media_to_video.render_directory", return_value=(1, 0)) as render,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        return [str(call.args[1].relative_to(self.root)) for call in render.call_args_list]

    def make(self, parent, *names):
        for name in names:
            (self.root / parent / name).mkdir(parents=True)
            (self.root / parent / name / "a.jpg").touch()
        return self.root / parent

    def test_batch_prefixes_only_non_date_directories(self):
        year = self.make("2016", "20160103", "201602", "2016智安 中班", "other", "智安中班")
        self.assertEqual(self.outputs(year), [
            "2016/201601.mp4", "2016/201602.mp4", "2016/2016智安 中班.mp4", "2016/2016other.mp4", "2016/2016智安中班.mp4"])
        self.assertEqual(self.outputs(year, "--date-group", "none", "--output", str(self.root / "out")), [
            "out/20160103.mp4", "out/201602.mp4", "out/2016智安 中班.mp4", "out/2016other.mp4", "out/2016智安中班.mp4"])

    def test_direct_and_recursive_default_name(self):
        year = self.make("2016", "other")
        self.assertEqual(self.outputs(year / "other"), ["2016other.mp4"])
        self.assertEqual(self.outputs(year / "other", "--recursive"), ["2016other.mp4"])
        self.assertEqual(self.outputs(year / "other", "--output", str(self.root / "mine.mp4")), ["mine.mp4"])
        self.assertEqual(self.outputs(year, "--recursive"), ["2016.mp4"])

    def test_name_starting_with_digits_is_not_mistaken_for_a_month(self):
        year = self.make("2016", "15游智安 中班下學期")
        self.assertEqual(self.outputs(year), ["2016/201615游智安 中班下學期.mp4"])

    def test_parent_that_is_not_a_year_is_unchanged(self):
        self.assertEqual(self.outputs(self.make("albums", "trip")), ["albums/trip.mp4"])

    def test_existing_prefixed_output_is_skipped(self):
        year = self.make("2016", "other")
        (year / "2016other.mp4").write_bytes(b"existing")
        self.assertEqual(self.outputs(year), [])


if __name__ == "__main__":
    unittest.main()
