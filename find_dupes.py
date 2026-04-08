#!/usr/bin/env python3
"""
find_dupes.py — Find duplicate files between a source and target dataset.

Compares by content (xxHash), not by filename or path. Also warns about
files that share a basename but have different content (name conflicts).

Two-pass strategy:
  1. Build size and basename indices from the target dataset (no hashing).
  2. Hash only the candidate files (size-matched or name-matched).
  3. Report exact content duplicates + same-name/different-content conflicts.
"""

import argparse
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

try:
    import xxhash

    def _hash_file(path: str) -> str:
        h = xxhash.xxh64()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

except ImportError:
    print(
        "ERROR: xxhash is not installed.\n"
        "       Run:  pip install xxhash\n"
        "  On TrueNAS: pip install --user xxhash",
        file=sys.stderr,
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Walking
# ---------------------------------------------------------------------------

def walk_dataset(root: str) -> list:
    """Recursively walk *root*, skipping .zfs snapshots and symlinks.

    Returns a list of dicts: {path, size, mtime, basename}.
    Permission errors are printed as warnings and skipped.
    """
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".zfs"]
        for name in filenames:
            full_path = os.path.join(dirpath, name)
            try:
                st = os.lstat(full_path)
                if not _is_symlink(st):
                    files.append(
                        {
                            "path": full_path,
                            "size": st.st_size,
                            "mtime": st.st_mtime,
                            "basename": name,
                        }
                    )
            except (PermissionError, FileNotFoundError, OSError) as exc:
                print(f"WARNING: cannot stat {full_path}: {exc}", file=sys.stderr)
    return files


def _is_symlink(st) -> bool:
    import stat
    return stat.S_ISLNK(st.st_mode)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

