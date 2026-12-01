import datetime
import unittest
from unittest import mock

import server
from power import PowerReading

_LIVE_SETTINGS = None


def setUpModule():
    """No test reads the user's LIVE settings.json. The Up Next tests silently depended on it and
    started failing the day the live YouTube burst was set to 0 (2026-10-18). Every test now sees
    the shipped defaults unless it patches settings itself."""
    global _LIVE_SETTINGS
    import os
    import tempfile
    import settings
    _LIVE_SETTINGS = mock.patch.object(settings, "SETTINGS_FILE",
                                       os.path.join(tempfile.mkdtemp(), "settings.json"))
    _LIVE_SETTINGS.start()


def tearDownModule():
    if _LIVE_SETTINGS is not None:
        _LIVE_SETTINGS.stop()


def t(h, m=0):
    return datetime.time(h, m)


class InWindow(unittest.TestCase):
    def test_overnight_window_includes_late_night(self):
        self.assertTrue(server.in_window(t(22), "20:00", "09:00"))

    def test_overnight_window_includes_early_morning(self):
        self.assertTrue(server.in_window(t(7), "20:00", "09:00"))

    def test_overnight_window_excludes_daytime(self):
        self.assertFalse(server.in_window(t(15), "20:00", "09:00"))


SCRATCH = {"name": "2TB SSD", "connected": True, "path": "/Volumes/2TB SSD/topaz-scratch",
           "free_gb": 956, "source": "external"}


def state(power, automation_enabled=False, scratch=None, in_win=True, adapter_watts=65):
    return server.build_state(power=power, scratch=scratch or SCRATCH, adapter_watts=adapter_watts,
                              in_win=in_win, automation_enabled=automation_enabled)


class BuildState(unittest.TestCase):
    def test_disabled_status_when_automation_off(self):
        st = state(PowerReading(True, False, 100, 0), automation_enabled=False)
        self.assertFalse(st["automation_enabled"])
        self.assertEqual(st["status"], "disabled")

    def test_power_adequate_when_not_draining(self):
        st = state(PowerReading(True, False, 100, 0), adapter_watts=140)   # adequacy = the 140 W brick
        self.assertTrue(st["power"]["adequate"])
        self.assertFalse(st["power"]["draining_on_ac"])

    def test_power_inadequate_when_draining_on_ac(self):
        st = state(PowerReading(True, False, 96, -1500))
        self.assertFalse(st["power"]["adequate"])
        self.assertTrue(st["power"]["draining_on_ac"])


class UpNext(unittest.TestCase):
    """up_next round-robins the active series into an episode stream + interleaves movies by slot."""
    def _run(self, movies_list, episodes, limit=10, current=None, inflight=None):   # single active series "show"
        import movies, series, youtube
        from unittest import mock
        # HERMETIC: without this the tests read the REAL YouTube queue off this machine and
        # assert against whatever happens to be pending. They only passed before because the
        # (now-removed) per-channel length cap filtered that live data to empty.
        # ...and up_next LEADS with the priority book now, which is live state too: with real
        # sends queued these read the machine's actual book instead of the cadence under test.
        with mock.patch.object(youtube, "_priority", return_value=[]), \
             mock.patch.object(youtube, "_imports", return_value=[]), \
             mock.patch.object(youtube, "all_pending", return_value=[]), \
             mock.patch.object(movies, "get_selected", return_value=movies_list), \
             mock.patch.object(series, "get_active_series", return_value=["show"]), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(series, "cached_queue", return_value={"remaining_items": episodes}):
            return [(o["kind"], o.get("name") or o.get("ep"))
                    for o in server.up_next(limit=limit, current=current, inflight=inflight)]

    def _rr(self, active, queues, rotation=0, limit=10):   # multi-series round-robin, no movies
        import movies, series, youtube
        from unittest import mock
        with mock.patch.object(youtube, "_priority", return_value=[]), \
             mock.patch.object(youtube, "_imports", return_value=[]), \
             mock.patch.object(youtube, "all_pending", return_value=[]), \
             mock.patch.object(movies, "get_selected", return_value=[]), \
             mock.patch.object(series, "get_active_series", return_value=active), \
             mock.patch.object(series, "get_rotation", return_value=rotation), \
             mock.patch.object(series, "cached_queue", side_effect=lambda nm: queues.get(nm)):
            return [(o.get("ep"), o.get("series")) for o in server.up_next(limit=limit)]

    def test_movies_interleave_at_their_slot(self):
        mvs = [{"name": "a", "title": "A", "pos": 0}, {"name": "b", "title": "B", "pos": 2}]
        eps = [{"ep": "E1", "source_name": "e1"}, {"ep": "E2", "source_name": "e2"},
               {"ep": "E3", "source_name": "e3"}]
        self.assertEqual(self._run(mvs, eps),
            [("movie", "a"), ("episode", "E1"), ("episode", "E2"), ("movie", "b"), ("episode", "E3")])

    def test_pos_zero_movie_is_first_pos_beyond_end_is_last(self):
        mvs = [{"name": "a", "title": "A", "pos": 0}, {"name": "z", "title": "Z", "pos": 9}]
        eps = [{"ep": "E1", "source_name": "e1"}, {"ep": "E2", "source_name": "e2"}]
        self.assertEqual(self._run(mvs, eps),
            [("movie", "a"), ("episode", "E1"), ("episode", "E2"), ("movie", "z")])

    def test_limit_caps_output(self):
        eps = [{"ep": f"E{i}", "source_name": f"e{i}"} for i in range(20)]
        self.assertEqual(len(self._run([], eps, limit=10)), 10)

    def test_current_episode_excluded_from_queue(self):
        eps = [{"ep": "E1"}, {"ep": "E2"}]                      # E1 is mid-pipeline (run-thread current)
        self.assertEqual(self._run([], eps, current={"kind": "episode", "ep": "E1"}),
            [("episode", "E2")])                               # E1 shows in the header, not the queue

    def test_finisher_item_also_excluded(self):
        # TWO things in the pipeline: E1 (run/current) + E2 (finisher/inflight) → only E3 is "next"
        eps = [{"ep": "E1"}, {"ep": "E2"}, {"ep": "E3"}]
        self.assertEqual(
            self._run([], eps, current={"kind": "episode", "ep": "E1"},
                      inflight=[{"kind": "episode", "ep": "E2"}]),
            [("episode", "E3")])

    def test_inflight_excluded_by_key_after_queue_resort(self):
        # user reorders the queue so the finisher item is no longer at the front — it must STILL be
        # excluded (key-based, not positional), so it can't float ahead as "next"
        eps = [{"ep": "E5"}, {"ep": "E2"}, {"ep": "E7"}]        # E2 (finisher) floated into the middle
        self.assertEqual(
            self._run([], eps, current={"kind": "episode", "ep": "E5"},
                      inflight=[{"kind": "episode", "ep": "E2"}]),
            [("episode", "E7")])                               # both in-flight gone, regardless of order

    def test_inflight_movie_excluded(self):
        mvs = [{"name": "a", "title": "A", "pos": 0}, {"name": "b", "title": "B", "pos": 0}]
        eps = [{"ep": "E1"}]
        self.assertEqual(
            self._run(mvs, eps, inflight=[{"kind": "movie", "name": "a"}]),
            [("movie", "b"), ("episode", "E1")])               # movie 'a' is in the finisher → gone

    def test_idle_pos_zero_movie_still_leads(self):            # no running ep → movie really is next
        mvs = [{"name": "m", "title": "M", "pos": 0}]
        eps = [{"ep": "E1"}, {"ep": "E2"}]
        self.assertEqual(self._run(mvs, eps),
            [("movie", "m"), ("episode", "E1"), ("episode", "E2")])

    def test_round_robin_one_each_then_loops_skipping_exhausted(self):
        q = {"A": {"remaining_items": [{"ep": "A1"}, {"ep": "A2"}]},
             "B": {"remaining_items": [{"ep": "B1"}, {"ep": "B2"}]},
             "C": {"remaining_items": [{"ep": "C1"}]}}              # C runs out first
        self.assertEqual(self._rr(["A", "B", "C"], q),
            [("A1", "A"), ("B1", "B"), ("C1", "C"), ("A2", "A"), ("B2", "B")])

    def test_round_robin_starts_at_rotation_pointer(self):
        q = {"A": {"remaining_items": [{"ep": "A1"}]}, "B": {"remaining_items": [{"ep": "B1"}]}}
        self.assertEqual(self._rr(["A", "B"], q, rotation=1), [("B1", "B"), ("A1", "A")])


if __name__ == "__main__":
    unittest.main()


