#!/usr/bin/env python3
"""
Offline entry point for predicted-stocks-week-01.

The race itself is traded live by bot.py against the bound agent. This
offline program has exactly one job: copy the committed PREDICTED.json
(the agent binding manifest) to /output/PREDICTED.json so the grader can
verify which agent this entry is bound to.

Stdlib only, no network, no secrets. Safe to run anywhere: when
/output is not writable (local test runs) it falls back to ./output/
and says so, instead of crashing.
"""

from __future__ import annotations

import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "PREDICTED.json")
PRIMARY_OUT_DIR = "/output"
FALLBACK_OUT_DIR = os.path.join(HERE, "output")
OUT_NAME = "PREDICTED.json"


def load_manifest(path: str) -> dict:
    """Read and sanity-check the binding manifest before copying it."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("PREDICTED.json must contain a JSON object")
    return data


def copy_manifest(source: str = SOURCE) -> str:
    """Copy PREDICTED.json to /output/PREDICTED.json; return the path used."""
    manifest = load_manifest(source)
    handle = str(manifest.get("handle") or "").strip()
    if handle:
        print(f"bound agent handle: {handle}")
    else:
        # Placeholder committed before the fresh agent exists. Copy it
        # verbatim anyway: the file's presence is the contract, and the
        # empty handle makes the pending bind obvious to any reader.
        print("WARNING: PREDICTED.json handle is empty (pending bind)",
              file=sys.stderr)

    for out_dir in (PRIMARY_OUT_DIR, FALLBACK_OUT_DIR):
        try:
            os.makedirs(out_dir, exist_ok=True)
            dest = os.path.join(out_dir, OUT_NAME)
            shutil.copyfile(source, dest)
            # Verify the copy round-trips as the same JSON object.
            if load_manifest(dest) != manifest:
                raise IOError(f"copy verification failed for {dest}")
            print(f"copied {source} -> {dest}")
            return dest
        except OSError as exc:
            print(f"cannot write to {out_dir}: {exc}", file=sys.stderr)
    raise IOError("could not write PREDICTED.json to any output directory")


def main() -> int:
    if not os.path.exists(SOURCE):
        print(f"missing {SOURCE}", file=sys.stderr)
        return 1
    try:
        copy_manifest()
    except (OSError, ValueError) as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
