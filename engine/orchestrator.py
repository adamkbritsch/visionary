"""Overnight orchestrator — round-robins the active shows, item by item:

    download -> extend -> topaz -> dv -> remux -> upload -> cleanup

Design guarantees (per the user's spec):
  * ONE download, REUSED. The source is fetched once to scratch; Topaz AND the
    remux both read from it — never re-downloaded.
  * Every stage is RESUMABLE. A stage's output is validated, so an interrupted
    stage picks up where it left off rather than the whole pipeline restarting.
    Topaz and the remux are SEGMENTED, so a kill loses at most one segment.
  * Topaz -> DV is WIRED: the ProRes chunks are the Dolby Vision step's input.
  * Per-show Topaz PROFILE: the Topaz stage looks up the show's chosen preset via
    settings.show_topaz_params(series, res) — the preset is picked once, as a step
    when the series is selected (see stages.py).
  * CLEANUP on success. After a verified upload+replace, ALL local working files
    for the item are deleted, so the process runs indefinitely.
  * APPLIANCE mode: Activate once and the arm state persists across launches. There
    is no stop-time — a run ends only on a manual stop. It runs whenever the power
    is adequate (>= min_adapter_watts); no fixed start window.

The heavy stage runners call the real implementations (transfer/topaz/nativelane/
nativerender/remux); the pure planning logic (paths, stage-done detection, gating) is unit-tested.
"""
from __future__ import annotations
import json
import os
import re
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, asdict, field

import logbook
import movies
import power
import scratch
import series
import settings
import stagebar
import eta as eta_math
import eta_model
import transfer
import yield_lease
import youtube

FFPROBE = "/opt/homebrew/bin/ffprobe"
STAGES = ["download", "extend", "topaz", "dv", "remux", "upload", "cleanup"]
# OVERLAP SPLIT: the run thread owns the stages that need the GPU; the
# FINISHER thread owns the headless tail (CPU/network only), so item N's ~75-min x265 remux
# runs WHILE item N+1 downloads/upscales — the peak-cap re-encode costs ~zero wall-clock.
# "extend" (AI border extension, 4:3 -> 16:9) is a no-op for every item except a TV episode
# whose show OPTED IN and whose source actually probes 4:3 — see borders.extend_gate.
RUN_STAGES = ["download", "extend", "topaz", "dv"]
FINISH_STAGES = ["remux", "upload", "cleanup"]
# A helper-shared remux's segment layout (stages.SegmentLayout.fields), carried into BOTH remux
# lanes' state for the app's two-ended segment bar and the helper's status line.
HELPER_LANE_KEYS = ("segs_done", "helper_segs", "mac_seg", "helper_seg", "helper_fps")
# THE DV SLOT is never run under its own name. An eligible TV episode fills it with the run-only
# stage 'dvnative' (the chunk lane, _native_slot), with no doorstep gate; every other item with
# 'dvrender' (the native render, _dvrender_route), which writes p.dv_render and keeps the
# doorstep's pacing. stage_done("dv") reports either done (nativelane.ready / the render).
NATIVE_PAUSE_POLL_SECONDS = 5   # the analysis polls should_pause every 0.5 s; the reasons behind it
                                # (gate release, sends, cadence) are re-asked at most this often
NATIVE_PROGRESS_TICK_SECONDS = 5   # the analysis reports only at chunk boundaries (minutes apart); the
                                   # card's pct/ETA/stopwatch are re-published this often in between
NATIVE_ENCODED = "encoded"      # the native marker's state once the item's master PASSED the peak gate:
                                # stages._remux deletes the Topaz chunks and stamps the marker (with the
                                # master's path, size and mtime), which keeps proving the Topaz and DV work
                                # done until cleanup rmtree's the segdir (_native_encoded). Written by
                                # stages (NATIVE_ENCODED, imported) — the lane never writes this state.
PLEX_COLLECTION_SYNC_DELAY = 90   # let Plex's scan create the item before tagging it
YIELD_LIVELOCK_LIMIT = 3      # yields in a row with nothing else running -> the reason can't be met
LEASE_POLL_SECONDS = 10       # while a sibling holds the machine, how often the run thread re-checks.
                              # It used to re-select the held item ~45x a MINUTE, starting a stage that
                              # yielded at its first boundary every time (2026-09-24: 662 of them)
FINISHER_LANES = 2           # DEFAULT max concurrent remuxes ('finisher_lanes' setting — read via
                             # _finisher_lanes()). The 2nd lane runs whenever >=2 topaz-done items need
                             # finishing at once (an item queued behind a busy lane 1 — a re-picked movie
                             # whose GPU stages were already done, or a chunk-lane item handed off beside a
                             # remux). Normal runs stay 1-at-a-time: the DV gate
                             # keeps the finisher queue empty, so the 2nd lane never fires in steady state.
OVERLAP_MIN_PHYS_GB = 400    # while an item finishes in the background (remux/upload), gate the NEXT
                             # item's start on RAW physical free. Its topaz intermediate was dropped at
                             # hand-off so the finisher item is small (~10 GB), but available_gb still
                             # counts scratch as reclaimable — so gate on physical free to reserve room
                             # for the NEXT item's own intermediate. Room for one movie ProRes + margin.
                             # EXCEPT a NATIVE DV item, which keeps its ~130-190 GiB of chunks until its
                             # remux passes: while one does, the next item's own projected need
                             # replaces this flat figure (U2 — see _native_overlap_hold).
DIM_IDLE_MINUTES_DEFAULT = 15   # fallback for the 'dim_after_minutes' setting (idle this long → backlight 0)
DRAIN_POLL_SECONDS = 30      # how often to re-check while paused for power
LID_SYNC_SECONDS = 10        # how often the power monitor re-checks the lid-closed hold (lidsleep)
UNPLUG_GRACE_SECONDS = 60    # DEFAULT for the 'unplug_grace_seconds' setting (read via
                             # _unplug_grace()): unplugged mid-stage (ANY stage, incl. remux), wait this long for the
                             # adapter to return before pausing. The remux used to get a 30-min
                             # cushion because its x265 pass wasn't resumable — now it's segmented +
                             # on the durable work-list, so a kill loses ≤1 short segment and resumes,
                             # exactly like topaz. So it pauses at the same 60 s cutoff (user-dictated).
YT_REFRESH_SECONDS = 300     # re-scan youtarr's staging this often mid-run → new downloads join the
                             # upscale queue live (the queue keeps growing while the user is away)
MIN_FREE_GB = 400            # DEFAULT for the 'min_free_gb' setting — ALWAYS read via _min_free_gb(),
                             # never this constant, or a change in the UI won't take effect until relaunch.
                             # Floor kept free before starting an item + by the prefetcher. The topaz
                             # ProRes intermediate is now DROPPED at hand-off — right after the DV
                             # render (_drop_topaz_intermediates) — so only ONE item's intermediate is
                             # ever on disk at a time; the previous item, now remuxing, holds ~10 GB.
                             # Sized for that single peak: one feature-length MOVIE ProRes (~245 GB) +
                             # its source/CFR/render (~10 GB) + ~145 GB OS/FS margin ≈ 400. (A TV
                             # episode's intermediate is ~190 GiB — re-measured 2026-08-05 — still under
                             # the movie sizing, with less slack than the old ~140 GB implied
                             # for the current all-TV workload.) Was 600 back when topaz lingered into
                             # the finisher and TWO intermediates could coexist during a tail-overlap.
                             # Keep >= OVERLAP_MIN_PHYS_GB (the finisher-overlap gate reuses this floor).
                             # The CHUNK LANE brings that coexistence back for TV (a chunk-lane finisher
                             # item keeps its chunks through its remux), so while it does the
                             # overlap gate asks for the next item's PROJECTED need instead (U2,
                             # _native_overlap_hold); this floor still governs everything else.
CADENCE_FILE = os.path.expanduser("~/.topaz-pipeline/orch_cadence.json")
                              # the YouTube cadence counter PERSISTS here: it's a fact about
                              # processing HISTORY (episodes since the last video), so a re-arm or
                              # app relaunch must NOT reset it — resetting is what starved YouTube
                              # (every deploy/self-arm zeroed the counter before it reached N).
                              # (Movies/YouTube run start-to-finish now — the 90-min turn system
                              # and its wait counters are gone, user-dictated; old files' extra
                              # keys are simply ignored.)
REFUSED_FILE = os.path.expanduser("~/.topaz-pipeline/refused.json")
                              # skip-key -> reason for items a stage refused PERMANENTLY (msg tagged
                              # "permanent:", e.g. an already-DV source the NAS manifest missed).
                              # Durable on purpose: a manual Start clears _parked but must not
                              # re-attempt what can never succeed. Escape hatch: delete the file
                              # (or the one key) and Start. Queue exclusion normally removes the
                              # item for good once the NAS dv-manifest catches up.
REFUSED_KEEP = 400            # ring cap, mirroring plan.PROBE_CACHE_KEEP
FINISHER_FILE = os.path.expanduser("~/.topaz-pipeline/finisher_queue.json")
                              # DURABLE finisher work-list: every item HANDED OFF to the finisher
                              # (remux/upload/cleanup) is recorded here and removed only when it
                              # terminally completes (uploaded) or parks. The finisher's queue is
                              # otherwise in-memory, so a deactivate/relaunch that hit mid-remux —
                              # before a segment save state existed — used to DROP the item: only the
                              # run thread came back and it grabbed the next topaz item, forgetting the
                              # aborted remux. On re-arm we RECONCILE from this file so the finisher
                              # RESUMES that remux on its own thread, concurrently with the run thread's
                              # topaz ("resume with both") — see _finisher_reconcile.
PREFETCH_NEXT_UP_EPISODES = 2   # how many episodes of an ARMED follow-up show to pre-stage
PREFETCH_HARD_CAP_GB = 100   # DEFAULT for the 'prefetch_cap_gb' setting (read via _prefetch_cap_gb();
                             # 0 = prefetching off). HARD ceiling on the prefetch buffer's total size —
                             # never stage more than this much queued content (the soft limit —
                             # _reclaim_for_pipeline purging the buffer when the pipeline needs disk —
                             # still applies on top of it)
PREFETCH_GATE_MARGIN_GB = 30 # prefetch a source only while free stays this far ABOVE the disk floor (so
                             # prefetched sources never eat into the intermediate reserve). Was a
                             # module-level PREFETCH_GATE_GB = MIN_FREE_GB + 30, which froze the gate at
                             # IMPORT time — now _prefetch_gate_gb() derives it from the live floor.
MAX_EPISODE_FAILS = 5        # DEFAULT for the 'max_episode_fails' setting (read via _max_episode_fails()):
                             # consecutive GENUINE failures of one episode → park it, move on
MOVIE_SIZED_BYTES = 150e9    # a non-movie item whose topaz working set exceeds this is treated as
                             # movie-sized by the finisher's disk gate (feature-length YouTube videos)


# ---- live tunables ---------------------------------------------------------------------------
# Each of these WAS one of the constants above. They're read at USE time (never at import, never
# cached on the instance) so moving a control in the app changes the next decision the run makes
# instead of waiting for a relaunch. settings.tunable() clamps, and falls back to the same
# constant when the key is missing — so an untouched install behaves exactly as before.

def _min_free_gb() -> int:
    return settings.tunable("min_free_gb")


# Everything an item writes BESIDES the Topaz ProRes: the source + its CFR copy, the
# DV render, and the final master. Measured on real 4K items (~60 GB source,
# ~60 GB CFR, ~100 GB render, ~60 GB master); generous on purpose — this is a gate, and
# under-reserving is what fills the disk mid-stage.
ITEM_TAIL_GB = 120


# A park is "for lack of room" when its last failure says so: the DV step's floor ("needs ~N
# GiB and would leave M GiB free, under the F GiB floor": it wants N + F free), a write that hit
# a full disk, or a Topaz failure with the disk all but full (Topaz only says "Conversion
# failed!"). Such an item needs that much free space, and comes back by itself once it is there.
_ROOM_FLOOR_RE = re.compile(r"needs ~(\d+) GiB and would leave \d+ GiB free, under the (\d+) GiB floor")
ROOM_FULL_GB = 10                       # a Topaz failure with less free than this: a full disk


def room_need_gb(msg, stage, projected_gb, phys_free_gb):
    """PURE. GB of free space a parked item needs when its park was for lack of room (msg: its
    last failure; projected_gb: _projected_item_gb, what the whole item needs), else None."""
    text = " ".join(str(msg or "").split())
    m = _ROOM_FLOOR_RE.search(text)
    if m:
        return int(m.group(1)) + int(m.group(2))
    low = text.lower()
    if "no space left on device" in low or "enospc" in low:
        return int(projected_gb)
    if stage == "topaz" and phys_free_gb is not None and phys_free_gb < ROOM_FULL_GB:
        return int(projected_gb)
    return None


def _projected_item_gb(p) -> int:
    """RAW free space this item needs to complete, DERIVED FROM ITS RUNTIME.

    The flat `min_free_gb` floor (400 GB) is EPISODE-SIZED thinking. A 42-min episode's ProRes is ~176 GiB and fits under the
    floor with room to spare; a 2-hour 1080p film needs ~529 GiB and a 4 h 19 m cut
    ~1.1 TiB, so both would clear a 400 GB gate, start, and then ENOSPC mid-encode —
    every segment retry hitting the same full disk until the item parks, with the scratch
    left full for everything behind it.

    Items that SKIP Topaz (already-DV, rpu-only/dv-only fast paths, combine, YouTube's
    render-scales path) write no ProRes, so they only need the tail. Unprobeable duration
    falls back to the flat floor — never gate on a guess."""
    return _item_projection(p)[0]


def _item_projection(p) -> tuple:
    """(gb, measured): _projected_item_gb's answer, and whether it was MEASURED from this
    item's own runtime — a Topaz item (plan 'upscale'/'clean') whose source or CFR is on disk
    and probes a duration. Every other answer is a stand-in rather than this item's size: the
    flat floor for an unprobeable (or not yet downloaded) item, and the flat ITEM_TAIL_GB for
    an item that writes no ProRes (combine, YouTube, the fast paths) — a figure that ignores
    how big that item really is (a 4K fast-path movie's working set is ~318 GB). U2's gate
    (Orchestrator._native_overlap_need_gb) relaxes only on a MEASURED projection."""
    try:
        import plan as _plan
        import topaz as _topaz
        if getattr(p, "combine", False) or getattr(p, "youtube", False):
            return ITEM_TAIL_GB, False
        pl = _plan.plan_for(p.source)
        if pl.get("topaz") not in ("upscale", "clean"):
            return ITEM_TAIL_GB, False              # no ProRes intermediate at all
        on_disk = os.path.exists(p.source_cfr)
        _fps, dur = _topaz.media_timing(p.source_cfr if on_disk else p.source)
        if not dur:
            return _min_free_gb(), False
        return (_topaz.projected_prores_gib(dur) + ITEM_TAIL_GB,
                on_disk or os.path.exists(p.source))
    except Exception:
        return _min_free_gb(), False


def _prefetch_gate_gb() -> int:
    """Free space the prefetcher must leave — the live floor plus a small margin."""
    return _min_free_gb() + PREFETCH_GATE_MARGIN_GB


def _dv_reserve_gb() -> int:
    """GB the DV 7 queue is using or waiting for (dvlane.Lane.reserve_bytes), rounded up. The
    prefetcher leaves it free on top of its own gate: the DV 7 queue outranks cached downloads
    (user, 2026-09-30)."""
    try:
        import dvlane
        return -(-int(dvlane.LANE.reserve_bytes()) // 1024 ** 3)
    except Exception:  # noqa: BLE001 — never let the lane's bookkeeping stop the pipeline
        return 0


def _prefetch_cap_gb() -> int:
    """Prefetch buffer ceiling; 0 = prefetching disabled entirely."""
    return settings.tunable("prefetch_cap_gb")


def _finisher_lanes() -> int:
    return settings.tunable("finisher_lanes")


def _max_episode_fails() -> int:
    return settings.tunable("max_episode_fails")


def _unplug_grace() -> int:
    return settings.tunable("unplug_grace_seconds")


# ---- pure: file/path plan for one episode --------------------------------

@dataclass
class EpisodePaths:
    series: str
    ep: str                 # "S02E10"
    source_basename: str    # "...(Extended Cut).mp4"
    source: str             # local 1080p source (download out; download-complete proof)
    source_cfr: str         # source re-encoded to CONSTANT frame rate (Topaz/DV/remux IN)
    prores: str             # legacy single-file Topaz out name (now only the segdir stem)
    segdir: str             # Topaz output: scene-cut ProRes chunks + manifest (DV IN)
    dv_render: str          # the native render: mute DV video, Matroska under its .mov name (remux IN)
    final: str              # remuxed master .mkv (upload IN)
    nas_dir: str            # NAS FTP dir for this season (YouTube: the Plex-lib video folder)
    nas_source: str         # NAS FTP path of the 1080p source (YouTube: in the STAGING lib)
    nas_final: str          # NAS FTP path of the finished master (YouTube: in the Plex lib)
    youtube: bool = False   # YouTube folder-split: publish master to nas_final (keeps source stem so
                            # the .nfo matches), copy sidecars from sidecar_dir, then purge staging
    movie: bool = False     # a Movie-library item (vs a TV episode). Set at build time so post-upload
                            # bookkeeping is driven by the ITEM, not by whether it's still in the queue —
                            # a movie removed mid-pipeline must NOT be miscounted as a TV episode.
    title: str = ""         # clean display title (movies + YouTube videos) — for the "now processing" header
    sidecar_dir: str = ""   # YouTube: the STAGING video folder — sidecars copy from here, purged after
    combine: bool = False   # COMPANION COMBINE (movies only): best-of merge with a seedbox copy.
                            # The verdict (which file donates video/RPU/audio) lives in the
                            # companions book — the item only carries the fetch coordinates.
    companion_virtual: str = ""   # the companion's relay path (/seedbox/…), fetched at download
    companion_src: str = ""       # where the companion lands locally (scratch)
    companion_size: int = 0       # manifest size — the fetch verify target
    source_wide: str = ""   # extend-stage output: the 4:3 CFR source outpainted to 16:9
                            # ("" = item can never extend: movies/YouTube). When present on
                            # disk, Topaz upscales THIS instead of source_cfr.

    def item_view(self) -> dict:
        """The currently-processing item as an up-next-shaped dict, so the dashboard header shows what's
        ACTUALLY running (a YouTube video as its channel+title, a movie as its title) — never inferred
        from the up-next preview, which can disagree at cadence/turn boundaries."""
        if self.youtube:
            return {"kind": "youtube", "channel": self.series, "name": self.source_basename,
                    "title": transfer.display_name(self.title or self.source_basename)}
        if self.movie:
            return {"kind": "movie", "name": self.source_basename,
                    "title": transfer.display_name(self.title or self.series)}
        return {"kind": "episode", "ep": self.ep, "series": self.series,
                "source_name": transfer.display_name(self.source_basename)}   # display-parsed only

    def working_files(self) -> list:
        """Everything created locally for this episode — deleted on cleanup."""
        files = [self.source, self.source_cfr, self.prores, self.dv_render, self.final]
        if self.companion_src:
            files.append(self.companion_src)
        if self.source_wide:
            files.append(self.source_wide)
        return files


# A source filename advertises the SOURCE's encoding — "1080p", "x264", "8bit", "SDR".
# Once the master exists those terms are factually WRONG: every deliverable is 4K HEVC
# Main10 Dolby Vision. So the master's name retags them. PROVENANCE tokens (BluRay,
# WEB-DL, AMZN, the release group, the episode key) are deliberately left ALONE — they
# still describe where the picture came from, which is still true.
_MASTER_RETAG = (
    (re.compile(r"(?<![A-Za-z0-9])(?:x[\s._-]?264|h[\s._-]?264|avc|xvid|divx|vp9|av1)(?![A-Za-z0-9])",
                re.I), "x265"),
    (re.compile(r"(?<![A-Za-z0-9])(?:1080[pi]|1440p|720[pi]|576[pi]|480[pi])(?![A-Za-z0-9])",
                re.I), "2160p"),
    (re.compile(r"(?<![A-Za-z0-9])8[\s._-]?bits?(?![A-Za-z0-9])", re.I), "10bit"),
    (re.compile(r"(?<![A-Za-z0-9])sdr(?![A-Za-z0-9])", re.I), "HDR"),
)


DV_TAG = " HDR10 DV upscaled"     # Dolby Vision masters (the long-standing convention)
SDR_TAG = " SDR upscaled"         # an item PINNED to non-DV SDR output
MASTER_EXT = ".mkv"                # EVERY master is Matroska (remux.MASTER_EXT, 2026-10-18)


def master_tag(key) -> str:
    """The deliverable's name tag for this item. series.is_master_name() keys done-detection on
    exactly these two strings, so an item shipped under the wrong one is read back as an
    un-upscaled SOURCE — see the note on series.MASTER_MARKS. Falls back to DV on any error:
    a mislabelled DV master is cosmetic, a mislabelled SDR one re-enters the queue forever."""
    try:
        import settings
        return SDR_TAG if settings.is_sdr_output(key) else DV_TAG
    except Exception:
        return DV_TAG


def master_stem(source_basename: str, *, sdr: bool = False) -> str:
    """The DELIVERABLE's stem: the source stem with now-inaccurate encoding terms retagged
    to what the master actually is (x264 -> x265, 1080p -> 2160p, 8bit -> 10bit, SDR -> HDR).
    Everything else — including the SxxExx key the queue parses and the `hdr10 dv` mark that
    marks an episode done — is untouched. Applies to episodes and movies; YouTube keeps
    youtarr's exact stem so its copied .nfo/.jpg/.srt sidecars still match."""
    stem = os.path.splitext(source_basename)[0]
    for pat, rep in _MASTER_RETAG:
        if sdr and rep == "HDR":
            continue          # the master really IS SDR — rewriting it to HDR would be a lie
        stem = pat.sub(rep, stem)
    return stem


def episode_paths(series_name, ep, source_basename, *,
                  scratch_dir=None, nas_tv_root=None) -> EpisodePaths:
    scratch_dir = scratch_dir or scratch.default_scratch()
    nas_tv_root = nas_tv_root or transfer.NAS_FTP_TV_ROOT
    stem = os.path.splitext(source_basename)[0]          # "...(Extended Cut)"
    tag = master_tag(series_name)                        # DV or SDR — done-detection keys on it
    mstem = master_stem(source_basename, sdr=(tag == SDR_TAG))
    # The season folder is the one the file ACTUALLY sits in (learned during the episode
    # walk). Season dirs are NOT reliably `S01` — real libraries carry `Season 1` or
    # `Arrested Development Season 2 S02 1080p BluRay x264-BiA`, and synthesizing the path
    # from the episode number 550s on those (live-caught 2026-07-30). The `S{NN}` form
    # stays as the fallback for anything not yet walked.
    season = "S" + ep[1:3]                               # "S02E10" -> "S02"
    nas_dir = (series.episode_nas_dir(series_name, source_basename)
               or f"{nas_tv_root.rstrip('/')}/{series_name}/{season}")
    j = lambda n: os.path.join(scratch_dir, n)
    return EpisodePaths(
        series=series_name, ep=ep, source_basename=source_basename,
        source=j(source_basename),
        # The CFR re-encode of the source (constant frame rate, same rate) — an INTERMEDIATE,
        # not a deliverable, so no "upscaled" tag; Topaz, the DV step and the remux all read this file. Its
        # container is a pre-download DEFAULT — orchestrator.apply_container() rewrites it to
        # .mkv/.mp4 once the downloaded source is probed. The master is ALWAYS .mkv.
        source_cfr=j(stem + "_cfr.mp4"),
        # Every PRODUCED file carries an "upscaled" tag. "HDR10 DV" stays in the deliverable
        # names too — the queue's done-detection (_DV_MARK) and the app's Outputs panel both
        # match on it, so it must remain.
        prores=j(stem + "_prob4_upscaled.mov"),
        segdir=j(stem + "_prob4_upscaled.segments"),   # Topaz chunks + manifest live here
        dv_render=j(stem + DV_TAG + ".mov"),      # local intermediate; tag is cosmetic here
        final=j(mstem + tag + MASTER_EXT),
        nas_dir=nas_dir,
        nas_source=f"{nas_dir}/{source_basename}",
        nas_final=f"{nas_dir}/{mstem}{tag}{MASTER_EXT}",
        source_wide=j(stem + "_wide.mp4"),        # extend-stage output (TV episodes only)
    )


def movie_paths(source_basename, nas_dir, title=None, *, scratch_dir=None,
                combine=False) -> EpisodePaths:
    """Paths for a MOVIE (Movie mode). Same shape as episode_paths but FLAT: a movie's NAS
    dir is wherever it lives under /Media/Movies (a per-movie subfolder OR the root), not a
    series/season tree. series = the movie TITLE so its Topaz preset is set/read per-movie
    (settings.show_preset_key(title), just like a show); ep = the filename stem (the parking
    / fail-count / display id). The generic stages then process it exactly like an episode.

    `combine=True` = COMPANION COMBINE: the item also fetches its confirmed seedbox
    companion (coordinates from the companions book) and the remux merges the two per the
    confirmed verdict. apply_container() is bypassed for combine items (their CFR stays the
    default). Every master — combine or not — is .mkv."""
    scratch_dir = scratch_dir or scratch.default_scratch()
    stem = os.path.splitext(source_basename)[0]
    nas_dir = nas_dir.rstrip("/")
    tag = master_tag(title or os.path.splitext(source_basename)[0])
    mstem = master_stem(source_basename, sdr=(tag == SDR_TAG))
    j = lambda n: os.path.join(scratch_dir, n)
    ext = MASTER_EXT
    comp_virtual, comp_src, comp_size = "", "", 0
    if combine:
        import companion as companion_mod
        cv = companion_mod.confirmed_verdict(source_basename)
        if cv:
            comp = cv["companion"]
            comp_virtual = comp.get("path") or ""
            comp_size = int(comp.get("size") or 0)
            comp_src = j(stem + ".companion" + (os.path.splitext(comp.get("name") or "")[1]
                                                or ".mkv"))
    return EpisodePaths(
        series=(title or stem), ep=stem, source_basename=source_basename,
        source=j(source_basename),
        # container is a pre-download default; apply_container() rewrites it post-probe.
        source_cfr=j(stem + "_cfr.mp4"),
        prores=j(stem + "_prob4_upscaled.mov"),
        segdir=j(stem + "_prob4_upscaled.segments"),
        dv_render=j(stem + DV_TAG + ".mov"),
        final=j(mstem + tag + ext),
        nas_dir=nas_dir,
        nas_source=nas_dir + "/" + source_basename,
        nas_final=nas_dir + "/" + mstem + tag + ext,
        movie=True,
        title=(title or stem),
        combine=combine,
        companion_virtual=comp_virtual,
        companion_src=comp_src,
        companion_size=comp_size,
    )


def youtube_paths(channel, video_path, title=None, *, scratch_dir=None) -> EpisodePaths:
    """Paths for a YOUTUBE video (FOLDER-SPLIT). `video_path` is youtarr's raw mp4 in the STAGING
    library (…/YouTube-raw/<channel>/<video-folder>/<file>). The 4K DV master is PUBLISHED into the
    Plex "YouTube" library at the MIRRORED path (…/YouTube/<channel>/<video-folder>/<same stem>) —
    keeping youtarr's folder + stem so the copied .nfo/.jpg/.srt still match — and the staging folder
    is purged on cleanup, so only finished masters ever land in Plex. `series` = the channel (for its
    Topaz preset), `ep` = the video stem (parking/display id)."""
    from transfer import NAS_FTP_YOUTUBE_STAGING, NAS_FTP_YOUTUBE_ROOT
    scratch_dir = scratch_dir or scratch.default_scratch()
    source_basename = os.path.basename(video_path)
    stem = os.path.splitext(source_basename)[0]
    tag = master_tag(channel)
    src_dir = os.path.dirname(video_path)          # the video's STAGING subfolder
    staging_root = NAS_FTP_YOUTUBE_STAGING.rstrip("/")
    rel = src_dir[len(staging_root):].lstrip("/") if src_dir.startswith(staging_root) else os.path.basename(src_dir)
    plex_dir = NAS_FTP_YOUTUBE_ROOT.rstrip("/") + "/" + rel   # mirror under the Plex library root
    j = lambda n: os.path.join(scratch_dir, n)
    return EpisodePaths(
        series=channel, ep=stem, source_basename=source_basename,
        source=j(source_basename),
        source_cfr=j(stem + "_cfr.mp4"),
        prores=j(stem + "_prob4_upscaled.mov"),
        segdir=j(stem + "_prob4_upscaled.segments"),
        dv_render=j(stem + DV_TAG + ".mov"),
        final=j(stem + tag + MASTER_EXT),            # LOCAL master name — youtarr's stem
                                                     # (no retag: the .nfo/.jpg/.srt must match)
        nas_dir=plex_dir,                           # publish INTO the Plex library
        nas_source=video_path,                      # raw source in STAGING
        nas_final=plex_dir + "/" + stem + MASTER_EXT,   # youtarr's stem, Matroska
        youtube=True,
        title=(title or stem),
        sidecar_dir=src_dir,                        # copy sidecars from here + purge staging on cleanup
    )


class _AnyEvent:
    """Read-only OR over threading.Events — `is_set()` is True if ANY is set. The download +
    CFR stages only poll `.is_set()` on their abort, so this lets a PREFETCH pull honor both the
    run-abort and the Plex-playing abort at once, without touching the foreground download path."""
    def __init__(self, *events):
        self._events = events
    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)


def _buffer_names(source_basename: str) -> set:
    """The prefetch-buffer filenames that belong to ONE item: its source + its CFR (either container).
    EXACT names (not a `startswith` prefix) so one item's stem can never match another item's file —
    the CFR is always `<stem>_cfr.mp4` or `<stem>_cfr.mkv` (remux.cfr_container_ext yields only those)."""
    stem = os.path.splitext(source_basename)[0]
    return {source_basename, stem + "_cfr.mp4", stem + "_cfr.mkv"}


def discard_workfiles(source_basename: str) -> None:
    """Delete every LOCAL working file of an item REMOVED from its queue (e.g. a part-processed
    movie the user withdraws) — without this, a part-processed feature
    orphans 100+ GB on scratch FOREVER (the cleanup stage only runs as a processed item's
    terminal stage, and next_due never serves a removed item again). SKIPS the currently-
    processing item — its own pipeline owns those files. EXACT names only (both container
    variants), never a stem-prefix match."""
    cur = ORCH.state.get("current") or {}
    if source_basename in (cur.get("name"), cur.get("source_name")):
        return                                   # mid-pipeline: its own cleanup stage handles it
    stem = os.path.splitext(source_basename)[0]
    names = _buffer_names(source_basename) | {
        stem + "_prob4_upscaled.mov",
        stem + DV_TAG + ".mov",
        # companion-combine fetch (either container the companion could have carried)
        stem + ".companion.mkv",
        stem + ".companion.mp4",
    } | {                       # BOTH stems AND both tags: the deliverable is retagged
        m + t + e               # (x264 -> x265 ...), a pre-retag leftover must still be
        for m in {stem, master_stem(source_basename),           # swept, and an SDR-pinned
                  master_stem(source_basename, sdr=True)}       # item ships under SDR_TAG
        for t in (DV_TAG, SDR_TAG) for e in (".mp4", ".mkv")
    }
    masters = {n for n in names if n.endswith((".mp4", ".mkv")) and (DV_TAG in n or SDR_TAG in n)}
    # ...and each master name's remux transients: the .part mkvmerge writes before the gates, the
    # tracks file (.tracks.mka; .tracks.mp4 / .dv.mp4 from the pre-Matroska build), and the
    # resumable x265 segments (<master>.remuxsegs/)
    names |= {m + sfx for m in masters
              for sfx in (".part", ".tracks.mka", ".tracks.mp4", ".dv.mp4", ".capped.hevc",
                          ".src.hevc", ".inject.hevc", ".ship.hevc", ".fix.hevc",
                          ".src.hevc.vui", ".ship.hevc.vui", ".splice.hevc")}
    main = scratch.default_scratch()
    for d in (main, scratch.prefetch_dir()):
        for n in names:
            try:
                os.remove(os.path.join(d, n))
            except OSError:
                pass
    for m in masters:
        shutil.rmtree(os.path.join(main, m + ".remuxsegs"), ignore_errors=True)
        shutil.rmtree(os.path.join(main, m + ".splicesegs"), ignore_errors=True)   # splice pieces
    shutil.rmtree(os.path.join(main, stem + "_prob4_upscaled.segments"), ignore_errors=True)
    # A NATIVE render's books (<render>.dvrender/: analysis ranges, encode, RPU) and its finish
    # transients (<render>.part, .dv.hevc) beside the render — a withdrawn item's are as orphaned
    # as its segdir (review-caught 2026-10-15; a 4K YouTube encode is gigabytes).
    try:
        import nativerender
        for m in {stem, master_stem(source_basename)}:
            render = os.path.join(main, m + DV_TAG + ".mov")
            for f in nativerender.transient_paths(render):
                try:
                    os.remove(f)
                except OSError:
                    pass
            shutil.rmtree(render + nativerender.BOOKS_SUFFIX, ignore_errors=True)
    except ImportError:
        pass


# A YouTube working file is named after youtarr's source stem, `<uploader> - <title> [<id>]`,
# plus a working suffix (`_cfr`, `_prob4_upscaled.segments`, `_mezz`), the master tag, or just
# the extension. The id is taken from right there.
_YT_WORKFILE_ID = re.compile(r"\[([0-9A-Za-z_-]{11})\](?:_|\.|%s|%s|$)"
                             % (re.escape(DV_TAG), re.escape(SDR_TAG)))


def _yt_workfile_vid(name: str) -> str:
    """The id-shaped tag of a local working file, or ''. SHAPE ONLY — a movie release tag like
    `[WEBRip-x264]` has the same shape, so this never decides on its own that a file is a
    YouTube video (see sweep_orphaned_youtube_workfiles)."""
    m = _YT_WORKFILE_ID.search(name or "")
    return m.group(1) if m else ""


