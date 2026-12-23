#!/usr/bin/env python3
"""Build a vendor tree from proprietary-files.txt.

Copies every blob that really exists in the unpacked image into
``<out>/proprietary/<path>`` and generates ``Android.bp`` plus
``<DEVICE>-vendor.mk`` for it. Blobs that are not in the image are reported,
never fabricated.
"""

import argparse
import json
import os
import re
import shutil
import struct
import sys
import time

PARTITION_VARS = {
    "vendor": "TARGET_COPY_OUT_VENDOR",
    "system": "TARGET_COPY_OUT_SYSTEM",
    "system_ext": "TARGET_COPY_OUT_SYSTEM_EXT",
    "product": "TARGET_COPY_OUT_PRODUCT",
    "odm": "TARGET_COPY_OUT_ODM",
    "odm_dlkm": "TARGET_COPY_OUT_ODM_DLKM",
    "vendor_dlkm": "TARGET_COPY_OUT_VENDOR_DLKM",
}

# Soong install-partition properties, so a blob lands on the partition it came
# from, not always on /vendor.
PARTITION_PROPS = {
    "vendor": "vendor",
    "odm": "device_specific",
    "product": "product_specific",
    "system_ext": "system_ext_specific",
}
PARTITION_PROP_ORDER = ("vendor", "device_specific", "product_specific", "system_ext_specific")

ET_DYN = 3

# Files that the Android build generates itself for vendor/ and odm/. Copying
# them out of the stock image makes the prebuilt tree clash with the build
# rules and duplicates generated metadata, so they are skipped and reported.
GENERATED_PARTITIONS = ("vendor", "odm")


def is_build_generated(blob_path):
    """Return True for vendor/odm files that the build generates itself."""
    partition, sep, rest = blob_path.partition("/")
    if not sep or partition not in GENERATED_PARTITIONS:
        return False
    if rest in ("etc/group", "etc/passwd"):
        return True
    if rest.startswith("etc/fs_config_"):
        return True
    if rest.startswith("etc/selinux/"):
        return True
    if rest == "build.prop" or rest.endswith("/build.prop"):
        return True
    return False


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# proprietary-files.txt parsing
# --------------------------------------------------------------------------- #
class Entry:
    __slots__ = ("path", "optional", "extras")

    def __init__(self, path, optional, extras):
        self.path = path
        self.optional = optional
        self.extras = extras

    @property
    def partition(self):
        return self.path.split("/", 1)[0] if "/" in self.path else ""


def parse_list(path):
    entries = []
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            # Some lists use '|' between the path and a checksum or hint.
            line = line.split("|")[0].strip()
            optional = False
            while line.startswith("-"):
                optional = True
                line = line[1:].strip()
            if not line:
                continue
            fields = line.split(";")
            src = fields[0].strip()
            extras = {}
            for chunk in fields[1:]:
                if "=" in chunk:
                    key, value = chunk.split("=", 1)
                    extras[key.strip().upper()] = value.strip()
                elif chunk.strip():
                    extras[chunk.strip().upper()] = ""
            if src:
                entries.append(Entry(src, optional, extras))
    return entries


