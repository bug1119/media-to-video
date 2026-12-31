#!/usr/bin/env python3
"""Find photos with identical content. Read-only: never moves or deletes anything."""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".tif", ".tiff", ".gif", ".bmp",
                    ".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".mts", ".mpg", ".3gp"}
SAMPLE = 65_536


def progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def scan(directories: list[Path], extensions: set[str]) -> tuple[dict[Path, int], list[str]]:
    files: dict[Path, int] = {}
    seen: set[tuple[int, int]] = set()
    errors: list[str] = []
    for directory in directories:
        for root, children, names in os.walk(directory, onerror=lambda error: errors.append(str(error))):
            # Skip hidden folders and Synology's generated thumbnails.
            children[:] = sorted(name for name in children if not name.startswith((".", "@eaDir")))
            for name in sorted(names):
                path = Path(root, name)
                if name.startswith(".") or path.suffix.lower() not in extensions or path.is_symlink():
                    continue
                try:
                    info = path.stat()
                except OSError as error:
                    errors.append(str(error))
                    continue
                # The same file reached twice (overlapping arguments, hard links) wastes no space.
                if info.st_ino and (info.st_dev, info.st_ino) in seen:
                    continue
                seen.add((info.st_dev, info.st_ino))
                if info.st_size:
                    files[path] = info.st_size
    return files, errors


def sample_hash(path: Path, size: int) -> str:
    with path.open("rb") as file:
        digest = hashlib.sha256(file.read(SAMPLE))
        if size > SAMPLE:
            file.seek(max(SAMPLE, size - SAMPLE))
            digest.update(file.read(SAMPLE))
    return digest.hexdigest()


def full_hash(path: Path, size: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while block := file.read(1_048_576):
            digest.update(block)
    return digest.hexdigest()


def split(groups: list[list[Path]], sizes: dict[Path, int], hasher, workers: int, label: str,
          errors: list[str]) -> list[list[Path]]:
    """Split each candidate group by hash, keeping only parts that still have two or more files."""
    paths = [path for group in groups for path in group]
    done = 0

    def compute(path: Path) -> str | None:
        try:
            return hasher(path, sizes[path])
        except OSError as error:
            errors.append(str(error))
            return None

    hashes = {}
    last = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for path, value in zip(paths, executor.map(compute, paths)):
            hashes[path] = value
            done += 1
            if time.monotonic() - last > 5:
                last = time.monotonic()
                progress(f"{label}：{done}/{len(paths)}")
    result = []
    for group in groups:
        parts = defaultdict(list)
        for path in group:
            if hashes[path] is not None:
                parts[hashes[path]].append(path)
        result += [part for part in parts.values() if len(part) > 1]
    return result


def find_duplicates(sizes: dict[Path, int], quick: bool, workers: int, errors: list[str]) -> list[list[Path]]:
    by_size = defaultdict(list)
    for path, size in sizes.items():
        by_size[size].append(path)
    groups = [group for group in by_size.values() if len(group) > 1]
    progress(f"大小相同、需比對內容：{sum(map(len, groups))} 個")
    groups = split(groups, sizes, sample_hash, workers, "比對頭尾片段", errors)
    if not quick:
        # Files no larger than two samples were already read completely.
        small = [group for group in groups if sizes[group[0]] <= SAMPLE * 2]
        large = [group for group in groups if sizes[group[0]] > SAMPLE * 2]
        total = sum(sizes[path] for group in large for path in group)
        progress(f"比對完整內容：{sum(map(len, large))} 個，共 {human(total)}")
        groups = small + split(large, sizes, full_hash, workers, "比對完整內容", errors)
    groups = [sorted(group, key=lambda path: str(path).casefold()) for group in groups]
    return sorted(groups, key=lambda group: (-sizes[group[0]] * (len(group) - 1), str(group[0]).casefold()))


def folder_pair(first: Path, second: Path) -> tuple[Path, Path]:
    """Climb out of matching subfolders, so a copied tree is reported as one pair of folders."""
    a, b = first.parent, second.parent
    while a != b and a.name == b.name and a.parent != b.parent and a.parent.name == b.parent.name:
        a, b = a.parent, b.parent
    return a, b


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"


def write_csv(output: Path, groups: list[list[Path]], sizes: dict[Path, int]) -> None:
    # utf-8-sig lets Excel recognise Chinese paths.
    with output.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["group", "copies", "bytes", "modified", "path"])
        for index, group in enumerate(groups, 1):
            for path in group:
                modified = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))
                writer.writerow([index, len(group), sizes[path], modified, path])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="找出內容完全相同的照片（檔名不同也算）。只分析，不會移動或刪除任何檔案。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""使用範例：
  分析一個目錄（包含所有子目錄）：
    %(prog)s /Volumes/photo/picture/2016

  比對兩個目錄，完整清單存成 CSV：
    %(prog)s /Volumes/photo/picture/2016 /Volumes/photo/picture/2018 --csv ~/Downloads/duplicates.csv

  大量檔案先快速檢查（只比大小與頭尾片段）：
    %(prog)s /Volumes/photo/picture --quick