def _yt_workfile_uploader(name: str) -> str:
    """The `<uploader>` youtarr put before the first ' - ', which is also its staging folder."""
    head = (name or "").split(" - ", 1)
    return head[0] if len(head) == 2 else ""


def _tree_bytes(path: str) -> int:
    if not os.path.isdir(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


_SWEEP_LOCK = threading.Lock()
_SWEEP_NOT_YT = set()          # (uploader, tag) pairs a staging listing proved are NOT YouTube


def sweep_orphaned_youtube_workfiles(vids=None, *, dry_run=False) -> dict:
    """Delete the LOCAL working files (source, CFR, segments, mezzanine, master) of YouTube
    videos that are no longer queued anywhere. Dropping an import batch only edited the
    books: every prefetched source and CFR of a dropped Hot Ones playlist stayed on the
    laptop — 116 GB (user-caught 2026-09-14).

    A file is removed only when BOTH hold:
    1. It is PROVEN to be a YouTube video. The id-shaped tag in its name is not enough on
       its own: a movie release tag such as `[WEBRip-x264]` has the same shape. Proof is
       the tag being one of `vids` (the videos of a batch or channel just dropped), a
       video the YouTube books know (done, durations, publish dates), or a video youtarr
       has on staging in the folder named by the file's `<uploader> - ` prefix.
    2. Nothing still needs it: not the item running now, not finisher-owned, parked or
       deferred, not in the priority book (sends and imports), and not from a channel
       still in the queue — paused ones included — by name prefix or its cached listing.
       A dropped playlist from an uploader that is ALSO a queued channel is therefore
       kept: its videos may still be served by that channel's rotation.

    Never deletes a finished master the pipeline still owns (finisher-owned), and never
    runs two at once. `dry_run` reports without deleting. Returns {"removed": {tag:
    [names]}, "bytes": freed} (+ "skipped" when another sweep was running)."""
    if not _SWEEP_LOCK.acquire(blocking=False):
        return {"removed": {}, "bytes": 0, "skipped": "a sweep is already running"}
    try:
        return _sweep_orphaned_youtube_workfiles(set(vids or ()), dry_run)
    finally:
        _SWEEP_LOCK.release()


def _sweep_orphaned_youtube_workfiles(explicit, dry_run):
    import youtube
    dirs = [scratch.default_scratch(), scratch.prefetch_dir()]
    found = {}                                   # tag -> [(dir, name)]
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            tag = _yt_workfile_vid(n)
            if tag:
                found.setdefault(tag, []).append((d, n))
    if not found:
        return {"removed": {}, "bytes": 0}
    # --- 2. what is still needed ----------------------------------------------------
    keep = set()
    cur = ORCH.state.get("current") or {}
    for n in (cur.get("name"), cur.get("source_name")):
        keep.add(_yt_workfile_vid(os.path.basename(n or "")))
    for c in ORCH.finisher_views():
        keep.add(_yt_workfile_vid(c.get("name") or ""))
    for k in ORCH._selection_skip() | set(ORCH._fail_counts):
        keep.add(_yt_workfile_vid(str(k)))
    keep |= {e.get("vid") for e in youtube._priority()}
    queued_uploaders = set()
    for e in youtube.get_queue():
        folder = e.get("folder_name") or ""
        if not folder:
            continue
        queued_uploaders |= {folder, transfer.display_name(folder), transfer.to_wire(folder)}
        keep |= {v.get("vid") for v in (youtube._VIDEO_CACHE.get(folder) or [])}
    keep.discard("")
    keep.discard(None)
    # --- 1. proof it is YouTube ---------------------------------------------------------
    known = (explicit | youtube.get_done() | set(youtube._durations())
             | set(youtube._published()))
    listings = {}                                # uploader -> ids on staging, listed ONCE per sweep
    removed, freed = {}, 0
    for tag, files in found.items():
        if tag in keep:
            continue
        files = [(d, n) for d, n in files
                 if _yt_workfile_uploader(n) not in queued_uploaders
                 and transfer.display_name(_yt_workfile_uploader(n)) not in queued_uploaders]
        if not files:
            continue
        if tag not in known and not _on_youtube_staging(
                tag, {_yt_workfile_uploader(n) for _d, n in files}, listings):
            continue
        for d, n in files:
            path = os.path.join(d, n)
            size = _tree_bytes(path)
            if not dry_run:
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                except OSError:
                    continue
            removed.setdefault(tag, []).append(n)
            freed += size
    if removed and not dry_run:
        logbook.event(f"swept {sum(len(x) for x in removed.values())} local working file(s) — "
                      f"{freed / 1e9:.1f} GB — of {len(removed)} YouTube video(s) no longer queued")
    out = {"removed": removed, "bytes": freed}
    if dry_run:
        out["dry_run"] = True
    return out


def _on_youtube_staging(tag, uploaders, listings=None) -> bool:
    """Is `tag` a video youtarr has on staging under one of these uploader folders? Each folder
    is listed at most ONCE per sweep (`listings`): a dropped 27-video playlist used to list
    its whole staging folder 27 times over FTP. A listing that FAILS (NAS down, folder absent)
    proves nothing and is not remembered across sweeps; a successful listing without the
    tag is, so a release tag is not re-listed every sweep."""
    import youtube
    listings = {} if listings is None else listings
    for up in sorted(u for u in uploaders if u):
        if (up, tag) in _SWEEP_NOT_YT:
            continue
        if up not in listings:
            try:
                listings[up] = {v.get("vid") for v in (youtube.list_video_files(up) or [])}
            except Exception:
                listings[up] = set()
        ids = listings[up]
        if tag in ids:
            return True
        if ids:
            _SWEEP_NOT_YT.add((up, tag))
    return False

# ---- the scratch reaper ------------------------------------------------------------------------
# User, 2026-10-19: "the cached files are still having a hard time clearing out once they're no
# longer needed". 130 GB was sitting on the scratch: twenty episodes of a show swapped out on
# 2026-10-17 (each downloaded, planned and deferred at the Dolby Vision doorstep — abandon_series
# only sweeps the item in flight and the finisher's), YouTube videos started weeks ago and then
# rotated 40-80 places back, and finished videos the YouTube sweep keeps because their channel is
# still queued. The reaper looks at every item on the scratch and asks what still needs it.
STALE_RECENT_SECONDS = 3600       # a group written to within the hour is left alone (a stage may own it)
STALE_KEEP_AHEAD = {"youtube": 6, "episode": 3, "movie": 2}   # this close to its turn, an item keeps
                                  # even its cheap files; further back they go and come back when due
STALE_SWEEP_SECONDS = 900         # how often the activated pipeline runs it
STALE_FIRST_SWEEP_SECONDS = 120   # ...the first time after activation (the queue caches warm first)
STALE_CONFIRM_SECONDS = 600       # "no longer queued" must hold in two sweeps this far apart before
                                  # anything goes: a passing misread (a NAS blip, a file mid-write)
                                  # never costs work
_STALE_LOCK = threading.Lock()
_ORPHAN_SEEN = {}                 # stem -> when a sweep first judged it no longer queued
_SOURCE_EXTS = tuple(transfer._VIDEO_EXT) + (".webm", ".flv")
_PLAN_ONLY = {"scenes.json", ".DS_Store"}


def workfile_split(name: str):
    """PURE. (stem, part) for a name a stage writes on the scratch, or None. part: "source" (the
    download), "cfr" (its frame-rate copy, or an old mezzanine), "companion" (a combine's second
    download), "segdir" (Topaz's segment folder: a plan or real chunks — see _plan_only) or
    "work" (anything costly to redo: renders and their books, masters and their remux segments,
    the old ProRes, the AI-widened source). A master's stem is the retagged master_stem."""
    for suffix, part in (("_prob4_upscaled.segments", "segdir"), ("_prob4_upscaled.mov", "work"),
                         ("_wide.mp4.segments", "work"), ("_wide.mp4", "work")):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)], part
    m = re.match(r"^(.+)_(?:cfr|mezz)\.[A-Za-z0-9]+$", name)
    if m:
        return m.group(1), "cfr"
    m = re.match(r"^(.+)_mezz\.[A-Za-z0-9]+\.segments$", name)   # the old mezzanine's plan
    if m:
        return m.group(1), "segdir"
    for tag in (DV_TAG, SDR_TAG):
        i = name.find(tag + ".")
        if i > 0:
            return name[:i], "work"
    m = re.match(r"^(.+)\.companion\.(?:mkv|mp4)$", name)
    if m:
        return m.group(1), "companion"
    m = re.match(r"^(.+)\.revised\.[A-Za-z0-9]+$", name)    # an audio revision's output
    if m:
        return m.group(1), "work"
    stem, ext = os.path.splitext(name)
    if stem and ext.lower() in _SOURCE_EXTS:
        return stem, "source"
    return None


def _plan_only(path: str) -> bool:
    """A segment folder holding only its scene plan — seconds to redo, nothing upscaled yet."""
    try:
        return set(os.listdir(path)) <= _PLAN_ONLY
    except OSError:
        return False


def _queued_items():
    """([(source_basename, kind, position, skip_key)], complete, paused_uploaders): every item a
    queue still holds, with its place in its own queue. `complete` is False when any listing could
    not be read (a cold channel cache, a TV queue not computed yet, any error) — then nothing may
    be judged unqueued. A PAUSED channel keeps what it already has: its uploader names come back
    so the reaper leaves those files alone."""
    import movies
    import series
    import youtube
    items, complete, paused = [], True, set()
    try:
        for e in youtube.get_queue():
            folder = e.get("folder_name") or ""
            if not folder:
                continue
            if e.get("paused"):
                paused |= {folder, transfer.display_name(folder), transfer.to_wire(folder)}
            elif youtube._VIDEO_CACHE.get(folder) is None:
                complete = False
        for i, v in enumerate(youtube.all_pending()):
            sb = v.get("source_name") or ""
            items.append((sb, "youtube", i, os.path.splitext(sb)[0]))
        for e in youtube._priority():          # SENDS wait for the very next slot (imports are
            if (e.get("path") and youtube._jumps(e)          # in all_pending at their own place)
                    and e.get("vid") not in youtube.get_done()):
                sb = os.path.basename(e["path"])
                items.append((sb, "youtube", 0, os.path.splitext(sb)[0]))
    except Exception:  # noqa: BLE001
        complete = False
    try:
        # the order movies RUN in: due ones (pos <= 0) first, then by their slot, list order within
        sel = list(movies.get_selected())
        order = sorted(range(len(sel)), key=lambda k: (max(0, movies._pos(sel[k])), k))
        for i, k in enumerate(order):
            if sel[k].get("name"):
                items.append((sel[k]["name"], "movie", i, sel[k]["name"]))
    except Exception:  # noqa: BLE001
        complete = False
    try:
        shows = list(series.get_active_series())
        follow = [series.get_next_up(s) for s in shows if series.next_up_armed(s)]
        for s in shows + [f for f in follow if f]:
            q = series.cached_queue(s)
            if q is None:
                complete = False
                continue
            for i, it in enumerate(q.get("remaining_items") or []):
                if it.get("source_name"):
                    items.append((it["source_name"], "episode", i,
                                  f"{s}{Orchestrator.TV_KEY_SEP}{it.get('ep')}"))
    except Exception:  # noqa: BLE001
        complete = False
    return items, complete, paused


def _live_stems() -> set:
    """Stems of everything a stage, a lane or a revision is working on right now."""
    names = set()
    cur = ORCH.state.get("current") or {}
    names |= {cur.get("name"), cur.get("source_name")}
    cp = ORCH._current_paths
    if cp is not None:
        names.add(cp.source_basename)
    with ORCH._finisher_lock:
        descs = list(ORCH._finisher_persisted.values())
    for d in descs:
        names |= {os.path.basename(v) for v in d.values() if isinstance(v, str)}
    for lane in ("finishing", "finishing2", "revising"):
        names.add((ORCH.state.get(lane) or {}).get("source"))
    try:
        import history
        names |= {os.path.basename(p) for p in list(getattr(history, "_revising", ()))}
    except Exception:  # noqa: BLE001
        pass
    try:
        import nativelane
        for d in nativelane.held_native_segdirs():
            names.add(os.path.basename(d)[:-len("_prob4_upscaled.segments")] + ".mkv")
    except Exception:  # noqa: BLE001
        pass
    stems = set()
    for n in names:
        if n:
            stems |= _stem_aliases(n)
            sp = workfile_split(n)              # a revision's file IS a master: its group is keyed
            if sp is not None:                  # by the stem before the tag
                stems.add(sp[0])
    return stems


def _stem_aliases(source_basename: str) -> set:
    """Every stem one item's files can carry: the source's, and its master's (retagged, DV or SDR)."""
    stem = os.path.splitext(source_basename)[0]
    out = {stem}
    try:
        out |= {master_stem(source_basename), master_stem(source_basename, sdr=True)}
    except Exception:  # noqa: BLE001
        pass
    return out


def sweep_stale_workfiles(*, dry_run=False, now=None) -> dict:
    """Clear the scratch of what nothing needs any more. Per item (its files grouped by stem):
      * LIVE — the item running, finisher-owned, parked or deferred, a native lane's held chunks,
        an audio revision — or written to within STALE_RECENT_SECONDS: kept.
      * QUEUED within STALE_KEEP_AHEAD of its turn: kept. Further back, its CHEAP files (the
        download, its frame-rate copy, a plan-only segment folder) go — they are minutes to redo,
        and the item downloads again when it comes due. Anything costly (Topaz chunks, a render,
        a master, remux segments) keeps the whole item.
      * Permanently REFUSED, or in NO queue at all (a show swapped out, a finished video, a
        dropped import): every file goes — but only when every queue listing was read, and only
        an item proven to be pipeline-made (a derived file beside the download, or a video the
        YouTube books know). A paused channel's files and anything unrecognised are never touched.
    Never two at once. -> {"removed": {stem: [names]}, "bytes": freed, "why": {stem: reason}}."""
    if not _STALE_LOCK.acquire(blocking=False):
        return {"removed": {}, "bytes": 0, "skipped": "a sweep is already running"}
    try:
        return _sweep_stale(dry_run, time.time() if now is None else now)
    finally:
        _STALE_LOCK.release()


def _running_stems() -> set:
    """The item the run thread holds THIS moment — re-read just before each group goes, since
    the run thread can pick one up while a sweep is under way."""
    names = set()
    cur = ORCH.state.get("current") or {}
    names |= {cur.get("name"), cur.get("source_name")}
    cp = ORCH._current_paths
    if cp is not None:
        names.add(cp.source_basename)
    out = set()
    for n in names:
        if n:
            out |= _stem_aliases(n)
    return out


def _sweep_stale(dry_run, now):
    import youtube
    main = scratch.default_scratch()
    try:
        names = os.listdir(main)
    except OSError:
        return {"removed": {}, "bytes": 0}
    groups = {}                                     # stem -> {name: part}
    for n in names:
        if n.startswith("."):
            continue
        sp = workfile_split(n)
        if sp is not None:
            groups.setdefault(sp[0], {})[n] = sp[1]
    if not groups:
        return {"removed": {}, "bytes": 0}
    items, complete, paused = _queued_items()
    live = _live_stems()
    skip = ORCH._selection_skip()
    refused = set(ORCH._refused)
    index, by_vid = {}, {}
    for sb, kind, pos, key in items:
        for st in _stem_aliases(sb):
            if st not in index or pos < index[st][1]:
                index[st] = (kind, pos, key)
        vid = _yt_workfile_vid(sb)
        if kind == "youtube" and vid and (vid not in by_vid or pos < by_vid[vid][1]):
            by_vid[vid] = (kind, pos, key)
    done = youtube.get_done()
    known_yt = done | set(youtube._durations()) | set(youtube._published())
    in_book = {e.get("vid") for e in youtube._priority()}       # sends AND imports, paused or not
    channels = set()
    for e in youtube.get_queue():
        f = e.get("folder_name") or ""
        if f:
            channels |= {f, transfer.display_name(f), transfer.to_wire(f)}
    removed, why, freed, orphans = {}, {}, 0, set()
    for stem, parts in groups.items():
        if stem in live:
            continue
        paths = {n: os.path.join(main, n) for n in parts}
        try:
            newest = max(os.path.getmtime(p) for p in paths.values())
        except OSError:
            continue
        if now - newest < STALE_RECENT_SECONDS:
            continue
        if any(n.startswith(f + " - ") for n in parts for f in paused):
            continue                                # a paused channel keeps what it has
        vid = next((v for v in (_yt_workfile_vid(n) for n in parts) if v), "")
        keys = {stem} | {n for n, part in parts.items() if part == "source"}
        if keys & skip:
            continue                                # parked, deferred, or the finisher's
        hit = index.get(stem) or (by_vid.get(vid) if vid else None)
        cheap = all(part in ("source", "cfr")
                    or (part == "segdir" and _plan_only(paths[n])) for n, part in parts.items())
        if hit:
            kind, pos, key = hit
            if key in refused:
                reason = "refused for good"
            elif key in skip:
                continue                            # parked, deferred, or the finisher's
            elif pos < STALE_KEEP_AHEAD.get(kind, 3) or not cheap:
                continue
            else:
                reason = f"#{pos + 1} in its queue — downloads again when it comes due"
        else:
            if not complete:
                continue
            is_yt = bool(vid) and (vid in known_yt or vid in in_book)
            if is_yt and vid not in done:
                # A YouTube video is judged by the BOOKS, never by a staging listing (a failed
                # FTP listing reads as an empty folder): one still in the send/import book, or
                # from a channel still queued, is kept until it is done.
                if vid in in_book or any(n.startswith(c + " - ") for n in parts for c in channels):
                    continue
            derived = any(part != "source" for part in parts.values())
            if not (derived or is_yt):
                continue                            # a lone file nothing proves is ours
            orphans.add(stem)
            first = _ORPHAN_SEEN.setdefault(stem, now) if not dry_run else _ORPHAN_SEEN.get(stem, now)
            if now - first < STALE_CONFIRM_SECONDS and not dry_run:
                continue                            # confirmed by the next sweep, or not at all
            reason = "no longer queued"
        if stem in _running_stems():
            continue                                # picked up while this sweep ran
        for n, path in paths.items():
            size = _tree_bytes(path)
            if not dry_run:
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                except OSError:
                    continue
            removed.setdefault(stem, []).append(n)
            freed += size
        if stem in removed:
            why[stem] = reason
    if not dry_run:
        for st in list(_ORPHAN_SEEN):               # forget what is queued again (or gone)
            if st not in orphans or st in removed:
                _ORPHAN_SEEN.pop(st, None)
    if removed and not dry_run:
        logbook.event(f"scratch: cleared {freed / 1e9:.1f} GB — {len(removed)} item(s) nothing needs "
                      f"now (" + "; ".join(f"{transfer.display_name(s)[:60]}: {why[s]}"
                                           for s in list(removed)[:6])
                      + (" …" if len(removed) > 6 else "") + ")")
    out = {"removed": removed, "bytes": freed, "why": why, "complete": complete}
    if dry_run:
        out["dry_run"] = True
    return out


def apply_container(p: EpisodePaths) -> EpisodePaths:
    """Lock the CFR INTERMEDIATE's container to what the LOCAL source needs — MKV for lossless
    audio (TrueHD/DTS-HD MA/PCM/FLAC) or bitmap subtitles (PGS/VOBSUB), else MP4 — by probing
    p.source, and rewrite the container-dependent paths in place (relabel_container). The MASTER
    is always .mkv whatever the source holds. Resume-safe: paths are built (before download) with
    a '_cfr.mp4' default that is never consumed until the source + CFR exist, and once the source
    is on disk the decision is deterministic and stable (the source persists until cleanup).
    No-op until the source exists. Idempotent — called at the top of _process (resume: source
    already present) and inside the download stage (first run: source appears mid-stage, before
    the CFR is written)."""
    if p.combine:
        # COMBINE items keep their build-time paths: their master is .mkv like every master, and
        # the LOCAL source may not be the goal output's audio donor — probing it decides nothing.
        return p
    if not os.path.exists(p.source):
        return p
    import remux
    relabel_container(p, remux.cfr_container_ext(p.source))
    carry_over_legacy(p)
    return p


def relabel_container(p: EpisodePaths, cfr_ext: str) -> EpisodePaths:
    """Rewrite the container-dependent paths in place: source_cfr gets `cfr_ext` (the CFR
    intermediate's container, remux.cfr_container_ext), final and nas_final the master's
    MASTER_EXT (.mkv — every master, 2026-10-18). Split out of apply_container so the FINISHER's
    durable-resume path can re-apply the SAME CFR container the run thread chose (persisted as
    cfr_ext) WITHOUT re-probing the source — a resumed remux must find the CFR that is on disk
    (its audio is the master's), and its '.mkv.remuxsegs' resume dir."""
    stem = os.path.splitext(p.source_basename)[0]
    # The DELIVERABLE carries the retagged stem (x264 -> x265, 1080p -> 2160p, ...), except
    # for YouTube, which keeps youtarr's exact stem so the copied sidecars still match.
    tag = master_tag(p.series)
    mstem = stem if p.youtube else master_stem(p.source_basename, sdr=(tag == SDR_TAG))
    d = os.path.dirname(p.source)
    p.source_cfr = os.path.join(d, stem + "_cfr" + cfr_ext)
    p.final = os.path.join(d, mstem + tag + MASTER_EXT)
    if p.youtube:                                   # keep youtarr's stem so the copied .nfo matches
        p.nas_final = f"{p.nas_dir}/{stem}{MASTER_EXT}"
    else:
        p.nas_final = f"{p.nas_dir}/{mstem}{tag}{MASTER_EXT}"
    return p


def legacy_master_names(p: EpisodePaths) -> tuple:
    """(local, nas) of the master this item WOULD have had before every master became Matroska
    (2026-10-18): its .mkv names with '.mp4'. A master in flight across that deploy — remuxed
    and gated, not yet uploaded — or one shipped earlier carries these names."""
    lb, _ = os.path.splitext(p.final)
    nb, _ = os.path.splitext(p.nas_final)
    return lb + ".mp4", nb + ".mp4"


def adopt_legacy_master(p: EpisodePaths) -> bool:
    """A master finished under the pre-Matroska build (an .mp4 that passed every remux gate but was
    not uploaded before the deploy) ships AS IT IS: re-muxing it would redo an hour-class encode
    for nothing, and the native chunk lane's proof names that file. When this item's .mkv master
    is absent and a legacy .mp4 one is on disk and passes the remux stage's own check, point
    final/nas_final at it (True). Otherwise leave the item alone (False)."""
    if os.path.exists(p.final):
        return False
    local, nas = legacy_master_names(p)
    if not os.path.exists(local):
        return False
    v = _vstream(local)
    if not ((_is_dv81(v) or _is_sdr_master(p, v)) and _has_audio(v)):
        return False
    p.final, p.nas_final = local, nas
    return True


def carry_over_legacy(p: EpisodePaths) -> None:
    """ACROSS THE SWITCH TO MATROSKA (2026-10-18): a gated .mp4 master still waiting for its upload
    ships as it is (adopt_legacy_master); otherwise an interrupted remux's x265 segments move to
    the .mkv name and resume (migrate_legacy_remuxsegs). No-ops for an item that never had one."""
    adopt_legacy_master(p)
    migrate_legacy_remuxsegs(p)


def migrate_legacy_remuxsegs(p: EpisodePaths) -> bool:
    """The remux's resume dir is named after the master (<final>.remuxsegs). An item caught
    mid-remux by the switch to Matroska has its hours of x265 segments under the .mp4 name; they
    are container-free (HEVC segments + RPU + manifest), so they move to the .mkv name and the
    remux resumes instead of re-encoding. True when a dir moved."""
    old = legacy_master_names(p)[0] + ".remuxsegs"
    new = p.final + ".remuxsegs"
    if p.final.lower().endswith(".mp4") or not os.path.isdir(old) or os.path.exists(new):
        return False
    try:
        os.rename(old, new)
        return True
    except OSError:
        return False


# ---- pure: gating ---------------------------------------------------------
# The live power gate is Orchestrator._power_ok() / _min_watts() — NOT a pure helper.
# Two former pure gates were deleted here once they had no callers left: `gate_state`
# (superseded by _power_ok; its only wrapper _gate() was itself uncalled, and passed no
# `watts`, so it could only ever report "inadequate") and `drain_gate` (the >5%-drain
# rule, retired with the `pause_on_battery_drain` setting — a battery dipping under load
# on a 140 W brick is normal and must not pause). Their rules now live as _power_ok tests.


def unplug_decision(*, on_ac, stage_active, unplug_since, now,
                    grace=UNPLUG_GRACE_SECONDS):
    """PURE (unit-tested). Mid-stage AC-unplug grace: don't pause the instant the power
    is pulled — give a countdown so a brief unplug/re-plug doesn't kill the stage.
    Returns (action, unplug_since, remaining):
      'clear' — no active stage, or still/again on AC: reset the countdown
      'count' — unplugged with a stage running, within grace: announce `remaining` s
      'pause' — grace expired while unplugged: abort the stage so the run pauses"""
    if not stage_active or on_ac:
        return "clear", None, 0
    started = now if unplug_since is None else unplug_since
    remaining = int(round(grace - (now - started)))
    if remaining > 0:
        return "count", started, remaining
    return "pause", None, 0


def dv_must_wait(finishing, queued: int, finishing2=None) -> bool:
    """PURE. The next item may NOT start its DV step while the previous item's remux is in
    flight (finisher stage == remux) or still queued to start — deliberate 1-at-a-time
    pacing for the topaz path (whose next item overlaps via download/topaz anyway; the old
    'un-resumable x265' rationale is stale — the remux is segmented/resumable now).
    Upload/cleanup are light: no need to wait.
    FAST-PATH EXCEPTION (user-dictated 2026-07-16): while the in-flight remux belongs to a
    high-bitrate fast-path item (finishing['fast']), the NEXT item starts — its DV step
    included, whatever its own kind — so consecutive 4K intakes don't serialize (they have
    no topaz stage to overlap with). Simultaneous remuxes stay capped at the 2 lanes: the
    exception applies only while the 2nd lane is idle and nothing is queued behind the
    finisher, so the cadence is A-remux → B-dv → A+B dual remux → the THIRD item waits here
    for a free lane.

    EITHER LANE counts as "in flight" (live-caught 2026-09-07): the plain rule only ever
    looked at lane 1, so a remux that lane 2 had picked up while lane 1 was busy became
    invisible the moment lane 1 went idle — the next episode walked in on top of it, and the
    pacing this rule exists for was gone. A remux is a remux whichever lane runs it."""
    lanes = [l for l in (finishing, finishing2) if (l or {}).get("stage") == "remux"]
    if len(lanes) == 1 and lanes[0].get("fast") and queued == 0:
        return False                      # the fast-path exception: one fast remux, nothing behind it
    return bool(lanes) or queued > 0


def grace_label(seconds: int) -> str:
    """'42s' under 2 min, else '29m' — the unplug countdown (now ≤60 s for every stage)."""
    return f"{seconds // 60}m" if seconds >= 120 else f"{seconds}s"


# ---- ffprobe validation (stage-done detection) ---------------------------

# A file this small cannot be a finished video (headers plus one coded frame are more): a stub. It
# was 1 MB until 2026-10-18, but a few seconds of a near-static native render (a YouTube Short's
# title card) can be under that and failed its own self-check; every caller pairs this read with a
# frame count (render_is_complete) or the master's audio, so the floor only has to rule out stubs.
VSTREAM_MIN_BYTES = 4096


def _vstream(path):
    if not (path and os.path.exists(path) and os.path.getsize(path) > VSTREAM_MIN_BYTES):
        return None
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-of", "json", path],
                             capture_output=True, text=True, timeout=60).stdout
        streams = json.loads(out).get("streams", [])
    except Exception:
        return None
    return streams or None


def _mkv_complete(streams) -> bool:
    """A WHOLE Matroska master: its video stream carries a tag the muxer writes only at the END —
    mkvmerge's NUMBER_OF_FRAMES statistics, or (a master from the pre-2026-10-18 build, muxed by
    ffmpeg) a DURATION above zero, which ffmpeg fills in from its trailer. Both are missing from a
    killed mux (verified for each), whose header already says DV 8.1 + audio."""
    for s in streams or []:
        if isinstance(s, dict) and s.get("codec_type") == "video":
            tags = {str(k).upper().split("-")[0]: v for k, v in (s.get("tags") or {}).items()}
            if "NUMBER_OF_FRAMES" in tags:
                return True
            d = str(tags.get("DURATION") or "")
            try:
                h, m, sec = d.split(":")
                return int(h) * 3600 + int(m) * 60 + float(sec) > 0
            except ValueError:
                return False
    return False


def _is_dv81(streams) -> bool:
    for s in streams or []:
        if s.get("codec_type") == "video":
            for sd in s.get("side_data_list", []):
                if sd.get("side_data_type") == "DOVI configuration record":
                    return sd.get("dv_profile") == 8 and sd.get("dv_bl_signal_compatibility_id") == 1
    return False


def _has_audio(streams) -> bool:
    return any(s.get("codec_type") == "audio" for s in streams or [])


def ships_as_sdr(p) -> bool:
    """PURE. Does the item ship as the SDR output — SDR_TAG in p.final's name? master_tag put it
    there from the item's pin when its paths were last (re)built (episode / movie / YouTube paths,
    relabel_container on a resume), so this is the name the master will carry. 2026-10-18 review:
    an SDR render (sdr_out) is the master's picture ONLY while this holds — a pin removed after
    the render, then a relaunch that rebuilds p.final under DV_TAG, must not turn that render into
    an SDR master named '... HDR10 DV upscaled'. Never raises."""
    return SDR_TAG in os.path.basename(str(getattr(p, "final", "") or ""))


def _native_sdr_render(p) -> bool:
    """Is p.dv_render an SDR-output render the native render published (sdr_out, 2026-10-18)
    for an item that still ships as SDR? The name first (ships_as_sdr: a DV-named item — every
    item that is not pinned to SDR — costs nothing at all, and a stale SDR render stops counting
    as done once the pin is gone, so the item renders again as DV); then its proof,
    <dv_render>.dvrender/sdr.json, must exist and name exactly that file
    (nativerender.sdr_render_ok). Never raises."""
    try:
        if not ships_as_sdr(p):
            return False
        if not os.path.isfile(str(p.dv_render) + ".dvrender/sdr.json"):
            return False
        import nativerender
        return nativerender.sdr_render_ok(p)
    except Exception:  # noqa: BLE001
        return False


def _is_sdr_master(p, streams) -> bool:
    """`streams` (p.final's) are an SDR-output master: the item ships under SDR_TAG (it was pinned
    to SDR when its paths were built), and its video is HEVC with no Dolby Vision record and no
    PQ/HLG transfer. A DV-named master is never one."""
    if not ships_as_sdr(p):
        return False
    v = next((s for s in streams or [] if s.get("codec_type") == "video"), None)
    if v is None or v.get("codec_name") != "hevc":
        return False
    if any(sd.get("side_data_type") == "DOVI configuration record" for sd in v.get("side_data_list", [])):
        return False
    return v.get("color_transfer") not in ("smpte2084", "arib-std-b67")


RENDER_SHORT_TOLERANCE = 0.995   # a render this fraction of the source's frames is complete
RENDER_LONG_TOLERANCE = 1.005    # ...and no more than this, or the timeline wasn't the source


def _nb_frames(path):
    """Frame count of a file's video stream, or None. Counts PACKETS when the container has
    no nb_frames — accurate and still cheap, since it reads the index, not the pixels."""
    if not (path and os.path.exists(path)):
        return None
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
             "-show_entries", "stream=nb_read_packets,nb_frames", "-of", "json", path],
            capture_output=True, text=True, timeout=300).stdout
        st = (json.loads(out).get("streams") or [{}])[0]
        for k in ("nb_read_packets", "nb_frames"):
            v = st.get(k)
            if v not in (None, "", "N/A"):
                n = int(v)
                if n > 0:
                    return n
    except Exception:
        return None
    return None


def combine_winner_path(p) -> str | None:
    """The COMBINE item's shipping video (the verdict's winner): p.source when the NAS
    copy won, else the fetched companion. None for non-combine items or when the book
    entry is gone (callers fail safe on None — never guess which file ships)."""
    if not getattr(p, "combine", False):
        return None
    try:
        import companion as companion_mod
        cv = companion_mod.confirmed_verdict(p.source_basename)
        if not cv:
            return None
        return p.source if cv["verdict"].get("video_from") == "nas" else p.companion_src
    except Exception:
        return None


def render_is_complete(p) -> bool:
    """Is the DV render the WHOLE episode, not a truncated one?

    This is the pipeline's one silent-data-loss hole and it has to be closed before the
    disk gates are relaxed. _is_dv81 reads only the DOVI configuration record — a render
    that died at 60% still carries a valid one, so it read as DONE. That hand-off then
    rmtree'd the ~190 GiB Topaz ProRes, after which stage_done("topaz") returns True purely
    BECAUSE a "valid" dv_render exists, so the upscale can never be re-derived without a
    fresh 2-hour Topaz run. The remux's checks are internal-consistency only (its encode vs
    its own RPU), so a short episode remuxes cleanly, uploads, and — with replace_source on
    — the 1080p original is deleted after a size-verify that compares the master to the
    remote MASTER and never to the source.

    Compares against the CFR source, which is what the render read (a combine item's
    no-RPU render reads the verdict WINNER instead — no CFR exists there). Unknown on
    either side means "don't judge" — this must never fail a good render on a probe hiccup."""
    src = combine_winner_path(p) or getattr(p, "source_cfr", None)
    want = _nb_frames(src)
    got = _nb_frames(getattr(p, "dv_render", None))
    if not want or not got:
        return True
    if got < want * RENDER_SHORT_TOLERANCE:
        return False
    # ...and NOT MATERIALLY LONGER. This only ever asked about truncation, so a render of
    # something OTHER than the source passed: Don't Look Up rendered 206,200 frames from a
    # 199,144-frame source (a whole timeline's worth more) at the wrong rate, sailed through
    # to the remux, failed its RPU alignment five times and parked (live-caught 2026-08-21).
    # Judged here it is a retryable render, not a dead item.
    if got > want * RENDER_LONG_TOLERANCE:
        return False
    return _fps_matches(src, getattr(p, "dv_render", None))