# --------------------------------------------------------------------------- #
# Locating blobs inside the unpacked image trees
# --------------------------------------------------------------------------- #
def load_roots(images_json, extra_dirs):
    """Return [(dir, partition_hint)] to search."""
    roots = []
    if images_json and os.path.isfile(images_json):
        with open(images_json, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for img in data.get("images", []):
            name = os.path.basename(img.get("image", "")).lower()
            # Longest prefix first so system_ext_* is not mistaken for system.
            hint = next((p for p in sorted(PARTITION_VARS, key=len, reverse=True)
                         if name.startswith(p)), "")
            roots.append((img["dir"], hint))
    for directory in extra_dirs:
        if os.path.isdir(directory) and all(directory != r[0] for r in roots):
            roots.append((directory, ""))
    return roots


def locate(entry, roots):
    """Find the blob on disk. Returns (abspath, is_symlink) or (None, False)."""
    candidates = [entry.path]
    if entry.partition in PARTITION_VARS:
        candidates.append(entry.path.split("/", 1)[1])
    preferred = [r for r in roots if entry.partition and r[1] == entry.partition]
    rest = [r for r in roots if r not in preferred]
    for directory, _hint in preferred + rest:
        for candidate in candidates:
            full = os.path.join(directory, candidate)
            if os.path.islink(full) and os.path.exists(full):
                return full, True
            if os.path.isfile(full):
                return full, False
    return None, False


def elf_info(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(20)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    return {
        "bits": 64 if head[4] == 2 else 32,
        "shared": struct.unpack("<H", head[16:18])[0] == ET_DYN,
    }


def is_script(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# Module classification
# --------------------------------------------------------------------------- #
def classify(blob_path, src_on_disk):
    """Map a blob path to a Soong module description (or 'leftover')."""
    partition, _, rest_path = blob_path.partition("/")
    if not rest_path or partition not in PARTITION_VARS:
        return {"kind": "leftover"}
    if partition.endswith("_dlkm"):
        # Kernel modules are not Soong installable here; copy them verbatim.
        return {"kind": "leftover"}

    elf = elf_info(src_on_disk)
    dirname = os.path.dirname(rest_path)
    m = re.match(r"^(lib|lib64)/(.*)$", rest_path)
    if m and elf:
        libdir, inner = m.groups()
        sub = os.path.dirname(inner)
        return {
            "kind": "cc_prebuilt_library_shared" if elf["shared"] else "cc_prebuilt_binary",
            "sub": sub,
            "multilib": "64" if libdir == "lib64" or elf["bits"] == 64 else "32",
        }

    if re.match(r"^(bin|sbin)/", rest_path + "/"):
        inner = rest_path.split("/", 1)[1] if "/" in rest_path else ""
        sub = os.path.dirname(inner)
        if elf:
            return {"kind": "cc_prebuilt_binary", "sub": sub,
                    "multilib": "64" if elf["bits"] == 64 else "32"}
        if is_script(src_on_disk):
            return {"kind": "sh_binary", "sub": sub}
        return {"kind": "leftover"}

    if rest_path.endswith(".apk") and rest_path.split("/")[0] in ("app", "priv-app"):
        return {"kind": "android_app_import",
                "privileged": rest_path.split("/")[0] == "priv-app"}

    if partition == "vendor" and rest_path.startswith("firmware/"):
        inner = rest_path[len("firmware/"):]
        return {"kind": "prebuilt_firmware", "sub": os.path.dirname(inner)}

    if rest_path.startswith("etc/"):
        inner = rest_path[len("etc/"):]
        return {"kind": "prebuilt_etc", "sub": os.path.dirname(inner)}

    if elf and elf["shared"]:
        return {"kind": "cc_prebuilt_library_shared", "sub": dirname,
                "multilib": "64" if elf["bits"] == 64 else "32"}

    return {"kind": "leftover"}


def unique_name(base, taken):
    name = base
    counter = 2
    while name in taken:
        name = f"{base}_{counter}"
        counter += 1
    taken.add(name)
    return name


def module_for(blob_path, desc, src_rel, owner):
    """Turn a classification into a module dict (or a copy-file tuple)."""
    if desc["kind"] == "leftover":
        return None
    props = {}
    prop = PARTITION_PROPS.get(blob_path.split("/", 1)[0])
    if prop:
        props[prop] = True
    if desc["kind"] == "android_app_import":
        stem = os.path.splitext(os.path.basename(blob_path))[0]
        mod = {"type": "android_app_import", "base": stem or "RE58BC_app",
               "src": src_rel, "owner": owner,
               "privileged": desc.get("privileged", False)}
        mod.update(props)
        return mod

    base = "RE58BC_" + re.sub(r"[^A-Za-z0-9_]", "_", blob_path)
    mod = {"type": desc["kind"], "base": base, "src": src_rel, "owner": owner}
    if desc["kind"] != "prebuilt_firmware":
        # prebuilt_firmware always installs to /vendor/firmware and has no
        # partition properties.
        mod.update(props)
    if desc["kind"] in ("cc_prebuilt_library_shared", "cc_prebuilt_binary"):
        mod["multilib"] = desc.get("multilib", "64")
        if desc.get("sub"):
            mod["relative_install_path"] = desc["sub"]
    elif desc["kind"] == "prebuilt_etc":
        mod["filename"] = os.path.basename(blob_path)
        if desc.get("sub"):
            mod["sub_dir"] = desc["sub"]
    elif desc["kind"] == "prebuilt_firmware":
        mod["filename"] = os.path.basename(blob_path)
        if desc.get("sub"):
            mod["sub_dir"] = desc["sub"]
    elif desc["kind"] == "sh_binary":
        mod["filename"] = os.path.basename(blob_path)
        if desc.get("sub"):
            mod["sub_dir"] = desc["sub"]
    return mod


def resolve_link(entry, link):
    """Turn a ;SYMLINK= value into a partition-relative path.

    A bare name is a sibling of the blob, a value that starts with a known
    partition name is used verbatim, anything else is below the blob's
    partition.
    """
    link = link.strip().strip("/")
    if not link:
        return ""
    if "/" not in link:
        parent = os.path.dirname(entry.path)
        return f"{parent}/{link}" if parent else link
    if link.split("/", 1)[0] in PARTITION_VARS:
        return link
    return f"{entry.partition}/{link}" if entry.partition in PARTITION_VARS else link


def q(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_bp(modules, device, source):
    lines = [
        "// Automatically generated by tg-vendor-extractor. Do not edit by hand.",
        "// Device: realme/" + device,
        f"// Blobs come from {source} and",
        "// the file list in CodeVortax/android_device_realme_RE58BC.",
        "",
    ]
    for mod in modules:
        kind = mod["type"]
        lines.append(f"{kind} {{")
        lines.append(f"    name: {q(mod['name'])},")
        if mod.get("owner"):
            lines.append(f"    owner: {q(mod['owner'])},")
        if kind in ("cc_prebuilt_library_shared", "cc_prebuilt_binary"):
            lines.append(f"    srcs: [{q(mod['src'])}],")
            lines.append("    strip: { none: true },")
            lines.append("    check_elf_files: false,")
        elif kind == "android_app_import":
            lines.append(f"    apk: {q(mod['src'])},")
            lines.append('    certificate: "PRESIGNED",')
            lines.append("    presigned: true,")
            lines.append("    dex_preopt: { enabled: false },")
            lines.append(f"    privileged: {'true' if mod.get('privileged') else 'false'},")
        else:
            lines.append(f"    src: {q(mod['src'])},")
        if mod.get("filename"):
            lines.append(f"    filename: {q(mod['filename'])},")
        if mod.get("sub_dir"):
            lines.append(f"    sub_dir: {q(mod['sub_dir'])},")
        if mod.get("relative_install_path"):
            lines.append(f"    relative_install_path: {q(mod['relative_install_path'])},")
        if mod.get("compile_multilib"):
            lines.append(f"    compile_multilib: {q(mod['compile_multilib'])},")
        for prop in PARTITION_PROP_ORDER:
            if mod.get(prop):
                lines.append(f"    {prop}: true,")
        lines.append("}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_mk(device, packages, copy_files, source):
    out = [
        "# Automatically generated by tg-vendor-extractor. Do not edit by hand.",
        f"# Device: realme/{device}",
        f"# Source image: {source}",
        f"# Blob modules: {len(packages)}",
        "",
        "LOCAL_PATH := $(call my-dir)",
        "",
        f"PRODUCT_SOONG_NAMESPACES += vendor/realme/{device}",
        "",
    ]
    if packages:
        out.append("PRODUCT_PACKAGES += \\")
        names = sorted(packages)
        for i, name in enumerate(names):
            out.append(f"    {name}" + (" \\" if i < len(names) - 1 else ""))
        out.append("")
    if copy_files:
        out.append("# Files with no suitable Soong module type, installed verbatim.")
        out.append("PRODUCT_COPY_FILES += \\")
        for i, (src, dst) in enumerate(sorted(copy_files)):
            out.append(f"    {src}:{dst}" + (" \\" if i < len(copy_files) - 1 else ""))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", dest="file_list", required=True, help="proprietary-files.txt")
    ap.add_argument("--search", dest="search", nargs="*", default=[],
                    help="extracted image directories to search")
    ap.add_argument("--images-json", dest="images_json", default="",
                    help="images.json produced by unpack_image.py")
    ap.add_argument("--out", dest="outdir", required=True, help="vendor tree to create")
    ap.add_argument("--report", dest="reportdir", default="report")
    ap.add_argument("--owner", default="realme")
    ap.add_argument("--device", default="RE58BC")
    ap.add_argument("--source", default="t.me/cheipos/3512")
    ap.add_argument("--fail-on-missing", action="store_true",
                    help="exit non-zero when a required blob is absent")
    args = ap.parse_args()

    entries = parse_list(args.file_list)
    if not entries:
        sys.exit(f"error: {args.file_list} has no entries")

    roots = load_roots(args.images_json, args.search)
    if not roots:
        sys.exit("error: no extracted image directory to search in")
    log(f"{len(entries)} entries in {os.path.basename(args.file_list)}")
    for directory, hint in roots:
        log(f"  searching {directory}" + (f" (partition {hint})" if hint else ""))

    outdir = os.path.abspath(args.outdir)
    proprietary = os.path.join(outdir, "proprietary")
    if os.path.isdir(proprietary):
        shutil.rmtree(proprietary)
    os.makedirs(proprietary, exist_ok=True)

    reportdir = os.path.abspath(args.reportdir)
    os.makedirs(reportdir, exist_ok=True)

    modules = []
    taken = set()
    copied = {}
    copy_files = []
    missing = []
    missing_optional = []
    skipped_generated = []
    symlink_notes = []
    symlinked = []
    started = last_report = time.monotonic()

    def take(blob_path, src_on_disk):
        """Copy one blob into the tree and append its module."""
        if is_build_generated(blob_path):
            skipped_generated.append(blob_path)
            return
        if blob_path in copied:
            return
        dest = os.path.join(proprietary, blob_path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(src_on_disk, dest)
        os.chmod(dest, 0o644)
        copied[blob_path] = dest
        desc = classify(blob_path, dest)
        mod = module_for(blob_path, desc, os.path.join("proprietary", blob_path), args.owner)
        if mod is None:
            partition = blob_path.split("/", 1)[0]
            partition = partition if partition in PARTITION_VARS else "vendor"
            rel = blob_path.split("/", 1)[1] if "/" in blob_path else blob_path
            copy_files.append((f"vendor/realme/{args.device}/{os.path.join('proprietary', blob_path)}",
                               f"$({PARTITION_VARS[partition]})/{rel}"))
            return
        mod["name"] = unique_name(mod.pop("base"), taken)
        modules.append(mod)

    for index, entry in enumerate(entries, 1):
        if is_build_generated(entry.path):
            skipped_generated.append(entry.path)
        else:
            found, was_link = locate(entry, roots)
            if not found:
                (missing_optional if entry.optional else missing).append(entry.path)
            else:
                if was_link:
                    symlink_notes.append(f"{entry.path} (list entry is a symlink; stored as a regular file)")
                take(entry.path, found)

                link = entry.extras.get("SYMLINK")
                if link:
                    link_path = resolve_link(entry, link)
                    target = os.path.join(proprietary, entry.path)
                    if link_path and is_build_generated(link_path):
                        skipped_generated.append(link_path)
                    elif link_path and link_path not in copied and os.path.isfile(target):
                        # Materialise the link target so both paths exist. Nothing is
                        # invented: the bytes are exactly the blob's bytes.
                        take(link_path, target)
                        symlinked.append(f"{link_path} -> {entry.path}")

        # Progress every 200 entries and at least every 10 seconds, so a long
        # list never looks hung.
        now = time.monotonic()
        if index % 200 == 0 or now - last_report >= 10 or index == len(entries):
            last_report = now
            log(
                f"  [{index}/{len(entries)}] {index * 100 // len(entries)}% "
                f"copied {len(copied)}, modules {len(modules)}, "
                f"copy-files {len(copy_files)}, missing {len(missing) + len(missing_optional)}, "
                f"skipped {len(set(skipped_generated))} ({int(now - started)}s)"
            )

    with open(os.path.join(outdir, "Android.bp"), "w", encoding="utf-8") as fh:
        fh.write(render_bp(modules, args.device, args.source))
    packages = {m["name"] for m in modules}
    with open(os.path.join(outdir, f"{args.device}-vendor.mk"), "w", encoding="utf-8") as fh:
        fh.write(render_mk(args.device, packages, copy_files, args.source))

    def write(name, items):
        with open(os.path.join(reportdir, name), "w", encoding="utf-8") as fh:
            fh.write("\n".join(sorted(set(items))) + ("\n" if items else ""))

    write("missing-required.txt", missing)
    write("missing-optional.txt", missing_optional)
    write("skipped-generated.txt", skipped_generated)
    write("symlinks.txt", symlink_notes + symlinked)

    skipped_generated = sorted(set(skipped_generated))
    total_bytes = sum(os.path.getsize(p) for p in copied.values())
    summary = [
        f"## {args.device} vendor extraction",
        "",
        f"- Source image: `{args.source}`",
        f"- Entries in proprietary-files.txt: {len(entries)}",
        f"- Blobs copied: {len(copied)} ({total_bytes / (1024 * 1024):.1f} MiB)",
        f"- Soong modules: {len(modules)}",
        f"- PRODUCT_COPY_FILES entries: {len(copy_files)}",
        f"- Required blobs missing: {len(missing)}",
        f"- Optional blobs missing: {len(missing_optional)}",
        f"- Generated files skipped: {len(skipped_generated)}",
        f"- Symlink entries: {len(set(symlink_notes + symlinked))}",
        "",
    ]
    if skipped_generated:
        summary += ["### Skipped build-generated files", ""] + [
            f"- `{m}`" for m in skipped_generated
        ] + [""]
    if missing:
        summary += ["### Missing required blobs", ""] + [f"- `{m}`" for m in sorted(missing)] + [""]
    if missing_optional:
        summary += ["### Missing optional blobs", ""] + [f"- `{m}`" for m in sorted(missing_optional)] + [""]
    with open(os.path.join(reportdir, "summary.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(summary).rstrip() + "\n")

    log(f"blobs: {len(copied)}, modules: {len(modules)}, copy-files: {len(copy_files)}")
    log(f"missing required: {len(missing)}, missing optional: {len(missing_optional)}, "
        f"skipped generated: {len(skipped_generated)}")
    log(f"skipped generated files: {', '.join(skipped_generated) if skipped_generated else 'none'}")
    # The full lists are in the report files; keep the log readable.
    for label, items in (("required", missing), ("optional", missing_optional)):
        for item in sorted(items)[:20]:
            log(f"  missing ({label}): {item}")
        if len(items) > 20:
            log(f"  ... {len(items) - 20} more missing ({label}), see "
                f"{os.path.join(args.reportdir, 'missing-' + label + '.txt')}")
    for item in skipped_generated[:20]:
        log(f"  skipped generated: {item}")
    if len(skipped_generated) > 20:
        log(f"  ... {len(skipped_generated) - 20} more skipped generated, see "
            f"{os.path.join(args.reportdir, 'skipped-generated.txt')}")

    if missing and args.fail_on_missing:
        print("error: required blobs are missing from the image", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