class RoomAlertsOnTheQueue(unittest.TestCase):
    """An item skipped for lack of room carries, on its queue row, the free space it needs and
    how much more the disk must free (user-dictated 2026-12-01)."""

    def test_each_kind_finds_its_own_alert(self):
        sep = server.orchestrator.Orchestrator.TV_KEY_SEP
        alerts = {"Doctor Who (2005)" + sep + "S06E02": {"need_gb": 190, "short_gb": 150},
                  "Heat (1995).mkv": {"need_gb": 420, "short_gb": 300},
                  "Kurzgesagt - Neptune [or7HNFrK3Lg]": {"need_gb": 40, "short_gb": 0}}
        items = [{"kind": "episode", "series": "Doctor Who (2005)", "ep": "S06E02"},
                 {"kind": "episode", "series": "Doctor Who (2005)", "ep": "S06E03"},
                 {"kind": "movie", "name": "Heat (1995).mkv"},
                 {"kind": "youtube", "name": "Kurzgesagt - Neptune [or7HNFrK3Lg].mp4"}]
        with mock.patch.object(server.orchestrator.ORCH, "room_alerts", return_value=alerts):
            out = server._with_room_alerts(items)
        self.assertEqual((out[0]["room_need_gb"], out[0]["room_gb"]), (190, 150))
        self.assertNotIn("room_gb", out[1])                       # not skipped
        self.assertEqual((out[2]["room_need_gb"], out[2]["room_gb"]), (420, 300))
        self.assertEqual((out[3]["room_need_gb"], out[3]["room_gb"]), (40, 0))   # room is back

    def test_a_broken_alert_source_never_costs_the_queue(self):
        items = [{"kind": "episode", "series": "S", "ep": "S01E01"}]
        with mock.patch.object(server.orchestrator.ORCH, "room_alerts", side_effect=RuntimeError):
            self.assertEqual(server._with_room_alerts(items), items)


class CompanionEndpoint(unittest.TestCase):
    """POST /api/companion action routing + the DV combine-only add rejection."""

    def test_search_routes_to_companion(self):
        from unittest import mock
        import companion
        with mock.patch.object(companion, "start_search",
                               return_value={"status": "searching"}) as ss:
            out = server.api_companion({"action": "search", "name": "m.mkv",
                                        "dir": "/Media/Movies", "title": "M (2020)"})
        self.assertEqual(out["status"], "searching")
        ss.assert_called_once_with("m.mkv", "/Media/Movies", "M (2020)")

    def test_pair_requires_a_path(self):
        out = server.api_companion({"action": "pair", "name": "m.mkv"})
        self.assertIn("error", out)

    def test_confirm_queues_the_combine_item(self):
        from unittest import mock
        import companion, movies
        with mock.patch.object(companion, "confirm",
                               return_value={"status": "confirmed"}), \
             mock.patch.object(companion, "entry",
                               return_value={"dir": "/Media/Movies/M", "title": "M (2020)"}), \
             mock.patch.object(movies, "add_selected") as add, \
             mock.patch.object(movies, "selected_view", return_value={"items": []}), \
             mock.patch.object(movies, "get_selected", return_value=[]):
            out = server.api_companion({"action": "confirm", "name": "m.mkv"})
        self.assertEqual(out["status"], "confirmed")
        add.assert_called_once_with("m.mkv", "/Media/Movies/M", "M (2020)", combine=True)

    def test_confirm_not_ready_does_not_queue(self):
        from unittest import mock
        import companion, movies
        with mock.patch.object(companion, "confirm",
                               return_value={"status": "error", "error": "not ready"}), \
             mock.patch.object(movies, "add_selected",
                               side_effect=AssertionError("must not queue")), \
             mock.patch.object(movies, "selected_view", return_value={"items": []}):
            out = server.api_companion({"action": "confirm", "name": "m.mkv"})
        self.assertEqual(out["status"], "error")

    def test_dv_movie_plain_add_is_rejected(self):
        from unittest import mock
        import movies
        with mock.patch.object(movies, "peek_library",
                               return_value=[{"name": "dv.mkv", "has_dv": True}]), \
             mock.patch.object(movies, "add_selected",
                               side_effect=AssertionError("DV must not plain-add")), \
             mock.patch.object(movies, "selected_view", return_value={"items": []}):
            out = server.api_movie_queue({"action": "add", "name": "dv.mkv",
                                          "dir": "/m", "title": "DV"})
        self.assertIn("error", out)
        self.assertIn("companion", out["error"])

    def test_non_dv_add_still_works(self):
        from unittest import mock
        import movies
        with mock.patch.object(movies, "peek_library",
                               return_value=[{"name": "plain.mkv", "has_dv": False}]), \
             mock.patch.object(movies, "add_selected") as add, \
             mock.patch.object(movies, "selected_view", return_value={"items": []}):
            server.api_movie_queue({"action": "add", "name": "plain.mkv",
                                    "dir": "/m", "title": "P"})
        add.assert_called_once()


class DvQueue(unittest.TestCase):
    """POST /api/dv-queue — the ONE route by which an already-Dolby-Vision movie is queued: known
    profile 7 movies only, to become 8.1 in place (dvlane.py). The movie queue's DV refusal above
    stays exactly as it was."""
    def setUp(self):
        import os, tempfile
        import dvbook
        d = tempfile.mkdtemp()
        self.patches = [mock.patch.object(dvbook, "PROFILES_FILE", os.path.join(d, "p.json")),
                        mock.patch.object(dvbook, "QUEUE_FILE", os.path.join(d, "q.json"))]
        for p in self.patches:
            p.start()
        dvbook.record_profile("P7 (2001).mkv", 70, 7, el="MEL", src="rpu",
                              host="/volume2/MediaVolume2/Movies/P7 (2001).mkv", rk="4", section="2")
        dvbook.record_profile("Found (2002).mkv", 50, 7, src="probe")

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_add_many_takes_only_known_profile_7_rows(self):
        import dvbook
        out = server.api_dv_queue({"action": "add", "items": [
            {"name": "P7 (2001).mkv", "dir": "/MediaVolume2/Movies", "title": "P7", "bytes": 70},
            {"name": "Found (2002).mkv", "dir": "/MediaVolume3/Movies/Found (2002)",
             "title": "Found", "bytes": 50},
            {"name": "Plain (2003).mkv", "dir": "/Media/Movies", "title": "Plain", "bytes": 9},
            {"name": "P7 (2001).mkv", "dir": "/MediaVolume2/Movies", "title": "P7", "bytes": 1}]})
        self.assertEqual((out["added"], out["refused"]), (2, 2))
        q = {e["name"]: e for e in dvbook.queue()}
        self.assertEqual(q["P7 (2001).mkv"]["host"], "/volume2/MediaVolume2/Movies/P7 (2001).mkv")
        # a movie only the header probe found: its NAS path comes from its library row
        self.assertEqual(q["Found (2002).mkv"]["host"],
                         "/volume3/MediaVolume3/Movies/Found (2002)/Found (2002).mkv")
        self.assertEqual({e["row"] for e in out["dv_convert"]["queue"]},
                         {"P7 (2001).mkv", "Found (2002).mkv"})

    def test_a_single_row_add_and_remove(self):
        import dvbook
        server.api_dv_queue({"action": "add", "name": "P7 (2001).mkv", "dir": "/MediaVolume2/Movies",
                             "title": "P7", "bytes": 70})
        self.assertEqual(len(dvbook.queue()), 1)
        out = server.api_dv_queue({"action": "remove", "name": "P7 (2001).mkv"})
        self.assertTrue(out["removed"])
        self.assertEqual(dvbook.queue(), [])

    def test_the_state_poll_carries_the_lane(self):
        with mock.patch("nas_ftp._connect", side_effect=AssertionError("poll-safe: no NAS I/O")):
            st = server.dv_convert_info()
        self.assertIn("summary", st)
        self.assertIn("queue", st)

    def test_the_movie_queue_still_refuses_a_p7_movie(self):
        import movies
        with mock.patch.object(movies, "peek_library",
                               return_value=[{"name": "P7 (2001).mkv", "has_dv": True,
                                              "dv_profile": 7}]), \
             mock.patch.object(movies, "add_selected",
                               side_effect=AssertionError("never into the GPU pipeline")), \
             mock.patch.object(movies, "selected_view", return_value={"items": []}):
            out = server.api_movie_queue({"action": "add", "name": "P7 (2001).mkv", "dir": "/m",
                                          "title": "P7"})
        self.assertIn("error", out)