def _fps_matches(src, render) -> bool:
    """Does the render run at the SOURCE's frame rate? An RPU is aligned frame-by-frame, so a
    render at 23.976 against a true-24 source can never align and the remux ships nothing.
    Unknown on either side means don't judge — never fail a good render on
    a probe hiccup."""
    a, b = _fps_fraction_of(src), _fps_fraction_of(render)
    if a is None or b is None:
        return True
    return a == b


def _fps_fraction_of(path):
    from fractions import Fraction
    import dvcap
    if not (path and os.path.exists(path)):
        return None
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=60).stdout
        # csv=p=0 emits a TRAILING COMMA, so Fraction() raised on "24000/1001," and the
        # mismatch was swallowed as "unknown" — take the first field of the first line.
        tok = (out.splitlines() or [""])[0].split(",")[0].strip()
        # SNAPPED: a Matroska file reads 60000/1001 back as 19001/317 (dvcap.snap_fps), so an
        # exact compare of an MKV render/master with an MP4 CFR of the same rate failed
        snapped = dvcap.snap_fps(tok) if tok and tok != "0/0" else None
        return Fraction(snapped) if snapped else None
    except Exception:
        return None


# ---- stage-done detection (resume) ---------------------------------------

def topaz_is_noop(p: EpisodePaths) -> bool:
    """True when this item's topaz stage does no upscaling work at all.

    A YouTube video SKIPS Topaz outright (stages._topaz returns early — the render does the
    scaling), so by the time it reaches the DV doorstep it has NOTHING invested and
    must not pin the single run thread there behind the previous item's ~75-min remux. It
    DEFERS instead, exactly like a fast-path item, so the next episode's topaz can run
    meanwhile (see _gate_deferred / _process).

    STRUCTURAL ONLY, deliberately: the selection loop calls this every iteration, and
    plan.plan_for() shells out to an UNCACHED ffprobe (and would answer wrong anyway on a
    source that hasn't downloaded yet). The OTHER no-op reason — a rpu-only/dv-only
    plan — is derived at the doorstep, where that probe is already being paid for.
    """
    return bool(getattr(p, "youtube", False))


def _native_claimed(p) -> bool:
    """The native DV lane owns this item: its segdir carries a native marker (any state) and
    no fallback.json. One stat for every item without a marker — every rendered item, whose
    segdir is gone by the finisher — so that path is never slowed or changed by it.
    `p` may also be a segdir path. Never raises."""
    if not (p if isinstance(p, str) else getattr(p, "segdir", None)):
        return False
    try:
        import nativelane
        return nativelane.has_marker(p) and not nativelane.has_fallback(p)
    except Exception:  # noqa: BLE001 — the lane's bookkeeping must never break a gate
        return False


def _native_ready(p) -> bool:
    """_native_claimed AND the analysis is published and still matches the disk
    (nativelane.ready). Never raises."""
    if not _native_claimed(p):
        return False
    try:
        import nativelane
        return nativelane.ready(p)
    except Exception:  # noqa: BLE001
        return False


def _native_marker_state(p):
    """The claimed item's native marker state ('analyzing' | 'ready' | NATIVE_ENCODED), or
    None — no claim, or a marker that does not parse. Never raises."""
    if not _native_claimed(p):
        return None
    try:
        import nativelane
        m = nativelane.read_marker(p)
    except Exception:  # noqa: BLE001
        return None
    return m.get("state") if isinstance(m, dict) else None


def _native_holds_chunks(p) -> bool:
    """A claimed native item whose Topaz chunks are still on disk for its remux: every marker
    state but NATIVE_ENCODED (stages._remux deletes the chunks the moment the master passes
    the peak gate, and stamps the marker). `p` may be a segdir path. Never raises."""
    return _native_claimed(p) and _native_marker_state(p) != NATIVE_ENCODED


def _native_encoded(p) -> bool:
    """A NATIVE item whose master already passed the peak gate — what stage_done("topaz") and
    stage_done("dv") accept in place of chunks or a render, because both are gone by
    design: the remux deleted the chunks and there never was a render. True only while the
    marker says NATIVE_ENCODED, names THIS item's final master, and that master is still the
    file the remux shipped (same size and mtime) and still a DV 8.1 master with audio
    (stage_done("remux")). Anything else is not proof, and the item re-runs Topaz as before.
    One stat for every item without a marker (every rendered item). Never raises."""
    if not _native_claimed(p):
        return False
    try:
        import nativelane
        m = nativelane.read_marker(p) or {}
        final = getattr(p, "final", None)
        if (final and m.get("final") and m.get("final") != final
                and m.get("final") == legacy_master_names(p)[0] and adopt_legacy_master(p)):
            final = p.final       # stamped before the switch to Matroska: its .mp4 master ships
        if m.get("state") != NATIVE_ENCODED or not final or m.get("final") != final:
            return False
        st = os.stat(final)
        if (st.st_size, st.st_mtime_ns) != (m.get("final_size"), m.get("final_mtime_ns")):
            return False
        return stage_done("remux", p)
    except Exception:  # noqa: BLE001 — unprovable is "not encoded": Topaz re-runs, as before
        return False


def stage_done(stage, p: EpisodePaths, *, ftp=None) -> bool:
    combine = getattr(p, "combine", False)   # duck-typed callers (tests) predate the field
    if stage == "download":
        if combine:
            # Done = BOTH copies verified complete. No CFR — combine never feeds Topaz,
            # and the remux reads the originals directly.
            return (os.path.exists(p.source)
                    and os.path.getsize(p.source) == _remote_size(p.nas_source, ftp)
                    and os.path.exists(p.companion_src)
                    and p.companion_size > 0
                    and os.path.getsize(p.companion_src) == p.companion_size)
        # Done = the original is verified complete (size == the NAS file) AND its
        # constant-frame-rate re-encode is present (that's what every later stage reads).
        import topaz
        return (os.path.exists(p.source)
                and os.path.getsize(p.source) == _remote_size(p.nas_source, ftp)
                and topaz.is_cfr_ready(p.source_cfr))
    if stage == "extend":
        # AI border extension — done when the gate says there is no work (option off /
        # not 4:3 / HDR / movie / YouTube / combine: all cheap re-checks, the probe only
        # runs for OPTED-IN shows) or the wide file is complete (frame count == the CFR
        # source's). The gate fails OPEN, so a probe hiccup skips the enhancement rather
        # than parking the episode.
        import borders
        if not borders.extend_gate(p)["needed"]:
            return True
        wide = getattr(p, "source_wide", "")
        if not wide or not os.path.exists(wide):
            return False
        want, got = _nb_frames(p.source_cfr), _nb_frames(wide)
        return bool(want and got and got == want)
    if stage == "topaz":
        if combine:
            return True                    # combine never upscales — the stage is a no-op
        # Done = every scene-cut chunk is present with its exact frame count (per the
        # manifest) — OR a VALID DV RENDER already exists: the segments are DROPPED at
        # hand-off to free ~120-300 GB, so an item whose remux later aborts must resume at
        # remux, not re-upscale for 2 h (live-hit: S06E03, 2026-07-06 14:56).
        import topaz
        if _is_dv81(_vstream(p.dv_render)) and render_is_complete(p):
            return True
        if _native_sdr_render(p) and render_is_complete(p):
            return True                    # an SDR-output render (sdr_out): the same rule
        if topaz.segments_complete(p.segdir):
            return True
        # NATIVE DV: no render, and the chunks went when the master passed the peak gate —
        # the 'encoded' marker naming that master is the proof (a rendered item has no marker:
        # one stat, and the answer above stands). Mid-remux, chunks already freed for segments
        # under the gate (nativelane.read_freed) still leave the analysis READY: Topaz is done.
        return _native_encoded(p) or _native_ready(p)
    if stage == "dv":
        if combine:
            # A REAL RPU (from either copy) makes the DV step unnecessary — real DV beats
            # generated DV (user-dictated). Only the no-RPU fallback renders anything.
            import companion as companion_mod
            cv = companion_mod.confirmed_verdict(p.source_basename)
            if cv and cv["verdict"].get("rpu_from") != companion_mod.GENERATED_RPU:
                return True
        # DV profile AND length: a truncated render carries a perfectly valid DOVI record.
        if _is_dv81(_vstream(p.dv_render)) and render_is_complete(p):
            return True
        # SDR OUTPUT (sdr_out, 2026-10-18): the native SDR render, ONLY when its proof vouches for
        # it (nativerender.sdr_render_ok) — an SDR render nobody vouched for is never "done" here.
        if not combine and _native_sdr_render(p) and render_is_complete(p):
            return True
        # NATIVE DV: there is no render at all — the native lane's published analysis (its
        # 'ready' marker, still matching the chunks, LUT, RPU and CFR on disk) is the proof,
        # and once the master has passed the peak gate (chunks deleted) the 'encoded' one is.
        # A rendered item has no marker, so this answer is the render check's, as always.
        return (not combine) and (_native_ready(p) or _native_encoded(p))
    if stage == "remux":
        s = _vstream(p.final)
        # ...or an item pinned to SDR output: its master is named SDR (master_tag) and is the true
        # SDR picture — HEVC, no Dolby Vision, not PQ/HLG (2026-10-18; only sdr_out makes one).
        # A MATROSKA master must also be COMPLETE: a killed mux leaves a file whose header already
        # says DV 8.1 + audio. The remux only ever renames a gated .part onto p.final, and mkvmerge
        # writes the statistics tags (NUMBER_OF_FRAMES) last, so a master without them is not one.
        return ((_is_dv81(s) or _is_sdr_master(p, s)) and _has_audio(s)
                and (not str(p.final).lower().endswith(MASTER_EXT) or _mkv_complete(s)))
    if stage == "upload":
        return os.path.exists(p.final) and _remote_size(p.nas_final, ftp) == os.path.getsize(p.final)
    if stage == "cleanup":
        return not any(os.path.exists(f) for f in p.working_files())
    return False


def _first_video(streams):
    for s in streams or []:
        if s.get("codec_type") == "video":
            return {"codec": s.get("codec_name"), "profile": s.get("profile"),
                    "width": s.get("width"), "height": s.get("height")}
    return {}


def _remote_size(remote_path, ftp):
    try:
        own = ftp is None
        ftp = ftp or transfer.connect()
        try:
            return transfer.remote_size(ftp, remote_path)
        finally:
            if own:
                try: ftp.quit()
                except Exception: pass
    except Exception:
        return None


def first_incomplete_stage(p: EpisodePaths, *, ftp=None) -> str | None:
    """The stage to (re)run — resume point. None = episode fully done."""
    for st in STAGES:
        if not stage_done(st, p, ftp=ftp):
            return st
    return None


# ---- per-(item, stage) elapsed clock -------------------------------------
# A stage's live "elapsed" must be the REAL wall time spent in that exact stage of that exact item,
# accumulated across however the work got split up — a stop/deactivation, a movie-turn reprioritization,
# a pause, or a server restart. So it's persisted per (source_basename | stage): resuming that stage
# LOADS the accumulated total and keeps counting, instead of restarting at 0 (which read "12s" after a
# pause near the end). Cleared when the stage finishes so a future re-run starts fresh.
ELAPSED_FILE = os.path.expanduser("~/.topaz-pipeline/elapsed.json")


