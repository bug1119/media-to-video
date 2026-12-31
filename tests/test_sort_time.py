import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from media_to_video import collect_media, main, media_timestamp, sort_by_time


def exif(taken, offset=None, subsec=None, order="<"):
    """Minimal TIFF block: IFD0 -> Exif IFD holding the given capture-time tags."""
    tags = [(0x9003, taken)] + ([(0x9011, offset)] if offset else []) + ([(0x9291, subsec)] if subsec else [])
    tags.sort()
    header = (b"II*\0" if order == "<" else b"MM\0*") + struct.pack(order + "I", 8)
    ifd0 = struct.pack(order + "HHHII", 1, 0x8769, 4, 1, 26) + bytes(4)
    data_at = 26 + 2 + 12 * len(tags) + 4
    entries, data = b"", b""
    for tag, text in tags:
        raw = text.encode() + b"\0"
        entries += struct.pack(order + "HHI", tag, 2, len(raw))
        if len(raw) <= 4:
            entries += raw.ljust(4, b"\0")
        else:
            entries += struct.pack(order + "I", data_at + len(data))
            data += raw
    return header + ifd0 + struct.pack(order + "H", len(tags)) + entries + bytes(4) + data


def jpeg(path, *args, **kwargs):
    body = b"Exif\0\0" + exif(*args, **kwargs)
    path.write_bytes(b"\xff\xd8\xff\xe1" + struct.pack(">H", len(body) + 2) + body + b"\xff\xd9")
    return path


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


@contextlib.contextmanager
def taipei():
    with patch.dict(os.environ, {"TZ": "Asia/Taipei"}):
        time.tzset()
        try:
            yield
        finally:
            pass
    time.tzset()


def probe(tags, streams=({"codec_type": "video"},)):
    return subprocess.CompletedProcess([], 0, json.dumps({"format": {"tags": tags}, "streams": list(streams)}), "")


class SortTimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_exif_without_offset_is_local_time(self):
        for order in "<>":
            photo = jpeg(self.root / "a.jpg", "2015:08:29 13:20:01", order=order)
            with taipei():
                self.assertEqual(media_timestamp(photo), (utc(2015, 8, 29, 5, 20, 1), "exif"))

    def test_exif_offset_and_subseconds(self):
        photo = jpeg(self.root / "a.jpg", "2015:08:29 13:20:01", offset="+09:00", subsec="5")
        with taipei():
            self.assertEqual(media_timestamp(photo), (utc(2015, 8, 29, 4, 20, 1) + 0.5, "exif"))

    def test_png_exif_chunk(self):
        photo = self.root / "a.png"
        photo.write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\0eXIf" + exif("2015:08:29 13:20:01", offset="+00:00"))
        self.assertEqual(media_timestamp(photo), (utc(2015, 8, 29, 13, 20, 1), "exif"))

    def test_missing_invalid_or_truncated_exif_uses_mtime(self):
        good = jpeg(self.root / "good.jpg", "2015:08:29 13:20:01").read_bytes()
        cases = [b"", b"not a photo", good[:40], good.replace(b"2015:08:29", b"0000:00:00")]
        for index, content in enumerate(cases):
            photo = self.root / f"{index}.jpg"
            photo.write_bytes(content)
            os.utime(photo, (1000, 1000))
            self.assertEqual(media_timestamp(photo), (1000, "mtime"), content[:20])

    def test_video_tags(self):
        clip = self.root / "a.mov"
        clip.touch()
        os.utime(clip, (1000, 1000))
        apple = "com.apple.quicktime.creationdate"
        cases = [
            ({"creation_time": "2015-08-29T05:20:01.000000Z"}, (utc(2015, 8, 29, 5, 20, 1), "creation_time")),
            ({"creation_time": "2020-01-01T00:00:00Z", apple: "2015-08-29T13:20:01+08:00"},
             (utc(2015, 8, 29, 5, 20, 1), apple)),
            ({"creation_time": "1904-01-01T00:00:00Z"}, (1000, "mtime")),
            ({}, (1000, "mtime")),
        ]
        for tags, expected in cases:
            with patch("media_to_video.subprocess.run", return_value=probe(tags)):
                self.assertEqual(media_timestamp(clip), expected)

    def test_photos_and_videos_interleave_across_timezones(self):
        (self.root / "z").mkdir()
        first = jpeg(self.root / "z" / "first.jpg", "2015:08:29 13:00:00")
        clip = self.root / "clip.mov"
        clip.touch()
        last = jpeg(self.root / "a.jpg", "2015:08:29 14:00:00")
        with (
            taipei(), contextlib.redirect_stdout(io.StringIO()),
            patch("media_to_video.subprocess.run", return_value=probe({"creation_time": "2015-08-29T05:30:00Z"})),
        ):
            self.assertEqual(sort_by_time([last, clip, first]), [first, clip, last])

    def test_unreadable_video_is_skipped(self):
        photo = jpeg(self.root / "a.jpg", "2015:08:29 13:00:00")
        clip = self.root / "bad.mov"
        clip.touch()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch(
            "media_to_video.subprocess.run", side_effect=subprocess.CalledProcessError(1, "ffprobe"),
        ):
            self.assertEqual(sort_by_time([clip, photo]), [photo])
        self.assertIn("bad.mov", out.getvalue())

    def test_all_videos_disables_filters(self):
        clips = [self.root / f"clip{i:02d}.mp4" for i in range(11)] + [self.root / "VIDEO_1.mp4"]
        for clip in clips:
            clip.touch()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(collect_media(self.root, self.root / "out.mp4"), [])
            self.assertEqual(collect_media(self.root, self.root / "out.mp4", all_videos=True), clips)

    def test_cli_recursive_sort_time(self):
        source = self.root / "旅遊"
        (source / "甲" / "乙").mkdir(parents=True)
        late = jpeg(source / "a.jpg", "2015:08:30 10:00:00")
        early = jpeg(source / "甲" / "乙" / "z.jpg", "2015:08:29 10:00:00")
        base = ["media_to_video.py", str(source), "--recursive", "--audio-mode", "original",
                "--output", str(self.root / "out.mp4")]
        for extra, expected in (([], [late, early]), (["--sort", "time"], [early, late])):
            with (
                patch.object(sys, "argv", base + extra),
                patch("media_to_video.shutil.which", return_value="ffmpeg"),
                patch("media_to_video.render_directory", return_value=(2, 0)) as render,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
            self.assertEqual(render.call_args.args[0], expected)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
    def test_real_render_photo_video_photo(self):
        source = self.root / "trip"
        (source / "sub").mkdir(parents=True)

        def ffmpeg(*args):
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True)

        for name, color, taken in (("z.jpg", "red", "13:00:00"), ("a.jpg", "blue", "14:00:00")):
            plain = self.root / name
            ffmpeg("-f", "lavfi", "-i", f"color={color}:s=320x240", "-frames:v", "1", str(plain))
            body = b"Exif\0\0" + exif(f"2015:08:29 {taken}", offset="+08:00")
            data = plain.read_bytes()
            (source / name).write_bytes(data[:2] + b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body + data[2:])
        ffmpeg("-f", "lavfi", "-i", "color=lime:s=320x240:d=1", "-metadata",
               "creation_time=2015-08-29T05:30:00Z", str(source / "sub" / "video_m.mp4"))
        output = self.root / "trip.mp4"
        with (
            patch.object(sys, "argv", ["media_to_video.py", str(source), "--recursive", "--sort", "time",
                                      "--all-videos", "--audio-mode", "original", "--photo-duration", "1",
                                      "--resolution", "320x240", "--output", str(output)]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        dominant = []
        for second in ("0.5", "1.5", "2.5"):
            pixel = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-ss", second, "-i", str(output), "-frames:v", "1",
                 "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                check=True, capture_output=True).stdout
            dominant.append("rgb"[max(range(3), key=lambda i: pixel[i])])
        self.assertEqual(dominant, ["r", "g", "b"])


if __name__ == "__main__":
    unittest.main()
