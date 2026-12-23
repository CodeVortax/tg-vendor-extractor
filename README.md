# tg-vendor-extractor

Pulls a vendor image out of a Telegram post and turns it into a
`vendor/realme/RE58BC` tree (blobs + `Android.bp` + `RE58BC-vendor.mk`), then
pushes that tree to the private repository `CodeVortax/vendor_realme_RE58BC`.

The only trigger is `workflow_dispatch`, so nothing runs on its own.

## What the workflow does

1. Downloads the media of `t.me/cheipos/3512` (album siblings included) with
   Telethon, using a `StringSession`.
2. Unpacks it: zip / tar / gzip / xz archives, then Android sparse images, then
   the filesystem itself — ext4 via `debugfs`, erofs via `fsck.erofs`, with a
   read-only loop mount as fallback.
3. Clones `CodeVortax/android_device_realme_RE58BC` and reads
   `proprietary-files.txt`.
4. Copies every listed blob that actually exists in the image into
   `proprietary/<path>` and generates:
   - `Android.bp` — `cc_prebuilt_library_shared` / `cc_prebuilt_binary` for ELF,
     `prebuilt_etc`, `prebuilt_firmware`, `sh_binary`, `android_app_import` for
     the rest, with the install partition taken from the blob's path.
   - `RE58BC-vendor.mk` — `PRODUCT_PACKAGES`, plus `PRODUCT_COPY_FILES` for
     paths that have no fitting Soong module type.
5. Writes a report (`missing-required.txt`, `missing-optional.txt`,
   `symlinks.txt`, `summary.md`) to the job summary and as an artifact.
6. Commits and pushes the tree to `CodeVortax/vendor_realme_RE58BC`.

Blobs that are not in the image are only reported — never invented. Lines
prefixed with `-` in `proprietary-files.txt` count as optional. With
`fail_on_missing` (the default) the job stops before pushing.

## Secrets

| Name | Used for |
| --- | --- |
| `TG_API_ID` | Telethon API id |
| `TG_API_HASH` | Telethon API hash |
| `TG_SESSION` | Telethon `StringSession`, must be authorised |
| `GH_PAT` | clone the device tree and push the vendor repo |

They are read from the environment only, never printed; the job fails early
with an error naming the missing secret.

## Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `post` | `cheipos/3512` | `<channel>/<message_id>` to extract |
| `device_branch` | `main` | branch of the device tree holding `proprietary-files.txt` |
| `target_branch` | *(empty)* | branch to push; empty means the repo's default branch |
| `fail_on_missing` | `true` | fail instead of pushing when a required blob is absent |
| `dry_run` | `false` | build and report, but do not push |

## Notes

- Symlink entries (`;SYMLINK=...`) are materialised as a copy of the blob, so
  both paths exist. Git stores identical content once, so this costs little.
- `*_dlkm` paths go through `PRODUCT_COPY_FILES`, since Soong has no install
  module type for them.
- Images that are themselves dynamic-partition (`super`) containers are not
  split; unpack them first and feed the parts.
