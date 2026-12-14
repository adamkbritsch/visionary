"""The helper, Mac side (helper.py). NOTHING here reaches a real host: every Helper gets an
injected `argv` that runs a local FAKE vworker speaking the wire protocol (it decodes the stream
with the real zstd and stands in for x265) — optionally behind a fake login shell that prints junk
first — every route check runs on mocked command output, and status_summary's refresher only ever
asks injected fakes (setUpModule pins _summary_helper to one that refuses)."""
import ast
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import dvcap
import helper
import settings

ZSTD_OK = os.path.exists(helper.ZSTD)

# ---- fakes (also used by test_dvcap's end-to-end scheduler test) ------------------------------

FAKE_FFMPEG = r'''
import os, sys, time
args = sys.argv[1:]
n = int(args[args.index("-frames:v") + 1]) if "-frames:v" in args else 10
w, h = int(os.environ.get("FAKE_W", "4")), int(os.environ.get("FAKE_H", "2"))
delay = float(os.environ.get("FAKE_DEC_SLEEP", "0"))
fail_at = int(os.environ.get("FAKE_DEC_FAIL_AT", "-1"))
fs = w * h * 3                      # 4:2:0, 10-bit in 16-bit words
out = sys.stdout.buffer
out.write(b"YUV4MPEG2 W%d H%d F24000:1001 Ip A1:1 C420p10 XYSCSS=420P10\n" % (w, h))
for i in range(n):
    if i == fail_at:
        out.flush()
        sys.exit(1)
    half = fs // 2                  # half noise: zstd streams real video, not runs of zeros
    out.write(b"FRAME\n" + os.urandom(half) + bytes([i % 256]) * (fs - half))
    out.flush()
    if delay:
        time.sleep(delay)
'''

FAKE_X265 = r'''
import re, sys
args = sys.argv[1:]
out = args[args.index("--output") + 1]
inp = sys.stdin.buffer
hdr = inp.readline()
w = int(re.search(rb" W(\d+)", hdr).group(1)); h = int(re.search(rb" H(\d+)", hdr).group(1))
fs, n = w * h * 3, 0
with open(out, "wb") as f:
    while inp.readline():
        if len(inp.read(fs)) < fs:
            break
        n += 1
        f.write(b"F")
        sys.stderr.write("%d frames: 2.90 fps, 100.00 kb/s\r" % n)
sys.stderr.write("\nencoded %d frames in 0.10s (2.90 fps), 100.00 kb/s, Avg QP:20.00\n" % n)
'''

# one access-unit delimiter NAL (4-byte start code, type 35): the fake helper's "frame"
AUD = b"\x00\x00\x00\x01\x46\x01\x50"

FAKE_VWORKER = r'''
import base64, json, os, re, shutil, subprocess, sys, time
MAGIC, AUD = b"VWHEVC1\n", b"\x00\x00\x00\x01\x46\x01\x50"
root, mode, verb, args = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
jobs = os.path.join(root, "jobs")
kind, _sep, at = mode.partition(":")
at = int(at) if at else None

def log(name, obj):
    with open(os.path.join(root, name), "a") as f:
        f.write(json.dumps(obj) + "\n")

def final(result, why, frames, rc, code=None):
    rec = {"result": result, "why": why, "frames": frames}
    if code:
        rec["code"] = code
    sys.stderr.write("\nVWORKER " + json.dumps(rec) + "\n")
    sys.stderr.flush()
    sys.exit(rc)

if verb == "sink":                       # vworker sink <bytes> [remote]: the link check
    data = sys.stdin.buffer.read()
    log("calls.log", {"verb": "sink", "args": args, "got": len(data)})
    print(json.dumps({"ok": True, "bytes": len(data), "timed": len(data), "secs": 0.5}))
    sys.exit(0)
if verb == "status":
    log("calls.log", {"verb": "status", "args": args} if args else {"verb": "status"})
    p = os.path.join(root, "status.json")
    print("Welcome to Linux")          # a login banner line before the JSON
    print(open(p).read().strip() if os.path.exists(p) else json.dumps(
        {"ok": True, "why": "", "ac": True, "ethernet": True, "game": None, "heavy": None,
         "free_gb": 400.0, "busy": False, "x265": "4.1+1-1d117be", "version": 1}))
    sys.exit(0)
if verb == "kill":                       # vworker kill [<job>]
    job = args[0] if args else None
    log("calls.log", {"verb": "kill", "job": job})
    shutil.rmtree(os.path.join(jobs, job) if job else jobs, ignore_errors=True)
    open(os.path.join(root, "killed"), "w").close()
    sys.exit(0)
if verb == "put":                        # vworker put <job> <name> <bytes>
    job, name, nbytes = args
    if kind == "put255":
        sys.exit(255)
    if kind == "putfail":
        sys.exit(1)
    if kind == "puthang":
        time.sleep(30)
        sys.exit(1)
    data = sys.stdin.buffer.read()
    log("calls.log", {"verb": "put", "job": job, "name": name, "bytes": int(nbytes), "got": len(data)})
    if len(data) != int(nbytes):
        print(json.dumps({"ok": False, "why": "short read"}))
        sys.exit(1)
    d = os.path.join(jobs, job)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)
    if kind != "putsilent":              # putsilent: exit 0 with no answer at all
        print(json.dumps({"ok": True, "bytes": len(data) + (1 if kind == "putlie" else 0), "sha256": "x"}))
    sys.exit(0)
if verb != "encode":
    sys.exit(1)
job, b64 = args
spec = json.loads(base64.b64decode(b64))
d = os.path.join(jobs, job)
os.makedirs(d, exist_ok=True)
rpu = os.path.join(d, "rpu.bin")
log("encode.log", {"job": job, "spec": spec,
                   "rpu": open(rpu, "rb").read().decode("latin-1") if os.path.exists(rpu) else None})
try:
    if kind == "refuse":
        final("refused", "game running: Test Game", 0, 77, "game")
    if kind == "refuse_nocode":          # an older vworker: no reason code on its line
        final("refused", "game running: Test Game", 0, 77)
    if kind == "die255":
        sys.exit(255)
    if kind == "stall":                  # the link is up but nothing moves: no progress, no HEVC
        time.sleep(30)
        sys.exit(76)
    z = subprocess.Popen(["/opt/homebrew/bin/zstd", "-d", "-q", "-c"], stdin=sys.stdin,
                         stdout=subprocess.PIPE)
    hdr = z.stdout.readline()
    w = int(re.search(rb" W(\d+)", hdr).group(1)); h = int(re.search(rb" H(\d+)", hdr).group(1))
    fs, n, out = w * h * 3, 0, sys.stdout.buffer
    if kind != "nomagic":                # nomagic: the bitstream with no stream marker before it
        out.write(MAGIC); out.flush()
    while z.stdout.readline():
        if len(z.stdout.read(fs)) < fs:
            break
        n += 1
        out.write(b"F" if kind == "badnal" else AUD); out.flush()   # badnal: not HEVC at all
        sys.stderr.write("%d frames: 8.06 fps, 100.00 kb/s\r" % n); sys.stderr.flush()
        if at is not None and n >= at:
            z.kill()
            if kind == "yield":
                final("yielded", "heavy: TestApp", n, 75, "heavy")
            if kind == "disconnect":
                final("disconnected", "parent sshd gone", n, 76)
            final("error", "x265 crashed", n, 1)
    z.wait()
    if n != spec["frames"]:
        final("disconnected", "stdin ended after %d of %d frames" % (n, spec["frames"]), n, 76)
    sys.stderr.write("\nencoded %d frames in 0.10s (8.06 fps), 100.00 kb/s, Avg QP:20.00\n" % n)
    final("ok", "", n - 1 if kind == "short" else n, 0)
finally:
    shutil.rmtree(d, ignore_errors=True)
'''


def write_fakes(dirpath: str) -> dict:
    """The three fake programs as executable files in `dirpath` (each also runs as
    `python3 <path>`): {"ffmpeg", "x265", "vworker"} -> path."""
    paths = {}
    for name, src in (("ffmpeg", FAKE_FFMPEG), ("x265", FAKE_X265), ("vworker", FAKE_VWORKER)):
        p = os.path.join(dirpath, f"fake_{name}.py")
        with open(p, "w") as f:
            f.write(f"#!{sys.executable}\n" + src)
        os.chmod(p, 0o755)
        paths[name] = p
    return paths


X265_TOKEN = "4.1+1-1d117be"            # the fakes' x265 build, injected as "this Mac's" too
ROUTE = (True, "wired via en7 (192.0.2.133)", "192.0.2.133", "en7")


# what a chatty login shell prints before running the command: a motd, a near-miss of the
# stream marker and bytes that look like the start of an HEVC stream — all of it on STDOUT
SHELL_JUNK = "Last login: Tue Oct 28\\nWelcome to Linux\\n\\000\\000\\000\\001\\106\\001VWHEVC0\\nVWHEV"


def fake_argv(vworker: str, root: str, mode: str = "ok", junk: str | None = None):
    """An ssh_argv stand-in: `vworker <remote...>` runs the local fake with its state in root.
    With `junk` (printf format) it runs through /bin/sh like a real ssh login, which prints that
    on stdout (and a line on stderr) before exec'ing vworker."""
    if junk is None:
        return lambda *remote: [sys.executable, vworker, root, mode, *map(str, remote)]
    script = 'printf "%s"; echo "stty: stdin is not a tty" >&2; exec "$@"' % junk
    return lambda *remote: ["/bin/sh", "-c", script, "sh", sys.executable, vworker, root, mode,
                            *map(str, remote)]


def fake_helper(vworker: str, root: str, mode: str = "ok", junk: str | None = None,
                **kw) -> helper.Helper:
    kw.setdefault("enabled", lambda: True)
    kw.setdefault("route_ok", lambda host: ROUTE)
    kw.setdefault("local_x265", lambda: X265_TOKEN)
    return helper.Helper("helper.test", "user", "/nonexistent/key",
                         argv=fake_argv(vworker, root, mode, junk), **kw)


class _RefusingHelper:
    """status_summary's refresher Helper in every test that does not inject its own: never
    reaches anything."""

    def __init__(self, vals):
        self._id = (vals["helper_host"], vals["helper_user"], vals["helper_key"])
        self._route = None

    def available(self):
        return self.availability()[:2]

    def availability(self):
        return False, "test: no helper", "unreachable"


_NO_REAL_REFRESH = mock.patch.object(helper, "_summary_helper", _RefusingHelper)
# the Remote connection switch is the real settings file's otherwise: OFF for every test that
# does not inject remote= itself, so this Mac's own setting never reaches a test
_NO_REAL_REMOTE = mock.patch.object(helper, "_remote_setting", lambda: False)


def setUpModule():
    _NO_REAL_REFRESH.start()
    _NO_REAL_REMOTE.start()


def tearDownModule():
    helper.reset_state()
    _NO_REAL_REMOTE.stop()
    _NO_REAL_REFRESH.stop()