class HashCache:
    """JSON-backed cache mapping file path → {size, mtime, hash}.

    Entries are invalidated automatically when size or mtime changes.
    """

    def __init__(self, cache_path: str | None, disabled: bool = False):
        self.path = cache_path
        self.disabled = disabled
        self._data: dict = {}
        if not disabled and cache_path and os.path.exists(cache_path):
            try:
                with open(cache_path, "r") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    raise ValueError("cache root must be a JSON object")
                self._data = loaded
                _log(f"Cache loaded: {len(self._data)} entries from {cache_path}")
            except (json.JSONDecodeError, OSError, ValueError) as exc:
                print(f"WARNING: could not load cache ({exc}), starting fresh.", file=sys.stderr)
                self._data = {}

    def get(self, path: str, size: int, mtime: float) -> str | None:
        if self.disabled:
            return None
        entry = self._data.get(path)
        if not isinstance(entry, dict):
            return None
        try:
            if entry["size"] == size and abs(entry["mtime"] - mtime) < 0.001:
                return entry["hash"]
        except (KeyError, TypeError):
            pass
        return None

    def set(self, path: str, size: int, mtime: float, hash_val: str) -> None:
        if self.disabled:
            return
        self._data[path] = {"size": size, "mtime": mtime, "hash": hash_val}

    def save(self) -> None:
        if self.disabled or not self.path:
            return
        try:
            with open(self.path, "w") as f:
                json.dump(self._data, f)
            _log(f"Cache saved: {len(self._data)} entries → {self.path}")
        except OSError as exc:
            print(f"WARNING: could not save cache: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------

def hash_files(file_list: list, cache: HashCache, workers: int, verbose: bool) -> dict:
    """Hash each file in *file_list*, using *cache* to skip unchanged files.

    Returns {path: hash_hex}.
    """
    results: dict[str, str] = {}
    to_hash: list = []

    for fi in file_list:
        cached = cache.get(fi["path"], fi["size"], fi["mtime"])
        if cached is not None:
            results[fi["path"]] = cached
        else:
            to_hash.append(fi)

    total_to_hash = len(to_hash)
    _log(
        f"  {len(results)}/{len(file_list)} from cache, "
        f"hashing {total_to_hash} files with {workers} workers..."
    )

    if not to_hash:
        return results

    completed = [0]  # mutable counter for closure

    def _hash_one(fi: dict):
        try:
            h = _hash_file(fi["path"])
            return fi, h, None
        except (PermissionError, OSError) as exc:
            return fi, None, exc

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_hash_one, fi): fi for fi in to_hash}
        for future in as_completed(futures):
            fi, h, err = future.result()
            completed[0] += 1
            n = completed[0]
            if err:
                print(f"WARNING: cannot hash {fi['path']}: {err}", file=sys.stderr)
                continue
            results[fi["path"]] = h
            cache.set(fi["path"], fi["size"], fi["mtime"], h)
            if verbose:
                _log(f"  [{n}/{total_to_hash}] {fi['path']}")
            elif n % 500 == 0 or n == total_to_hash:
                _log(f"  Progress: {n}/{total_to_hash} hashed")

    return results


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def find_duplicates_and_conflicts(
    source_files: list,
    target_files: list,
    source_hashes: dict,
    target_hashes: dict,
) -> tuple[list, list]:
    """Compare hashes to produce two result sets.

    Returns:
        dupes      — source files whose hash matches a target file (same content).
        conflicts  — source files with same basename as a target file but different hash.
    """
    # Build reverse-lookup tables for target
    target_hash_to_files: dict[str, list] = {}
    for fi in target_files:
        h = target_hashes.get(fi["path"])
        if h:
            target_hash_to_files.setdefault(h, []).append(fi)

    target_basename_to_files: dict[str, list] = {}
    for fi in target_files:
        h = target_hashes.get(fi["path"])
        if h:
            target_basename_to_files.setdefault(fi["basename"], []).append((h, fi))

    dupes: list[dict] = []
    conflicts: list[dict] = []
    seen_conflict_pairs: set[tuple[str, str]] = set()

    for fi in source_files:
        path = fi["path"]
        sh = source_hashes.get(path)

        # Content duplicates
        if sh and sh in target_hash_to_files:
            for tfi in target_hash_to_files[sh]:
                dupes.append(
                    {
                        "source_path": path,
                        "source_size": fi["size"],
                        "source_mtime": fi["mtime"],
                        "target_path": tfi["path"],
                        "hash": sh,
                    }
                )

        # Name conflicts (same basename, different hash)
        basename = fi["basename"]
        if basename in target_basename_to_files:
            for th, tfi in target_basename_to_files[basename]:
                if sh and th and sh != th:
                    pair = (path, tfi["path"])
                    if pair not in seen_conflict_pairs:
                        seen_conflict_pairs.add(pair)
                        conflicts.append(
                            {
                                "source_path": path,
                                "target_path": tfi["path"],
                                "source_hash": sh,
                                "target_hash": th,
                                "source_size": fi["size"],
                                "target_size": tfi["size"],
                            }
                        )

    return dupes, conflicts


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def write_csv(path: str, rows: list, fieldnames: list) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def print_summary(
    source_count: int,
    target_count: int,
    dupes: list,
    conflicts: list,
    dupes_csv: str,
    conflicts_csv: str,
) -> None:
    sep = "=" * 56
    print(f"\n{sep}")
    print("  DUPLICATE FILE FINDER — SUMMARY")
    print(sep)
    print(f"  Source files scanned : {source_count:,}")
    print(f"  Target files scanned : {target_count:,}")
    print(f"  Content duplicates   : {len(dupes):,}")
    print(f"  Name conflicts       : {len(conflicts):,}")
    print(f"\n  Reports:")
    print(f"    Duplicates     : {dupes_csv}")
    print(f"    Name conflicts : {conflicts_csv}")

    if dupes:
        print(f"\n  Sample duplicates (up to 10):")
        for d in dupes[:10]:
            print(f"    SRC  {d['source_path']}")
            print(f"    TGT  {d['target_path']}")
            print()

    if conflicts:
        print(f"\n  WARNING: Name conflicts -- same filename, different content (up to 10):")
        for c in conflicts[:10]:
            print(f"    SRC  {c['source_path']}  [{c['source_hash'][:12]}...]")
            print(f"    TGT  {c['target_path']}  [{c['target_hash'][:12]}...]")
            print()

    print(sep)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _log(msg: str) -> None:
    """Write a progress message to stderr."""
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    default_workers = min(32, (os.cpu_count() or 4) * 2)

    parser = argparse.ArgumentParser(
        description=(
            "Find duplicate files between a source and target dataset. "
            "Comparison is by content (xxHash), not path. "
            "Also reports same-name/different-content conflicts."
        )
    )
    parser.add_argument("--source", required=True, metavar="PATH", help="Source dataset root path")
    parser.add_argument("--target", required=True, metavar="PATH", help="Target dataset root path")
    parser.add_argument(
        "--output-dir",
        default=".",
        metavar="DIR",
        help="Directory to write CSV reports (default: current directory)",
    )
    parser.add_argument(
        "--cache",
        default=".dupe_cache.json",
        metavar="FILE",
        help="Hash cache file path (default: .dupe_cache.json)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable the hash cache; always rehash every file",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=default_workers,
        metavar="N",
        help=f"Parallel hash workers (default: {default_workers})",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print each file path as it is hashed",
    )
    args = parser.parse_args()

    if args.workers < 1:
        parser.error("--workers must be >= 1")

    source_root = os.path.normcase(os.path.realpath(args.source))
    target_root = os.path.normcase(os.path.realpath(args.target))

    for label, path in [("--source", source_root), ("--target", target_root)]:
        if not os.path.isdir(path):
            print(f"ERROR: {label} is not a directory: {path}", file=sys.stderr)
            sys.exit(1)

    if source_root == target_root:
        print("ERROR: --source and --target must be different paths.", file=sys.stderr)
        sys.exit(1)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_dir = os.path.abspath(args.output_dir)
    os.makedirs(output_dir, exist_ok=True)

    dupes_csv = os.path.join(output_dir, f"dupes_{ts}.csv")
    conflicts_csv = os.path.join(output_dir, f"name_conflicts_{ts}.csv")

    cache = HashCache(
        cache_path=None if args.no_cache else args.cache,
        disabled=args.no_cache,
    )

    _log("\n=== Duplicate File Finder ===")
    _log(f"Source  : {source_root}")
    _log(f"Target  : {target_root}")
    _log(f"Workers : {args.workers}")
    _log(f"Cache   : {'disabled' if args.no_cache else args.cache}")

    # ---- Walk ----------------------------------------------------------------
    _log("\n[1/4] Walking target dataset...")
    target_files = walk_dataset(target_root)
    _log(f"  {len(target_files):,} files found")

    _log("[2/4] Walking source dataset...")
    source_files = walk_dataset(source_root)
    _log(f"  {len(source_files):,} files found")

    # ---- Build target indices ------------------------------------------------
    target_sizes: set[int] = {fi["size"] for fi in target_files}
    target_basenames: set[str] = {fi["basename"] for fi in target_files}

    # ---- Select candidates ---------------------------------------------------
    source_to_hash = [
        fi
        for fi in source_files
        if fi["size"] in target_sizes or fi["basename"] in target_basenames
    ]
    source_basenames_needed: set[str] = {fi["basename"] for fi in source_to_hash}
    source_sizes_needed: set[int] = {fi["size"] for fi in source_to_hash}

    target_to_hash = [
        fi
        for fi in target_files
        if fi["size"] in source_sizes_needed or fi["basename"] in source_basenames_needed
    ]

    _log(
        f"\n  Candidates: {len(source_to_hash):,} source / {len(target_to_hash):,} target files "
        f"(skipping {len(source_files) - len(source_to_hash):,} / "
        f"{len(target_files) - len(target_to_hash):,} with no possible match)"
    )

    # ---- Hash ----------------------------------------------------------------
    _log("\n[3/4] Hashing target candidates...")
    target_hashes = hash_files(target_to_hash, cache, args.workers, args.verbose)

    _log("\n[4/4] Hashing source candidates...")
    source_hashes = hash_files(source_to_hash, cache, args.workers, args.verbose)

    cache.save()

    # ---- Match ---------------------------------------------------------------
    dupes, conflicts = find_duplicates_and_conflicts(
        source_files=source_to_hash,
        target_files=target_to_hash,
        source_hashes=source_hashes,
        target_hashes=target_hashes,
    )

    # ---- Write reports -------------------------------------------------------
    write_csv(
        dupes_csv,
        dupes,
        ["source_path", "source_size", "source_mtime", "target_path", "hash"],
    )
    write_csv(
        conflicts_csv,
        conflicts,
        ["source_path", "target_path", "source_hash", "target_hash", "source_size", "target_size"],
    )

    print_summary(
        source_count=len(source_files),
        target_count=len(target_files),
        dupes=dupes,
        conflicts=conflicts,
        dupes_csv=dupes_csv,
        conflicts_csv=conflicts_csv,
    )


if __name__ == "__main__":
    main()
