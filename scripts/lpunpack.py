#!/usr/bin/env python3
"""Unpack a dynamic-partition ``super.img`` into its logical partitions.

``lpunpack`` is not packaged for Ubuntu, so this reads the liblp metadata
itself (format taken from AOSP system/core/fs_mgr/liblp/include/liblp/
metadata_format.h) and copies each partition's extents out. Both metadata
header layouts are understood: the classic CRC32 header (table descriptors at
24/36/48/60) and the newer SHA-256 header (descriptors at 80/92/104/116).

Sparse input is converted first, with ``simg2img`` when it is available and
with the built-in converter otherwise.

Nothing is guessed: partitions the metadata does not list are reported absent,
and an extent type other than ZERO or LINEAR is a hard error.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time

GEOMETRY_MAGIC = 0x616C4467
HEADER_MAGIC = 0x414C5030
RESERVED_BYTES = 4096
GEOMETRY_SIZE = 4096
SECTOR = 512
SPARSE_MAGIC = 0xED26FF3A

TARGET_LINEAR = 0
TARGET_ZERO = 1

# name -> table descriptor offsets and the minimum header size for that layout
LAYOUTS = {
    "crc32": {"partitions": 24, "extents": 36, "groups": 48, "block_devices": 60,
              "tables_size": 16, "min_header": 72},
    "sha256": {"partitions": 80, "extents": 92, "groups": 104, "block_devices": 116,
               "tables_size": 44, "min_header": 128},
}
ENTRY_SIZES = {"partitions": 52, "extents": 24, "groups": 48, "block_devices": 64}


def log(msg):
    print(msg, flush=True)


def human(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def is_sparse(path):
    with open(path, "rb") as fh:
        head = fh.read(4)
    return len(head) == 4 and struct.unpack("<I", head)[0] == SPARSE_MAGIC


def unsparse(src, dst):
    tool = shutil.which("simg2img")
    if tool:
        log(f"converting sparse image with {tool}")
        started = time.monotonic()
        proc = subprocess.run([tool, src, dst], capture_output=True, text=True)
        if proc.returncode != 0:
            raise SystemExit(f"error: simg2img failed: {proc.stderr.strip()[:300]}")
        log(f"simg2img finished in {int(time.monotonic() - started)}s")
        return
    log("simg2img not found, using the built-in sparse converter")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from unpack_image import unsparse as builtin_unsparse

    builtin_unsparse(src, dst)


# --------------------------------------------------------------------------- #
# Metadata parsing
# --------------------------------------------------------------------------- #
class Extent:
    __slots__ = ("num_sectors", "target_type", "target_data", "target_source")


class Partition:
    __slots__ = ("name", "attributes", "first_extent_index", "num_extents", "group_index")


def read_geometry(data):
    off = RESERVED_BYTES
    if len(data) < off + 52:
        return None
    magic = struct.unpack_from("<I", data, off)[0]
    if magic != GEOMETRY_MAGIC:
        return None
    max_size, slot_count, logical_block = struct.unpack_from("<III", data, off + 40)
    return {
        "metadata_max_size": max_size,
        "metadata_slot_count": max(1, min(slot_count, 8)),
        "logical_block_size": logical_block,
    }


def parse_with_layout(data, start, layout):
    lay = LAYOUTS[layout]
    if start + lay["min_header"] > len(data):
        return None
    magic, major, minor, header_size = struct.unpack_from("<IHHI", data, start)
    if magic != HEADER_MAGIC:
        return None
    if header_size < lay["min_header"] or header_size > 4096:
        return None
    tables_size = struct.unpack_from("<I", data, start + lay["tables_size"])[0]
    if tables_size > (4 << 20):
        return None

    descs = {}
    for key in ("partitions", "extents", "groups", "block_devices"):
        off, num, entry = struct.unpack_from("<III", data, start + lay[key])
        if entry != ENTRY_SIZES[key]:
            return None
        if num > 8192 or off > (4 << 20):
            return None
        if off + num * entry > tables_size + 8:
            return None
        descs[key] = (off, num, entry)

    tables = start + header_size

    base, num, entry = descs["partitions"]
    partitions = []
    for index in range(num):
        pos = tables + base + index * entry
        chunk = data[pos:pos + 52]
        if len(chunk) < 52:
            return None
        raw = chunk[:36].split(b"\x00")[0]
        try:
            name = raw.decode("ascii")
        except UnicodeDecodeError:
            return None
        if not name or any(not (32 <= ord(c) < 127) for c in name):
            return None
        part = Partition()
        part.name = name
        part.attributes, part.first_extent_index, part.num_extents, part.group_index = (
            struct.unpack_from("<IIII", chunk, 36)
        )
        partitions.append(part)

    base, num, entry = descs["extents"]
    extents = []
    for index in range(num):
        pos = tables + base + index * entry
        chunk = data[pos:pos + 24]
        if len(chunk) < 24:
            return None
        ext = Extent()
        ext.num_sectors, ext.target_type, ext.target_data, ext.target_source = struct.unpack(
            "<QIQI", chunk
        )
        if ext.target_type not in (TARGET_ZERO, TARGET_LINEAR):
            return None
        extents.append(ext)

    base, num, entry = descs["block_devices"]
    devices = []
    for index in range(num):
        pos = tables + base + index * entry
        chunk = data[pos:pos + 64]
        if len(chunk) < 64:
            return None
        first_logical_sector = struct.unpack_from("<Q", chunk, 0)[0]
        size = struct.unpack_from("<Q", chunk, 16)[0]
        devices.append({"first_logical_sector": first_logical_sector, "size": size})

    for part in partitions:
        end = part.first_extent_index + part.num_extents
        if part.num_extents == 0 or end > len(extents):
            return None
        for ext in extents[part.first_extent_index:end]:
            if ext.target_type == TARGET_LINEAR and ext.target_source >= len(devices):
                return None

    return {
        "layout": layout,
        "major": major,
        "minor": minor,
        "header_size": header_size,
        "partitions": partitions,
        "extents": extents,
        "devices": devices,
        "start": start,
    }


def parse_metadata(data):
    geometry = read_geometry(data)
    starts = []
    if geometry:
        max_size = geometry["metadata_max_size"] or (1 << 20)
        base = RESERVED_BYTES + 2 * GEOMETRY_SIZE
        log(
            f"super geometry: max metadata {human(max_size)}, "
            f"{geometry['metadata_slot_count']} slot(s), "
            f"logical block {geometry['logical_block_size']}"
        )
        for slot in range(geometry["metadata_slot_count"]):
            starts.append(base + slot * max_size)
        backup = base + geometry["metadata_slot_count"] * max_size
        for slot in range(geometry["metadata_slot_count"]):
            starts.append(backup + slot * max_size)
    for off in range(RESERVED_BYTES, min(len(data), 8 << 20), 4096):
        starts.append(off)

    seen = set()
    for start in starts:
        if start in seen:
            continue
        seen.add(start)
        for layout in ("sha256", "crc32"):
            parsed = parse_with_layout(data, start, layout)
            if parsed and parsed["partitions"]:
                log(
                    f"metadata at {start}: {parsed['layout']} header, "
                    f"version {parsed['major']}.{parsed['minor']}, "
                    f"{len(parsed['partitions'])} partitions, "
                    f"{len(parsed['devices'])} device(s)"
                )
                return parsed
    return None


def partition_size(meta, part):
    return sum(
        meta["extents"][i].num_sectors * SECTOR
        for i in range(part.first_extent_index, part.first_extent_index + part.num_extents)
    )


def write_partition(src_path, meta, part, dest, chunk=64 << 20):
    total = partition_size(meta, part)
    written = 0
    started = time.monotonic()
    with open(dest, "wb") as out, open(src_path, "rb") as reader:
        for index in range(part.first_extent_index,
                             part.first_extent_index + part.num_extents):
            ext = meta["extents"][index]
            remaining = ext.num_sectors * SECTOR
            if ext.target_type == TARGET_ZERO:
                while remaining > 0:
                    step = min(remaining, chunk)
                    out.write(b"\x00" * step)
                    remaining -= step
                    written += step
                continue
            device = meta["devices"][ext.target_source]
            reader.seek((device["first_logical_sector"] + ext.target_data) * SECTOR)
            while remaining > 0:
                data = reader.read(min(remaining, chunk))
                if not data:
                    raise SystemExit(
                        f"error: {part.name}: extents run past the end of the image"
                    )
                out.write(data)
                remaining -= len(data)
                written += len(data)
            if total and written % (256 << 20) < chunk:
                log(
                    f"    {part.name}: {human(written)} / {human(total)} "
                    f"({int(written * 100 / total)}%), {int(time.monotonic() - started)}s"
                )
    return written


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", required=True, help="super.img (sparse or raw)")
    ap.add_argument("--out", required=True, help="directory for the partition images")
    ap.add_argument("--partitions", nargs="*", default=[],
                    help="only extract these (default: all found)")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                    help="skip partitions whose name matches this glob (repeatable)")
    ap.add_argument("--list", action="store_true", help="list partitions and exit")
    ap.add_argument("--json", dest="json_out", default="", help="write a manifest here")
    ap.add_argument("--keep-raw", action="store_true",
                    help="keep the converted raw super image")
    ap.add_argument("--remove-source", action="store_true",
                    help="delete a sparse --image once it has been converted to raw")
    args = ap.parse_args()

    if not os.path.isfile(args.image):
        raise SystemExit(f"error: no such image: {args.image}")
    os.makedirs(args.out, exist_ok=True)

    image = args.image
    converted = ""
    if is_sparse(image):
        log(f"{os.path.basename(image)} is a sparse image ({human(os.path.getsize(image))})")
        converted = os.path.join(os.path.dirname(os.path.abspath(image)),
                                 os.path.splitext(os.path.basename(image))[0] + ".raw")
        unsparse(image, converted)
        log(f"raw image: {human(os.path.getsize(converted))}")
        if args.remove_source:
            os.unlink(image)
            log(f"removed the source sparse image {os.path.basename(image)}")
        image = converted
    else:
        log(f"{os.path.basename(image)} is already raw ({human(os.path.getsize(image))})")

    with open(image, "rb") as fh:
        data = fh.read(16 << 20)
    meta = parse_metadata(data)
    if not meta:
        raise SystemExit("error: no logical-partition metadata found; not a super image")

    names = [p.name for p in meta["partitions"]]
    log(f"partitions: {', '.join(sorted(names))}")
    if args.list:
        for part in sorted(meta["partitions"], key=lambda p: p.name):
            log(f"  {part.name}: {human(partition_size(meta, part))}")
        return 0

    wanted = args.partitions or names
    skipped = sorted(
        name for name in wanted
        if any(fnmatch.fnmatch(name, pattern) for pattern in args.exclude)
    )
    if skipped:
        log(f"skipping excluded partitions: {', '.join(skipped)}")
    wanted = [name for name in wanted if name not in skipped]
    missing = [w for w in wanted if w not in names]
    result = {"image": os.path.basename(args.image), "layout": meta["layout"],
              "partitions": [], "absent": [], "skipped": skipped}
    if missing:
        log(f"absent from the metadata: {', '.join(sorted(missing))}")
        result["absent"] = sorted(missing)

    for name in wanted:
        part = next((p for p in meta["partitions"] if p.name == name), None)
        if not part:
            continue
        dest = os.path.join(args.out, f"{name}.img")
        log(f"extracting {name} ({human(partition_size(meta, part))}) -> {dest}")
        size = write_partition(image, meta, part, dest)
        digest = hashlib.sha256()
        with open(dest, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        result["partitions"].append(
            {"name": name, "file": dest, "bytes": size, "sha256": digest.hexdigest()}
        )
        log(f"  {name}: {human(size)}, sha256 {digest.hexdigest()}")

    if not result["partitions"]:
        raise SystemExit("error: none of the requested partitions exist in the image")

    if converted and not args.keep_raw:
        os.unlink(converted)
        log(f"removed the intermediate raw image to save disk space")

    if args.json_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
