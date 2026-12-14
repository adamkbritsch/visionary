"""Early export of a movie's finished Topaz chunks (chunkstore, chunkexport, and what Topaz, the
render spec and the render do with an exported chunk). User, 2026-12-13: "when a movie seems like
it'll run out of space, export enough of its segments through the pipeline to free up that space"."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import types
import unittest
from collections import namedtuple
from unittest import mock

import chunkexport
import chunkstore
import dvcap
import dvnative
import nativelane
import nativerender as NR
import topaz

GiB = 1024 ** 3
Usage = namedtuple("Usage", "total used free")


def _write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _record(segdir, name, *, start=0, frames=100, size=1000, mtime_ns=5, piece=b"PIECE",
            measure=True, version=chunkstore.VERSION, **extra):
    """A whole export of chunk `name` on disk (its files, then its record)."""
    _write(chunkstore.piece_path(segdir, name), piece)
    m = (measure if isinstance(measure, dict) else {"with_l4": True}) if measure else None
    if measure:
        b, side, l4 = chunkstore.measure_paths(segdir, name)
        _write(b, b"bin")
        _write(side, b"{}")
        _write(l4, b"[]")
    rec = {"version": version, "file": name, "start": start, "frames": frames, "size": size,
           "mtime_ns": mtime_ns, "probe": {"width": 3840, "height": 2160,
                                           "r_frame_rate": "24000/1001", "codec_name": "prores"},
           "measure": m, "encode": {"kbps": 60000}, "piece_size": len(piece)}
    rec.update(extra)
    with open(chunkstore.record_path(segdir, name), "w") as f:
        json.dump(rec, f)
    return rec


class Store(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_a_whole_export_reads_back(self):
        _record(self.d, "seg_0003.mov", start=300, frames=120)
        r = chunkstore.record(self.d, "seg_0003.mov")
        self.assertEqual((r["start"], r["frames"]), (300, 120))
        self.assertEqual(list(chunkstore.exported(self.d)), ["seg_0003.mov"])

    def test_a_piece_of_the_wrong_size_is_not_whole(self):
        _record(self.d, "seg_0000.mov")
        _write(chunkstore.piece_path(self.d, "seg_0000.mov"), b"short")
        with open(chunkstore.record_path(self.d, "seg_0000.mov")) as f:
            rec = json.load(f)
        rec["piece_size"] = 999
        with open(chunkstore.record_path(self.d, "seg_0000.mov"), "w") as f:
            json.dump(rec, f)
        self.assertIsNone(chunkstore.record(self.d, "seg_0000.mov"))
        self.assertEqual(chunkstore.exported(self.d), {})

    def test_a_missing_measurement_is_not_whole(self):
        _record(self.d, "seg_0000.mov")
        os.remove(chunkstore.measure_paths(self.d, "seg_0000.mov")[2])     # the L4
        self.assertIsNone(chunkstore.record(self.d, "seg_0000.mov"))

    def test_an_sdr_export_needs_no_measurement(self):
        _record(self.d, "seg_0000.mov", measure=False)
        self.assertIsNotNone(chunkstore.record(self.d, "seg_0000.mov"))

    def test_another_version_or_another_file_is_not_this_export(self):
        _record(self.d, "seg_0000.mov", version=99)
        self.assertIsNone(chunkstore.record(self.d, "seg_0000.mov"))
        _record(self.d, "seg_0001.mov", file="seg_0009.mov")
        self.assertIsNone(chunkstore.record(self.d, "seg_0001.mov"))

    def test_no_store_is_no_exports(self):
        self.assertEqual(chunkstore.exported(self.d), {})
        self.assertIsNone(chunkstore.record(self.d, "seg_0000.mov"))

    def test_file_stats_come_off_the_record_once_the_file_is_gone(self):
        path = os.path.join(self.d, "seg_0000.mov")
        _write(path, b"12345")
        self.assertEqual(chunkstore.file_stats(path)[0], 5)
        _record(self.d, "seg_0000.mov", size=9_500_000_000, mtime_ns=1234)
        os.remove(path)
        self.assertEqual(chunkstore.file_stats(path), (9_500_000_000, 1234))
        with self.assertRaises(OSError):
            chunkstore.file_stats(os.path.join(self.d, "seg_0001.mov"))

    def test_discard_leaves_nothing_whole(self):
        _record(self.d, "seg_0000.mov")
        chunkstore.discard(self.d, "seg_0000.mov")
        self.assertIsNone(chunkstore.record(self.d, "seg_0000.mov"))
        self.assertFalse(os.path.exists(chunkstore.piece_path(self.d, "seg_0000.mov")))


class TopazKeepsAnExportedChunk(unittest.TestCase):
    """Topaz never encodes an exported chunk again, and still counts the item done."""

    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _run(self, encoded):
        def frames(path, *a, **k):
            return 1200 if os.path.basename(path) in encoded and os.path.exists(path) else 0

        def run(cmd, env, *, abort=None, on_progress=None):
            out = cmd[-1]
            _write(out, b"prores")
            encoded.add(os.path.basename(out))
            return 0, 1200, False, ""
        with mock.patch.object(topaz, "media_timing", return_value=(24.0, 100.0)), \
             mock.patch.object(topaz, "_frame_count", side_effect=frames), \
             mock.patch.object(topaz, "total_frames", return_value=2400), \
             mock.patch.object(topaz, "_cached_scene_frames", return_value=[1200]), \
             mock.patch.object(topaz, "source_color", return_value=None), \
             mock.patch.object(topaz, "probe", return_value={"ok": 1}), \
             mock.patch.object(topaz, "is_valid_upscale", return_value=True), \
             mock.patch.object(topaz, "_run_ffmpeg", side_effect=run) as rf:
            res = topaz.upscale_resumable("/in.mp4", segdir=self.d, target_seconds=10)
        return res, rf

    def test_the_exported_chunk_is_skipped_and_listed(self):
        _record(self.d, "seg_0000.mov", start=0, frames=1200)
        res, rf = self._run(set())
        self.assertTrue(res.ok, res.error_tail)
        self.assertEqual([os.path.basename(c.args[0][-1]) for c in rf.call_args_list],
                         ["seg_0001.mov"])                 # only the chunk not made yet
        m = topaz.read_manifest(self.d)
        self.assertEqual([(s["file"], s["start"], s["frames"]) for s in m["segments"]],
                         [("seg_0000.mov", 0, 1200), ("seg_0001.mov", 1200, 1200)])

    def test_an_export_of_another_start_is_not_that_chunk(self):
        _record(self.d, "seg_0000.mov", start=7, frames=1200)
        _res, rf = self._run(set())
        self.assertEqual(len(rf.call_args_list), 2)       # chunk 0 made again

    def test_every_chunk_exported_is_done(self):
        _record(self.d, "seg_0000.mov", start=0, frames=1200)
        _record(self.d, "seg_0001.mov", start=1200, frames=1200)
        res, rf = self._run(set())
        self.assertTrue(res.ok)
        rf.assert_not_called()

    def test_segments_complete_takes_an_export_for_its_chunk(self):
        topaz.write_manifest(self.d, 24, [{"file": "seg_0000.mov", "start": 0, "frames": 100},
                                          {"file": "seg_0001.mov", "start": 100, "frames": 50}])
        _write(os.path.join(self.d, "seg_0001.mov"))
        with mock.patch.object(topaz, "_frame_count",
                               side_effect=lambda p, *a, **k: 50 if p.endswith("1.mov") else 0):
            self.assertFalse(topaz.segments_complete(self.d))          # chunk 0 is nowhere
            _record(self.d, "seg_0000.mov", start=0, frames=100)
            self.assertTrue(topaz.segments_complete(self.d))
            _record(self.d, "seg_0000.mov", start=0, frames=99)        # not that chunk
            self.assertFalse(topaz.segments_complete(self.d))


class Planning(unittest.TestCase):
    def test_chunk_plan_names_chunks_as_topaz_does(self):
        self.assertEqual(chunkexport.chunk_plan([100, 250, 300]),
                         [("seg_0000.mov", 0, 100), ("seg_0001.mov", 100, 150),
                          ("seg_0002.mov", 250, 50)])

    def test_shortfall(self):
        self.assertEqual(chunkexport.shortfall(100, 30, 60), 0)     # 70 left >= 60
        self.assertEqual(chunkexport.shortfall(100, 50, 60), 10)
        self.assertEqual(chunkexport.shortfall(10, 50, 60), 100)

    def test_only_movies_on_a_topaz_chunk_route(self):
        movie = types.SimpleNamespace(movie=True)
        ep = types.SimpleNamespace(movie=False)
        self.assertTrue(chunkexport.allowed(movie, "movie_sdr_topaz"))
        self.assertTrue(chunkexport.allowed(movie, "hdr_topaz"))
        self.assertFalse(chunkexport.allowed(ep, "tv_sdr_topaz"))
        self.assertFalse(chunkexport.allowed(movie, "rpu_only"))

    def test_a_gated_or_source_copy_render_cannot_use_exports(self):
        base = NR.RenderSpec(inputs=[[0, "/a.mov"], [10, None]], fps="24", kbps=60000, cap_mbps=0)
        self.assertIsNone(chunkexport.eligible_spec(base))
        gated = NR.RenderSpec(inputs=[[0, "/a.mov"], [10, None]], fps="24", kbps=60000, cap_mbps=50)
        self.assertIn("peak gate", chunkexport.eligible_spec(gated))

    def test_status_counts_finished_exported_and_remaining(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        plan = chunkexport.chunk_plan([100, 200, 300, 400])
        _record(d, "seg_0000.mov", start=0, frames=100)
        _write(os.path.join(d, "seg_0001.mov"), b"a" * 400)     # finished
        _write(os.path.join(d, "seg_0002.mov"), b"b" * 120)     # being written: not finished
        with mock.patch.object(topaz, "chunk_valid",
                               side_effect=lambda p, n: p.endswith("seg_0001.mov")):
            st = chunkexport.status(d, plan)
        self.assertEqual([x[0] for x in st.exportable], ["seg_0001.mov"])
        self.assertEqual(st.exported, ["seg_0000.mov"])
        self.assertEqual(st.remaining_frames, 200)
        self.assertEqual(st.bytes_per_frame, 4.0)
        self.assertEqual(st.remaining_bytes, int(200 * 4 * chunkexport.REMAINING_MARGIN))


def _base(path="/s/seg_0000.mov", frames=100, sdr=False, lut=None):
    return NR.RenderSpec(inputs=[[0, path], [frames, None]], fps="24000/1001", kbps=60000,
                         cap_mbps=0, lut=lut, sdr=sdr)


class MakeRoom(unittest.TestCase):
    """make_room exports finished chunks, oldest first, only while the projection falls short."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = types.SimpleNamespace(segdir=self.d, movie=True)
        self.free = {"bytes": 0}
        self.exported = []

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _usage(self, _path):
        return Usage(10_000 * GiB, 0, self.free["bytes"])

    def _go(self, done, free_gb, need_gb, chunk_gb=10, piece_gb=1, ends=(100, 200, 300, 400)):
        """`done` chunks finished on disk at chunk_gb each; each export frees chunk - piece."""
        for i in range(done):
            _write(os.path.join(self.d, topaz.segment_name(i)))
        self.free["bytes"] = int(free_gb * GiB)

        def export(segdir, base, name, a, n, **kw):
            os.remove(os.path.join(segdir, name))
            _record(segdir, name, start=a, frames=n)
            self.free["bytes"] += int((chunk_gb - piece_gb) * GiB)
            self.exported.append(name)
        bpf = chunk_gb * GiB / 100
        real_status = chunkexport.status

        def status(segdir, plan):
            st = real_status(segdir, plan)
            st.bytes_per_frame = bpf
            return st
        with mock.patch.object(topaz, "chunk_valid", side_effect=lambda p, n: os.path.exists(p)), \
             mock.patch.object(chunkexport, "status", side_effect=status), \
             mock.patch.object(chunkexport, "store_need", return_value=int(need_gb * GiB)), \
             mock.patch.object(chunkexport, "export", side_effect=export):
            return chunkexport.make_room(self.p, _base(), list(ends), usage_fn=self._usage)

    def test_nothing_exported_while_the_projection_fits(self):
        # 2 chunks left to write (~21 GiB with the margin) out of 100 GiB: 79 left >= 60
        self.assertEqual(self._go(done=2, free_gb=100, need_gb=60), 0)
        self.assertEqual(self.exported, [])

    def test_exports_oldest_first_until_it_fits(self):
        # 2 left ≈ 21 GiB; free 50 -> 29 left, short of 60 by 31: four exports of 9 GiB... but only
        # two finished chunks exist, so both go and it stops there
        self.assertEqual(self._go(done=2, free_gb=50, need_gb=60), 2)
        self.assertEqual(self.exported, ["seg_0000.mov", "seg_0001.mov"])

    def test_stops_as_soon_as_it_fits(self):
        # 1 left ≈ 10.5 GiB; free 62 -> 51.5 left, short of 60 by 8.5: one export (9 GiB) is enough
        self.assertEqual(self._go(done=3, free_gb=62, need_gb=60), 1)
        self.assertEqual(self.exported, ["seg_0000.mov"])

    def test_abort_stops_it(self):
        ev = threading.Event()
        ev.set()
        with self.assertRaises(dvnative.Aborted):
            chunkexport.make_room(self.p, _base(), [100], abort=ev, usage_fn=self._usage)


