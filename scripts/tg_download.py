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


async def download(channel, msg_id, outdir):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id_raw = env("TG_API_ID")
    try:
        api_id = int(api_id_raw)
    except ValueError:
        sys.exit("error: TG_API_ID is not an integer")
    del api_id_raw

    log(f"connecting to Telegram (api id {api_id})")
    client = TelegramClient(
        StringSession(env("TG_SESSION")),
        api_id,
        env("TG_API_HASH"),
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
        if getattr(message, "grouped_id", None):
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

        media = [m for m in messages if has_media(m)]
        if not media:
            sys.exit(f"error: message {channel}/{msg_id} has no downloadable media")
        planned = sum(getattr(m.document or m.photo, "size", 0) for m in media)
        log(f"{len(media)} file(s) to download, about {human(planned)} in total")

        downloaded = []
        for index, msg in enumerate(media, 1):
            name = document_name(msg) if msg.document else None
            target = os.path.join(outdir, name) if name else outdir
            size = getattr(msg.document or msg.photo, "size", 0)
            log(f"[{index}/{len(media)}] downloading {name or 'unnamed'} ({human(size)})")
            path = await client.download_media(
                msg, file=target, progress_callback=Progress(name or f"message {msg.id}")
            )
            if not path:
                log(f"[{index}/{len(media)}] no file returned for message {msg.id}, skipping")
                continue
            path = os.path.abspath(path)
            actual = os.path.getsize(path)
            downloaded.append(
                {"path": path, "name": os.path.basename(path), "size": actual, "message_id": msg.id}
            )
            log(f"[{index}/{len(media)}] done: {os.path.basename(path)} ({human(actual)}) from message {msg.id}")

        if not downloaded:
            sys.exit(f"error: message {channel}/{msg_id} has no downloadable media")

        return downloaded


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--post", default="cheipos/3512", help="<channel>/<message_id> or t.me URL")
    ap.add_argument("--out", default="download", help="output directory")
    args = ap.parse_args()

    channel, msg_id = parse_post(args.post)
    os.makedirs(args.out, exist_ok=True)

    downloaded = asyncio.run(download(channel, msg_id, args.out))

    manifest = {"post": f"{channel}/{msg_id}", "files": downloaded}
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    total = sum(f["size"] for f in downloaded)
    log(f"total: {len(downloaded)} file(s), {human(total)}")


if __name__ == "__main__":
    main()
