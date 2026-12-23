# tg-vendor-extractor

Pulls an Android firmware from Telegram, extracts its partitions and turns them
into a `vendor/realme/RE58BC` tree (blobs + `Android.bp` + `RE58BC-vendor.mk`),
then pushes that tree to the private repository
`CodeVortax/vendor_realme_RE58BC`.

The only trigger is `workflow_dispatch`, so nothing runs on its own.

## What the workflow does

1. Downloads the media of `t.me/updategsichat/119984` with Telethon, using a
   `StringSession`. Split uploads are found by scanning the neighbouring
   messages for a filename glob (`super.7z.*` by default).
   Downloads use several parallel Telegram connections and `cryptg` when a
   wheel is available.
2. Extracts split `7z` archives from their `.001` part, and if the result
   contains a `super.img`, converts sparse super images to raw and unpacks the
   logical partitions with `scripts/lpunpack.py` (odm, vendor, product,
   system_ext and any other non-system partitions; `system`, `system_a` and
   `system_b` are skipped).
3. Unpacks the partition images: Android sparse images, then the filesystem
   itself — ext4 via `debugfs`, erofs via `fsck.erofs`, with a read-only loop
   mount as fallback. Legacy single-image posts (for example `cheipos/3512`)
   still work through the same `unpack_image.py` path.
4. Clones `CodeVortax/android_device_realme_RE58BC` and reads
   `proprietary-files.txt`.
5. Checks the build fingerprints of the extracted odm/vendor/product/system_ext
   (and oem, when present) trees against `RMX3830` / `RE58BC`, and compares the
   vendor fingerprint with the earlier firmware (`compare_post`, default
   `cheipos/3512`) when given.
6. Copies every listed blob that actually exists in the image into
   `proprietary/<path>`, except files the Android build generates itself:
   `vendor`/`odm` `etc/group`, `etc/passwd`, `etc/fs_config_*`,
   `etc/selinux/*`, `build.prop`, `NOTICE.xml*`, and stock `vendor/etc/init/*.rc`
   files for services the ROM generates itself. Those are reported as skipped
   and never pushed. It generates:
   - `Android.bp` — `cc_prebuilt_library_shared` / `cc_prebuilt_binary` for ELF,
     `prebuilt_etc`, `prebuilt_firmware`, `sh_binary`, `android_app_import` for
     the rest, with the install partition taken from the blob's path.
   - `RE58BC-vendor.mk` — `PRODUCT_PACKAGES`, plus `PRODUCT_COPY_FILES` for
     paths that have no fitting Soong module type.
7. Uploads each extracted partition image separately to gofile.io (every
   non-system partition gets its own link), and saves the links with sizes and
   SHA-256 digests only to `gofile-links.md` in the private vendor repository.
   Links, folder codes and guest tokens are never printed or put in job
   summaries, notices or artifacts of this public repository.
8. Writes a report (`missing-required.txt`, `missing-optional.txt`,
   `skipped-generated.txt`, `symlinks.txt`, `summary.md`) to the job summary
   and as an artifact.
9. Commits and pushes the tree (and `gofile-links.md` when present) to
   `CodeVortax/vendor_realme_RE58BC`.
10. Deletes downloaded archives, `super.img`, extracted partition images and
    unpacked trees from the runner when the job ends.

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

Optional:

| Name | Used for |
| --- | --- |
| `GOFILE_TOKEN` | gofile.io account token; without it the upload is anonymous |

They are read from the environment only, never printed; the job fails early
with an error naming the missing required secret.

## Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `post` | `updategsichat/119984` | `<channel>/<message_id>` to extract |
| `scan_window` | `300` | also take matching documents within N messages of the post (`0` disables) |
| `scan_match` | `super.7z.*` | filename glob used when scanning for split parts |
| `device_branch` | `main` | branch of the device tree holding `proprietary-files.txt` |
| `target_branch` | *(empty)* | branch to push; empty means the repo's default branch |
| `compare_post` | `cheipos/3512` | earlier firmware whose vendor fingerprint is compared (empty = skip) |
| `fail_on_missing` | `true` | fail instead of pushing when a required blob is absent |
| `dry_run` | `false` | build and report, but do not push |
| `upload_gofile` | `false` | pack the vendor tree and upload it to gofile.io; links are never printed |

## Notes

- **gofile upload.** `scripts/upload_partitions.py` uploads each extracted
  non-system partition image separately and writes the links, sizes and
  SHA-256 digests only to the requested markdown file (committed privately as
  `gofile-links.md`). `scripts/upload_gofile.py` can optionally pack the vendor
  tree itself; it never prints links, folder codes or guest tokens. The
  optional `GOFILE_TOKEN` is only read from an environment variable and never
  printed. Anonymous gofile links expire after a period of inactivity, so add a
  `GOFILE_TOKEN` secret if the links have to last.
- **Telegram downloads.** `scripts/tg_download.py` splits large files into
  512 KiB ranges and downloads them over several connections in parallel
  (`--connections`, 8 by default), and downloads multiple files at the same time
  (`--file-concurrency`, 3 by default); the workflow also installs `cryptg`.
- Symlink entries (`;SYMLINK=...`) are materialised as a copy of the blob, so
  both paths exist. Git stores identical content once, so this costs little.
- `*_dlkm` paths go through `PRODUCT_COPY_FILES`, since Soong has no install
  module type for them.
- `lpunpack` is not packaged on Ubuntu, so `scripts/lpunpack.py` reads the
  liblp metadata directly (both CRC32 and SHA-256 header layouts) and copies
  extents without guessing.
