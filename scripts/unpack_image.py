#!/usr/bin/env python3
"""Unpack filesystem images (sparse / ext4 / erofs) into plain directory trees.

Input is whatever tg_download.py produced: raw images, sparse images, or
archives (zip / tar / gzip / xz) containing them. Every image is expanded to
``<out>/<image-name>/`` so the caller can search the trees for blobs.

ext4   -> debugfs rdump, then 7z, then a read-only loop mount
erofs  -> fsck.erofs --extract, then a read-only loop mount

Writes ``<out>/images.json`` describing what was unpacked.
"""

import argparse
import collections
import gzip
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import threading
import time
import zipfile

SIG_SPARSE = 0xED26FF3A
OFF_EXT4 = 0x438          # superblock magic 0x53EF
OFF_SB = 1024             # erofs / f2fs superblock
MAGIC_EROFS = 0xE0F5E1E2
MAGIC_F2FS = 0xF2F52010

CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
CHUNK_CRC32 = 0xCAC4


def log(msg):
    print(msg, flush=True)


def human(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def sanitize(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "image"


def read_head(path, size=4096):
    with open(path, "rb") as fh:
        return fh.read(size)


def detect(path):
    try:
        head = read_head(path, 4096)
    except OSError:
        return "unreadable"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    if len(head) >= 4 and struct.unpack("<I", head[:4])[0] == SIG_SPARSE:
        return "sparse"
    if len(head) >= 6 and head[:6] in (b"ANDROID!",):
        return "android_boot"
    if len(head) >= OFF_EXT4 + 2 and struct.unpack("<H", head[OFF_EXT4:OFF_EXT4 + 2])[0] == 0xEF53:
        return "ext4"
    if len(head) >= OFF_SB + 4:
        magic = struct.unpack("<I", head[OFF_SB:OFF_SB + 4])[0]
        if magic == MAGIC_EROFS:
            return "erofs"
        if magic == MAGIC_F2FS:
            return "f2fs"
    return "unknown"


def unsparse(src, dst):
    """Expand an Android sparse image; equivalent to simg2img."""
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        header = fi.read(28)
        if len(header) < 28:
            raise ValueError("truncated sparse header")
        magic, _major, _minor, file_hdr_sz, chunk_hdr_sz, blk_sz, total_blks, total_chunks, _csum = (
            struct.unpack("<IHHHHIIII", header)
        )
        if magic != SIG_SPARSE:
            raise ValueError("not a sparse image")
        if file_hdr_sz > 28:
            fi.seek(file_hdr_sz)
        for _ in range(total_chunks):
            chunk = fi.read(12)
            if len(chunk) < 12:
                break
            ctype, _reserved, chunk_sz, total_sz = struct.unpack("<HHII", chunk)
            if chunk_hdr_sz > 12:
                fi.seek(chunk_hdr_sz - 12, os.SEEK_CUR)
            data_sz = max(0, chunk_sz - chunk_hdr_sz)
            out_sz = total_sz * blk_sz
            if ctype == CHUNK_RAW:
                remaining = out_sz
                while remaining > 0:
                    block = fi.read(min(remaining, 1 << 20))
                    if not block:
                        break
                    fo.write(block)
                    remaining -= len(block)
            elif ctype == CHUNK_FILL:
                pattern = fi.read(min(data_sz, 4))
                if data_sz > len(pattern):
                    fi.seek(data_sz - len(pattern), os.SEEK_CUR)
                if not pattern:
                    pattern = b"\x00"
                fo.write((pattern * (out_sz // len(pattern) + 1))[:out_sz])
            elif ctype in (CHUNK_DONT_CARE,):
                fo.seek(out_sz, os.SEEK_CUR)
            elif ctype == CHUNK_CRC32:
                fi.seek(data_sz, os.SEEK_CUR)
            else:
                raise ValueError(f"unknown sparse chunk type 0x{ctype:04x}")
        fo.truncate(total_blks * blk_sz)


def run(argv, cwd=None):
    try:
        proc = subprocess.run(
            argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False
        )
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    text = proc.stdout.decode("utf-8", "replace")
    return proc.returncode, text


def run_progress(argv, cwd=None, watch=None, interval=15.0):
    """Run a long tool, echoing its output and proving every few seconds it lives.

    Extraction of a multi-GB image takes minutes during which debugfs and
    fsck.erofs print nothing, so print elapsed time and the file count in the
    output directory as a heartbeat.
    """
    label = " ".join(os.path.basename(a) for a in argv[:2])
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, errors="replace",
        )
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"

    started = time.monotonic()
    last_beat = started
    tail = collections.deque(maxlen=8)

    def reader():
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                tail.append(line)
                log(f"    {line}")

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    while proc.poll() is None:
        time.sleep(1)
        now = time.monotonic()
        if now - last_beat >= interval:
            last_beat = now
            extra = f", {count_files(watch)} files so far" if watch else ""
            log(f"  {label}: still running after {int(now - started)}s{extra}")
    thread.join(timeout=5)
    elapsed = int(time.monotonic() - started)
    log(f"  {label}: finished in {elapsed}s (rc={proc.returncode})")
    return proc.returncode, "\n".join(tail)


def count_files(path):
    total = 0
    for _root, _dirs, files in os.walk(path):
        total += len(files)
    return total


def cleanup(dest):
    lost = os.path.join(dest, "lost+found")
    if os.path.isdir(lost):
        shutil.rmtree(lost, ignore_errors=True)


def mount_extract(img, dest):
    """Last resort: read-only loop mount (needs root; GitHub runners allow sudo)."""
    mnt = dest + ".mnt"
    os.makedirs(mnt, exist_ok=True)
    rc, out = run(["sudo", "mount", "-o", "loop,ro", img, mnt])
    if rc != 0:
        log(f"  loop mount failed ({out.strip().splitlines()[:1]})")
        return False
    try:
        for entry in os.listdir(mnt):
            if entry == "lost+found":
                continue
            src = os.path.join(mnt, entry)
            dst = os.path.join(dest, entry)
            run(["sudo", "cp", "-a", src, dst])
        run(["sudo", "chown", "-R", f"{os.getuid()}:{os.getgid()}", dest])
    finally:
        run(["sudo", "umount", mnt])
        os.rmdir(mnt)
    return count_files(dest) > 0


def reset_dir(dest):
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(dest, exist_ok=True)


def extract(img, fs, dest):
    # Tools may change into dest (fsck.erofs --extract writes into its cwd), so
    # always hand them an absolute image path.
    img = os.path.abspath(img)
    dest = os.path.abspath(dest)
    reset_dir(dest)
    attempts = []
    if fs == "ext4":
        attempts.append((["debugfs", "-R", f"rdump / {dest}", img], None))
        attempts.append((["7z", "x", "-y", f"-o{dest}", img], None))
    elif fs == "erofs":
        # fsck.erofs extracts into the working directory with --extract, or
        # into the directory named by --extract=DIR.
        attempts.append((["fsck.erofs", "--extract", img], dest))
        attempts.append((["fsck.erofs", f"--extract={dest}", img], None))
        attempts.append((["7z", "x", "-y", f"-o{dest}", img], None))

    for argv, cwd in attempts:
        reset_dir(dest)
        log(f"  trying: {' '.join(argv)}")
        rc, out = run_progress(argv, cwd=cwd, watch=dest)
        cleanup(dest)
        files = count_files(dest)
        if rc == 0 and files > 0:
            log(f"  extracted with {argv[0]} ({files} files)")
            return True
        detail = " ".join(out.strip().splitlines()[-1:])[:200]
        log(f"  {argv[0]} failed (rc={rc}, {files} files) {detail}")
        reset_dir(dest)

    if mount_extract(img, dest):
        log(f"  extracted with loop mount ({count_files(dest)} files)")
        return True
    shutil.rmtree(dest, ignore_errors=True)
    return False


def expand_archive(path, kind, workdir):
    dest = os.path.join(workdir, sanitize(os.path.basename(path)))
    os.makedirs(dest, exist_ok=True)
    if kind == "zip":
        with zipfile.ZipFile(path) as zf:
            for member in zf.infolist():
                target = os.path.realpath(os.path.join(dest, member.filename))
                if not target.startswith(os.path.realpath(dest) + os.sep):
                    continue
                zf.extract(member, dest)
    elif kind == "tar":
        with tarfile.open(path) as tf:
            if hasattr(tarfile, "data_filter"):
                tf.extractall(dest, filter="data")
            else:
                tf.extractall(dest)
    elif kind in ("gzip", "xz"):
        stem = os.path.basename(path)
        for suffix in (".gz", ".xz"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
        out = os.path.join(dest, stem)
        opener = gzip.open if kind == "gzip" else lzma.open
        with opener(path, "rb") as fi, open(out, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 20)
    return dest


def collect(path, seen=None):
    if seen is None:
        seen = set()
    found = []
    for root, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            if name == "manifest.json":
                continue
            if full not in seen:
                seen.add(full)
                found.append(full)
    return sorted(found)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--in", dest="indir", default="download")
    ap.add_argument("--out", dest="outdir", default="work/images")
    args = ap.parse_args()

    work = os.path.abspath(args.outdir)
    rawdir = os.path.join(work, "_raw")
    archivedir = os.path.join(work, "_archives")
    os.makedirs(rawdir, exist_ok=True)

    queue = collect(args.indir)
    if not queue:
        sys.exit(f"error: no files in {args.indir}")
    log(f"{len(queue)} input file(s), {human(sum(os.path.getsize(p) for p in queue))} total")

    images = []
    skipped = []
    handled = set()
    depth = 0

    while queue and depth < 4:
        next_queue = []
        for path in queue:
            if path in handled:
                continue
            handled.add(path)
            kind = detect(path)
            log(f"{os.path.basename(path)}: {kind}")

            if kind in ("zip", "tar", "gzip", "xz"):
                log(f"  expanding {kind} archive ({human(os.path.getsize(path))})")
                out = expand_archive(path, kind, archivedir)
                next_queue.extend(collect(out))
                continue
            if kind == "sparse":
                stem = sanitize(os.path.splitext(os.path.basename(path))[0])
                raw = os.path.join(rawdir, stem + ".raw")
                log(f"  expanding sparse image ({human(os.path.getsize(path))})")
                try:
                    unsparse(path, raw)
                except ValueError as exc:
                    skipped.append((path, f"sparse: {exc}"))
                    continue
                fs = detect(raw)
                log(f"  sparse -> {os.path.basename(raw)} ({human(os.path.getsize(raw))}), fs={fs}")
                path, kind = raw, fs
                stem = sanitize(os.path.splitext(os.path.basename(path))[0])
            else:
                stem = sanitize(os.path.splitext(os.path.basename(path))[0])

            if kind not in ("ext4", "erofs"):
                skipped.append((path, kind))
                continue

            dest = os.path.join(work, stem)
            if os.path.isdir(dest):
                shutil.rmtree(dest)
            log(f"unpacking {kind} image ({human(os.path.getsize(path))}) -> {dest}")
            if not extract(path, kind, dest):
                skipped.append((path, f"{kind}: extraction failed"))
                continue
            images.append({"image": os.path.basename(path), "fs": kind, "dir": dest,
                           "files": count_files(dest)})
        queue = next_queue
        depth += 1

    if not images:
        sys.exit("error: no vendor image could be unpacked (see log above)")

    with open(os.path.join(work, "images.json"), "w", encoding="utf-8") as fh:
        json.dump({"images": images, "skipped": [{"file": f, "reason": r} for f, r in skipped]}, fh, indent=2)

    for img in images:
        log(f"ok: {img['dir']} ({img['fs']}, {img['files']} files)")
    for path, reason in skipped:
        log(f"skipped: {os.path.basename(path)} ({reason})")


if __name__ == "__main__":
    main()
