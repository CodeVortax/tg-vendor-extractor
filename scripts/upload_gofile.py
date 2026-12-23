#!/usr/bin/env python3
"""Pack build output into an archive and upload it to gofile.io.

Prints the download link as soon as the upload is accepted, so a vendor tree
can be fetched without waiting for (or instead of) a git push. A large archive
is split into parts which are uploaded into one gofile folder.

A gofile account token is optional: pass the *name* of an environment variable
that holds it (``--token-env GOFILE_TOKEN``). The token is never printed.
"""

import argparse
import http.client
import json
import os
import sys
import tarfile
import time
import urllib.error
import urllib.request

API_SERVERS = "https://api.gofile.io/servers"
UPLOAD_PATH = "/contents/uploadfile"


def log(msg):
    print(msg, flush=True)


def human(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


class Throttle:
    """Print at most every `interval` seconds, or on every 10% step."""

    def __init__(self, interval=5.0):
        self.interval = interval
        self.started = time.monotonic()
        self.last = 0.0
        self.last_step = -1

    def ready(self, current, total):
        now = time.monotonic()
        step = int(current * 10 / total) if total else -1
        if now - self.last >= self.interval or (step != self.last_step and step > self.last_step):
            self.last, self.last_step = now, step
            return True
        return False

    def speed(self, current):
        return current / max(time.monotonic() - self.started, 0.001)


# --------------------------------------------------------------------------- #
# Packing
# --------------------------------------------------------------------------- #
def archive_name(base, compress=True):
    return f"{base}.tar.gz" if compress else f"{base}.tar"


def make_archive(paths, out, compress=True, compress_level=1):
    """tar (optionally gzip) the given files/directories into one archive."""
    started = time.monotonic()
    throttle = Throttle()
    count = 0
    mode = "w:gz" if compress else "w"
    kwargs = {"compresslevel": compress_level} if compress else {}

    def filter_hint(info):
        # Keep the archive reproducible enough that reruns look familiar.
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        return info

    with tarfile.open(out, mode, **kwargs) as tf:
        for path in paths:
            base = os.path.basename(os.path.normpath(path))
            if os.path.isfile(path):
                tf.add(path, arcname=base, filter=filter_hint)
                count += 1
            else:
                for root, dirs, files in os.walk(path):
                    dirs.sort()
                    rel = os.path.relpath(root, os.path.dirname(os.path.normpath(path)))
                    tf.add(root, arcname=rel, filter=filter_hint, recursive=False)
                    for name in sorted(files):
                        full = os.path.join(root, name)
                        if not os.path.isfile(full) or os.path.islink(full):
                            continue
                        tf.add(full, arcname=os.path.join(rel, name), filter=filter_hint)
                        count += 1
                        if count % 400 == 0 and throttle.ready(count, 0):
                            log(f"  packing: {count} files, {human(tf.offset)}, "
                                f"{int(time.monotonic() - started)}s")
    return count, os.path.getsize(out), int(time.monotonic() - started)


def split_archive(path, limit_bytes):
    parts = []
    index = 1
    with open(path, "rb") as src:
        while True:
            chunk = src.read(limit_bytes)
            if not chunk:
                break
            part = f"{path}.part{index:02d}"
            with open(part, "wb") as dst:
                dst.write(chunk)
            parts.append(part)
            log(f"  split part {index}: {os.path.basename(part)} ({human(len(chunk))})")
            index += 1
    return parts


# --------------------------------------------------------------------------- #
# Uploading
# --------------------------------------------------------------------------- #
class MultipartBody:
    """Stream a multipart/form-data body from disk without copying the file."""

    def __init__(self, path, field="file", filename=None, fields=None, boundary="----tgvendor"):
        self.path = path
        self.boundary = boundary
        self.filename = filename or os.path.basename(path)
        self.fields = fields or {}
        self.size = os.path.getsize(path)
        parts = []
        for key, value in self.fields.items():
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n"
            )
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{self.filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
        )
        self.preamble = "".join(parts).encode()
        self.trailer = f"\r\n--{boundary}--\r\n".encode()
        self.length = len(self.preamble) + self.size + len(self.trailer)
        self.sent = 0
        self._fh = None
        self._stage = 0

    def content_type(self):
        return f"multipart/form-data; boundary={self.boundary}"

    def read(self, amount=-1):
        if self._stage == 0:
            self._stage = 1
            data = self.preamble
        elif self._stage == 1:
            if self._fh is None:
                self._fh = open(self.path, "rb")
            data = self._fh.read(amount if amount and amount > 0 else 64 * 1024)
            if not data:
                self._stage = 2
                data = self.trailer
        elif self._stage == 2:
            data = self.trailer
            self._stage = 3
        else:
            data = b""
        self.sent += len(data)
        return data

    def close(self):
        if self._fh:
            self._fh.close()


