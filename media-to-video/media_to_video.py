#!/usr/bin/env python3
"""Combine photos and videos from a directory into one MP4 using ffmpeg."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".wma"}
MAX_VIDEO_BYTES = 200_000_000
MAX_VIDEO_COUNT = 10
MIN_CAPTURE_YEAR = 1980  # Earlier dates are unset clocks, such as QuickTime's 1904 epoch.
DEFAULT_MUSIC_DIRECTORY = Path("/Volumes/photo/picture/YouTube-Audio-Library")
RESOLUTION_TIERS = (
    ("4K", 3840, 2160),
    ("2K", 2560, 1440),
    ("1080p", 1920, 1080),
)
LOGGER = logging.getLogger(__name__)


def report(message: str) -> None:
    print(message)
    LOGGER.info(message)


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        LOGGER.error(message)
        super().error(message)


def run(command: list[str]) -> None:
    if command[0] == "ffmpeg":
        command = [command[0], "-nostdin", *command[1:]]
    LOGGER.info("執行指令：%s", command)
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.stderr:
        LOGGER.log(logging.ERROR if result.returncode else logging.INFO, result.stderr.rstrip())
        print(result.stderr, end="", file=sys.stderr)
    result.check_returncode()


def has_audio(path: Path) -> bool:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=index", "-of", "json", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return bool(json.loads(result.stdout).get("streams"))


def dimensions(path: Path) -> tuple[int, int]:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    streams = json.loads(result.stdout).get("streams", [])
    if not streams or not streams[0].get("width") or not streams[0].get("height"):
        detail = f"; {result.stderr.strip()}" if result.stderr.strip() else ""
        raise ValueError(f"cannot determine dimensions: {path}{detail}")
    return int(streams[0]["width"]), int(streams[0]["height"])


def auto_resolution(media: list[Path]) -> tuple[int, int]:
    videos = [path for path in media if path.suffix.lower() in VIDEO_EXTENSIONS]
    sources = videos or media
    source_type = "video" if videos else "photo"
    measured = [(path, dimensions(path)) for path in sources]
    minimum_long = min(max(width, height) for _, (width, height) in measured)
    minimum_short = min(min(width, height) for _, (width, height) in measured)

    for label, width, height in RESOLUTION_TIERS:
        if minimum_long >= width and minimum_short >= height:
            report(
                f"Auto resolution: {label} ({width}x{height}); "
                f"lowest {source_type} source bounds are {minimum_long}x{minimum_short}."
            )
            return width, height

    width, height = RESOLUTION_TIERS[-1][1:]
    report(
        f"Auto resolution: 1080p ({width}x{height}); lowest {source_type} source bounds are "
        f"{minimum_long}x{minimum_short}, so smaller sources will be upscaled."
    )
    return width, height


def video_filter(width: int, height: int, fps: int, fit: str) -> str:
    if fit == "crop":
        size = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}"
        )
    else:
        size = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
        )
    return f"{size},setsar=1,fps={fps},format=yuv420p"


def convert_photo_to_jpg(source: Path, output: Path) -> None:
    report(f"轉換圖片為 JPG：{source.name}")
    if source.suffix.lower() in {".heic", ".heif"} and shutil.which("sips"):
        run(["sips", "-s", "format", "jpeg", str(source), "--out", str(output)])
        return
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
        "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "2", "-update", "1", str(output),
    ])


def render_photo(
    source: Path, output: Path, duration: float, width: int, height: int, fps: int, fit: str,
    threads: int = 4,
) -> None:
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-loop", "1", "-framerate", str(fps), "-i", str(source),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-t", str(duration), "-vf", video_filter(width, height, fps, fit),
        "-c:v", "libx264", "-threads:v", str(threads), "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
        str(output),
    ])


def render_video(
    source: Path, output: Path, width: int, height: int, fps: int, fit: str,
    threads: int = 4,
) -> None:
    source_has_audio = has_audio(source)
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    if not source_has_audio:
        command += [
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        ]
    command += [
        "-map", "0:v:0", "-map", "0:a:0" if source_has_audio else "1:a:0",
        "-vf", video_filter(width, height, fps, fit),
        "-c:v", "libx264", "-threads:v", str(threads), "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-shortest", "-movflags", "+faststart", str(output),
    ]
    run(command)


def concat_segments(segments: list[Path], output: Path, workdir: Path) -> None:
    concat_file = workdir / "segments.txt"

    def quote(path: Path) -> str:
        return path.as_posix().replace("'", "'\\''")

    concat_file.write_text(
        "".join(f"file '{quote(path)}'\n" for path in segments), encoding="utf-8",
    )
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(concat_file),
        "-c", "copy", "-movflags", "+faststart", str(output),
    ])


def media_duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    )
    duration = float(json.loads(result.stdout)["format"]["duration"])
    if not 0 < duration < float("inf"):
        raise ValueError(f"invalid duration: {path}")
    return duration


def build_music_playlist(source: Path, first: Path, tracks: list[Path], workdir: Path) -> Path:
    target = media_duration(source)
    playlist = []
    elapsed = 0.0
    normalized = {}
    previous = None
    while elapsed < target:
        remaining = [track for track in tracks if track != first] if not playlist else list(tracks)
        random.shuffle(remaining)
        cycle = [first, *remaining] if not playlist else remaining
        if len(cycle) > 1 and cycle[0] == previous:
            cycle[0], cycle[1] = cycle[1], cycle[0]
        for track in cycle:
            if track not in normalized:
                audio = workdir / f"music-{len(normalized):06d}.wav"
                run([
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(track),
                    "-vn", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(audio),
                ])
                normalized[track] = (audio, media_duration(audio))
            audio, duration = normalized[track]
            report(f"背景音樂接續：{track}（起始 {elapsed:.2f} 秒）")
            playlist.append(audio)
            elapsed += duration
            previous = track
            if elapsed >= target:
                break
    manifest = workdir / "music-playlist.txt"
    def quote(path: Path) -> str:
        return path.as_posix().replace("'", "'\\''")
    manifest.write_text(
        "".join(f"file '{quote(path)}'\n" for path in playlist), encoding="utf-8",
    )
    return manifest


def add_music(source: Path, music: Path, output: Path, mode: str, volume: float) -> None:
    if mode == "music":
        audio_filter = f"[1:a]volume={volume}[music]"
        audio_map = "[music]"
    else:
        audio_filter = (
            f"[0:a]volume=1.0[original];[1:a]volume={volume}[music];"
            "[original][music]amix=inputs=2:duration=first:dropout_transition=2[audio]"
        )
        audio_map = "[audio]"
    music_input = (["-f", "concat", "-safe", "0", "-i", str(music)] if music.suffix == ".txt"
                   else ["-stream_loop", "-1", "-i", str(music)])
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
        *music_input, "-filter_complex", audio_filter,
        "-map", "0:v:0", "-map", audio_map, "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
        str(output),
    ])


def parse_resolution(value: str) -> tuple[int, int] | None:
    value = value.strip().lower()
    if value == "auto":
        return None
    presets = {
        "720p": (1280, 720),
        "1080p": (1920, 1080),
        "2k": (2560, 1440),
        "4k": (3840, 2160),
    }
    if value in presets:
        return presets[value]
    try:
        width, height = (int(part) for part in value.lower().split("x", 1))
    except (ValueError, TypeError):
        raise argparse.ArgumentTypeError("resolution must be auto, 720p, 1080p, 2k, 4k or WIDTHxHEIGHT") from None
    if width <= 0 or height <= 0 or width % 2 or height % 2:
        raise argparse.ArgumentTypeError("resolution dimensions must be positive even numbers")
    return width, height


def directory_date(name: str) -> date | None:
    match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})\d*|(\d{4})-(\d{2})-(\d{2})", name)
    if not match:
        return None
    parts = match.groups()[:3] if match.group(1) else match.groups()[3:]
    try:
        return date(*(int(part) for part in parts))
    except ValueError:
        return None


def directory_group_date(name: str, mode: str) -> date | None:
    if mode != "month":
        return directory_date(name)
    match = re.match(r"^(\d{4})-?(\d{2})", name)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), 1)
    except ValueError:
        return None


def date_group_name(day: date, mode: str) -> str:
    if mode == "week":
        year, week, _ = day.isocalendar()
        return f"{year}-W{week:02d}"
    return day.strftime("%Y%m")


def directory_output_name(directory: Path) -> str:
    """Prefix non-date directories with the year when they sit inside a year directory."""
    year, name = directory.parent.name, directory.name
    if (re.fullmatch(r"(?:19|20)\d{2}", year) and not name.startswith(year)
            and directory_group_date(name, "month") is None):
        return f"{year}-{name}"
    return name


def exif_timestamp(path: Path) -> float | None:
    """Read the EXIF capture time; times without an offset are local to this computer."""
    with path.open("rb") as file:
        # JPEG keeps EXIF in its header; other containers may store it anywhere.
        data = file.read(262_144 if path.suffix.lower() in {".jpg", ".jpeg"} else -1)
    marker = re.search(rb"(?:Exif\0\0|eXIf|EXIF.{4})(?=II\*\0|MM\0\*)", data, re.DOTALL)
    if not marker:
        return None
    tiff = data[marker.end():]
    order = "<" if tiff[:2] == b"II" else ">"

    def entries(offset: int) -> dict[int, bytes]:
        found = {}
        for index in range(struct.unpack_from(order + "H", tiff, offset)[0]):
            tag, kind, count = struct.unpack_from(order + "HHI", tiff, offset + 2 + index * 12)
            position = offset + 10 + index * 12
            if kind == 2:
                start = position if count <= 4 else struct.unpack_from(order + "I", tiff, position)[0]
                found[tag] = tiff[start:start + count].split(b"\0")[0].strip()
            else:
                found[tag] = tiff[position:position + 4]
        return found

    try:
        main_tags = entries(struct.unpack_from(order + "I", tiff, 4)[0])
        tags = entries(struct.unpack(order + "I", main_tags[0x8769])[0]) if 0x8769 in main_tags else {}
        # DateTimeOriginal, DateTimeDigitized, then the file's DateTime.
        for value, offset in ((tags.get(0x9003), tags.get(0x9011)), (tags.get(0x9004), tags.get(0x9012)),
                              (main_tags.get(0x0132), tags.get(0x9010))):
            try:
                moment = datetime.strptime((value or b"").decode("ascii"), "%Y:%m:%d %H:%M:%S")
                if moment.year < MIN_CAPTURE_YEAR:
                    continue
                zone = re.fullmatch(rb"([+-])(\d{2}):(\d{2})", offset or b"")
                if zone:
                    shift = timedelta(hours=int(zone[2]), minutes=int(zone[3]))
                    moment = moment.replace(tzinfo=timezone(-shift if zone[1] == b"-" else shift))
                subsecond = tags.get(0x9291, b"") if value == tags.get(0x9003) else b""
                return moment.timestamp() + (float(b"0." + subsecond) if subsecond.isdigit() else 0)
            except (ValueError, OverflowError):
                continue
    except struct.error:
        pass
    return None


def video_timestamp(path: Path) -> tuple[float, str] | None:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format_tags:stream=codec_type:stream_tags=creation_time", "-of", "json", str(path),
        ],
        check=True, capture_output=True, text=True,
    )
    info = json.loads(result.stdout)
    streams = [stream for stream in info.get("streams", []) if stream.get("codec_type") == "video"]
    if not streams:
        raise ValueError("沒有視訊軌")
    sources = [info.get("format", {}).get("tags", {})] + [stream.get("tags", {}) for stream in streams]
    # Apple's tag keeps the original capture time when creation_time is rewritten on export.
    for name in ("com.apple.quicktime.creationdate", "creation_time"):
        for tags in sources:
            try:
                value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", tags.get(name, "").replace("Z", "+00:00"))
                moment = datetime.fromisoformat(value)
                if moment.year < MIN_CAPTURE_YEAR:
                    continue
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                return moment.timestamp(), name
            except (ValueError, OverflowError):
                continue
    return None


def media_timestamp(path: Path) -> tuple[float, str]:
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        captured = video_timestamp(path)
        if captured:
            return captured
    else:
        taken = exif_timestamp(path)
        if taken is not None:
            return taken, "exif"
    return path.stat().st_mtime, "mtime"


def sort_by_time(media: list[Path]) -> list[Path]:
    report(f"讀取 {len(media)} 個素材的拍攝時間...")

    def stamp(path: Path) -> tuple[float, str, Path] | None:
        try:
            return (*media_timestamp(path), path)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            report(f"跳過素材：{path}（無法讀取：{error}）")
            return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        stamped = [item for item in executor.map(stamp, media) if item]
    stamped.sort(key=lambda item: (item[0], str(item[2]).casefold()))
    for timestamp, source, path in stamped:
        LOGGER.info("排序：%s [%s] %s", datetime.fromtimestamp(timestamp).isoformat(" "), source, path)
    fallback = sum(source == "mtime" for _, source, _ in stamped)
    report(f"依時間排序：{len(stamped)} 個素材，其中 {fallback} 個沒有拍攝時間，改用檔案修改時間。")
    return [path for _, _, path in stamped]


def collect_media(
    directory: Path, output: Path, photos_only: bool = False, all_videos: bool = False,
) -> list[Path]:
    extensions = PHOTO_EXTENSIONS if photos_only else PHOTO_EXTENSIONS | VIDEO_EXTENSIONS
    candidates = sorted(
        (
            path for path in directory.iterdir()
            if path.is_file() and path.suffix.lower() in extensions
            and path.resolve() != output
        ),
        key=lambda path: path.name.casefold(),
    )
    video_count = sum(path.suffix.lower() in VIDEO_EXTENSIONS for path in candidates)
    media = []
    for path in candidates:
        if path.suffix.lower() in VIDEO_EXTENSIONS and not all_videos:
            reasons = []
            if video_count > MAX_VIDEO_COUNT:
                reasons.append(f"目錄內有 {video_count} 部影片，超過 {MAX_VIDEO_COUNT} 部")
            if path.name.casefold().startswith("video"):
                reasons.append("檔名以 video 開頭")
            if path.stat().st_size > MAX_VIDEO_BYTES:
                reasons.append("檔案大於 200 MB")
            if reasons:
                report(f"排除影片：{path}（{'；'.join(reasons)}）")
                continue
        media.append(path)
    return media


def collect_recursive_media(
    directory: Path, output: Path, music_path: Path | None, all_videos: bool = False,
) -> list[Path]:
    media = []
    for root, children, _ in os.walk(directory):
        folder = Path(root)
        children[:] = sorted(
            (name for name in children
             if not (folder / name).is_symlink()
             and (folder / name).resolve() != music_path),
            key=str.casefold,
        )
        media.extend(collect_media(folder, output, all_videos=all_videos))
    return sorted(media, key=lambda path: path.relative_to(directory).as_posix().casefold())


def render_directory(
    media: list[Path], output: Path, args: argparse.Namespace, started: float,
) -> tuple[int, int]:
    music = random.choice(args.music_files) if args.music_files else None
    if music:
        report(f"背景音樂：{music}")

    with tempfile.TemporaryDirectory(prefix="media-to-video-") as temp:
        workdir = Path(temp)

        def prepare_source(item: tuple[int, Path]) -> Path | None:
            index, source = item
            if source.stat().st_size == 0:
                report(f"跳過素材：{source}（檔案大小為 0 bytes）")
                return None
            if source.suffix.lower() in PHOTO_EXTENSIONS:
                try:
                    prepared_source = source
                    if source.suffix.lower() not in {".jpg", ".jpeg"}:
                        prepared_source = workdir / f"photo-{index:06d}.jpg"
                        convert_photo_to_jpg(source, prepared_source)
                    dimensions(prepared_source)
                    return prepared_source
                except (ValueError, subprocess.CalledProcessError) as error:
                    report(f"跳過壞圖：{source}（{error}）")
                    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                        LOGGER.error("圖片錯誤：%s", error.stderr)
                    return None
            return source

        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            prepared = list(executor.map(prepare_source, enumerate(media, 1)))

        retained = [(original, prepared_source) for original, prepared_source in zip(media, prepared)
                    if prepared_source is not None]
        if not retained:
            report("跳過目錄：沒有可合併的有效素材。")
            report(f"總執行時間：{time.perf_counter() - started:.2f} 秒。")
            return 0, 0
        media = [original for original, _ in retained]
        prepared = [prepared_source for _, prepared_source in retained]

        width, height = auto_resolution(prepared) if args.resolution is None else args.resolution
        output.parent.mkdir(parents=True, exist_ok=True)
        report(
            f"Found {len(media)} media files. Rendering {width}x{height} at {args.fps} fps "
            f"with {args.workers} workers and {args.threads} encoding threads per worker..."
        )

        def render_segment(item: tuple[int, Path]) -> Path | None:
            index, source = item
            segment = workdir / f"segment-{index:06d}.mp4"
            report(f"[{index}/{len(media)}] {media[index - 1].name}")
            if source.suffix.lower() in PHOTO_EXTENSIONS:
                try:
                    render_photo(
                        source, segment, args.photo_duration, width, height, args.fps, args.fit,
                        args.threads,
                    )
                except subprocess.CalledProcessError as error:
                    report(f"跳過壞圖：{media[index - 1]}（轉檔失敗：{error}）")
                    return None
            else:
                render_video(source, segment, width, height, args.fps, args.fit, args.threads)
            return segment

        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            segments = list(executor.map(render_segment, enumerate(prepared, 1)))

        successful = [(source, segment) for source, segment in zip(media, segments) if segment is not None]
        if not successful:
            report("跳過目錄：沒有成功轉檔的素材。")
            report(f"總執行時間：{time.perf_counter() - started:.2f} 秒。")
            return 0, 0
        segments = [segment for _, segment in successful]
        photo_count = sum(source.suffix.lower() in PHOTO_EXTENSIONS for source, _ in successful)
        video_count = len(successful) - photo_count

        joined = workdir / "joined.mp4"
        concat_segments(segments, joined, workdir)
        if music:
            if len(args.music_files) > 1:
                music = build_music_playlist(joined, music, args.music_files, workdir)
            add_music(
                joined, music, output,
                args.audio_mode, args.music_volume,
            )
        else:
            shutil.copy2(joined, output)

    report(f"Created: {output}")
    report(f"合併完成：{photo_count} 張照片、{video_count} 部影片，共 {len(successful)} 個素材。")
    report(f"總執行時間：{time.perf_counter() - started:.2f} 秒。")
    return photo_count, video_count


def execute() -> int:
    started = time.perf_counter()
    parser = ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
        epilog="""examples:
  Basic, with automatic 4K/2K/1080p selection:
    %(prog)s /path/to/media --output output.mp4

  Show each photo for 2 seconds and mix looping background music:
    %(prog)s /path/to/media --output output.mp4 \\
      --music music.mp3 --photo-duration 2 --audio-mode mix --music-volume 0.25

  Force 4K output and crop every item to fill the frame:
    %(prog)s /path/to/media --output output-4k.mp4 \\
      --resolution 4k --fit crop

  Render each immediate subdirectory into a separate video:
    %(prog)s /path/to/albums --output /path/to/output-directory

  Merge every photo and video in all subdirectories by capture time:
    %(prog)s /path/to/trip --recursive --sort time --all-videos