""",
    )
    parser.add_argument("directories", nargs="*", type=Path, metavar="directory", help="要分析的目錄，可指定多個")
    parser.add_argument("--csv", type=Path, help="將所有重複檔案寫入 CSV；檔案已存在時不覆寫")
    parser.add_argument("--quick", action="store_true", help="只比大小與頭尾各 64 KB，較快，結果為「疑似重複」")
    parser.add_argument("--include-videos", action="store_true", help="一併分析影片")
    parser.add_argument("--top", type=int, default=20, help="畫面上最多列出幾組，0 為全部（預設 20）")
    parser.add_argument("--workers", type=int, default=8, help="同時讀取的檔案數（預設 8）")
    args = parser.parse_args(argv)
    if not args.directories:
        parser.print_help()
        return 2
    directories = [path.expanduser().resolve() for path in args.directories]
    for directory in directories:
        if not directory.is_dir():
            parser.error(f"找不到目錄：{directory}")
    if args.workers <= 0 or args.top < 0:
        parser.error("--workers 須為正整數，--top 不可為負數")
    output = args.csv.expanduser().resolve() if args.csv else None
    if output and (output.exists() or not output.parent.is_dir()):
        parser.error(f"CSV 已存在或所在資料夾不存在：{output}")

    started = time.perf_counter()
    errors: list[str] = []
    progress("掃描目錄...")
    sizes, scan_errors = scan(directories, PHOTO_EXTENSIONS | (VIDEO_EXTENSIONS if args.include_videos else set()))
    errors += scan_errors
    progress(f"找到 {len(sizes)} 個檔案，共 {human(sum(sizes.values()))}")
    groups = find_duplicates(sizes, args.quick, args.workers, errors)

    word = "疑似重複" if args.quick else "重複"
    extra = sum(len(group) - 1 for group in groups)
    wasted = sum(sizes[group[0]] * (len(group) - 1) for group in groups)
    print(f"分析 {len(sizes)} 個檔案：{word} {len(groups)} 組，多出 {extra} 個檔案，佔用 {human(wasted)}。")

    if groups:
        pairs: Counter = Counter()
        for group in groups:
            pairs.update({tuple(sorted(folder_pair(group[0], other))) for other in group[1:]})
        print("\n重複集中在這些目錄：")
        for (first, second), count in pairs.most_common(10):
            print(f"  {count} 組  {first}" + ("（同一目錄內）" if first == second else f"\n        ↔ {second}"))
        shown = groups[:args.top] if args.top else groups
        print(f"\n{word}清單（依多佔空間排序，列出 {len(shown)}/{len(groups)} 組）：")
        for index, group in enumerate(shown, 1):
            print(f"[{index}] {human(sizes[group[0]])} × {len(group)}")
            for path in group:
                print(f"    {path}")
    if output:
        write_csv(output, groups, sizes)
        print(f"\n完整清單：{output}")
    if errors:
        print(f"\n有 {len(errors)} 個項目無法讀取，未納入分析：")
        for error in errors[:10]:
            print(f"  {error}")
    print(f"\n執行時間：{time.perf_counter() - started:.1f} 秒。")
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已中斷。", file=sys.stderr)
        raise SystemExit(130)