class ExportOne(unittest.TestCase):
    """export(): measured, encoded, recorded — and only then the ProRes deleted."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "seg_0002.mov")
        _write(self.path, b"P" * 1000)
        self.base = _base(path=os.path.join(self.d, "seg_0000.mov"))
        self.ample = lambda _p: Usage(2000 * GiB, 0, 1000 * GiB)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _fake_measure(self, chunks, work, **kw):
        os.makedirs(work, exist_ok=True)
        _write(os.path.join(work, "chunk_0000.bin"), b"bin")
        _write(os.path.join(work, "chunk_0000.bin.l1.json"), b"{}")
        _write(os.path.join(work, "chunk_0000.l4.json"), b"[]")
        self.measured = (chunks, kw)
        return {}

    def _fake_run(self, cmd, *a, **k):
        _write(cmd[-1], b"HEVC" * 10)
        return 0.0

    def _export(self, frames_out=200, **kw):
        with mock.patch.object(topaz, "chunk_valid", return_value=True), \
             mock.patch.object(dvnative, "analyze_chunks", side_effect=self._fake_measure), \
             mock.patch.object(NR, "_run", side_effect=self._fake_run) as run, \
             mock.patch.object(dvcap, "count_hevc_frames", return_value=frames_out), \
             mock.patch.object(nativelane, "probe_stream", return_value={"width": 3840}):
            rec = chunkexport.export(self.d, self.base, "seg_0002.mov", 400, 200,
                                     usage_fn=kw.pop("usage_fn", self.ample), **kw)
        return rec, run

    def test_a_whole_export_then_the_prores_goes(self):
        rec, run = self._export()
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual((rec["start"], rec["frames"], rec["size"]), (400, 200, 1000))
        self.assertEqual(chunkstore.record(self.d, "seg_0002.mov")["piece_size"], 40)
        # the measurement: that chunk alone, one stream, the movie's LUT / front end / master
        chunks, kw = self.measured
        self.assertEqual(chunks, [[0, self.path], [200, None]])
        self.assertEqual(kw["streams"], 1)
        # the encode: the render's own command on that chunk alone, at the render's bitrate
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-i") + 1], self.path)
        self.assertEqual(cmd[cmd.index("-b:v") + 1], "60000k")
        self.assertFalse(os.path.exists(os.path.join(chunkstore.store_dir(self.d),
                                                     "seg_0002.measuring")))

    def test_a_piece_with_the_wrong_frame_count_deletes_nothing(self):
        with self.assertRaises(RuntimeError):
            self._export(frames_out=199)
        self.assertTrue(os.path.exists(self.path))
        self.assertIsNone(chunkstore.record(self.d, "seg_0002.mov"))

    def test_no_room_pauses_before_any_work(self):
        tight = lambda _p: Usage(2000 * GiB, 0, 31 * GiB)
        with mock.patch.object(nativelane, "floor_gb", return_value=30):
            with self.assertRaises(dvnative.Paused) as cm:
                self._export(usage_fn=tight)
        self.assertIn("paused: low disk", str(cm.exception))
        self.assertTrue(os.path.exists(self.path))

    def test_a_failed_measurement_deletes_nothing(self):
        with mock.patch.object(topaz, "chunk_valid", return_value=True), \
             mock.patch.object(dvnative, "analyze_chunks", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                chunkexport.export(self.d, self.base, "seg_0002.mov", 400, 200,
                                   usage_fn=self.ample)
        self.assertTrue(os.path.exists(self.path))

    def test_a_kill_between_record_and_delete_is_finished_next_time(self):
        _record(self.d, "seg_0002.mov", start=400, frames=200)
        with mock.patch.object(dvnative, "analyze_chunks", side_effect=AssertionError("measured")):
            rec = chunkexport.export(self.d, self.base, "seg_0002.mov", 400, 200)
        self.assertEqual(rec["start"], 400)
        self.assertFalse(os.path.exists(self.path))

    def test_an_sdr_render_measures_nothing(self):
        self.base = _base(path=os.path.join(self.d, "seg_0000.mov"), sdr=True)
        with mock.patch.object(topaz, "chunk_valid", return_value=True), \
             mock.patch.object(dvnative, "analyze_chunks", side_effect=AssertionError("measured")), \
             mock.patch.object(NR, "_run", side_effect=self._fake_run), \
             mock.patch.object(dvcap, "count_hevc_frames", return_value=200), \
             mock.patch.object(nativelane, "probe_stream", return_value={}):
            rec = chunkexport.export(self.d, self.base, "seg_0002.mov", 400, 200,
                                     usage_fn=self.ample)
        self.assertIsNone(rec["measure"])
        self.assertIsNotNone(chunkstore.record(self.d, "seg_0002.mov"))

    def test_the_render_s_own_measurement_is_copied_not_redone(self):
        mine = tuple(os.path.join(self.d, n) for n in ("u.bin", "u.bin.l1.json", "u.l4.json"))
        for m in mine:
            _write(m, b"{}")
        with mock.patch.object(dvnative, "analyze_chunks", side_effect=AssertionError("measured")):
            self._export_with(measured=mine)
        self.assertIsNotNone(chunkstore.record(self.d, "seg_0002.mov"))

    def _export_with(self, **kw):
        with mock.patch.object(topaz, "chunk_valid", return_value=True), \
             mock.patch.object(NR, "_run", side_effect=self._fake_run), \
             mock.patch.object(dvcap, "count_hevc_frames", return_value=200), \
             mock.patch.object(nativelane, "probe_stream", return_value={}):
            return chunkexport.export(self.d, self.base, "seg_0002.mov", 400, 200,
                                      usage_fn=self.ample, **kw)


class RenderStoreMode(unittest.TestCase):
    """The render with exported chunks: stats off the records, stale exports back to Topaz, the
    store's measurements adopted, the pieces joined."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.paths = [os.path.join(self.d, topaz.segment_name(i)) for i in range(3)]
        self.spec = NR.RenderSpec(inputs=[[0, self.paths[0]], [100, self.paths[1]],
                                          [200, self.paths[2]], [300, None]],
                                  fps="24000/1001", kbps=60000, cap_mbps=0)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _prints(self, **kw):
        return dict(measure=chunkexport.measure_print(self.spec),
                    encode=chunkexport.encode_print(self.spec), **kw)

    def test_input_stats_read_an_exported_chunk_off_its_record(self):
        _write(self.paths[0], b"abc")
        _write(self.paths[2], b"abcd")
        _record(self.d, "seg_0001.mov", start=100, frames=100, size=777, mtime_ns=42)
        st = NR.input_stats(self.spec)
        self.assertEqual(st[1][2:], [777, 42])
        self.assertEqual(st[0][2], 3)

    def test_any_exported_chunk_means_store_mode(self):
        p = types.SimpleNamespace(dv_render=os.path.join(self.d, "m_dv.mov"))
        self.assertFalse(NR._store_mode(p, self.spec, {}, exports=False))
        _record(self.d, "seg_0001.mov", start=100, frames=100)
        self.assertTrue(NR._store_mode(p, self.spec, {}, exports=False))

    def test_a_render_that_will_not_fit_goes_to_store_mode_when_allowed(self):
        p = types.SimpleNamespace(dv_render=os.path.join(self.d, "m_dv.mov"))
        for x in self.paths:
            _write(x)
        with mock.patch.object(NR, "_disk", return_value=(40 * GiB, 2000 * GiB)), \
             mock.patch.object(nativelane, "floor_gb", return_value=30), \
             mock.patch.object(NR, "whole_render_need", return_value=58 * GiB):
            self.assertTrue(NR._store_mode(p, self.spec, {}, exports=True))
            self.assertFalse(NR._store_mode(p, self.spec, {}, exports=False))
        with mock.patch.object(NR, "_disk", return_value=(400 * GiB, 2000 * GiB)), \
             mock.patch.object(nativelane, "floor_gb", return_value=30), \
             mock.patch.object(NR, "whole_render_need", return_value=58 * GiB):
            self.assertFalse(NR._store_mode(p, self.spec, {}, exports=True))

    def test_a_stale_export_goes_back_to_topaz(self):
        _record(self.d, "seg_0000.mov", start=0, frames=100, **self._prints())
        stale = self._prints()
        stale["encode"] = dict(stale["encode"], kbps=12345)
        _record(self.d, "seg_0001.mov", start=100, frames=100, **stale)
        with self.assertRaises(RuntimeError) as cm:
            NR._check_store(self.spec)
        self.assertIn("Topaz makes them again", str(cm.exception))
        self.assertIsNotNone(chunkstore.record(self.d, "seg_0000.mov"))
        self.assertIsNone(chunkstore.record(self.d, "seg_0001.mov"))

    def test_matching_exports_pass(self):
        for i in range(3):
            _record(self.d, topaz.segment_name(i), start=100 * i, frames=100, **self._prints())
        NR._check_store(self.spec)

    def test_the_store_s_measurements_become_the_analysis_units(self):
        _record(self.d, "seg_0001.mov", start=100, frames=100)
        work = os.path.join(self.d, "work")
        NR._adopt_measurements(self.spec, work)
        self.assertEqual(sorted(os.listdir(work)),
                         ["chunk_0001.bin", "chunk_0001.bin.l1.json", "chunk_0001.l4.json"])

    def test_pieces_join_in_order_byte_for_byte(self):
        for i, data in enumerate((b"AAA", b"BB", b"C")):
            _record(self.d, topaz.segment_name(i), start=100 * i, frames=100, piece=data)
        out = os.path.join(self.d, "enc.hevc")
        NR._join_pieces(NR._store_pieces(self.spec), out, None)
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"AAABBC")

    def test_a_chunk_without_a_piece_is_refused(self):
        _record(self.d, "seg_0000.mov", start=0, frames=100)
        with self.assertRaises(RuntimeError):
            NR._store_pieces(self.spec)

    def test_export_rest_exports_every_chunk_on_disk_in_order(self):
        p = types.SimpleNamespace(ep="M", dv_render=os.path.join(self.d, "m_dv.mov"))
        _record(self.d, "seg_0000.mov", start=0, frames=100)
        _write(self.paths[1])
        _write(self.paths[2])
        seen = []
        with mock.patch.object(chunkexport, "export",
                               side_effect=lambda segdir, spec, name, a, n, **kw:
                               seen.append((name, a, n, kw["measured"]))):
            NR._export_rest(p, self.spec, None, None, None)
        self.assertEqual([s[:3] for s in seen], [("seg_0001.mov", 100, 100),
                                                 ("seg_0002.mov", 200, 100)])
        self.assertIsNone(seen[0][3])                  # nothing measured by the render yet


