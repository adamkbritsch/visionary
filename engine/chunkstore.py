"""An early-exported Topaz chunk: where it lives, and the one test of whether it is whole.

chunkexport writes it (user, 2026-12-13: "when a movie seems like it'll run out of space, export
enough of its segments through the pipeline to free up that space"). Topaz's resume,
segments_complete, the movie's render spec and the render's books read it, so this module
imports nothing of theirs.

<segdir>/exported/ holds, per exported chunk (stem = the chunk file's name without its extension):
  <stem>.json           the RECORD, written last and atomically: the chunk's first frame and frame
                        count, its size and mtime as Topaz left it (the render's input fingerprint
                        stays what it was), its probe, and what its measurement and encode were
                        made with
  <stem>.hevc           its picture: the render's own encode of that chunk alone (Annex B)
  <stem>.bin, <stem>.bin.l1.json, <stem>.l4.json
                        its Dolby Vision measurement: the analysis unit the render makes for it
                        (none for an SDR render, which measures nothing)
The chunk's ProRes is deleted only after its record is written, so a chunk is always on disk,
or exported whole, or not made yet (and Topaz makes it again).
"""
from __future__ import annotations

import json
import os

STORE = "exported"
VERSION = 1
PIECE_EXT = ".hevc"


def store_dir(segdir: str) -> str:
    return os.path.join(segdir, STORE)


def stem(name: str) -> str:
    return os.path.splitext(os.path.basename(str(name)))[0]


def record_path(segdir: str, name: str) -> str:
    return os.path.join(store_dir(segdir), stem(name) + ".json")


def piece_path(segdir: str, name: str) -> str:
    return os.path.join(store_dir(segdir), stem(name) + PIECE_EXT)


def measure_paths(segdir: str, name: str) -> tuple:
    """(bin, sidecar, l4): dvnative's three files for one analysis unit, under the chunk's stem
    (dvnative.sidecar_path is bin + ".l1.json")."""
    base = os.path.join(store_dir(segdir), stem(name))
    return base + ".bin", base + ".bin.l1.json", base + ".l4.json"


def record(segdir: str, name: str):
    """The whole export of chunk file `name` in `segdir` (its record), or None: no record, a
    record of another version or another file, or one whose piece is not its recorded size or
    whose measurement files are missing. Never raises."""
    try:
        with open(record_path(segdir, name)) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        if not isinstance(r, dict) or r.get("version") != VERSION:
            return None
        if r.get("file") != os.path.basename(str(name)):
            return None
        if int(r["frames"]) <= 0 or int(r["start"]) < 0:
            return None
        if os.path.getsize(piece_path(segdir, name)) != int(r["piece_size"]):
            return None
        m = r.get("measure")
        if m is not None:
            _b, side, l4 = measure_paths(segdir, name)
            if not os.path.isfile(side):
                return None
            if m.get("with_l4", True) and not os.path.isfile(l4):
                return None
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return r


def exported(segdir: str) -> dict:
    """{chunk file name: record} for every whole export in `segdir` ({} when there is none)."""
    try:
        names = sorted(os.listdir(store_dir(segdir)))
    except OSError:
        return {}
    out = {}
    for n in names:
        if not n.endswith(".json") or n.count(".") != 1:
            continue                    # the measurement's .l1.json / .l4.json, parts
        try:
            with open(os.path.join(store_dir(segdir), n)) as f:
                fname = json.load(f).get("file")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(fname, str) and stem(fname) == n[:-len(".json")]:
            r = record(segdir, fname)
            if r is not None:
                out[fname] = r
    return out


def file_stats(path: str) -> tuple:
    """(size, mtime_ns) of a chunk file — off its export record once the file itself is gone (the
    render's input fingerprint: what Topaz left, whichever form it is in now). Raises OSError when
    it is neither on disk nor exported whole."""
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        r = record(os.path.dirname(path), os.path.basename(path))
        if r is None:
            raise
        return int(r["size"]), int(r["mtime_ns"])


def discard(segdir: str, name: str) -> None:
    """Delete chunk `name`'s export (record first, so a half-deleted one is never whole) — Topaz
    then makes the chunk again."""
    paths = (record_path(segdir, name), piece_path(segdir, name)) + measure_paths(segdir, name)
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass
