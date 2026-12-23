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
        try:
            entity = await client.get_entity(channel)
        except Exception as exc:  # noqa: BLE001 - surface a readable message
            sys.exit(f"error: cannot resolve channel {channel!r}: {type(exc).__name__}: {exc}")

        message = await client.get_messages(entity, ids=msg_id)
        if message is None:
            sys.exit(f"error: message {channel}/{msg_id} not found (or not visible to this account)")

        messages = [message]
        if getattr(message, "grouped_id", None):
            # An album: grab the siblings so we do not miss an image or part file.
            lo, hi = msg_id - 10, msg_id + 10
            siblings = [
                m
                async for m in client.iter_messages(entity, min_id=lo, max_id=hi)
                if getattr(m, "grouped_id", None) == message.grouped_id
            ]
            if siblings:
                messages = sorted(siblings, key=lambda m: m.id)

        downloaded = []
        for msg in messages:
            if not has_media(msg):
                continue
            name = document_name(msg) if msg.document else None
            target = os.path.join(outdir, name) if name else outdir
            path = await client.download_media(msg, file=target)
            if not path:
                continue
            path = os.path.abspath(path)
            size = os.path.getsize(path)
            downloaded.append(
                {"path": path, "name": os.path.basename(path), "size": size, "message_id": msg.id}
            )
            print(f"downloaded: {os.path.basename(path)} ({size} bytes) from message {msg.id}")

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
    print(f"total: {len(downloaded)} file(s), {total} bytes")


if __name__ == "__main__":
    main()