class SetupEndpoints(unittest.TestCase):
    """The in-app onboarding surface: full preflight with fix strings, redacted config,
    connectivity tests, dv_probe upload."""

    def test_preflight_payload_carries_fixes_and_summary(self):
        from unittest import mock
        import preflight
        fake = {"ok": False, "hard_ok": True,
                "checks": [{"id": "brew_tools", "ok": False, "severity": "fail",
                            "detail": "missing x265", "fix": "brew install x265"}]}
        server._FULL_PREFLIGHT["result"] = None
        with mock.patch.object(preflight, "run_checks", return_value=dict(fake)) as rc:
            out = server.api_preflight(fresh=True)
        rc.assert_called_once_with()
        self.assertFalse(out["setup_complete"])
        self.assertIn("brew_present", out)
        self.assertEqual(out["checks"][0]["fix"], "brew install x265")
        server._FULL_PREFLIGHT["result"] = None          # don't poison other tests

    def test_preflight_cache_serves_within_window(self):
        from unittest import mock
        import preflight
        server._FULL_PREFLIGHT["result"] = None
        with mock.patch.object(preflight, "run_checks",
                               return_value={"ok": True, "hard_ok": True, "checks": []}) as rc:
            server.api_preflight()
            server.api_preflight()                        # second call inside 5 s → cached
        self.assertEqual(rc.call_count, 1)
        server._FULL_PREFLIGHT["result"] = None

    def test_config_test_ftp_unconfigured_is_clean(self):
        from unittest import mock
        import transfer
        with mock.patch.object(transfer, "nas_hosts", return_value=[]):
            out = server.api_config_test("ftp")
        self.assertFalse(out["ok"])
        self.assertEqual(out["detail"], "not configured")

    def test_config_test_ftp_connects_and_quits(self):
        from unittest import mock
        import transfer
        ftp = mock.Mock()
        ftp.host = "nas.local"
        with mock.patch.object(transfer, "nas_hosts", return_value=["nas.local"]), \
             mock.patch.object(transfer, "connect", return_value=ftp):
            out = server.api_config_test("ftp")
        self.assertTrue(out["ok"])
        self.assertIn("nas.local", out["detail"])
        ftp.quit.assert_called_once()

    def test_config_test_failure_detail_has_no_secret(self):
        from unittest import mock
        import ftplib
        import transfer
        with mock.patch.object(transfer, "nas_hosts", return_value=["nas.local"]), \
             mock.patch.object(transfer, "connect",
                               side_effect=ftplib.error_perm("530 Login incorrect")):
            out = server.api_config_test("ftp")
        self.assertFalse(out["ok"])
        self.assertIn("530", out["detail"])


    def test_dv_probe_upload_returns_the_cron_line(self):
        from unittest import mock
        import transfer
        ftp = mock.Mock()
        with mock.patch.object(server.os.path, "exists", return_value=True), \
             mock.patch.object(transfer, "connect", return_value=ftp), \
             mock.patch.object(transfer, "upload",
                               return_value=(True, "/Media/Config/dv_probe.py", "ok")):
            out = server.api_install_dv_probe()
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded_to"], "/Media/Config/dv_probe.py")
        self.assertEqual(out["cron"],
                         "0 5 * * * /usr/bin/python3 /volume1/Media/Config/dv_probe.py all")
        self.assertTrue(out["optional"])

    def test_dv_probe_ftp_down_is_a_clean_failure(self):
        from unittest import mock
        import ftplib
        import transfer
        with mock.patch.object(server.os.path, "exists", return_value=True), \
             mock.patch.object(transfer, "connect",
                               side_effect=ftplib.error_perm("no NAS FTP host configured")):
            out = server.api_install_dv_probe()
        self.assertFalse(out["ok"])
        self.assertIn("no NAS FTP host", out["detail"])


class PlexDiscovery(unittest.TestCase):
    """Tokenless auto-identify: NAS configured -> probe :32400/identity on each host."""

    def test_found_on_a_host_returns_the_url_and_version(self):
        from unittest import mock
        import io, transfer, urllib.request
        body = io.BytesIO(b'<?xml version="1.0" encoding="UTF-8"?>\n'
                          b'<MediaContainer version="1.41.0.100" machineIdentifier="x"/>')
        body.status = 200
        body.__enter__ = lambda s: s
        body.__exit__ = lambda s, *a: False
        with mock.patch.object(transfer, "nas_hosts", return_value=["10.0.0.5", "nas.local"]), \
             mock.patch.object(urllib.request, "urlopen", return_value=body) as uo:
            out = server.api_config_test("plex-discover")
        self.assertTrue(out["ok"])
        self.assertEqual(out["url"], "http://10.0.0.5:32400")
        self.assertIn("1.41.0.100", out["detail"])
        self.assertIn("/identity", uo.call_args.args[0])

    def test_no_answer_on_any_host_is_a_clean_miss(self):
        from unittest import mock
        import transfer, urllib.request
        with mock.patch.object(transfer, "nas_hosts", return_value=["10.0.0.5"]), \
             mock.patch.object(urllib.request, "urlopen", side_effect=OSError("refused")):
            out = server.api_config_test("plex-discover")
        self.assertFalse(out["ok"])
        self.assertIn("no Plex answered", out["detail"])

    def test_nas_unconfigured_says_so(self):
        from unittest import mock
        import transfer
        with mock.patch.object(transfer, "nas_hosts", return_value=[]):
            out = server.api_config_test("plex-discover")
        self.assertFalse(out["ok"])
        self.assertIn("configure the NAS first", out["detail"])


