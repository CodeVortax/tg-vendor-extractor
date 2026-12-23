#!/usr/bin/env python3
"""Download the media of a Telegram post with a Telethon StringSession.

Secrets are read from the environment (TG_API_ID, TG_API_HASH, TG_SESSION) and
are never printed. Output is a directory of downloaded files plus manifest.json.
"""

import argparse
import asyncio
import json
import os
import sys
import time


def log(msg):
    print(msg, flush=True)


def human(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


CHUNK_SIZE = 512 * 1024  # Telegram's maximum GetFile length
MIN_PARALLEL_SIZE = 4 * 1024 * 1024


class _Fallback(Exception):
    """Fall back to Telethon's regular downloader (e.g. on a CDN redirect)."""


class Progress:
    """Report transfer progress often enough to prove the job is alive."""

    def __init__(self, label, interval=5.0):
        self.label = label
        self.interval = interval
        self.started = time.monotonic()
        self.last = 0.0
        self.last_pct = -1

    def __call__(self, current, total):
        now = time.monotonic()
        pct = int(current * 100 / total) if total else -1
        # Every 5 seconds, or on each new 10% step if nothing moved otherwise.
        if now - self.last < self.interval and pct != -1 and pct // 10 == self.last_pct // 10:
            return
        if pct != -1 and pct == self.last_pct and now - self.last < self.interval * 4:
            return
        self.last, self.last_pct = now, pct
        elapsed = max(now - self.started, 0.001)
        speed = current / elapsed
        if total:
            log(f"  {self.label}: {human(current)} / {human(total)} ({pct}%), {human(speed)}/s")
        else:
            log(f"  {self.label}: {human(current)}, {human(speed)}/s")


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"error: required environment variable {name} is empty")
    return value


