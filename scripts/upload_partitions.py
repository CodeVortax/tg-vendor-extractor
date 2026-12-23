#!/usr/bin/env python3
"""Upload each extracted partition image separately to gofile.io.

System images (system, system_a, system_b) are deliberately not uploaded.
every other partition gets its own link. Links, folder codes and guest tokens
are never printed: the links, sizes and SHA-256 digests are written only to
the markdown file named by --out (which the workflow commits to the private
vendor repository as gofile-links.md).
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from upload_gofile import human, log, pick_server, upload_part  # noqa: E402


def is_system(name):
    base = re.sub(r"_[ab]$", "", name.lower())
    return base == "system"


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", required=True,
                    help="partitions.json written by lpunpack.py")
    ap.add_argument("--out", required=True,
                    help="write the markdown table here (private repo only)")
    ap.add_argument("--source", default="", help="source post for the markdown header")
    ap.add_argument("--token-env", default="",
                    help="name of the env var holding a gofile account token (optional)")
    ap.add_argument("--zone", default="", help="prefer a server in this zone, e.g. eu")
    ap.add_argument("--server", default="", help="use this upload server")
    args = ap.parse_args()

    with open(args.manifest, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    partitions = manifest.get("partitions", [])
    if not partitions:
        sys.exit(f"error: no partitions in {args.manifest}")

    token = ""
    if args.token_env:
        token = os.environ.get(args.token_env, "").strip()

    try:
        server = pick_server(args.zone or None, args.server or None)
    except Exception as exc:  # noqa: BLE001 - surface a readable error
        sys.exit(f"error: cannot reach gofile: {type(exc).__name__}: {exc}")
    log(f"gofile upload server: {server}")

    guest_token = token or None
    uploaded = []
    for item in sorted(partitions, key=lambda entry: entry.get("name", "")):
        name = item.get("name", "")
        if not name:
            continue
        if is_system(name):
            log(f"skipping {name}: system images are not uploaded")
            continue
        path = item.get("file", "")
        if not path or not os.path.isfile(path):
            sys.exit(f"error: partition image for {name} is missing at {path!r}")
        size = os.path.getsize(path)
        sha256 = item.get("sha256") or file_sha256(path)
        log(f"uploading {name} ({human(size)})")

        data = None
        last_error = None
        for attempt in range(1, 5):
            try:
                data = upload_part(server, path, token=guest_token, folder_id=None)
                break
            except Exception as exc:  # noqa: BLE001 - retry network/gofile errors
                last_error = exc
                log(f"  {name}: attempt {attempt}/4 failed: "
                    f"{type(exc).__name__}: {str(exc)[:160]}")
                if attempt == 1:
                    try:
                        server = pick_server(args.zone or None, args.server or None)
                        log(f"  retrying on {server}")
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(5 * attempt)
        if data is None:
            sys.exit(f"error: could not upload {name}: {last_error}")

        link = data.get("downloadPage", "")
        if not link:
            sys.exit(f"error: gofile returned no download link for {name}")
        if not token and data.get("guestToken"):
            guest_token = data["guestToken"]
        uploaded.append({"name": name, "file": os.path.basename(path),
                         "bytes": size, "sha256": sha256, "link": link})
        log(f"  {name}: uploaded ({human(size)})")

    if not uploaded:
        sys.exit("error: no partition image was uploaded")

    lines = [
        "# Firmware partition image links",
        "",
    ]
    if args.source:
        lines.append(f"Source: `{args.source}`")
        lines.append("")
    lines += [
        "| Partition | File | Size | SHA-256 | Link |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in uploaded:
        lines.append(
            f"| {row['name']} | {row['file']} | {row['bytes']} "
            f"({human(row['bytes'])}) | `{row['sha256']}` | {row['link']} |"
        )
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")
    log(f"wrote links for {len(uploaded)} partition image(s) to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