def _elapsed_map() -> dict:
    try:
        with open(ELAPSED_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _elapsed_write(m) -> None:
    try:
        os.makedirs(os.path.dirname(ELAPSED_FILE), exist_ok=True)
        with open(ELAPSED_FILE, "w") as f:
            json.dump(m, f)
    except OSError:
        pass


# ELAPSED_FILE is a read-modify-write shared by TWO stage-running threads now (run + finisher) —
# serialize the RMW so one thread's checkpoint can't drop the other's key.
_ELAPSED_LOCK = threading.Lock()


# ---- orchestrator (loop + thread + live state) ---------------------------

class Orchestrator:
    def __init__(self):
        self._enabled = False
        self._thread = None
        self._lock = threading.Lock()
        self._abort = threading.Event()        # set on manual stop / power pause / quiet reclaim / item removal
        self._caffeinate = None                # held while running: display+system awake
        self._lid_state = None                 # the lid-closed hold's last (held, why) — logged on change
        try:
            import lidsleep
            lidsleep.recover()                 # a dead engine's lid hold is released at start
        except Exception:  # noqa: BLE001
            pass
        self._awake_until = 0.0                # unix time an AWAKE HOLD expires (see hold_awake)
        self._drain_baseline = None            # battery % the current drain episode began at
        self._power_paused = False             # published by _run (single-writer): the prefetcher reads it
                                               # so its CFR encodes don't drain the battery mid-pause
        self._plex_playing = False             # FAILSAFE: True while any Plex client is streaming — the
                                               # prefetcher backs off its NAS pulls so precache I/O can't
                                               # stutter a live playback (see _plex_monitor)
        self._plex_abort = threading.Event()   # set with _plex_playing → aborts an in-flight prefetch pull
        self._prefetch_yield = threading.Event()   # the RUN thread sets this to make the prefetcher abort a
                                               # background pull of the item the run thread is about to process
                                               # itself (at normal priority) — so the overlap never waits out a
                                               # slow low-prio prefetch of its own current item (see _claim_prefetched)
        self._current_paths = None             # the in-flight EpisodePaths (abandon_series discards it)
        self._current_skip_key = None          # skip-key of the item the run thread is processing NOW — the
                                               # prefetcher excludes it so it never competes for the current item
        self._plex_errs = 0                    # consecutive Plex-check failures (tolerate a couple of blips)
        self._stage_active = False             # True only while a heavy stage is executing
        self._progress_key = None              # (stage, ep) the current progress belongs to
        self._progress_start = 0.0             # when the CURRENT ETA window began
        self._progress_start_pct = 0.0         # the % already done when that window began (0 on a fresh stage)
        self._run_contended = False            # was the finisher's remux running at topaz's last tick?
                                               # (the run thread still re-anchors on that flip; the
                                               #  finisher uses per-regime books instead — see _lane_eta)
        self._dvn_lock = threading.Lock()      # 'dvnative' card: the run thread's chunk callbacks vs the
                                               # heartbeat that re-publishes between them (_native_set_progress)
        self._dvn_clock = None                 # eta.ChunkClock of the item analysed last (kept across its
        self._dvn_ep = None                    # attempts: a resume keeps the measured rate)
        self._dvn_last = None                  # its last REAL progress dict (the heartbeat re-publishes it)
        self._dvr_lock = threading.Lock()      # the same three for the 'dvrender' card (_render_set_progress),
        self._dvr_clock = None                 # timed by PHASE (eta.RenderClock) and kept across the
        self._dvr_ep = None                    # item's attempts
        self._dvr_last = None
        # per-(item, stage) elapsed accumulator (survives stop / turn / pause / restart — see _elapsed_*)
        self._elapsed_key = None               # f"{source_basename}|{stage}" of the running stage, or None
        self._elapsed_base = 0.0               # accumulated seconds BEFORE the current interval
        self._elapsed_anchor = None            # monotonic() when the current interval began (None = paused)
        self._elapsed_last_save = 0.0          # monotonic() of the last periodic checkpoint
        # FINISHER (remux/upload/cleanup overlap thread) — its own abort + elapsed context so the
        # two stage-running threads never share single-slot state (see _finisher / FINISH_STAGES)
        self._finish_q = queue.Queue()         # EpisodePaths handed off after their DV step completes
        self._finish_abort = threading.Event() # aborts the finisher's CURRENT stage (disable / power pause)
        # A sibling app (Discretion, the content filter) can ask for the machine with a TTL'd lease.
        # Same intent as _extend_active, from outside: stages yield at their next
        # segment boundary and resume by themselves when the lease lapses. NOT persisted — a restart
        # clears every lease, which fails OPEN, because a restart must never be how a wedge is
        # inherited. Every transition is LOGGED: a lease that vanishes is otherwise unattributable
        # after the fact (2026-09-23, twice: a sibling read back not-held within a minute of a
        # successful take and nothing on either side had recorded a restart, a release or an expiry).
        self._yield_lease = yield_lease.YieldLease(
            on_change=lambda msg: logbook.event("yield lease: " + msg))
        self._extend_active = threading.Event()    # AI outpainting is live → the machine is EXCLUSIVELY
                                                   # its own: remuxes SIGSTOPped, the finisher held at
                                                   # every stage, the prefetcher stood down
        self._in_finisher = set()              # _skip_key(p) of queued+in-flight finisher items — excluded
        self._finisher_lock = threading.Lock() # from selection so the run thread can't re-pick them
        self._fin_el_key = None                # finisher's own elapsed slot (mirrors _elapsed_* above)
        self._fin_el_base = 0.0
        self._fin_el_anchor = None
        self._fin_el_save = 0.0
        self._in_finisher_movies = set()       # finisher items that are MOVIES (bigger resident set →
                                               # the overlap disk gate demands more physical headroom)
        self._finisher_persisted = self._load_finisher_persisted()   # cid -> descriptor; DURABLE finisher
                                               # ownership (survives deactivate/relaunch mid-remux). Seeded
                                               # back into _finish_q/_in_finisher by _finisher_reconcile.
        self._native_fin = {}                  # skip-key -> segdir of finisher items handed off NATIVE
                                               # (their Topaz chunks stay until the remux passes). Filled at
                                               # hand-off and by _finisher_reconcile; pruned against
                                               # _finisher_persisted, and the marker on disk is the truth
                                               # (see _finisher_native_segdirs).
        self._native_said = {}                 # skip-key -> the last "DV via the native render" reason logged for a
                                               # TV item the native lane declined (one line per change)
        self._route_said = set()               # skip-keys whose route (routes.py) is already logged
        self._dvrender_said = {}               # skip-key -> the last native-render decision logged for it
                                               # (one line per change)
        self._cadence_advanced = set()         # items whose HAND-OFF already advanced the cadence —
                                               # loaded below with the counters (survives restarts)
        self._lane_books = {}                  # lane -> eta.RateBook: per-REGIME (frames, seconds)
        self._lane_ticks = {}                  # lane -> (stage, frames, monotonic) of the last tick
                                               # lane ETA must use the live rate, never the
                                               # accumulated elapsed (it spans killed attempts)
        self._cadence_lock = threading.Lock()  # cadence counters + CADENCE_FILE writes: the run thread
                                               # advances them at hand-off, the finisher's park path can
                                               # still reset _tv_since_yt — one lock, no torn RMW/tmp-file
        self._progress_last = 0.0              # time of the last progress update (to spot a stop/resume gap)
        self._parked = set()                   # episodes skipped after repeated failures (this run)
        self._parked_kept = {}                 # parked key -> the finished Topaz segdir its park kept
        self._parked_room = {}                 # parked key -> GB of free space it needs (a park
                                               # for lack of room: room_need_gb); back when there
        self._held_cache = (0.0, 0.0)          # (when, GB) of parked_held_gb's last walk
        import nativelane as _nl
        _nl.set_floor_fn(self._native_floor_gb)       # the DV step's disk floor (below)
        self._movie_pick = None                # the MOVIE the run thread is on: it has the disk to
                                               # itself, and _movie_room_gb is the room others leave it
        self._movie_proj = ("", 0)             # (its key, its MEASURED projection) — probed once
        self._refused = self._load_refused()   # skip-key -> reason: PERMANENT refusals (already-DV).
                                               # Durable — survives Starts, unlike _parked. Written
                                               # only by the run thread (_park_permanent); no lock.
        self._gate_deferred = set()            # FAST-PATH items (no topaz of their own) deferred at the
                                               # DV DOORSTEP so the next episode's topaz can run
                                               # meanwhile (user-dictated 2026-08-06); released the moment
                                               # the gating remux ends — the topaz then yields to them.
                                               # In-memory; self-heals each run.
        self._gate_deferred_yt = set()         # the YOUTUBE subset of the above. Only ONE video parks at
                                               # the doorstep at a time (see _yt_parked): without that
                                               # bound EVERY pending video would defer in turn before the
                                               # next episode was ever reached, since youtube.next_due()
                                               # honours the skip set. Self-prunes against _gate_deferred,
                                               # so that set's existing clears own the reset.
        self._fail_counts = {}                 # skip-key -> consecutive genuine-failure count
        self._yield_streak = {}                # skip-key -> consecutive segment-boundary yields that
        self._yield_block = set()              # handed off to NOBODY; past the limit we stop yielding
        self._upload_lock = threading.Lock()   # one NAS push at a time even when 2 remux lanes run concurrently
        try:                                   # round-robin pointer over the active TV series —
            self._rr = series.get_rotation()   # seeded from the PERSISTED pointer so rotation
        except Exception:                      # survives relaunches/deploys (it used to reset to
            self._rr = 0                       # the first show on every restart)
        c = self._load_cadence()
        self._tv_since_yt = c["tv_since_yt"]   # TV episodes completed since the last YouTube video — the
                                               # cadence counter: at >= youtube_every_tv_episodes, 1 YT
                                               # video is served next, then this resets to 0
        self._yt_in_burst = int(c.get("yt_in_burst", 0) or 0)  # videos served so far in the CURRENT
                                               # burst — persisted so a deploy mid-burst resumes it
                                               # instead of restarting the whole burst
        self._cadence_advanced.update(c.get("advanced", []))   # once-per-item hand-off guard survives
                                               # restarts (else a relaunch re-counts the in-finisher item)
        self._yt_refresh_at = 0.0              # monotonic time of the next live staging re-scan
        self._yt_meta_done = False             # did this run do its one-time full popular/meta refresh?
        self._dl_guard = threading.Lock()      # guards _dl_locks
        self._dl_locks = {}                    # source path -> Lock: the prefetcher + the foreground never
                                               # download the same item at once (a size-verify corruption race)
        self._threads = {}                     # name -> Thread, so enable() can (re)start any that died
        self.state = {"enabled": False, "running": False, "episode": None,
                      "stage": None, "message": "idle", "ended_reason": None,
                      "progress": None, "current": None, "plex_playing": False,
                      "stage_active": False,  # a heavy stage is EXECUTING right now. `stage` alone can't
                                              # say: it is set when a stage starts and never cleared on
                                              # completion, so it still names a stage for the 60 s after a
                                              # failure. Mirrors self._stage_active for the UI.
                      "hold": None,        # {"code": ..., **detail} while the run thread is deliberately
                                           # holding — so the UI reads a CODE instead of pattern-matching
                                           # the prose in `message` (which has ~29 forms, one unbounded).
                      "finishing": None,   # {"ep","stage","pct",...} while the finisher works an item
                      "finishing2": None}  # the 2nd remux lane (only while a backlog of >=2 drains)

    def _elapsed_begin(self, key):
        """Start OR resume a stage's elapsed clock: load its accumulated total and anchor a fresh
        interval, so a stage that already ran (then was stopped / reprioritized / paused) picks up
        where it left off instead of restarting at 0."""
        self._elapsed_key = key
        with _ELAPSED_LOCK:   # the finisher truncate-writes this file — never read it torn
            self._elapsed_base = float(_elapsed_map().get(key, 0.0))
        self._elapsed_anchor = time.monotonic()
        self._elapsed_last_save = self._elapsed_anchor

    def _elapsed_value(self) -> float:
        if self._elapsed_anchor is None:
            return self._elapsed_base
        return self._elapsed_base + (time.monotonic() - self._elapsed_anchor)

    def _elapsed_pause(self):
        """Stage interrupted (stop / deadline / abort / fail) → fold the open interval into the base
        and persist, so the NEXT run of this stage resumes from here (not from 0)."""
        if self._elapsed_key is None or self._elapsed_anchor is None:
            return
        self._elapsed_base = self._elapsed_value()
        with _ELAPSED_LOCK:
            m = _elapsed_map(); m[self._elapsed_key] = round(self._elapsed_base, 1); _elapsed_write(m)
        self._elapsed_anchor = None

    def _elapsed_done(self, key):
        """Stage finished → drop its accumulated timer so any future re-run of it starts fresh."""
        with _ELAPSED_LOCK:
            m = _elapsed_map()
            if key in m:
                del m[key]; _elapsed_write(m)
        if self._elapsed_key == key:
            self._elapsed_key = None; self._elapsed_anchor = None

    # ---- the FINISHER's own elapsed slot (never shares the run thread's single-slot state) ----

    def _fin_elapsed_begin(self, key):
        self._fin_el_key = key
        with _ELAPSED_LOCK:
            self._fin_el_base = float(_elapsed_map().get(key, 0.0))
        self._fin_el_anchor = time.monotonic()
        self._fin_el_save = self._fin_el_anchor

    def _fin_elapsed_value(self) -> float:
        if self._fin_el_anchor is None:
            return self._fin_el_base
        return self._fin_el_base + (time.monotonic() - self._fin_el_anchor)

    def _fin_elapsed_pause(self):
        if self._fin_el_key is None or self._fin_el_anchor is None:
            return
        self._fin_el_base = self._fin_elapsed_value()
        with _ELAPSED_LOCK:
            m = _elapsed_map(); m[self._fin_el_key] = round(self._fin_el_base, 1); _elapsed_write(m)
        self._fin_el_anchor = None

    def _fin_elapsed_done(self, key):
        with _ELAPSED_LOCK:
            m = _elapsed_map()
            if key in m:
                del m[key]; _elapsed_write(m)
        if self._fin_el_key == key:
            self._fin_el_key = None; self._fin_el_anchor = None

    def _hold(self, code, message, *, keep_stage=False, **detail):
        """The run thread is deliberately NOT executing a stage. Publishes a structured
        `hold` code beside the prose so the UI can label the state without pattern-matching
        English — there are ~29 message forms, several with interpolated values and one
        (the stage-result line) that can carry a raw ffmpeg stderr tail. The prose is
        unchanged; anything already reading `message` is unaffected.

        `keep_stage` is for a hold that FREEZES an item mid-stage rather than sitting between
        items: the work is still there, just stopped. Clearing `stage`/`progress` in that case
        makes the UI forget what is waiting and drop its percentage — which is exactly what a
        power pause did until this flag existed."""
        upd = {"stage_active": False,          # nothing is EXECUTING either way
               "message": message, "hold": {"code": code, **detail}}
        if not keep_stage:
            upd["stage"] = None
            upd["progress"] = None
        self.state.update(upd)

    def _clear_hold(self):
        self.state["hold"] = None

    def _set_progress(self, info):
        """Live sub-stage progress for the dashboard, plus an ETA (seconds left). The ETA is a
        linear extrapolation over the CURRENT measurement window — `elapsed × remaining / advanced`,
        where `advanced` is the % gained SINCE the window anchored, not the absolute %. That detail
        is what keeps the ETA sane across a stop/resume: a resumable Topaz encode instantly REPLAYS
        its finished chunks on resume (pct leaps with no real-time work), and a stop leaves an idle
        gap — both would wreck a from-zero `elapsed × remaining / pct`."""
        if info.get("stage") == "dvnative":
            self._native_set_progress(info)     # timed by CHUNK (eta.ChunkClock), not by pct
            return
        if info.get("stage") == "dvrender":
            self._render_set_progress(info)     # timed by PHASE (eta.RenderClock), not by pct
            return
        now = time.time()
        key = (info.get("stage"), info.get("ep"))
        pct = info.get("pct") or 0
        gap = now - self._progress_last if self._progress_last else 1e9
        # (Re)anchor the window on a new stage/episode OR after a real gap (a stop/pause then
        # resume) — so `elapsed` never spans idle time and the rate isn't measured against
        # pre-resume progress.
        if key != self._progress_key or gap > 30:
            self._progress_key = key
            self._progress_start = now
            self._progress_start_pct = pct
        self._progress_last = now
        elapsed = now - self._progress_start
        advanced = pct - self._progress_start_pct
        # While Topaz is REPLAYING finished chunks on resume, progress is implausibly fast
        # (>0.5%/s ≫ a real upscale's ~0.05%/s) — keep re-anchoring to `now` so the instant leap
        # doesn't poison the rate. (A fresh stage has start_pct=0 → advanced=pct → identical to
        # the old formula; only a resume makes start_pct>0.)
        if info.get("stage") == "topaz" and advanced > 0 and elapsed > 0 and advanced / elapsed > 0.5:
            self._progress_start = now
            self._progress_start_pct = pct
            elapsed, advanced = 0.0, 0.0
        # CONTENTION-AWARE ETA: topaz shares the M3 Max's power envelope with the finisher's remux, so
        # it SPEEDS UP the moment that remux ends (and slows when one starts). Re-anchor the rate window
        # on that transition so the ETA tracks the NEW rate instead of averaging across both regimes.
        if info.get("stage") == "topaz":
            remux_on = ((self.state.get("finishing") or {}).get("stage") == "remux")
            if remux_on != self._run_contended:
                self._run_contended = remux_on
                self._progress_start, self._progress_start_pct = now, pct
                elapsed, advanced = 0.0, 0.0
        if advanced > 0 and elapsed > 8:        # let a few seconds of real progress accrue first
            e_self = elapsed * (100 - pct) / advanced
            # SYMMETRIC correction (see engine/eta.py): each job speeds up when the other ends,
            # so whichever would finish SECOND spans two regimes. Usually that is the remux and
            # topaz needs no correction — but near the end of a long remux the roles swap, and
            # then topaz's own estimate is the one extrapolating the wrong regime.
            if self._run_contended:
                other = (self.state.get("finishing") or {}).get("eta_secs")
                e_self = eta_math.two_phase_eta(e_self, other, eta_math.clamp_k(self._eta_k()))
            info["eta_secs"] = e_self
            # Per-SEGMENT eta (topaz): the same windowed rate applied to the current segment's
            # remainder. The UI shows it only for a long segment (see seg_secs below), where the
            # stage-level eta alone reads as "hours away" with no sense of near-term motion.
            rem = info.get("seg_rem_pct")
            if rem is not None:
                info["seg_eta_secs"] = elapsed * rem / advanced
        # This segment's PROJECTED TOTAL = time already spent in it + what it has left. The UI
        # gates the per-segment countdown on this rather than on the remaining time, so the
        # number doesn't vanish just as the segment finishes; and on the segment ITSELF rather
        # than a projected average, so one slow segment is judged on its own.
        # Derived from the segment's OWN SPAN rather than a wall clock: `notches` already carries
        # every boundary as a fraction of the stage, so the current segment's width is exactly
        # notches[sd] - notches[sd-1]. Span / rate is its projected total no matter WHEN we
        # started watching -- which is what a wall-clock anchor could not do, since a segment
        # resumed mid-way (a deploy, a power blip) restarted the clock and under-counted by
        # however much had already run.
        if advanced > 0 and elapsed > 8:
            sd, notches = info.get("seg_done"), info.get("notches")
            if sd is not None and notches:
                lo = notches[sd - 1] if sd > 0 else 0.0
                hi = notches[sd] if sd < len(notches) else 1.0
                span_pct = max(0.0, (hi - lo)) * 100.0
                if span_pct > 0:
                    info["seg_secs"] = span_pct * (elapsed / advanced)
        self._publish_elapsed(info)
        self.state["progress"] = info
        self._show_slot_wait(info)

    def _publish_elapsed(self, info):
        """The stage's accumulated real time (survives stop / pause / restart) into `info`, with
        a checkpoint to disk at most every 30 s so a hard crash loses at most that much."""
        if self._elapsed_anchor is not None:    # accumulated real time in THIS stage of THIS item
            info["elapsed_secs"] = self._elapsed_value()
            mono = time.monotonic()
            if mono - self._elapsed_last_save > 30:     # checkpoint so a hard crash loses at most ~30s
                with _ELAPSED_LOCK:
                    m = _elapsed_map(); m[self._elapsed_key] = round(info["elapsed_secs"], 1); _elapsed_write(m)
                self._elapsed_last_save = mono

    # ---- native DV: the 'dvnative' card's progress, timed by chunk --------------------------

    def _native_set_progress(self, info, *, tick=False):
        """The 'dvnative' stage's progress (nativelane.run_analysis -> _set_progress): one call
        per finished Topaz chunk, minutes apart, and on a resume a burst of replays of the
        chunks measured before. The generic pct extrapolation would re-anchor on every one of
        them (a > 30 s gap) and never show an ETA, so eta.ChunkClock — per item, kept across
        attempts — times the LIVE chunks only and gives eta_secs / seg_eta_secs / seg_secs the
        way the Topaz card has them. `tick` = the heartbeat between boundaries
        (_native_progress_ticker): the last real callback re-published with the countdown,
        stopwatch and pct moved on, the pct interpolated inside the chunk by the measured rate
        and never past the chunk's own end (only a real boundary crosses it). The app decodes
        pct as an integer, so it stays one."""
        with self._dvn_lock:
            now = time.time()
            if not tick:
                ep = info.get("ep")
                if self._dvn_clock is None or self._dvn_ep != ep:
                    self._dvn_ep, self._dvn_clock = ep, eta_math.ChunkClock()
                self._dvn_clock.observe(info.get("seg_done"), info.get("notches"), now)
                self._dvn_last = dict(info)
            elif self._dvn_last is None or self._dvn_clock is None:
                return
            out = dict(self._dvn_last)
            est = self._dvn_clock.estimate(now)
            out.update(est)
            if est and est.get("seg_secs"):
                try:
                    ends = [float(x) for x in out.get("notches") or []]
                    done = int(out.get("seg_done") or 0)
                    lo = ends[done - 1] if done > 0 else 0.0
                    hi = ends[done]
                    spent = max(0.0, est["seg_secs"] - est["seg_eta_secs"])
                    frac = min(1.0, spent / est["seg_secs"])
                    base = int(out.get("pct") or 0)
                    cap = int(round(hi * 100.0)) - 1          # never the next boundary's own pct
                    out["pct"] = max(base, min(cap, int((lo + frac * (hi - lo)) * 100.0)))
                    if out.get("stage_idx") == 0 and "stage_pct" in out:
                        out["stage_pct"] = float(out["pct"])    # Stage A IS the measured span
                except (TypeError, ValueError, IndexError, ZeroDivisionError):
                    pass
            self._publish_elapsed(out)
            self.state["progress"] = out

    def _native_progress_ticker(self, stop, stage="dvnative"):
        """Heartbeat thread for the 'dvnative' stage (started and joined by _native_slot around
        run_stage): re-publishes its card every NATIVE_PROGRESS_TICK_SECONDS so the countdown,
        stopwatch and pct move inside a chunk. Only while the run thread's progress is still a
        'dvnative' one; it never raises. stage='dvrender' does the same for the native render's
        card (_process runs it), whose analysis also reports only at range boundaries."""
        setter = self._render_set_progress if stage == "dvrender" else self._native_set_progress
        while not stop.wait(NATIVE_PROGRESS_TICK_SECONDS):
            try:
                cur = self.state.get("progress")
                if isinstance(cur, dict) and cur.get("stage") == stage:
                    setter(cur, tick=True)
            except Exception:  # noqa: BLE001 — a display refresh must never cost the stage
                pass

    # ---- the native render: the 'dvrender' card's progress, timed by phase --------------------

    def _render_set_progress(self, info, *, tick=False):
        """The 'dvrender' stage's progress (nativerender.render via stages._dvrender ->
        _set_progress): an analysis that reports once per finished range (and replays the ranges
        measured before on a resume), then an encode that reports every poll and may start over
        (the peak loop), then a short finish. eta.RenderClock — per item, kept across attempts —
        times each phase on its own and gives eta_secs. `tick` = the heartbeat between analysis
        boundaries (_native_progress_ticker): the last real dict re-published with the countdown
        and stopwatch moved on. The app decodes pct as an INTEGER (nativerender reports tenths),
        so the published pct is a whole number."""
        with self._dvr_lock:
            now = time.time()
            if not tick:
                ep = info.get("ep")
                if self._dvr_clock is None or self._dvr_ep != ep:
                    self._dvr_ep, self._dvr_clock = ep, eta_math.RenderClock()
                self._dvr_clock.observe(info, now)
                self._dvr_last = dict(info)
            elif self._dvr_last is None or self._dvr_clock is None:
                return
            out = dict(self._dvr_last)
            out.update(self._dvr_clock.estimate(now))
            try:
                out["pct"] = int(float(out.get("pct") or 0))
            except (TypeError, ValueError):
                out["pct"] = 0
            self._publish_elapsed(out)
            self.state["progress"] = out

    def _show_slot_wait(self, info):
        """A pipeline transfer waiting for the shared NAS transfer slot says so on the run line
        ("S04E07: download — waiting for another app's NAS transfer to finish"), and stops saying
        so the moment it has it."""
        msg = self.state.get("message") or ""
        base = msg.split(" — waiting for another", 1)[0]
        wait = (info or {}).get("waiting")
        self.state["message"] = "%s — %s" % (base, wait) if wait else base

    def _start_caffeinate(self):
        """Keep the display + system awake for the WHOLE run: -u wakes the display now, -d
        blocks display sleep + the screensaver, -i blocks idle system sleep (the auto-dimmer
        takes the backlight down instead). Held until disable(). This is the built-in
        equivalent of Amphetamine."""
        self._stop_caffeinate()
        try:
            # -w: caffeinate exits with THIS process. A relaunch (deploy-now, a quit, a crash)
            # never ran _stop_caffeinate, and each one left its caffeinate holding the Mac
            # awake for good — 91 of them were found 2026-10-19, idle runs included.
            self._caffeinate = subprocess.Popen(["caffeinate", "-d", "-i", "-u",
                                                  "-w", str(os.getpid())],
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            logbook.exception("caffeinate", e)
            self._caffeinate = None
        self._lid_sync()

    def _stop_caffeinate(self):
        if self._caffeinate:
            try: self._caffeinate.terminate()
            except Exception: pass
            self._caffeinate = None
        self._lid_sync()

    def _lid_sync(self):
        """LID CLOSED, STILL RUNNING (user-dictated 2026-10-19: "make it so it doesn't make the
        mac sleep when the pipeline is activated with power"): while activated and holding the
        Mac awake, a closed lid does not sleep it — on AC only, on a Mac with a lid, once the
        one-time permission is in place (lidsleep.py; Setup shows the command). Released with
        caffeinate, on battery (by lidsleep's own guard too) and when the engine dies. Logs
        only a change. Never raises: keeping the lid awake must never cost the run."""
        want = bool(self._enabled and self._caffeinate is not None)
        try:
            import lidsleep
            held, why = lidsleep.reconcile(want)
        except Exception as e:  # noqa: BLE001
            held, why = False, f"failed ({e.__class__.__name__})"
        state = (held, why)
        if state != getattr(self, "_lid_state", None):
            self._lid_state = state
            msg = {"held": "lid closed: the Mac stays awake while activated on mains power",
                   "released": "lid closed: the Mac sleeps again",
                   "needs permission": "lid closed: the Mac would still sleep — Settings → "
                                       "Setup → Applications & hardware has the one-time "
                                       "permission"}.get(why)
            if msg:
                logbook.event(msg)
        self.state["lid_awake"] = held

    def hold_awake(self, seconds: float, why: str = "") -> float:
        """Keep the Mac awake for `seconds` even though the run has stopped.

        A Deactivate from the WEB UI is REMOTE by definition, and a sleeping laptop cannot
        be reached over the tailnet — so deactivating remotely would otherwise be a one-way
        door with no way to change your mind (user-dictated 2026-08-18). Honoured only while
        the machine is fit to run anyway (mains power, or a desktop Mac): on battery the
        right answer is to let it sleep rather than drain it with nobody there.

        Returns the unix time the hold expires, or 0.0 when refused.
        """
        if seconds <= 0 or self._power_ok()[0] != "run":
            return 0.0
        self._awake_until = max(self._awake_until, time.time() + float(seconds))
        if self._caffeinate is None:
            self._start_caffeinate()
        self._ensure("awake_hold", self._awake_hold)
        logbook.event(f"screen held awake for {int(seconds // 60)} min"
                      + (f" — {why}" if why else ""))
        return self._awake_until

    def _awake_hold(self):
        """Release the screen when the grace expires — or hand it straight back to a re-arm."""
        while True:
            left = self._awake_until - time.time()
            if left <= 0:
                break
            if self._enabled:
                return                       # re-armed in time: the run owns caffeinate again
            if self._power_ok()[0] != "run":
                break                        # power went away — stop holding it awake
            time.sleep(min(15.0, max(1.0, left)))
        self._awake_until = 0.0
        if not self._enabled:
            self._stop_caffeinate()
            logbook.event("awake hold expired — the Mac may sleep now")

    # ---- control ----
    def skip_current(self, source_basename: str) -> bool:
        """Abort the in-flight item if it IS this source (a deleted YouTube video must not
        keep encoding). The loop then re-picks; a deleted/done video is never served again.
        Returns True if an abort was issued."""
        cur = self.state.get("current") or {}
        if source_basename and (cur.get("name") or "") == source_basename:
            self._abort.set()
            return True
        return False

    def abandon_series(self, show: str) -> dict:
        """The user swapped this show OUT of its slot — stop working on it ENTIRELY.

        Changing the slot only redirected what the RUN thread picked NEXT; the finisher
        kept grinding through the old show's ~1 h remux (and its durable work-list would
        re-queue it after any restart), so "switch shows" didn't actually switch
        (user-caught 2026-08-01). This drops the whole show: the in-flight run item, every
        item queued behind the finisher, the durable entries, and any lane mid-remux.

        Work already UPLOADED is untouched — only unfinished work is discarded. Scratch
        files are swept a few seconds later, once the aborted encoders have actually died."""
        result = {"show": show, "aborted_run": False, "aborted_finisher": False, "dropped": []}
        if not show:
            return result
        sweep = []                      # source basenames whose scratch files to discard

        # --- the RUN thread's in-flight item -------------------------------------------
        cp = self._current_paths
        if cp is not None and not cp.movie and not cp.youtube and cp.series == show:
            self._abort.set()           # kills the live download/topaz/DV step within ~0.5 s
            sweep.append(cp.source_basename)
            result["aborted_run"] = True

        # --- the finisher: queued items + the durable work-list -------------------------
        with self._finisher_lock:
            keep = []
            while True:
                try:
                    p = self._finish_q.get_nowait()
                except queue.Empty:
                    break
                (keep if (p.movie or p.youtube or p.series != show) else result["dropped"]).append(p)
            for p in keep:
                self._finish_q.put(p)
            # A TV skip-key is just the episode number (_skip_key -> p.ep), so two shows'
            # "S01E01" COLLIDE. Only release a key no surviving item still needs, or
            # abandoning one show would un-track another show's same-numbered episode.
            keep_keys = {self._skip_key(p) for p in keep}
            for p in result["dropped"]:
                k = self._skip_key(p)
                if k not in keep_keys:
                    for st in (self._in_finisher, self._in_finisher_movies,
                               self._gate_deferred, self._parked):
                        st.discard(k)
                    self._fail_counts.pop(self._skip_key(p), None)
                sweep.append(p.source_basename)
            gone = [cid for cid, d in self._finisher_persisted.items()
                    if d.get("kind") == "episode" and d.get("series") == show]
            for cid in gone:            # durable list, or _finisher_reconcile re-queues it
                self._finisher_persisted.pop(cid, None)
            if gone:
                self._save_finisher_persisted_locked()

        # --- a lane MID-remux/upload for this show --------------------------------------
        for key in ("finishing", "finishing2"):
            lane = self.state.get(key) or {}
            if lane.get("series") == show and not lane.get("movie") and not lane.get("youtube"):
                self._finish_abort.set()        # the x265/upload stops within seconds
                if lane.get("source"):
                    sweep.append(lane["source"])
                result["aborted_finisher"] = True

        result["dropped"] = [p.ep for p in result["dropped"]]
        if sweep:
            # DELAYED: an aborted ffmpeg/x265 needs a moment to exit, and discard_workfiles
            # deliberately refuses to touch whatever state['current'] still points at.
            def _sweep_later(names):
                time.sleep(8)
                for n in names:
                    try: discard_workfiles(n)
                    except Exception: pass
            threading.Thread(target=_sweep_later, args=(list(dict.fromkeys(sweep)),),
                             daemon=True).start()
        if result["aborted_run"] or result["aborted_finisher"] or result["dropped"]:
            logbook.event(f"abandoned {show}: run={result['aborted_run']} "
                          f"finisher={result['aborted_finisher']} dropped={result['dropped']}")
        return result

    def abandon_movie(self, name: str) -> dict:
        """The user cancelled a MOVIE — including one already IN the pipeline
        (user-dictated 2026-08-06). Mirror of abandon_series, keyed on the movie's source
        basename (its skip-key): abort the in-flight run item, drop finisher-queued
        entries and the durable work-list entry, abort a lane mid-remux/upload, and sweep
        the scratch once the aborted encoders have died. Queue membership
        (movies.remove_selected) is the CALLER's job — this only stops the work. Anything
        already uploaded is untouched."""
        result = {"movie": name, "aborted_run": False, "aborted_finisher": False, "dropped": 0}
        if not name:
            return result
        sweep = []

        # --- the RUN thread's in-flight item -------------------------------------------
        cp = self._current_paths
        if cp is not None and cp.movie and cp.source_basename == name:
            self._abort.set()           # kills the live download/topaz/DV step within ~0.5 s
            sweep.append(cp.source_basename)
            result["aborted_run"] = True

        # --- the finisher: queued items + the durable work-list -------------------------
        with self._finisher_lock:
            keep, dropped = [], []
            while True:
                try:
                    p = self._finish_q.get_nowait()
                except queue.Empty:
                    break
                (dropped if (p.movie and p.source_basename == name) else keep).append(p)
            for p in keep:
                self._finish_q.put(p)
            keep_keys = {self._skip_key(p) for p in keep}
            for p in dropped:
                k = self._skip_key(p)
                if k not in keep_keys:
                    for st in (self._in_finisher, self._in_finisher_movies,
                               self._gate_deferred, self._parked):
                        st.discard(k)
                    self._fail_counts.pop(k, None)
                sweep.append(p.source_basename)
            result["dropped"] = len(dropped)
            gone = [cid for cid, d in self._finisher_persisted.items()
                    if d.get("kind") == "movie" and d.get("source_basename") == name]
            for cid in gone:            # durable list, or _finisher_reconcile re-queues it
                self._finisher_persisted.pop(cid, None)
            if gone:
                self._save_finisher_persisted_locked()

        # --- a lane MID-remux/upload for this movie -------------------------------------
        for key in ("finishing", "finishing2"):
            lane = self.state.get(key) or {}
            if lane.get("movie") and lane.get("source") == name:
                self._finish_abort.set()        # the x265/upload stops within seconds
                sweep.append(name)
                result["aborted_finisher"] = True

        if sweep:
            # DELAYED, like abandon_series: the aborted ffmpeg/x265 needs a moment to exit,
            # and discard_workfiles refuses whatever state['current'] still points at.
            def _sweep_later(names):
                time.sleep(8)
                for n in names:
                    try: discard_workfiles(n)
                    except Exception: pass
            threading.Thread(target=_sweep_later, args=(list(dict.fromkeys(sweep)),),
                             daemon=True).start()
        if result["aborted_run"] or result["aborted_finisher"] or result["dropped"]:
            logbook.event(f"cancelled movie {name}: run={result['aborted_run']} "
                          f"finisher={result['aborted_finisher']} dropped={result['dropped']}")
        return result


    def _load_refused(self) -> dict:
        """The durable permanent-refusal book (REFUSED_FILE): skip-key -> reason.
        Unreadable/absent/malformed → empty (the item would just be re-probed and re-refused)."""
        try:
            with open(REFUSED_FILE) as f:
                book = json.load(f)
            return book if isinstance(book, dict) else {}
        except Exception:
            return {}

    def _save_refused(self):
        """Atomic tmp+rename, like _save_cadence. Ring-capped so abandoned shows' stale
        entries can never grow the file unbounded (they are harmless while present — a key
        matches nothing once the item leaves the queue)."""
        try:
            if len(self._refused) > REFUSED_KEEP:          # ring: drop the oldest insertions
                for k in list(self._refused)[:len(self._refused) - REFUSED_KEEP]:
                    self._refused.pop(k, None)
            os.makedirs(os.path.dirname(REFUSED_FILE), exist_ok=True)
            tmp = REFUSED_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self._refused, f)
            os.replace(tmp, REFUSED_FILE)
        except OSError:
            pass

    def _load_cadence(self) -> dict:
        try:
            with open(CADENCE_FILE) as f:
                d = json.load(f)
            return {"tv_since_yt": max(0, int(d.get("tv_since_yt", 0))),
                    "yt_in_burst": max(0, int(d.get("yt_in_burst", 0) or 0)),
                    "advanced": [str(x) for x in d.get("advanced", [])]}
        except (OSError, ValueError, TypeError):
            return {"tv_since_yt": 0, "yt_in_burst": 0, "advanced": []}

    def _save_cadence(self):
        """Persist the scheduling history counters (atomic tmp+rename) — call after every
        mutation of _tv_since_yt so relaunches and re-arms can't reset it."""
        try:
            os.makedirs(os.path.dirname(CADENCE_FILE), exist_ok=True)
            tmp = CADENCE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"tv_since_yt": self._tv_since_yt,
                           "yt_in_burst": self._yt_in_burst,
                           "advanced": sorted(self._cadence_advanced)}, f)
            os.replace(tmp, CADENCE_FILE)
        except OSError:
            pass

    # ---- DURABLE finisher work-list (resume a mid-remux item across deactivate/relaunch) -------
    # The finisher's _finish_q / _in_finisher are in-memory. Recorded here at hand-off and cleared
    # only at a TERMINAL state (uploaded, or parked), an item survives a deactivate/relaunch that
    # struck mid-remux — before a segment save state — so _finisher_reconcile re-queues it onto the
    # finisher thread and it resumes CONCURRENTLY with the run thread's next topaz.

    @staticmethod
    def _finisher_descriptor(p: EpisodePaths) -> dict:
        """The minimal, FTP-free identity needed to rebuild an EpisodePaths on resume. For episodes
        we store the resolved nas_tv_root (recovered from p.nas_dir) so reconstruction never has to
        re-list the NAS to find the show's volume. cfr_ext preserves apply_container's choice of the
        CFR's container (MKV for lossless audio / bitmap subs, else MP4); final_ext the master's —
        .mkv, or '.mp4' for a legacy master adopted across the switch to Matroska (2026-10-18).
        container_ext repeats cfr_ext for a reader that predates the split."""
        ext = os.path.splitext(p.source_cfr)[1] or ".mp4"     # apply_container already locked this
        fext = os.path.splitext(p.final)[1] or MASTER_EXT
        if p.youtube:
            return {"kind": "youtube", "ep": p.ep, "channel": p.series,
                    "video_path": p.nas_source, "title": p.title, "container_ext": ext,
                    "cfr_ext": ext, "final_ext": fext}
        if p.movie:
            d = {"kind": "movie", "ep": p.ep, "source_basename": p.source_basename,
                 "nas_dir": p.nas_dir, "title": p.title, "container_ext": ext,
                 "cfr_ext": ext, "final_ext": fext}
            if p.combine:
                # the flag only — the VERDICT stays in the companions book (single source of
                # truth); a reconstruct with the book missing parks rather than guessing
                d["combine"] = True
            return d
        # nas_dir is persisted VERBATIM (like movies) — it is the ground truth of where the
        # source actually sits. Reverse-engineering a root from it assumed season dirs are
        # named `SNN`, but real libraries carry "Lost (2004) S02" and the like; the failed
        # match silently fell back to the DEFAULT root, and the resumed item then uploaded
        # into a path that doesn't exist (553, live-caught 2026-08-05). nas_tv_root stays
        # for reading legacy descriptors.
        tail = f"/{p.series}/S{p.ep[1:3]}"
        nas_tv_root = p.nas_dir[:-len(tail)] if p.nas_dir.endswith(tail) else transfer.NAS_FTP_TV_ROOT
        return {"kind": "episode", "ep": p.ep, "series": p.series, "source_basename": p.source_basename,
                "nas_tv_root": nas_tv_root, "nas_dir": p.nas_dir, "container_ext": ext,
                "cfr_ext": ext, "final_ext": fext}

    @staticmethod
    def _desc_skip_key(d: dict) -> str:
        """The selection skip-key a descriptor maps to — MIRRORS _skip_key(p): movies key on
        the basename-with-extension, YouTube on the stem, TV on show+episode."""
        if d.get("kind") == "movie":
            return d.get("source_basename")
        if d.get("kind") == "youtube":
            return d.get("ep")
        return f"{d.get('series')}{Orchestrator.TV_KEY_SEP}{d.get('ep')}"

    @classmethod
    def _desc_cid(cls, d: dict) -> str:
        """A kind-scoped id so a movie basename can never collide with an episode's 'S06E07'."""
        return str(d.get("kind")) + "|" + str(cls._desc_skip_key(d))

    def _finisher_reconstruct(self, d: dict) -> EpisodePaths | None:
        try:
            k = d.get("kind")
            if k == "youtube":
                p = youtube_paths(d["channel"], d["video_path"], d.get("title"))
            elif k == "movie":
                p = movie_paths(d["source_basename"], d["nas_dir"], d.get("title"),
                                combine=bool(d.get("combine")))
            elif k == "episode":
                p = episode_paths(d["series"], d["ep"], d["source_basename"],
                                  nas_tv_root=d.get("nas_tv_root"))
                # The persisted nas_dir is the TRUTH. episode_paths consults the
                # episode-dir book first, but that book is cold in a fresh process, so
                # reconstruction falls back to synthesizing root/<show>/SNN — wrong for
                # any show whose season folders aren't literally `SNN`. Repath BEFORE the
                # container relabel below (it rebuilds nas_final from nas_dir).
                nd = d.get("nas_dir")
                if nd and nd != p.nas_dir:
                    p.nas_dir = nd
                    p.nas_source = nd.rstrip("/") + "/" + p.source_basename
                    p.nas_final = nd.rstrip("/") + "/" + os.path.basename(p.nas_final)
            else:
                return None
        except Exception:
            return None
        # Restore the CFR container the run thread chose (MKV for lossless audio / bitmap subs, else
        # MP4): the constructors default to _cfr.mp4, and a resumed remux must find the CFR on disk
        # (its audio is the master's). Prefer the persisted ext — cfr_ext, or a pre-split
        # descriptor's container_ext, which named the CFR's container too; fall back to re-probing
        # the on-disk source (present for any non-terminal item). The master is .mkv either way.
        ext = d.get("cfr_ext") or d.get("container_ext")
        if ext:
            relabel_container(p, ext)
        else:
            p = apply_container(p)
        carry_over_legacy(p)
        return p

    def _load_finisher_persisted(self) -> dict:
        """{cid: descriptor} from FINISHER_FILE; missing/corrupt → empty (a lost work-list just
        falls back to the run thread eventually re-handing the item off — never a crash)."""
        try:
            with open(FINISHER_FILE) as f:
                items = json.load(f)
            out = {}
            for d in items or []:
                if isinstance(d, dict) and d.get("kind") and self._desc_skip_key(d):
                    out[self._desc_cid(d)] = d
            return out
        except (OSError, ValueError, TypeError):
            return {}

    def _save_finisher_persisted_locked(self):
        """Atomic tmp+rename write of the durable work-list. Caller MUST hold _finisher_lock."""
        try:
            os.makedirs(os.path.dirname(FINISHER_FILE), exist_ok=True)
            tmp = FINISHER_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(list(self._finisher_persisted.values()), f)
            os.replace(tmp, FINISHER_FILE)
        except OSError:
            pass

    def _finisher_persist_remove(self, p: EpisodePaths):
        """Drop an item from the durable work-list — a TERMINAL transition only (uploaded / parked)."""
        with self._finisher_lock:
            if self._finisher_persisted.pop(self._desc_cid(self._finisher_descriptor(p)), None) is not None:
                self._save_finisher_persisted_locked()

    def _finisher_persisted_keys(self) -> set:
        with self._finisher_lock:
            return {self._desc_skip_key(d) for d in self._finisher_persisted.values()}

    def finisher_views(self) -> list:
        """The finisher-owned items as up-next-shaped dicts (kind/ep/name), so the dashboard's
        up_next can EXCLUDE them from the queue: their remux/upload hasn't put a DV master on the
        NAS yet, so they still look 'remaining', but they're committed to the pipeline. Built from
        the DURABLE work-list (kind-tagged, survives a relaunch)."""
        with self._finisher_lock:
            descs = list(self._finisher_persisted.values())
        out = []
        for d in descs:
            k = d.get("kind")
            if k == "movie":
                out.append({"kind": "movie", "name": d.get("source_basename"),
                            "title": transfer.display_name(d.get("title") or d.get("source_basename") or "")})
            elif k == "youtube":
                out.append({"kind": "youtube", "channel": d.get("channel"),
                            "name": os.path.basename(d.get("video_path") or ""),
                            "title": transfer.display_name(d.get("title") or "")})
            else:
                out.append({"kind": "episode", "ep": d.get("ep"), "series": d.get("series"),
                            "source_name": transfer.display_name(d.get("source_basename") or "")})
        return out

    def _finisher_reconcile(self):
        """Re-queue every durable finisher item that isn't currently owned (in-flight or queued) onto
        the finisher thread. Idempotent — an already-done item just fast-paths through stage_done and
        self-removes. Called synchronously at enable() (BEFORE the run thread starts, so selection
        already excludes these keys) and on the finisher's idle tick (self-heals the narrow
        disable→enable discard race)."""
        with self._finisher_lock:
            pending = [d for d in self._finisher_persisted.values()
                       if self._desc_skip_key(d) not in self._in_finisher]
        for d in pending:
            p = self._finisher_reconstruct(d)
            if p is None:
                continue
            key = self._skip_key(p)
            # A NATIVE item still holds its chunks (kept through its remux), so its movie-sized
            # flag can be re-measured exactly as _hand_to_finisher measured it — without this a
            # relaunch dropped it, and the overlap gate's drain exemption applied to a ~190 GiB
            # working set. A rendered item's segdir is long gone: nothing to measure, as before;
            # nor is there anything for a native item whose master already passed ('encoded').
            native = _native_holds_chunks(p)
            big = bool(p.movie) or (native and self._topaz_working_bytes(p) > MOVIE_SIZED_BYTES)
            with self._finisher_lock:
                if key in self._in_finisher:      # another thread claimed it between the snapshot and now
                    continue
                self._in_finisher.add(key)
                if big:
                    self._in_finisher_movies.add(key)
                if native:
                    self._native_fin[key] = p.segdir
            self._finish_q.put(p)
            logbook.event(f"finisher resume: {transfer.display_name(p.ep)} re-queued "
                          f"(remux/upload continues on the finisher)")

    def _ensure(self, name, target):
        """(Re)start a daemon worker if it isn't alive. The old code started the helpers
        ONLY when the run thread was dead, so a disable→enable (or a helper that exited)
        could leave the run armed with no watchdog/dimmer/power-monitor — or no run loop."""
        t = self._threads.get(name)
        if not (t and t.is_alive()):
            t = threading.Thread(target=target, daemon=True, name=name)
            self._threads[name] = t
            t.start()

    def enable(self):
        with self._lock:
            self._enabled = True
            self._abort.clear()
            self._drain_baseline = None        # fresh run: never inherit a stale drain baseline
            self._parked.clear()               # a manual Start retries everything, incl. parked eps
            self._parked_kept.clear()          # ...whose kept chunks are then that item's again
            self._parked_room.clear()
            self._held_cache = (0.0, 0.0)
            self._fail_counts.clear()
            self._gate_deferred.clear()
            self._yt_refresh_at = 0.0           # fresh run: re-scan staging + refresh popular sets at once
            self._yt_meta_done = False
            # _tv_since_yt deliberately NOT reset — it's processing HISTORY
            # (see CADENCE_FILE); resetting them on every re-arm starved the YouTube cadence.
            self._start_caffeinate()           # display + system awake for the whole run
            msg = "started — running until you stop it"   # no auto-stop; ends only on a manual stop
            self.state.update(enabled=True, ended_reason=None, message=msg)
            logbook.event(msg)
            self._plex_abort.clear(); self._plex_errs = 0    # fresh run: re-probe Plex from scratch
            # Auto-dimmer: backlight → 0 after 'dim_after_minutes' idle (0 = Off). It does NOT restore on
            # activity (that felt unreliable) — the user taps the brightness key; we only restore on stop.
            self._finish_abort.clear()
            self._extend_active.clear()        # fresh run: never inherit a stale outpainting hold
            self._resume_remuxes()             # nor a stale SIGSTOP from a previous run
            self.state["finishing"] = None
            # RESUME BOTH: re-queue any item whose remux was interrupted mid-flight (durable work-list)
            # onto the finisher BEFORE the run thread starts, so selection already excludes it and the
            # remux resumes in parallel with the next topaz — instead of the item being forgotten.
            self._finisher_reconcile()
            for name, target in (("run", self._run), ("finisher", self._finisher),
                                 ("finisher2", self._finisher2),   # 2nd remux lane (backlog-drain only)
                                 ("power_monitor", self._power_monitor), ("dimmer", self._dimmer),
                                 ("prefetch", self._prefetch), ("plex_monitor", self._plex_monitor),
                                 ("priority_locator", self._priority_locator),
                                 ("scratch_reaper", self._scratch_reaper)):
                self._ensure(name, target)
        # The Dolby Vision profile 7 -> 8.1 lane runs BESIDE the pipeline for as long as the run is
        # on: it needs no GPU and takes no turn from an episode, only transfers and a remux
        # (dvlane.py). Outside the lock — starting it touches only its own threads.
        try:
            import dvlane
            dvlane.LANE.use_cache(scratch.default_scratch, self._evict_prefetch)
            dvlane.LANE.leave_room(lambda: self._movie_room_gb() * 1024 ** 3)
            dvlane.LANE.start()
        except Exception as e:  # noqa: BLE001 — the lane must never keep the pipeline from starting
            logbook.exception("dv lane start", e)

    def disable(self, reason="disabled by user", keep_awake_secs=0):
        with self._lock:
            self._enabled = False
            self._abort.set()
            self._finish_abort.set()           # the finisher's in-flight remux/upload stops too
            self._extend_active.clear()        # never leave the remux lanes held by a dead run
            self._resume_remuxes()             # ...nor frozen by one
            self.state.update(enabled=False, ended_reason=reason)
        try:
            import dvlane
            dvlane.LANE.stop()                 # its transfers resume from their bytes next run
        except Exception:  # noqa: BLE001
            pass
        # Caffeinate is released OUTSIDE the lock: a remote Deactivate asks us to keep the
        # display alive a while longer so it can still be re-armed from away, and taking
        # that decision here (rather than unconditionally dropping it above) is what makes
        # the hold possible at all.
        if not (keep_awake_secs and self.hold_awake(keep_awake_secs,
                                                    "deactivated remotely")):
            self._stop_caffeinate()            # let the display sleep again
        try:
            import topaz
            topaz.terminate_all()              # kill any in-flight encode at once (don't orphan it)
        except Exception:
            pass
        logbook.event(f"stopped — {reason}")


    def snapshot(self) -> dict:
        d = dict(self.state)
        # Seconds of AWAKE HOLD left after a remote Deactivate — the web UI says so, since a
        # hold you can't see is indistinguishable from the laptop being about to vanish.
        left = self._awake_until - time.time()
        d["awake_hold_secs"] = int(left) if left > 0 else 0
        return d

    # ---- loop ----
    def _power_ok(self):
        """Returns (status, message); status is 'run' or 'pause'. Sufficiency = the POWER
        BRICK, nothing else: on the >= min_adapter_watts (140 W) adapter → run, even if the
        battery dips under load; a lesser brick or battery → full passive pause (the run
        loop also releases caffeinate, so nothing holds the screen awake while waiting)."""
        # A machine with NO BATTERY (Mac mini/Studio/iMac) is mains-powered by definition,
        # and the wattage rule is about a battery draining under load. It also has no
        # AppleSmartBattery, so read_power() reports external_connected=False — without
        # this short-circuit a desktop Mac pauses FOREVER "waiting for the 140 W adapter"
        # and never processes a single episode.
        if not power.has_battery():
            return "run", None
        r = power.read_power()
        if not r.external_connected:
            return "pause", "paused — on battery (waiting for the 140 W adapter)"
        need = self._min_watts()
        w = power.adapter_watts_sustained()   # peak-held per adapter: a 140 W brick that dips
                                              # to 120 and back must not pause a live run
        if (w or 0) >= need:
            return "run", None
        return "pause", (f"paused — {w} W adapter connected, needs {need} W" if w
                         else f"paused — adapter wattage unknown, needs {need} W")

    def _note_power(self, pstatus, pmsg):
        """Publish the power verdict (`_power_paused`, which the prefetcher reads) and LOG each
        change. A pause aborts the stage in flight, and that stage's own line, "aborted (run
        stopped)", read like a crash with no cause. Live 2026-10-03: the lid closed on battery at
        14:48 and the charger came back at 15:51, and the log said neither."""
        was = self._power_paused
        self._power_paused = (pstatus == "pause")
        if self._power_paused and not was:
            logbook.event(pmsg or "paused — insufficient power")
        elif was and not self._power_paused:
            logbook.event(f"resumed — the {self._min_watts()} W adapter is connected")

    def _min_watts(self) -> int:
        try:
            return max(1, int(settings.get_settings().get("min_adapter_watts", 140)))
        except (TypeError, ValueError):
            return 140

    def _retry_seconds(self) -> int:
        return int(settings.get_settings().get("poll_minutes", 30)) * 60

    def _dim_after_secs(self) -> int:
        """Live read of the 'dim after N minutes' setting → seconds. 0 = Off (never dim)."""
        try:
            m = int(settings.get_settings().get("dim_after_minutes", DIM_IDLE_MINUTES_DEFAULT))
        except (TypeError, ValueError):
            m = DIM_IDLE_MINUTES_DEFAULT
        return max(0, m) * 60

    def _dimmer(self):
        """While running + caffeinated, drop the display backlight to 0 once the user has been idle
        past the configured 'dim after N minutes' (panel/power saving on an unattended run). The
        display stays logically ON (caffeinate). Does NOT auto-restore on activity — the screen stays dark and
        the user taps the brightness key to bring it back (native, instant). We only restore when the
        run ends (the `finally`), and step aside if the user raises the brightness themselves. Only
        runs while caffeinated — the loop condition."""
        import brightness
        saved, said = None, None
        try:
            while self._enabled and self._caffeinate is not None:
                cur = brightness.get_brightness()
                # WATCHING SOMETHING IS NOT BEING IDLE. This loop measures HID idle, and
                # watching a video is the one activity with no input at all — sit still for
                # 15 minutes and the screen went dark mid-episode (user-caught 2026-08-22).
                # Every player takes the same PreventUserIdleDisplaySleep assertion macOS
                # itself honours, so reading it means the dimmer never overrides what the
                # system would have allowed anyway.
                holder = brightness.display_awake_holder()
                if holder != said:            # once per change, so the log says WHY it stopped
                    if holder:
                        logbook.event(f"not dimming — {holder} is holding the display awake")
                    elif said:
                        logbook.event(f"{said} released the display — dimming again after "
                                      f"{int(self._dim_after_secs() // 60)} min idle")
                    said = holder
                action = brightness.dim_tick(brightness.idle_seconds(), self._dim_after_secs(),
                                             cur, saved is not None, others_awake=bool(holder))
                if action == "dim":
                    saved = cur
                    brightness.set_brightness(0.0)
                elif action == "restore":            # playback began while we held it dark
                    brightness.set_brightness(saved if saved is not None else 0.6)
                    saved = None
                elif action == "release":            # user raised it themselves → forget our level
                    saved = None
                time.sleep(10)
        finally:
            if saved is not None:                    # run stopped while WE held it dark → restore
                brightness.set_brightness(saved)

    def _power_monitor(self):
        """Watch for the AC being UNPLUGGED while a stage is running. Don't pause
        instantly — announce a live countdown ('unplug_grace_seconds') so a brief
        unplug/re-plug doesn't abort the stage. If still unplugged when it expires,
        abort the stage so the run pauses (it never runs on battery). Reconnecting
        cancels the countdown and restores the stage's message."""
        unplug_since, held_msg, held_hold = None, None, None
        lid_at = 0.0
        while self._enabled:
            time.sleep(2)
            if time.monotonic() - lid_at >= LID_SYNC_SECONDS:
                lid_at = time.monotonic()
                self._lid_sync()            # the cable came back after the guard let go
            fin = self.state.get("finishing") or {}
            any_active = self._stage_active or bool(fin)   # the finisher's stage counts too
            if any_active:
                # sufficiency = the brick: unplugged OR a lesser adapter both count as
                # "no power" for the grace countdown → abort → the run pauses passively.
                # No battery (desktop Mac) = always sufficient. Otherwise this would see
                # external_connected=False, count down, and ABORT every stage it ran.
                sufficient = (not power.has_battery()) or (
                    bool(power.read_power().external_connected)
                    and (power.adapter_watts_sustained() or 0) >= self._min_watts())
            else:
                sufficient = True
            action, unplug_since, remaining = unplug_decision(
                on_ac=sufficient, stage_active=any_active,
                unplug_since=unplug_since, now=time.time(),
                grace=_unplug_grace())     # the same cutoff for every stage, remux included
            if action == "clear":
                if held_msg is not None:
                    self.state["message"] = held_msg
                    self.state["hold"] = held_hold      # restore, don't wipe: the run thread may be
                    held_msg = held_hold = None         # legitimately holding for its own reason
            elif action == "count":
                if held_msg is None:
                    held_msg = self.state.get("message")
                    held_hold = self.state.get("hold")
                self.state["message"] = (f"Insufficient power — pausing in {grace_label(remaining)} "
                                         "unless the 140 W adapter returns")
                self.state["hold"] = {"code": "power-grace", "secs": int(remaining or 0)}
            else:  # pause
                self.state["message"] = "paused — insufficient power (needs the 140 W adapter)"
                self.state["hold"] = {"code": "power"}
                self._abort.set()
                self._finish_abort.set()       # never keep an x265/upload burning battery either
                held_msg = None

    def _plex_started_now(self) -> bool:
        """A FRESH Plex check at the exact moment before a prefetch pull would start — closes the gap
        where a stream began between 2s polls. True if the cached flag is set OR a live check confirms
        playing; a Plex blip (None) falls back to the cached flag (never blocks on a transient)."""
        if not settings.plex_throttle():
            return False                       # Plex throttle off: the prefetcher never stands down
        if self._plex_playing:
            return True
        try:
            import plex
            if plex.is_playing() is True:
                self._plex_playing = True
                self.state["plex_playing"] = True
                self._plex_abort.set()
                return True
        except Exception:
            pass
        return False

    def _plex_monitor(self):
        """FAILSAFE: while any Plex client is streaming, pause the prefetcher's NAS pulls so precache
        I/O can't stutter a live playback. Sets `_plex_playing` (the prefetch-loop gate) + the
        `_plex_abort` event (aborts an in-flight background pull). Robust to a flaky Plex: a couple
        of failed checks HOLD the last state; a sustained outage decays to 'idle' so the prefetcher
        isn't stuck off when Plex is simply down. Naturally inert when no Plex token is configured
        (is_playing → None forever → treated as idle after the grace count)."""
        import plex
        while self._enabled:
            try:
                p = plex.is_playing()
            except Exception:
                p = None
            if p is None:                               # couldn't reach Plex / no token
                self._plex_errs += 1
                if self._plex_errs < 5:
                    self._sleep(2); continue            # transient blip → hold current state
                p = False                               # sustained → assume nobody's streaming
            else:
                self._plex_errs = 0
            # The state reports what is TRUE (the web dashboard shows "Plex: streaming"); the
            # prefetch gate only follows it while the Plex throttle is on (user toggle 2026-09-30).
            gate = bool(p) and settings.plex_throttle()
            self._plex_playing = gate
            self.state["plex_playing"] = bool(p)
            (self._plex_abort.set if gate else self._plex_abort.clear)()
            self._sleep(2)                              # fast poll: an in-flight pull aborts within ~2s

    def _run(self):
        self.state["running"] = True
        try:
            while self._enabled:
                self._abort.clear()          # fresh iteration — consume any mid-stage power abort
                pstatus, pmsg = self._power_ok()
                self._note_power(pstatus, pmsg)                  # let the prefetcher back off too
                if pstatus == "pause":
                    self._stop_caffeinate()                      # don't hold the display/system awake
                    # keep_stage: the item is FROZEN mid-stage, not abandoned. Without it the
                    # pipeline card forgot which item was waiting and lost its percentage.
                    self._hold("power", pmsg, keep_stage=True)   # all night while waiting on power
                    self._sleep(DRAIN_POLL_SECONDS); continue    # re-check soon to resume on recovery
                if self._caffeinate is None:                     # resumed from a power pause → re-hold
                    self._start_caffeinate()
                    # The dimmer thread loops on `_caffeinate is not None`, so every power
                    # pause (>=30s) kills it within one 10s tick — restart it with the
                    # caffeinate or auto-dim AND the "Dim screen after" setting are silently
                    # dead for the rest of the run. _ensure is idempotent (is_alive check).
                    self._ensure("dimmer", self._dimmer)
                if (dmsg := self._low_disk_pause()) is not None:   # not enough room to start an item
                    self._hold("disk", dmsg)
                    self._sleep(DRAIN_POLL_SECONDS); continue
                if self._finisher_backlogged():   # BACKPRESSURE: 2+ items already wait behind the one
                    # the finisher is working — only then does starting another risk stacking working sets
                    fin = self.state.get("finishing") or {}
                    self.state["current"] = None
                    self._hold("backlog",
                        f"holding the next item — finisher backlog ({fin.get('ep') or 'queued'} still finishing)")
                    self._sleep(15); continue
                self._refresh_youtube()                         # pick up whatever youtarr downloaded since
                ep, why = self._next_episode()
                self._movie_pick = ep if getattr(ep, "movie", False) else None   # its room (below)
                if ep is None:
                    self.state["current"] = None                 # nothing processing → header falls back to up-next
                    if why == "unreachable":     # NAS listing came back empty — a blip, not 'done'
                        # Say WHICH it is. An empty listing has two very different causes and
                        # the old blanket "NAS unreachable" sent the user hunting a network
                        # fault while the real problem was a show whose folder yields nothing
                        # (wrong volume cached, renamed/moved on the NAS). Probe the NAS once:
                        # if it answers, name the show instead of blaming the network.
                        msg = self._nas_hold_msg()
                        try:
                            if not transfer.nas_busy() and series.list_series():   # (no slow
                                # login spent on a probe while overloaded — and no folder blame)          # NAS answered → not a network fault
                                shows = ", ".join(self._participants()) or "the selected show"
                                msg = (f"no episodes found for {shows} — check the show's folder "
                                       f"on the NAS (retrying)")
                        except Exception:
                            pass
                        self.state["episode"] = None
                        self._hold("nas", msg)
                        self._sleep(DRAIN_POLL_SECONDS)
                    elif why == "no-series":
                        # A TV show is NOT a prerequisite: with none active, selection still
                        # serves due movies and the YouTube queue (see _next_episode's tail).
                        # This branch is only reached when there is nothing ANYWHERE, so
                        # saying "no series selected" sent people off to add a show when a
                        # movie or a channel would do just as well (user-caught 2026-08-23).
                        self.state["episode"] = None
                        self._hold("empty", "nothing queued — add a TV show, a movie, "
                                            "or a YouTube channel")
                        self._sleep(self._retry_seconds())
                    elif self._gate_deferred:
                        # NOT complete — every remaining item is a fast-path item deferred at
                        # the DV doorstep behind the remux. Calling that "series complete" and
                        # sleeping the poll interval (up to hours) would leave it there long
                        # after the remux ended. Short cadence instead.
                        self.state["episode"] = None
                        self._hold("dv-gate", f"{len(self._gate_deferred)} item(s) wait at the "
                                              "Dolby Vision step for the remux to finish")
                        self._sleep(DRAIN_POLL_SECONDS)
                    else:                        # genuinely complete (incl. all-parked)
                        self.state["episode"] = None
                        self._hold("done", "series complete — nothing left to upscale")
                        self._sleep(self._retry_seconds())
                    continue
                if (wmsg := self._movie_must_wait(ep)) is not None:
                    # A MOVIE has the disk to itself: the previous item finishes completely
                    # (remux, upload, clean-up) before the movie's download and Topaz begin.
                    self.state["current"] = None
                    self._hold("movie-wait", wmsg)
                    self._sleep(DRAIN_POLL_SECONDS); continue
                if (dmsg := self._native_overlap_hold(ep)) is not None:
                    # U2: a native finisher item still holds its chunks — this item starts only
                    # once raw free covers its OWN projected need (the loop-top gate could not
                    # know which item comes next; it kept only the hard minimum).
                    self.state["current"] = None
                    self._hold("disk", dmsg)
                    self._sleep(DRAIN_POLL_SECONDS); continue
                if self._dual_remux_pauses_topaz(ep):
                    # 2 remuxes have the machine — hold fresh Topaz until a lane frees (already-
                    # upscaled items still flow through the DV step to feed the lanes).
                    self.state["current"] = None
                    self._hold("dual-remux", "two remuxes running — Topaz paused until a lane frees")
                    self._sleep(DRAIN_POLL_SECONDS); continue
                self._process(ep)
        except Exception as e:                       # never die silently — leave a trace
            logbook.exception("orchestrator loop", e)
            self.state["ended_reason"] = f"loop crashed: {e.__class__.__name__}: {e}"
        finally:
            self._movie_pick = None                  # no movie on the run: nothing to leave room for
            self.state.update(running=False, stage=None, current=None,
                              stage_active=False, hold=None)
            self.state["message"] = self.state.get("ended_reason") or "stopped"

    def _sleep(self, seconds):
        # interruptible wait (re-check ~every 5s so disable/window changes are quick)
        for _ in range(0, seconds, 5):
            if not self._enabled:
                break
            time.sleep(5)

    def _native_floor_gb(self) -> int:
        """The DV step's disk floor (nativelane.floor_gb): the full MID_ANALYSIS_FLOOR_GB while
        anything in the finisher could be writing to the scratch beside it (a remux, its
        chunks), and ALONE_FLOOR_GB above its own write when the run is alone -- the 150 GiB
        margin is for OTHER work, and refusing a lone render over it only parked the item and
        let the next one's Topaz take the room (2026-12-01). Not running: the full floor."""
        import nativelane as _nl
        if not self._enabled:
            return _nl.MID_ANALYSIS_FLOOR_GB
        if self._in_finisher_keys() or self._finisher_native_segdirs():
            return _nl.MID_ANALYSIS_FLOOR_GB
        return _nl.ALONE_FLOOR_GB

    def room_alerts(self) -> dict:
        """{parked key: {"need_gb", "short_gb"}} for the items skipped this run for lack of room:
        the free space each needs, and how much more the disk must free for it (0: there is
        room now, and the next pick takes it again). The queue shows it on the item's row."""
        free = scratch.physical_free_gb()
        out = {}
        for key, need in list(self._parked_room.items()):
            if key in self._parked:
                short = max(0, int(need) - int(free)) if free is not None else int(need)
                out[key] = {"need_gb": int(need), "short_gb": short}
        return out

    def _release_roomy_parks(self) -> None:
        """Items skipped for lack of room come back by themselves once the disk has the room
        they need -- no Start needed (2026-12-01: parks were for the whole run, so space freed
        by hand did nothing until the next Start). Their kept chunks are theirs again."""
        if not self._parked_room:
            return
        free = scratch.physical_free_gb()
        if free is None:
            return
        for key, need in list(self._parked_room.items()):
            if key in self._parked and free >= int(need):
                self._parked.discard(key)
                self._parked_room.pop(key, None)
                self._parked_kept.pop(key, None)
                self._fail_counts.pop(key, None)
                self._held_cache = (0.0, 0.0)
                logbook.event(f"{key.replace(self.TV_KEY_SEP, ' ')}: room is back ({free} GB free, "
                              f"needs {need}) — back in the queue")
            elif key not in self._parked:
                self._parked_room.pop(key, None)

    PARKED_HELD_TTL = 30.0                     # s parked_held_gb reuses its last walk

    def parked_held_gb(self) -> float:
        """GB of finished Topaz chunks that parked items keep in the scratch for the next Start.
        Nothing else in this run can use that space, so it is NOT the scratch's recyclable
        working set. Live-caught 2026-12-01: two Doctor Who episodes parked at the DV step held
        471 GB, the gate counted it as free, and four more episodes started Topaz on a disk that
        then ran out and were parked one after another. Walks those folders at most every
        PARKED_HELD_TTL s (the app reads this through /api/state)."""
        now = time.monotonic()
        when, held = self._held_cache
        if when and now - when < self.PARKED_HELD_TTL:
            return held
        held = sum(self._dir_gb(d) for key, d in list(self._parked_kept.items())
                   if key in self._parked and os.path.isdir(d))
        self._held_cache = (now, held)
        return held

    def _free_scratch_gb(self):
        # Space left for the project = physical free + what topaz-scratch already holds (its own
        # recyclable working files), so a partially-filled scratch doesn't read as 'no room' --
        # except the finished chunks parked items keep for the next Start (parked_held_gb).
        avail = scratch.available_gb()
        if avail is None:
            return None
        return max(0, int(avail - self.parked_held_gb()))


    @staticmethod
    def _dir_gb(d) -> float:
        try:
            return sum(os.path.getsize(os.path.join(r, f))
                       for r, _dirs, files in os.walk(d) for f in files
                       if os.path.exists(os.path.join(r, f))) / (1024 ** 3)
        except OSError:
            return 0.0

    def _sweep_parked_files(self, p, ep_disp, keep_topaz=False):
        """Delete a PARKED item's local working set. The item is out of the run, so its
        files are pure dead weight — and its topaz segdir would otherwise keep the
        dual-remux gate shut forever. Deliberately does NOT touch anything on the NAS: a
        park is "skip this for now", never "throw the source away". Re-arming clears
        `_parked`, and the item simply re-downloads."""
        import shutil as _shutil
        freed = 0
        # A master finished by the pre-Matroska build is the item's deliverable even when nothing
        # adopted it yet (a park can come before apply_container ever ran with the source on disk)
        adopt_legacy_master(p)
        # A NATIVE item whose master already passed keeps its segdir: no chunks are left in it,
        # only the 'encoded' marker that proves the kept master is this item's Topaz + DV work
        # (without it a re-pick would re-run Topaz for a master already on disk).
        stamp = p.segdir if _native_encoded(p) else None
        if keep_topaz and stamp is None:
            import topaz as _topaz
            try:
                if _topaz.segments_complete(p.segdir):
                    stamp = p.segdir        # finished Topaz output: kept for the next Start
                    logbook.event(f"parked {ep_disp}: keeping its finished Topaz chunks")
            except OSError:
                pass
        if stamp:
            # Held for the next Start, so no other item can use that space: the disk gate must
            # not count it as the scratch's own recyclable files (parked_held_gb).
            self._parked_kept[self._skip_key(p)] = stamp
            self._held_cache = (0.0, 0.0)
        # ...and a native render's books (<dv_render>.dvrender/: its sidecars, RPU and encodes —
        # nativerender.BOOKS_SUFFIX; absent for every item that never rendered natively).
        legacy_master = legacy_master_names(p)[0]     # pre-Matroska name (2026-10-18)
        for d in (p.segdir, str(p.final) + ".remuxsegs", legacy_master + ".remuxsegs",
                  str(p.final) + ".splicesegs",
                  (str(p.source_wide) + ".segments") if getattr(p, "source_wide", "") else "",
                  str(p.dv_render) + ".dvrender"):
            if d and d != stamp and os.path.isdir(d):
                freed += self._dir_gb(d)
                _shutil.rmtree(d, ignore_errors=True)
        # A FINISHED MASTER IS NEVER SWEPT. Parking means "skip this for now", and the
        # master is the deliverable — the one file where hours of topaz, DV and remux
        # are already condensed into ~10 GB that stage_done("remux") will simply reuse on
        # the next attempt. Sweeping it turned a park into "destroy the product": Brokeback
        # Mountain's completed master was deleted at a park whose failures were a NAS
        # outage's, not the item's (live-caught 2026-08-25). Intermediates still sweep —
        # they are the disk-filling leak the sweep exists for.
        keep = set()
        try:
            if stage_done("remux", p):
                keep.add(p.final)
                logbook.event(f"parked {ep_disp}: keeping the finished master "
                              f"({os.path.basename(p.final)}) — only intermediates swept")
        except Exception:
            pass                            # unverifiable master -> old behaviour
        # A legacy .mp4 master that was not adopted (adopt_legacy_master found it unfinished) is
        # an intermediate like any other; an adopted one IS p.final and is kept above.
        for f in list(p.working_files()) + [legacy_master]:
            if f in keep:
                continue
            try:
                if os.path.exists(f):
                    freed += os.path.getsize(f) / (1024 ** 3)
                    os.remove(f)
            except OSError as e:
                logbook.event(f"parked {ep_disp}: could not remove "
                              f"{os.path.basename(f)} ({e.strerror})")
        if freed >= 1:
            logbook.event(f"parked {ep_disp}: swept {freed:.0f} GB of abandoned working files")

    def _park_item(self, p, ep_disp, n, st, last_msg=""):
        """Give up on this item for the run after repeated GENUINE failures: skip it so the series
        keeps moving. A parked YouTube video restarts its cadence (it spent no TV turn). Shared by the
        run thread's and the finisher's fail paths."""
        self._parked.add(self._skip_key(p))
        self._fail_counts.pop(self._skip_key(p), None)
        # Skipped for LACK OF ROOM? Then it says how much it needs (the queue's alert) and comes
        # back by itself once that much is free (_release_roomy_parks).
        try:
            need = room_need_gb(last_msg, st, _projected_item_gb(p), scratch.physical_free_gb())
        except Exception:  # noqa: BLE001 — an alert, never a reason to fail the park
            need = None
        if need:
            self._parked_room[self._skip_key(p)] = int(need)
        else:
            self._parked_room.pop(self._skip_key(p), None)
        # SWEEP THE ABANDONED WORKING SET. Parking stops all work on an item but nothing
        # ever came back for its files: only the cleanup STAGE deletes them, and a parked
        # item never reaches it. So each park leaked its source + CFR + ProRes segdir +
        # render — hundreds of GB — until the disk filled.
        # Best-effort and non-fatal: a file we cannot delete is worth a log line, never a
        # crash in the failure path.
        # A park AT THE DV STEP keeps a complete Topaz segdir: those chunks are hours of upscaling
        # the next Start resumes from (the step's failures are the render's, not the picture's).
        try:
            self._sweep_parked_files(p, ep_disp, keep_topaz=st in ("dv", "dvrender", "dvnative"))
        except Exception as e:
            logbook.exception(f"sweeping parked files for {ep_disp}", e)
        if p.youtube:                     # a parked video SPENT its YouTube turn — restart the cadence
            with self._cadence_lock:      # so the gate doesn't serve another video with no intervening TV
                self._tv_since_yt = 0
                self._save_cadence()
        logbook.failure(f"{p.ep}: parked after {n} failures at {st} — skipping so the "
                        f"series keeps moving (last: {' '.join(str(last_msg).split())[-120:]})")
        self._hold("parked",
            f"{ep_disp} parked after {n} failures at {st} — moving to the next episode",
            fails=n, at=st)

    def _park_permanent(self, p, ep_disp, st, msg):
        """A stage refused this item for a reason that can never heal (msg tagged
        "permanent:" — today: the source is already Dolby Vision and the queue-level
        NAS-manifest exclusion missed it). Unlike _park_item there is no fail-count
        ladder (retries would be pure waste and red-log noise) and the park is DURABLE
        (REFUSED_FILE), so a manual Start doesn't re-attempt it; the dv-manifest cron
        is expected to drop it from the queue for good. One informational logbook line,
        never a red failure. The item's scratch files are freed — nothing can use them."""
        key = self._skip_key(p)
        reason = str(msg).split("permanent:", 1)[-1].strip()
        self._parked.add(key)                 # out of THIS run's selection immediately
        self._fail_counts.pop(key, None)
        self._refused[key] = reason           # ...and out of every future run's
        self._save_refused()
        if p.youtube:                         # spent its turn — same cadence rule as _park_item
            with self._cadence_lock:
                self._tv_since_yt = 0
                self._save_cadence()
        for f in (p.source, p.source_cfr):    # a refused item never continues — free the scratch
            try: os.remove(f)
            except OSError: pass
        logbook.event(f"{p.ep}: skipped for good — {reason} (recorded: a Start won't retry it; "
                      f"the NAS DV manifest will drop it from the queue)")
        self._hold("parked", f"{ep_disp} skipped — {reason}", at=st, permanent=True)


    def _low_disk_pause(self):
        """A pause message if there isn't room to START an item, else None."""
        if self._in_finisher_keys():
            # OVERLAP: an item is finishing in the background (remux/upload). Its topaz ProRes was
            # dropped at hand-off so it's small (~10 GB), but available_gb still counts scratch as
            # reclaimable → gate the next item's start on RAW physical free (after offering the
            # prefetch buffer up) so the next item's own intermediate has guaranteed room. (Since the
            # drop, a finishing MOVIE no longer holds its ProRes, so both demands converge whenever
            # the floor is at or below OVERLAP_MIN_PHYS_GB — i.e. at every shipped default.)
            # A NATIVE DV finisher item is the exception: it keeps its chunks until its remux
            # passes. While one does, U2 ("Allow below 400 GB", user-decided 2026-10-15) replaces
            # the flat need below with the next item's own projected need — asked after selection
            # (_native_overlap_hold); this pre-selection gate keeps only its hard minimum.
            with self._finisher_lock:
                fin_movie = bool(self._in_finisher_movies)
            # ...but never while a MOVIE is finishing: its floor rule below stands (U2 relaxes
            # only the TV overlap need; a movie's working set has never been measured).
            held = [] if fin_movie else self._finisher_native_segdirs()
            if held:
                return self._native_low_disk(held)
            floor = _min_free_gb()
            # A finishing MOVIE gets the full floor; a TV episode's overlap demand is the measured
            # OVERLAP_MIN_PHYS_GB. Both are CAPPED BY the live floor, so lowering the setting on a
            # smaller disk actually lowers this gate instead of pausing the run at a stale 400.
            need = floor if fin_movie else min(OVERLAP_MIN_PHYS_GB, floor)
            self._reclaim_for_pipeline(need_gb=(floor if fin_movie
                                                else min(OVERLAP_MIN_PHYS_GB, floor)))
            phys = scratch.physical_free_gb()
            if phys is not None and phys < need:
                return (f"paused — low disk ({phys} GB) while an item finishes in the background "
                        f"(frees at its cleanup)")
            return None                       # physical headroom confirmed — don't double-gate on
                                              # available_gb (it can't see the finisher's footprint)
        free = self._free_scratch_gb()
        floor = _min_free_gb()
        if free is not None and free < floor:
            return f"paused — low disk: {free} GB free (need ~{floor} GB)"
        return None

    # ---- native DV: chunks a finisher item keeps, and the U2 disk policy around them ----------

    def _finisher_native_segdirs(self, exclude=None) -> list:
        """Segdirs of FINISHER-OWNED native items that still hold their Topaz chunks (a native
        marker on disk, in any state but NATIVE_ENCODED): an item handed off native keeps them
        until its remux passes, then the remux stage deletes them and stamps the marker
        'encoded' (the segdir itself stays, a few MB, until cleanup). Built from _native_fin
        (hand-off + reconcile) pruned against the durable work-list, so a parked or abandoned
        item stops counting the moment it leaves it. Empty — with no disk access at all —
        unless something was handed off native."""
        fin = getattr(self, "_native_fin", None)
        if not fin:
            return []
        with self._finisher_lock:
            owned = {self._desc_skip_key(d) for d in self._finisher_persisted.values()}
            for k in [k for k in fin if k not in owned]:
                del fin[k]
            dirs = list(fin.values())
        skip = os.path.abspath(exclude) if exclude else None
        out = []
        for d in dirs:
            if os.path.abspath(d) != skip and _native_holds_chunks(d):
                out.append(d)
        return out


    def _native_low_disk(self, held) -> str | None:
        """U2 BEFORE selection (the next item is not known yet): only the hard minimum of the
        native overlap need, nativelane.NEXT_ITEM_MIN_GB. _native_overlap_hold asks the item's
        own need once it is picked. A pause message, or None."""
        import nativelane
        need = nativelane.NEXT_ITEM_MIN_GB
        self._reclaim_for_pipeline(need_gb=need)
        phys = scratch.physical_free_gb()
        if phys is not None and phys < need:
            return (f"paused — low disk ({phys} GB) while {len(held)} native item(s) keep their "
                    f"Topaz chunks for the remux (freed when it passes)")
        return None

    def _native_overlap_need_gb(self, ep) -> int:
        """U2 ("Allow below 400 GB", user-decided 2026-10-15): the raw free `ep` still needs while
        a native finisher item holds its chunks.
          * Its size UNKNOWN — not downloaded yet, unprobeable, or an item that writes no ProRes
            (YouTube, combine, the fast paths: _item_projection's flat stand-ins ignore how big
            that item really is): today's need, min(OVERLAP_MIN_PHYS_GB, min_free_gb). Never
            gate on a guess — this is what keeps a movie or a video from starting at 150 GiB.
          * Its size KNOWN (a Topaz item's runtime, measured on disk): its projected need
            (ProRes estimate + ITEM_TAIL_GB) less the ProRes it has already written, never below
            nativelane.NEXT_ITEM_MIN_GB; with its Topaz done, only the tail is still to come.
        The full projection is asked again at the Topaz doorstep in _process, once the item is
        downloaded and its runtime can be measured."""
        import nativelane
        with self._finisher_lock:
            fin_movie = bool(self._in_finisher_movies)
        if fin_movie:                   # a finishing MOVIE keeps today's full floor (as above)
            return _min_free_gb()
        projected, measured = _item_projection(ep)
        if not measured:
            return min(OVERLAP_MIN_PHYS_GB, _min_free_gb())
        if stage_done("topaz", ep):
            return nativelane.next_item_need_gb(ITEM_TAIL_GB)
        written = self._topaz_working_bytes(ep) // (1024 ** 3)
        return nativelane.next_item_need_gb(projected - written)

    def _native_overlap_hold(self, ep) -> str | None:
        """U2's gate: while a FINISHER-OWNED native item still holds its chunks, `ep` may start
        (or go on into Topaz) only when raw free covers _native_overlap_need_gb(ep) — this
        replaces the flat min(OVERLAP_MIN_PHYS_GB, floor) for exactly that window. Asked after
        selection in _run and again before Topaz in _process. None (no hold) whenever no native
        chunks are held. The hard floors never move: the 150 GiB mid-analysis floor,
        min_free_gb everywhere else."""
        held = self._finisher_native_segdirs(exclude=getattr(ep, "segdir", None))
        if not held:
            return None
        need = self._native_overlap_need_gb(ep)
        self._reclaim_for_pipeline(need_gb=need)
        phys = scratch.physical_free_gb()
        if phys is not None and phys < need:
            return (f"paused — low disk ({phys} GB) while {len(held)} native item(s) keep their "
                    f"Topaz chunks for the remux: {transfer.display_name(ep.ep)} needs ~{need} GB "
                    f"(frees when that remux passes)")
        return None

    # ---- a MOVIE has the disk to itself (user, 2026-12-01: "movies should process independently
    # of other temporary space held by other visionary things") -----------------------------------

    def _movie_must_wait(self, ep) -> str | None:
        """A movie does not START while the finisher still owns an earlier item — its remux, its
        upload, or the cleanup that deletes its working files. It used to start beside them (the
        backlog gate holds only at two waiting items), so it began its download and its Topaz on
        a disk still holding the previous item's files: short of the room it needs, the biggest
        working set the pipeline makes. The hold message, or None. Only items the finisher really
        owns count (_in_finisher: in flight or queued), never the durable list alone — an entry
        that cannot be rebuilt stays on it for good and would hold every movie forever. A movie
        whose GPU stages are already done writes nothing more here (it goes straight to the
        finisher), so it never waits."""
        if not getattr(ep, "movie", False):
            return None
        owned = self._in_finisher_keys() - {self._skip_key(ep)}
        if not owned:
            return None
        try:
            if stage_done("dv", ep):
                return None
        except Exception:  # noqa: BLE001 — unknown: the movie waits, the safe side
            pass
        lanes = [str(f["ep"]) for f in (self.state.get("finishing") or {},
                                        self.state.get("finishing2") or {}) if f.get("ep")]
        who = (" and ".join(lanes) if lanes
               else "the previous item" if len(owned) == 1 else f"{len(owned)} earlier items")
        return (f"{ep.series or transfer.display_name(ep.ep)}: waiting for {who} to finish in the "
                f"background (remux, upload, clean-up) — a movie starts with the disk to itself")

    def _movie_room_gb(self) -> int:
        """GiB the movie the run thread is on will still write before it hands off — the room the
        prefetcher and the DV 7 queue leave it. Its projection (_item_projection: ProRes +
        ITEM_TAIL_GB, probed once it is measured) less the Topaz output already on disk, as U2
        counts it; 0 when the run is on no movie. Until the movie's runtime can be measured the
        projection is the flat floor, the room everything leaves already, so nothing changes
        before then."""
        p = self._movie_pick
        if p is None:
            return 0
        try:
            key = self._skip_key(p)
            known, gb = self._movie_proj
            if known != key:
                gb, measured = _item_projection(p)
                if measured:
                    self._movie_proj = (key, gb)
            return max(0, int(gb) - self._topaz_working_bytes(p) // (1024 ** 3))
        except Exception:  # noqa: BLE001 — a reserve, never a reason to stop anything
            return 0

    def _prefetch_room_gb(self) -> int:
        """Raw free the prefetcher leaves the pipeline, on top of the DV 7 queue's room: the floor
        plus its margin — or, while the run is on a movie, the room that movie will still write plus
        the margin when that is more."""
        return max(_prefetch_gate_gb(), self._movie_room_gb() + PREFETCH_GATE_MARGIN_GB)

    def _make_room_for_movie(self, p, ep_disp) -> None:
        """At a movie's Topaz doorstep: other items' cached downloads (the prefetch buffer, every
        file of which downloads again in its turn) make way until raw free covers what the movie
        will still write. Least imminent first, and never the movie's own files — those were
        claimed into the main scratch before this (_evict_prefetch)."""
        need = self._movie_room_gb()
        phys = scratch.physical_free_gb()
        if not need or phys is None or phys >= need:
            return
        freed = self._evict_prefetch((need - phys) * 1024 ** 3, reason=f"the movie {ep_disp}")
        if freed:
            logbook.event(f"{ep_disp}: cleared {freed / 1e9:.1f} GB of cached downloads so the movie "
                          f"has its ~{need} GB of room (they download again in their turn)")


    def refresh_youtube_meta(self):
        """A setting the baked popular sets depend on changed (max_youtube_minutes):
        redo the full refresh on the next tick. Without this, RAISING the cap on a
        capped popular-scope channel did nothing until the next re-arm — the per-call
        cap check passed, but the video wasn't in the popular set baked with the old
        cap. Costs one quota-heavy search pass, only when the setting actually changes."""
        self._yt_meta_done = False

    def _refresh_youtube(self):
        """Keep the YouTube upscale queue LIVE during an unattended run: youtarr keeps downloading
        while the user (and this laptop's on-time) is elsewhere, so re-scan its staging folder on a
        timer and let new videos join the round-robin. Once per run: a full popular/meta refresh
        (search.list — quota-heavy, so just once). Then every YT_REFRESH_SECONDS: a cheap re-scan
        (FTP list + durations for new ids only, no popular search). Best-effort — a NAS/API hiccup
        just means the queue updates on the next tick, never stalls the run."""
        try:
            import time as _t
            now = _t.monotonic()
            if not self._yt_meta_done:                     # run start: fresh popular sets, once
                youtube.refresh_all_meta()
                self._yt_meta_done = True
                youtube.warm_up(force=True)                # a NEW channel's first videos, now
                self._yt_refresh_at = now + YT_REFRESH_SECONDS
            elif now >= self._yt_refresh_at:               # then a cheap live re-scan for new downloads
                youtube.refresh_downloads()
                # ...and TOP UP the staging buffer. Subscribing youtarr and waiting for its
                # own schedule let the upscale queue run dry with the pipeline idle; this
                # asks for whatever each channel is short of (rate-limited inside).
                youtube.fetch_ahead()
                youtube.warm_up()                          # (throttled inside; cheap when idle)
                # Leftovers of videos no longer queued — e.g. the one that was running when
                # its playlist was dropped. Background: proving a file is a YouTube video can
                # take a staging listing, and this is the run thread.
                threading.Thread(target=sweep_orphaned_youtube_workfiles, daemon=True,
                                 name="yt-sweep").start()
                self._yt_refresh_at = now + YT_REFRESH_SECONDS
        except Exception:
            pass

    def _item_lock(self, p):
        """The per-ITEM download lock (keyed by source basename, NOT full path) so the prefetcher (which
        downloads into the prefetch subfolder) and the foreground (main scratch) serialize on the SAME
        logical item across both folders — no double-download, and `_claim_prefetched` can't race a
        still-in-flight prefetch."""
        with self._dl_guard:
            return self._dl_locks.setdefault(p.source_basename, threading.Lock())

    def _download_once(self, p, *, on_progress=None, low_prio=False, extra_abort=None,
                       should_pause=None):
        """Run the download+CFR stage for `p` under the per-item lock so the background prefetcher and
        the foreground pipeline never download the same item at once (a size-verify race that could
        corrupt the source). Idempotent — re-checks stage_done after acquiring, so the loser is a fast
        no-op. Both the foreground `_process` download stage and `_prefetch` go through here.
        `extra_abort` (PREFETCH only) OR's an extra event onto the run-abort — the Plex-playing
        failsafe — so a background pull stops the instant a stream starts; the foreground never gets it."""
        from stages import run_stage
        abort = self._abort if extra_abort is None else _AnyEvent(self._abort, extra_abort)
        with self._item_lock(p):
            if stage_done("download", p):
                return True, "source + CFR already staged"
            # should_pause: the FOREGROUND download yields to a sent video (see _process);
            # the prefetcher passes none — it is already low priority and has its own abort
            return run_stage("download", p, abort=abort, progress=on_progress, low_prio=low_prio,
                             should_pause=should_pause)

    def _claim_prefetched(self, p):
        """Move this item's prefetched source + CFR from the prefetch subfolder into the MAIN scratch, so
        the download stage sees them done (and they leave the prefetch buffer). We only ever move a
        COMPLETE prefetch. If the prefetcher is STILL fetching this exact item, do NOT wait it out (that
        stalls the run thread — and the topaz/remux overlap — behind a slow low-priority background pull):
        tell it to YIELD, drop its partial, and let the download stage re-pull at NORMAL priority."""
        pf_dir, main = scratch.prefetch_dir(), scratch.default_scratch()
        mine = _buffer_names(p.source_basename)                 # exact: source + <stem>_cfr.{mp4,mkv}
        lock = self._item_lock(p)
        if not lock.acquire(blocking=False):                   # the PREFETCHER holds it → mid-fetching THIS item
            self._prefetch_yield.set()                         # make it abort (releases within ~a poll)
            lock.acquire()                                     # now ours — the slow background pull is gone
            self._prefetch_yield.clear()
            try:
                for name in mine:                              # drop the aborted partial → clean fresh pull
                    try: os.remove(os.path.join(pf_dir, name))
                    except OSError: pass
            finally:
                lock.release()
            return
        try:
            for name in mine:                                  # move only THIS item's files (no prefix match)
                src, dst = os.path.join(pf_dir, name), os.path.join(main, name)
                if not os.path.exists(src):
                    continue
                try:
                    if os.path.exists(dst):
                        os.remove(src)                         # main already has it → drop the prefetch dup
                    else:
                        os.replace(src, dst)                   # atomic same-volume promote
                except OSError:
                    pass
        finally:
            lock.release()

    def _prefetch_candidates(self):
        """Upcoming items to pre-download, in PRIORITY order: newest YouTube first (so a just-arrived
        video is always ready for its turn), then queued movies, then the upcoming episodes of each
        active series. PEEK ONLY — never advances `_rr` or mutates any queue/pos. Deduped by local
        source path. Re-evaluated every prefetch round, so a newer YouTube video jumps to the front."""
        PF = scratch.prefetch_dir()          # stage into the prefetch subfolder (hidden from scratch view)
        cands, seen = [], set()
        def add(p):
            if p is not None and p.source not in seen:
                seen.add(p.source); cands.append(p)
        skip = set(self._parked) | set(self._refused)   # + PERMANENT refusals (already-DV, durable)
        if self._current_skip_key:           # never prefetch the item the run thread is processing NOW —
            skip.add(self._current_skip_key) # it does that download itself; prefetching it just collides
        try:
            for v in youtube.all_pending(skip=skip):                       # 1. newest YouTube first
                add(youtube_paths(v["channel"], v["video_path"], v.get("title"), scratch_dir=PF))
        except Exception:
            pass
        try:
            for m in movies.get_selected():                                # 2. queued movies
                # COMBINE items are excluded: ~2x the bytes of a normal movie (both
                # copies), and the companion fetch is relay-streamed at download time —
                # buffering them would fight the free-space gate for no overlap win.
                if m.get("name") not in skip and m.get("dir") and not m.get("combine"):
                    add(movie_paths(m["name"], m["dir"], m.get("title"), scratch_dir=PF))
        except Exception:
            pass
        try:
            for s in series.get_active_series():                           # 3. upcoming TV episodes
                root = series.series_root(s)
                for it in (series.cached_queue(s) or {}).get("remaining_items", []):
                    if it.get("ep") not in skip:
                        add(episode_paths(s, it["ep"], it["source_name"], scratch_dir=PF, nas_tv_root=root))
        except Exception:
            pass
        try:
            for s in series.get_active_series():             # 4. the ARMED follow-up show (<10% left):
                if not series.next_up_armed(s):              #    stage its first episodes so the handoff
                    continue                                 #    doesn't start with a cold download
                nxt = series.get_next_up(s)
                root = series.series_root(nxt)
                for it in (series.cached_queue(nxt) or {}).get("remaining_items", [])[:PREFETCH_NEXT_UP_EPISODES]:
                    if it.get("ep") not in skip:
                        add(episode_paths(nxt, it["ep"], it["source_name"], scratch_dir=PF, nas_tv_root=root))
        except Exception:
            pass
        return cands

    def _purge_prefetch_orphans(self, cands):
        """Delete prefetch-buffer files that no longer belong to any pending item (e.g. a channel wiped
        or a movie removed after it was prefetched) — keeps the buffer from accumulating dead weight.
        KEEPS the item currently being processed/claimed (state['current']) even if an external queue
        edit just dropped it from `cands`, so this (prefetch thread) can't delete a file `_claim_prefetched`
        (run thread) is mid-promoting — the claimed item is always exactly state['current']."""
        keep = set()
        for p in cands:
            keep |= _buffer_names(p.source_basename)
        cur = self.state.get("current") or {}
        cur_name = cur.get("name") or cur.get("source_name")   # the item being claimed right now
        if cur_name:
            keep |= _buffer_names(cur_name)
        pf_dir = scratch.prefetch_dir()
        try:
            names = os.listdir(pf_dir)
        except OSError:
            return
        for name in names:
            if name in keep:
                continue
            try:
                os.remove(os.path.join(pf_dir, name))
            except OSError:
                pass

    def _purge_all_prefetch(self) -> int:
        """Delete EVERY file in the prefetch buffer (the queue's staged, always-re-downloadable
        source + CFR). Returns how many were removed. Safe from `_process` after `_claim_prefetched`:
        the active item's files are already in the MAIN scratch, so only upcoming (sacrificable)
        items remain in the buffer."""
        pf = scratch.prefetch_dir()
        n = 0
        try:
            names = os.listdir(pf)
        except OSError:
            return 0
        for name in names:
            try:
                os.remove(os.path.join(pf, name)); n += 1
            except OSError:
                pass
        return n

    def _evict_prefetch(self, nbytes: int, dry_run: bool = False, reason: str = "DV 7 queue") -> int:
        """THE DV 7 QUEUE > CACHED DOWNLOADS (user, 2026-09-30): clear at least `nbytes` of the
        prefetch buffer for the DV lane (dvlane.Lane._room). Least imminent first — files no pending
        item owns, then pending items from the furthest out to the next one up — so the item about
        to run keeps its head start longest. Whole items only (a source without its CFR is no head
        start). Never touches the item being claimed right now, nor one whose download is in flight
        (its per-item lock is held). `dry_run` only counts what could go. Returns bytes freed."""
        pf = scratch.prefetch_dir()
        try:
            names = set(os.listdir(pf))
        except OSError:
            return 0
        cands = self._prefetch_candidates()
        # The item starting now, read AFTER the candidates: _process sets _current_paths before the
        # skip key that drops it from them, so an item missing from the candidates for that reason
        # is always caught here (review 2026-09-30).
        cur = self.state.get("current") or {}
        cur_paths = self._current_paths
        for nm in (cur.get("name") or cur.get("source_name"),
                   cur_paths.source_basename if cur_paths is not None else None):
            if nm:
                names -= _buffer_names(nm)
        with self._dl_guard:
            busy = [k for k, lk in self._dl_locks.items() if lk.locked()]
        for k in busy:
            names -= _buffer_names(k)
        groups, owned = [], set()
        for p in cands:
            mine = (_buffer_names(p.source_basename) & names) - owned
            if mine:
                owned |= mine
                groups.append((p, mine))
        order = [(None, {n}) for n in sorted(names - owned)] + groups[::-1]

        def size(n):
            try:
                return os.path.getsize(os.path.join(pf, n))
            except OSError:
                return 0
        if dry_run:
            return sum(size(n) for _p, group in order for n in group)
        freed = 0
        for p, group in order:
            if freed >= nbytes:
                break
            lock = self._item_lock(p) if p is not None else None
            if lock is not None and not lock.acquire(blocking=False):
                continue                                  # its download started meanwhile
            try:
                for n in group:
                    b = size(n)
                    try:
                        os.remove(os.path.join(pf, n))
                        freed += b
                    except OSError:
                        pass
            finally:
                if lock is not None:
                    lock.release()
        if freed:
            print(f"[disk] {reason} > cached downloads: cleared {freed / 1e9:.1f} GB of the "
                  f"prefetch buffer", flush=True)
        return freed

    def _reclaim_for_pipeline(self, need_gb: int | None = None):
        """PIPELINE > QUEUE: the active item's working files take priority over the prefetch buffer.
        If RAW physical free has fallen below `need_gb` (default: the live disk floor — NOT a default
        argument, which would bind the floor at import time), purge the whole prefetch buffer to reclaim
        real space (those queued items re-download when their turn comes). This makes available_gb()'s
        'the buffer counts as available' assumption actually true, so a full queue can never starve —
        and truncate — the in-flight ProRes segments or the DV master write. Returns free GB after."""
        if need_gb is None:
            need_gb = _min_free_gb()
        phys = scratch.physical_free_gb()
        if phys is None or phys >= need_gb:
            return phys
        freed = self._purge_all_prefetch()
        phys2 = scratch.physical_free_gb()
        if freed:
            print(f"[disk] pipeline>queue: raw free {phys}<{need_gb} GB → purged {freed} prefetch "
                  f"file(s), now {phys2} GB", flush=True)
        return phys2

    def _prefetch(self):
        """Background worker: keep the upcoming queue's download+CFR staged on scratch so the GPU stage
        never waits on a download (the overnight run absorbs any NAS/network slowness). PURE ACCELERATOR
        — every file it makes, the foreground `download` stage also makes and detects via `stage_done`,
        so a kill just leaves partials the foreground re-pulls. Fetches newest YouTube first and
        re-evaluates the pool each round (a newer video jumps ahead). Stops deepening at the size-aware
        disk gate so prefetched sources never eat the in-flight/tail intermediate reserve."""
        while self._enabled:
            did = False
            cap = _prefetch_cap_gb()
            if cap <= 0:                                          # 'prefetch_cap_gb' = 0 → downloading
                self._sleep(60); continue                         # ahead is off; each item pulls in turn
            if self._power_paused:                                # run is battery/power-paused → don't
                self._sleep(30); continue                         # burn CPU on CFR encodes either
            if self._plex_playing:                                # FAILSAFE: a Plex stream is live → keep the
                self._sleep(20); continue                         # NAS quiet so precache can't stutter it
            if self._extend_active.is_set():                      # AI outpainting owns the machine — a
                self._sleep(20); continue                         # background CFR would contend for it
            if transfer.nas_busy():                               # the NAS is overloaded (login breaker
                self._sleep(60); continue                         # open): every pull would fail at once
            try:
                cands = self._prefetch_candidates()
                self._purge_prefetch_orphans(cands)               # drop buffer files for now-gone items
                main = scratch.default_scratch()
                for p in cands:
                    if (not self._enabled or self._abort.is_set()
                            or self._power_paused or self._plex_playing
                            or self._extend_active.is_set()):
                        break
                    p = apply_container(p)                        # lock the CFR ext (.mkv/.mp4) to the source
                    if os.path.exists(os.path.join(main, p.source_basename)):   # so an MKV item reads as
                        continue                                  # prefetched once staged (else it busy-loops);
                    if stage_done("download", p):                 # already claimed/processing, or already
                        continue                                  # prefetched (in the buffer)
                    free = scratch.physical_free_gb()             # gate on RAW free — the buffer is what we
                    if free is None or free < _prefetch_gate_gb():  # fill, so it can't count as 'available'
                        break                                     # to itself (else it overcommits disk)
                    if free - _dv_reserve_gb() < self._prefetch_room_gb():
                        break                                     # the DV 7 queue's room comes first,
                                                                  # and a movie's (the disk is its own)
                    if scratch.folder_used_gb(scratch.prefetch_dir()) >= cap:
                        break                                     # HARD CAP: queued content ≤ cap GB

                    if self._plex_started_now():                  # FRESH check at the decision point: never
                        break                                     # even START a pull if a stream just began
                    ok, _msg = self._download_once(p, low_prio=True,                      # → prefetch buffer;
                        extra_abort=_AnyEvent(self._plex_abort, self._prefetch_yield))
                                                                  # E-cores only + aborts if a Plex stream starts
                    if (not ok and not p.movie and not p.youtube  # the cached queue may list a source
                            and str(_msg).startswith("download failed:")   # that is gone (550) —
                            and not transfer.nas_busy()):         # re-list before retrying it
                        series.mark_stale(p.series)
                    did = bool(ok)                                # a failure waits the relaxed minute
                    break                                         # one at a time; re-evaluate the pool
            except Exception:
                pass
            self._sleep(15 if did else 60)                        # tight while working, relaxed when full/idle

    def _priority_locator(self):
        """Background: keep send-to-Visionary entries LOCATED while an item is running, so
        the in-flight stage's boundary poll (has_priority_ready) can actually see them.

        Locating used to happen only inside selection. A video sent — and delivered by
        youtarr — mid-encode therefore stayed unlocated for the whole item, and the "yield
        at the next segment boundary" path never fired once in the log. The user's rule
        (2026-09-05): a send runs after the current SEGMENT, not the current episode."""
        while self._enabled:
            try:
                if youtube.locate_pending_priority():
                    logbook.event("a video you sent is on staging — it runs at the next "
                                  "safe boundary (after the current segment or download)")
            except Exception:
                pass
            try:
                # A NEW channel's warm-up rides this thread too: its folder is re-listed
                # about once a minute (throttled inside) so a first video that lands
                # mid-item is pending at once, not at the next selection tick.
                youtube.warm_up()
            except Exception:
                pass
            self._sleep(20)

    def _tv_skip(self, ref, skip):
        """The bare episode keys `series.episode_queue(ref)` matches — only THIS show's,
        de-namespaced. Without the filter, another show's S01E01 would suppress this one's."""
        pre = f"{ref}{self.TV_KEY_SEP}"
        return {k[len(pre):] for k in skip if isinstance(k, str) and k.startswith(pre)}

    def _midpipeline_tv(self, skip):
        """The active-series next episode IF it's already PART-PROCESSED on disk — its topaz
        segments dir exists or a DV render is present, so only the DV step + remux remain. Returns
        its EpisodePaths (to finish it before a movie/YouTube interrupt) or None. Cheap local
        stat checks; `skip` keeps parked/finisher-owned items out. Only one episode is ever
        part-processed at a time (segments are dropped at hand-off), so this can't starve a
        movie — the next episode is fresh once this one uploads."""
        for ref in self._participants():
            try:
                nxt = series.episode_queue(ref, skip=self._tv_skip(ref, skip)).get("next")
            except Exception:
                continue
            if not nxt:
                continue
            p = episode_paths(ref, nxt["ep"], nxt["source_name"],
                              nas_tv_root=series.series_root(ref))
            if os.path.isdir(p.segdir) or os.path.exists(p.dv_render):
                return p
        return None

    def _selection_skip(self) -> set:
        """Everything selection must NOT pick right now — and therefore everything the
        segment-boundary poll must not yield FOR. One set, two consumers, by design:
        live 2026-09-05 a sent video deferred at the DV doorstep was excluded here but
        not by _yt_priority_waiting, so the in-flight topaz yielded to it three times in two
        seconds (nothing could be served) until the livelock guard silenced it. With the
        download stage yielding too, that phantom would have cost a CFR per item."""
        self._release_roomy_parks()                          # room back? those items count again
        return (self._parked | set(self._refused)            # + PERMANENT refusals (already-DV, durable)
                | self._gate_deferred                        # + fast items still waiting at the doorstep
                | self._in_finisher_keys()                   # + items the FINISHER already owns (still
                                                             #   un-mastered on the NAS — must not re-pick)
                | self._finisher_persisted_keys())           # + DURABLE finisher items momentarily absent
                                                             #   from _in_finisher (disable→enable discard
                                                             #   race): the reconcile owns their resume, so
                                                             #   the run thread must not also grab them

    def _next_episode(self):
        """(EpisodePaths|None, reason). reason ∈ {ok, no-series, complete, unreachable}.
        Mode-aware: TV walks the selected series' episodes, Movie walks the whole Movies
        library. Skips PARKED items and distinguishes 'genuinely complete' from 'NAS listing
        came back empty' — the latter must NOT read as complete (a transient NAS blip would
        otherwise stall the run for the full retry interval)."""
        # Queued movies are interleaved into the episode stream by their slot (movies.pos =
        # episodes ahead of the movie). A movie defaults to pos 0 = process NEXT (the priority
        # interrupt), but the user can move it later so it processes BETWEEN chosen episodes. A
        # movie is taken only once it's 'due' (reached the front); otherwise the next episode
        # runs and every movie's slot decrements (see _process). Nav bar is VIEW-only.
        # A selected movie/YouTube video runs START-TO-FINISH in one go (the 90-min turn
        # system is gone — user-dictated).
        # A finished slot hands off to its queued follow-up BEFORE selection, so the slot
        # never idles for a rotation (no-op when nothing is queued — see series.next_up).
        try:
            for _old, _new in series.promote_finished_slots():
                logbook.event(f"slot handoff: {_old} finished -> {_new} takes its slot")
        except Exception:
            pass
        gate_released = False
        if self._gate_deferred and not self._dv_should_hold():
            # The gating remux ended: the doorstep-deferred fast items re-enter selection
            # NOW, and the first pick goes to them (user-dictated) — the paused topaz's
            # intermediate is safe on disk and resumes right after their DV render.
            self._gate_deferred.clear()
            gate_released = True
        skip = self._selection_skip()      # shared with the boundary poll — see _selection_skip
        # FINISH a part-processed episode before any movie/YouTube priority interrupt. If the
        # active series' next episode already has its topaz on disk (segments or a DV render —
        # only the DV step + remux left), resume it: a fresh movie must NOT preempt it and strand its
        # ~190 GiB intermediate idle through the movie's whole run. (Live-hit: a deploy killed
        # S07E22 mid-DV; on re-arm a due movie jumped the queue and its topaz sat unused.)
        # A DUE VIDEO also steps past the mid-pipeline preference. That preference exists so a
        # ~190 GiB intermediate isn't stranded behind a fresh item — but a video is ~5 minutes
        # and the episode's topaz segments stay on disk, so nothing is stranded by letting one
        # through. Without this the episode is re-picked the instant its topaz yields and the
        # yield accomplishes nothing.
        # ...and so does a SEND-TO-VISIONARY video. Without this the two halves fought:
        # should_pause yielded the episode's topaz for the priority video, then this pinned
        # the very same episode again (its segdir exists), whose topaz yielded again — a
        # ~2-second livelock that did no work at all and never let the video through,
        # because locate_priority below is not even reached while `mid` wins (live-hit
        # 2026-08-18: the run thread span for hours and no video ran all day).
        jump = self._yt_priority_waiting()
        mid = (None if (gate_released or jump or self._yt_cadence_owed())
               else self._midpipeline_tv(skip))
        if mid is not None:
            return mid, "ok"
        # SEND-TO-VISIONARY priority: a video the user explicitly pushed from the
        # companion YouTube app jumps the whole queue — cadence-exempt, ahead of due
        # movies (pressing the button IS the priority signal) — the moment youtarr has
        # its file on staging. Best-effort: a scan hiccup just means it's picked next
        # pass; mid-pipeline TV still finishes first (never strand an intermediate).
        try:
            pv = youtube.locate_priority(skip=skip)
        except Exception:
            pv = None
        if pv is not None:
            return youtube_paths(pv["channel"], pv["video_path"], pv.get("title")), "ok"
        nx = movies.next_due(skip=skip)
        if nx:
            return movie_paths(nx["source_name"], nx["nas_dir"], nx.get("title"),
                               combine=bool(nx.get("combine"))), "ok"
        # YOUTUBE CADENCE: YouTube is NOT a round-robin peer (its 4K-SDR upscales are far slower than a
        # TV episode). It's a GATED single-video insert — after `youtube_every_tv_episodes` TV episodes
        # (`_tv_since_yt`), exactly ONE YouTube video runs, then the counter resets. So the stream is
        # e.g. ep, ep, 1 video, ep, ep, 1 video, … (newest video first — `next_due` order). The gate is
        # checked BEFORE the TV rotation so the video fires the moment the count is reached.
        yt = youtube.next_due(skip=skip) if self._yt_burst() else None   # burst 0: the cadence
        every = self._yt_every_tv()                                      # serves nothing at all
        # The gate stays OPEN until the whole burst is served: `_yt_in_burst` counts how many
        # of this burst's videos have completed, and only the LAST one resets _tv_since_yt
        # (see _advance_cadence_at_handoff). burst=1 is the long-standing behavior exactly.
        # ...but NOT while a video is already parked at the DV doorstep: offering the
        # next one would just pin the run thread on it, and the whole point of the deferral
        # is that the next EPISODE's topaz gets to run meanwhile. Fall through to the TV
        # rotation instead; the parked video takes first pick when the remux ends. (The two
        # drain returns below stay unguarded — there, no TV work exists to fall through to.)
        if yt is not None and self._tv_since_yt >= every and not self._yt_parked():
            return youtube_paths(yt["channel"], yt["video_path"], yt.get("title")), "ok"
        # Round-robin over the ACTIVE TV SERIES (one episode each in turn, looping). `_rr` advances only
        # on completion (series.advance_rotation at hand-off), so a retry re-serves the same series.
        # Persisted: seeded from series.get_rotation() at init, so it survives relaunches.
        parts = self._participants()
        if parts:
            n = len(parts)
            rot = self._rr % n
            saw_files = False
            for off in range(n):
                ref = parts[(rot + off) % n]
                q = series.episode_queue(ref, skip=self._tv_skip(ref, skip))
                if q is None:
                    continue          # NAS unreadable for this show: UNKNOWN, not "no episodes"
                nxt = q.get("next")   # (leaves saw_files False -> "unreachable", not "complete")
                if nxt:
                    return episode_paths(ref, nxt["ep"], nxt["source_name"],
                                         nas_tv_root=series.series_root(ref)), "ok"
                if (q.get("done_count", 0) + q.get("source_count", 0)) > 0:
                    saw_files = True
            # No TV episode is ready right now. If YouTube has anything pending, DRAIN it (don't stall the
            # run waiting on a cadence that can't advance because TV is exhausted/blocked).
            if yt is not None:
                return youtube_paths(yt["channel"], yt["video_path"], yt.get("title")), "ok"
            return None, ("complete" if saw_files else "unreachable")
        # No active TV series at all — YouTube-only: drain the queue one video after another.
        if yt is not None:
            return youtube_paths(yt["channel"], yt["video_path"], yt.get("title")), "ok"
        return None, "no-series"

    def _yt_burst(self) -> int:
        """How many YouTube videos run back-to-back once the cadence gate fires.

        ZERO is a real setting and the only way to mean it: the cadence serves no videos at all,
        so TV and movies have the queue to themselves. It is the middle stop of the app's one
        cadence dial, between "2 videos per TV episode" and "1 video every 2 TV episodes"
        (user-dictated 2026-09-27). A "run this now" send is deliberately unaffected — it is
        cadence-exempt by design, and switching the rotation off is not the same as refusing a
        video the user just asked for."""
        try:
            return max(0, int(settings.get_settings().get("youtube_videos_per_burst", 1)))
        except (TypeError, ValueError):
            return 1

    def _yt_every_tv(self) -> int:
        """How many TV episodes run per 1 YouTube video (the cadence, >=1). Read live from settings."""
        try:
            return max(1, int(settings.get_settings().get("youtube_every_tv_episodes", 2)))
        except (TypeError, ValueError):
            return 2


    # Two shows both have an "S01E01", so a bare episode key COLLIDES across the
    # round-robin: one show's in-flight/parked episode silently suppressed the other's
    # same-numbered one, and the fail counter that parks an episode was shared too.
    # TV keys are therefore namespaced by show. NUL is the separator because it is the one
    # byte that cannot appear in a filename or a show directory name.
    TV_KEY_SEP = "\x00"

    def _skip_key(self, p) -> str:
        """The id the queue skip= sets match against: movies key on the basename WITH
        extension, YouTube on its (globally unique) stem, TV on show+episode."""
        if p.movie:
            return p.source_basename
        if p.youtube:
            return p.ep
        return f"{p.series}{self.TV_KEY_SEP}{p.ep}"

    def _participants(self):
        """The active TV series (round-robin peers — one episode each per rotation). YouTube is NOT
        here anymore; it's a counter-gated single-video insert (see _next_episode)."""
        return list(series.get_active_series())

    def _process(self, p: EpisodePaths):
        from stages import run_stage   # heavy runners live in stages.py
        # `current` = the item ACTUALLY processing (so the header shows a YouTube video as its
        # channel+title, not the next TV episode inferred from the up-next preview).
        # State/messages use the DISPLAY form of the id (a YouTube stem carries wire encoding).
        ep_disp = transfer.display_name(p.ep)
        self._current_paths = p                      # abandon_series needs the real paths (state's
                                                     # item_view carries DISPLAY names, not wire ones).
                                                     # Set BEFORE the skip key: _evict_prefetch reads
                                                     # the candidates (which drop the skip key's item)
                                                     # and then this, so it can never see the item as
                                                     # gone from both and clear it mid-claim
        self._current_skip_key = self._skip_key(p)   # the prefetcher excludes this item (we download it now)
        self.state.update(episode=ep_disp, current=p.item_view(), message=f"working {p.series} {ep_disp}")
        self._claim_prefetched(p)      # pull any prefetched source+CFR from the buffer into main scratch
        p = apply_container(p)         # resume: if the source is already on disk, lock its container
        self._movie_pick = p if p.movie else None    # the room others leave it (_movie_room_gb)
        # Every item — TV, movie, or YouTube — runs its GPU stages START-TO-FINISH in one go
        # (the 90-min movie/YouTube turn system is gone — user-dictated). The tail
        # (remux/upload/cleanup) belongs to the FINISHER thread — this loop runs ONLY the
        # GPU stages, then hands the item off so the next item's download/topaz
        # overlaps the ~75-min x265 remux.
        for st in RUN_STAGES:
            if not self._enabled or self._abort.is_set():
                return
            if st == "extend":                 # past the download: the source and CFR are local
                self._log_route(p, ep_disp)
            if stage_done(st, p):
                continue
            if st == "topaz" and (dmsg := self._native_overlap_hold(p)) is not None:
                # U2 at the Topaz doorstep: now that the source is on disk its runtime — so its
                # ProRes — can be measured. Never holds unless a native finisher item still
                # keeps its chunks.
                self.state["current"] = None
                self._hold("disk", dmsg)
                self._sleep(DRAIN_POLL_SECONDS)
                return
            if st == "topaz":
                # NO ROUTE CAN MAKE IT: refuse now, before hours of upscaling, not at the DV step
                # after them (stages.route_refusal — the refusals that do not depend on the chunks).
                import stages as _stages
                why = _stages.route_refusal(p)
                if why:
                    self._park_item(p, ep_disp, 1, "dv", f"no native Dolby Vision path — {why}")
                    self._sleep(5)
                    return
            if st == "topaz" and p.movie:
                # A MOVIE has the disk to itself: cached downloads of other items make way for
                # what it will write (they download again in their turn).
                self._make_room_for_movie(p, p.series or ep_disp)
            native = None          # the route the native render makes this item on (st == "dv")
            if st == "dv":
                # THE CHUNK LANE first: an eligible TV episode is analysed straight from its Topaz
                # chunks ('dvnative') with no doorstep gate — the native gate paces its hand-off.
                # "done" -> the RUN_STAGES loop ends; "stop" -> held/paused/failed; None -> the
                # native render below.
                slot = self._native_slot(p, ep_disp)
                if slot == "done":
                    continue
                if slot == "stop":
                    return
                # THE NATIVE RENDER ('dvrender') makes p.dv_render for every other item. It
                # keeps the doorstep defer/hold below (remux pacing); its failures — and an item
                # no route can make — take the ordinary fail ladder.
                native, why = self._dvrender_route(p, ep_disp)
                if native is None and self._toolchain_hold(p, ep_disp, why):
                    return
                if native is None and why.startswith("permanent:"):
                    self._park_permanent(p, ep_disp, "dv", why)    # e.g. a combine's lost verdict
                    return
                if native is None:
                    msg = f"no native Dolby Vision path for this item — {why}"
                    self.state.update(message=" ".join(f"{ep_disp}: dv — {msg}".split()),
                                      progress=None)
                    self._fail_and_back_off(p, ep_disp, "dv", msg)
                    return
            run_st = "dvrender" if native else st          # the stage that actually runs here
            fast_dv = False
            defer_here = False
            if st == "dv":
                try:
                    import plan as _plan
                    fast_dv = _plan.plan_for(p.source).get("topaz") in ("rpu-only", "dv-only")
                except Exception:
                    pass
                # A FAST-PATH item (its topaz was a no-op) or a YOUTUBE video (stages._topaz returns
                # early — the render scales it) has nothing invested here, so it DEFERS at the
                # doorstep instead of holding (user-caught 2026-08-18: three videos between two
                # episodes each pinned the run thread for a whole remux while the Topaz GPU sat
                # idle). Bounded to ONE parked video — youtube.next_due() honours the skip set, so
                # an unbounded rule would defer every pending video in turn before the next episode
                # was ever selected.
                defer_here = fast_dv or (topaz_is_noop(p) and not self._yt_parked())
            # A SENT VIDEO IS NEVER HELD AT THE DOORSTEP (user-dictated 2026-09-05: it runs
            # after the current segment). The doorstep is 1-at-a-time REMUX pacing for the
            # ordinary queue; a deferred send could only be released when that pacing
            # cleared, and a poison finisher item (a remux failing every attempt, never
            # parking across re-arms) held the door shut for six hours while the send sat
            # "deferred" and the TV topaz — correctly — refused to yield to an unservable
            # video. Its DV render simply starts beside the remux.
            is_send = bool(getattr(p, "youtube", False)
                           and youtube.is_priority_video(p.source_basename))
            if st == "dv" and defer_here and not is_send and self._dv_should_hold():
                # A FAST-PATH item (its topaz was a no-op — nothing invested) must not
                # idle the whole run thread behind the previous remux (user-dictated
                # 2026-08-06): DEFER it and let the NEXT episode's topaz run meanwhile.
                # The release preempts that topaz at its next segment boundary the moment
                # the remux ends (see _gate_release_pending / _next_episode).
                self._gate_deferred.add(self._skip_key(p))
                if topaz_is_noop(p):
                    self._gate_deferred_yt.add(self._skip_key(p))
                self.state["current"] = None
                self._hold("dv-gate",
                    f"{ep_disp}: waiting for the remux to finish — the next episode "
                    f"upscales meanwhile; its DV render preempts it when the remux ends")
                return
            while st == "dv" and not is_send and self._dv_should_hold():
                # DV GATE (user-dictated): hold this item at the DV doorstep until the
                # previous item's remux fully completes. Side benefit: topaz is idle while we
                # hold, so that remux runs at full tilt and clears fastest. (An EPISODE holds
                # here; a fast-path item deferred above instead.)
                if not self._enabled or self._abort.is_set():
                    return
                fin = self.state.get("finishing") or {}
                self._hold("dv-gate",
                    f"{ep_disp}: holding before its DV render — "
                    f"finishing {fin.get('ep') or 'the previous item'}'s remux first")
                time.sleep(10)
            # ...but ONLY when that deferred item can actually enter now, and never for a
            # SENT video. Live 2026-09-06: a send bypassed the pacing hold (as designed),
            # found an ordinary video deferred here earlier, and stepped back for it — while
            # the gate was still closed, so the deferred item stayed deferred, the send was
            # re-picked as the priority, and stepped back again: hundreds of identical log
            # lines and nothing moving. Stepping back is only worth anything if selection can
            # then release the deferred item (_gate_release_pending), and a send outranks it
            # regardless (user-dictated: it runs after the current segment).
            if (st == "dv" and self._gate_deferred and not is_send
                    and self._gate_release_pending()):
                # STARVATION GUARD (live-hit: Borat, 2026-08-10). A fast-path item was
                # deferred at this doorstep EARLIER with the promise of first pick — but
                # that release only happens at SELECTION, and this episode camping in the
                # hold above takes the machine within 10 s of the remux ending, so the run
                # thread never gets there. Its own remux then re-defers the fast item, the
                # next episode's topaz outpaces that remux, camps, wins again — and the
                # movie starves for as long as the episode cadence holds. Step back to
                # selection instead: the released fast item goes first (user-dictated),
                # and THIS episode is re-picked right after — everything it needs is on
                # disk, so it re-enters exactly here at first_incomplete_stage=dv.
                self.state["current"] = None
                self._hold("dv-gate", f"{ep_disp}: yielding its DV render to the item deferred "
                                      f"ahead of it")
                return
            # A SIBLING HOLDS THE MACHINE: do not start a stage at all. Checking only inside the
            # stage means it starts, yields at its first boundary, is re-selected and starts again
            # (see _lease_hold). Nothing has begun at this point — no flags set, no elapsed clock
            # started, nothing to unwind — so a plain hold-and-poll is the whole of it.
            held = self._lease_hold(run_st)
            if held:
                self.state["current"] = None
                self._hold("yield-lease", f"{ep_disp}: {run_st} waits — {held}")
                self._sleep(LEASE_POLL_SECONDS)
                return
            self.state.update(stage=run_st, message=f"{ep_disp}: {run_st}", progress=None, hold=None)
            self._reclaim_for_pipeline()   # pipeline > queue: purge the prefetch buffer if raw free is
                                           # low, so this stage's write can't be starved/truncated
            ekey = p.source_basename + "|" + run_st  # per-(item, stage) elapsed key
            self._elapsed_begin(ekey)                # RESUMES this stage's clock if it ran before
            self._stage_active = True
            self.state["stage_active"] = True      # published: `stage` alone is stale (never cleared)
            if st == "extend":
                # AI OUTPAINTING GETS THE WHOLE MACHINE (user-dictated 2026-08-10). The
                # diffusion model is GPU- and unified-memory-bound, and MPS has no
                # oversubscription story: an x265 remux or a background CFR encode beside
                # it costs throughput on both and turns a marginal allocation into an OOM
                # that kills the chunk. So SIGSTOP
                # freezes in-flight remuxes the instant the stage begins (a should_pause
                # yield alone waits out most of a ~7-minute segment), the finisher is held
                # at EVERY stage rather than remux alone, and the prefetcher aborts its pull.
                # The gate is a no-op for every item that does not actually outpaint — the
                # stage returns "not needed" before this for movies, YouTube, wide episodes
                # and shows that never opted in.
                self._extend_active.set()
                self._suspend_remuxes(reason="AI outpainting has the machine")
                self._prefetch_yield.set()      # drop any in-flight background pull/CFR
            # topaz yields at its next segment boundary to 2 live remuxes, to a gate-released
            # fast item, to a "run this video now" request and to a due cadence video. The
            # DOWNLOAD stage yields to the run-now request ONLY (user-dictated 2026-09-05: a
            # send runs after the current segment, not the current episode) — never to the
            # remux/cadence reasons, which exist to share the GPU, not the NAS pull.
            # `_yield_lease.blocks(st)` is first because it is the cheapest and the most absolute:
            # a sibling app holding the machine outranks every internal sharing reason. It returns
            # False for extend/upload whatever the lease says — cutting either loses work
            # (yield_lease.PROTECTED_STAGES).
            sp_full = lambda: (self._yield_lease.blocks(st)
                               or self._dual_remux_live()
                               or ((self._skip_key(p) not in self._yield_block)
                                   and (self._gate_release_pending()
                                        or self._yt_priority_waiting()
                                        or self._yt_cadence_due())))
            # ...and a send never yields to ANOTHER send: with several queued, #1's download
            # would yield to #2 and #2's straight back to #1 — aborted CFRs ping-ponging
            # until the livelock guard blocked them both. Decided once per stage (one book
            # read), not per poll.
            cur_is_send = bool(getattr(p, "youtube", False)
                               and youtube.is_priority_video(p.source_basename))
            sp_download = lambda: ((not cur_is_send)
                                   and (self._skip_key(p) not in self._yield_block)
                                   and self._yt_priority_waiting())
            # The native render runs at nice 10 beside the remuxes (no SIGSTOP) and yields only to a sibling's lease or a sent video, inside its analysis
            # (_dvrender_pause_predicate); the heartbeat keeps its card moving between ranges.
            stop_tick = ticker = None
            if native:
                stop_tick = threading.Event()
                ticker = threading.Thread(target=self._native_progress_ticker,
                                          args=(stop_tick, "dvrender"), daemon=True,
                                          name="dvrender-progress")
                ticker.start()
            try:
                if st == "download":          # per-source lock: the prefetcher may already be pulling
                    ok, msg = self._download_once(p, on_progress=self._set_progress,   # this exact source
                                                  should_pause=sp_download)
                else:
                    sp_stage = sp_full
                    if run_st == "topaz" and getattr(p, "movie", False):
                        # a movie that will run out of room exports finished chunks at each
                        # segment boundary first (chunkexport; user, 2026-12-13)
                        sp_stage = self._export_at_boundary(p, ep_disp, sp_full)
                    ok, msg = run_stage(run_st, p, abort=self._abort, progress=self._set_progress,
                                        should_pause=(self._dvrender_pause_predicate(p) if native
                                                      else sp_stage))
            finally:
                if native:
                    stop_tick.set()
                    ticker.join(timeout=5)      # before the card is cleared below: no late re-publish
                if st == "extend":
                    self._extend_active.clear()
                    self._prefetch_yield.clear()
                    self._resume_remuxes()      # in a finally: a frozen x265 nobody SIGCONTs
                                                # would stall its lane forever
            self._stage_active = False
            self.state["stage_active"] = False
            if ok:  self._elapsed_done(ekey)         # stage complete → reset its timer for any re-run
            else:   self._elapsed_pause()            # interrupted/failed → persist so it RESUMES from here
            # one-line message — a stage's msg can carry an ffmpeg stderr tail with newlines,
            # which would otherwise put multi-line junk in the UI status.
            self.state.update(message=" ".join(f"{ep_disp}: {run_st} — {msg}".split()), progress=None)
            if ok:
                self._fail_counts.pop(self._skip_key(p), None)   # any forward progress clears the fail streak
                self._yield_streak.pop(self._skip_key(p), None)  # ...and the livelock guard
                self._yield_block.discard(self._skip_key(p))
            if not ok:
                # A clean segment-boundary PAUSE (two remuxes have the machine) is NOT a failure:
                # return without a fail count — the run loop's dual gate holds this item until a
                # lane frees, then it's re-selected and topaz resumes from its completed segments.
                if str(msg).startswith("paused:"):
                    # A LEASE is an EXTERNAL reason with a clock of its own: it clears whether or
                    # not this item ever runs, so the livelock guard below must not count it —
                    # there is nothing for this item to win by "keeping the machine", and the
                    # lease is not one of the reasons that guard can suppress anyway.
                    held = self._lease_hold(run_st)
                    if held:
                        self.state["current"] = None
                        self._hold("yield-lease",
                                   f"{ep_disp}: {run_st} paused at a segment boundary — {held}")
                        self._sleep(LEASE_POLL_SECONDS)
                        return
                    if native and str(msg).startswith("paused: low disk"):
                        # The native render's disk floor (150 GiB, as the native lane's): room
                        # comes back when a remux passes — so it is a hold, never counted, while
                        # one can. With nothing in the finisher and no native chunks held NOTHING
                        # will free room, and re-holding would re-pick this item forever: count it
                        # instead (a DV-step park keeps the Topaz chunks, see _park_item).
                        if self._in_finisher_keys() or self._finisher_native_segdirs():
                            self.state["current"] = None
                            self._hold("disk", f"{ep_disp}: DV render {msg}")
                            self._sleep(DRAIN_POLL_SECONDS)
                            return
                        self._fail_and_back_off(p, ep_disp, run_st,
                                                f"{msg} — and nothing in the pipeline can free room")
                        return
                    # LIVELOCK GUARD. A yield is only worth anything if something else then
                    # runs. If this same item keeps being re-selected and re-yielding with no
                    # stage completing in between, the reason cannot be satisfied — stop
                    # honouring it for this item and let it work (the fail streak already
                    # clears on any forward progress, above).
                    k = self._skip_key(p)
                    self._yield_streak[k] = self._yield_streak.get(k, 0) + 1
                    if self._yield_streak[k] >= YIELD_LIVELOCK_LIMIT:
                        self._yield_block.add(k)
                        logbook.event(f"{ep_disp}: yielded {self._yield_streak[k]} times with "
                                      f"nothing else able to run — keeping the machine")
                    self.state["current"] = None
                    if native:                  # it yields to a sent video only (or a stale answer)
                        if self._yt_priority_waiting():
                            self._hold("yt-priority",
                                f"{ep_disp}: DV render paused at an analysis range — running the "
                                f"YouTube video you sent (this resumes after)")
                        else:
                            self._hold("native", f"{ep_disp}: DV render paused — it resumes on the "
                                                 f"next pass")
                        return
                    if self._yt_priority_waiting():
                        self._hold("yt-priority",
                            f"{ep_disp}: {st} paused at a safe boundary — running the "
                            f"YouTube video you sent (this resumes after)")
                    elif self._gate_release_pending():
                        self._hold("dv-gate",
                            f"{ep_disp}: topaz paused at a segment boundary — a waiting "
                            f"item's DV render gets the machine (topaz resumes after)")
                    elif self._yt_cadence_due():
                        self._hold("yt-cadence",
                            f"{ep_disp}: topaz paused at a segment boundary — a YouTube "
                            f"video is due (topaz resumes after the burst)")
                    else:
                        self._hold("dual-remux",
                            f"{ep_disp}: topaz paused at a segment boundary — two remuxes running")
                    return
                # A stop/pause abort isn't an episode FAILURE — don't count it toward parking
                # and don't sit in the 60s retry; let the loop re-evaluate (power/stop) at once.
                if self._abort.is_set() or not self._enabled:
                    return
                # "permanent:" = the stage says this can NEVER heal (already-DV source):
                # park once, durably.
                if str(msg).startswith("permanent:"):
                    self._park_permanent(p, ep_disp, run_st, msg)
                    return
                # AN OUTAGE IS NOT THE ITEM'S FAULT — the run thread's twin of the finisher's
                # upload rule. A download that fails because the NAS cannot even be REACHED
                # (including "cannot verify the local source is complete") burned a park
                # count per attempt; five attempts into today's outage that parked Brokeback
                # Mountain — whose remux was FINISHED and waiting to upload — and the park
                # swept 62 GB including the completed master (live-caught 2026-08-25; Annie
                # lost 147 GB the same morning). Verified by probing the NAS, never by
                # matching the failure message; a reachable NAS refusing the file is still a
                # genuine failure and still counts.
                if st == "download" and (self._overload_fault(msg) or self._nas_unreachable()):
                    why = "NAS overloaded" if transfer.nas_busy() else "NAS unreachable"
                    logbook.event(f"{ep_disp}: download waiting — {why} "
                                  f"(not counted against the item)")
                    self._hold("nas", self._nas_hold_msg())
                    self._sleep(DRAIN_POLL_SECONDS)
                    return
                self._fail_and_back_off(p, ep_disp, run_st, msg)
                return
        if not self._enabled or self._abort.is_set():
            return
        if not self._native_gate(p, ep_disp):   # a CHUNK-LANE item paces its hand-off here (a
            return                              # rendered item passes straight through — no marker)
        self._hand_to_finisher(p)   # GPU stages done → remux/upload/cleanup run in the
                                    # background while the loop moves on to the next item

    def _toolchain_hold(self, p: EpisodePaths, ep_disp: str, why: str) -> bool:
        """The native render refused the item because the Dolby Vision TOOLCHAIN is not ready
        (stages.TOOLCHAIN_REFUSAL) — a fault of the machine, not the item: hold, never count, so
        a cached probe timeout under load or a Homebrew upgrade can never walk an item up the
        fail ladder into a park that sweeps its finished Topaz chunks. The check is forced
        fresh first: a stale cached failure releases on the next pass. True = held (return)."""
        import stages as _stages
        if not str(why).startswith(_stages.TOOLCHAIN_REFUSAL):
            return False
        try:
            import nativelane
            ok, now_why = nativelane.toolchain_ok(force=True)
        except Exception as e:  # noqa: BLE001
            ok, now_why = False, f"{e.__class__.__name__}: {e}"
        self.state["current"] = None
        if ok:                  # only the cache was stale: decide again next pass, uncounted
            self._hold("dv-toolchain", f"{ep_disp}: the Dolby Vision toolchain answered again — "
                                       f"retrying")
            self._sleep(5)
            return True
        self._hold("dv-toolchain",
                   f"{ep_disp}: waiting for the Dolby Vision toolchain ({now_why}) — not counted "
                   f"against the item; preflight's native_dv row says how to fix it")
        self._sleep(DRAIN_POLL_SECONDS)
        return True

    def _fail_and_back_off(self, p: EpisodePaths, ep_disp: str, stage: str, msg: str) -> None:
        """A genuine failure of `stage`: count it, park the item at the cap (movies key on their
        basename, see _skip_key), else back off a minute — the next pass resumes this stage."""
        n = self._fail_counts.get(self._skip_key(p), 0) + 1
        self._fail_counts[self._skip_key(p)] = n
        if n >= _max_episode_fails():
            self._park_item(p, ep_disp, n, stage, msg)
            self._sleep(5)
            return
        self._sleep(60)

    def _log_route(self, p: EpisodePaths, ep_disp: str) -> None:
        """Log the item's route (routes.item_route) ONCE per item per engine run, the first time
        _process gets past its download — plan_for needs the local source. A log line and nothing else: no
        engine choice reads it, and it never raises (a probe or book that fails logs nothing)."""
        key = self._skip_key(p)
        if key in self._route_said:
            return
        self._route_said.add(key)
        try:
            import routes
            route = routes.item_route(p)
            if route:
                logbook.event(f"{ep_disp}: route {route} — {routes.describe(route)}")
        except Exception:  # noqa: BLE001 — a log line must never cost the item
            pass

    # ---- the native render: 'dvrender' in the DV slot ------------------------------------------

    def _dvrender_route(self, p: EpisodePaths, ep_disp: str) -> tuple:
        """(route, "") when the native render ('dvrender') can make this item's p.dv_render, else
        (None, why). stages.native_route decides: the item's route (routes.item_route) and its
        spec. The decision is logged once per change. Never raises (a decision bug is a reason)."""
        try:
            import stages as _stages
            route, spec, why = _stages.native_route(p)
        except Exception as e:  # noqa: BLE001
            logbook.exception(f"native render decision for {ep_disp}", e)
            return None, f"the native render decision failed: {e.__class__.__name__}: {e}"
        key = self._skip_key(p)
        what = "SDR" if route == "sdr_out" else "DV"       # sdr_out makes the SDR master (no DV)
        say = (f"{what} via the native render — route {route}" if spec is not None else
               f"no native {what} for route {route}: {why}")
        if self._dvrender_said.get(key) != say:
            self._dvrender_said[key] = say
            logbook.event(f"{ep_disp}: {say}")
        return (route, "") if spec is not None else (None, why or "no route")

    def _export_at_boundary(self, p: EpisodePaths, ep_disp: str, sp):
        """The Topaz stage's should_pause for a movie: Topaz polls it only BETWEEN segments, so at
        every boundary the movie first exports finished chunks while it is projected to run out of
        room (_export_for_room), then the stage's own yield reasons answer."""
        def poll():
            if not self._abort.is_set():
                self._export_for_room(p, ep_disp, sp)
            return sp()
        return poll

    def _export_for_room(self, p: EpisodePaths, ep_disp: str, sp) -> int:
        """chunkexport.make_room for movie `p` at a Topaz segment boundary -> chunks exported. It
        never fails the Topaz stage: a refusal (a low disk, no spec, a failed check) is logged once
        per reason and Topaz carries on; the DV step exports the rest in store mode."""
        import chunkexport
        import dvnative
        import routes
        import stages
        try:
            route = routes.item_route(p)
            if not chunkexport.allowed(p, route):
                return 0
            ends = stages._read_topaz_bounds(p.source_basename)
            if not ends:
                return 0
            base, why = stages.export_base_spec(p, route)
            if base is None:
                self._export_note(p, f"{ep_disp}: no early chunk export — {why}")
                return 0

            def on_export(name, i, of):
                self.state["message"] = (f"{ep_disp}: topaz — exporting finished chunks to make "
                                         f"room ({name}, {i} of ~{of})")
            n = chunkexport.make_room(p, base, ends, abort=self._abort, should_pause=sp,
                                      on_export=on_export)
            if n:
                logbook.event(f"{ep_disp}: exported {n} finished chunk(s) to make room before "
                              f"Topaz goes on")
            return n
        except dvnative.Aborted:
            return 0
        except dvnative.Paused as e:
            self._export_note(p, f"{ep_disp}: early chunk export held — {e}")
        except Exception as e:  # noqa: BLE001 — an export never fails the upscale
            self._export_note(p, f"{ep_disp}: early chunk export failed — "
                                 f"{e.__class__.__name__}: {e}")
        return 0

    def _export_note(self, p: EpisodePaths, line: str) -> None:
        """Log an early-export refusal once per item and reason (it repeats at every boundary)."""
        seen = self.__dict__.setdefault("_export_notes", set())
        key = (self._skip_key(p), line.split(" — ")[-1][:80])
        if key not in seen:
            seen.add(key)
            logbook.event(line)

    def _dvrender_pause_predicate(self, p: EpisodePaths):
        """`should_pause` for the 'dvrender' stage (stages._dvrender honours it inside the analysis
        only): a sibling's lease, or a SENT video waiting (user-dictated: a send runs after the
        current segment — here, the analysis range in hand; never for a send itself, which never
        yields to another send). Not the topaz reasons — two live remuxes, a gate release, a due
        cadence video: this item has passed the doorstep already, and a YouTube video yielding to the next one would only churn. Re-asked
        at most every NATIVE_PAUSE_POLL_SECONDS, as the 'dvnative' predicate is."""
        key = self._skip_key(p)
        is_send = bool(getattr(p, "youtube", False)
                       and youtube.is_priority_video(p.source_basename))

        def reasons():
            return (self._yield_lease.blocks("dvrender")
                    or (not is_send and key not in self._yield_block
                        and self._yt_priority_waiting()))
        last = {"at": None, "answer": False}

        def should_pause():
            now = time.monotonic()
            if last["at"] is None or now - last["at"] >= NATIVE_PAUSE_POLL_SECONDS:
                last["at"], last["answer"] = now, bool(reasons())
            return last["answer"]
        return should_pause

    # ---- native DV: the 'dvnative' slot and the gate before its hand-off -----------------------

    def _native_slot(self, p: EpisodePaths, ep_disp: str):
        """The chunk lane's turn at the DV slot (the design's flow step 2). nativelane.decide
        picks: a marker already on the item keeps it in the lane, a fallback.json sends it to the
        native render — and a lane item runs the run-only 'dvnative' stage (stages._dvnative) here.

        No doorstep gate and no SIGSTOP of the remuxes: it runs straight after Topaz, overlapping
        the previous item's x265 tail; the one-at-a-time pacing applies at the hand-off instead
        (_native_gate). A sibling's lease holds it ('dvnative' is not a protected stage).

        Returns None -> the native render takes the item (also in the same pass after a
        fallback); "done" -> the analysis is ready; "stop" -> return from _process (held,
        paused, failed, stopped)."""
        try:
            import nativelane
            if p.movie or p.youtube or p.combine:
                return None                          # TV only — never claimed, nothing to probe
            engine, why = nativelane.decide(p)
        except Exception as e:  # noqa: BLE001 — a lane bug sends the item to the render
            logbook.exception(f"native DV decision for {ep_disp}", e)
            return None
        key = self._skip_key(p)
        if engine != "native":
            if self._native_said.get(key) != why:
                self._native_said[key] = why          # once per reason, not once per re-pick
                logbook.event(f"{ep_disp}: DV via the native render — {why}")
            return None
        held = self._lease_hold("dvnative")
        if held:
            self.state["current"] = None
            self._hold("yield-lease", f"{ep_disp}: dvnative waits — {held}")
            self._sleep(LEASE_POLL_SECONDS)
            return "stop"
        from stages import run_stage
        self.state.update(stage="dvnative", message=f"{ep_disp}: dvnative", progress=None, hold=None)
        self._reclaim_for_pipeline()
        ekey = p.source_basename + "|dvnative"
        self._elapsed_begin(ekey)
        self._stage_active = True
        self.state["stage_active"] = True
        stop_tick = threading.Event()       # the card's heartbeat between chunk boundaries
        ticker = threading.Thread(target=self._native_progress_ticker, args=(stop_tick,),
                                  daemon=True, name="dvnative-progress")
        ticker.start()
        try:
            ok, msg = run_stage("dvnative", p, abort=self._abort, progress=self._set_progress,
                                should_pause=self._native_pause_predicate(p))
        finally:
            stop_tick.set()
            ticker.join(timeout=5)          # before the card is cleared below: no late re-publish
            self._stage_active = False
            self.state["stage_active"] = False
        if ok:
            self._elapsed_done(ekey)
        else:
            self._elapsed_pause()
        msg = str(msg)
        self.state.update(message=" ".join(f"{ep_disp}: dvnative — {msg}".split()), progress=None)
        if ok:
            self._fail_counts.pop(key, None)
            self._yield_streak.pop(key, None)
            self._yield_block.discard(key)
            return "done"
        if msg.startswith("paused:"):
            held = self._lease_hold("dvnative")
            self.state["current"] = None
            if held:                                # external, with its own clock: never counted
                self._hold("yield-lease", f"{ep_disp}: dvnative paused — {held}")
                self._sleep(LEASE_POLL_SECONDS)
                return "stop"
            if msg.startswith("paused: low disk"):  # the 150 GiB mid-analysis floor: room comes
                self._hold("disk", f"{ep_disp}: DV analysis {msg}")   # back when a remux passes
                self._sleep(DRAIN_POLL_SECONDS)
                return "stop"
            # The same LIVELOCK GUARD as a Topaz yield: worth something only if other work runs.
            self._yield_streak[key] = self._yield_streak.get(key, 0) + 1
            if self._yield_streak[key] >= YIELD_LIVELOCK_LIMIT:
                self._yield_block.add(key)
                logbook.event(f"{ep_disp}: yielded {self._yield_streak[key]} times with "
                              f"nothing else able to run — keeping the machine")
            if self._yt_priority_waiting():
                self._hold("yt-priority", f"{ep_disp}: DV analysis paused — running the YouTube "
                                          f"video you sent (this resumes after)")
            elif self._gate_release_pending():
                self._hold("dv-gate", f"{ep_disp}: DV analysis paused — a waiting item's "
                                      f"DV render gets the machine (it resumes after)")
            elif self._yt_cadence_due():
                self._hold("yt-cadence", f"{ep_disp}: DV analysis paused — a YouTube video is "
                                         f"due (it resumes after the burst)")
            else:
                self._hold("native", f"{ep_disp}: DV analysis paused — it resumes on the next pass")
            return "stop"
        if self._abort.is_set() or not self._enabled:
            return "stop"                           # a stop/power abort is not the item's failure
        try:
            if msg.startswith("dvnative crashed"):  # run_stage caught it before the lane counted it
                n = nativelane.count_failure(p, msg)
                if nativelane.should_fall_back(msg, n):
                    nativelane.write_fallback(p, msg)
            if nativelane.has_fallback(p):
                logbook.event(f"{ep_disp}: native DV fell back — the native render takes it now "
                              f"(the Topaz chunks are untouched)")
                return None                         # ...in this same pass
            n = nativelane.failure_count(p)
        except Exception as e:  # noqa: BLE001
            logbook.exception(f"native DV bookkeeping for {ep_disp}", e)
            n = 0
        self._hold("retry", f"{ep_disp}: DV analysis failed (native attempt {n} of "
                            f"{nativelane.MAX_FAILURES}) — retrying; it resumes chunk by chunk",
                   attempt=n, of=nativelane.MAX_FAILURES)
        self._sleep(60)
        return "stop"

    def _native_pause_predicate(self, p: EpisodePaths):
        """`should_pause` for the 'dvnative' stage: Topaz's yield reasons — a sibling's lease, a
        gate-released fast item, a sent video, a due cadence video (the last three behind the
        livelock guard) — WITHOUT the two-live-remuxes one: an analysis yielding to remuxes is
        re-picked at once (its Topaz is done, so nothing holds it at selection) and would only
        throw its chunk in hand away each time. A yield kills the step in progress (it restarts
        on resume), and the analysis asks every 0.5 s, so the answer is re-computed at most every
        NATIVE_PAUSE_POLL_SECONDS — _gate_release_pending can probe every buffered chunk."""
        key = self._skip_key(p)

        def reasons():
            return (self._yield_lease.blocks("dvnative")
                    or ((key not in self._yield_block)
                        and (self._gate_release_pending()
                             or self._yt_priority_waiting()
                             or self._yt_cadence_due())))
        last = {"at": None, "answer": False}

        def should_pause():
            now = time.monotonic()
            if last["at"] is None or now - last["at"] >= NATIVE_PAUSE_POLL_SECONDS:
                last["at"], last["answer"] = now, bool(reasons())
            return last["answer"]
        return should_pause

    def _native_should_hold(self, p: EpisodePaths) -> bool:
        """The native gate's hold rule (D3): the user-dictated one-at-a-time pacing — the same
        _dv_should_hold() the DV doorstep uses — OR another finisher-owned native item still has
        its chunks on disk. The second half closes a real gap: dv_must_wait counts only lanes
        whose stage is "remux", and a failed remux clears its lane for its 30 s
        backoff while its chunks stay put. So at most two ProRes sets ever coexist."""
        return (self._dv_should_hold()
                or bool(self._finisher_native_segdirs(exclude=p.segdir)))

    def _native_gate(self, p: EpisodePaths, ep_disp: str) -> bool:
        """Immediately before _hand_to_finisher: True = hand the item off now. A rendered item (no
        native marker, or a fallback.json) passes straight through. A CHUNK-LANE item — including
        one re-picked after a relaunch whose stage_done("dv") was already true, so the gate is
        never skipped — is held here while _native_should_hold, then steps back to selection if
        a fast-path/YouTube item was deferred at the doorstep ahead of it (the DV doorstep's
        starvation guard, reused). A marker whose analysis no longer matches the disk is not
        handed off at all: the next pass re-measures it (counted, so a mismatch that keeps
        coming back falls back to the native render)."""
        if not _native_claimed(p):
            return True
        if _native_encoded(p):
            # Its master already passed the peak gate (an item re-picked after a finisher park,
            # or a lost work-list): no chunks to keep, no remux to pace — the finisher just
            # uploads it. Nothing for this gate to hold.
            return True
        import nativelane
        try:
            ok, why = nativelane.check_ready(p)
        except Exception as e:  # noqa: BLE001
            ok, why = False, f"{e.__class__.__name__}: {e}"
        if not ok:
            why = f"not ready at hand-off: {why}"
            try:
                # The lane's books are files on a disk that may be full right now: an OSError
                # here must never leave _process — it would end the run loop for good (the
                # re-arm daemon only restarts a DISABLED run). The next pass re-measures.
                n = nativelane.count_failure(p, why)
                if nativelane.should_fall_back(why, n):
                    nativelane.write_fallback(p, why)
                    logbook.event(f"{ep_disp}: native DV {why} — the native render takes it")
                else:
                    logbook.event(f"{ep_disp}: native DV {why} — the next pass re-measures it")
            except Exception as e:  # noqa: BLE001
                logbook.exception(f"native DV bookkeeping for {ep_disp}", e)
            return False
        while self._native_should_hold(p):
            if not self._enabled or self._abort.is_set():
                return False
            fin = self.state.get("finishing") or {}
            self._hold("native-gate",
                f"{ep_disp}: DV analysis done — finishing "
                f"{fin.get('ep') or 'the previous item'}'s remux first")
            time.sleep(10)
        if self._gate_deferred and self._gate_release_pending():
            # STARVATION GUARD, as at the DV doorstep: a fast-path/YouTube item deferred
            # there was promised first pick when the remux ends. Handing off now would start
            # this item's remux and re-defer it. Step back; this item is re-picked right after
            # with everything on disk (stage_done("dv") is its ready marker).
            self.state["current"] = None
            self._hold("native-gate", f"{ep_disp}: yielding to the item deferred ahead of it")
            return False
        return True

    # ---- finisher: the headless tail (remux/upload/cleanup) overlapped with the next item ----

    def _in_finisher_keys(self) -> set:
        with self._finisher_lock:
            return set(self._in_finisher)


    def _dv_should_hold(self) -> bool:
        """Should the run thread HOLD an item at the DV doorstep? Yes while the previous item's
        remux runs (user-dictated 1-at-a-time timing; dv_must_wait). The pure rule holds while a
        remux is queued — so it is given the count of queued items that actually NEED one: an
        upload-only item (master already on disk, waiting out a NAS outage) is no reason to stop
        the next item's DV step."""
        return dv_must_wait(self.state.get("finishing"), self._queued_needing_remux(),
                            self.state.get("finishing2"))

    def _finisher_backlogged(self) -> bool:
        """Should the run thread hold before STARTING a new item? Only when TWO OR MORE items wait
        behind the finisher's current one. One waiter is normal and must NOT freeze the run thread:
        a re-picked item whose GPU stages were already done on disk (e.g. a movie resumed after its
        DV render was made) fast-paths through _process — skipping the DV GATE — and hands
        off while another item is mid-remux. The old qsize>0 freeze then serialized the whole
        pipeline: no download/topaz ran for the entire ~65-min remux (user-caught). A single queued
        finisher item holds only ~10 GB post-drop, the DV gate already holds the NEXT item at
        the DV doorstep while anything is queued, and the disk gates guard raw free — so one
        waiter is safe to overlap; two says the finisher is genuinely behind. (A NATIVE item holds
        its ~130-190 GiB of chunks instead of ~10 GB until its remux passes; the native gate keeps
        at most one such item ahead, and U2's projected-need gate covers its disk.)"""
        # Upload-only items don't count: the backlog gate exists so WORKING SETS don't stack,
        # and an item waiting out a NAS outage holds ~10 GB and no machine time. Counting
        # them froze download/topaz for as long as the outage lasted.
        return self._queued_needing_remux() >= 2

    def _queued_needing_remux(self) -> int:
        """How many queued finisher items still need their REMUX — the count the pacing gates
        actually care about. An item whose master is already on disk is upload-only work:
        network I/O, no claim on the machine. Counting those held the NEXT item at the
        DV doorstep whenever an upload was stuck retrying against an unreachable NAS —
        the stuck item cycled between its lane and the queue, and either state read as "a
        remux is pending" (user-caught 2026-08-25: Brokeback Mountain retried its upload
        through a NAS outage while everything behind it froze).

        Unknown counts as needing work — the conservative side for a pacing gate."""
        with self._finish_q.mutex:                 # snapshot only; probe AFTER releasing
            items = list(self._finish_q.queue)
        n = 0
        for p in items:
            try:
                if not stage_done("remux", p):
                    n += 1
            except Exception:
                n += 1
        return n

    @staticmethod
    def _nas_hold_msg() -> str:
        """The hold line for a NAS that cannot be used: an OVERLOADED NAS (it answers, but its
        logins take minutes — the login breaker is open) is not an unreachable one, and saying
        "unreachable" sent the user hunting a network fault all day (2026-10-06)."""
        busy = transfer.busy_text()
        return f"{busy} (retrying)" if busy else "NAS unreachable — retrying"

    @staticmethod
    def _overload_fault(msg="") -> bool:
        """The NAS is OVERLOADED, or this failure says it was: never the item's fault, even if a
        slow login would get through now (review 2026-10-06 — dvlane._offline's rule)."""
        return bool(transfer.nas_busy()) or "NAS overloaded" in str(msg or "")

    def _nas_unreachable(self) -> bool:
        """Can the NAS be reached AT ALL right now? Used to tell an environmental upload
        failure (outage — hold, don't count) from a genuine one (reachable NAS refusing the
        file — count toward the park). Verified independently of the failure message, which
        would be brittle to match on."""
        try:
            ftp = transfer.connect(timeout=8)    # quick: refused at once while overloaded (= outage)
            try:
                ftp.quit()
            except Exception:
                pass
            return False
        except Exception:
            return True

    def _lane2_should_help(self) -> bool:
        """The 2nd remux lane pulls work whenever an item is QUEUED behind a busy primary lane. Any
        queued finisher item is by definition fully past the DV step, and in the normal TV flow the
        DV GATE keeps the queue empty — so this only ever fires on a genuine backlog of >=2
        topaz-done items (a re-picked movie whose GPU stages were already done, a chunk-lane item
        handed off beside a remux), never in the user-dictated 1-at-a-time steady state. A lone item is never split:
        with lane 1 idle it declines, and the primary picks it up. At 'finisher_lanes' = 1 the lane is
        switched off entirely — the backlog simply drains through the primary, one remux at a time."""
        if _finisher_lanes() < 2:
            return False
        return self.state.get("finishing") is not None and self._finish_q.qsize() >= 1

    def _suspend_remuxes(self, reason: str = "AI outpainting has the machine"):
        """Freeze every in-flight remux encode, and say so in the UI. `reason` names the
        claimant (the AI outpainting stage) — it is what the held lane displays."""
        try:
            import dvcap
            n = dvcap.suspend_encoders()
        except Exception as e:
            logbook.event(f"could not suspend remuxes ({reason}): {e}")
            return
        if n:
            logbook.event(f"{reason} — {n} remux encode(s) suspended")
        for key in ("finishing", "finishing2"):
            f = self.state.get(key)
            if f and f.get("stage") == "remux":
                # MERGE: series/source/movie/youtube are what abandon_series matches lanes
                # on, and the last-known pct is what the UI keeps showing while frozen.
                self.state[key] = {**f, "holding": reason}

    def _resume_remuxes(self):
        """Unfreeze them. Runs in a finally — a stopped x265 left behind stalls its lane
        forever, because nothing else would ever send it SIGCONT."""
        try:
            import dvcap
            dvcap.resume_encoders()
        except Exception as e:
            logbook.exception("resuming remuxes", e)
        # ...and anything ORPHANED by a previous process. dvcap's registry only knows the
        # encoders this run started, so an x265 left stopped by a crash or a hard kill would
        # never be resumed by it — and it can never exit on its own either. SIGCONT is a
        # no-op on a running process, so this is safe to fire unconditionally.
        try:
            subprocess.run(["pkill", "-CONT", "-x", "x265"], check=False,
                           capture_output=True, timeout=5)
            # ...and the splice's own children (seam decodes, probes, dovi_tool convert), which
            # dvcap's suspend freezes too: they run in a session of their own, so no kernel
            # SIGCONT reaches them when their parent dies (review, 2026-10-20)
            subprocess.run(["pkill", "-CONT", "-f", r"\.splicesegs/|\.mkv\.part"], check=False,
                           capture_output=True, timeout=5)
        except Exception:
            pass
        for key in ("finishing", "finishing2"):
            f = self.state.get(key)
            if f and f.get("holding"):
                f = dict(f)
                f.pop("holding", None)
                self.state[key] = f


    def _lease_hold(self, st):
        """Why this stage must not START while a sibling app holds the machine, or None.

        The in-stage yield (`sp_full`) is what stops work ALREADY running, at its next safe
        boundary. This is the other half: a stage that starts anyway pauses at its first boundary
        and is re-selected at once, which on 2026-09-24 spun 662 times in 14 minutes and wrote
        1,324 log lines with no work done in between. Returns None for extend/upload, the stages
        a lease never cuts (yield_lease.PROTECTED_STAGES)."""
        if not self._yield_lease.blocks(st):
            return None
        s = self._yield_lease.state()
        return "%s has the machine for another %ds" % (s.get("holder") or "a sibling app",
                                                       int(s.get("seconds_left") or 0))

    def _remux_must_wait(self, lane: int = 1) -> bool:
        """Should a remux lane stand down? While a sibling app holds the machine (its yield
        lease — a remux is an x265 encode with the whole machine's worth of appetite), and while
        AI outpainting has it. `lane` is kept for the callers' symmetry."""
        if self._yield_lease.blocks("remux"):
            return True
        return self._extend_active.is_set()   # AI outpainting takes the machine outright

    def _yt_cadence_owed(self) -> bool:
        """The cadence says a video is due and one is ready — regardless of whether it could
        start this second.

        SELECTION uses this. _yt_cadence_due() adds "and it could make progress right now",
        which is the correct question when deciding whether to INTERRUPT a running topaz, and
        the wrong one when deciding what to pick next: after a video hands off, its OWN remux
        is running, so the stricter test said "not due" and a part-processed episode won —
        then _advance_cadence_at_handoff reset yt_in_burst to 0 because an episode had run,
        wiping the burst every time. With youtube_videos_per_burst=10 the queue produced
        episode, video, episode, video (user-reported 2026-08-19).

        Picking the video is still right mid-remux: it downloads (real work), then parks at
        the DV doorstep, which hands the machine back for the episode's topaz — and the
        video goes on the moment the remux clears.
        """
        try:
            if not self._yt_burst():       # the dial's middle stop: no YouTube videos
                return False
            if self._tv_since_yt < self._yt_every_tv():
                return False
            import youtube
            skip = self._parked | set(self._refused) | self._in_finisher_keys()
            name = (self.state.get("current") or {}).get("name") or ""
            if name:
                skip = skip | {os.path.splitext(os.path.basename(name))[0]}
            return youtube.next_due(skip=skip) is not None
        except Exception:
            return False

    def _yt_cadence_due(self) -> bool:
        """A YouTube video is due by the cadence AND could actually make progress right now.

        The second half is what stops this undoing the doorstep deferral: while a remux runs,
        a video can only reach the DV doorstep and park, so interrupting a topaz for one
        would trade real upscaling for nothing. Once the remux clears the video CAN run, and
        then it should — that is what `youtube_videos_per_burst` means.

        Needed because an episode is 'mid-pipeline' from its FIRST topaz segment until
        hand-off (the segdir is created up front) and _midpipeline_tv is consulted before the
        cadence gate — so an episode pinned the run thread for its whole multi-hour upscale
        and the burst never got a turn (user-reported 2026-08-18: no video finished all day
        with 22 pending and a burst of 10). Getting the episode's topaz started earlier is
        exactly what made this bite.

        Cheap enough to poll between topaz segments: caches only, never FTP.
        """
        try:
            if self._dv_should_hold():
                return False          # it could only park — let topaz keep the machine
            return self._yt_cadence_owed()
        except Exception:
            return False

    def _yt_priority_waiting(self) -> bool:
        """A YouTube video has been told to run NOW and is ready — so the in-flight item
        should yield at its next SAFE boundary and let the run loop re-select it.

        Cheap by construction (book-only, no staging scan) because this is polled between
        Topaz segments and, since 2026-09-05, during the download stage too. Never fires for
        the item already running (yielding to itself would loop), and never for a send that
        SELECTION itself would skip — parked, finisher-owned, or deferred at the DV
        doorstep — because a yield for an unservable video is a yield for nothing
        (live-caught 2026-09-05: three in two seconds, then the livelock guard). When a
        deferred send becomes servable, _gate_release_pending is the reason that fires."""
        try:
            import youtube
            cur = self.state.get("current") or {}
            skip = set(self._selection_skip())
            name = cur.get("name") or ""
            if name:
                skip.add(os.path.splitext(name)[0])
            return youtube.has_priority_ready(skip=skip)
        except Exception:
            return False

    def _gate_release_pending(self) -> bool:
        """A fast-path item deferred at the DV doorstep can enter NOW (the gating
        remux ended): the in-flight topaz should yield at its next segment boundary so
        that item's DV render gets the machine (user-dictated 2026-08-06). False
        while the remux still runs — the topaz keeps working through the wait."""
        return bool(self._gate_deferred) and not self._dv_should_hold()

    def _yt_parked(self) -> bool:
        """True while a YouTube video is already parked at the DV doorstep. Self-prunes
        against _gate_deferred so the two sets cannot drift — every existing clear of the
        parent set (run start, gate release) implicitly clears this one too."""
        self._gate_deferred_yt &= self._gate_deferred
        return bool(self._gate_deferred_yt)

    def _dual_remux_live(self) -> bool:
        """Both remux lanes actually working right now."""
        return (self.state.get("finishing") is not None
                and self.state.get("finishing2") is not None)

    def _dual_remux_pauses_topaz(self, ep) -> bool:
        """While TWO remuxes run, the run thread must NOT start a fresh Topaz on top of them — the
        two x265 encodes get the machine (user-dictated). It still takes already-upscaled items
        (topaz done) through the DV step to feed the lanes; only a fresh (not-yet-upscaled) item waits until a lane frees. An IN-FLIGHT topaz
        is handled by the stage itself: run_stage's should_pause holds it at its next segment
        boundary (user-caught: S08E04's topaz kept running through a dual remux because this
        selection-time gate can't see a stage that already started)."""
        if stage_done("topaz", ep):
            return False
        if topaz_is_noop(ep):
            # NOTHING TO PROTECT: a YouTube video is scaled by its render, so holding it here
            # waits on a remux lane for a stage it will never run. stage_done above can't
            # see that — a YouTube item's segdir holds only scenes.json, never a manifest.
            return False
        return self._dual_remux_live()

    def _sync_youtube_collections(self) -> None:
        """Group published videos under their channel in Plex, and put their date added and
        release date on the YouTube upload day (plex.sync_youtube_collections), on a delay.

        Plex creates the item some time AFTER the file lands, so tagging the moment the
        upload verifies would race its scan and silently miss — which is how that library
        ended up with 102 per-channel collections and not one video in any of them. A
        delayed SWEEP re-checks everything instead, so a miss is repaired by the next video
        rather than being permanent, and it is a no-op for anything already tagged.
        """
        def work():
            try:
                import plex
                time.sleep(PLEX_COLLECTION_SYNC_DELAY)
                plex.sync_youtube_collections()
            except Exception:
                pass                      # cosmetic grouping — never disturb a finished upload
        threading.Thread(target=work, daemon=True, name="yt-collections").start()

    def _advance_cadence_at_handoff(self, p: EpisodePaths):
        """Scheduling FAIRNESS (cadence counters + round-robin) advances the moment an item's
        GPU work completes — at hand-off, on the RUN thread, synchronously BEFORE the next
        selection — not ~75 min later at its upload (review-caught: upload-time advancement
        left _rr/_tv_since_yt stale for the next pick, degenerating A,B,A,B into A,A,B,B and
        lagging the YouTube cadence one item). COMPLETION side-effects (mark_done, replace,
        library refreshes) stay at the finisher's upload, where they belong."""
        with self._cadence_lock:
            try:
                if p.source_basename in self._cadence_advanced:
                    return          # this item already took its scheduling turn — a finisher retry
                                    # (fail / power requeue / disable / restart) must not re-count it
                self._cadence_advanced.add(p.source_basename)
                if p.youtube:
                    # CHANNEL ROTATION, like the TV one: record the channel just served so the
                    # next pick starts after it. all_pending() interleaves channels, but
                    # next_due() takes its HEAD — without this pointer the head was always the
                    # first channel and every other channel starved (live-caught 2026-08-21).
                    try:
                        # A warming channel's first video ran OUTSIDE the round-robin
                        # (all_pending pulls it out of the rotation), so it must NOT move
                        # the pointer: that restarted the ordinary stream at the front of
                        # the queue and cost the channels due next their turn (review-
                        # caught 2026-09-13). Pay it off instead; at zero the channel is
                        # ordinary from here on. Only an ordinary serve advances.
                        left = youtube.note_served(p.series, p.source_basename)
                        if left is None:
                            youtube.advance_rotation(p.series)
                        elif left == 0:
                            logbook.event(f"{p.series}: its first videos are through — it now "
                                          "takes ordinary turns in the YouTube rotation")
                    except Exception:
                        pass
                    # One video of the burst done. Only when the burst is COMPLETE does the
                    # N-episode countdown restart; until then the gate re-fires immediately
                    # and the next video runs back-to-back.
                    self._yt_in_burst += 1
                    if self._yt_in_burst >= self._yt_burst():
                        self._yt_in_burst = 0
                        self._tv_since_yt = 0             # cadence: restart the countdown
                elif not p.movie:                         # a TV episode
                    self._yt_in_burst = 0                 # an episode ran: any partial burst is over
                    self._tv_since_yt += 1                # one more TV episode toward the next video
                    # ONE rotation, persisted: series.advance_rotation is the single source
                    # of truth (it was an unwired twin of the old inline advance — the
                    # up-next preview reads the persisted pointer, so preview and engine
                    # now always agree, and rotation survives relaunches).
                    try:
                        self._rr = series.advance_rotation(p.series)
                    except Exception:
                        pass
                self._save_cadence()
            except Exception:
                pass

    @staticmethod
    def _topaz_working_bytes(p: EpisodePaths) -> int:
        """Bytes of this item's topaz output currently on disk: the scene-cut segment chunks (the
        no-concat design's real working set) plus the legacy single-file ProRes if one ever exists.
        MUST be called BEFORE _drop_topaz_intermediates — after the drop there is nothing to measure
        (the old gauge ran post-drop AND probed only p.prores, which the no-concat design never
        writes, so it always read 0 and feature-length YouTube items never counted as movie-sized)."""
        total = 0
        try:
            total += os.path.getsize(p.prores)
        except OSError:
            pass
        for root, _, files in os.walk(p.segdir):   # nonexistent dir → walks nothing
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total

    def _drop_topaz_intermediates(self, p: EpisodePaths):
        """The moment an item heads to the finisher, its ProRes + topaz segment chunks are dead
        weight: the native render consumed them and produced the VERIFIED DV render that the remux
        re-encodes from (the RUN_STAGES loop just confirmed stage_done('dv')). Pre-overlap
        they lingered ~35 min until cleanup; the finisher window is now HOURS and overlaps the
        next item's topaz writes — ~250-350 GB of scratch held for nothing (user-caught). The
        recovery ladder is unchanged: if the DV render were ever lost, the DV step re-runs, which
        re-runs topaz from the KEPT source/CFR — same as after any cleanup.

        NOT for a NATIVE DV item (_hand_to_finisher skips the call): it has no render — its
        remux and that remux's peak repair read these very chunks through the LUT, so they stay
        until the master passes the peak gate (stages._remux deletes them then)."""
        try:
            os.remove(p.prores)
        except OSError:
            pass
        shutil.rmtree(p.segdir, ignore_errors=True)

    def _hand_to_finisher(self, p: EpisodePaths):
        if p.movie:
            self._movie_pick = None   # its writes are done; its remux is guarded by the finisher floor
        big = p.movie
        if not big:
            # gauge by the ACTUAL working set: a feature-length YouTube video's topaz output is
            # movie-sized too. Measured BEFORE the drop below — the old getsize(p.prores) ran
            # after the drop (and only probed the legacy single-file name the no-concat design
            # never writes), so it always raised OSError and `big` stayed False (user-caught).
            big = self._topaz_working_bytes(p) > MOVIE_SIZED_BYTES
        # A NATIVE item (claimed by the lane; _native_gate just confirmed it ready) KEEPS its
        # chunks: they are its remux's source. Every other item drops them, as always — except
        # a native one whose master already passed ('encoded': re-picked after a park). It has
        # no chunks left, and its segdir is only the marker proving that master is this item's
        # Topaz + DV work: dropping it would re-run Topaz if the upload parked again.
        claimed = _native_claimed(p)
        native = claimed and _native_holds_chunks(p)
        if native:
            logbook.event(f"{transfer.display_name(p.ep)}: keeping "
                          f"{self._topaz_working_bytes(p) / 1024 ** 3:.0f} GiB of Topaz chunks "
                          f"for the native remux")
        elif not claimed:
            self._drop_topaz_intermediates(p)   # frees ~250-350 GB the finisher never reads
        self._advance_cadence_at_handoff(p)
        with self._finisher_lock:
            self._in_finisher.add(self._skip_key(p))
            if big:
                self._in_finisher_movies.add(self._skip_key(p))
            if native:
                self._native_fin[self._skip_key(p)] = p.segdir
            d = self._finisher_descriptor(p)     # record DURABLE ownership so a deactivate/relaunch
            self._finisher_persisted[self._desc_cid(d)] = d   # mid-remux RESUMES it (see _finisher_reconcile)
            self._save_finisher_persisted_locked()
        self._finish_q.put(p)
        self.state.update(stage=None, progress=None, stage_active=False,
            message=f"{transfer.display_name(p.ep)} → finisher (remux/upload continue in the background)")

    def _lane_eta(self, lane: int, info: dict, stage):
        """Seconds left for a finisher lane — the TWO-REGIME estimate (see engine/eta.py).

        The old estimator extrapolated the whole remainder at whatever rate it was currently
        measuring, which is why a remux read ~4h46m while Topaz ran and only became honest once
        Topaz ended: roughly 70% of the remaining work actually runs SOLO, after the run thread
        parks at the DV gate waiting for this very remux.

            ETA = min(E_self, E_other) + max(0, E_self - E_other) / k

        Returns None until the current regime has been measured enough to be worth showing."""
        frames, total = info.get("frames"), info.get("total")
        book_key = (lane, stage, id(self))
        prev = self._lane_ticks.get(lane)
        now = time.monotonic()
        # A new stage or a restart starts a fresh book: rates from a different stage (or a
        # different attempt's replayed frames) are not evidence about this one.
        if prev is None or prev[0] != stage or (frames is not None and frames < prev[1]):
            self._lane_books[lane] = eta_math.RateBook()
            self._lane_ticks[lane] = (stage, frames if frames is not None else 0, now)
            return None
        if frames is None or not total:
            return None

        run_stage = self.state.get("stage")
        run_active = bool(self.state.get("stage_active"))
        # Is the OTHER lane encoding right now? Two x265 runs halve each other, and calling
        # that "solo" banks the halved rate as this lane's best case.
        other = self.state.get("finishing2" if lane == 1 else "finishing") or {}
        other_live = (other.get("stage") == "remux" and other.get("pct") is not None
                      and not other.get("holding"))
        regime = eta_math.regime_of(run_stage=run_stage, run_active=run_active,
                                    other_lane_live=other_live)
        book = self._lane_books.setdefault(lane, eta_math.RateBook())
        # The gate inside tick() is what keeps the resume REPLAY BURST out of the window — on
        # every restart dvcap re-fires one callback per finished segment, and the old estimator
        # swallowed that into its rate and read ~45x too low for hours afterwards.
        book.tick(regime, frames - prev[1], now - prev[2])
        self._lane_ticks[lane] = (stage, frames, now)

        # The post-encode tail (concat, mux, verify, peak-measure) is invisible to progress, so
        # it is added to every estimate -- otherwise the countdown reaches 0 with minutes of real
        # work left, which is the most obviously wrong thing an ETA can do.
        tail = eta_math.tail_estimate(total) if stage == "remux" else 0.0
        rate = book.rate(regime)
        if rate is None or rate <= 0:
            return None
        if frames >= total:                         # encoding done; only the tail remains
            return round(tail, 1)
        e_self = (total - frames) / rate            # this regime's honest extrapolation
        if regime != eta_math.CONTENDED or not eta_math.correction_applies(
                run_stage=run_stage, run_active=run_active):
            return round(e_self + tail, 1)          # solo

        # Prefer THIS item's own measured ratio the moment it exists — a same-item comparison
        # cancels the scene-complexity confound that makes cross-item ratios noisy.
        k = book.k_observed() or self._eta_k()
        other = (self.state.get("progress") or {}).get("eta_secs")
        return round(eta_math.two_phase_eta(e_self, other, eta_math.clamp_k(k)) + tail, 1)

    def _eta_k(self) -> float:
        """The learned solo/contended speed-up, shrunk toward the physical prior."""
        try:
            return eta_math.shrink_k(eta_model.load().get("k_samples") or [])
        except Exception:
            return eta_math.K_PRIOR

    def _record_k(self, lane: int):
        """Bank this item's own observed k when its lane finishes, if it is trustworthy.

        Every remux gets a solo phase before it ends (the DV gate holds the next item's DV step
        until it completes), so in steady state each item contributes one clean sample."""
        try:
            book = self._lane_books.get(lane)
            k = book.k_observed() if book else None
            if k is not None:
                eta_model.add_k_sample(eta_math.clamp_k(k))
        except Exception:
            pass

    def _scratch_reaper(self):
        """While activated: sweep_stale_workfiles every STALE_SWEEP_SECONDS (the first one shortly
        after activation, once the queue caches have warmed). Never raises."""
        wait = STALE_FIRST_SWEEP_SECONDS
        while self._enabled:
            if self._sleep_while_enabled(wait):
                break
            wait = STALE_SWEEP_SECONDS
            try:
                sweep_stale_workfiles()
            except Exception as e:  # noqa: BLE001 — housekeeping must never cost the run
                logbook.exception("scratch reaper", e)

    def _sleep_while_enabled(self, secs) -> bool:
        """Sleep `secs` in short steps; True as soon as the run is deactivated."""
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if not self._enabled:
                return True
            time.sleep(min(5.0, max(0.0, end - time.monotonic())))
        return not self._enabled

    def _set_finishing_progress(self, info):
        """The finisher's own progress surface (state['finishing']) — NEVER _set_progress, whose
        ETA window state is single-slot and belongs to the run thread."""
        f = dict(self.state.get("finishing") or {})
        if info.get("waiting"):            # the shared NAS transfer slot is taken (transfer.nas_slot)
            f["holding"] = info["waiting"]
        elif str(f.get("holding") or "").startswith("waiting for another"):
            f.pop("holding", None)
        f.update({"stage": info.get("stage") or f.get("stage"), "pct": info.get("pct"),
                  "frames": info.get("frames"), "total": info.get("total"),
                  # segment bar (remux is segmented like topaz); explicit so a non-segmented stage
                  # (upload) CLEARS the stale remux notches instead of inheriting them via `f`.
                  "notches": info.get("notches"), "seg_done": info.get("seg_done"),
                  "seg_total": info.get("seg_total"),
                  # peak-repair pass (post-100%): which segment is being re-capped. Explicit
                  # like the notches, so an ordinary tick clears a finished repair's hint.
                  "repair_seg": info.get("repair_seg"), "repair_k": info.get("repair_k"),
                  "repair_of": info.get("repair_of"), "repair_done": info.get("repair_done"),
                  "repair_total": info.get("repair_total"),
                  # fast-remux labeled step (inject/ship) — self-clears like the notches
                  "step": info.get("step"),
                  "elapsed_secs": round(self._fin_elapsed_value(), 1)})
        # THE HELPER's segment layout (stages.SegmentLayout) — explicit like the notches, so a
        # tick without the helper (or the next item) CLEARS them instead of inheriting them
        f.update({k: info.get(k) for k in HELPER_LANE_KEYS})
        # the lettered stages (stagebar) — explicit too, so a stage-less tick clears them
        f.update({k: info.get(k) for k in stagebar.FIELDS})
        # ETA from THIS attempt's live rate. The elapsed stopwatch deliberately ACCUMULATES
        # across killed attempts (user-dictated), so elapsed×remaining/pct read ~38 h after a
        # remux restart; anchoring frames/time at attempt start gives the real number.
        e = self._lane_eta(1, info, f.get("stage"))
        if e is None:
            f.pop("eta_secs", None)
        else:
            f["eta_secs"] = e
        self.state["finishing"] = f
        mono = time.monotonic()
        if self._fin_el_key and mono - self._fin_el_save > 30:   # crash-checkpoint, like the run thread's
            with _ELAPSED_LOCK:
                m = _elapsed_map(); m[self._fin_el_key] = round(self._fin_elapsed_value(), 1); _elapsed_write(m)
            self._fin_el_save = mono

    def _set_finishing2_progress(self, info):
        """The 2nd remux lane's progress surface (state['finishing2']) — a lightweight mirror of
        _set_finishing_progress. It keeps its own RateBook (see _lane_eta); the elapsed
        bookkeeping stays single-slot on lane 1. Without an ETA here the UI could only ever say
        "Remux x2 - 3% / 41%" with no time against the slower lane."""
        f = dict(self.state.get("finishing2") or {})
        if info.get("waiting"):            # the shared NAS transfer slot is taken (transfer.nas_slot)
            f["holding"] = info["waiting"]
        elif str(f.get("holding") or "").startswith("waiting for another"):
            f.pop("holding", None)
        f.update({"stage": info.get("stage") or f.get("stage"), "pct": info.get("pct"),
                  "frames": info.get("frames"), "total": info.get("total"),
                  "notches": info.get("notches"), "seg_done": info.get("seg_done"),
                  "seg_total": info.get("seg_total"),
                  "repair_seg": info.get("repair_seg"), "repair_k": info.get("repair_k"),
                  "repair_of": info.get("repair_of"), "repair_done": info.get("repair_done"),
                  "repair_total": info.get("repair_total"),
                  "step": info.get("step")})
        f.update({k: info.get(k) for k in HELPER_LANE_KEYS})
        f.update({k: info.get(k) for k in stagebar.FIELDS})
        e = self._lane_eta(2, info, f.get("stage"))
        if e is None:
            f.pop("eta_secs", None)
        else:
            f["eta_secs"] = e
        self.state["finishing2"] = f

    def _finisher(self):
        """Daemon worker: drains _finish_q one item at a time (so there is never more than one
        x265/upload in flight). Ownership is DURABLE: an item stays on _finisher_persisted from
        hand-off until it terminally completes (uploaded) or parks, so a dropped/failed item is
        re-queued by _finisher_reconcile (idle tick + enable), NOT by the run thread — selection
        excludes _finisher_persisted_keys(). Its stage_done fast-path skips already-finished stages.
        POWER (review-caught): a power pause sets _finish_abort but does NOT disable the run, so
        this loop must NOT blindly clear the abort and start the next item — it re-checks power
        BEFORE every item and REQUEUES (keeping ownership, so selection can't double-pick) while
        insufficient. The clear only happens right after power is confirmed sufficient."""
        from stages import run_stage
        while True:
            try:
                p = self._finish_q.get(timeout=2)
            except queue.Empty:
                if self._enabled:                # idle → re-queue any durable item that fell out of the
                    self._finisher_reconcile()   # queue (relaunch, or the disable→enable discard race)
                continue
            requeued = False
            try:
                if not self._enabled:
                    continue      # drop; the finally re-exposes it to selection for the next arm
                if self._power_paused or self._power_ok()[0] == "pause":
                    self._finish_q.put(p)          # hold WITHOUT losing ownership — never encode
                    requeued = True                # or upload on battery
                    time.sleep(10)
                    continue
                self._finish_abort.clear()         # safe: power confirmed sufficient just above
                self._finish_item(p, run_stage)
            except Exception as e:
                logbook.exception(f"finisher {p.ep}", e)
            finally:
                if not requeued:
                    with self._finisher_lock:
                        self._in_finisher.discard(self._skip_key(p))
                        self._in_finisher_movies.discard(self._skip_key(p))
                    self._record_k(1)   # bank this item's own solo/contended ratio
                    self.state["finishing"] = None

    def _finisher2(self):
        """SECOND remux lane. Runs whenever >=2 topaz-done items need finishing at once (an item
        queued behind a busy primary lane — e.g. a re-picked movie whose GPU stages were already
        done, or a chunk-lane item handed off beside a remux): it remuxes the queued item CONCURRENTLY so the backlog
        clears ~2x faster. Never splits a single item's work (needs the primary lane busy AND an
        item waiting); uploads still serialize via _upload_lock. Ownership/abort/power mirror the
        primary finisher."""
        from stages import run_stage
        while True:
            if not self._enabled or not self._lane2_should_help():
                time.sleep(2); continue
            try:
                p = self._finish_q.get_nowait()
            except queue.Empty:
                continue
            requeued = False
            try:
                if not self._enabled:
                    continue                              # drop; finally re-exposes it to selection next arm
                if self._power_paused or self._power_ok()[0] == "pause" or self._finish_abort.is_set():
                    self._finish_q.put(p); requeued = True; time.sleep(5); continue
                self._finish_item(p, run_stage, lane=2)
            except Exception as e:
                logbook.exception(f"finisher2 {p.ep}", e)
            finally:
                if not requeued:
                    with self._finisher_lock:
                        self._in_finisher.discard(self._skip_key(p))
                        self._in_finisher_movies.discard(self._skip_key(p))
                    self._record_k(2)   # bank this item's own solo/contended ratio
                    self.state["finishing2"] = None

    def _finish_item(self, p: EpisodePaths, run_stage, lane=1):
        ep_disp = transfer.display_name(p.ep)
        fin_key = "finishing" if lane == 1 else "finishing2"
        prog = self._set_finishing_progress if lane == 1 else self._set_finishing2_progress
        # FAST-PATH TAG for dv_must_wait's 2-at-once exception: probed ONCE from the
        # ORIGINAL source (the local copy lives until cleanup; the CFR would mis-probe).
        import plan as plan_mod
        try:
            fast = plan_mod.plan_for(p.source).get("topaz") in ("rpu-only", "dv-only")
        except Exception:
            fast = False
        for st in FINISH_STAGES:
            if not self._enabled or self._finish_abort.is_set():
                return
            if stage_done(st, p):
                continue
            # AI OUTPAINTING EXCLUSIVITY: while the run thread outpaints, the finisher does
            # NOTHING — not remux, not upload, not cleanup. The remux hold below covers only
            # remux (and only via _remux_must_wait); this covers the whole tail, so no other
            # step for any other item overlaps the stage. Everything here is resumable or
            # idempotent, so holding costs nothing but latency.
            while (self._extend_active.is_set() and self._enabled
                   and not self._finish_abort.is_set()):
                self.state[fin_key] = {**(self.state.get(fin_key) or {}),
                                       "ep": ep_disp, "stage": st, "fast": fast,
                                       "holding": "AI outpainting has the machine"}
                time.sleep(5)
            if not self._enabled or self._finish_abort.is_set():
                return
            self._reclaim_for_pipeline()   # same pipeline>queue guarantee for the finisher's writes
            self.state[fin_key] = {"ep": ep_disp, "stage": st, "pct": None, "fast": fast,
                                   # so abandon_series can tell whose work this lane is doing
                                   "series": p.series, "source": p.source_basename,
                                   "movie": bool(p.movie), "youtube": bool(p.youtube)}
            if lane == 1:
                ekey = p.source_basename + "|" + st
                self._fin_elapsed_begin(ekey)
            if st == "upload":
                with self._upload_lock:               # one NAS push at a time even with 2 remux lanes
                    ok, msg = run_stage(st, p, abort=self._finish_abort, progress=prog)
            elif st == "remux":
                # PREEMPTION: while a sibling app's lease or AI outpainting has the machine, a
                # remux neither starts nor keeps encoding — it holds here, and an in-flight x265
                # yields at its next ~5-min segment (should_pause) with every finished segment
                # kept. When the claim ends, the retry resumes in place.
                while True:
                    while (self._remux_must_wait(lane) and self._enabled
                           and not self._finish_abort.is_set()):
                        # MERGE, never replace. Replacing dropped series/source/movie/youtube, and
                        # abandon_series matches lanes on exactly those keys — so abandoning a show
                        # whose remux was held here silently failed to abort the lane or sweep its
                        # scratch. Keeping them also lets the UI show the last-known % while held.
                        self.state[fin_key] = {**(self.state.get(fin_key) or {}),
                                               "ep": ep_disp, "stage": st, "fast": fast,
                                               "holding": ("AI outpainting has the machine"
                                                           if self._extend_active.is_set()
                                                           else "a sibling app has the machine")}
                        time.sleep(5)
                    if not self._enabled or self._finish_abort.is_set():
                        return
                    self.state[fin_key] = {"ep": ep_disp, "stage": st, "pct": None, "fast": fast,
                                   # so abandon_series can tell whose work this lane is doing
                                   "series": p.series, "source": p.source_basename,
                                   "movie": bool(p.movie), "youtube": bool(p.youtube)}
                    ok, msg = run_stage(st, p, abort=self._finish_abort, progress=prog,
                                        should_pause=lambda: self._remux_must_wait(lane))
                    if not ok and str(msg).startswith("paused:"):
                        continue               # benign yield — go back to the hold
                    break
            else:
                ok, msg = run_stage(st, p, abort=self._finish_abort, progress=prog)
            if ok:
                if lane == 1:
                    self._fin_elapsed_done(ekey)
                self._fail_counts.pop(self._skip_key(p), None)     # forward progress clears the fail streak
            elif lane == 1:
                self._fin_elapsed_pause()
            if ok and st == "upload":   # now has a DV master → COMPLETION side-effects only
                # (cadence/round-robin already advanced at HAND-OFF on the run thread — see
                # _advance_cadence_at_handoff; re-advancing here would double-count)
                with self._cadence_lock:                      # its turn is fully spent — a future
                    self._cadence_advanced.discard(p.source_basename)   # full REDO is a NEW turn
                    self._save_cadence()
                try:
                    if p.youtube:                             # a YouTube video finished
                        vid = youtube.video_id(p.source_basename)
                        youtube.mark_done(vid)
                        youtube.clear_resume_first(p.series)  # completed → no longer 'first on resume'
                        youtube.refresh_videos(p.series)      # channel stays queued (standing sub)
                        self._sync_youtube_collections()      # its channel collection + upload-day dates in Plex
                    elif p.movie:                             # a queued movie finished (keyed off the
                        movies.remove_selected(p.source_basename)   # ITEM, not queue membership — a movie
                        movies.refresh_library()                    # removed mid-pipeline is still a movie,
                                                                    # NOT a TV ep
                    else:                                     # a TV episode finished
                        series.forget_episode(p.series, p.ep)  # out of the cached queue NOW —
                        series.refresh_queue(p.series)          # the re-list can fail (NAS down)
                        movies.decrement_positions()          # an episode finished → every movie advances
                except Exception:
                    pass
            if not ok:
                if self._finish_abort.is_set() or not self._enabled:
                    return                                # stop/pause abort — not an episode failure
                # AN OUTAGE IS NOT THE ITEM'S FAULT. A finished master failing to upload
                # because the NAS is unreachable burned a fail count per attempt and parked
                # in ~10 minutes of network blip (Brokeback Mountain, 2026-08-25) — the run
                # thread's downloads have had a no-fault "NAS unreachable — retrying" hold
                # for months; the finisher now gets the same. Verified by probing the NAS,
                # not by matching the failure message. Genuine refusals still count.
                if st == "upload" and (self._overload_fault(msg) or self._nas_unreachable()):
                    why = "NAS overloaded" if transfer.nas_busy() else "NAS unreachable"
                    logbook.event(f"{ep_disp}: upload waiting — {why} "
                                  f"(not counted against the item)")
                    time.sleep(30)
                    return
                n = self._fail_counts.get(self._skip_key(p), 0) + 1
                self._fail_counts[self._skip_key(p)] = n
                if n >= _max_episode_fails():
                    self._parked.add(self._skip_key(p))
                    self._fail_counts.pop(self._skip_key(p), None)
                    with self._cadence_lock:       # finisher thread — never race the run thread
                        self._cadence_advanced.discard(p.source_basename)   # parked: turn spent, done
                        if p.youtube:
                            self._tv_since_yt = 0
                        self._save_cadence()
                    self._finisher_persist_remove(p)   # parked → terminal; stop resuming it every arm
                    if _native_holds_chunks(p):
                        # A NATIVE item parked here still holds its ~130-190 GiB of Topaz chunks
                        # (kept for its remux) — sweep them like a run-thread park does. A rendered
                        # item keeps its render as before: the finisher park never swept those —
                        # nor one whose master already passed ('encoded', e.g. parked at upload):
                        # its chunks are gone, and the master + marker resume it at upload.
                        try:
                            self._sweep_parked_files(p, ep_disp)
                        except Exception as e:
                            logbook.exception(f"sweeping parked files for {ep_disp}", e)
                    logbook.failure(f"{p.ep}: parked after {n} failures at {st} — skipping so the "
                                    f"series keeps moving (last: {' '.join(str(msg).split())[-120:]})")
                else:
                    time.sleep(30)   # brief backoff; the item re-enters selection on return and
                                     # fast-paths back here through its stage_done RUN_STAGES
                return
        # Every FINISH_STAGE — remux, upload AND cleanup — completed. Only NOW is the item truly
        # terminal: drop it from the durable work-list. Removing at the earlier 'upload' boundary
        # left a window where a deactivate/relaunch between upload and cleanup dropped the item, so
        # cleanup never re-ran on resume and its ~250-350 GB working set leaked (review-caught).
        self._finisher_persist_remove(p)


# module-level singleton the dashboard server drives
ORCH = Orchestrator()