def pick_server(zone=None, prefer=None):
    with urllib.request.urlopen(API_SERVERS, timeout=60) as resp:
        servers = json.load(resp).get("data", {}).get("servers", [])
    if not servers:
        raise RuntimeError("gofile returned no upload servers")
    if prefer:
        for srv in servers:
            if srv.get("name") == prefer:
                return srv["name"]
    if zone:
        for srv in servers:
            if srv.get("zone") == zone:
                return srv["name"]
    return servers[0]["name"]


def upload_part(server, path, token=None, folder_id=None, timeout=1800):
    """POST one file to a gofile store; returns the parsed data dict."""
    fields = {}
    if folder_id:
        fields["folderId"] = folder_id
    body = MultipartBody(path, fields=fields)
    headers = {
        "Content-Type": body.content_type(),
        "Content-Length": str(body.length),
        "User-Agent": "tg-vendor-extractor",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    log(f"  uploading {os.path.basename(path)} ({human(body.length)}) to {server}")
    started = time.monotonic()
    throttle = Throttle(interval=10.0)
    conn = http.client.HTTPSConnection(server if "." in server else f"{server}.gofile.io", timeout=timeout)
    try:
        conn.putrequest("POST", UPLOAD_PATH)
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.endheaders()
        chunk = 1024 * 256
        while True:
            data = body.read(chunk)
            if not data:
                break
            conn.send(data)
            if throttle.ready(body.sent, body.length):
                elapsed = max(time.monotonic() - started, 0.001)
                log(f"    {human(body.sent)} / {human(body.length)} "
                    f"({int(body.sent * 100 / body.length)}%), "
                    f"{human(body.sent / elapsed)}/s, {int(elapsed)}s")
        resp = conn.getresponse()
        payload = resp.read().decode("utf-8", "replace")
        status = resp.status
    finally:
        body.close()
        conn.close()

    try:
        parsed = json.loads(payload)
    except ValueError:
        raise RuntimeError(f"gofile returned HTTP {status} with a non-JSON body")
    if parsed.get("status") != "ok":
        raise RuntimeError(f"gofile rejected the upload: {parsed.get('status')} ({status})")
    return parsed.get("data") or {}


def upload(parts, token=None, zone=None, prefer=None, folder_id=None):
    results = []
    server = pick_server(zone, prefer)
    log(f"gofile upload server: {server}")
    guest_token = token
    folder = folder_id
    for index, part in enumerate(parts, 1):
        attempts = [server]
        last_error = None
        for attempt in range(3):
            target = attempts[min(attempt, len(attempts) - 1)]
            try:
                data = upload_part(target, part, token=guest_token, folder_id=folder)
                if not folder:
                    folder = data.get("parentFolder") or folder
                if not guest_token:
                    guest_token = data.get("guestToken") or guest_token
                results.append({"part": os.path.basename(part), "data": data})
                log(f"  [{index}/{len(parts)}] uploaded: {data.get('downloadPage', '(no link)')}")
                break
            except (RuntimeError, OSError, http.client.HTTPException, urllib.error.URLError) as exc:
                last_error = exc
                log(f"  [{index}/{len(parts)}] attempt {attempt + 1} failed: {exc}")
                if attempt == 0:
                    try:
                        server = pick_server(zone, prefer)
                        attempts.append(server)
                        log(f"  retrying on {server}")
                    except OSError:
                        pass
                time.sleep(5 * (attempt + 1))
        else:
            raise RuntimeError(f"could not upload {os.path.basename(part)}: {last_error}")
    return results, folder, guest_token


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--path", dest="paths", action="append", required=True,
                    help="file or directory to upload (repeatable)")
    ap.add_argument("--name", default="", help="archive base name")
    ap.add_argument("--json", dest="json_out", default="", help="write the result here")
    ap.add_argument("--token-env", default="",
                    help="name of the env var holding a gofile account token (optional)")
    ap.add_argument("--zone", default="", help="prefer a server in this zone, e.g. eu")
    ap.add_argument("--server", default="", help="use this upload server")
    ap.add_argument("--no-compress", action="store_true", help="tar without gzip")
    ap.add_argument("--compress-level", type=int, default=1, help="gzip level, 0-9")
    ap.add_argument("--max-part-mib", type=int, default=1900,
                    help="split the archive into parts of at most this size")
    ap.add_argument("--workdir", default="work", help="where to build the archive")
    ap.add_argument("--dry-run", action="store_true", help="pack but do not upload")
    args = ap.parse_args()

    missing = [p for p in args.paths if not os.path.exists(p)]
    if missing:
        sys.exit(f"error: nothing at {', '.join(missing)}")

    token = ""
    if args.token_env:
        token = os.environ.get(args.token_env, "").strip()

    stamp = time.strftime("%Y%m%d", time.gmtime())
    base = args.name or f"vendor-{stamp}"
    os.makedirs(args.workdir, exist_ok=True)
    archive = os.path.join(args.workdir, archive_name(base, not args.no_compress))

    log(f"packing {len(args.paths)} path(s) into {os.path.basename(archive)}")
    count, size, seconds = make_archive(
        args.paths, archive, compress=not args.no_compress, compress_level=args.compress_level
    )
    log(f"packed {count} files, {human(size)}, in {seconds}s")

    limit = args.max_part_mib * 1024 * 1024
    if size > limit:
        log(f"archive is larger than {args.max_part_mib} MiB, splitting")
        parts = split_archive(archive, limit)
    else:
        parts = [archive]

    result = {"archive": archive, "files": count, "bytes": size, "parts": [], "link": "", "folder": ""}
    if args.dry_run:
        log(f"dry run: {len(parts)} part(s) would be uploaded, largest {human(limit)}")
        for part in parts:
            log(f"  {os.path.basename(part)} ({human(os.path.getsize(part))})")
        result["parts"] = [{"part": os.path.basename(p), "bytes": os.path.getsize(p)} for p in parts]
    else:
        results, folder, _token = upload(
            parts, token=token or None, zone=args.zone or None, prefer=args.server or None
        )
        for item in results:
            data = item["data"]
            result["parts"].append({
                "part": item["part"],
                "link": data.get("downloadPage", ""),
                "bytes": data.get("size", 0),
                "md5": data.get("md5", ""),
            })
        first = result["parts"][0]["link"] if result["parts"] else ""
        result["link"] = first
        if folder and len(result["parts"]) > 1:
            code = results[0]["data"].get("parentFolderCode") if results else ""
            result["folder"] = f"https://gofile.io/d/{code}" if code else ""
        log("")
        if result["link"]:
            log(f"download link: {result['link']}")
        if result["folder"]:
            log(f"folder with all parts: {result['folder']}")

    if args.json_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)

    return 0 if result["parts"] else 1


if __name__ == "__main__":
    sys.exit(main())
