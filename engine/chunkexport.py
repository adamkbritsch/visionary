"""Export a movie's finished Topaz chunks early, to make room (user, 2026-12-13: "when a movie seems
like it'll run out of space, export enough of its segments through the pipeline to free up that
space").

WHY: a movie's render (nativerender) reads every one of its Topaz chunks. The analysis measures
them all, then ONE encode reads them all, so all of the movie's ProRes (~9.5 GB a chunk at 4K)
sits on the scratch until the DV step is done with the last chunk. Wedding Crashers' 75 chunks
came to ~750 GB and would have left ~35 GB: too little for the DV step even to start, and with a
movie running alone nothing else in the pipeline could free any.

AN EXPORT pushes one finished chunk through everything the render does to it, in the render's
own words, then frees its ProRes:
  1. measure  dvnative.analyze_chunks on that chunk alone: exactly the unit the render's analysis
              makes for it (sidecar + L4), through the render's LUT, front end, master, peak
              estimator and analyzer. Skipped for an SDR render, which measures nothing
  2. encode   nativerender.build_encode_command on that chunk alone: the render's own
              VideoToolbox encode at the render's bitrate, to an Annex B piece whose coded frames
              must be exactly the chunk's
  3. record   chunkstore's record, written last: the chunk's frames, its size and mtime (the
              render's input fingerprint is unchanged), its probe, and what 1 and 2 were made with
  4. delete   only then the chunk's ProRes: ~9.5 GB becomes ~0.8 GB
A movie with any chunk exported renders in STORE MODE (nativerender): the DV step exports every
remaining chunk in turn (each frees its own room), then makes the render from the store, merging
the measurements into the RPU and joining the pieces into the encode. Every piece starts on a
keyframe at a scene cut, because Topaz cut every chunk at one. Only specs with no peak gate can be
exported (cap 0: every Topaz chunk route; their remux re-encodes under the cap anyway), so the
render never needs a re-encode that the deleted ProRes would have fed.

WHEN (the orchestrator, at each Topaz segment boundary of a movie): make_room projects the space
left once Topaz has written the movie's remaining chunks (at the movie's own measured bytes per
frame), against the room the DV step needs to export one chunk above the render's floor. It exports
finished chunks, oldest first, until that projection fits. The DV step itself goes to store mode
when the normal render will not fit (nativerender). Each export asks for its own room first: a low
disk pauses it and never fails it.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import time
from dataclasses import asdict

import chunkstore
import dvcap
import dvnative
import logbook
import nativelane
import nativerender
import topaz

GiB = 1024 ** 3
MARGIN_BYTES = 10 * GiB          # slack over the DV step's room, on top of the render's floor
REMAINING_MARGIN = 1.05          # the unwritten chunks' bytes, over the movie's own bytes per frame
ROUTES = ("movie_sdr_topaz", "hdr_topaz")   # Topaz chunk routes with a cap-0 render


def allowed(p, route) -> bool:
    """May item `p`'s chunks be exported early on `route`? Movies on a Topaz chunk route only:
    a movie runs alone (orchestrator._movie_must_wait), so its own chunks are the only room there
    is; a TV episode's room comes back as the finisher passes."""
    return bool(getattr(p, "movie", False)) and route in ROUTES


def eligible_spec(spec) -> str | None:
    """None when a render on `spec` may use exported chunks, else why not (it would need the
    deleted ProRes again: a peak re-encode, or the source's own coded video)."""
    if spec.keep_video:
        return "it ships the source's own coded video"
    if int(spec.cap_mbps or 0):
        return "it has a peak gate (a re-encode would need the chunks)"
    return None


def chunk_spec(base, path: str, frames: int):
    """The one-chunk RenderSpec: `base` (the movie's spec, whatever its inputs) with only the chunk
    at `path` as its input. encode_vf and analysis_vf read only lut and pre_vf, so its picture
    chain is exactly the movie's."""
    return dataclasses.replace(base, inputs=((0, path), (int(frames), None)), bounds=None, cuts=None)


def measure_print(spec) -> dict | None:
    """What a chunk's measurement depends on, beyond the chunk itself (None: an SDR render
    measures nothing). The render reuses an exported measurement only while this is unchanged."""
    if spec.sdr:
        return None
    return {"analysis_vf": spec.analysis_vf(),
            "lut_sha256": nativelane.sha256_cached(spec.lut) if spec.lut else None,
            "analyzer_sha256": nativelane.sha256_cached(nativelane.analyzer_path()),
            "master": dict(asdict(spec.master), trim_targets=list(spec.master.trim_targets)),
            "with_l4": bool(spec.with_l4), "peak_estimator": spec.peak_estimator}