def parse_post(post):
    """Accept 'channel/123', 'https://t.me/channel/123', '@channel/123'."""
    raw = post.strip().rstrip("/")
    for prefix in ("https://", "http://"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    if raw.startswith("t.me/"):
        raw = raw[len("t.me/"):]
    if raw.startswith("telegram.me/"):
        raw = raw[len("telegram.me/"):]
    parts = raw.split("/")
    if len(parts) < 2:
        sys.exit(f"error: cannot parse post {post!r}, expected <channel>/<message_id>")
    try:
        msg_id = int(parts[-1])
    except ValueError:
        sys.exit(f"error: last path segment of {post!r} is not a message id")
    channel = "/".join(parts[:-1])
    return channel, msg_id


def document_name(message):
    for attr in getattr(message.document, "attributes", []) or []:
        name = getattr(attr, "file_name", None)
        if name:
            return name
    return None


def has_media(message):
    return bool(getattr(message, "document", None) or getattr(message, "photo", None))


async def _download_range(wc, info, sender, path, start, end, total, idx, progress, label):
    """Download one contiguous byte range with repeated GetFile requests."""
    from telethon import errors
    from telethon.tl import functions, types

    offset = start
    while offset < end:
        result = None
        last_error = None
        for attempt in range(1, 6):
            request = functions.upload.GetFileRequest(
                info.location, offset=offset, limit=CHUNK_SIZE
            )
            try:
                result = await wc._call(sender, request)
                break
            except errors.FloodWaitError as exc:
                last_error = exc
                wait = max(int(getattr(exc, "seconds", 0)), 1)
                log(f"  {label}: flood wait {wait}s at {human(offset)}")
                await asyncio.sleep(wait)
            except Exception as exc:  # noqa: BLE001 - retry transient network errors
                last_error = exc
                log(f"  {label}: {human(offset)} failed (attempt {attempt}/5): "
                    f"{type(exc).__name__}: {str(exc)[:160]}")
                await asyncio.sleep(min(2 * attempt, 10))
        if result is None:
            raise RuntimeError(f"download failed at {human(offset)}: {last_error}")
        if isinstance(result, types.upload.FileCdnRedirect):
            raise _Fallback("Telegram redirected the download to its CDN")
        data = getattr(result, "bytes", b"") or b""
        if not data:
            if offset >= total:
                break
            raise RuntimeError(f"empty chunk at {human(offset)}")
        take = data[: end - offset]
        with open(path, "r+b") as fh:
            fh.seek(offset)
            fh.write(take)
        offset += len(take)
        progress[idx] += len(take)


async def _download_parallel(client, session_str, api_id, api_hash, message, target,
                             connections, label):
    """Download a document over several parallel Telegram connections."""
    from telethon import TelegramClient, utils
    from telethon.sessions import StringSession

    info = utils._get_file_info(message)
    size = info.size or getattr(getattr(message, "document", None), "size", 0)
    total_chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE
    conns = max(1, min(connections, total_chunks))
    if conns <= 1 or not size:
        return await client.download_media(
            message, file=target, progress_callback=Progress(label)
        )

    log(f"  {label}: {conns} parallel connections, {human(size)} in {total_chunks} chunks")
    with open(target, "wb") as fh:
        fh.truncate(size)

    progress = [0] * conns
    workers = []
    try:
        # Dedicated connections for this file: files may be downloaded
        # concurrently, so none of them may share the metadata client's sender.
        for _ in range(conns):
            wc = TelegramClient(
                StringSession(session_str), api_id, api_hash,
                connection_retries=10, request_retries=10,
            )
            await wc.connect()
            workers.append(wc)
        clients = workers

        ranges = []
        next_chunk = 0
        for idx in range(conns):
            count = total_chunks // conns + (1 if idx < total_chunks % conns else 0)
            start = next_chunk * CHUNK_SIZE
            next_chunk += count
            end = min(size, next_chunk * CHUNK_SIZE)
            ranges.append((idx, start, end))

        async def worker(idx, start, end):
            wc = clients[idx]
            sender = wc._sender
            exported = False
            if wc.session.dc_id != info.dc_id:
                sender = await wc._borrow_exported_sender(info.dc_id)
                exported = True
            try:
                await _download_range(
                    wc, info, sender, target, start, end, size, idx, progress, label
                )
            finally:
                if exported:
                    await wc._return_exported_sender(sender)

        started = time.monotonic()

        async def monitor():
            while True:
                await asyncio.sleep(5)
                current = sum(progress)
                pct = int(current * 100 / size) if size else 0
                speed = current / max(time.monotonic() - started, 0.001)
                log(f"  {label}: {human(current)} / {human(size)} ({pct}%), "
                    f"{human(speed)}/s, {conns} connections")

        tasks = [asyncio.create_task(worker(idx, start, end))
                 for idx, start, end in ranges]
        monitor_task = asyncio.create_task(monitor())
        fallback = None
        try:
            await asyncio.gather(*tasks)
        except _Fallback as exc:
            fallback = exc
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass

        if fallback is not None:
            log(f"  {label}: {fallback}; falling back to the single-connection downloader")
            return await workers[0].download_media(
                message, file=target, progress_callback=Progress(label)
            )

        elapsed = max(time.monotonic() - started, 0.001)
        done = sum(progress)
        if done != size or os.path.getsize(target) != size:
            raise RuntimeError(
                f"{label}: incomplete download ({human(done)} of {human(size)})"
            )
        log(f"  {label}: done in {int(elapsed)}s, {human(size / elapsed)}/s "
            f"over {conns} connections")
        return target
    finally:
        for wc in workers:
            try:
                await wc.disconnect()
            except Exception:  # noqa: BLE001 - best effort cleanup
                pass


async def download(channel, msg_id, outdir, scan_window=0, match=None,
                   group_by_album=True, connections=8, file_concurrency=3):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id_raw = env("TG_API_ID")
    try:
        api_id = int(api_id_raw)
    except ValueError:
        sys.exit("error: TG_API_ID is not an integer")
    del api_id_raw
    session_str = env("TG_SESSION")
    api_hash = env("TG_API_HASH")

    log(f"connecting to Telegram (api id {api_id})")
    client = TelegramClient(
        StringSession(session_str),
        api_id,
        api_hash,
        connection_retries=10,
        request_retries=10,
    )

    async with client:
        if not await client.is_user_authorized():
            sys.exit("error: TG_SESSION is not an authorized session")
        log("session authorised, resolving channel")
        try:
            entity = await client.get_entity(channel)
        except Exception as exc:  # noqa: BLE001 - surface a readable message
            sys.exit(f"error: cannot resolve channel {channel!r}: {type(exc).__name__}: {exc}")
        log(f"channel resolved: {getattr(entity, 'title', channel)!r}")

        log(f"fetching message {msg_id}")
        message = await client.get_messages(entity, ids=msg_id)
        if message is None:
            sys.exit(f"error: message {channel}/{msg_id} not found (or not visible to this account)")

        messages = [message]
        if group_by_album and getattr(message, "grouped_id", None):
            # An album: grab the siblings so we do not miss an image or part file.
            log("message belongs to an album, collecting the other parts")
            lo, hi = msg_id - 10, msg_id + 10
            siblings = [
                m
                async for m in client.iter_messages(entity, min_id=lo, max_id=hi)
                if getattr(m, "grouped_id", None) == message.grouped_id
            ]
            if siblings:
                messages = sorted(siblings, key=lambda m: m.id)

        if scan_window:
            # Split uploads (file.7z.001, .002, ...) are often separate messages
            # rather than one album, so walk the neighbourhood and keep every
            # document whose name matches.
            import fnmatch

            pattern = match or "*"
            log(f"scanning messages {msg_id - scan_window}..{msg_id + scan_window} for {pattern!r}")
            by_name = {}
            for msg in messages:
                if has_media(msg) and msg.document:
                    name = document_name(msg)
                    if name and fnmatch.fnmatch(name, pattern):
                        by_name[name] = msg
            wanted = list(range(max(1, msg_id - scan_window), msg_id + scan_window + 1))
            found = 0
            async for msg in client.iter_messages(entity, min_id=min(wanted) - 1,
                                                  max_id=max(wanted) + 1):
                if not (msg.document and has_media(msg)):
                    continue
                name = document_name(msg)
                if not name or not fnmatch.fnmatch(name, pattern):
                    continue
                found += 1
                if name in by_name and by_name[name].id != msg.id:
                    log(f"  {name}: also in message {msg.id}, keeping message {by_name[name].id}")
                    continue
                by_name.setdefault(name, msg)
            messages = [by_name[k] for k in sorted(by_name)]
            log(f"matched {len(messages)} file(s) in the scan window")

        media = [m for m in messages if has_media(m)]
        if not media:
            sys.exit(f"error: message {channel}/{msg_id} has no downloadable media")
        planned = sum(getattr(m.document or m.photo, "size", 0) for m in media)
        log(f"{len(media)} file(s) to download, about {human(planned)} in total")

        sem = asyncio.Semaphore(max(1, file_concurrency))

        async def fetch(index, msg):
            async with sem:
                name = document_name(msg) if msg.document else None
                target = os.path.join(outdir, name) if name else outdir
                size = getattr(msg.document or msg.photo, "size", 0)
                log(f"[{index}/{len(media)}] downloading {name or 'unnamed'} ({human(size)})")
                if msg.document and connections > 1 and size >= MIN_PARALLEL_SIZE:
                    path = await _download_parallel(
                        client, session_str, api_id, api_hash, msg, target,
                        connections, name or f"message {msg.id}",
                    )
                else:
                    path = await client.download_media(
                        msg, file=target, progress_callback=Progress(name or f"message {msg.id}")
                    )
                if not path:
                    log(f"[{index}/{len(media)}] no file returned for message {msg.id}, skipping")
                    return None
                path = os.path.abspath(path)
                actual = os.path.getsize(path)
                log(f"[{index}/{len(media)}] done: {os.path.basename(path)} ({human(actual)}) from message {msg.id}")
                return {"path": path, "name": os.path.basename(path), "size": actual,
                        "message_id": msg.id}

        tasks = [asyncio.create_task(fetch(index, msg))
                 for index, msg in enumerate(media, 1)]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        downloaded = [item for item in results if item]

        if not downloaded:
            sys.exit(f"error: message {channel}/{msg_id} has no downloadable media")

        return downloaded


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--post", default="cheipos/3512", help="<channel>/<message_id> or t.me URL")
    ap.add_argument("--out", default="download", help="output directory")
    ap.add_argument("--scan", type=int, default=0, metavar="N",
                    help="also take documents matching --match within N messages of the post")
    ap.add_argument("--match", default="", metavar="GLOB",
                    help="filename glob for --scan, e.g. 'super.7z.*'")
    ap.add_argument("--no-album", action="store_true", help="do not follow album siblings")
    ap.add_argument("--connections", type=int, default=8, metavar="N",
                    help="parallel Telegram connections per file (default 8, 1 disables)")
    ap.add_argument("--file-concurrency", type=int, default=3, metavar="N",
                    help="number of files to download at the same time (default 3)")
    args = ap.parse_args()

    channel, msg_id = parse_post(args.post)
    os.makedirs(args.out, exist_ok=True)

    downloaded = asyncio.run(
        download(channel, msg_id, args.out,
                 scan_window=args.scan, match=args.match or None,
                 group_by_album=not args.no_album,
                 connections=max(1, args.connections),
                 file_concurrency=max(1, args.file_concurrency))
    )

    manifest = {"post": f"{channel}/{msg_id}", "files": downloaded}
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    total = sum(f["size"] for f in downloaded)
    log(f"total: {len(downloaded)} file(s), {human(total)}")
    for item in downloaded:
        log(f"  {item['name']} ({human(item['size'])})")
    return 0 if downloaded else 1


if __name__ == "__main__":
    sys.exit(main())
