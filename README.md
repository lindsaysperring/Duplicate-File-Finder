# Duplicate File Finder

Find duplicate files between a **source** and **target** dataset (one-way). Comparison is by content using **xxHash** (fast non-cryptographic hash), not by filename or path.

Also reports **name conflicts**: files that share a filename in both datasets but have different content — useful for catching diverged copies before a sync.

## Features

- **Two-pass strategy**: size filter first (free), then hash only candidates — skips the majority of files on large datasets.
- **Parallel hashing** via `ThreadPoolExecutor` — configurable worker count.
- **Hash cache** with mtime invalidation — reruns skip unchanged files entirely.
- **Read-only** — no files are modified, moved, or deleted.
- Two CSV reports + printed summary.

## Requirements

Python 3.10+ and `xxhash`:

```bash
pip install xxhash
# On TrueNAS (no virtualenv):
pip install --user xxhash
# Or inside a venv:
python3 -m venv .venv && source .venv/bin/activate && pip install xxhash
```

## Usage

```bash
python find_dupes.py \
  --source /mnt/pool/source_dataset \
  --target /mnt/pool/target_dataset
```

### All options

| Flag | Default | Description |
|------|---------|-------------|
| `--source PATH` | *(required)* | Source dataset root |
| `--target PATH` | *(required)* | Target dataset root |
| `--output-dir DIR` | `.` (cwd) | Directory for CSV report files |
| `--cache FILE` | `.dupe_cache.json` | Hash cache path |
| `--no-cache` | off | Disable cache, always rehash |
| `--workers N` | `cpu_count × 2` | Parallel hash workers |
| `--verbose` | off | Print each file as it is hashed |

### Example with all options

```bash
python find_dupes.py \
  --source /mnt/tank/photos \
  --target /mnt/backup/photos \
  --output-dir /tmp/reports \
  --cache /tmp/photo_hash_cache.json \
  --workers 16
```

## Output

Two CSV files are written to `--output-dir`:

**`dupes_YYYYMMDD_HHMMSS.csv`** — exact content duplicates:

| Column | Description |
|--------|-------------|
| `source_path` | Full path of source file |
| `source_size` | File size in bytes |
| `source_mtime` | File modification time (Unix timestamp) |
| `target_path` | Full path of matching target file |
| `hash` | xxHash-64 hex digest |

**`name_conflicts_YYYYMMDD_HHMMSS.csv`** — same filename, different content:

| Column | Description |
|--------|-------------|
| `source_path` | Full path of source file |
| `target_path` | Full path of target file with same basename |
| `source_hash` | xxHash-64 of source file |
| `target_hash` | xxHash-64 of target file |
| `source_size` | Source file size in bytes |
| `target_size` | Target file size in bytes |

A human-readable summary is also printed to stdout.

## Hash cache

The cache file (`.dupe_cache.json` by default) stores computed hashes keyed by absolute path. Each entry records the file's size and mtime at hash time. On the next run, files whose size and mtime are unchanged are skipped — only new or modified files are rehashed.

- Delete or pass `--no-cache` to force a full rehash.
- The cache is safe to share between runs on the same machine (paths are absolute).
- Moving the cache to a different machine is not useful (paths won't match).

## TrueNAS notes

- `.zfs` snapshot directories are automatically skipped.
- Symlinks are skipped (only regular files are compared).
- The script requires no root privileges unless the dataset ACLs restrict read access.
- For very large datasets (millions of files), increase `--workers` and ensure the cache file is on a fast volume.