class ExportBaseSpec(unittest.TestCase):
    def test_a_tv_episode_exports_nothing(self):
        import stages
        p = types.SimpleNamespace(movie=False)
        spec, why = stages.export_base_spec(p, "tv_sdr_topaz")
        self.assertIsNone(spec)
        self.assertIn("exports no chunks", why)

    def test_chunk_probe_off_the_record_keeps_only_what_was_asked(self):
        import stages
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        _record(d, "seg_0000.mov")
        info = stages._chunk_probe(os.path.join(d, "seg_0000.mov"), extra=("sample_aspect_ratio",))
        self.assertEqual(info, {"width": 3840, "height": 2160, "r_frame_rate": "24000/1001"})


class OrchestratorBoundary(unittest.TestCase):
    def test_the_hook_exports_then_answers_the_stage_s_own_yield(self):
        import orchestrator
        o = orchestrator.Orchestrator.__new__(orchestrator.Orchestrator)
        o._abort = threading.Event()
        calls = []
        o._export_for_room = lambda p, ep, sp: calls.append("export")
        poll = orchestrator.Orchestrator._export_at_boundary(o, object(), "M", lambda: calls.append("sp") or True)
        self.assertTrue(poll())
        self.assertEqual(calls, ["export", "sp"])
        o._abort.set()
        calls.clear()
        poll()
        self.assertEqual(calls, ["sp"])                 # a stopped run exports nothing

    def test_an_export_failure_never_fails_topaz(self):
        import orchestrator
        import routes
        import stages
        o = orchestrator.Orchestrator.__new__(orchestrator.Orchestrator)
        o._abort = threading.Event()
        o.state = {}
        o._skip_key = lambda p: "k"
        p = types.SimpleNamespace(movie=True, source_basename="m.mkv", segdir="/nowhere")
        with mock.patch.object(routes, "item_route", return_value="movie_sdr_topaz"), \
             mock.patch.object(stages, "_read_topaz_bounds", return_value=[100]), \
             mock.patch.object(stages, "export_base_spec", return_value=(_base(), "")), \
             mock.patch.object(chunkexport, "make_room", side_effect=OSError("disk gone")), \
             mock.patch.object(orchestrator.logbook, "event") as ev:
            self.assertEqual(o._export_for_room(p, "M", lambda: False), 0)
            self.assertEqual(o._export_for_room(p, "M", lambda: False), 0)
        self.assertEqual(ev.call_count, 1)              # logged once per reason