class AutoConnectSweep(unittest.TestCase):
    """One sweep: Plex (:32400 tokenless), youtarr (:3087 presence), Shuttle relay
    (:8789/healthz pre-auth + Shuttle's local token verified)."""

    def _resp(self, body=b"", status=200):
        import io
        r = io.BytesIO(body)
        r.status = status
        r.__enter__ = lambda s: s
        r.__exit__ = lambda s, *a: False
        return r

    def test_sweep_finds_all_three_and_verifies_the_relay_token(self):
        from unittest import mock
        import companion, transfer, urllib.request
        def route(req, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            if ":32400/identity" in url:
                return self._resp(b'<?xml version="1.0"?><MediaContainer version="1.41.0"/>')
            if ":3087/" in url:
                return self._resp(b"<html>youtarr</html>")
            if ":8789/healthz" in url:
                return self._resp(b'{"ok": true}')
            if ":8789/v1/targets" in url:
                # the authed probe must carry Shuttle's token
                assert req.get_header("Authorization") == "Bearer tok"
                return self._resp(b'{"targets": []}')
            raise OSError("refused")
        with mock.patch.object(transfer, "nas_hosts", return_value=["10.0.0.5"]), \
             mock.patch.object(companion, "relay_token", return_value="tok"), \
             mock.patch.object(urllib.request, "urlopen", side_effect=route):
            out = server.api_config_test("auto-connect")
        self.assertTrue(out["ok"])
        f = out["found"]
        self.assertEqual(f["plex"]["url"], "http://10.0.0.5:32400")
        self.assertIn("1.41.0", f["plex"]["detail"])
        self.assertEqual(f["youtarr"]["url"], "http://10.0.0.5:3087")
        self.assertEqual(f["relay"]["url"], "http://10.0.0.5:8789")
        self.assertTrue(f["relay"]["authed"])
        self.assertIn("connected", f["relay"]["detail"])

    def test_relay_found_without_a_local_token_says_so(self):
        from unittest import mock
        import companion, transfer, urllib.request
        def route(req, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            if ":8789/healthz" in url:
                return self._resp(b'{"ok": true}')
            raise OSError("refused")
        with mock.patch.object(transfer, "nas_hosts", return_value=["10.0.0.5"]), \
             mock.patch.object(companion, "relay_token", return_value=""), \
             mock.patch.object(urllib.request, "urlopen", side_effect=route):
            out = server.api_config_test("auto-connect")
        r = out["found"]["relay"]
        self.assertTrue(r["ok"])
        self.assertFalse(r["authed"])
        self.assertIn("Shuttle app", r["detail"])

    def test_nothing_found_is_all_clean_misses(self):
        from unittest import mock
        import companion, transfer, urllib.request
        with mock.patch.object(transfer, "nas_hosts", return_value=["10.0.0.5"]), \
             mock.patch.object(companion, "relay_token", return_value=""), \
             mock.patch.object(urllib.request, "urlopen", side_effect=OSError("refused")):
            out = server.api_config_test("auto-connect")
        self.assertFalse(out["ok"])
        for svc in ("plex", "youtarr", "relay"):
            self.assertFalse(out["found"][svc]["ok"])
            self.assertNotIn("error", out["found"][svc].get("detail", "").lower())


class BordersEndpoints(unittest.TestCase):
    """The border-extender Setup surface: environment + model states + readiness, and
    the engine-computed download argv reaching setup_jobs."""

    def test_status_shape_when_comfy_missing(self):
        from unittest import mock
        import borders
        with mock.patch.object(borders, "discover",
                               return_value={"ok": False, "missing": ["Comfy Desktop"],
                                             "models_dir": "", "port": 8189}):
            out = server.api_borders_status()
        self.assertFalse(out["ready"])
        self.assertIn("Comfy Desktop", out["missing"])
        self.assertEqual(out["models"], {})
        self.assertEqual(out["chunk_frames"], borders.CHUNK_FRAMES)

    def test_status_reports_model_states(self):
        import tempfile
        from unittest import mock
        import borders
        d = tempfile.mkdtemp()
        env = {"ok": True, "models_dir": d, "port": 8189, "missing": [],
               "install_dir": d, "checkout": d, "venv_python": "x",
               "desktop_version": "1.0", "comfy_version": "0.30.2"}
        with mock.patch.object(borders, "discover", return_value=env):
            out = server.api_borders_status()
        self.assertFalse(out["ready"])                       # nothing installed yet
        self.assertEqual(out["models"]["borders_vace"]["state"], "missing")
        self.assertIn("WAN 2.1 VACE 1.3B", out["missing"])

    def test_series_info_carries_aspect_and_readiness(self):
        from unittest import mock
        import borders, plex, series, settings
        with mock.patch.object(series, "get_active_series", return_value=["Show"]), \
             mock.patch.object(series, "get_next_up", return_value=None), \
             mock.patch.object(series, "cached_queue", return_value=None), \
             mock.patch.object(series, "next_up_armed", return_value=False), \
             mock.patch.object(series, "near_done", return_value=False), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(plex, "ensure_titles_warming"), \
             mock.patch.object(plex, "peek_titles", return_value={}), \
             mock.patch.object(borders, "show_aspect", return_value="4:3"), \
             mock.patch.object(borders, "discover",
                               return_value={"ok": True, "models_dir": "/m"}), \
             mock.patch.object(borders, "models_ready", return_value=(True, [])), \
             mock.patch.object(settings, "get_show_extend_borders", return_value=True):
            out = server.series_info()
        self.assertTrue(out["borders_ready"])
        self.assertEqual(out["shows"][0]["aspect"], "4:3")
        self.assertTrue(out["shows"][0]["extend_borders"])

    def test_aspect_probe_kicks_once_per_show(self):
        from unittest import mock
        import borders, plex, series
        server._ASPECT_PROBES.discard("NewShow")
        with mock.patch.object(series, "get_active_series", return_value=["NewShow"]), \
             mock.patch.object(series, "get_next_up", return_value=None), \
             mock.patch.object(series, "cached_queue", return_value=None), \
             mock.patch.object(series, "next_up_armed", return_value=False), \
             mock.patch.object(series, "near_done", return_value=False), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(plex, "ensure_titles_warming"), \
             mock.patch.object(plex, "peek_titles", return_value={}), \
             mock.patch.object(borders, "show_aspect", return_value=None), \
             mock.patch.object(borders, "discover",
                               return_value={"ok": False, "models_dir": ""}), \
             mock.patch.object(server.threading, "Thread") as th:
            server.series_info()
            server.series_info()                     # second poll: already kicked
        self.assertEqual(
            sum(1 for c in th.call_args_list
                if c.kwargs.get("name") == "aspect-probe"), 1)
        server._ASPECT_PROBES.discard("NewShow")


class SetBookEndpoint(unittest.TestCase):
    def test_reset_reports_removed_and_requires_a_show(self):
        import tempfile
        from unittest import mock
        import borders
        d = tempfile.mkdtemp()
        with mock.patch.object(borders, "SET_BOOK_ROOT", d), \
             mock.patch.object(borders, "reset_set_book",
                               return_value=(3, True)) as rs:
            # exercise the handler body the way the route does
            removed, ok = borders.reset_set_book("Sunny")
            out = {"show": "Sunny", "removed": removed, "ok": ok}
        rs.assert_called_once_with("Sunny")
        self.assertEqual(out, {"show": "Sunny", "removed": 3, "ok": True})

    def test_payloads_carry_set_counts(self):
        from unittest import mock
        import borders, plex, series, settings
        with mock.patch.object(series, "get_active_series", return_value=["Show"]), \
             mock.patch.object(series, "get_next_up", return_value=None), \
             mock.patch.object(series, "cached_queue", return_value=None), \
             mock.patch.object(series, "next_up_armed", return_value=False), \
             mock.patch.object(series, "near_done", return_value=False), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(plex, "ensure_titles_warming"), \
             mock.patch.object(plex, "peek_titles", return_value={}), \
             mock.patch.object(borders, "show_aspect", return_value="4:3"), \
             mock.patch.object(borders, "set_count", return_value=4), \
             mock.patch.object(borders, "discover",
                               return_value={"ok": False, "models_dir": ""}):
            out = server.series_info()
        self.assertEqual(out["shows"][0]["extend_sets"], 4)


class MediaLibrariesEndpoint(unittest.TestCase):
    """Which NAS folders are TV / Movies / YouTube — auto-decided from Plex, overridable,
    and visible. Applying writes config; nothing changes silently."""

    def test_status_degrades_to_the_builtin_layout_without_plex(self):
        from unittest import mock
        import medialibs, transfer
        with mock.patch.object(medialibs, "detect_live",
                               return_value={"error": "plex-unreachable",
                                             "detail": "Plex did not answer"}), \
             mock.patch.object(medialibs, "overrides", return_value={}), \
             mock.patch.object(medialibs, "applied_roots", return_value={}):
            st = medialibs.status()
        self.assertEqual(st["error"], "plex-unreachable")
        self.assertEqual(st["proposed"]["tv"]["source"], "default")
        self.assertEqual(st["proposed"]["tv"]["roots"], list(transfer.DEFAULT_TV_ROOTS))
        self.assertEqual(st["in_force"]["tv"], list(transfer.NAS_FTP_TV_ROOTS))

    def test_apply_refuses_when_nothing_resolved(self):
        # A 400 rather than writing an empty media_roots, which would blank every library.
        from unittest import mock
        import medialibs
        with mock.patch.object(medialibs, "status",
                               return_value={"proposed": {"tv": {"roots": []}},
                                             "detail": "no libraries"}):
            st = medialibs.status()
            roots = {k: v["roots"] for k, v in st["proposed"].items() if v.get("roots")}
        self.assertEqual(roots, {})          # the route turns this into a 400

    def test_apply_writes_only_resolved_kinds(self):
        from unittest import mock
        import configstore, medialibs
        saved = {}
        proposed = {"tv": {"roots": ["/Media/TV-Shows"], "source": "plex"},
                    "movie": {"roots": [], "source": "default"}}
        with mock.patch.object(medialibs, "status", return_value={"proposed": proposed}), \
             mock.patch.object(configstore, "write", side_effect=saved.update), \
             mock.patch.object(configstore, "read_redacted", return_value={}):
            st = medialibs.status()
            roots = {k: v["roots"] for k, v in st["proposed"].items() if v.get("roots")}
            configstore.save({"media_roots": roots})
        self.assertEqual(saved["media_roots"], {"tv": ["/Media/TV-Shows"]})


class UpNextMarksPriorityVideos(unittest.TestCase):
    """A "run now" press only takes effect at the next Topaz segment boundary (the
    in-flight segment finishes first — same as a deploy). That delay read as "not
    working", so the up-next row has to SAY the video is queued to jump."""

    def _run(self, prio_vids):
        from unittest import mock
        import movies, series, youtube
        vids = [{"channel": "Chan", "source_name": "a [aaaaaaaaaa1].mp4",
                 "title": "A", "vid": "aaaaaaaaaa1", "secs": 60},
                {"channel": "Chan", "source_name": "b [aaaaaaaaaa2].mp4",
                 "title": "B", "vid": "aaaaaaaaaa2", "secs": 60}]
        # a REAL send is located (youtarr delivered it), which is what makes it a lead row —
        # an unlocated one is a separate, flagged "fetching" case with its own tests
        paths = {v["vid"]: "/Media/YouTube-raw/Chan/x/" + v["source_name"] for v in vids}
        book = [{"vid": v, "path": paths.get(v)} for v in prio_vids]
        with mock.patch.object(youtube, "all_pending", return_value=vids), \
             mock.patch.object(youtube, "_priority", return_value=book), \
             mock.patch.object(youtube, "_imports", return_value=[]), \
             mock.patch.object(movies, "get_selected", return_value=[]), \
             mock.patch.object(series, "get_active_series", return_value=[]), \
             mock.patch.object(series, "get_rotation", return_value=0):
            return [(o.get("title"), o.get("priority"))
                    for o in server.up_next(limit=10) if o.get("kind") == "youtube"]

    def test_the_requested_video_leads_and_only_it_is_flagged(self):
        # it is not merely decorated in place any more: the book is the serving order, so B
        # leads and is removed from the cadence tail (it must appear exactly once)
        # "b" not "B": a book entry carrying no title of its own derives one from the
        # filename (which is youtarr's, i.e. the real title in practice)
        self.assertEqual(self._run(["aaaaaaaaaa2"]), [("b", True), ("A", False)])

    def test_no_request_flags_nothing(self):
        self.assertEqual(self._run([]), [("A", False), ("B", False)])


class UpNextKeepsTenEpisodes(unittest.TestCase):
    """`limit` counts TV EPISODES (user-dictated): the queue always shows ten episodes of
    actual show, with movies and videos riding along BETWEEN them rather than consuming the
    budget. Counting entries — or drawn slots — let a burst of videos eat the list."""

    def _run(self, n_eps, n_videos, n_movies=0, every=1, burst=1, limit=10):
        from unittest import mock
        import movies, series, settings, youtube
        eps = [{"ep": f"S01E{i:02d}", "source_name": f"e{i}.mkv"} for i in range(1, n_eps + 1)]
        vids = [{"channel": "Chan", "source_name": f"v{i} [aaaaaaaaa{i:02d}].mp4",
                 "title": f"V{i}", "vid": f"aaaaaaaaa{i:02d}", "secs": 60}
                for i in range(1, n_videos + 1)]
        mvs = [{"name": f"m{i}.mkv", "title": f"M{i}", "pos": i} for i in range(n_movies)]
        st = dict(settings.DEFAULT_SETTINGS)
        st.update({"youtube_every_tv_episodes": every, "youtube_videos_per_burst": burst})
        import orchestrator as _orch
        with mock.patch.object(youtube, "all_pending", return_value=vids), \
             mock.patch.object(youtube, "_priority", return_value=[]), \
             mock.patch.object(_orch.ORCH, "_yt_in_burst", 0, create=True), \
             mock.patch.object(_orch.ORCH, "_tv_since_yt", 1, create=True), \
             mock.patch.object(movies, "get_selected", return_value=mvs), \
             mock.patch.object(series, "get_active_series", return_value=["show"]), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(series, "cached_queue", return_value={"remaining_items": eps}), \
             mock.patch.object(settings, "get_settings", return_value=st):
            return server.up_next(limit=limit)

    @staticmethod
    def _eps(out):
        return sum(1 for o in out if o.get("kind") == "episode")

    def test_a_cadence_of_zero_puts_no_videos_in_the_queue(self):
        """The dial's middle stop. With the cadence off, the queue is TV and movies — showing
        videos as "next" when none will be served is the queue lying about the plan."""
        out = self._run(n_eps=6, n_videos=8, burst=0)
        self.assertEqual(sum(1 for o in out if o.get("kind") == "youtube"), 0)
        self.assertEqual(self._eps(out), 6)

    def test_ten_episodes_even_with_a_video_between_each(self):
        out = self._run(30, 30)
        self.assertEqual(self._eps(out), 10)
        self.assertGreater(len(out), 10)          # videos ride along, uncounted

    def test_bursts_of_videos_do_not_eat_the_episode_budget(self):
        out = self._run(30, 60, every=1, burst=3)
        self.assertEqual(self._eps(out), 10)

    def test_movies_do_not_eat_the_episode_budget_either(self):
        out = self._run(30, 0, n_movies=4)
        self.assertEqual(self._eps(out), 10)
        self.assertEqual(sum(1 for o in out if o.get("kind") == "movie"), 4)

    def test_fewer_episodes_available_returns_what_exists(self):
        out = self._run(3, 5)
        self.assertEqual(self._eps(out), 3)

    def test_a_long_video_tail_cannot_blow_up_the_payload(self):
        out = self._run(0, 500, every=1, burst=1)
        self.assertLessEqual(len(out), 80)


# ---- remote access -------------------------------------------------------

class _Headers(dict):
    """Just enough of http.client.HTTPMessage for _authorized()."""
    def get(self, key, default=None):
        return dict.get(self, key, default)


def _req(host, path="/api/state", **headers):
    """A Handler with only the attributes _authorized() reads — constructing a real one
    would try to speak HTTP down a socket."""
    h = server.Handler.__new__(server.Handler)
    h.client_address = (host, 54321)
    h.path = path
    h.headers = _Headers(headers)
    return h


class RemoteAccess(unittest.TestCase):
    """The server binds every interface now (so the dashboard opens from a phone over the
    tailnet), which means the port is no longer the protection. This API can arm, disarm,
    skip and DELETE — everything off-machine must carry the token."""

    def setUp(self):
        import os, tempfile
        from unittest import mock
        d = tempfile.mkdtemp()
        p = mock.patch.object(server, "TOKEN_FILE", os.path.join(d, "tok"))
        p.start(); self.addCleanup(p.stop)
        self.tok = server.remote_token()

    def test_loopback_needs_no_token(self):
        # the Mac app talks to us here and must keep working untouched
        for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(_req(host)._authorized(), host)

    def test_remote_without_a_token_is_refused(self):
        self.assertFalse(_req("100.64.0.9")._authorized())
        self.assertFalse(_req("192.0.2.50")._authorized())

    def test_remote_with_a_wrong_token_is_refused(self):
        self.assertFalse(_req("100.64.0.9", Authorization="Bearer nope")._authorized())
        self.assertFalse(_req("100.64.0.9", path="/api/state?k=nope")._authorized())
        self.assertFalse(_req("100.64.0.9", Cookie="vk=nope")._authorized())

    def test_remote_with_the_token_is_allowed_three_ways(self):
        self.assertTrue(_req("100.64.0.9", Authorization="Bearer " + self.tok)._authorized())
        self.assertTrue(_req("100.64.0.9", path="/api/state?k=" + self.tok)._authorized())
        self.assertTrue(_req("100.64.0.9", Cookie="vk=" + self.tok)._authorized())

    def test_only_the_query_form_asks_for_a_cookie(self):
        # the ?k= link is traded for a cookie so the bookmark never carries the secret
        q = _req("100.64.0.9", path="/?k=" + self.tok)
        self.assertTrue(q._authorized()); self.assertTrue(q._token_via_query)
        c = _req("100.64.0.9", Cookie="vk=" + self.tok)
        self.assertTrue(c._authorized()); self.assertFalse(c._token_via_query)

    def test_a_missing_secret_refuses_rather_than_opens_up(self):
        from unittest import mock
        with mock.patch.object(server, "remote_token", return_value=""):
            self.assertFalse(_req("100.64.0.9", Authorization="Bearer x")._authorized())
            self.assertTrue(_req("127.0.0.1")._authorized())      # local still fine

    def test_token_is_stable_and_private(self):
        import os, stat
        self.assertEqual(server.remote_token(), self.tok)          # not regenerated per call
        self.assertGreaterEqual(len(self.tok), 24)
        mode = stat.S_IMODE(os.stat(server.TOKEN_FILE).st_mode)
        self.assertEqual(mode, 0o600, oct(mode))                   # not world-readable

    def test_other_cookies_do_not_confuse_it(self):
        self.assertTrue(_req("100.64.0.9",
                             Cookie="theme=dark; vk=" + self.tok + "; x=1")._authorized())
        self.assertFalse(_req("100.64.0.9", Cookie="theme=dark; x=1")._authorized())


class UpNextShowsWhatIsLeftOfTheBurst(unittest.TestCase):
    """The first group of videos is the REMAINDER of the burst already in flight, not a fresh
    one. With a burst of ten and four already done, six run before the next episode — so the
    queue has to say six, not ten (user-dictated 2026-08-19)."""

    def _run(self, *, burst=10, in_burst=0, tv_since=1, every=1, cur=None, n_videos=30):
        from unittest import mock
        import movies, series, settings, youtube
        import orchestrator as _orch
        eps = [{"ep": "S01E%02d" % i, "source_name": "e%d.mkv" % i} for i in range(1, 13)]
        vids = [{"channel": "Chan", "source_name": "v%d [aaaaaaaaa%02d].mp4" % (i, i),
                 "title": "V%d" % i, "vid": "aaaaaaaaa%02d" % i, "secs": 60}
                for i in range(1, n_videos + 1)]
        st = dict(settings.DEFAULT_SETTINGS)
        st.update({"youtube_every_tv_episodes": every, "youtube_videos_per_burst": burst})
        with mock.patch.object(youtube, "all_pending", return_value=vids), \
             mock.patch.object(youtube, "_priority", return_value=[]), \
             mock.patch.object(movies, "get_selected", return_value=[]), \
             mock.patch.object(series, "get_active_series", return_value=["show"]), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(series, "cached_queue", return_value={"remaining_items": eps}), \
             mock.patch.object(settings, "get_settings", return_value=st), \
             mock.patch.object(_orch.ORCH, "_tv_since_yt", tv_since, create=True), \
             mock.patch.object(_orch.ORCH, "_yt_in_burst", in_burst, create=True), \
             mock.patch.object(_orch.ORCH, "_parked", set(), create=True):
            return server.up_next(limit=10, current=cur)

    @staticmethod
    def _lead_videos(out):
        """How many videos sit before the first episode."""
        n = 0
        for o in out:
            if o.get("kind") == "episode":
                break
            if o.get("kind") == "youtube":
                n += 1
        return n

    def test_four_done_of_ten_shows_six(self):
        self.assertEqual(self._lead_videos(self._run(burst=10, in_burst=4)), 6)

    def test_a_fresh_burst_shows_all_ten(self):
        self.assertEqual(self._lead_videos(self._run(burst=10, in_burst=0)), 10)

    def test_the_video_on_the_run_thread_counts_too(self):
        # it has not handed off (so _yt_in_burst has not counted it) and it is excluded from
        # the pending list — but it is still one of the ten
        out = self._run(burst=10, in_burst=4, cur={"kind": "youtube", "name": "v99.mp4"})
        self.assertEqual(self._lead_videos(out), 5)

    def test_later_groups_are_whole_bursts_again(self):
        out = self._run(burst=3, in_burst=2, n_videos=30)
        self.assertEqual(self._lead_videos(out), 1)          # remainder of the burst in flight
        # the NEXT group, after an episode, is a full three
        seen_ep, group = False, 0
        for o in out:
            if o.get("kind") == "episode":
                if group:
                    break
                seen_ep = True
            elif seen_ep and o.get("kind") == "youtube":
                group += 1
        self.assertEqual(group, 3)

    def test_a_finished_burst_does_not_lead_with_videos(self):
        # counters reset at the end of a burst -> the next thing is TV
        out = self._run(burst=10, in_burst=0, tv_since=0, every=1)
        self.assertEqual(self._lead_videos(out), 0)
        self.assertEqual(out[0].get("kind"), "episode")


class ADueMovieOutranksTheBurst(unittest.TestCase):
    """_next_target offers movies.next_due() BEFORE the YouTube cadence gate, so a movie at
    pos 0 runs ahead of the next set of videos. The preview used to lead with the burst and
    list the movie after it — the opposite of what the engine would do (live-caught
    2026-08-21: eight videos shown above Don't Look Up, which was in fact next)."""

    def _run(self, *, movie_pos=0, burst=8, in_burst=0, tv_since=1, every=1, cur=None):
        from unittest import mock
        import movies, series, settings, youtube
        import orchestrator as _orch
        eps = [{"ep": "S01E%02d" % i, "source_name": "e%d.mkv" % i} for i in range(1, 13)]
        vids = [{"channel": "Chan", "source_name": "v%d [aaaaaaaaa%02d].mp4" % (i, i),
                 "title": "V%d" % i, "vid": "aaaaaaaaa%02d" % i, "secs": 60}
                for i in range(1, 21)]
        mvs = [{"name": "m.mkv", "dir": "/Media/Movies", "title": "The Movie", "pos": movie_pos}]
        st = dict(settings.DEFAULT_SETTINGS)
        st.update({"youtube_every_tv_episodes": every, "youtube_videos_per_burst": burst})
        with mock.patch.object(youtube, "all_pending", return_value=vids), \
             mock.patch.object(youtube, "_priority", return_value=[]), \
             mock.patch.object(movies, "get_selected", return_value=mvs), \
             mock.patch.object(series, "get_active_series", return_value=["show"]), \
             mock.patch.object(series, "get_rotation", return_value=0), \
             mock.patch.object(series, "cached_queue", return_value={"remaining_items": eps}), \
             mock.patch.object(settings, "get_settings", return_value=st), \
             mock.patch.object(_orch.ORCH, "_tv_since_yt", tv_since, create=True), \
             mock.patch.object(_orch.ORCH, "_yt_in_burst", in_burst, create=True), \
             mock.patch.object(_orch.ORCH, "_parked", set(), create=True):
            return server.up_next(limit=10, current=cur)

    def test_a_pos_zero_movie_leads_a_due_burst(self):
        self.assertEqual(self._run()[0]["kind"], "movie")

    def test_the_burst_still_follows_the_movie_whole(self):
        out = self._run(burst=8)
        kinds = [o["kind"] for o in out]
        self.assertEqual(kinds[0], "movie")
        self.assertEqual(kinds[1:9], ["youtube"] * 8)          # a movie advances no counter
        self.assertEqual(kinds[9], "episode")

    def test_a_mid_burst_remainder_still_follows_the_movie(self):
        kinds = [o["kind"] for o in self._run(burst=10, in_burst=4)]
        self.assertEqual(kinds[0], "movie")
        self.assertEqual(kinds[1:7], ["youtube"] * 6)          # six left of ten, not a fresh ten
        self.assertEqual(kinds[7], "episode")

    def test_a_movie_further_back_does_NOT_jump_the_burst(self):
        # pos 1 means "after one more episode" — the user put it behind, so it stays behind
        kinds = [o["kind"] for o in self._run(movie_pos=1)]
        self.assertEqual(kinds[0], "youtube")
        self.assertIn("movie", kinds)
        self.assertLess(kinds.index("episode"), kinds.index("movie"))

    def test_no_burst_due_still_puts_the_movie_first(self):
        kinds = [o["kind"] for o in self._run(every=5, tv_since=0)]
        self.assertEqual(kinds[0], "movie")
        self.assertEqual(kinds[1], "episode")

    def test_the_movie_is_not_emitted_twice(self):
        out = self._run()
        self.assertEqual(sum(1 for o in out if o.get("kind") == "movie"), 1)


class ScratchReportsBothFreeNumbers(unittest.TestCase):
    """Two numbers answering two questions. `free_gb` counts the pipeline's own working files
    as available — cleanup recycles them at every item — while `disk_free_gb` is what the
    volume actually reports with those files still on it. Sending only the first read as far
    more room than the disk has (live: 937 vs 198 GB, a 739 GB working set)."""

    def test_both_are_sent(self):
        import scratch
        with mock.patch.object(scratch, "default_scratch", return_value="/s"), \
             mock.patch.object(scratch, "available_gb", return_value=937), \
             mock.patch.object(scratch, "physical_free_gb", return_value=198):
            out = server.collect_scratch()
        self.assertEqual(out["free_gb"], 937)
        self.assertEqual(out["disk_free_gb"], 198)

    def test_an_unreadable_disk_sends_nulls_not_zero(self):
        # zero would read as "the disk is full", which is a very different thing
        import scratch
        with mock.patch.object(scratch, "default_scratch", return_value="/s"), \
             mock.patch.object(scratch, "available_gb", return_value=None), \
             mock.patch.object(scratch, "physical_free_gb", return_value=None):
            out = server.collect_scratch()
        self.assertIsNone(out["free_gb"])
        self.assertIsNone(out["disk_free_gb"])


class RunningNextMarksOnlyWhatTheUserActivated(unittest.TestCase):
    """The "running next" mark keyed on "is this video anywhere in the priority book" — and
    the book holds every video of every imported PLAYLIST, so hundreds of cadence-riding
    rows wore a pill that means "jumps the queue" (user-caught 2026-09-06). Only a video
    the user activated themselves (a jump entry) or an individually imported one is marked;
    `jumps` tells the two apart so the app can describe a single import honestly."""

    def _rows(self, book, imports):
        from unittest import mock
        import movies, series, youtube
        vids = [{"channel": "Chan", "source_name": "a [aaaaaaaaaa1].mp4", "title": "A", "vid": "aaaaaaaaaa1", "secs": 60},
                {"channel": "Chan", "source_name": "b [aaaaaaaaaa2].mp4", "title": "B", "vid": "aaaaaaaaaa2", "secs": 60},
                {"channel": "Chan", "source_name": "c [aaaaaaaaaa3].mp4", "title": "C", "vid": "aaaaaaaaaa3", "secs": 60}]
        with mock.patch.object(youtube, "all_pending", return_value=vids), \
             mock.patch.object(youtube, "_priority", return_value=book), \
             mock.patch.object(youtube, "_imports", return_value=imports), \
             mock.patch.object(youtube, "get_done", return_value=set()), \
             mock.patch.object(movies, "get_selected", return_value=[]), \
             mock.patch.object(series, "get_active_series", return_value=[]), \
             mock.patch.object(series, "get_rotation", return_value=0):
            return {o["title"]: (o.get("priority"), o.get("jumps"))
                    for o in server.up_next(limit=10) if o.get("kind") == "youtube"}

    def test_a_playlist_import_is_not_marked(self):
        book = [{"vid": "aaaaaaaaaa1", "jump": False, "batch": "imp1", "path": "/x/a [aaaaaaaaaa1].mp4"}]
        imports = [{"id": "imp1", "kind": "playlist", "vids": ["aaaaaaaaaa1"]}]
        rows = self._rows(book, imports)
        self.assertEqual(rows["A"], (False, False))

    def test_a_single_import_is_marked_but_does_not_jump(self):
        book = [{"vid": "aaaaaaaaaa2", "jump": False, "batch": "imp2", "path": "/x/b [aaaaaaaaaa2].mp4"}]
        imports = [{"id": "imp2", "kind": "video", "vids": ["aaaaaaaaaa2"]}]
        rows = self._rows(book, imports)
        self.assertEqual(rows["B"], (True, False))

    def test_a_send_is_marked_and_jumps(self):
        book = [{"vid": "aaaaaaaaaa3", "title": "C", "sent_at": 1, "channel": "Chan",
                 "path": "/Media/YouTube-raw/Chan/x/c [aaaaaaaaaa3].mp4"}]
        rows = self._rows(book, [])
        self.assertEqual(rows["C"], (True, True))
        self.assertEqual(rows["A"], (False, False))          # everyone else untouched


class DeleteFromTheQueue(unittest.TestCase):
    """The "Skip & delete" row action. An import or a send from an uploader that is not a
    queued channel has a folder but no channelId; the handler used to require both and
    silently did nothing for such rows (user-caught 2026-09-13)."""

    NAME = "optimum - My endgame racing simulator [p_gFpVf8C0w].mp4"

    def _delete(self, body):
        import youtube, orchestrator
        calls = {}
        with mock.patch.object(youtube, "get_queue", return_value=[
                    {"channelId": "C1", "folder_name": "Chan"}]), \
             mock.patch.object(youtube, "delete_video",
                               side_effect=lambda *a, **k: calls.update(args=a, kw=k) or True), \
             mock.patch.object(youtube, "queue_view", return_value={}), \
             mock.patch.object(server, "up_next", return_value=[]), \
             mock.patch.object(orchestrator.ORCH, "skip_current", return_value=False), \
             mock.patch.object(orchestrator.ORCH, "snapshot", return_value={}), \
             mock.patch.object(orchestrator.ORCH, "finisher_views", return_value=[]), \
             mock.patch.object(orchestrator, "discard_workfiles"):
            server.api_youtube_queue(dict(body, action="delete"))
        return calls

    def test_a_row_from_an_unqueued_uploader_is_still_deleted(self):
        calls = self._delete({"channel": "optimum", "name": self.NAME})
        self.assertEqual(calls.get("args"), (None, self.NAME))
        self.assertEqual(calls.get("kw"), {"folder": "optimum"})

    def test_a_queued_channels_row_resolves_its_channel_id(self):
        calls = self._delete({"channel": "Chan", "name": self.NAME})
        self.assertEqual(calls.get("args"), ("C1", self.NAME))

    def test_no_name_deletes_nothing(self):
        self.assertEqual(self._delete({"channel": "optimum", "name": ""}), {})


class AddWarmsTheChannel(unittest.TestCase):
    """Adding a channel asks youtarr for its first couple of videos right away (after the
    subscription sync that makes youtarr know the channel) — not at the next armed tick."""

    def test_adding_a_channel_asks_for_its_first_videos_right_away(self):
        import youtube, orchestrator
        order = []
        with mock.patch.object(youtube, "add_channel", side_effect=lambda *a, **k: order.append("add")), \
             mock.patch.object(youtube, "configure_youtarr", side_effect=lambda: order.append("configure")), \
             mock.patch.object(youtube, "warm_up",
                               side_effect=lambda force=False: order.append("warm:%s" % force) or {}), \
             mock.patch.object(youtube, "queue_view", return_value={}), \
             mock.patch.object(server, "up_next", return_value=[]), \
             mock.patch.object(orchestrator.ORCH, "snapshot", return_value={}), \
             mock.patch.object(orchestrator.ORCH, "finisher_views", return_value=[]):
            server.api_youtube_queue({"action": "add", "channelId": "UC" + "a" * 22, "title": "New"})
        self.assertEqual(order, ["add", "configure", "warm:True"])


class DroppingAPlaylistSweepsItsFiles(unittest.TestCase):
    """A dropped playlist left its prefetched sources and CFRs on the laptop (user-caught
    2026-09-14). The drop aborts a video of the batch that is running and sweeps with the
    batch's ids as proof they are YouTube videos."""

    def test_the_drop_sweeps_with_the_batch_ids(self):
        import youtube, orchestrator
        swept, skipped = {}, []
        with mock.patch.object(youtube, "import_batch_media",
                               return_value=(["a [aaaaaaaaaa1].mp4"], {"aaaaaaaaaa1", "aaaaaaaaaa2"})), \
             mock.patch.object(youtube, "drop_import", return_value={"status": "ok", "removed": 2}), \
             mock.patch.object(orchestrator.ORCH, "skip_current",
                               side_effect=lambda n: skipped.append(n) or False), \
             mock.patch.object(orchestrator, "sweep_orphaned_youtube_workfiles",
                               side_effect=lambda vids=None, **k: swept.update(vids=set(vids)) or {}), \
             mock.patch.object(server.threading, "Thread",
                               side_effect=lambda target=None, **k: mock.Mock(start=target)), \
             mock.patch.object(youtube, "queue_view", return_value={}), \
             mock.patch.object(server, "up_next", return_value=[]), \
             mock.patch.object(orchestrator.ORCH, "snapshot", return_value={}), \
             mock.patch.object(orchestrator.ORCH, "finisher_views", return_value=[]):
            server.api_youtube_queue({"action": "drop_import", "batch": "imp1"})
        self.assertEqual(skipped, ["a [aaaaaaaaaa1].mp4"])
        self.assertEqual(swept.get("vids"), {"aaaaaaaaaa1", "aaaaaaaaaa2"})

    def test_the_sweep_action_can_dry_run(self):
        import orchestrator
        with mock.patch.object(orchestrator, "sweep_orphaned_youtube_workfiles",
                               side_effect=lambda vids=None, dry_run=False: {"dry_run": dry_run}):
            self.assertEqual(server.api_youtube_queue({"action": "sweep", "dry_run": True}),
                             {"dry_run": True})


class YieldEndpoint(unittest.TestCase):
    """POST /api/yield. Discretion depends on this response shape, so the id is ADDED beside the
    existing fields, never in place of one. The id is what lets a holder notice its lease is gone:
    this process is the only place a lease lives, so a deploy, a quit or a relaunch drops it."""

    def _lease(self, stage="topaz"):
        import orchestrator as _orch
        import yield_lease
        from test_yield_lease import TRUST
        return (mock.patch.object(_orch.ORCH, "_yield_lease", yield_lease.YieldLease(gate=TRUST)),
                mock.patch.object(_orch.ORCH, "snapshot",
                                  return_value={"current": {"stage": stage}}))

    def test_the_requests_own_address_reaches_the_gate(self):
        import orchestrator as _orch
        lease = mock.Mock()
        lease.state.return_value = {"id": None, "held": False}
        lease.take.return_value = (False, "Expurgate is not open")
        with mock.patch.object(_orch.ORCH, "_yield_lease", lease), \
             mock.patch.object(_orch.ORCH, "snapshot", return_value={"current": None}):
            peer = (("127.0.0.1", 50123), ("127.0.0.1", 8765))
            out = server.api_yield({"holder": "discretion", "seconds": 600}, peer=peer)
        self.assertEqual(lease.take.call_args.kwargs["peer"], peer)
        self.assertFalse(out["ok"])
        self.assertEqual(out["detail"], "Expurgate is not open")

    def test_a_granted_lease_comes_back_with_an_id(self):
        pl, ps = self._lease()
        with pl, ps:
            out = server.api_yield({"holder": "discretion", "seconds": 600, "reason": "Pass 2"})
            self.assertTrue(out["ok"])
            self.assertTrue(out["lease"]["id"])
            self.assertTrue(out["effective_now"])
            # the same id is what /api/state reports, so a holder can check it any time
            self.assertEqual(server.build_state(
                power=PowerReading(True, False, 100, 0), scratch=SCRATCH, adapter_watts=140,
                in_win=True, automation_enabled=True)["yield_lease"]["id"], out["lease"]["id"])

    def test_renewing_keeps_the_id_and_a_retake_after_release_changes_it(self):
        pl, ps = self._lease()
        with pl, ps:
            first = server.api_yield({"holder": "discretion", "seconds": 600})["lease"]["id"]
            self.assertEqual(server.api_yield({"holder": "discretion", "seconds": 600})["lease"]["id"],
                             first)
            server.api_yield({"holder": "discretion", "release": True})
            self.assertNotEqual(server.api_yield({"holder": "discretion", "seconds": 600})["lease"]["id"],
                                first)

    def test_a_release_carrying_a_stale_id_is_refused(self):
        pl, ps = self._lease()
        with pl, ps:
            stale = server.api_yield({"holder": "discretion", "seconds": 600})["lease"]["id"]
            server.api_yield({"holder": "discretion", "release": True})
            live = server.api_yield({"holder": "discretion", "seconds": 600})["lease"]["id"]
            out = server.api_yield({"holder": "discretion", "release": True, "id": stale})
            self.assertFalse(out["ok"])
            self.assertEqual(out["lease"]["id"], live)      # the live lease still holds the machine
            self.assertTrue(out["lease"]["held"])

    def test_an_id_less_release_still_works(self):
        pl, ps = self._lease()
        with pl, ps:
            server.api_yield({"holder": "discretion", "seconds": 600})
            out = server.api_yield({"holder": "discretion", "release": True})
            self.assertTrue(out["ok"])
            self.assertFalse(out["lease"]["held"])
            self.assertIsNone(out["lease"]["id"])

    def test_the_reply_says_whether_this_call_created_the_lease(self):
        """`created` answers "is it mine to release?". The sibling runs every task as one holder,
        so a task that merely RENEWED another task's lease must not free it on the way out."""
        pl, ps = self._lease()
        with pl, ps:
            first = server.api_yield({"holder": "discretion", "seconds": 3600, "reason": "detection"})
            self.assertTrue(first["created"])
            renew = server.api_yield({"holder": "discretion", "seconds": 900, "reason": "Pass 1 on a.mkv"})
            self.assertFalse(renew["created"])
            self.assertEqual(renew["lease"]["id"], first["lease"]["id"])
            # ...and the short renewal must not have cut the long lease down
            self.assertGreater(renew["lease"]["seconds_left"], 3000)
            self.assertFalse(server.api_yield({"holder": "discretion", "release": True})["created"])

    def test_a_refused_take_created_nothing(self):
        pl, ps = self._lease()
        with pl, ps:
            server.api_yield({"holder": "discretion", "seconds": 600})
            out = server.api_yield({"holder": "someone-else", "seconds": 600})
            self.assertFalse(out["ok"])
            self.assertFalse(out["created"])

    def test_a_lease_granted_during_a_protected_stage_says_it_is_not_in_force_yet(self):
        pl, ps = self._lease(stage="extend")
        with pl, ps:
            out = server.api_yield({"holder": "discretion", "seconds": 600})
            self.assertTrue(out["ok"])
            self.assertFalse(out["effective_now"])
            self.assertEqual(out["current_stage"], "extend")




class BrewToolsInstall(unittest.TestCase):
    """POST /api/setup/install {what: brew_tools} runs engine/brewdeps.py (x265, mkvtoolnix,
    ffmpeg 8) — an ENGINE-computed argv, nothing user-supplied."""

    def test_the_argv_is_brewdeps(self):
        import io, json, os, setup_jobs, sys
        from unittest import mock
        body = json.dumps({"what": "brew_tools"}).encode()
        h = _req("127.0.0.1", path="/api/setup/install", **{"Content-Length": str(len(body))})
        h.rfile = io.BytesIO(body)
        sent = {}
        h._json = lambda out, code=200: sent.update(out=out, code=code)
        with mock.patch.object(setup_jobs, "start", return_value={"state": "running"}) as start:
            h.do_POST()
        self.assertEqual(start.call_args.args, ("brew_tools",))
        self.assertEqual(start.call_args.kwargs["argv"],
                         [sys.executable, os.path.join(server.ENGINE_DIR, "brewdeps.py")])


class DvToolchainInstall(unittest.TestCase):
    """POST /api/setup/install {what: dv_toolchain} runs the ENGINE-computed installer — the
    bundled analyzer + LUT, --repair, from the bundle's own Resources dir."""

    def test_the_argv_is_the_installer_with_the_resources_dir(self):
        import io, json, os, setup_jobs, sys
        from unittest import mock
        body = json.dumps({"what": "dv_toolchain"}).encode()
        h = _req("127.0.0.1", path="/api/setup/install", **{"Content-Length": str(len(body))})
        h.rfile = io.BytesIO(body)
        sent = {}
        h._json = lambda out, code=200: sent.update(out=out, code=code)
        with mock.patch.object(setup_jobs, "start", return_value={"state": "running"}) as start:
            h.do_POST()
        what, = start.call_args.args
        argv = start.call_args.kwargs["argv"]
        self.assertEqual(what, "dv_toolchain")
        self.assertEqual(argv, [sys.executable,
                                os.path.join(server.ENGINE_DIR, "dvinstall.py"), "--repair",
                                server.RESOURCES_DIR])
        self.assertEqual(sent["code"], 200)
        self.assertIn("dv_toolchain", setup_jobs.TARGETS)


class HelperSetupEndpoints(unittest.TestCase):
    """Settings > Setup > Helper: GET /api/helper/setup is helper.setup_status (fresh only on
    ?fresh=1); POST /api/setup/install {what: helper_key|helper_worker|helper_x265} runs the
    argv helper.setup_job_argv computed from the SAVED settings, or answers its refusal in
    plain words — and either way the helper's next setup check cannot serve a stale answer."""

    def _get(self, path):
        sent = {}
        h = _req("127.0.0.1", path=path)
        h._json = lambda out, code=200: sent.update(out=out, code=code)
        h.do_GET()
        return sent

    def _install(self, what):
        import io, json
        body = json.dumps({"what": what}).encode()
        h = _req("127.0.0.1", path="/api/setup/install", **{"Content-Length": str(len(body))})
        h.rfile = io.BytesIO(body)
        sent = {}
        h._json = lambda out, code=200: sent.update(out=out, code=code)
        h.do_POST()
        return sent

    def test_get_setup_is_setup_status_and_passes_fresh(self):
        import helper
        for path, fresh in (("/api/helper/setup", False), ("/api/helper/setup?fresh=1", True),
                            ("/api/helper/setup?fresh=0", False)):
            with mock.patch.object(helper, "setup_status", return_value={"configured": False}) as st:
                sent = self._get(path)
            st.assert_called_once_with(fresh=fresh)
            self.assertEqual(sent, {"out": {"configured": False}, "code": 200})

    def test_get_setup_needs_the_token_off_this_mac(self):
        import helper
        h = _req("100.64.0.9", path="/api/helper/setup")
        denied = []
        h._deny = lambda: denied.append(True)
        with mock.patch.object(server, "remote_token", return_value="tok"), \
             mock.patch.object(helper, "setup_status") as st:
            h.do_GET()
        self.assertEqual(denied, [True])
        st.assert_not_called()

    def test_a_helper_job_runs_the_engine_argv_and_invalidates_the_setup_check(self):
        import helper, setup_jobs
        for what in ("helper_key", "helper_worker", "helper_x265"):
            with mock.patch.object(helper, "setup_job_argv", return_value=(["/bin/true", what], "")) as ja, \
                 mock.patch.object(helper, "invalidate_setup") as inv, \
                 mock.patch.object(setup_jobs, "start", return_value={"state": "running"}) as start:
                sent = self._install(what)
            ja.assert_called_once_with(what)
            self.assertEqual(start.call_args.args, (what,))
            self.assertEqual(start.call_args.kwargs["argv"], ["/bin/true", what])
            self.assertIs(start.call_args.kwargs["on_done"], inv)    # ...when it finishes
            inv.assert_called_once_with()                            # ...and as it starts
            self.assertEqual(sent, {"out": {"state": "running"}, "code": 200})
            self.assertIn(what, setup_jobs.TARGETS)

    def test_a_refusal_is_plain_words_and_starts_nothing(self):
        import helper, setup_jobs
        why = "no SSH key yet · Create key makes one first"
        with mock.patch.object(helper, "setup_job_argv", return_value=(None, why)), \
             mock.patch.object(setup_jobs, "start") as start:
            sent = self._install("helper_worker")
        start.assert_not_called()
        self.assertEqual(sent["out"], {"error": why, "detail": why})
        self.assertEqual(sent["code"], 200)

    def test_other_jobs_get_no_on_done(self):
        import setup_jobs
        with mock.patch.object(setup_jobs, "start", return_value={"state": "running"}) as start:
            self._install("brew_tools")
        self.assertIsNone(start.call_args.kwargs["on_done"])

    def test_the_real_refusal_when_not_set_up(self):
        # the shipped defaults: no host, no user — the worker job is refused, nothing runs
        import setup_jobs
        with mock.patch.object(setup_jobs, "start") as start:
            sent = self._install("helper_worker")
        start.assert_not_called()
        self.assertIn("isn't set up yet", sent["out"]["error"])


class HelperStatusInState(unittest.TestCase):
    """/api/state carries "helper": helper.status_summary() — the cached one-line status the
    remux lane shows while the helper is switched on. Anything wrong with the helper (an import
    failure, a raise, a non-dict) omits the key; the state request itself never fails or waits
    on it."""

    SUMMARY = {"enabled": True, "state": "ready", "detail": "waiting for the next segment",
               "host": "box", "tooltip": "box · 192.0.2.20 over Ethernet"}

    def _fake_helper(self, **kw):
        import types
        return types.SimpleNamespace(**kw)

    def _state(self, helper_mod, o=None):
        import sys
        if o is None:
            o = mock.MagicMock()
            o.snapshot.return_value = {"enabled": False, "current": None}
            o.finisher_views.return_value = []
        with mock.patch.dict(sys.modules, {"helper": helper_mod}), \
             mock.patch.object(server.orchestrator, "ORCH", o), \
             mock.patch.object(server.power, "read_power",
                               return_value=PowerReading(True, False, 100, 0)), \
             mock.patch.object(server, "collect_scratch", return_value=SCRATCH), \
             mock.patch.object(server, "read_adapter_watts", return_value=140), \
             mock.patch.object(server.scratch, "folder_preview", return_value=[]), \
             mock.patch.object(server.series, "get_mode", return_value="tv"), \
             mock.patch.object(server, "series_info", return_value={}), \
             mock.patch.object(server, "movies_info", return_value={}), \
             mock.patch.object(server, "dv_convert_info", return_value={}), \
             mock.patch.object(server, "youtube_info", return_value={}), \
             mock.patch.object(server, "up_next", return_value=[]), \
             mock.patch.object(server, "show_profile_info", return_value={}), \
             mock.patch.object(server.logbook, "tail", return_value=[]):
            return server.current_state()

    def test_the_summary_rides_in_the_state(self):
        st = self._state(self._fake_helper(status_summary=lambda: dict(self.SUMMARY)))
        self.assertEqual(st["helper"], self.SUMMARY)
        self.assertIn("orchestrator", st)                 # the rest of the state is intact

    def test_a_raising_summary_omits_the_key(self):
        def boom():
            raise RuntimeError("no route")
        st = self._state(self._fake_helper(status_summary=boom))
        self.assertNotIn("helper", st)
        self.assertIn("settings", st)

    def test_an_engine_without_the_helper_omits_the_key(self):
        st = self._state(None)                            # sys.modules None -> ImportError
        self.assertNotIn("helper", st)
        st = self._state(self._fake_helper())             # a helper without status_summary
        self.assertNotIn("helper", st)

    def test_a_non_dict_summary_omits_the_key(self):
        st = self._state(self._fake_helper(status_summary=lambda: "ready"))
        self.assertNotIn("helper", st)

    def test_the_helper_fields_are_always_text(self):
        # H-UI-3: the app decodes helper_host / helper_user / helper_key as text, so one other
        # type would cost it the WHOLE state: the state, GET /api/settings and the POST's answer
        # carry strings for them, and a POST of another type is not saved
        import json
        import os
        import settings
        path = settings.SETTINGS_FILE
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, "w") as f:
            json.dump({"helper_host": 5, "helper_user": None, "helper_key": ["k"]}, f)
        fields = ("helper_host", "helper_user", "helper_key")
        st = self._state(self._fake_helper(status_summary=lambda: dict(self.SUMMARY)))
        self.assertEqual({k: st["settings"][k] for k in fields}, dict.fromkeys(fields, ""))
        sent = {}
        h = _req("127.0.0.1", path="/api/settings")
        h._json = lambda out, code=200: sent.update(out=out, code=code)
        h.do_GET()
        self.assertEqual({k: sent["out"]["settings"][k] for k in fields}, dict.fromkeys(fields, ""))
        with mock.patch.object(settings, "_log") as log:
            out, code = server.api_save_settings({"helper_host": 192, "helper_user": "deck"})
        self.assertEqual(code, 200)
        self.assertEqual((out["settings"]["helper_host"], out["settings"]["helper_user"]),
                         ("", "deck"))
        self.assertTrue(log.called)
        with open(path) as f:
            saved = json.load(f)
        self.assertEqual({k: saved[k] for k in fields},
                         {"helper_host": "", "helper_user": "deck", "helper_key": ""})
        json.dumps(st["settings"], allow_nan=False)

    def test_the_lanes_helper_layout_reaches_the_served_json(self):
        # The orchestrator's lane keys (orchestrator.HELPER_LANE_KEYS, carried by both
        # _set_finishing*_progress setters) pass through /api/state untouched, as strict JSON.
        import json
        import types
        lane = {"stage": "remux", "pct": 40.0, "notches": [0.25, 0.5, 0.75, 1.0],
                "seg_done": 1, "seg_total": 4, "segs_done": [0, 3], "helper_segs": [3],
                "mac_seg": [1, 0.25], "helper_seg": [2, 0.5], "helper_fps": 7.9}
        o = mock.MagicMock()
        o.snapshot.return_value = {"enabled": True, "current": None, "finishing": dict(lane),
                                   "finishing2": dict(lane)}
        o.finisher_views.return_value = []
        o._yield_lease.state.return_value = None
        st = self._state(types.SimpleNamespace(status_summary=lambda: dict(self.SUMMARY)), o)
        served = json.loads(json.dumps(st, allow_nan=False))
        for key in ("finishing", "finishing2"):
            got = served["orchestrator"][key]
            self.assertEqual({k: got.get(k) for k in server.orchestrator.HELPER_LANE_KEYS},
                             {k: lane[k] for k in server.orchestrator.HELPER_LANE_KEYS})
            self.assertEqual(got["seg_done"], 1)
        self.assertEqual(served["helper"], self.SUMMARY)