def encode_print(spec) -> dict:
    """What a chunk's piece depends on, beyond the chunk itself."""
    return {"encode_vf": spec.encode_vf(),
            "lut_sha256": nativelane.sha256_cached(spec.lut) if spec.lut else None,
            "kbps": int(spec.kbps), "fps": str(dvcap.snap_fps(spec.fps) or spec.fps),
            "sdr": bool(spec.sdr)}


def same_print(a, b) -> bool:
    """Two prints are the same work (fps compared snapped, as nativerender's books are)."""
    snap = dvcap.snap_fps_fields
    return snap(a) == snap(b)


def chunk_plan(ends) -> list:
    """PURE. [(name, first_frame, frames), ...] from Topaz's planned segment END frames
    (topaz_segbounds), named as Topaz names its chunks."""
    out, a = [], 0
    for i, b in enumerate(ends or ()):
        b = int(b)
        out.append((topaz.segment_name(i), a, b - a))
        a = b
    return out


def piece_bytes(spec, frames: int) -> int:
    """A piece's planned size: the render's own guess for an encode of `frames`."""
    return nativerender.encode_bytes_estimate(spec.kbps, frames, spec.fps)


def export_need(spec, frames: int) -> int:
    """Bytes one export of `frames` writes at once: the measurement's intermediate (nativelane's
    bytes per frame; none for SDR) and the piece."""
    measure = 0 if spec.sdr else int(frames) * nativelane.INTERMEDIATE_BYTES_PER_FRAME
    return measure + piece_bytes(spec, frames)


def store_need(spec, plan) -> int:
    """The room the DV step needs to export the movie's largest chunk above the render's floor
    (nativelane.floor_gb), plus MARGIN_BYTES."""
    biggest = max((n for _name, _a, n in plan), default=0)
    return export_need(spec, biggest) + nativelane.floor_gb() * GiB + MARGIN_BYTES


@dataclasses.dataclass
class Status:
    exportable: list            # [(name, first, frames)] finished, on disk, not exported: oldest first
    exported: list              # names exported whole
    remaining_frames: int       # frames Topaz has still to write
    bytes_per_frame: float      # of the finished chunks on disk (0.0 when there are none)

    @property
    def remaining_bytes(self) -> int:
        return int(self.remaining_frames * self.bytes_per_frame * REMAINING_MARGIN)


def status(segdir: str, plan) -> Status:
    """Where each of the plan's chunks is. A chunk counts as finished only with exactly its planned
    frames: Topaz's own test, so the chunk it is writing (or will write next) never does."""
    exportable, exported, remaining, size, frames = [], [], 0, 0, 0
    for name, a, n in plan:
        path = os.path.join(segdir, name)
        if os.path.exists(path) and topaz.chunk_valid(path, n):
            exportable.append((name, a, n))
            try:
                size += os.path.getsize(path)
                frames += n
            except OSError:
                pass
        elif chunkstore.record(segdir, name) is not None:
            exported.append(name)
        else:
            remaining += n
    return Status(exportable, exported, remaining, (size / frames) if frames else 0.0)


def shortfall(free_bytes: int, remaining_bytes: int, need_bytes: int) -> int:
    """PURE. Bytes to free now so that `need_bytes` still fits once `remaining_bytes` are written."""
    return max(0, int(need_bytes) - (int(free_bytes) - int(remaining_bytes)))


def _free(path: str) -> int:
    return shutil.disk_usage(path).free


def room_reason(segdir: str, spec, name: str, frames: int, usage_fn=None) -> str | None:
    """None when exporting chunk `name` fits above the render's floor, else nativerender's
    "paused: low disk ..." reason."""
    du = (usage_fn or shutil.disk_usage)(segdir)
    return nativerender.disk_reason(du.free, du.total, export_need(spec, frames),
                                    f"exporting {name}")


def _rm(*paths) -> None:
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


def _write_json(path: str, data) -> None:
    with open(path + ".part", "w") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".part", path)


def _measure(spec, segdir: str, name: str, path: str, frames: int, abort, should_pause,
             measured=None) -> None:
    """Step 1: the chunk's analysis unit, into the store under its stem. `measured` (bin, sidecar,
    l4) are the render's own files for this unit when it already has them: copied, not measured
    again."""
    dst = chunkstore.measure_paths(segdir, name)
    if measured is not None:
        for src, d in zip(measured, dst):
            if os.path.exists(src):
                shutil.copyfile(src, d + ".part")
                os.replace(d + ".part", d)
        return
    work = os.path.join(chunkstore.store_dir(segdir), chunkstore.stem(name) + ".measuring")
    shutil.rmtree(work, ignore_errors=True)
    dvnative.analyze_chunks([[0, path], [int(frames), None]], work, cube=spec.lut,
                            pre_vf=spec.pre_vf, master=spec.master,
                            analyzer=nativelane.analyzer_path(),
                            peak_estimator=spec.peak_estimator, with_l4=spec.with_l4,
                            abort=abort, should_pause=should_pause, streams=1)
    out_bin = os.path.join(work, "chunk_0000.bin")
    made = (out_bin, dvnative.sidecar_path(out_bin), os.path.join(work, "chunk_0000.l4.json"))
    for src, d in zip(made, dst):
        if os.path.exists(src):
            os.replace(src, d)
    shutil.rmtree(work, ignore_errors=True)