""",
    )
    parser.add_argument("-h", "--help", action="help", help="顯示此說明訊息並結束")
    parser.add_argument(
        "--date-group", choices=("month", "week", "none"), default="month",
        help="日期目錄合併：month 按月；week 按 ISO 週（週一至週日）；none 不合併目錄（預設：month）",
    )
    parser.add_argument(
        "--recursive", action="store_true",
        help="遞迴收集指定目錄與所有子目錄素材，合併成單一影片，優先於 --date-group",
    )
    parser.add_argument(
        "--sort", choices=("name", "time"), default="name",
        help="素材順序：name 依檔名；time 照片與影片混合依拍攝時間，缺少時用檔案修改時間（預設：name）",
    )
    parser.add_argument(
        "--all-videos", action="store_true",
        help="保留所有影片，不套用 200 MB、video 開頭、超過 10 部的排除條件；按月／按週的日期目錄仍只收照片",
    )
    parser.add_argument(
        "--log-file", type=Path,
        help="執行 log 路徑，包含時間戳記與錯誤，同名檔案追加紀錄（預設：輸出影片資料夾內的 <素材目錄名稱>.log）",
    )
    parser.add_argument(
        "directory", nargs="?", type=Path, help="包含照片與影片的資料夾",
    )
    parser.add_argument(
        "--output", "-o", type=Path,
        help="單目錄時為影片路徑；日期目錄依 --date-group 命名；父目錄批次時為輸出資料夾（預設：單目錄用目錄名稱，批次輸出至父目錄）",
    )
    parser.add_argument(
        "--music", type=Path, default=DEFAULT_MUSIC_DIRECTORY,
        help="背景音樂檔或資料夾；資料夾隨機接續播放不同曲目，不遞迴子目錄（預設：/Volumes/photo/picture/YouTube-Audio-Library，不存在時略過）",
    )
    parser.add_argument(
        "--photo-duration", type=float, default=1.5, help="每張照片的顯示秒數（預設：1.5）",
    )
    parser.add_argument(
        "--resolution", type=parse_resolution, default=None,
        help="輸出解析度：720p、1080p、2k、4k，或 auto 自動選擇；亦支援寬x高（預設：auto）",
    )
    parser.add_argument("--fps", type=int, default=30, help="輸出影片每秒影格數（預設：30）")
    parser.add_argument(
        "--workers", type=int, default=2, help="同時轉檔的檔案數，須為正整數（預設：2）",
    )
    parser.add_argument(
        "--threads", type=int, default=4,
        help="每個轉檔工作的 H.264 編碼執行緒數，須為正整數（預設：4）",
    )
    parser.add_argument(
        "--fit", choices=("pad", "crop"), default="pad",
        help="畫面適配方式：pad 保留完整畫面並補黑邊；crop 裁切以填滿畫面（預設：pad）",
    )
    parser.add_argument(
        "--audio-mode", choices=("mix", "music", "original"), default="mix",
        help="音訊模式：mix 混合背景音樂與影片原音；music 僅使用背景音樂；original 保留原音並忽略 --music（預設：mix）",
    )
    parser.add_argument(
        "--music-volume", type=float, default=0.5,
        help="背景音樂音量倍率，0 為靜音、1 為原始音量（預設：0.5）",
    )
    args = parser.parse_args()

    if args.directory is None:
        parser.print_help(sys.stderr)
        return 2

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        parser.error("ffmpeg and ffprobe are required; install them with: brew install ffmpeg")
    directory = args.directory.expanduser().resolve()
    requested_output = args.output.expanduser().resolve() if args.output else None
    if not directory.is_dir():
        parser.error(f"not a directory: {directory}")
    music_path = args.music.expanduser().resolve() if args.music else None
    custom_log = args.log_file.expanduser().resolve() if args.log_file else None
    selected_date = directory_group_date(directory.name, args.date_group) if args.date_group != "none" and not args.recursive else None
    subdirectories = sorted(
        (path for path in directory.iterdir()
         if path.is_dir() and path.resolve() not in (
             requested_output, music_path, custom_log.parent if custom_log else None,
         )),
        key=lambda path: path.name.casefold(),
    )
    if selected_date:
        group_name = date_group_name(selected_date, args.date_group)
        subdirectories = sorted(
            (path for path in directory.parent.iterdir()
             if path.is_dir() and (day := directory_group_date(path.name, args.date_group))
             and date_group_name(day, args.date_group) == group_name),
            key=lambda path: (directory_date(path.name) or directory_group_date(path.name, args.date_group), path.name.casefold()),
        )
    output_name = date_group_name(selected_date, args.date_group) if selected_date else directory_output_name(directory)
    output = requested_output or Path(f"{output_name}.mp4").resolve()
    batch = bool(subdirectories) and not selected_date and not args.recursive
    if args.recursive and output.is_dir():
        parser.error("--recursive 的 --output 必須是影片檔案，而非資料夾")
    output_directory = (requested_output or directory) if batch else output.parent
    if batch:
        if output_directory.exists() and not output_directory.is_dir():
            parser.error("批次模式的 --output 必須是輸出資料夾")
        if not output_directory.exists() and output_directory.suffix.lower() == ".mp4":
            parser.error("批次模式的 --output 請指定資料夾，而非 .mp4 檔案")
    log_file = custom_log or output_directory / f"{output_name}.log"
    if log_file.suffix.lower() in PHOTO_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS:
        parser.error("--log-file 請指定 log 檔案，不可使用素材或音訊副檔名")
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_file, encoding="utf-8")
    except OSError as error:
        parser.error(f"無法建立 log 檔：{error}")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    report(f"執行 log：{log_file}")
    LOGGER.info("執行參數：%s", vars(args))
    if not batch and output.is_file():
        report(f"跳過：{directory}（輸出影片已存在：{output}）")
        report(f"總執行時間：{time.perf_counter() - started:.2f} 秒。")
        return 0
    args.music_files = []
    if music_path and args.audio_mode != "original":
        if music_path.is_file():
            args.music_files = [music_path]
        elif music_path.is_dir():
            args.music_files = sorted(
                (path for path in music_path.iterdir() if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS),
                key=lambda path: path.name.casefold(),
            )
            if not args.music_files:
                parser.error(f"音樂資料夾內沒有支援的音訊檔：{music_path}")
        else:
            if music_path == DEFAULT_MUSIC_DIRECTORY:
                report(f"略過背景音樂：預設音樂目錄不存在：{music_path}")
            else:
                parser.error(f"找不到背景音樂檔或資料夾：{music_path}")
    if args.photo_duration <= 0 or args.fps <= 0 or args.music_volume < 0:
        parser.error("durations/FPS must be positive and music volume cannot be negative")
    if args.workers <= 0 or args.threads <= 0:
        parser.error("--workers 與 --threads 必須為正整數")

    if args.recursive:
        media = collect_recursive_media(directory, output, music_path, args.all_videos)
        if not media:
            parser.error(f"no eligible photos or videos found recursively in {directory} after filtering")
        report(f"遞迴合併：{directory}，共 {len(media)} 個素材，輸出單一影片：{output}")
        render_directory(sort_by_time(media) if args.sort == "time" else media, output, args, started)
        return 0

    if selected_date:
        report(f"日期合併（{args.date_group}）：{output_name}，共 {len(subdirectories)} 個日期目錄，只使用照片。")
        media = [photo for child in subdirectories for photo in collect_media(child, output, photos_only=True)]
        if not media:
            parser.error(f"{output_name} 的日期目錄內沒有支援的照片")
        render_directory(sort_by_time(media) if args.sort == "time" else media, output, args, started)
        return 0

    if not subdirectories:
        media = collect_media(directory, output, all_videos=args.all_videos)
        if not media:
            parser.error(f"no eligible photos or videos found in {directory} after filtering")
        render_directory(sort_by_time(media) if args.sort == "time" else media, output, args, started)
        return 0

    jobs = []
    existing_count = 0
    groups = {}
    for child in subdirectories:
        day = directory_group_date(child.name, args.date_group)
        key = (args.date_group, date_group_name(day, args.date_group)) if day and args.date_group != "none" else ("directory", child.name)
        groups.setdefault(key, []).append(child)
    for (kind, name), children in groups.items():
        output_name = name if kind != "directory" else directory_output_name(children[0])
        output = output_directory / f"{output_name}.mp4"
        label = f"日期分組 {name}" if kind != "directory" else str(children[0])
        if output.is_file():
            report(f"跳過：{label}（輸出影片已存在：{output}）")
            existing_count += 1
            continue
        if kind != "directory":
            children.sort(key=lambda path: (directory_date(path.name) or directory_group_date(path.name, kind), path.name.casefold()))
            report(f"日期合併（{kind}）：{name}，共 {len(children)} 個日期目錄，只使用照片。")
        media = [item for child in children
                 for item in collect_media(child, output, photos_only=kind != "directory", all_videos=args.all_videos)]
        if media:
            jobs.append((label, media, output))
        else:
            report(f"跳過：{label}（沒有支援或符合合併條件的照片或影片）")
    if not jobs:
        if existing_count:
            report(f"批次完成：輸出 0 支影片，{existing_count} 個目錄的輸出影片已存在。")
            report(f"整批執行時間：{time.perf_counter() - started:.2f} 秒。")
            return 0
        parser.error("所有子目錄都沒有支援或符合合併條件的照片或影片")

    total_photos = total_videos = 0
    output_count = 0
    for index, (child, media, output) in enumerate(jobs, 1):
        report(f"\n[{index}/{len(jobs)}] 處理子目錄：{child}")
        if args.sort == "time":
            media = sort_by_time(media)
        photos, videos = render_directory(media, output, args, time.perf_counter())
        total_photos += photos
        total_videos += videos
        output_count += bool(photos + videos)
    report(
        f"\n批次完成：輸出 {output_count} 支影片，合併 {total_photos} 張照片、"
        f"{total_videos} 部影片，共 {total_photos + total_videos} 個素材。"
    )
    report(f"整批執行時間：{time.perf_counter() - started:.2f} 秒。")
    return 0


def main() -> int:
    previous_handlers = set(LOGGER.handlers)
    try:
        return execute()
    except subprocess.CalledProcessError as error:
        if error.stderr:
            LOGGER.error("外部指令錯誤：%s", error.stderr)
        LOGGER.exception("執行失敗")
        raise
    except Exception:
        LOGGER.exception("執行失敗")
        raise
    finally:
        for handler in list(LOGGER.handlers):
            if handler not in previous_handlers:
                LOGGER.removeHandler(handler)
                handler.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        print(f"ffmpeg failed with exit code {error.returncode}", file=sys.stderr)
        raise SystemExit(error.returncode) from None
