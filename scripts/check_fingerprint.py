#!/usr/bin/env python3
"""Read build fingerprints out of extracted partition trees and compare them.

Looks for ``build.prop`` files under each partition directory and pulls the
fingerprint, device and model properties. Nothing is inferred from a missing
value: a property that is not present is reported as absent.

Exit status is 1 when a required check fails, 0 otherwise, so the workflow can
refuse to publish a tree that belongs to another device.
"""

import argparse
import json
import os
import re
import sys

FINGERPRINT_KEYS = re.compile(r"^ro\.(vendor\.|odm\.|product\.|system_ext\.|system\.)?build\.fingerprint$")
DEVICE_KEYS = re.compile(r"^ro\.product\.(vendor\.|odm\.|product\.|system_ext\.)?device$")
MODEL_KEYS = re.compile(r"^ro\.product\.(vendor\.|odm\.|product\.|system_ext\.)?model$")
NAME_KEYS = re.compile(r"^ro\.product\.(vendor\.|odm\.|product\.|system_ext\.)?name$")
BUILD_ID = re.compile(r"^ro\.build\.id$")


def log(msg):
    print(msg, flush=True)


def read_props(path):
    props = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                props[key.strip()] = value.strip()
    except OSError as exc:
        log(f"  cannot read {path}: {exc}")
    return props


def find_build_props(root):
    found = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("lost+found",)]
        for name in files:
            if name in ("build.prop", "vendor_build.prop", "odm_build.prop"):
                found.append(os.path.join(base, name))
        if len(found) > 40:
            break
    return sorted(found)


def collect(root, label):
    info = {"partition": label, "dir": root, "props_file": "", "fingerprints": {},
            "device": {}, "model": {}, "name": {}, "build_id": {}}
    for path in find_build_props(root):
        props = read_props(path)
        for key, value in props.items():
            if FINGERPRINT_KEYS.match(key):
                info["fingerprints"][key] = value
            elif DEVICE_KEYS.match(key):
                info["device"][key] = value
            elif MODEL_KEYS.match(key):
                info["model"][key] = value
            elif NAME_KEYS.match(key):
                info["name"][key] = value
            elif BUILD_ID.match(key):
                info["build_id"][key] = value
        if info["fingerprints"] and not info["props_file"]:
            info["props_file"] = path
    return info


def evaluate(info, expect_model, expect_device):
    """Return (ok, reasons) for one partition's facts."""
    reasons = []
    prints = list(info["fingerprints"].values())
    if not prints:
        reasons.append("no fingerprint property found")
        return False, reasons
    for value in prints:
        upper = value.upper()
        if expect_model and expect_model.upper() not in upper:
            reasons.append(f"fingerprint lacks {expect_model}: {value}")
        if expect_device and expect_device.upper() not in upper:
            reasons.append(f"fingerprint lacks {expect_device}: {value}")
    return not reasons, reasons


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--part", dest="parts", action="append", required=True,
                    metavar="NAME=DIR", help="partition name and its extracted directory")
    ap.add_argument("--expect-model", default="RMX3830")
    ap.add_argument("--expect-device", default="RE58BC")
    ap.add_argument("--compare-part", dest="compare", default="",
                    metavar="NAME=DIR", help="earlier firmware partition to compare against")
    ap.add_argument("--json", dest="json_out", default="")
    ap.add_argument("--require", action="store_true",
                    help="exit non-zero when a found fingerprint does not match")
    ap.add_argument("--require-all", action="store_true",
                    help="also fail when a listed partition has no fingerprint at all")
    args = ap.parse_args()

    def split(spec):
        if "=" not in spec:
            sys.exit(f"error: expected NAME=DIR, got {spec!r}")
        name, path = spec.split("=", 1)
        if not os.path.isdir(path):
            sys.exit(f"error: no directory at {path}")
        return name, path

    results = []
    failures = []
    for spec in args.parts:
        name, path = split(spec)
        log(f"{name}: reading build properties from {path}")
        info = collect(path, name)
        ok, reasons = evaluate(info, args.expect_model, args.expect_device)
        info["ok"] = ok
        info["reasons"] = reasons
        results.append(info)
        if info["fingerprints"]:
            for key, value in sorted(info["fingerprints"].items()):
                log(f"  {key} = {value}")
            for key, value in sorted({**info["device"], **info["model"]}.items()):
                log(f"  {key} = {value}")
            if not ok:
                failures.append((name, reasons))
        else:
            log("  no build.prop with a fingerprint in this partition")
            if args.require_all:
                failures.append((name, reasons))

    if not any(info["fingerprints"] for info in results):
        failures.append(("all", ["no fingerprint property found in any partition"]))

    comparison = {}
    if args.compare:
        name, path = split(args.compare)
        log(f"comparing against earlier firmware: {name} at {path}")
        earlier = collect(path, name)
        earlier_fp = earlier["fingerprints"]
        current = {}
        for info in results:
            if info["partition"].rstrip("_ab").rstrip("_") == name.rstrip("_ab").rstrip("_"):
                current = info["fingerprints"]
        comparison = {"earlier": earlier_fp, "current": current,
                      "same": bool(earlier_fp) and earlier_fp == current}
        for key in sorted(set(earlier_fp) | set(current)):
            a, b = earlier_fp.get(key, "(absent)"), current.get(key, "(absent)")
            verdict = "same" if a == b else "DIFFERENT"
            log(f"  {key}: {verdict}")
            if a != b:
                log(f"    earlier: {a}")
                log(f"    current: {b}")
        if not earlier_fp:
            log("  the earlier image had no readable fingerprint to compare")

    if args.json_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump({"partitions": results, "comparison": comparison,
                       "expect_model": args.expect_model,
                       "expect_device": args.expect_device}, fh, indent=2)

    if failures:
        for name, reasons in failures:
            for reason in reasons:
                log(f"FAIL {name}: {reason}")
        if args.require:
            return 1
        log("continuing despite the fingerprint check failing")
    else:
        log("fingerprint check passed for every partition")
    return 0


if __name__ == "__main__":
    sys.exit(main())