@unittest.skipUnless(shutil.which(NR.FFMPEG) or os.path.exists(NR.FFMPEG), "ffmpeg missing")
class StoreRenderRealTools(unittest.TestCase):
    """REAL tools end to end (the measurement alone faked, as in test_nativerender): a movie's
    three chunks, one exported while "Topaz" runs and the rest in store mode at the DV step, come
    out as a render the orchestrator's gates accept — every frame, DV 8.1, the RPU whole — with
    every chunk's ProRes deleted and its piece in the store."""
    FPS = "24000/1001"
    N = 24

    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.segdir = os.path.join(cls.d, "M_prob4_upscaled.segments")
        os.makedirs(cls.segdir)
        cls.paths = []
        for i in range(3):
            path = os.path.join(cls.segdir, topaz.segment_name(i))
            r = subprocess.run([NR.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                                "-i", f"testsrc2=size=1280x720:rate={cls.FPS},noise=alls=30:allf=t",
                                "-frames:v", str(cls.N), "-c:v", "prores_ks", "-profile:v", "3",
                                "-pix_fmt", "yuv422p10le", "-color_primaries", "bt709",
                                "-color_trc", "bt709", "-colorspace", "bt709", path],
                               capture_output=True)
            if r.returncode != 0:
                raise unittest.SkipTest("prores_ks unavailable")
            cls.paths.append(path)
        probe = subprocess.run([NR.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i",
                                cls.paths[0], "-frames:v", "1", "-c:v", "hevc_videotoolbox",
                                "-profile:v", "main10", "-pix_fmt", "p010le", "-f", "null", "-"],
                               capture_output=True)
        if probe.returncode != 0:
            raise unittest.SkipTest("hevc_videotoolbox Main10 unavailable")
        cls.cube = os.path.join(cls.d, "id.cube")
        with open(cls.cube, "w") as f:
            f.write("LUT_3D_SIZE 2\n" + "".join(f"{r} {g} {b}\n" for b in (0, 1) for g in (0, 1)
                                                for r in (0, 1)))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.d, ignore_errors=True)

    def test_a_store_render_is_whole_dv81_and_frees_every_chunk(self):
        n, total = self.N, 3 * self.N
        spec = NR.RenderSpec(inputs=[[0, self.paths[0]], [n, self.paths[1]],
                                     [2 * n, self.paths[2]], [total, None]],
                             fps=self.FPS, kbps=20000, cap_mbps=0, lut=self.cube,
                             pre_vf="scale=1920:1080")
        p = types.SimpleNamespace(ep="M", dv_render=os.path.join(self.d, "M_dv.mov"),
                                  source_cfr=self.paths[0], combine=False)
        sizes = [os.path.getsize(x) for x in self.paths]

        def measure(chunks, work, **kw):
            os.makedirs(work, exist_ok=True)
            k = 0
            frames = chunks[-1][0] - chunks[0][0]
            _write(os.path.join(work, f"chunk_{k:04d}.bin"), b"bin")
            _write(os.path.join(work, f"chunk_{k:04d}.bin.l1.json"), b"{}")
            _write(os.path.join(work, f"chunk_{k:04d}.l4.json"), b"[]")
            return _sidecar_for(frames)

        def render_analysis(chunks, work, **kw):
            # every unit was adopted from the store before the analysis ran
            have = sorted(x for x in os.listdir(work) if x.endswith(".l1.json"))
            self.assertEqual(have, [f"chunk_{k:04d}.bin.l1.json" for k in range(3)])
            return _sidecar_for(total, scenes=[(0, n), (n, 2 * n), (2 * n, total)])
        with mock.patch.object(nativelane, "floor_gb", return_value=1), \
             mock.patch.object(NR, "DISK_FLOOR_GB", 1):
            # "Topaz" time: chunk 0 exported to make room
            with mock.patch.object(dvnative, "analyze_chunks", side_effect=measure):
                chunkexport.export(self.segdir, spec, "seg_0000.mov", 0, n)
            self.assertFalse(os.path.exists(self.paths[0]))
            # the DV step: store mode exports the rest, then renders from the store
            calls = {"n": 0}

            def analysis(chunks, work, **kw):
                calls["n"] += 1
                return (measure if len(chunks) == 2 else render_analysis)(chunks, work, **kw)
            with mock.patch.object(dvnative, "analyze_chunks", side_effect=analysis):
                ok, msg = NR.render(p, spec, exports=True)
        self.assertTrue(ok, msg)
        self.assertEqual(calls["n"], 3)                   # two exports + the render's merge
        for x in self.paths:
            self.assertFalse(os.path.exists(x))
        recs = chunkstore.exported(self.segdir)
        self.assertEqual(sorted(recs), ["seg_0000.mov", "seg_0001.mov", "seg_0002.mov"])
        self.assertEqual([recs[f"seg_000{i}.mov"]["size"] for i in range(3)], sizes)
        out = subprocess.run([NR.FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
                              "-show_streams", "-of", "json", p.dv_render],
                             capture_output=True, text=True).stdout
        s = json.loads(out)["streams"][0]
        self.assertEqual((s["codec_name"], s["profile"], s["width"]), ("hevc", "Main 10", 1920))
        self.assertEqual((s["r_frame_rate"], int(s["nb_read_packets"])), (self.FPS, total))
        dv = [x for x in s.get("side_data_list", [])
              if x.get("side_data_type") == "DOVI configuration record"]
        self.assertEqual((dv[0]["dv_profile"], dv[0]["dv_bl_signal_compatibility_id"]), (8, 1))
        rpu = os.path.join(self.d, "back.rpu")
        ok_rpu, why = dvcap.extract_rpu(p.dv_render, rpu)
        self.assertTrue(ok_rpu, why)
        self.assertEqual(dvcap.rpu_frame_count(rpu), total)
        self.assertTrue(NR.self_check(p, p.dv_render, total)[0])


def _sidecar_for(frames, scenes=None):
    scenes = scenes or [(0, frames)]
    return {"version": 5,
            "scenes": [{"start": a, "end": b - 1, "min_pq_12bit": 1, "max_pq_12bit": 2900,
                        "avg_max_rgb_pq_12bit": 1500} for a, b in scenes],
            "source": {"stream_frames": frames, "leading_skipped_frames": 0},
            "light_level": {"max_cll_nits": 900, "max_fall_nits": 200},
            "l4": [[900, 300]] * frames}


if __name__ == "__main__":
    unittest.main()