def _wait(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# ---- the ssh command line ---------------------------------------------------------------------

class SshArgv(unittest.TestCase):
    def test_the_protocol_command_line(self):
        # D1: the CHECKED IPv4 (-4), the host only as the known_hosts alias, bound to the wired
        # interface, only the configured key, and nothing from ssh_config can multiplex/jump/tty
        argv = helper.ssh_argv("helper.local", "user", "~/.ssh/helper_key",
                               "192.0.2.133", "en7", "encode", "abc123", "eyJ4Ijox+/=")
        self.assertEqual(argv, [
            "/usr/bin/ssh", "-4", "-i", os.path.expanduser("~/.ssh/helper_key"),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3",
            "-o", "HostKeyAlias=helper.local", "-o", "BindInterface=en7",
            "-o", "IdentitiesOnly=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "ProxyJump=none", "-o", "RequestTTY=no",
            "user@192.0.2.133",
            "~/visionary-worker/bin/vworker", "encode", "abc123", "eyJ4Ijox+/="])

    def test_the_status_probe_shares_one_connection_and_jobs_never(self):
        # the refresher's probe every REFRESH_SECS rode a fresh login each time and filled the
        # helper's journal (766 logins overnight, 2026-11-30): it shares ONE connection of
        # Visionary's own; a job must end with its own connection, so it never shares
        job = helper.ssh_argv("helper.local", "user", "~/.ssh/k", "192.0.2.133", "en7",
                              "encode", "abc123", "eyJ4")
        probe = helper.ssh_argv("helper.local", "user", "~/.ssh/k", "192.0.2.133", "en7",
                                "status", shared=True)
        path = helper.control_path("helper.local", "user", "~/.ssh/k", "192.0.2.133", "en7")
        self.assertIn("ControlMaster=no", job)
        self.assertIn("ControlPath=none", job)
        self.assertNotIn("ControlMaster=no", probe)
        for opt in ("ControlMaster=auto", "ControlPath=" + path,
                    "ControlPersist=%d" % helper.CONTROL_PERSIST,
                    "BatchMode=yes", "BindInterface=en7", "HostKeyAlias=helper.local",
                    "IdentitiesOnly=yes", "ProxyJump=none", "RequestTTY=no"):
            self.assertIn(opt, probe)
        self.assertEqual(probe[-2:], [helper.VWORKER, "status"])
        self.assertTrue(os.path.basename(path).startswith("h-"))
        self.assertEqual(os.path.dirname(path), os.path.expanduser(helper.CONTROL_DIR))
        self.assertLess(len(path) + 18, 104)          # a Unix socket path, plus ssh's temp suffix

    def test_the_shared_connection_is_one_per_link_and_settings(self):
        base = ("helper.local", "user", "~/.ssh/k", "192.0.2.133", "en7")
        p = helper.control_path(*base)
        self.assertEqual(p, helper.control_path(*base))       # stable
        for i, other in enumerate(("other.local", "u2", "~/.ssh/k2", "192.0.2.134", "en8")):
            changed = list(base)
            changed[i] = other
            self.assertNotEqual(p, helper.control_path(*changed), other)

    def test_only_the_status_probe_rides_the_shared_connection(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        seen = []
        h = helper.Helper("helper.local", "user", "/k", enabled=lambda: True,
                          route_ok=lambda _h: (True, "wired via en7", "192.0.2.133", "en7", "wired"))
        self.assertTrue(h.check_route()[0])
        with mock.patch.object(helper, "CONTROL_DIR", os.path.join(tmp, "cm")), \
             mock.patch.object(helper, "_run",
                               side_effect=lambda cmd, timeout, stdin=None:
                               seen.append(cmd) or (0, '{"version": 1}', "")):
            h.status()
            self.assertTrue(os.path.isdir(os.path.join(tmp, "cm")))   # made for its socket
        self.assertIn("ControlMaster=auto", seen[0])
        self.assertTrue(any(a.startswith("ControlPath=" + os.path.join(tmp, "cm", "h-"))
                            for a in seen[0]))
        for verb in (("encode", "j", "x"), ("put", "j", "rpu.bin", "1"), ("kill", "j")):
            cmd = h.argv(*verb)
            self.assertIn("ControlMaster=no", cmd, verb)
            self.assertIn("ControlPath=none", cmd, verb)

    def test_the_put_command_carries_the_byte_count(self):
        argv = helper.ssh_argv("h", "u", "/k", "10.0.0.2", "en5", "put", "job1", "rpu.bin", 4096)
        self.assertEqual(argv[-5:], [helper.VWORKER, "put", "job1", "rpu.bin", "4096"])

    def test_an_unsafe_remote_argument_is_quoted(self):
        self.assertEqual(helper.ssh_argv("h", "u", "/k", "10.0.0.2", "en5", "a b;rm")[-1], "'a b;rm'")

    def test_argv_is_none_until_a_route_was_checked_and_follows_the_check(self):
        verdict = [(True, "wired via en7 (192.0.2.133)", "192.0.2.133", "en7")]
        h = helper.Helper("helper.local", "user", "~/.ssh/k", route_ok=lambda host: verdict[0])
        self.assertIsNone(h.argv("status"))                # nothing over an unchecked route
        self.assertEqual(h.check_route(), (True, "wired via en7 (192.0.2.133)"))
        argv = h.argv("status")
        self.assertIn("user@192.0.2.133", argv)
        self.assertIn("BindInterface=en7", argv)
        self.assertIn("HostKeyAlias=helper.local", argv)
        verdict[0] = (False, "the route to helper.local is Wi-Fi (en0)", "192.0.2.133", "en0")
        self.assertFalse(h.check_route()[0])
        self.assertIsNone(h.argv("status"))                # a failed check leaves no route

    def test_an_ok_verdict_without_address_or_interface_is_refused(self):
        for r in ((True, "wired"), (True, "wired", None, "en7"), (True, "wired", "10.0.0.2", "")):
            h = helper.Helper("h", "u", "/k", route_ok=lambda host, _r=r: _r)
            ok, why = h.check_route()
            self.assertFalse(ok, r)
            self.assertIn("no address and interface", why)
            self.assertIsNone(h.argv("status"))


# ---- is the route wired? ----------------------------------------------------------------------

ROUTE_EN7 = """   route to: 192.0.2.20
destination: 192.0.2.20
  interface: en7
      flags: <UP,HOST,DONE,LLINFO,WASCLONED,IFSCOPE,IFREF>
"""
ROUTE_EN0 = ROUTE_EN7.replace("en7", "en0")
ROUTE_UTUN = ROUTE_EN7.replace("en7", "utun4")
PORTS = """
Hardware Port: Ethernet Adapter (en4)
Device: en4
Ethernet Address: 02:00:00:00:00:04

Hardware Port: USB 10/100/1G/2.5G/5G LAN
Device: en7
Ethernet Address: 02:00:00:00:00:07

Hardware Port: Wi-Fi
Device: en0
Ethernet Address: 02:00:00:00:00:01

Hardware Port: Thunderbolt Bridge
Device: bridge0
Ethernet Address: 02:00:00:00:00:b0

VLAN Configurations
===================
"""
# `networksetup -listnetworkserviceorder` with Wi-Fi ranked ABOVE the USB Ethernet
SERVICE_ORDER = """An asterisk (*) denotes that a network service is disabled.
(1) Wi-Fi
(Hardware Port: Wi-Fi, Device: en0)

(2) USB 10/100/1G/2.5G/5G LAN
(Hardware Port: USB 10/100/1G/2.5G/5G LAN, Device: en7)

(3) Thunderbolt Bridge
(Hardware Port: Thunderbolt Bridge, Device: bridge0)
"""
# `ifconfig`: Wi-Fi AND the cable both up, both on the helper's 192.0.2.0/24
IFCONFIG_BOTH = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether 02:00:00:00:00:01
\tinet 192.0.2.30 netmask 0xffffff00 broadcast 192.0.2.255
\tmedia: autoselect
\tstatus: active
en7: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether 02:00:00:00:00:07
\tinet 192.0.2.31 netmask 0xffffff00 broadcast 192.0.2.255
\tmedia: autoselect (1000baseT <full-duplex>)
\tstatus: active
"""


def mac_runner(route_out="", ports_out=PORTS, route_rc=0, ports_rc=0, ifconfig_out="",
               order_out=SERVICE_ORDER, ssh=None):
    """A fake `run` for the Mac-side commands (ifconfig, networksetup, route) — and, with
    `ssh` = (rc, out, err), setup's login probe. Records every command in `calls`."""
    calls = []

    def run(cmd, timeout):
        calls.append(cmd)
        if cmd[0] == helper.IFCONFIG:
            return 0, ifconfig_out, ""
        if cmd[0] == helper.ROUTE:
            return route_rc, route_out, ""
        if cmd[:2] == [helper.NETWORKSETUP, "-listallhardwareports"]:
            return ports_rc, ports_out, ""
        if cmd[:2] == [helper.NETWORKSETUP, "-listnetworkserviceorder"]:
            return 0, order_out, ""
        if cmd[0] == helper.SSH and ssh is not None:
            return ssh
        raise AssertionError(f"unexpected command {cmd}")
    return run, calls


class WiredRoute(unittest.TestCase):
    def setUp(self):
        helper.reset_state()

    def _runner(self, route_out, ports_out=PORTS, route_rc=0, ports_rc=0, ifconfig_out=""):
        # no interface on the helper's subnet unless a test says so: the route table decides
        return mac_runner(route_out, ports_out, route_rc, ports_rc, ifconfig_out)

    def test_parsers(self):
        self.assertEqual(helper.parse_route_interface(ROUTE_EN7), "en7")
        self.assertIsNone(helper.parse_route_interface("route: writing to routing socket: not in table"))

    def test_a_wired_usb_ethernet_route_is_ok(self):
        run, calls = self._runner(ROUTE_EN7)
        ok, why, ip, iface, code = helper.wired_route_ok("helper.local", run=run,
                                                         resolve=lambda h: "192.0.2.20")
        self.assertTrue(ok, why)
        self.assertIn("en7", why)
        self.assertEqual((ip, iface), ("192.0.2.20", "en7"))   # what the ssh connects over
        self.assertEqual(code, "wired")
        self.assertIn([helper.ROUTE, "-n", "get", "192.0.2.20"], calls)

    # -- H8: the wired interface is picked the way nas_link picks one for the NAS --------------

    def test_a_cable_on_the_helpers_subnet_wins_over_wifi_ranked_first(self):
        # Wi-Fi is FIRST in the service order and the route table says en0 — the old check
        # refused ("the Mac is on Wi-Fi") although the cable reaches the helper
        self.assertEqual([d for _n, d in helper.nas_link.parse_service_order(SERVICE_ORDER)][:2],
                         ["en0", "en7"])                   # the fixture really ranks Wi-Fi first
        run, calls = self._runner(ROUTE_EN0, ifconfig_out=IFCONFIG_BOTH)
        ok, why, ip, iface, code = helper.wired_route_ok("helper.local", run=run,
                                                         resolve=lambda h: "192.0.2.20")
        self.assertEqual((ok, ip, iface, code), (True, "192.0.2.20", "en7", "wired"), why)
        self.assertNotIn(helper.ROUTE, [c[0] for c in calls])     # picked; no route lookup
        argv = helper.ssh_argv("helper.local", "user", "~/.ssh/k", ip, iface, "status")
        self.assertIn("BindInterface=en7", argv)                    # bound to the cable

    def test_only_with_no_cable_on_its_subnet_is_it_wifi(self):
        on_another_subnet = IFCONFIG_BOTH.replace("inet 192.0.2.31", "inet 198.51.100.31")
        unplugged = IFCONFIG_BOTH.replace("(1000baseT <full-duplex>)\n\tstatus: active",
                                          "(none)\n\tstatus: inactive")
        self.assertNotEqual(unplugged, IFCONFIG_BOTH)
        for ifc in (on_another_subnet, unplugged):
            helper.reset_state()
            run, _c = self._runner(ROUTE_EN0, ifconfig_out=ifc)
            ok, why, _ip, iface, code = helper.wired_route_ok("helper.local", run=run,
                                                              resolve=lambda h: "192.0.2.20")
            self.assertEqual((ok, iface, code), (False, "en0", "wifi"), why)

    def test_a_wifi_address_on_the_subnet_is_never_picked(self):
        wifi_only = IFCONFIG_BOTH.split("en7:")[0]
        run, _c = self._runner(ROUTE_EN0, ifconfig_out=wifi_only)
        r = helper.wired_route_ok("h", run=run, resolve=lambda h: "192.0.2.20")
        self.assertEqual((r[0], r[4]), (False, "wifi"))

    def test_without_the_port_list_nothing_is_picked(self):
        # nothing could tell the Wi-Fi from the cable: no pick, and the route alone cannot pass
        run, _c = self._runner(ROUTE_EN7, ports_rc=1, ifconfig_out=IFCONFIG_BOTH)
        r = helper.wired_route_ok("h", run=run, resolve=lambda h: "192.0.2.20")
        self.assertEqual((r[0], r[4]), (False, "route_check"))

    def test_a_tethered_phone_route_is_not_wired(self):
        ports = PORTS + "\nHardware Port: iPhone USB\nDevice: en9\nEthernet Address: 02:00:00:00:00:09\n"
        run, _c = self._runner(ROUTE_EN7.replace("en7", "en9"), ports_out=ports)
        r = helper.wired_route_ok("h", run=run, resolve=lambda h: "192.0.2.20")
        self.assertEqual((r[0], r[3], r[4]), (False, "en9", "not_wired"))

    def test_a_helper_beyond_a_router_over_the_cable_is_wired(self):
        # not on any of the Mac's subnets: the route's own interface, when it is a cable
        run, _c = self._runner(ROUTE_EN7, ifconfig_out=IFCONFIG_BOTH)
        r = helper.wired_route_ok("h", run=run, resolve=lambda h: "203.0.113.9")
        self.assertEqual((r[0], r[3], r[4]), (True, "en7", "wired"))

    # -- H9: once the helper has listed its own wired addresses, only those are tried ---------

    def test_prefer_tries_only_the_listed_addresses_and_never_resolves(self):
        def no_resolve(h):
            raise AssertionError("resolved although the helper listed its addresses")
        run, calls = self._runner(ROUTE_EN0, ifconfig_out=IFCONFIG_BOTH)
        ok, why, ip, iface, code = helper.wired_route_ok(
            "helper.local", run=run, resolve=no_resolve, prefer=["198.51.100.7", "192.0.2.44"])
        self.assertEqual((ok, ip, iface), (True, "192.0.2.44", "en7"), why)   # the wired one
        self.assertEqual(sum(1 for c in calls if c[0] == helper.IFCONFIG), 1)  # read once
        run, _c = self._runner(ROUTE_EN0, ifconfig_out=IFCONFIG_BOTH)
        r = helper.wired_route_ok("helper.local", run=run, resolve=no_resolve,
                                  prefer=["198.51.100.7"])
        self.assertEqual((r[0], r[2], r[4]), (False, "198.51.100.7", "wifi"))  # never another
        run, _c = self._runner(ROUTE_EN0, ifconfig_out=IFCONFIG_BOTH)
        r = helper.wired_route_ok("helper.local", run=run, resolve=lambda h: "192.0.2.20",
                                  prefer=[])
        self.assertEqual((r[0], r[2]), (True, "192.0.2.20"))     # an empty list: the name

    def test_a_wifi_route_is_refused(self):
        run, _calls = self._runner(ROUTE_EN0)
        ok, why, _ip, _iface, code = helper.wired_route_ok("helper.local", run=run,
                                                           resolve=lambda h: "192.0.2.20")
        self.assertFalse(ok)
        self.assertIn("Wi-Fi", why)
        self.assertEqual(code, "wifi")

    def test_a_tunnel_or_unknown_route_is_refused(self):
        for route_out, rc in ((ROUTE_UTUN, 0), ("", 1)):
            helper.reset_state()
            run, _c = self._runner(route_out, route_rc=rc)
            ok, _why, _ip, _iface, code = helper.wired_route_ok("h", run=run,
                                                                resolve=lambda h: "10.0.0.2")
            self.assertFalse(ok, route_out)
            self.assertEqual(code, "not_wired" if rc == 0 else "unreachable", route_out)

    def test_unlisted_ports_or_no_address_is_refused(self):
        run, _c = self._runner(ROUTE_EN7, ports_rc=1)
        r = helper.wired_route_ok("h", run=run, resolve=lambda h: "10.0.0.2")
        self.assertEqual((r[0], r[4]), (False, "route_check"))
        helper.reset_state()
        r = helper.wired_route_ok("h", run=run, resolve=lambda h: None)
        self.assertEqual((r[0], r[4]), (False, "unreachable"))

    def test_a_mac_without_wifi_is_judged_by_the_interface(self):
        run, _c = self._runner(ROUTE_EN7, ports_out=PORTS.replace("Wi-Fi", "Ethernet X"))
        self.assertTrue(helper.wired_route_ok("h", run=run, resolve=lambda h: "10.0.0.2")[0])

    def test_the_verdict_is_never_cached(self):
        # D2: a cached verdict could outlive a pulled cable — every call runs the check again
        out = [ROUTE_EN7]
        calls = []

        def run(cmd, timeout):
            calls.append(cmd)
            if cmd[0] == helper.IFCONFIG:
                return 0, "", ""
            return 0, (out[0] if cmd[0] == helper.ROUTE else PORTS), ""
        self.assertTrue(helper.wired_route_ok("h", run=run, resolve=lambda h: "10.0.0.2")[0])
        n = len(calls)
        self.assertTrue(helper.wired_route_ok("h", run=run, resolve=lambda h: "10.0.0.2")[0])
        self.assertEqual(len(calls), 2 * n)
        out[0] = ROUTE_EN0                                 # the cable is pulled: Wi-Fi takes over
        self.assertFalse(helper.wired_route_ok("h", run=run, resolve=lambda h: "10.0.0.2")[0])

    def test_an_ip_literal_is_not_resolved(self):
        self.assertEqual(helper._resolve_ipv4("192.0.2.20"), "192.0.2.20")

    def test_resolution_asks_for_ipv4_only(self):
        # a .local name resolved to an IPv6 link-local that rode Wi-Fi (55 Mbps): AF_INET only
        with mock.patch.object(helper.socket, "getaddrinfo",
                               return_value=[(2, 1, 6, "", ("192.0.2.133", 0))]) as gai:
            self.assertEqual(helper._resolve_ipv4("helper.local"), "192.0.2.133")
        self.assertEqual(gai.call_args[0][:3], ("helper.local", None, helper.socket.AF_INET))
        with mock.patch.object(helper.socket, "getaddrinfo", side_effect=OSError("nope")):
            self.assertIsNone(helper._resolve_ipv4("helper.local"))

    def test_a_hanging_resolver_is_bounded(self):
        gate = threading.Event()
        with mock.patch.object(helper.socket, "getaddrinfo", side_effect=lambda *a: gate.wait(5)):
            t0 = time.monotonic()
            self.assertIsNone(helper._resolve_ipv4("helper.local", timeout=0.2))
            self.assertLess(time.monotonic() - t0, 2.0)
        gate.set()

    def test_never_raises(self):
        def boom(cmd, timeout):
            raise RuntimeError("no")
        ok, why, ip, iface, code = helper.wired_route_ok("h", run=boom, resolve=lambda h: "10.0.0.2")
        self.assertFalse(ok)
        self.assertIn("failed", why)
        self.assertEqual((ip, iface, code), (None, None, "route_check"))


# ---- this Mac's x265 build (D5) ----------------------------------------------------------------

X265_VERSION_OUT = """x265 [info]: HEVC encoder version 4.1+1-1d117be
x265 [info]: build info [Mac OS X][clang 16.0.0][64 bit] 8bit+10bit+12bit
x265 [info]: using cpu capabilities: NEON Neon_DotProd Neon_I8MM
"""


class LocalX265(unittest.TestCase):
    def setUp(self):
        helper.reset_state()

    def tearDown(self):
        helper.reset_state()

    def test_the_token_is_the_first_lines_version(self):
        self.assertEqual(helper.parse_x265_version(X265_VERSION_OUT), "4.1+1-1d117be")
        self.assertEqual(helper.parse_x265_version("x265 [info]: build info version 9\n"), "9")
        self.assertEqual(helper.parse_x265_version("garbage\nx265 [info]: HEVC encoder version 4.1"), "")
        self.assertEqual(helper.parse_x265_version(""), "")

    def test_read_from_stderr_once_per_process(self):
        calls = []

        def run(cmd, timeout):
            calls.append(cmd)
            return 0, "", X265_VERSION_OUT                 # x265 logs on stderr
        self.assertEqual(helper.local_x265_version("/x/x265", run=run), "4.1+1-1d117be")
        self.assertEqual(helper.local_x265_version("/x/x265", run=run), "4.1+1-1d117be")
        self.assertEqual(calls, [["/x/x265", "--version"]])

    def test_a_failure_is_empty_and_not_cached(self):
        answers = [(None, "", "no such file"), (1, "", X265_VERSION_OUT), (0, "", X265_VERSION_OUT)]
        run = lambda cmd, timeout: answers.pop(0)          # noqa: E731
        self.assertEqual(helper.local_x265_version("/x/x265", run=run), "")
        self.assertEqual(helper.local_x265_version("/x/x265", run=run), "")
        self.assertEqual(helper.local_x265_version("/x/x265", run=run), "4.1+1-1d117be")

    def test_the_default_is_dvcaps_x265(self):
        seen = []
        helper.local_x265_version(run=lambda cmd, timeout: seen.append(cmd) or (0, "", X265_VERSION_OUT))
        self.assertEqual(seen, [[dvcap.X265, "--version"]])

    def _fake_x265(self, path, version):
        """A real program at `path` that logs `version` on stderr like x265 --version."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".new"
        with open(tmp, "w") as f:
            f.write(f"#!/bin/sh\necho 'x265 [info]: HEVC encoder version {version}' >&2\n")
        os.chmod(tmp, 0o755)
        os.replace(tmp, path)

    def test_a_replaced_binary_is_read_again(self):
        # F1: the engine outlives a `brew upgrade` — the next check must see the new build, or
        # the helper keeps encoding with the old one beside the Mac's new one
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        calls = []

        def run(cmd, timeout):
            calls.append(cmd)
            return helper._run(cmd, timeout)
        cellar = os.path.join(td, "Cellar", "x265")
        x265 = os.path.join(td, "bin", "x265")             # Homebrew's symlink into the Cellar
        self._fake_x265(os.path.join(cellar, "4.1", "x265"), "4.1+1-1d117be")
        os.makedirs(os.path.dirname(x265))
        os.symlink(os.path.join(cellar, "4.1", "x265"), x265)
        self.assertEqual(helper.local_x265_version(x265, run=run), "4.1+1-1d117be")
        self.assertEqual(helper.local_x265_version(x265, run=run), "4.1+1-1d117be")
        self.assertEqual(len(calls), 1)                        # the same file: one stat, no run
        # brew upgrade: bin/x265 now leads into a new Cellar folder
        self._fake_x265(os.path.join(cellar, "4.2", "x265"), "4.2+0-abcdef1")
        os.remove(x265)
        os.symlink(os.path.join(cellar, "4.2", "x265"), x265)
        self.assertEqual(helper.local_x265_version(x265, run=run), "4.2+0-abcdef1")
        self.assertEqual(len(calls), 2)
        # a rebuild in place: the same path, a new file
        self._fake_x265(os.path.join(cellar, "4.2", "x265"), "4.2+1-0123456")
        self.assertEqual(helper.local_x265_version(x265, run=run), "4.2+1-0123456")
        self.assertEqual(helper.local_x265_version(x265, run=run), "4.2+1-0123456")
        self.assertEqual(len(calls), 3)

    def test_the_gate_refuses_a_helper_left_on_the_old_build(self):
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        x265 = os.path.join(td, "x265")
        self._fake_x265(x265, "4.1+1-1d117be")
        h = helper.Helper("h", "u", "/k", local_x265=lambda: helper.local_x265_version(x265))
        theirs = {"version": 1, "ok": True, "x265": "4.1+1-1d117be"}
        self.assertEqual(h._judge(theirs), (True, "ready", "ready"))
        self._fake_x265(x265, "4.2+0-abcdef1")
        self.assertEqual(h._judge(theirs)[2], "mismatch")


# ---- status / availability -----------------------------------------------------------------

@unittest.skipUnless(ZSTD_OK, "needs /opt/homebrew/bin/zstd")
class FakeRemoteCase(unittest.TestCase):
    def setUp(self):
        helper.reset_state()
        self.td = tempfile.mkdtemp()
        self.fakes = write_fakes(self.td)
        self.root = os.path.join(self.td, "helper")
        os.makedirs(self.root)
        self.env = mock.patch.dict(os.environ, {"FAKE_W": "4", "FAKE_H": "2", "FAKE_DEC_SLEEP": "0",
                                                "FAKE_DEC_FAIL_AT": "-1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        dvcap.resume_encoders()
        shutil.rmtree(self.td, ignore_errors=True)
        helper.reset_state()

    def helper(self, mode="ok", **kw):
        return fake_helper(self.fakes["vworker"], self.root, mode, **kw)

    def calls(self, name="calls.log"):
        p = os.path.join(self.root, name)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]

    def set_status(self, **fields):
        base = {"ok": True, "why": "", "ac": True, "ethernet": True, "game": None, "heavy": None,
                "free_gb": 400.0, "busy": False, "x265": X265_TOKEN, "version": 1}
        base.update(fields)
        with open(os.path.join(self.root, "status.json"), "w") as f:
            json.dump(base, f)

    def counting_route(self, verdict=ROUTE):
        """A route_ok that counts its calls; `box["v"]` is the verdict it answers."""
        box = {"n": 0, "v": verdict}

        def route_ok(host):
            box["n"] += 1
            return box["v"]
        return box, route_ok


class StatusAndAvailability(FakeRemoteCase):
    def checked(self, **kw):
        h = self.helper(**kw)
        self.assertTrue(h.check_route()[0])
        return h

    def test_status_reads_the_last_json_line(self):
        st = self.checked().status()
        self.assertTrue(st["ok"])
        self.assertEqual(st["version"], 1)

    def test_status_is_none_on_garbage_or_no_answer(self):
        with mock.patch.object(helper, "_run", return_value=(0, "not json\n", "")):
            self.assertIsNone(self.checked().status())
        with mock.patch.object(helper, "_run", return_value=(None, "", "timed out")):
            self.assertIsNone(self.checked().status())

    def test_status_is_never_asked_over_an_unchecked_route(self):
        with mock.patch.object(helper, "_run") as run:
            self.assertIsNone(self.helper().status())
        run.assert_not_called()

    def test_status_uses_its_timeout(self):
        with mock.patch.object(helper, "_run", return_value=(255, "", "")) as run:
            self.checked().status()
        self.assertEqual(run.call_args[0][1], helper.STATUS_TIMEOUT)

    def test_the_route_is_checked_on_every_call_even_with_a_cached_ok(self):
        # D2: only the ssh status probe is cached; the route check runs every time
        box, route_ok = self.counting_route()
        h = self.helper(route_ok=route_ok)
        for _ in range(3):
            self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(box["n"], 3)
        self.assertEqual(len(self.calls()), 1)             # one status ssh for all three
        box["v"] = (False, "the route to helper.test is Wi-Fi (en0)", "192.0.2.133", "en0")
        ok, why = h.available()                            # the cached ok does not outlive it
        self.assertFalse(ok)
        self.assertIn("Wi-Fi", why)
        self.assertEqual(len(self.calls()), 1)

    def test_the_protocol_version_must_be_one(self):
        for v in (2, 0, "1", True, None):
            helper.reset_state()
            self.set_status(version=v)
            ok, why = self.helper().available()
            self.assertFalse(ok, v)
            self.assertIn("protocol", why)
        helper.reset_state()
        with open(os.path.join(self.root, "status.json"), "w") as f:
            json.dump({"ok": True, "why": "", "busy": False, "x265": X265_TOKEN}, f)
        self.assertFalse(self.helper().available()[0])     # no version at all: refused too

    def test_the_x265_build_must_be_this_macs(self):
        self.set_status(x265="4.1")                        # an older/other build: not bit-identical
        ok, why = self.helper().available()
        self.assertFalse(ok)
        self.assertIn("x265 builds differ", why)
        helper.reset_state()
        self.set_status()
        ok, why = self.helper(local_x265=lambda: "").available()
        self.assertEqual((ok, why), (False, "cannot read this Mac's x265 version"))
        helper.reset_state()
        self.assertEqual(self.helper().available(), (True, "ready"))

    def test_the_x265_gate_reads_this_macs_real_token_by_default(self):
        seen = []

        def fake_run(cmd, timeout):
            if cmd[-1] == "--version":
                seen.append(cmd)
                return 0, "", "x265 [info]: HEVC encoder version 4.1+1-1d117be\n"
            return _real_run(cmd, timeout)
        _real_run = helper._run
        h = helper.Helper("helper.test", "user", "/nonexistent/key",
                          argv=fake_argv(self.fakes["vworker"], self.root), enabled=lambda: True,
                          route_ok=lambda host: ROUTE)
        with mock.patch.object(helper, "_run", side_effect=fake_run):
            self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(seen, [[dvcap.X265, "--version"]])

    def test_a_busy_answer_is_never_cached(self):
        # another machine's (or another process's) job: free again the moment it ends
        self.set_status(ok=False, why="busy: job abc running", busy=True)
        h = self.helper()
        self.assertFalse(h.available()[0])
        self.assertFalse(h.available()[0])
        self.assertEqual(len(self.calls()), 2)             # asked again, not served from cache
        self.set_status()
        self.assertEqual(h.available(), (True, "ready"))

    def test_a_heavy_only_refusal_is_never_cached(self):
        # one 1-s sample read heavy: ask again next time instead of sitting out AVAIL_TTL
        for code in ("heavy", None):                       # None: an older vworker sends no code
            helper.reset_state()
            fields = dict(ok=False, why="busy: GPU card0 90% busy", heavy="GPU card0 90% busy")
            if code:
                fields["code"] = code
            self.set_status(**fields)
            os.path.exists(os.path.join(self.root, "calls.log")) and \
                os.remove(os.path.join(self.root, "calls.log"))
            h = self.helper()
            self.assertEqual(h.availability(), (False, "busy: GPU card0 90% busy", "heavy"))
            self.assertFalse(h.available()[0])
            self.assertEqual(len(self.calls()), 2, code)   # asked again, not served from cache
            self.set_status()
            self.assertEqual(h.available(), (True, "ready"))

    def test_low_memory_is_its_own_reason_and_cached_as_usual(self):
        # a resting game keeps its RAM: a lasting state, not a 1-s sample
        self.set_status(ok=False, why="low on memory: 2.0 GB available, needs 3.5",
                        code="low_memory", mem_available_gb=2.0, resting_game="Steam app 7")
        h = self.helper()
        self.assertEqual(h.availability(),
                         (False, "low on memory: 2.0 GB available, needs 3.5", "low_memory"))
        self.assertFalse(h.available()[0])
        self.assertEqual(len(self.calls()), 1)
        helper.reset_state()
        self.set_status(resting_game="Steam app 7", mem_available_gb=6.0)   # rests, room to spare
        self.assertEqual(self.helper().available(), (True, "ready"))

    def test_heavy_with_anything_else_wrong_is_cached_as_usual(self):
        self.set_status(ok=False, why="on battery", ac=False, heavy="GPU card0 90% busy",
                        code="battery")
        h = self.helper()
        self.assertEqual(h.availability(), (False, "on battery", "battery"))
        self.assertFalse(h.available()[0])
        self.assertEqual(len(self.calls()), 1)             # a real refusal: cached

    def test_this_process_holding_the_slot_is_busy_without_a_probe(self):
        a, b = self.helper(), self.helper()                # two lanes, one helper
        self.assertTrue(a.claim())
        try:
            self.assertEqual(b.available(), (False, "busy: another remux is using the helper"))
            self.assertEqual(self.calls(), [])             # no ssh, nothing cached
        finally:
            a.release()
        self.assertEqual(b.available(), (True, "ready"))
        self.assertEqual(len(self.calls()), 1)

    def test_available_needs_the_switch_the_route_and_an_ok_status(self):
        self.assertEqual(self.helper(enabled=lambda: False).available(), (False, "helper is off"))
        helper.reset_state()
        ok, why = self.helper(route_ok=lambda h: (False, "the route to h is Wi-Fi (en0)")).available()
        self.assertFalse(ok)
        self.assertIn("Wi-Fi", why)
        self.assertEqual(self.calls(), [])                 # no route, no ssh at all
        helper.reset_state()
        self.set_status(ok=False, why="on battery", ac=False)
        self.assertEqual(self.helper().available(), (False, "on battery"))
        helper.reset_state()
        self.set_status()
        self.assertEqual(self.helper().available(), (True, "ready"))

    def test_available_is_cached_for_a_minute(self):
        t = [500.0]
        h = self.helper(clock=lambda: t[0])
        self.assertTrue(h.available()[0])
        self.assertTrue(h.available()[0])
        self.assertEqual(len(self.calls()), 1)             # one status ssh for both
        t[0] += helper.AVAIL_TTL + 1
        self.assertTrue(h.available()[0])
        self.assertEqual(len(self.calls()), 2)

    def test_the_switch_is_live_even_with_a_cached_ok(self):
        on = [True]
        h = self.helper(enabled=lambda: on[0])
        self.assertTrue(h.available()[0])
        on[0] = False
        self.assertEqual(h.available(), (False, "helper is off"))

    def test_a_yield_cools_down_for_five_minutes(self):
        t = [100.0]
        h = self.helper(clock=lambda: t[0])
        self.assertTrue(h.available()[0])
        h._note("yielded")
        t[0] += helper.COOLDOWN - 1
        self.assertEqual(h.available(), (False, "cooling down"))
        t[0] += 2
        self.assertTrue(h.available()[0])

    def test_a_refusal_cools_down_like_a_yield(self):
        # D4: "refused" (a game or a heavy app on the helper) behaves exactly like "yielded"
        t = [100.0]
        h = self.helper(clock=lambda: t[0])
        self.assertTrue(h.available()[0])
        h._note("refused")
        t[0] += helper.COOLDOWN - 1
        self.assertEqual(h.available(), (False, "cooling down"))
        t[0] += 2
        self.assertTrue(h.available()[0])

    def test_a_lost_link_or_error_asks_again_next_time(self):
        h = self.helper()
        self.assertTrue(h.available()[0])
        for kind in ("disconnected", "error"):
            h._note(kind)
            self.assertTrue(h.available()[0])              # no cooldown
        self.assertEqual(len(self.calls()), 3)             # re-asked after each

    def test_ok_aborted_and_suspended_change_nothing(self):
        h = self.helper()
        self.assertTrue(h.available()[0])
        for kind in ("ok", "aborted", "suspended"):
            h._note(kind)
            self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(len(self.calls()), 1)             # still the cached answer, no cooldown

    def test_the_cache_is_shared_by_every_helper_for_the_same_machine(self):
        self.helper().available()
        self.helper().available()                          # a second lane's helper
        self.assertEqual(len(self.calls()), 1)

    def test_one_job_slot_per_machine(self):
        a, b = self.helper(), self.helper()
        self.assertTrue(a.claim())
        self.assertFalse(b.claim())
        a.release()
        self.assertTrue(b.claim())
        b.release()
        b.release()                                        # a stray release is harmless


# ---- one segment over the fake wire ----------------------------------------------------------

class EncodeSegment(FakeRemoteCase):
    ARGS = dvcap.build_x265_command("X265", "{rpu}", "{out}", 50, None, "1000,400")[1:]

    def run_seg(self, mode="ok", frames=20, rpu=b"RPU-SLICE", abort=None, on_frame=None, h=None):
        rpu_path = None
        if rpu is not None:
            rpu_path = os.path.join(self.td, "seg_0003.remote.rpu")
            with open(rpu_path, "wb") as f:
                f.write(rpu)
        part = os.path.join(self.td, "seg_0003.hevc.remote.part")
        dec = [sys.executable, self.fakes["ffmpeg"], "-frames:v", str(frames)]
        res = (h or self.helper(mode)).encode_segment(dec, self.ARGS, rpu_path, frames, part,
                                                      abort, on_frame)
        return res, part

    def assert_clean(self):
        self.assertEqual(len(dvcap._LIVE_ENCODERS), 0)     # nothing registered, stopped or running
        self.assertEqual(len(dvcap._LIVE_REMOTE), 0)
        jobs = os.path.join(self.root, "jobs")
        self.assertEqual(os.listdir(jobs) if os.path.isdir(jobs) else [], [])

    def kills(self):
        return [c.get("job") for c in self.calls() if c["verb"] == "kill"]

    def jobs_put(self):
        return [c["job"] for c in self.calls() if c["verb"] == "put"]

    def test_success_streams_the_hevc_back(self):
        ticks = []
        (got, why, kind), part = self.run_seg(on_frame=ticks.append)
        self.assertEqual((got, why, kind), (20, "ok", "ok"))
        with open(part, "rb") as f:
            self.assertEqual(f.read(), AUD * 20)              # the marker is not in the part
        self.assertEqual(ticks, sorted(ticks))
        self.assertEqual(ticks[-1], 20)                    # x265 progress, \r-separated, parsed
        put = [c for c in self.calls() if c["verb"] == "put"]
        enc = self.calls("encode.log")
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0]["name"], "rpu.bin")
        self.assertEqual((put[0]["bytes"], put[0]["got"]), (9, 9))   # D6: the byte count is sent
        self.assertEqual(self.kills(), [])                 # a clean job needs no kill
        self.assertEqual(enc[0]["job"], put[0]["job"])     # the RPU went to the same job
        self.assertEqual(enc[0]["rpu"], "RPU-SLICE")
        self.assertEqual(enc[0]["spec"], {"x265_args": self.ARGS, "frames": 20})
        self.assertIn("{rpu}", enc[0]["spec"]["x265_args"])
        self.assertIn("{out}", enc[0]["spec"]["x265_args"])
        self.assert_clean()

    def test_sdr_uploads_no_rpu(self):
        (got, _why, kind), _part = self.run_seg(rpu=None)
        self.assertEqual((got, kind), (20, "ok"))
        self.assertEqual([c for c in self.calls() if c["verb"] == "put"], [])
        self.assertIsNone(self.calls("encode.log")[0]["rpu"])

    def test_a_yield_is_yielded_and_cools_down(self):
        h = self.helper("yield:5")
        (got, why, kind), part = self.run_seg(h=h)
        self.assertEqual((got, kind), (None, "yielded"))
        self.assertIn("heavy", why)
        self.assertFalse(os.path.exists(part))
        self.assertEqual(h.available(), (False, "cooling down"))
        self.assert_clean()

    def test_lost_links_are_disconnected(self):
        for mode in ("disconnect:5", "die255"):
            helper.reset_state()
            (got, _why, kind), part = self.run_seg(mode)
            self.assertEqual((got, kind), (None, "disconnected"), mode)
            self.assertFalse(os.path.exists(part))
        self.assert_clean()

    def test_no_vworker_line_after_a_put_kills_the_job(self):
        # D6: the put succeeded, then the stream died before any VWORKER line -> `vworker kill <job>`
        (got, _why, kind), _part = self.run_seg("die255")
        self.assertEqual((got, kind), (None, "disconnected"))
        self.assertEqual(self.kills(), self.jobs_put())
        self.assertEqual(len(self.kills()), 1)
        self.assert_clean()

    def test_an_sdr_stream_that_dies_unanswered_kills_the_job_too(self):
        (got, _why, kind), _part = self.run_seg("die255", rpu=None)
        self.assertEqual((got, kind), (None, "disconnected"))
        self.assertEqual(len(self.kills()), 1)
        self.assertEqual(self.kills()[0], self.calls("encode.log")[0]["job"])

    def test_an_answered_failure_needs_no_kill(self):
        # the VWORKER line arrived: the helper already stopped and deleted the job itself
        for mode in ("refuse", "yield:3", "disconnect:3", "error:3"):
            helper.reset_state()
            (got, _why, _kind), _part = self.run_seg(mode)
            self.assertIsNone(got, mode)
        self.assertEqual(self.kills(), [])
        self.assert_clean()

    def test_a_refusal_is_refused(self):
        (got, why, kind), _part = self.run_seg("refuse")
        self.assertEqual((got, kind), (None, "refused"))
        self.assertIn("game running", why)
        self.assert_clean()

    def test_the_route_is_checked_again_right_before_the_encode(self):
        # D2: available() passed, then the cable came out: nothing is sent at all
        box, route_ok = self.counting_route()
        t = [100.0]
        h = self.helper(route_ok=route_ok, clock=lambda: t[0])
        self.assertTrue(h.available()[0])
        box["v"] = (False, "the route to helper.test is Wi-Fi (en0)", "192.0.2.133", "en0")
        (got, why, kind), part = self.run_seg(h=h)
        self.assertEqual((got, kind), (None, "refused"))
        self.assertIn("Wi-Fi", why)
        self.assertEqual(box["n"], 2)
        self.assertEqual([c["verb"] for c in self.calls()], ["status"])   # no put, no encode
        self.assertFalse(os.path.exists(part))
        box["v"] = ROUTE
        # a Mac-side check, not the helper refusing: no cooldown, and the cached ok is gone —
        # the helper is asked again at once
        self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual([c["verb"] for c in self.calls()], ["status", "status"])
        self.assertNotIn("cool", helper._AVAIL[h._id])

    def test_a_route_gone_between_the_check_and_the_send_does_not_cool_down(self):
        real = fake_argv(self.fakes["vworker"], self.root)
        h = helper.Helper("helper.test", "user", "/nonexistent/key", enabled=lambda: True,
                          route_ok=lambda host: ROUTE, local_x265=lambda: X265_TOKEN,
                          argv=lambda *remote: None if remote[0] == "encode" else real(*remote))
        self.assertTrue(h.available()[0])
        (got, why, kind), part = self.run_seg(h=h)
        self.assertEqual((got, kind), (None, "refused"))
        self.assertIn("not sent", why)
        self.assertEqual(self.kills(), self.jobs_put())      # its RPU was handed over: killed
        self.assertFalse(os.path.exists(part))
        self.assertEqual(h.available(), (True, "ready"))     # no cooldown, asked again
        self.assertEqual([c["verb"] for c in self.calls()].count("status"), 2)

    def test_a_refusal_keeps_the_helpers_reason_code_for_the_cooldown(self):
        for mode, code in (("refuse", "game"), ("yield:3", "heavy"), ("refuse_nocode", "busy")):
            helper.reset_state()
            h = self.helper(mode)
            (_got, _why, kind), _part = self.run_seg(h=h)
            self.assertIn(kind, ("refused", "yielded"), mode)
            self.assertEqual(helper._AVAIL[h._id]["cool_code"], code, mode)
            self.assertEqual(h.availability(), (False, "cooling down", "cooling"))

    def test_the_encode_connects_over_the_checked_route(self):
        # no injected argv: the real ssh_argv is built from the verdict the encode just checked
        seen = []

        def fake_popen(cmd, **kw):
            seen.append(cmd)
            raise OSError("not in a test")
        h = helper.Helper("helper.test", "user", "/k", enabled=lambda: True,
                          route_ok=lambda host: ROUTE, local_x265=lambda: X265_TOKEN)
        with mock.patch.object(helper.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(helper, "_run", return_value=(255, "", "")):
            (got, _why, kind), _part = self.run_seg(h=h)
        self.assertEqual((got, kind), (None, "error"))
        self.assertEqual(seen[0][-5:-1], [helper.VWORKER, "put", seen[0][-3], "rpu.bin"])
        self.assertIn("user@192.0.2.133", seen[0])
        self.assertIn("BindInterface=en7", seen[0])

    def test_errors_are_errors(self):
        for mode in ("error:3", "short"):                  # rc 1; rc 0 but the wrong frame count
            (got, _why, kind), part = self.run_seg(mode)
            self.assertEqual((got, kind), (None, "error"), mode)
            self.assertFalse(os.path.exists(part))

    def test_an_rpu_upload_failure_runs_nothing(self):
        for mode, kind in (("putfail", "error"), ("put255", "disconnected")):
            (got, _why, k), _part = self.run_seg(mode)
            self.assertEqual((got, k), (None, kind), mode)
        self.assertEqual(self.calls("encode.log"), [])
        self.assertEqual(self.kills(), [])                 # a failed put leaves nothing to kill

    def test_a_put_answer_that_is_not_the_whole_slice_is_an_error_and_killed(self):
        for mode in ("putlie", "putsilent"):               # another byte count; no answer at all
            helper.reset_state()
            (got, why, kind), _part = self.run_seg(mode)
            self.assertEqual((got, kind), (None, "error"), mode)
            self.assertIn("rpu upload", why)
        self.assertEqual(self.calls("encode.log"), [])
        self.assertEqual(len(self.kills()), 2)             # it may hold the file: killed
        self.assert_clean()

    def _put_in_thread(self, **kw):
        box = {}
        th = threading.Thread(target=lambda: box.update(res=self.run_seg("puthang", **kw)))
        t0 = time.monotonic()
        th.start()
        return th, box, t0

    def test_a_hanging_put_is_killed_on_an_abort(self):
        abort = threading.Event()
        th, box, t0 = self._put_in_thread(abort=abort)
        time.sleep(0.3)
        abort.set()
        th.join(10)
        (got, why, kind), _part = box["res"]
        self.assertEqual((got, why, kind), (None, "aborted", "aborted"))
        self.assertLess(time.monotonic() - t0, 5.0)        # nowhere near the fake's 30 s
        self.assertEqual(self.calls("encode.log"), [])

    def test_a_hanging_put_is_killed_on_a_suspension(self):
        th, box, t0 = self._put_in_thread()
        try:
            time.sleep(0.3)
            dvcap.suspend_encoders()
            th.join(10)
        finally:
            dvcap.resume_encoders()
        (got, _why, kind), _part = box["res"]
        self.assertEqual((got, kind), (None, "suspended"))
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_a_hanging_put_times_out_as_a_lost_link(self):
        self.assertLessEqual(helper.PUT_TIMEOUT, 15)
        with mock.patch.object(helper, "PUT_TIMEOUT", 0.5):
            th, box, t0 = self._put_in_thread()
            th.join(10)
        (got, why, kind), _part = box["res"]
        self.assertEqual((got, kind), (None, "disconnected"))
        self.assertIn("timed out", why)
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_a_stalled_stream_is_killed_as_disconnected(self):
        # 7: no x265 progress line and no HEVC growth for STALL_SECS -> killed, "disconnected"
        self.assertEqual(helper.STALL_SECS, 600)
        with mock.patch.object(helper, "STALL_SECS", 0.6):
            t0 = time.monotonic()
            (got, why, kind), part = self.run_seg("stall")
            elapsed = time.monotonic() - t0
        self.assertEqual((got, kind), (None, "disconnected"))
        self.assertIn("no progress", why)
        self.assertLess(elapsed, 10.0)                     # not the fake's 30 s sleep
        self.assertFalse(os.path.exists(part))
        self.assertEqual(len(self.kills()), 1)             # never answered: killed on the helper
        self.assert_clean()

    def test_a_slow_stream_that_keeps_moving_is_not_a_stall(self):
        # (frames big enough that zstd emits a block per frame, as a real segment's do)
        with mock.patch.object(helper, "STALL_SECS", 0.6), \
                mock.patch.dict(os.environ, {"FAKE_W": "512", "FAKE_H": "512", "FAKE_DEC_SLEEP": "0.05"}):
            (got, _why, kind), _part = self.run_seg(frames=30)   # ~1.5 s, a frame every 50 ms
        self.assertEqual((got, kind), (30, "ok"))

    def test_an_unexpected_failure_is_an_error_and_kills_the_job(self):
        with mock.patch.object(helper.Helper, "_stream", side_effect=RuntimeError("boom")):
            (got, why, kind), _part = self.run_seg()
        self.assertEqual((got, kind), (None, "error"))
        self.assertIn("boom", why)
        self.assertEqual(self.kills(), self.jobs_put())
        self.assert_clean()

    def test_a_local_decode_failure_reads_as_a_cut_stream_and_names_the_decoder(self):
        # the helper sees its stdin end early (76); the segment goes back to the Mac, whose own
        # decode then fails for real — the reason still names the local exit code
        with mock.patch.dict(os.environ, {"FAKE_DEC_FAIL_AT": "5"}):
            (got, why, kind), _part = self.run_seg()
        self.assertEqual((got, kind), (None, "disconnected"))
        self.assertIn("decoder rc=1", why)
        self.assert_clean()

    def test_abort_kills_everything_and_cleans_the_helper(self):
        abort, seen = threading.Event(), {}

        def tick(n):
            if not seen:
                seen["pipe"] = next(iter(dvcap._LIVE_REMOTE))
            abort.set()
        with mock.patch.dict(os.environ, {"FAKE_W": "512", "FAKE_H": "512", "FAKE_DEC_SLEEP": "0.03"}):
            t0 = time.monotonic()
            (got, why, kind), part = self.run_seg(frames=300, abort=abort, on_frame=tick)
            elapsed = time.monotonic() - t0
        self.assertEqual((got, why, kind), (None, "aborted", "aborted"))
        self.assertLess(elapsed, 8.0)                      # nowhere near the 9 s the stream needs
        self.assertEqual(len(seen["pipe"].procs), 3)
        for p in seen["pipe"].procs:
            self.assertIsNotNone(p.poll())                 # all three local processes are gone
        self.assertFalse(os.path.exists(part))
        self.assertEqual(self.kills(), self.jobs_put())    # `vworker kill <job>` ran for THIS job
        self.assert_clean()

    def test_an_abort_before_the_start_does_nothing(self):
        ev = threading.Event()
        ev.set()
        (got, _why, kind), _part = self.run_seg(abort=ev)
        self.assertEqual((got, kind), (None, "aborted"))
        self.assertEqual(self.calls(), [])

    def _pipe(self):
        return next(iter(dvcap._LIVE_REMOTE), None)

    def test_a_suspension_kills_the_remote_pipe_as_suspended(self):
        # D3: never SIGSTOPped — killed at once, "suspended", the helper's job killed, no cooldown
        ticks, box = [], {}
        h = self.helper()
        self.assertEqual(h.available(), (True, "ready"))
        with mock.patch.dict(os.environ, {"FAKE_W": "512", "FAKE_H": "512", "FAKE_DEC_SLEEP": "0.01"}):
            th = threading.Thread(target=lambda: box.update(
                res=self.run_seg(frames=150, on_frame=ticks.append, h=h)))
            th.start()
            try:
                self.assertTrue(_wait(lambda: len(ticks) >= 5))
                pipe = self._pipe()
                self.assertEqual(len(pipe.procs), 3)
                self.assertEqual(len(dvcap._LIVE_ENCODERS), 0)   # not in the SIGSTOP registry
                t0 = time.monotonic()
                self.assertGreaterEqual(dvcap.suspend_encoders(), 1)
                th.join(10)
                self.assertFalse(th.is_alive())                  # done WHILE still suspended
                self.assertLess(time.monotonic() - t0, 5.0)
                for p in pipe.procs:
                    self.assertIsNotNone(p.poll(), p.args)       # killed, not frozen
            finally:
                dvcap.resume_encoders()
                th.join(60)
        (got, why, kind), part = box["res"]
        self.assertEqual((got, kind), (None, "suspended"))
        self.assertIn("suspended", why)
        self.assertFalse(os.path.exists(part))
        self.assertEqual(self.kills(), self.jobs_put())
        self.assertEqual(h.available(), (True, "ready"))         # no cooldown, cache kept
        self.assertEqual(len([c for c in self.calls() if c["verb"] == "status"]), 1)
        self.assert_clean()

    def test_nothing_is_sent_during_a_suspension(self):
        dvcap.suspend_encoders()
        try:
            (got, _why, kind), part = self.run_seg()
        finally:
            dvcap.resume_encoders()
        self.assertEqual((got, kind), (None, "suspended"))
        self.assertEqual(self.calls(), [])                 # no put, no encode, no kill
        self.assertFalse(os.path.exists(part))
        self.assert_clean()

    def test_a_pipe_spawned_as_a_suspension_lands_is_killed_at_once(self):
        # the suspension came between the start check and the spawn: register_remote refuses
        with mock.patch.object(dvcap, "register_remote", return_value=False) as reg, \
                mock.patch.dict(os.environ, {"FAKE_W": "512", "FAKE_H": "512", "FAKE_DEC_SLEEP": "0.01"}):
            t0 = time.monotonic()
            (got, _why, kind), _part = self.run_seg(frames=150)
            elapsed = time.monotonic() - t0
        reg.assert_called_once()
        self.assertEqual((got, kind), (None, "suspended"))
        self.assertLess(elapsed, 5.0)                      # the 150-frame stream needs ~1.5 s+
        self.assertEqual(self.kills(), self.jobs_put())
        self.assert_clean()


# ---- the result mapping, without processes -------------------------------------------------

    # -- 2: the stream's framing over the fake wire ---------------------------------------------
    def test_shell_noise_before_the_stream_is_dropped(self):
        # the remote command runs through the helper user's login shell: whatever its rc files
        # print (a motd, bytes that look like HEVC, a near-miss of the marker) lands on stdout
        # first, and on stderr — none of it may reach the part, and status/put still work
        h = self.helper(junk=SHELL_JUNK)
        self.assertEqual(h.available(), (True, "ready"))
        (got, why, kind), part = self.run_seg(h=h)
        self.assertEqual((got, why, kind), (20, "ok", "ok"))
        with open(part, "rb") as f:
            self.assertEqual(f.read(), AUD * 20)
        self.assertEqual(len(self.jobs_put()), 1)
        self.assertEqual(self.kills(), [])
        self.assert_clean()

    def test_a_stream_without_the_marker_is_an_error(self):
        (got, why, kind), part = self.run_seg("nomagic")
        self.assertEqual((got, kind), (None, "error"))
        self.assertIn("never started", why)
        self.assertFalse(os.path.exists(part))
        self.assert_clean()

    def test_a_stream_that_does_not_open_with_an_aud_or_vps_is_an_error(self):
        h = self.helper("badnal")
        # frames big enough that zstd emits a block per frame (tiny ones all arrive at EOF), and
        # slow: the first NAL is judged, and the stream cut off, long before it could end
        with mock.patch.dict(os.environ, {"FAKE_W": "512", "FAKE_H": "512", "FAKE_DEC_SLEEP": "0.05"}):
            (got, why, kind), part = self.run_seg(h=h)
        self.assertEqual((got, kind), (None, "error"))
        self.assertIn("AUD or VPS", why)
        self.assertFalse(os.path.exists(part))
        self.assertEqual(self.kills(), self.jobs_put())    # cut off unanswered: killed there too
        self.assertEqual(h.available(), (True, "ready"))   # an error never cools the helper down
        self.assert_clean()

    def test_too_much_noise_before_the_marker_is_an_error(self):
        with mock.patch.object(helper, "JUNK_LIMIT", 16):
            (got, why, kind), part = self.run_seg(h=self.helper(junk=SHELL_JUNK))
        self.assertEqual((got, kind), (None, "error"))
        self.assertIn("without its stream marker", why)
        self.assertFalse(os.path.exists(part))
        self.assert_clean()

    def test_x265s_fps_reaches_a_callback_that_takes_it(self):
        seen = []
        (got, _why, kind), _part = self.run_seg(on_frame=lambda n, fps=None: seen.append((n, fps)))
        self.assertEqual((got, kind), (20, "ok"))
        self.assertEqual([n for n, _f in seen][-1], 20)
        self.assertTrue(seen and all(f == 8.06 for _n, f in seen), seen)

    # -- 4: a stop that lands after the helper finished ---------------------------------------
    def test_a_stop_after_the_stream_finished_keeps_the_segment(self):
        # the abort lands once ssh has already exited 0 with the whole stream and an ok VWORKER
        # line — while this side is still reaping it; the watcher sees it, and the segment is
        # STILL ok: it was finished and verified, nothing was cut off
        abort = threading.Event()
        real_popen = helper.subprocess.Popen

        class LatePopen(real_popen):
            def wait(self, timeout=None):
                if "encode" in list(self.args or ()) and not abort.is_set():
                    abort.set()
                    time.sleep(0.6)                       # three of the watcher's polls
                return super().wait(timeout)
        with mock.patch.object(helper.subprocess, "Popen", LatePopen):
            (got, why, kind), part = self.run_seg(abort=abort)
        self.assertTrue(abort.is_set())
        self.assertEqual((got, why, kind), (20, "ok", "ok"))
        with open(part, "rb") as f:
            self.assertEqual(f.read(), AUD * 20)
        self.assertEqual(self.kills(), [])
        self.assert_clean()


class StreamFraming(unittest.TestCase):
    """_StreamFramer / first_nal_verdict on synthetic bytes."""
    VPS = b"\x00\x00\x00\x01\x40\x01\x0c\x01"
    SPS = b"\x00\x00\x00\x01\x42\x01\x01"
    IDR = b"\x00\x00\x01\x26\x01\xaf"

    def test_first_nal_verdict(self):
        v = helper.first_nal_verdict
        self.assertIs(v(AUD), True)
        self.assertIs(v(b"\x00\x00\x01\x46\x01\x50"), True)    # a 3-byte start code
        self.assertIs(v(self.VPS), True)
        self.assertIs(v(self.SPS), False)
        self.assertIs(v(self.IDR), False)
        self.assertIs(v(b"\x00\x00\x00\x01\xc6\x01"), False)    # forbidden_zero_bit set
        for partial in (b"", b"\x00", b"\x00\x00", b"\x00\x00\x00", b"\x00\x00\x00\x01",
                        b"\x00\x00\x00\x01\x46", b"\x00\x00\x01\x46"):
            self.assertIsNone(v(partial), partial)
        for junk in (b"F", b"FFFF", b"\x00F", b"\x00\x00\x02\x46\x01", b"Welcome"):
            self.assertIs(v(junk), False, junk)

    def framed(self, chunks):
        import io
        out = io.BytesIO()
        fr = helper._StreamFramer(out)
        oks = [fr.feed(c) for c in chunks]
        fr.finish()
        return fr, out.getvalue(), oks

    def test_noise_is_dropped_even_byte_by_byte(self):
        noise = b"motd\n\x00\x00\x00\x01\x46\x01VWHEVC0\nVWHEV"
        body = AUD * 3 + self.SPS
        data = noise + helper.STREAM_MAGIC + body
        for chunks in ([data], [bytes([b]) for b in data],
                       [noise + helper.STREAM_MAGIC[:3], helper.STREAM_MAGIC[3:] + body[:2], body[2:]]):
            fr, out, oks = self.framed(chunks)
            self.assertEqual(out, body)
            self.assertTrue(all(oks))
            self.assertIsNone(fr.error)
            self.assertEqual(fr.junk, len(noise))

    def test_a_vps_first_is_fine_and_no_noise_is_fine(self):
        fr, out, _ = self.framed([helper.STREAM_MAGIC + self.VPS + AUD])
        self.assertEqual((out, fr.error, fr.junk), (self.VPS + AUD, None, 0))

    def test_no_marker_never_started(self):
        fr, out, oks = self.framed([AUD * 5])
        self.assertEqual(out, b"")
        self.assertTrue(all(oks))                          # noise until the end, within the limit
        self.assertIn("never started", fr.error)

    def test_a_wrong_first_nal_stops_the_stream(self):
        fr, out, oks = self.framed([helper.STREAM_MAGIC + b"FFFF", AUD])
        self.assertEqual(oks, [False, False])
        self.assertEqual(out, b"")
        self.assertIn("AUD or VPS", fr.error)
        self.assertEqual(fr.state, "bad")

    def test_a_cut_head_is_bad_and_a_bare_marker_is_left_to_the_frame_check(self):
        fr, out, _ = self.framed([helper.STREAM_MAGIC + b"\x00\x00"])
        self.assertEqual((fr.state, out), ("bad", b""))
        fr, out, _ = self.framed([helper.STREAM_MAGIC])
        self.assertEqual((fr.state, fr.error, out), ("head", None, b""))

    def test_the_noise_limit(self):
        with mock.patch.object(helper, "JUNK_LIMIT", 10):
            fr, out, oks = self.framed([b"x" * 30, helper.STREAM_MAGIC + AUD])
        self.assertEqual(oks, [False, False])
        self.assertEqual(out, b"")
        self.assertIn("without its stream marker", fr.error)

    def test_the_noise_limit_holds_when_the_marker_comes_in_the_same_read(self):
        with mock.patch.object(helper, "JUNK_LIMIT", 10):
            fr, out, oks = self.framed([b"x" * 11 + helper.STREAM_MAGIC + AUD, AUD])
            self.assertEqual((oks, out, fr.state), ([False, False], b"", "bad"))
            self.assertIn("without its stream marker", fr.error)
            fr, out, oks = self.framed([b"x" * 10 + helper.STREAM_MAGIC + AUD])   # at the limit
            self.assertEqual((oks, out, fr.error, fr.junk), ([True], AUD, None, 10))


class ResultMapping(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.part = os.path.join(self.td, "p")
        with open(self.part, "wb") as f:
            f.write(b"FFFF")

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def kind(self, rc, final=None, tail=(), frames=4, dec_rc=0, zst_rc=0):
        return helper.Helper._result(rc, final, list(tail), frames, self.part, dec_rc, zst_rc)[2]

    def test_exit_codes(self):
        self.assertEqual(self.kind(0, {"result": "ok", "frames": 4}), "ok")
        self.assertEqual(self.kind(0, None, ["encoded 4 frames in 1s"]), "ok")   # no VWORKER line
        self.assertEqual(self.kind(0, {"result": "ok", "frames": 3}), "error")
        self.assertEqual(self.kind(75), "yielded")
        self.assertEqual(self.kind(76), "disconnected")
        self.assertEqual(self.kind(255), "disconnected")
        self.assertEqual(self.kind(77), "refused")
        self.assertEqual(self.kind(1), "error")
        self.assertEqual(self.kind(-9), "error")
        # ffmpeg exits 1 on the broken pipe a stopped helper leaves, too: local codes never re-kind
        self.assertEqual(self.kind(76, dec_rc=1), "disconnected")
        self.assertEqual(self.kind(75, dec_rc=1), "yielded")
        why = helper.Helper._result(76, {"why": "stdin ended"}, [], 4, self.part, 1, 0)[1]
        self.assertIn("decoder rc=1", why)


# ---- C2: status_summary ----------------------------------------------------------------------

ON = {"helper_enabled": True, "helper_host": "helper.test", "helper_user": "user",
      "helper_key": "/nonexistent/key"}
WORD = {"connected": "connected", "ready": "ready", "paused": "paused", "off": "off",
        "not_connected": "not connected"}


def ui_line(summary: dict) -> str:
    """How the remux lane card reads a summary: "Helper <state> · <detail>"."""
    head = "Helper " + WORD[summary["state"]]
    return head + (" · " + summary["detail"] if summary["detail"] else "")


def worker_whys() -> dict:
    """The worker's WHY_* words (helper_worker/vworker.py, read, never run): {name: text}."""
    with open(os.path.join(helper.WORKER_DIR, "vworker.py")) as f:
        tree = ast.parse(f.read())
    return {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body
            if isinstance(n, ast.Assign) and len(n.targets) == 1
            and getattr(n.targets[0], "id", "").startswith("WHY_")}


class FakeProbe:
    """A refresher Helper stand-in: `answers` is what available() says (a callable may block)."""

    def __init__(self, answer=(True, "ready", "ready"), delay=0.0):
        self.answer, self.delay, self.calls = answer, delay, 0

    def __call__(self, vals):
        probe = self

        class H:
            _id = (vals["helper_host"], vals["helper_user"], vals["helper_key"])
            _route = None

            def availability(self):
                probe.calls += 1
                if probe.delay:
                    time.sleep(probe.delay)
                return probe.answer() if callable(probe.answer) else probe.answer

            def available(self):
                return self.availability()[:2]
        return H()


class StatusSummaryPure(unittest.TestCase):
    def test_the_approved_lines(self):
        cases = [
            ((True, "ready"), "Helper ready · waiting for the next segment"),
            ((False, "game"), "Helper paused · a game is running on it"),
            ((False, "heavy"), "Helper paused · it's busy"),
            ((False, "busy"), "Helper paused · it's busy"),
            ((False, "low_memory"), "Helper paused · it's low on memory"),
            ((False, "low_disk"), "Helper paused · it's low on disk space"),
            ((False, "wifi"), "Helper off · the Mac is on Wi-Fi"),
            ((False, "no_ethernet"), "Helper off · it's not on Ethernet"),
            ((False, "battery"), "Helper off · it's on battery"),
            ((False, "switched_off"), "Helper off · switched off"),
            ((False, "unreachable"), "Helper not connected"),
            ((False, "not_wired"), "Helper not connected"),
            ((False, "route_check"), "Helper not connected"),
            ((False, "mismatch"), "Helper not connected"),
            ((False, "x265_missing"), "Helper not connected"),
            ((False, "error"), "Helper not connected"),
            ((False, ""), "Helper not connected"),
            # free text is never read, whatever words it holds
            ((False, "game running: Hades.exe"), "Helper not connected"),
            ((False, "the route to helper.test is Wi-Fi (en0)"), "Helper not connected"),
        ]
        for (ok, code), want in cases:
            state, detail = helper.summarize_verdict(ok, code)
            self.assertEqual(ui_line({"state": state, "detail": detail}), want, code)

    def test_a_cooldown_says_what_started_it(self):
        v = helper.summarize_verdict
        self.assertEqual(v(False, "cooling", "game"), ("paused", "a game is running on it"))
        self.assertEqual(v(False, "cooling", "heavy"), ("paused", "it's busy"))
        self.assertEqual(v(False, "cooling", "low_memory"), ("paused", "it's low on memory"))
        self.assertEqual(v(False, "cooling", "battery"), ("off", "it's on battery"))
        self.assertEqual(v(False, "cooling", "x265_missing"), ("paused", "it's busy"))
        self.assertEqual(v(False, "cooling"), ("paused", "it's busy"))

    def test_the_status_answers_code(self):
        c = helper.status_code
        base = {"ok": False, "ac": True, "ethernet": True, "game": None, "heavy": None,
                "busy": False}
        self.assertEqual(c(dict(base, code="low_disk")), "low_disk")       # vworker's own word
        self.assertEqual(c(dict(base, code="low_memory", mem_available_gb=2.0)), "low_memory")
        self.assertEqual(c(dict(base, code="game", why="busy: wi-fi-tool")), "game")
        # an older vworker (no "code"): its structured fields, in vworker's own order
        self.assertEqual(c(dict(base, ac=False, game="Hades.exe")), "battery")
        self.assertEqual(c(dict(base, ethernet=False)), "no_ethernet")
        self.assertEqual(c(dict(base, game="Hades.exe", busy=True)), "game")
        self.assertEqual(c(dict(base, busy=True, heavy="cpu")), "busy")
        self.assertEqual(c(dict(base, heavy="GPU card0 90% busy")), "heavy")
        self.assertEqual(c(dict(base, why="low disk: 2.0 GB free, need 20")), "not_ready")
        self.assertEqual(c(dict(base, code="bogus", heavy="x")), "heavy")   # unknown word: derived
        self.assertTrue(helper.heavy_only(dict(base, heavy="x")))
        self.assertTrue(helper.heavy_only(dict(base, heavy="x", code="heavy")))
        for other in (dict(ac=False), dict(ethernet=False), dict(game="g"), dict(busy=True),
                      dict(code="low_disk"), dict(code="low_memory"), dict(heavy=None),
                      dict(ok=True)):
            self.assertFalse(helper.heavy_only(dict(dict(base, heavy="x"), **other)), other)
        # a resting game is only named: the helper's own ok and code decide
        self.assertTrue(helper.heavy_only(dict(base, heavy="x", resting_game="Steam app 7")))

    def test_every_reason_the_worker_sends_is_known_here(self):
        with open(os.path.join(helper.WORKER_DIR, "vworker.py")) as f:     # read, never run
            tree = ast.parse(f.read())
        codes = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                     and [getattr(t, "id", None) for t in n.targets] == ["REASON_CODES"])
        self.assertEqual(set(codes) - {"ready"}, set(helper.HELPER_CODES))
        for code in ("game", "busy", "heavy", "low_memory", "low_disk"):   # pauses, with words
            state, detail = helper.summarize_verdict(False, code)
            self.assertEqual(state, "paused", code)
            self.assertTrue(detail, code)

    def test_the_workers_newer_reasons_need_no_codes_of_their_own(self):
        # a game waking up, woken, started or no longer at rest, a resting game whose memory
        # can't be capped, a scope that would not start, and the console's local AI in use:
        # they come with "game", "low_memory" and "busy", and read as those lines (never their
        # words)
        whys = worker_whys()
        self.assertEqual(sorted(whys), ["WHY_AI", "WHY_NOT_RESTING", "WHY_NO_CAP", "WHY_NO_SCOPE",
                                        "WHY_STARTED", "WHY_WAKING", "WHY_WOKE"])
        for name, code, line in (("WHY_WAKING", "game", "Helper paused · a game is running on it"),
                                 ("WHY_WOKE", "game", "Helper paused · a game is running on it"),
                                 ("WHY_STARTED", "game", "Helper paused · a game is running on it"),
                                 ("WHY_NOT_RESTING", "game", "Helper paused · a game is running on it"),
                                 ("WHY_NO_CAP", "low_memory", "Helper paused · it's low on memory"),
                                 ("WHY_NO_SCOPE", "busy", "Helper paused · it's busy"),
                                 ("WHY_AI", "busy", "Helper paused · it's busy")):
            self.assertIn(code, helper.HELPER_CODES, name)
            state, detail = helper.summarize_verdict(False, code)
            self.assertEqual(ui_line({"state": state, "detail": detail}), line, name)
            state, detail = helper.summarize_verdict(False, "cooling", code)   # after a stop
            self.assertEqual(ui_line({"state": state, "detail": detail}), line, name)
            why = whys[name].replace("%s", "GTA5_Enhanced.exe")
            self.assertEqual(why, " ".join(why.split()), name)    # one plain line
            self.assertNotIn("·", why, name)                      # no dot of its own in a tooltip

    def test_the_host_name_never_picks_the_line(self):
        # hosts whose names hold the words the old classifier matched on
        def no_route(cmd, timeout):
            return 1, "", ""
        cases = [("busybox.local", dict(resolve=lambda h: None)),
                 ("wi-fi-bridge.local", dict(resolve=lambda h: "10.0.0.5", run=no_route)),
                 ("gamebox-heavy.local", None)]
        for host, route in cases:
            helper.reset_state()
            if route is None:                    # routed fine, but no answer from its vworker
                h = helper.Helper(host, "u", "/k", argv=lambda *r: ["false"], enabled=lambda: True,
                                  route_ok=lambda _h: ROUTE, local_x265=lambda: X265_TOKEN)
                with mock.patch.object(helper, "_run", return_value=(255, "", "")):
                    ok, why, code = h.availability()
            else:
                h = helper.Helper(host, "u", "/k", enabled=lambda: True,
                                  route_ok=lambda _h, kw=route: helper.wired_route_ok(_h, **kw))
                ok, why, code = h.availability()
            self.assertFalse(ok)
            self.assertIn(host, why)                     # the words name it...
            self.assertEqual(code, "unreachable", why)
            self.assertEqual(helper.summarize_verdict(ok, code), ("not_connected", ""), why)
        helper.reset_state()

    def test_connected_detail(self):
        d = helper.connected_detail
        info = {"done": [0, 1, 9, 10], "helper_done": [9, 10], "mac": [2, 0.4],
                "helper": [8, 0.25, 7.94]}
        self.assertEqual(d(info), "on seg 9 · 7.9 fps · did 10–11")
        self.assertEqual(d(dict(info, helper=[8, 0.0, 0.0])), "on seg 9 · did 10–11")
        self.assertEqual(d(dict(info, helper_done=[3, 5, 6, 7])), "on seg 9 · 7.9 fps · did 4, 6–8")
        self.assertEqual(d(dict(info, helper=None, helper_done=[])), "")
        self.assertEqual(d(None), "")
        self.assertEqual(d({"helper": ["x"]}), "")

    def test_last_json_tolerates_noise_on_its_line(self):
        self.assertEqual(helper._last_json('VWHEV{"ok": true, "bytes": 9}\n'), {"ok": True, "bytes": 9})
        self.assertEqual(helper._last_json('a {b} {"ok": 1}'), {"ok": 1})
        self.assertIsNone(helper._last_json("motd {not json\n"))


class StatusSummary(FakeRemoteCase):
    ARGS = EncodeSegment.ARGS

    def setUp(self):
        super().setUp()
        self.fields = dict(ON)
        self.patches = [mock.patch.object(settings, "get_settings", side_effect=lambda: dict(self.fields)),
                        mock.patch.object(helper, "_log")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        helper.reset_state()
        for p in self.patches:
            p.stop()
        super().tearDown()

    def probe(self, **kw):
        fake = FakeProbe(**kw)
        p = mock.patch.object(helper, "_summary_helper", fake)
        p.start()
        self.addCleanup(p.stop)
        return fake

    def settle(self, pred, timeout=5.0):
        self.assertTrue(_wait(lambda: pred(helper.status_summary()), timeout),
                        helper.status_summary())
        return helper.status_summary()

    def test_off_means_nothing_runs(self):
        fake = self.probe()
        self.fields["helper_enabled"] = False
        st = helper.status_summary()
        self.assertEqual(st, {"enabled": False, "state": "off", "detail": "switched off",
                              "host": "helper.test", "tooltip": "helper.test"})
        time.sleep(0.1)
        self.assertEqual(fake.calls, 0)
        self.assertIsNone(helper._REFRESH["thread"])        # no refresher at all

    def test_ready_after_the_first_refresh_with_the_route_in_the_tooltip(self):
        self.probe()
        first = helper.status_summary()
        self.assertTrue(first["enabled"])
        self.assertIn(first["state"], ("not_connected", "ready"))
        st = self.settle(lambda s: s["state"] == "ready")
        self.assertEqual(ui_line(st), "Helper ready · waiting for the next segment")
        self.assertEqual(st["host"], "helper.test")
        self.assertNotIn("helper.test", st["detail"])         # the host name only in the tooltip
        self.helper().check_route()                          # the last wired verdict: en7's IPv4
        self.assertEqual(helper.status_summary()["tooltip"], "helper.test · 192.0.2.133 over Ethernet")

    def test_never_blocks_even_while_the_probe_hangs(self):
        fake = self.probe(delay=2.0)
        t0 = time.monotonic()
        for _ in range(20):
            st = helper.status_summary()
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(st["state"], "not_connected")
        self.assertIn("checking", st["tooltip"])
        self.assertTrue(_wait(lambda: fake.calls == 1, 2))   # the refresher is the one asking

    def test_the_refresher_polls_every_minute_and_stops_when_switched_off(self):
        self.assertEqual(helper.REFRESH_SECS, 60)
        answers = [(False, "on battery", "battery")]
        fake = self.probe(answer=lambda: answers[-1])
        with mock.patch.object(helper, "REFRESH_SECS", 0.1):
            st = self.settle(lambda s: s["state"] == "off")
            self.assertEqual(ui_line(st), "Helper off · it's on battery")
            self.assertEqual(st["tooltip"], "helper.test · on battery")
            answers.append((False, "game running: Hades.exe", "game"))
            st = self.settle(lambda s: s["detail"] == "a game is running on it")
            self.assertEqual(ui_line(st), "Helper paused · a game is running on it")
            th = helper._REFRESH["thread"]
            self.assertTrue(th.is_alive())
            self.fields["helper_enabled"] = False
            th.join(3)
            self.assertFalse(th.is_alive())                  # switched off: it stopped by itself
            n = fake.calls
            time.sleep(0.3)
            self.assertEqual(fake.calls, n)

    def test_connected_while_a_remote_segment_is_in_flight(self):
        self.probe()
        h = self.helper()
        box = {}
        with mock.patch.dict(os.environ, {"FAKE_DEC_SLEEP": "0.03"}):
            th = threading.Thread(target=lambda: box.update(r=EncodeSegment.run_seg(self, h=h, frames=40)))
            th.start()
            try:
                st = self.settle(lambda s: s["state"] == "connected")
                self.assertEqual(ui_line(st), "Helper connected")
                h.note_segments({"done": [0, 9, 10], "helper_done": [9, 10], "mac": [1, 0.5],
                                 "helper": [8, 0.3, 7.94]})
                st = helper.status_summary()
                self.assertEqual(ui_line(st), "Helper connected · on seg 9 · 7.9 fps · did 10–11")
                self.assertEqual(st["tooltip"], "helper.test · 192.0.2.133 over Ethernet")
            finally:
                th.join(20)
        self.assertEqual(box["r"][0][2], "ok")
        self.assertNotEqual(helper.status_summary()["state"], "connected")

    def test_a_yield_reads_paused_with_its_reason_at_once(self):
        self.probe()
        self.settle(lambda s: s["state"] == "ready")
        self.helper()._note("yielded", "yielded (rc=75): game running: Hades.exe", "game")
        self.assertEqual(ui_line(helper.status_summary()), "Helper paused · a game is running on it")
        self.helper()._note("yielded", "yielded (rc=75): a game woke up: Hades.exe", "game")
        self.assertEqual(ui_line(helper.status_summary()), "Helper paused · a game is running on it")
        self.helper()._note("yielded", "yielded (rc=75): low on memory: 0.6 GB available",
                            "low_memory")
        self.assertEqual(ui_line(helper.status_summary()), "Helper paused · it's low on memory")

    def test_the_newer_reasons_stay_readable_in_the_line_and_the_tooltip(self):
        # what the worker sends for a game waking up or started beside a job, and for a game
        # resting with too little memory, or whose memory can't be capped: the line reads the
        # code; the tooltip, while no wired route is known, the worker's own words in one line
        whys = worker_whys()
        game, memory = "Helper paused · a game is running on it", "Helper paused · it's low on memory"
        self.probe()
        self.settle(lambda s: s["state"] == "ready")
        for kind, rc, why, code, want in (
                ("yielded", 75, whys["WHY_STARTED"] % "GTA5_Enhanced.exe", "game", game),
                ("yielded", 75, whys["WHY_WOKE"] % "Steam app 3240220", "game", game),
                ("yielded", 75, whys["WHY_WAKING"], "game", game),
                ("refused", 77, whys["WHY_WAKING"], "game", game),
                ("refused", 77, "game running: Steam app 3240220", "game", game),   # under a minute
                ("refused", 77, whys["WHY_NO_CAP"], "low_memory", memory),
                ("refused", 77, "low on memory: 2.7 GB available, needs 6.5 while a game rests",
                 "low_memory", memory),
                ("yielded", 75, "low on memory: 2.5 GB available while a game rests",
                 "low_memory", memory)):
            reason = f"{kind} (rc={rc}): {why}"
            self.helper()._note(kind, reason, code)
            st = helper.status_summary()
            self.assertEqual(ui_line(st), want, why)
            self.assertEqual(st["tooltip"], "helper.test · " + reason, why)
            self.assertEqual(st["tooltip"], " ".join(st["tooltip"].split()), why)

    def test_a_refusal_over_the_wire_reads_its_code_not_its_words(self):
        self.probe()
        self.settle(lambda s: s["state"] == "ready")
        for mode, want in (("refuse", "Helper paused · a game is running on it"),
                           ("refuse_nocode", "Helper paused · it's busy")):
            helper._AVAIL.clear()
            (_got, _why, kind), _part = EncodeSegment.run_seg(self, h=self.helper(mode))
            self.assertEqual(kind, "refused")
            self.assertEqual(ui_line(helper.status_summary()), want, mode)

    def test_two_first_callers_start_one_refresher(self):
        # 2: the refresher is started under the lock — never two, and reset_state stops it
        def alive():
            return [t for t in threading.enumerate() if t.name == "helper-status" and t.is_alive()]
        self.assertTrue(_wait(lambda: not alive(), 5), alive())
        self.probe()
        real_start = threading.Thread.start

        def slow_start(t):
            if t.name == "helper-status":
                time.sleep(0.05)               # widen the window between registering and starting
            return real_start(t)
        with mock.patch.object(threading.Thread, "start", slow_start):
            callers = [threading.Thread(target=helper.status_summary) for _ in range(3)]
            for c in callers:
                c.start()
            for c in callers:
                c.join(5)
        self.assertEqual(len(alive()), 1)
        self.assertIs(alive()[0], helper._REFRESH["thread"])
        helper.reset_state()
        self.assertTrue(_wait(lambda: not alive(), 3), alive())

    def test_bad_settings_read_off_with_why_and_are_logged_once(self):
        fake = self.probe()
        self.fields.update(helper_host="bad host", helper_key="-i")
        for _ in range(3):
            st = helper.status_summary()
            self.assertEqual((st["enabled"], st["state"], st["detail"]),
                             (True, "off", "settings: bad host, key"))
            self.assertIsNone(helper.for_remux())
        self.assertEqual(ui_line(st), "Helper off · settings: bad host, key")
        logged = [c.args[0] for c in helper._log.call_args_list]
        self.assertEqual(len(logged), 1, logged)
        self.assertIn("helper_host='bad host'", logged[0])
        self.assertIn("helper_key='-i'", logged[0])
        time.sleep(0.1)
        self.assertEqual(fake.calls, 0)                       # nothing is ever asked
        self.fields.update(helper_host="helper.test", helper_key="/nonexistent/key")
        self.settle(lambda s: s["state"] == "ready")         # fixed: the line follows

    def test_not_set_up_reads_off_whatever_the_switch_says_and_runs_nothing(self):
        fake = self.probe()
        for enabled in (True, False):
            self.fields.update(helper_enabled=enabled, helper_host="", helper_user="")
            st = helper.status_summary()
            self.assertEqual((st["enabled"], st["state"], st["detail"]), (enabled, "off", "not set up"))
            self.assertEqual(ui_line(st), "Helper off · not set up")
            self.assertIsNone(helper.for_remux())
        for host, user in (("helper.test", ""), ("", "user")):   # either one empty
            self.fields.update(helper_enabled=True, helper_host=host, helper_user=user)
            self.assertEqual(helper.status_summary()["detail"], "not set up")
        time.sleep(0.1)
        self.assertEqual(fake.calls, 0)
        self.assertIsNone(helper._REFRESH["thread"])            # no refresher at all
        self.assertEqual(helper._log.call_args_list, [])        # nothing was typed wrong: no log
        self.fields.update(helper_host="helper.test", helper_user="user")
        self.settle(lambda s: s["state"] == "ready")            # set up: the line follows

    def test_unreadable_settings_are_off(self):
        self.patches[0].stop()
        with mock.patch.object(settings, "get_settings", side_effect=OSError("unreadable")):
            st = helper.status_summary()
        self.patches[0].start()
        self.assertEqual((st["enabled"], st["state"]), (False, "off"))


# ---- settings and for_remux ------------------------------------------------------------------

class HelperSettings(unittest.TestCase):
    def test_defaults(self):
        d = settings.DEFAULT_SETTINGS
        self.assertIs(d["helper_enabled"], False)
        # nothing of anyone's own machine ships: no host, no user — "not set up" — and a key
        # path Setup's Create key makes
        self.assertEqual(d["helper_host"], "")
        self.assertEqual(d["helper_user"], "")
        self.assertEqual(d["helper_key"], "~/.ssh/id_ed25519_visionary_helper")
        self.assertFalse(settings.helper_set_up(d))
        self.assertTrue(settings.helper_field_ok("helper_key", d["helper_key"]))
        self.assertIn("helper_enabled", settings.VALIDATORS)
        for k in ("helper_host", "helper_user", "helper_key"):
            self.assertNotIn(k, settings.VALIDATORS)        # 3: never replaced on write
            self.assertIn(k, settings.HELPER_FIELDS)
        for k in ("helper_enabled", "helper_host", "helper_user", "helper_key"):
            self.assertNotIn(k, settings.LIMITS)

    def test_enabled_is_off_unless_clearly_on(self):
        v = settings._valid_helper_enabled
        for on in (True, 1, "1", "true", "True", "on"):
            self.assertIs(v(on), True, on)
        for off in (False, 0, "0", "false", "off", None, "", "yes please", 2, []):
            self.assertIs(v(off), False, off)

    def test_host_and_user_are_plain_names(self):
        ok = settings.helper_field_ok
        for good in ("helper.local", "192.0.2.20", "box_2", "my-helper"):
            self.assertTrue(ok("helper_host", good), good)
            self.assertTrue(ok("helper_user", good), good)
        for bad in ("-oProxyCommand=x", "a b", "a;b", "", None, "h@x", "../x", 5):
            self.assertFalse(ok("helper_host", bad), bad)
            self.assertFalse(ok("helper_user", bad), bad)

    def test_key_is_a_path_string(self):
        ok = settings.helper_field_ok
        for good in ("~/.ssh/k", "/Users/me/.ssh/k", "~/My Keys/id"):
            self.assertTrue(ok("helper_key", good), good)
        for bad in ("", None, "-i", "a\nb", " ~/.ssh/k", 3, "/k\0", "~/k\r"):
            self.assertFalse(ok("helper_key", bad), bad)
        # F3: only a full path — a bare name would resolve against the engine's folder, inside
        # the app bundle, not ~/.ssh
        for rel in ("id_ed25519", "./id", ".ssh/id", "../id", "~", "~id", "~user/.ssh/id"):
            self.assertFalse(ok("helper_key", rel), rel)
        self.assertFalse(ok("helper_port", "22"))           # not a helper field at all

    def test_a_relative_key_is_saved_as_typed_and_reported(self):
        s, again = self._saved({"helper_key": "id_ed25519"})
        self.assertEqual((s["helper_key"], again["helper_key"]), ("id_ed25519", "id_ed25519"))
        logged = []
        with mock.patch.object(helper, "_log", side_effect=logged.append), \
                mock.patch.object(settings, "get_settings",
                                  return_value={"helper_enabled": True, "helper_host": "box",
                                                "helper_user": "deck", "helper_key": "id_ed25519"}):
            self.assertIsNone(helper.for_remux())
        self.assertIn("helper_key='id_ed25519'", logged[0])

    def test_set_settings_never_stores_a_non_string_helper_field(self):
        # H-UI-3: the app decodes these three as text — a number, a list or a null POSTed to
        # /api/settings is ignored (the saved value stays) and logged once
        logged = []
        settings._LOGGED.clear()
        self.addCleanup(settings._LOGGED.clear)
        before = {"helper_host": "box", "helper_user": "deck", "helper_key": "~/.ssh/k"}
        with mock.patch.object(settings, "_log", side_effect=logged.append):
            s, again = self._saved({"helper_host": 192, "helper_user": ["x"], "helper_key": None,
                                    "plex_throttle": False}, before=before)
            s2, _ = self._saved({"helper_host": 5}, before=before)
        for got in (s, again, s2):
            self.assertEqual({k: got[k] for k in before}, before)
        self.assertIs(s["plex_throttle"], False)           # the rest of the save still lands
        self.assertEqual(len(logged), 3)                   # once per key, not per save
        for k in before:
            self.assertIn(f"Settings: {k} not saved · it must be text, so the saved value stays",
                          logged)
        self.assertNotIn("192", " ".join(logged))
        s, _ = self._saved({"helper_host": "a b"}, before=before)
        self.assertEqual(s["helper_host"], "a b")           # a malformed STRING is still kept

    def test_get_settings_gives_text_for_a_hand_edited_non_string(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "settings.json")
        with open(path, "w") as f:
            json.dump({"helper_host": 5, "helper_user": None, "helper_key": ["k"],
                       "helper_enabled": True}, f)
        with mock.patch.multiple(settings, CONFIG_DIR=d, SETTINGS_FILE=path):
            got = settings.get_settings()
            self.assertEqual((got["helper_host"], got["helper_user"], got["helper_key"]), ("", "", ""))
            self.assertIs(got["helper_enabled"], True)
            self.assertFalse(settings.helper_set_up(got))   # reads "not set up"
            with open(path, "w") as f:
                json.dump({"helper_host": "box"}, f)
            got = settings.get_settings()
            self.assertEqual((got["helper_host"], got["helper_key"]),
                             ("box", "~/.ssh/id_ed25519_visionary_helper"))

    def _saved(self, updates, before=None):
        d = tempfile.mkdtemp()
        try:
            with mock.patch.multiple(settings, CONFIG_DIR=d,
                                     SETTINGS_FILE=os.path.join(d, "settings.json")):
                if before:
                    settings.set_settings(before)
                s = settings.set_settings(updates)
                again = settings.get_settings()
        finally:
            shutil.rmtree(d, ignore_errors=True)
        return s, again

    def test_set_settings_keeps_a_bad_value_as_typed(self):
        # 3: a malformed host/user/key POSTed to /api/settings is SAVED AS TYPED (never swapped
        # for a default that would quietly ssh somewhere else); the switch is still normalised
        s, again = self._saved({"helper_enabled": "on", "helper_host": "bad host",
                                "helper_user": "deck", "helper_key": "-i"})
        for got in (s, again):
            self.assertEqual((got["helper_enabled"], got["helper_host"], got["helper_user"],
                              got["helper_key"]), (True, "bad host", "deck", "-i"))
        s, _ = self._saved({"helper_host": "helper.lan"}, before={"helper_host": "bad host"})
        self.assertEqual(s["helper_host"], "helper.lan")     # and fixing it is just saving again
        s, _ = self._saved({"plex_throttle": False})        # any write saves the defaults too
        self.assertEqual((s["helper_host"], s["helper_user"], s["helper_key"]),
                         ("", "", "~/.ssh/id_ed25519_visionary_helper"))

    def setUp(self):
        helper.reset_state()

    def tearDown(self):
        helper.reset_state()

    def test_for_remux(self):
        with mock.patch.object(settings, "get_settings", return_value={"helper_enabled": False}):
            self.assertIsNone(helper.for_remux())
        with mock.patch.object(settings, "get_settings", return_value={}):
            self.assertIsNone(helper.for_remux())          # absent = the default, off
        with mock.patch.object(settings, "get_settings",
                               return_value={"helper_enabled": True, "helper_host": "helper.lan",
                                             "helper_user": "deck", "helper_key": "~/.ssh/k"}):
            h = helper.for_remux()
        self.assertIsInstance(h, helper.Helper)
        self.assertEqual((h.host, h.user, h.key), ("helper.lan", "deck", "~/.ssh/k"))
        self.assertIsNone(h.argv("status"))                # nothing until a route is checked
        with mock.patch.object(settings, "get_settings", return_value={"helper_enabled": True}):
            self.assertIsNone(helper.for_remux())          # absent fields = the defaults: not set up
        with mock.patch.object(settings, "get_settings", side_effect=OSError("unreadable")):
            self.assertIsNone(helper.for_remux())

    def test_a_malformed_field_is_no_helper_and_says_why_once(self):
        # 10: never a silent fallback to the defaults — a typo must not quietly ssh elsewhere
        logged = []
        bad = {"helper_enabled": True, "helper_host": "helper.lan", "helper_user": "-x",
               "helper_key": "~/.ssh/k"}
        with mock.patch.object(helper, "_log", side_effect=logged.append):
            for fields in (bad, bad, dict(bad, helper_host="a b"),
                           dict(bad, helper_user="deck", helper_key="-i")):
                with mock.patch.object(settings, "get_settings", return_value=fields):
                    self.assertIsNone(helper.for_remux(), fields)
        self.assertEqual(len(logged), 3)                   # once per distinct problem
        self.assertIn("helper_user='-x'", logged[0])
        self.assertIn("helper_host='a b'", logged[1])
        self.assertIn("helper_user='-x'", logged[1])
        self.assertIn("helper_key='-i'", logged[2])
        for msg in logged:
            self.assertTrue(msg.startswith("Helper not used"), msg)
            self.assertTrue(msg.endswith("fix it in Settings > Setup > Helper"), msg)

    def test_a_disabled_helper_never_judges_its_fields(self):
        logged = []
        with mock.patch.object(helper, "_log", side_effect=logged.append), \
                mock.patch.object(settings, "get_settings",
                                  return_value={"helper_enabled": False, "helper_host": "a b"}):
            self.assertIsNone(helper.for_remux())
        self.assertEqual(logged, [])


# ---- H6: an ssh that did not log in, in plain words ------------------------------------------

class SshFailureWords(unittest.TestCase):
    CASES = [
        # (rc, ssh's stderr) -> (kind, detail, action)
        ((255, "Host key verification failed.\n"),
         ("host_key", "this Mac hasn't met the helper yet", "authorize")),
        ((255, "No ED25519 host key is known for helper.local and you have requested strict "
               "checking.\nHost key verification failed.\n"),
         ("host_key", "this Mac hasn't met the helper yet", "authorize")),
        ((255, "user@helper.local: Permission denied (publickey,password).\n"),
         ("auth", "the key isn't authorised on the helper yet", "authorize")),
        ((255, "ssh: Could not resolve hostname helper.local: nodename nor servname provided, "
               "or not known\n"), ("network", "no answer from helper.local", "")),
        ((255, "ssh: connect to host helper.local port 22: Operation timed out\n"),
         ("network", "no answer from helper.local", "")),
        ((255, "ssh: connect to host 192.0.2.20 port 22: No route to host\n"),
         ("network", "no answer from helper.local", "")),
        ((None, "Command '['/usr/bin/ssh']' timed out after 15 seconds"),
         ("network", "no answer from helper.local", "")),
        ((None, ""), ("network", "no answer from helper.local", "")),
        ((255, "ssh: connect to host helper.local port 22: Connection refused\n"),
         ("refused", "helper.local answered, but its SSH server is off · turn on sshd there", "")),
        ((255, "Warning: Identity file /x/k not accessible: No such file or directory.\n"
               "user@helper.local: Permission denied (publickey).\n"),
         ("key_missing", "no SSH key yet · Create key makes one", "")),
        ((255, "kex_exchange_identification: Connection closed by remote host\n"),
         ("other", "the login failed: kex_exchange_identification: Connection closed by remote host",
          "")),
    ]

    def test_the_words(self):
        for (rc, err), want in self.CASES:
            self.assertEqual(helper.ssh_failure(rc, err, "helper.local"), want, err)

    def test_a_changed_host_key_names_the_fix_and_is_not_authorize(self):
        err = ("@@@@@@@@@@@\n@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
               "Host key verification failed.\n")
        kind, detail, action = helper.ssh_failure(255, err, "helper.local")
        self.assertEqual((kind, action), ("host_key_changed", ""))
        self.assertIn("ssh-keygen -R helper.local", detail)

    def test_an_open_key_file_says_chmod(self):
        err = ("@ WARNING: UNPROTECTED PRIVATE KEY FILE! @\nPermissions 0644 for '/x/k' are too "
               "open.\nLoad key \"/x/k\": bad permissions\nuser@h: Permission denied (publickey).\n")
        kind, detail, _a = helper.ssh_failure(255, err, "h", "~/.ssh/k")
        self.assertEqual(kind, "key_perms")
        self.assertIn("chmod 600 ~/.ssh/k", detail)
        # F4: a path that needs quoting is ONE shell word, its ~ expanded (as authorize_command)
        import shlex
        for key in ("~/My Keys/id", "~/Adam's keys/id", "/k/a;b", "/k/$(id)"):
            _k, detail, _a = helper.ssh_failure(255, err, "h", key)
            cmd = detail.split("make it private: ", 1)[1]
            self.assertEqual(shlex.split(cmd), ["chmod", "600", os.path.expanduser(key)], key)

    def test_the_tooltip_words(self):
        w = helper._no_answer_why
        see = " · see Settings > Setup > Helper"
        self.assertEqual(w("h", 255, "Host key verification failed.\n"),
                         "this Mac hasn't met the helper yet" + see)
        self.assertEqual(w("h", 255, "u@h: Permission denied (publickey).\n"),
                         "the key isn't authorised on the helper" + see)
        self.assertEqual(w("h", 255, "ssh: connect to host h port 22: Operation timed out\n"),
                         "no answer from h")
        self.assertEqual(w("h", None, ""), "no answer from h")
        self.assertEqual(w("h", 255, "kex: weird\n"), "the login failed: kex: weird")
        # logged in (the shell's 127, or any exit but ssh's 255) and still no status: the worker
        self.assertEqual(w("h", 127, "bash: vworker: command not found\n"),
                         "the helper's worker did not answer" + see)
        self.assertEqual(w("h", 0, ""), "the helper's worker did not answer" + see)


class StatusProbeFailures(FakeRemoteCase):
    def test_a_login_failure_reads_not_connected_with_its_reason_in_the_tooltip(self):
        for (rc, err), want in (((255, "Host key verification failed.\n"),
                                 "this Mac hasn't met the helper yet"),
                                ((127, "vworker: No such file or directory\n"),
                                 "the helper's worker did not answer"),
                                ((255, ""), "no answer from helper.test")):
            helper.reset_state()
            with mock.patch.object(helper, "_run", return_value=(rc, "", err)):
                ok, why, code = self.helper().availability()
            self.assertEqual((ok, code), (False, "unreachable"), err)   # the UI line: unchanged
            self.assertTrue(why.startswith(want), why)
            self.assertEqual(helper.summarize_verdict(ok, code), ("not_connected", ""))


# ---- H9: the helper's own wired addresses ------------------------------------------------------

class ReportedIPv4(unittest.TestCase):
    def test_the_list(self):
        r = helper.reported_ipv4
        self.assertIsNone(r({"ok": True}))                       # an older vworker
        self.assertIsNone(r({"ipv4": "192.0.2.5"}))              # not a list
        self.assertIsNone(r(None))
        self.assertEqual(r({"ipv4": []}), [])
        self.assertEqual(r({"ipv4": ["192.0.2.5", "192.0.2.5", "10.0.0.2"]}), ["192.0.2.5", "10.0.0.2"])
        self.assertEqual(r({"ipv4": ["127.0.0.1", "0.0.0.0", "224.0.0.1", "999.1.1.1",
                                     "192.0.2.5/24", "-o", 5, None, "169.254.3.4"]}),
                         ["169.254.3.4"])                         # a direct cable's link-local stays


class WiredAddressPreference(FakeRemoteCase):
    WIFI_IP, WIRED_IP = "192.0.2.77", "192.0.2.133"

    def route(self, on_prefer=None):
        """A route_ok that takes `prefer`: without it the name resolves to the helper's Wi-Fi
        address; with it, the first listed address. Its calls' `prefer` go in `seen`."""
        seen = []

        def route_ok(host, prefer=None):
            seen.append(list(prefer) if prefer else None)
            if prefer and on_prefer:
                on_prefer()
            ip = prefer[0] if prefer else self.WIFI_IP
            return True, f"wired via en7 ({ip})", ip, "en7", "wired"
        return seen, route_ok

    def test_a_first_contact_over_an_unlisted_address_asks_again_over_a_listed_one(self):
        # the name resolved to the helper's Wi-Fi: vworker refuses (ssh arrives on its wlan),
        # but lists its cable's address — the very same check goes again over that one
        self.set_status(ok=False, why="no Ethernet: ssh arrives on wlan0", ethernet=False,
                        code="no_ethernet", ipv4=[self.WIRED_IP])
        seen, route_ok = self.route(on_prefer=lambda: self.set_status(ipv4=[self.WIRED_IP]))
        h = self.helper(route_ok=route_ok)
        self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(seen, [None, [self.WIRED_IP]])
        self.assertEqual(h._route, (self.WIRED_IP, "en7"))
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(h.available(), (True, "ready"))         # cached, and over the cable only
        self.assertEqual(seen[-1], [self.WIRED_IP])
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(helper._known_ipv4(h._id), [self.WIRED_IP])

    def test_never_an_unlisted_address_once_a_list_is_known(self):
        h = self.helper(route_ok=lambda host: (True, "wired via en7 (192.0.2.77)", self.WIFI_IP, "en7"))
        helper._WIRED_IPS[h._id] = [self.WIRED_IP]
        ok, why = h.check_route()                    # a route_ok that cannot take the list
        self.assertFalse(ok)
        self.assertIn("not one of the helper's wired addresses", why)
        self.assertIsNone(h.argv("status"))
        self.assertEqual(self.calls(), [])           # nothing was sent there
        # availability() forgets a list whose route check fails (F2) and starts from the name, as
        # at first contact: one status probe, which lists the wired address again — and the
        # resolved one is still refused
        self.set_status(ipv4=[self.WIRED_IP])
        self.assertEqual(h.availability()[2], "not_wired")
        self.assertEqual([c["verb"] for c in self.calls()], ["status"])
        self.assertEqual(helper._known_ipv4(h._id), [self.WIRED_IP])
        self.assertIsNone(h.argv("status"))

    def test_a_stale_list_that_routes_over_wifi_is_learned_again(self):
        # F2: the LAN was renumbered while the engine ran — the remembered address is on no
        # cable's subnet now, so it routes over Wi-Fi, and no probe would ever replace it
        old, new = "192.168.1.50", "10.0.0.50"
        seen = []

        def route_ok(host, prefer=None):
            seen.append(list(prefer) if prefer else None)
            ip = prefer[0] if prefer else new         # the name resolves on the cable's subnet
            if ip == old:
                return False, f"the route to {host} is Wi-Fi (en0)", ip, "en0", "wifi"
            return True, f"wired via en7 ({ip})", ip, "en7", "wired"
        self.set_status(ipv4=[new])
        h = self.helper(route_ok=route_ok)
        helper._WIRED_IPS[h._id] = [old]
        self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(seen, [[old], None])
        self.assertEqual(h._route, (new, "en7"))
        self.assertEqual(helper._known_ipv4(h._id), [new])
        helper._AVAIL.clear()
        self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(seen[-1], [new])             # the new list from here on

    def test_a_failed_route_by_name_too_sends_nothing(self):
        # the cable is out: the list's route fails, and so does the name's — no probe at all
        seen = []

        def route_ok(host, prefer=None):
            seen.append(list(prefer) if prefer else None)
            ip = prefer[0] if prefer else self.WIFI_IP
            return False, f"the route to {host} is Wi-Fi (en0)", ip, "en0", "wifi"
        h = self.helper(route_ok=route_ok)
        helper._WIRED_IPS[h._id] = [self.WIRED_IP]
        self.assertEqual(h.availability()[2], "wifi")
        self.assertEqual(seen, [[self.WIRED_IP], None])
        self.assertEqual(self.calls(), [])
        self.assertIsNone(h.argv("status"))
        h.availability()                              # no list left: the name only, once
        self.assertEqual(seen[2:], [None])

    def test_an_empty_list_or_an_older_vworker_keeps_the_resolved_address(self):
        for fields in ({"ipv4": []}, {}):
            helper.reset_state()
            self.set_status(**fields)
            seen, route_ok = self.route()
            h = self.helper(route_ok=route_ok)
            self.assertEqual(h.available(), (True, "ready"))
            helper._AVAIL.clear()
            self.assertEqual(h.available(), (True, "ready"))
            self.assertEqual(seen, [None, None], fields)
            self.assertEqual(h._route[0], self.WIFI_IP)

    def test_no_answer_over_the_listed_address_forgets_the_list(self):
        seen, route_ok = self.route()
        h = self.helper(route_ok=route_ok)
        helper._WIRED_IPS[h._id] = [self.WIRED_IP]       # say, a lease that has moved since
        with mock.patch.object(helper, "_run", return_value=(255, "", "")):
            self.assertEqual(h.availability()[2], "unreachable")
        self.assertEqual(seen, [[self.WIRED_IP]])
        self.assertEqual(helper._known_ipv4(h._id), [])  # the next check starts from the name
        helper._AVAIL.clear()
        self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(seen[-1], None)

    def test_the_real_check_binds_to_the_cable_for_a_listed_address(self):
        run, _calls = mac_runner(ROUTE_EN0, ifconfig_out=IFCONFIG_BOTH)
        h = helper.Helper("helper.local", "user", "~/.ssh/k", enabled=lambda: True,
                          route_ok=lambda host, prefer=None: helper.wired_route_ok(
                              host, run=run, resolve=lambda _h: "198.51.100.9", prefer=prefer))
        helper._WIRED_IPS[h._id] = ["192.0.2.44"]
        self.assertTrue(h.check_route()[0])
        argv = h.argv("status")
        self.assertIn("user@192.0.2.44", argv)
        self.assertIn("BindInterface=en7", argv)


# ---- C3: setup_status ----------------------------------------------------------------------------

class SetupStatus(unittest.TestCase):
    def setUp(self):
        helper.reset_state()
        self.td = tempfile.mkdtemp()
        self.key = os.path.join(self.td, "k")
        for p in (self.key, self.key + ".pub"):
            with open(p, "w") as f:
                f.write("test key\n")
        self.fields = {"helper_enabled": True, "helper_host": "helper.local",
                       "helper_user": "user", "helper_key": self.key}
        self.status = {"ok": True, "why": "ready", "code": "ready", "ac": True, "ethernet": True,
                       "game": None, "heavy": None, "free_gb": 400.0, "busy": False,
                       "x265": X265_TOKEN, "version": 1, "sha256": helper.worker_sha256(),
                       "ipv4": ["192.0.2.20"]}
        self.patches = [mock.patch.object(settings, "get_settings", side_effect=lambda: dict(self.fields)),
                        mock.patch.object(helper, "_log"),
                        mock.patch.object(helper, "_resolve_ipv4", lambda h, timeout=None: "192.0.2.20")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        helper.reset_state()
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.td, ignore_errors=True)

    def ready_probe(self):
        fake = FakeProbe()
        p = mock.patch.object(helper, "_summary_helper", fake)
        p.start()
        self.addCleanup(p.stop)
        return fake

    def check(self, ssh=None, route_out=ROUTE_EN7, ifconfig_out=IFCONFIG_BOTH, fresh=True,
              mac=X265_TOKEN):
        if ssh is None:
            ssh = (0, "Last login: today\n" + json.dumps(self.status) + "\n", "")
        run, calls = mac_runner(route_out, ifconfig_out=ifconfig_out, ssh=ssh)
        out = helper.setup_status(fresh, run=run, local_x265=lambda: mac)
        self.calls = calls
        return out, {c["id"]: c for c in out["checks"]}

    def sshs(self):
        return [c for c in self.calls if c[0] == helper.SSH]

    def test_the_shape_and_order(self):
        self.ready_probe()
        out, _c = self.check()
        self.assertEqual(set(out), {"configured", "host", "user", "key", "key_exists", "pubkey",
                                    "authorize_cmd", "mac_x265", "helper_x265", "checks",
                                    "checked_at"})
        self.assertEqual([c["id"] for c in out["checks"]],
                         ["login", "wired", "worker", "x265", "sleep", "helper"])
        for c in out["checks"]:
            self.assertEqual(set(c), {"id", "ok", "detail", "action"})
        self.assertEqual((out["host"], out["user"], out["key"]), ("helper.local", "user", self.key))
        self.assertTrue(out["key_exists"])
        self.assertEqual(out["pubkey"], os.path.abspath(self.key + ".pub"))
        self.assertEqual(out["authorize_cmd"], f"ssh-copy-id -i {self.key}.pub user@helper.local")
        self.assertGreater(out["checked_at"], 0)
        json.dumps(out, allow_nan=False)                     # strict JSON

    def test_the_login_probe_is_vworker_status_with_the_key_over_the_normal_route(self):
        self.ready_probe()
        self.check()
        argv = self.sshs()[0]
        self.assertEqual(argv, helper.login_argv("helper.local", "user", self.key, "status"))
        for opt in ("BatchMode=yes", "IdentitiesOnly=yes", "ConnectTimeout=8"):
            self.assertIn(opt, argv)
        self.assertNotIn("-4", argv)
        self.assertFalse(any(a.startswith("BindInterface") for a in argv))
        self.assertEqual(argv[-3:], ["user@helper.local", helper.VWORKER, "status"])

    def test_everything_ready(self):
        self.ready_probe()
        out, c = self.check()
        self.assertTrue(out["configured"])
        self.assertEqual({k: (v["ok"], v["detail"], v["action"]) for k, v in c.items()}, {
            "login": (True, "logged in as user", ""),
            "wired": (True, "over Ethernet (en7)", ""),
            "worker": (True, "installed", ""),
            "x265": (True, f"x265 {X265_TOKEN}, the same as this Mac", ""),
            "sleep": (None, "", ""),                      # this worker sends no sleep_block
            "helper": (True, "ready · waiting for the next segment", "")})
        self.assertEqual((out["mac_x265"], out["helper_x265"]), (X265_TOKEN, X265_TOKEN))
        # the first contact told the remux the helper's own wired address
        self.assertEqual(helper._known_ipv4(("helper.local", "user", self.key)), ["192.0.2.20"])

    def test_not_set_up_or_bad_fields_run_nothing(self):
        for fields, want in (({"helper_host": ""}, "not set up"), ({"helper_user": ""}, "not set up"),
                             ({"helper_host": "a b"}, "settings: bad host"),
                             ({"helper_user": "-x", "helper_key": ""}, "settings: bad user, key")):
            helper.reset_state()
            self.fields.update(helper_host="helper.local", helper_user="user", helper_key=self.key)
            self.fields.update(fields)
            out = helper.setup_status(True, run=lambda cmd, t: self.fail(cmd), local_x265=lambda: "")
            self.assertFalse(out["configured"], fields)
            self.assertEqual(out["authorize_cmd"], "")
            self.assertEqual([(c["id"], c["ok"]) for c in out["checks"]],
                             [(i, None) for i in ("login", "wired", "worker", "x265", "sleep",
                                                  "helper")])
            self.assertEqual(out["checks"][0]["detail"], want)

    def test_no_key_yet(self):
        os.remove(self.key)
        os.remove(self.key + ".pub")
        out, c = self.check()
        self.assertEqual((c["login"]["ok"], c["login"]["detail"]), (False, "no SSH key yet · Create key makes one"))
        self.assertEqual((out["key_exists"], out["pubkey"]), (False, ""))
        self.assertEqual(self.sshs(), [])                    # no ssh without a key
        self.assertTrue(c["wired"]["ok"])                     # the route is judged anyway
        for k in ("worker", "x265", "sleep", "helper"):
            self.assertIsNone(c[k]["ok"], k)

    def test_login_failures_in_plain_words(self):
        for (rc, err), (_kind, detail, action) in SshFailureWords.CASES:
            helper.reset_state()
            _out, c = self.check(ssh=(rc, "", err))
            self.assertEqual((c["login"]["ok"], c["login"]["detail"], c["login"]["action"]),
                             (False, detail, action), err)
            for k in ("worker", "x265", "sleep", "helper"):
                self.assertIsNone(c[k]["ok"], (k, err))
            self.assertEqual(c["sleep"]["detail"], "")

    def test_logged_in_without_a_worker(self):
        out, c = self.check(ssh=(127, "", "bash: line 1: /home/user/visionary-worker/bin/vworker: "
                                           "No such file or directory\n"))
        self.assertEqual((c["login"]["ok"], c["login"]["detail"]), (True, "logged in as user"))
        self.assertEqual((c["worker"]["ok"], c["worker"]["detail"], c["worker"]["action"]),
                         (False, "not installed", "helper_worker"))
        self.assertEqual((c["x265"]["ok"], c["x265"]["detail"]), (None, "install the worker first"))
        self.assertEqual((c["sleep"]["ok"], c["sleep"]["detail"]), (None, ""))
        self.assertEqual(out["helper_x265"], "")
        self.assertFalse(c["helper"]["ok"])                    # the refresher's refusing fake
        self.assertTrue(c["helper"]["detail"].startswith("not connected"))

    def test_an_older_worker_and_other_x265_builds(self):
        cases = [(dict(sha256="0" * 64), "worker", (False, "an older worker · Install updates it",
                                                    "helper_worker")),
                 (dict(sha256=None), "worker", (False, "an older worker · Install updates it",
                                                "helper_worker")),
                 (dict(x265=""), "x265", (False, "not built yet", "helper_x265")),
                 (dict(x265="4.3"), "x265", (False, f"x265 4.3 on the helper, {X265_TOKEN} on this "
                                                    f"Mac · Build replaces it", "helper_x265"))]
        for fields, cid, want in cases:
            helper.reset_state()
            st = dict(self.status, **fields)
            out, c = self.check(ssh=(0, json.dumps(st) + "\n", ""))
            self.assertEqual((c[cid]["ok"], c[cid]["detail"], c[cid]["action"]), want, fields)
        self.assertEqual(out["helper_x265"], "4.3")

    def test_the_sleep_words(self):
        # K2: the worker's systemd-inhibit probe — never a failure, so never in Ready's way
        self.ready_probe()
        cases = [(True, (True, "it stays awake while it encodes", "")),
                 (False, (None, "it can't keep itself awake over ssh · turn off automatic sleep "
                                "while it's plugged in", "")),
                 (None, (None, "", "")),                 # no systemd-inhibit there
                 ("yes", (None, "", "")),                # junk is unknown, not a yes
                 (1, (None, "", ""))]
        for v, want in cases:
            helper.reset_state()
            _out, c = self.check(ssh=(0, json.dumps(dict(self.status, sleep_block=v)) + "\n", ""))
            self.assertEqual((c["sleep"]["ok"], c["sleep"]["detail"], c["sleep"]["action"]), want, v)
            self.assertTrue(c["helper"]["ok"], v)        # the rest is untouched
            self.assertNotIn(False, [x["ok"] for x in _out["checks"]], v)
        helper.reset_state()                             # an older worker: no field at all
        _out, c = self.check(ssh=(0, json.dumps(dict(self.status, sha256="0" * 64)) + "\n", ""))
        self.assertEqual((c["sleep"]["ok"], c["sleep"]["detail"], c["sleep"]["action"]),
                         (None, "", ""))
        self.assertEqual(helper._sleep_check(None), {"id": "sleep", "ok": None, "detail": "",
                                                     "action": ""})

    def test_a_relative_key_is_a_bad_key(self):
        # F3: a bare name would resolve inside the app bundle — reported, never run
        self.fields["helper_key"] = "id_ed25519"
        out = helper.setup_status(True, run=lambda cmd, t: self.fail(cmd), local_x265=lambda: "")
        self.assertFalse(out["configured"])
        self.assertEqual(out["key"], "id_ed25519")             # shown as saved
        self.assertFalse(out["key_exists"])
        self.assertEqual(out["checks"][0]["detail"], "settings: bad key")

    def test_no_x265_on_this_mac(self):
        out, c = self.check(mac="")
        self.assertEqual((c["x265"]["ok"], c["x265"]["detail"]),
                         (None, "install the command-line tools first"))
        self.assertEqual(out["mac_x265"], "")

    def test_switched_off_the_helper_line_is_not_applicable(self):
        fake = self.ready_probe()
        self.fields["helper_enabled"] = False
        _out, c = self.check()
        self.assertEqual((c["helper"]["ok"], c["helper"]["detail"]), (None, "off · switched off"))
        self.assertTrue(c["login"]["ok"])                      # Setup works before the switch
        self.assertEqual(fake.calls, 0)

    def test_the_helper_line_uses_the_status_lines_words(self):
        self.ready_probe().answer = (False, "game running: Test Game", "game")
        _out, c = self.check()
        self.assertEqual((c["helper"]["ok"], c["helper"]["detail"]),
                         (False, "paused · a game is running on it"))
        helper.reset_state()
        self.ready_probe().answer = (False, "low on memory: 2.0 GB available, needs 3.5",
                                     "low_memory")
        _out, c = self.check()
        self.assertEqual((c["helper"]["ok"], c["helper"]["detail"]),
                         (False, "paused · it's low on memory"))

    def test_the_helper_line_for_the_newer_reasons(self):
        whys = worker_whys()
        for why, code, words in (
                (whys["WHY_WAKING"], "game", "paused · a game is running on it"),
                ("game running: Steam app 3240220", "game", "paused · a game is running on it"),
                (whys["WHY_NO_CAP"], "low_memory", "paused · it's low on memory"),
                ("low on memory: 2.7 GB available, needs 6.5 while a game rests", "low_memory",
                 "paused · it's low on memory")):
            helper.reset_state()
            self.ready_probe().answer = (False, why, code)
            _out, c = self.check()
            self.assertEqual((c["helper"]["ok"], c["helper"]["detail"]), (False, words), why)

    def test_the_wired_words(self):
        self.ready_probe()
        no_cable = IFCONFIG_BOTH.split("en7:")[0]
        _out, c = self.check(route_out=ROUTE_EN0, ifconfig_out=no_cable,
                             ssh=(0, json.dumps(dict(self.status, ipv4=[])) + "\n", ""))
        self.assertEqual((c["wired"]["ok"], c["wired"]["detail"]),
                         (False, "the Mac reaches it over Wi-Fi · plug both into Ethernet"))
        helper.reset_state()
        _out, c = self.check(route_out="", ifconfig_out="",
                             ssh=(0, json.dumps(dict(self.status, ipv4=[])) + "\n", ""))
        self.assertEqual((c["wired"]["ok"], c["wired"]["detail"]),
                         (False, "no route to helper.local (192.0.2.20)"))

    def test_cached_until_fresh_ttl_or_a_helper_job(self):
        import setup_jobs
        self.ready_probe()
        saved = dict(setup_jobs._JOBS)
        self.addCleanup(lambda: (setup_jobs._JOBS.clear(), setup_jobs._JOBS.update(saved)))
        setup_jobs._JOBS.pop("helper_x265", None)
        run, calls = mac_runner(ROUTE_EN7, ifconfig_out=IFCONFIG_BOTH,
                                ssh=(0, json.dumps(self.status) + "\n", ""))

        def n():
            return sum(1 for c in calls if c[0] == helper.SSH)
        first = helper.setup_status(run=run, local_x265=lambda: X265_TOKEN)
        self.assertEqual(helper.setup_status(run=run, local_x265=lambda: X265_TOKEN), first)
        self.assertEqual(n(), 1)                                  # reused
        helper.setup_status(True, run=run, local_x265=lambda: X265_TOKEN)
        self.assertEqual(n(), 2)                                  # ?fresh=1
        hid = ("helper.local", "user", self.key)
        helper._AVAIL[hid] = {"res": (False, "x265 builds differ", "mismatch"), "t": time.monotonic()}
        setup_jobs._JOBS["helper_x265"] = {"what": "helper_x265", "state": "ok", "rc": 0,
                                           "started": 1.0, "finished": 2.0, "tail": []}
        helper.setup_status(run=run, local_x265=lambda: X265_TOKEN)
        self.assertEqual(n(), 3)                                  # a job finished since: again
        helper.setup_status(run=run, local_x265=lambda: X265_TOKEN)
        self.assertEqual(n(), 3)
        helper.invalidate_setup()                                 # the server, on a job's start
        helper.setup_status(run=run, local_x265=lambda: X265_TOKEN)
        self.assertEqual(n(), 4)
        with mock.patch.object(helper, "SETUP_TTL", 0):
            helper.setup_status(run=run, local_x265=lambda: X265_TOKEN)
        self.assertEqual(n(), 5)                                  # stale after SETUP_TTL

    def test_invalidate_drops_cached_verdicts_but_not_a_cooldown(self):
        hid = ("helper.local", "user", self.key)
        helper._AVAIL[hid] = {"res": (True, "ready", "ready"), "t": time.monotonic(), "cool": 9e9}
        helper._SETUP["res"] = {"x": 1}
        helper.invalidate_setup()
        self.assertIsNone(helper._AVAIL[hid]["res"])
        self.assertEqual(helper._AVAIL[hid]["cool"], 9e9)
        self.assertIsNone(helper._SETUP["res"])

    def test_never_raises(self):
        self.patches[0].stop()
        try:
            with mock.patch.object(settings, "get_settings", side_effect=OSError("unreadable")):
                out = helper.setup_status(True)
        finally:
            self.patches[0].start()
        self.assertFalse(out["configured"])
        self.assertEqual(out["checked_at"], 0)
        self.assertEqual([c["id"] for c in out["checks"]], ["login", "wired", "worker", "x265",
                                                           "sleep", "helper"])
        self.assertEqual([c["ok"] for c in out["checks"]], [None] * 6)
        self.assertIn("unreadable", out["checks"][0]["detail"])

    def test_the_worker_sha_is_this_apps_own_file(self):
        with open(os.path.join(helper.ENGINE_DIR, "helper_worker", "vworker.py"), "rb") as f:
            import hashlib
            self.assertEqual(helper.worker_sha256(), hashlib.sha256(f.read()).hexdigest())
        self.assertEqual(helper.worker_sha256(os.path.join(self.td, "missing")), "")

    def test_the_authorize_command_quotes_only_when_it_must(self):
        a = helper.authorize_command
        self.assertEqual(a("helper.local", "user", "~/.ssh/id_ed25519_visionary_helper"),
                         "ssh-copy-id -i ~/.ssh/id_ed25519_visionary_helper.pub user@helper.local")
        self.assertEqual(a("192.0.2.20", "u", "/keys/my key"),
                         "ssh-copy-id -i '/keys/my key.pub' u@192.0.2.20")


# ---- C4: Setup's helper jobs -------------------------------------------------------------------

FAKE_SSH = r'''
import hashlib, json, sys
data = sys.stdin.buffer.read()
print(json.dumps({"argv": sys.argv[1:], "stdin_sha": hashlib.sha256(data).hexdigest()}))
'''


class SetupJobArgv(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.key = os.path.join(self.td, "dot-ssh", "id_test")     # its folder does not exist yet
        self.fields = {"helper_enabled": False, "helper_host": "helper.local", "helper_user": "user",
                       "helper_key": self.key}
        p = mock.patch.object(settings, "get_settings", side_effect=lambda: dict(self.fields))
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def make_key(self):
        os.makedirs(os.path.dirname(self.key), exist_ok=True)
        with open(self.key, "w") as f:
            f.write("k\n")

    def test_helper_key_is_ssh_keygen_and_makes_the_folder_private(self):
        argv, why = helper.setup_job_argv("helper_key")
        self.assertEqual(why, "")
        self.assertEqual(argv, ["/usr/bin/ssh-keygen", "-t", "ed25519", "-N", "", "-C",
                                "visionary-helper", "-f", self.key])
        self.assertEqual(os.stat(os.path.dirname(self.key)).st_mode & 0o777, 0o700)
        if os.path.exists(helper.SSH_KEYGEN):                 # and it really makes the key
            import subprocess
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(self.key + ".pub") as f:
                pub = f.read()
            self.assertTrue(pub.startswith("ssh-ed25519 "))
            self.assertIn("visionary-helper", pub)

    def test_an_existing_key_is_never_overwritten(self):
        self.make_key()
        argv, why = helper.setup_job_argv("helper_key")
        self.assertIsNone(argv)
        self.assertEqual(why, f"{self.key} already exists · Visionary never replaces a key")
        os.remove(self.key)
        with open(self.key + ".pub", "w") as f:                # a lone .pub counts too
            f.write("ssh-ed25519 x\n")
        self.assertIsNone(helper.setup_job_argv("helper_key")[0])

    def test_a_key_needs_no_host_but_a_usable_path(self):
        self.fields.update(helper_host="", helper_user="")
        self.assertIsNotNone(helper.setup_job_argv("helper_key")[0])
        for bad in ("-i", "", "a\nb", "id_ed25519", "./id", ".ssh/id", "~id", "~user/id"):
            self.fields["helper_key"] = bad
            argv, why = helper.setup_job_argv("helper_key")
            self.assertIsNone(argv, bad)
            self.assertIn("not usable", why)

    def test_helper_worker_is_install_sh_with_the_saved_values(self):
        self.make_key()
        argv, why = helper.setup_job_argv("helper_worker")
        self.assertEqual(why, "")
        self.assertEqual(argv, ["/bin/bash", os.path.join(helper.ENGINE_DIR, "helper_worker", "install.sh"),
                                "--host", "helper.local", "--user", "user", "--key", self.key])

    def test_the_key_path_is_expanded_for_the_scripts(self):
        self.make_key()
        with mock.patch.dict(os.environ, {"HOME": self.td}):
            self.fields["helper_key"] = "~/dot-ssh/id_test"
            argv, _why = helper.setup_job_argv("helper_worker")
        self.assertEqual(argv[-1], self.key)

    def test_the_remote_jobs_refuse_in_plain_words(self):
        cases = [({"helper_host": ""}, "isn't set up yet"), ({"helper_user": ""}, "isn't set up yet"),
                 ({"helper_host": "a;b"}, "settings: bad host · fix it first"),
                 ({"helper_user": "-oProxyCommand=x"}, "settings: bad user · fix it first"),
                 ({}, "no SSH key yet · Create key makes one first")]
        for what in ("helper_worker", "helper_x265"):
            for fields, want in cases:
                f = {"helper_host": "helper.local", "helper_user": "user", "helper_key": self.key}
                f.update(fields)
                self.fields.update(f)
                argv, why = helper.setup_job_argv(what, local_x265=lambda: X265_TOKEN)
                self.assertIsNone(argv, (what, fields))
                self.assertIn(want, why, (what, fields))
        self.assertIn("no such helper job", helper.setup_job_argv("helper_rm")[1])

    def test_helper_x265_builds_this_macs_version_on_the_helper(self):
        self.make_key()
        argv, why = helper.setup_job_argv("helper_x265", local_x265=lambda: "4.1+1-1d117be")
        self.assertEqual(why, "")
        script = os.path.join(helper.ENGINE_DIR, "helper_worker", "build-x265.sh")
        self.assertEqual(argv, [
            "/bin/bash", "-c",
            'exec /usr/bin/ssh -i "$1" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=8 '
            '-o ServerAliveInterval=15 -o ControlMaster=no -o ControlPath=none -o ProxyJump=none '
            '-o RequestTTY=no -- "$2@$3" "bash -s -- --version $5" < "$4"',
            "_", self.key, "user", "helper.local", script, "4.1+1-1d117be"])
        for tag in ("4.3", "4.1+1-1d117be", "3.5+20-f0c1022b6"):
            self.assertTrue(helper.X265_TOKEN_RE.fullmatch(tag), tag)

    def test_the_x265_token_is_checked_first(self):
        self.make_key()
        for token, want in (("", "install the command-line tools first"),
                            ("4.1; rm -rf ~", "is not one the build can make"),
                            ("$(id)", "is not one the build can make"),
                            ("-4.1", "is not one the build can make")):
            argv, why = helper.setup_job_argv("helper_x265", local_x265=lambda t=token: t)
            self.assertIsNone(argv, token)
            self.assertIn(want, why, token)

    def test_the_x265_command_runs_the_script_through_ssh_as_written(self):
        # the real bash -c line, with a fake ssh: its words and stdin are what ssh would get
        self.make_key()
        fake = os.path.join(self.td, "fake_ssh.py")
        with open(fake, "w") as f:
            f.write(f"#!{sys.executable}\n" + FAKE_SSH)
        os.chmod(fake, 0o755)
        with mock.patch.object(helper, "SSH", fake):
            argv, _why = helper.setup_job_argv("helper_x265", local_x265=lambda: "4.1+1-1d117be")
        import hashlib
        import subprocess
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        self.assertEqual(got["argv"], ["-i", self.key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                                       "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15",
                                       "-o", "ControlMaster=no", "-o", "ControlPath=none",
                                       "-o", "ProxyJump=none", "-o", "RequestTTY=no", "--",
                                       "user@helper.local", "bash -s -- --version 4.1+1-1d117be"])
        # the same overrides as Setup's login probe: nothing from ~/.ssh/config can force a tty
        login = helper.login_argv("h", "u", "/k")
        for opt in ("ControlMaster=no", "ControlPath=none", "ProxyJump=none", "RequestTTY=no"):
            self.assertIn(opt, login)
            self.assertIn(opt, got["argv"])
        with open(argv[-2], "rb") as f:
            self.assertEqual(got["stdin_sha"], hashlib.sha256(f.read()).hexdigest())

    def test_unreadable_settings_refuse(self):
        with mock.patch.object(settings, "get_settings", side_effect=OSError("unreadable")):
            argv, why = helper.setup_job_argv("helper_key")
        self.assertIsNone(argv)
        self.assertIn("unreadable", why)


class SetupJobTargets(unittest.TestCase):
    def setUp(self):
        import setup_jobs
        self.sj = setup_jobs
        self.saved = dict(setup_jobs._JOBS), setup_jobs._ACTIVE[0]
        setup_jobs._JOBS.clear()
        setup_jobs._ACTIVE[0] = None

    def tearDown(self):
        self.sj._JOBS.clear()
        self.sj._JOBS.update(self.saved[0])
        self.sj._ACTIVE[0] = self.saved[1]

    def _wait(self, what):
        self.assertTrue(_wait(lambda: (self.sj.status()["jobs"].get(what) or {}).get("state")
                              not in (None, "running") and self.sj._ACTIVE[0] is None, 10))
        return self.sj.status()["jobs"][what]

    def test_the_three_are_argv_targets(self):
        for what in helper.HELPER_JOBS:
            self.assertIn(what, self.sj.TARGETS)
            self.assertIsNone(self.sj.TARGETS[what]["cmd"])
            self.assertFalse(self.sj.TARGETS[what].get("needs_brew"))
            self.assertEqual(self.sj.start(what)["error"], "argv-required")

    def test_on_done_runs_after_the_job_whatever_it_returns(self):
        done = threading.Event()
        out = self.sj.start("helper_key", argv=["/bin/sh", "-c", "echo made; exit 3"],
                            on_done=done.set)
        self.assertEqual(out["state"], "running")
        self.assertTrue(done.wait(10))
        j = self._wait("helper_key")
        self.assertEqual((j["state"], j["rc"], j["tail"]), ("failed", 3, ["made"]))

    def test_a_raising_on_done_never_fails_the_job(self):
        def boom():
            raise RuntimeError("no")
        self.sj.start("helper_worker", argv=["/bin/sh", "-c", "echo ok"], on_done=boom)
        j = self._wait("helper_worker")
        self.assertEqual(j["state"], "ok")
        self.assertIsNone(self.sj._ACTIVE[0])

    def test_a_job_never_waits_on_a_prompt(self):
        # stdin is /dev/null: a `read` (ssh-keygen's "Overwrite?", say) gets EOF at once
        import subprocess
        with mock.patch.object(self.sj.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.sj.start("helper_x265", argv=["/bin/sh", "-c", 'read x; echo "got:$x"'])
            j = self._wait("helper_x265")
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(j["tail"], ["got:"])


if __name__ == "__main__":
    unittest.main()


# ---- the remote connection (2026-12-07: Settings > Helper > Remote connection) ------------------

TS_IP = "100.79.196.81"
REMOTE_ROUTE = (True, f"remote via utun4 ({TS_IP})", TS_IP, "utun4", "remote")
NO_CABLE = (False, "the route to helper.test is Wi-Fi (en0)", "192.0.2.77", "en0", "wifi")


class RemotePure(unittest.TestCase):
    def test_the_share_leaves_a_4k_stream_its_room(self):
        f = helper.remote_cap_mbps
        self.assertEqual(f(1000), 500.0)          # half of a gigabit
        self.assertEqual(f(200), 100.0)           # half...
        self.assertEqual(f(100), 40.0)            # ...but never under 60 left free
        self.assertEqual(f(65), 0.0)              # 5 Mbps left to it: not worth sending
        self.assertEqual(f(0), 0.0)
        self.assertEqual(f(None), 0.0)
        self.assertEqual(f("junk"), 0.0)

    def test_tunnels_and_their_names(self):
        self.assertTrue(helper.is_tunnel("utun4"))
        for iface in ("en0", "en12", "bridge0", None, ""):
            self.assertFalse(helper.is_tunnel(iface), iface)
        self.assertEqual(helper.link_name(TS_IP, "utun4"), "Tailscale")
        self.assertEqual(helper.link_name("10.8.0.2", "utun7"), "utun7")

    def test_a_remote_address_counts_only_through_a_tunnel(self):
        def run(cmd, timeout):
            ip = cmd[-1]
            return 0, "   interface: %s\n" % ("utun4" if ip == TS_IP else "en0"), ""
        self.assertEqual(helper.remote_route_ok(["192.0.2.133", TS_IP], run=run), REMOTE_ROUTE)
        ok, why, ip, iface, code = helper.remote_route_ok(["192.0.2.133"], run=run)
        self.assertEqual((ok, code), (False, "unreachable"))
        self.assertIn("192.0.2.133 (en0)", why)
        self.assertEqual(helper.remote_route_ok([], run=run)[4], "unreachable")

    def peers(self, *peers):
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        cli = os.path.join(td, "tailscale")
        open(cli, "w").close()
        out = json.dumps({"Peer": {str(i): p for i, p in enumerate(peers)}})
        return [cli], (lambda cmd, timeout: (0, out, ""))

    def test_the_tailscale_peer_named_like_the_helper(self):
        ally = {"HostName": "ally-bazzite", "DNSName": "ally-bazzite.tail1.ts.net.",
                "TailscaleIPs": [TS_IP, "fd7a::1"], "Online": True}
        nas = {"HostName": "adamsnas", "DNSName": "adamsnas.tail1.ts.net.",
               "TailscaleIPs": ["100.101.1.1"], "Online": True}
        clis, run = self.peers(ally, nas)
        self.assertEqual(helper.tailscale_peer_ips("bazzite.local", run=run, clis=clis), [TS_IP])
        self.assertEqual(helper.tailscale_peer_ips("ally-bazzite", run=run, clis=clis), [TS_IP])
        self.assertEqual(helper.tailscale_peer_ips("baz", run=run, clis=clis), [])     # no word
        self.assertEqual(helper.tailscale_peer_ips("192.0.2.133", run=run, clis=clis), [])
        clis, run = self.peers(dict(ally, Online=False))
        self.assertEqual(helper.tailscale_peer_ips("bazzite.local", run=run, clis=clis), [])
        clis, run = self.peers(ally, dict(ally, HostName="bazzite-2", DNSName="bazzite-2.t."))
        self.assertEqual(helper.tailscale_peer_ips("bazzite.local", run=run, clis=clis), [])
        self.assertEqual(helper.tailscale_peer_ips("bazzite.local", run=run, clis=[]), [])

    def test_the_stream_keeps_to_its_pace(self):
        import io
        t = [0.0]
        slept = []

        def sleep(s):
            slept.append(s)
            t[0] += s
        src, dst = io.BytesIO(b"x" * 400), io.BytesIO()
        dst.close = lambda: None                         # keep it readable after the copy
        sent = helper._paced_copy(src, dst, 100.0, clock=lambda: t[0], sleep=sleep, chunk=100)
        self.assertEqual((sent, dst.getvalue()), (400, b"x" * 400))
        self.assertEqual(slept, [1.0, 1.0, 1.0])         # 100 bytes a second, no burst
        self.assertAlmostEqual(t[0], 3.0)

    def test_a_name_that_does_not_resolve_falls_back_to_the_last_cable_address(self):
        def run(cmd, timeout):
            return 1, "", ""
        r = helper.wired_route_ok("bazzite.local", resolve=lambda h: None, run=run,
                                  fallback=["192.0.2.133"])
        self.assertNotEqual(r[1], "cannot resolve bazzite.local to an IPv4 address")
        r = helper.wired_route_ok("bazzite.local", resolve=lambda h: None, run=run, fallback=[])
        self.assertEqual(r[:2], (False, "cannot resolve bazzite.local to an IPv4 address"))


class RemoteConnection(FakeRemoteCase):
    def remote_helper(self, route=NO_CABLE, probe=lambda: 200.0, remote=lambda: True,
                      argv=None, **kw):
        seen = {"peers": 0, "remote_route": []}

        def peers(host):
            seen["peers"] += 1
            return [TS_IP]

        def remote_route(ips):
            seen["remote_route"].append(list(ips))
            return REMOTE_ROUTE
        h = self.helper(route_ok=lambda host, **k: route, remote=remote, peer_ips=peers,
                        remote_route=remote_route, probe=probe, **kw)
        if argv is not None:
            h._argv = argv
        return h, seen

    def status_args(self):
        return [c.get("args") for c in self.calls() if c["verb"] == "status"]

    def test_off_nothing_remote_is_even_looked_for(self):
        h, seen = self.remote_helper(remote=lambda: False)
        self.assertEqual(h.availability()[2], "wifi")
        self.assertEqual((seen["peers"], seen["remote_route"]), (0, []))
        self.assertEqual(self.calls(), [])

    def test_no_cable_route_helps_over_tailscale(self):
        h, seen = self.remote_helper()
        self.assertEqual(h.available(), (True, "ready over the remote link: up to 100 of 200 Mbps"))
        self.assertEqual((h._route, h._link), ((TS_IP, "utun4"), "remote"))
        self.assertEqual(self.status_args(), [["remote"]])           # `vworker status remote`
        self.assertEqual(h.argv("sink", "5")[-2:], ["5", "remote"])
        self.assertEqual(h.argv("encode", "j", "b64")[-3:], ["encode", "j", "b64"])

    def test_a_cable_route_always_wins(self):
        h, seen = self.remote_helper(route=ROUTE)
        self.assertEqual(h.available(), (True, "ready"))
        self.assertEqual(h._link, "wired")
        self.assertEqual(seen["remote_route"], [])
        self.assertEqual(self.status_args(), [None])

    def test_a_silent_cable_goes_remote_and_the_encode_check_agrees(self):
        # away from home its LAN address still routes over this Mac's cable, but nothing
        # answers there: the remote route instead, and the next route check stays on it
        real = fake_argv(self.fakes["vworker"], self.root)

        def argv(*r):
            return real(*r) if r[0] != "status" or r[-1] == "remote" else ["false"]
        h, seen = self.remote_helper(route=ROUTE, argv=argv)
        self.assertEqual(h.available()[0], True)
        self.assertEqual(h._link, "remote")
        self.assertEqual(h.check_route()[0], True)
        self.assertEqual(h._link, "remote")                          # the cable sits out a while

    def test_a_link_too_slow_to_share_sits_out(self):
        h, _seen = self.remote_helper(probe=lambda: 65.0)
        ok, why, code = h.availability()
        self.assertEqual((ok, code), (False, "slow_link"))
        self.assertIn("60 kept free for a 4K stream", why)
        self.assertEqual(helper.summarize_verdict(False, code),
                         ("paused", "the remote link is too slow to share"))

    def test_the_link_is_measured_once_per_ttl(self):
        n = {"probes": 0}

        def probe():
            n["probes"] += 1
            return 300.0
        t = [1000.0]
        h, _seen = self.remote_helper(probe=probe, clock=lambda: t[0])
        h.available()
        t[0] += helper.AVAIL_TTL + 1                                 # a fresh status, same link
        h.available()
        self.assertEqual(n["probes"], 1)
        t[0] += helper.REMOTE_PROBE_TTL
        h.available()
        self.assertEqual(n["probes"], 2)

    def test_a_real_sink_measures_the_link(self):
        h, _seen = self.remote_helper(probe=None)
        self.assertTrue(h.check_route()[0])
        rate = h._measure_link()
        sinks = [c for c in self.calls() if c["verb"] == "sink"]
        self.assertEqual([c["args"][-1] for c in sinks], ["remote", "remote"])
        self.assertEqual(sinks[0]["got"], helper.PROBE_FIRST_BYTES)
        self.assertGreaterEqual(sinks[1]["got"], helper.PROBE_MIN_BYTES)     # a real burst
        # the fake times every burst at 0.5 s: the bigger one reads faster, and the faster wins
        self.assertAlmostEqual(rate, round(sinks[1]["got"] * 8 / 0.5 / 1e6, 1))

    def test_a_too_slow_reading_is_measured_again_sooner(self):
        readings = iter([65.0, 200.0])
        t = [1000.0]
        h, _seen = self.remote_helper(probe=lambda: next(readings), clock=lambda: t[0])
        self.assertEqual(h.availability()[2], "slow_link")
        t[0] += helper.REMOTE_RETRY_TTL + 1                         # not the full 20 minutes
        self.assertEqual(h.available(), (True, "ready over the remote link: up to 100 of 200 Mbps"))

    def test_addresses_are_kept_across_a_relaunch(self):
        self.set_status(ipv4=["192.0.2.133"], remote_ipv4=[TS_IP])
        h = self.helper()
        self.assertTrue(h.available()[0])
        helper._WIRED_IPS.clear()
        helper._ADDRS.clear()
        helper._ADDRS_READ[0] = False                                # as after a relaunch
        self.assertEqual(helper.stored_addrs(h._id, "ipv4"), ["192.0.2.133"])
        self.assertEqual(helper.stored_addrs(h._id, "remote_ipv4"), [TS_IP])
        got = []

        def route_ok(host, prefer=None, fallback=None):
            got.append(fallback)
            return ROUTE
        h2 = self.helper(route_ok=route_ok)
        h2.check_route()
        self.assertEqual(got, [["192.0.2.133"]])

    def test_over_a_remote_route_cable_addresses_are_only_a_fallback(self):
        # reached over its tunnel, the helper's cable addresses may be a far network's: never
        # trusted as its wired list, only kept for the next check to try when the name fails
        self.set_status(ipv4=["10.0.0.5"], remote_ipv4=[TS_IP])
        h, _seen = self.remote_helper()
        self.assertTrue(h.available()[0])
        self.assertEqual(helper._known_ipv4(h._id), [])
        self.assertEqual(helper.stored_addrs(h._id, "ipv4"), ["10.0.0.5"])
        self.assertEqual(helper.stored_addrs(h._id, "remote_ipv4"), [TS_IP])

    def test_a_tunnel_contact_at_home_finds_the_cable_again(self):
        # mDNS fails: reached over Tailscale, it lists its cable address; once the cable sits out
        # its silence the wired check tries that address, and a wired answer wins again
        self.set_status(ipv4=["192.0.2.133"], remote_ipv4=[TS_IP])
        got = []

        def route_ok(host, prefer=None, fallback=None):
            got.append((prefer, fallback))
            if prefer or fallback:
                ip = (prefer or fallback)[0]
                return True, f"wired via en7 ({ip})", ip, "en7", "wired"
            return False, f"cannot resolve {host} to an IPv4 address", None, None, "unreachable"
        h, _seen = self.remote_helper(route=None)
        h._route_ok = route_ok
        self.assertTrue(h.available()[0])
        self.assertEqual(h._link, "remote")                          # first: the tunnel
        self.assertEqual(h.check_route()[0], True)
        self.assertEqual((h._link, h._route), ("wired", ("192.0.2.133", "en7")))   # then the cable

    def test_an_old_worker_is_told_to_be_installed_again(self):
        old = ["/bin/sh", "-c", "echo 'usage: vworker status | put <job_id> <name> <bytes>' >&2; exit 1"]
        h, _seen = self.remote_helper(argv=lambda *r: old)
        ok, why, code = h.availability()
        self.assertEqual((ok, code), (False, "mismatch"))
        self.assertIn("install it again from Settings > Setup > Helper", why)

    def test_a_remote_encode_says_so_in_its_spec_and_is_paced(self):
        h, _seen = self.remote_helper()
        self.assertTrue(h.available()[0])
        part = os.path.join(self.td, "seg_0001.hevc.remote.part")
        dec = [sys.executable, self.fakes["ffmpeg"], "-frames:v", "12"]
        got, why, kind = h.encode_segment(dec, EncodeSegment.ARGS, None, 12, part)
        self.assertEqual((got, kind), (12, "ok"), why)
        spec = self.calls("encode.log")[-1]["spec"]
        self.assertIs(spec.get("remote"), True)

    def test_a_remote_route_with_no_measured_share_sends_nothing(self):
        h, _seen = self.remote_helper()
        self.assertTrue(h.check_route()[0])
        part = os.path.join(self.td, "seg_0002.hevc.remote.part")
        dec = [sys.executable, self.fakes["ffmpeg"], "-frames:v", "12"]
        got, why, kind = h.encode_segment(dec, EncodeSegment.ARGS, None, 12, part)
        self.assertEqual((got, kind), (None, "refused"))
        self.assertIn("no measured share", why)
        self.assertEqual(self.calls("encode.log"), [])

    def test_a_wired_encode_spec_carries_no_remote(self):
        h = self.helper()
        self.assertTrue(h.available()[0])
        part = os.path.join(self.td, "seg_0003.hevc.remote.part")
        dec = [sys.executable, self.fakes["ffmpeg"], "-frames:v", "12"]
        self.assertEqual(h.encode_segment(dec, EncodeSegment.ARGS, None, 12, part)[2], "ok")
        self.assertNotIn("remote", self.calls("encode.log")[-1]["spec"])


class RemoteStatusLine(StatusSummary):
    def test_the_line_and_tooltip_name_the_remote_link(self):
        self.probe(answer=(True, "ready over the remote link: up to 100 of 200 Mbps", "ready"))
        hid = ("helper.test", "user", "/nonexistent/key")
        with helper._STATE_LOCK:
            helper._LAST_ROUTE[hid] = (TS_IP, "utun4", "remote")
            helper._LINK[hid] = {"t": 0.0, "ip": TS_IP, "capacity": 200.0, "cap": 100.0}
        st = self.settle(lambda s: s["state"] == "ready")
        self.assertEqual(ui_line(st), "Helper ready · over Tailscale · waiting for the next segment")
        self.assertEqual(st["tooltip"], f"helper.test · {TS_IP} over Tailscale · up to 100 of 200 Mbps")


class RemoteSwitchOff(RemoteConnection):
    """Switched off mid-stream, a remote segment stops within REMOTE_OFF_POLL s and goes back to
    the Mac as an abort: nothing counted, no cooldown."""

    def test_switching_remote_off_stops_the_stream_at_once(self):
        state = {"on": True}
        h, _seen = self.remote_helper(remote=lambda: state["on"])
        self.assertTrue(h.available()[0])
        part = os.path.join(self.td, "seg_0004.hevc.remote.part")
        dec = [sys.executable, self.fakes["ffmpeg"], "-frames:v", "400"]
        timer = threading.Timer(0.6, lambda: state.update(on=False))
        with mock.patch.dict(os.environ, {"FAKE_DEC_SLEEP": "0.02"}), \
             mock.patch.object(helper, "REMOTE_OFF_POLL", 0.2):
            t0 = time.monotonic()
            timer.start()
            got, why, kind = h.encode_segment(dec, EncodeSegment.ARGS, None, 400, part)
        timer.cancel()
        self.assertEqual((got, kind), (None, "aborted"))
        self.assertEqual(why, "aborted: the remote connection was switched off")
        self.assertLess(time.monotonic() - t0, 5.0)                  # not the 8 s the stream needs
        self.assertFalse(os.path.exists(part))
        with helper._STATE_LOCK:
            self.assertLess(helper._AVAIL.get(h._id, {}).get("cool", 0.0), time.monotonic())

    # the RemoteConnection tests themselves run once, in their own class
    for _name in [n for n in dir(RemoteConnection) if n.startswith("test_")]:
        locals()[_name] = None
    del _name