def _encode(spec, segdir: str, name: str, frames: int, abort, should_pause) -> int:
    """Step 2: the render's encode of the chunk alone -> the piece's size. Its coded frames must
    be exactly the chunk's."""
    piece = chunkstore.piece_path(segdir, name)
    part = piece + ".part"
    _rm(part)
    cmd = nativerender.build_encode_command(nativerender.FFMPEG, spec, part, int(spec.kbps))
    nativerender._run(cmd, nativerender.encode_timeout(frames), abort, should_pause,
                      f"the export encode of {name}")
    got = dvcap.count_hevc_frames(part, nativerender.FFPROBE)
    if got != int(frames):
        _rm(part)
        raise RuntimeError(f"the export encode of {name} has {got} frames, the chunk {frames}")
    os.replace(part, piece)
    return os.path.getsize(piece)


def export(segdir: str, base, name: str, first: int, frames: int, *, abort=None,
           should_pause=None, measured=None, usage_fn=None) -> dict:
    """Export chunk `name` (module docstring) -> its record. Raises dvnative.Paused (no room above
    the floor; should_pause), dvnative.Aborted, or RuntimeError/OSError (a check failed). Nothing
    is deleted unless every step passed, and the record is on disk before the ProRes goes."""
    path = os.path.join(segdir, name)
    done = chunkstore.record(segdir, name)
    if done is not None:                # exported already (killed between its record and the
        _rm(path)                       # delete): finish the job
        return done
    st = os.stat(path)
    spec = chunk_spec(base, path, frames)
    if not topaz.chunk_valid(path, frames):
        raise RuntimeError(f"{name} does not have its {frames} frames")
    os.makedirs(chunkstore.store_dir(segdir), exist_ok=True)
    why = room_reason(segdir, spec, name, frames, usage_fn)
    if why:
        raise dvnative.Paused(why)
    t0 = time.time()
    mp = measure_print(spec)
    if mp is not None:
        _measure(spec, segdir, name, path, frames, abort, should_pause, measured)
    size = _encode(spec, segdir, name, frames, abort, should_pause)
    rec = {"version": chunkstore.VERSION, "file": name, "start": int(first),
           "frames": int(frames), "size": st.st_size, "mtime_ns": st.st_mtime_ns,
           "probe": nativelane.probe_stream(path, extra=("sample_aspect_ratio", "codec_name")),
           "measure": mp, "encode": encode_print(spec), "piece_size": size,
           "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    _write_json(chunkstore.record_path(segdir, name), rec)
    if chunkstore.record(segdir, name) is None:     # the record must read back whole
        raise RuntimeError(f"the export record of {name} did not read back whole")
    _rm(path)
    logbook.event(f"chunk export {os.path.basename(segdir)}/{name}: {frames} frames, "
                  f"{st.st_size / GiB:.1f} GiB of ProRes -> a {size / GiB:.2f} GiB piece "
                  f"({'measured, ' if mp is not None else ''}{time.time() - t0:.0f} s)")
    return rec


def make_room(p, base, ends, *, abort=None, should_pause=None, on_export=None,
              usage_fn=None) -> int:
    """At a Topaz segment boundary of movie `p`: export finished chunks, oldest first, while the
    space left once Topaz writes the rest falls short of the DV step's room for one export
    (store_need) -> how many it exported. on_export(name, done, of) before each one. Raises
    dvnative.Paused (a low disk refused the next export, or should_pause) and dvnative.Aborted."""
    plan = chunk_plan(ends)
    need = store_need(base, plan)
    usage = usage_fn or shutil.disk_usage
    n = 0
    while True:
        if abort is not None and abort.is_set():
            raise dvnative.Aborted("aborted (run stopped)")
        st = status(p.segdir, plan)
        short = shortfall(usage(p.segdir).free, st.remaining_bytes, need)
        if short <= 0 or not st.exportable:
            return n
        name, a, frames = st.exportable[0]
        if on_export:
            per = max(1.0, (st.exportable[0][2] * st.bytes_per_frame)
                      - piece_bytes(base, frames))
            on_export(name, n + 1, n + max(1, -(-short // int(per))))
        export(p.segdir, base, name, a, frames, abort=abort, should_pause=should_pause,
               usage_fn=usage_fn)
        n += 1
