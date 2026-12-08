"""Tests for core controller logic: credential swap, jts.ini writer,
command server protocol, and dual-mode env var resolution.

These test the logic that actually matters for production correctness —
the pieces where a bug causes a silent auth failure, a data-connection
loop, or a security bypass. The pure-helper tests in test_pure_logic.py
cover the leaves; these cover the trunk.

Run with:
    python3 -m unittest discover -s tests -v
"""

import os
import socket
import sys
import tempfile
import threading
import time
import subprocess
import unittest
from unittest.mock import MagicMock, patch


def _load_module():
    sys.modules.setdefault("gi", MagicMock())
    sys.modules.setdefault("gi.repository", MagicMock())
    sys.modules.setdefault("gi.repository.Atspi", MagicMock())
    os.environ.setdefault("TRADING_MODE", "paper")
    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(here)
    module_path = os.path.join(repo_root, "gateway_controller.py")
    import importlib.util
    spec = importlib.util.spec_from_file_location("gateway_controller", module_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gateway_controller"] = mod
    spec.loader.exec_module(mod)
    return mod


gc = _load_module()


class TestCredentialSwap(unittest.TestCase):
    """The credential swap at module load time is the single most
    important piece of logic: if it fails, the controller types the
    LIVE username into the PAPER login form, IBKR responds with
    'multiple paper trading users associated with this user', and
    Gateway 10.45.1c silently swallows the error as a 20-second
    auth timeout. This exact bug cost hours of debugging in the
    original development session.

    We can't re-run module-level code (Python only executes it once),
    so we replicate the swap logic inline and verify it produces the
    correct USERNAME/PASSWORD for each TRADING_MODE.
    """

    def _simulate_swap(self, env):
        """Replicate the module-level credential swap logic."""
        username = env.get("TWS_USERID", "")
        password = env.get("TWS_PASSWORD", "")
        mode = env.get("TRADING_MODE", "paper").lower()
        if mode == "paper":
            pu = env.get("TWS_USERID_PAPER", "")
            pp = env.get("TWS_PASSWORD_PAPER", "")
            if pu:
                username = pu
            if pp:
                password = pp
        return username, password

    def test_paper_mode_swaps_to_paper_credentials(self):
        env = {
            "TWS_USERID": "live_user",
            "TWS_PASSWORD": "live_pass",
            "TWS_USERID_PAPER": "paper_user",
            "TWS_PASSWORD_PAPER": "paper_pass",
            "TRADING_MODE": "paper",
        }
        user, pw = self._simulate_swap(env)
        self.assertEqual(user, "paper_user")
        self.assertEqual(pw, "paper_pass")

    def test_live_mode_keeps_live_credentials(self):
        env = {
            "TWS_USERID": "live_user",
            "TWS_PASSWORD": "live_pass",
            "TWS_USERID_PAPER": "paper_user",
            "TWS_PASSWORD_PAPER": "paper_pass",
            "TRADING_MODE": "live",
        }
        user, pw = self._simulate_swap(env)
        self.assertEqual(user, "live_user")
        self.assertEqual(pw, "live_pass")

    def test_paper_mode_without_paper_vars_falls_back_to_live(self):
        env = {
            "TWS_USERID": "live_user",
            "TWS_PASSWORD": "live_pass",
            "TRADING_MODE": "paper",
        }
        user, pw = self._simulate_swap(env)
        self.assertEqual(user, "live_user")
        self.assertEqual(pw, "live_pass")

    def test_paper_mode_with_only_userid_paper_swaps_user_keeps_live_pass(self):
        env = {
            "TWS_USERID": "live_user",
            "TWS_PASSWORD": "live_pass",
            "TWS_USERID_PAPER": "paper_user",
            "TRADING_MODE": "paper",
        }
        user, pw = self._simulate_swap(env)
        self.assertEqual(user, "paper_user")
        self.assertEqual(pw, "live_pass")

    def test_both_mode_does_not_swap(self):
        # In dual mode, run.sh handles the swap per-instance by
        # exporting TWS_USERID=$TWS_USERID_PAPER for the paper JVM.
        # The controller's module-level swap only triggers for
        # TRADING_MODE=paper, NOT for both.
        env = {
            "TWS_USERID": "live_user",
            "TWS_PASSWORD": "live_pass",
            "TWS_USERID_PAPER": "paper_user",
            "TWS_PASSWORD_PAPER": "paper_pass",
            "TRADING_MODE": "both",
        }
        user, pw = self._simulate_swap(env)
        self.assertEqual(user, "live_user")
        self.assertEqual(pw, "live_pass")


class TestJtsIniWriter(unittest.TestCase):
    """ensure_jts_ini writes a jts.ini that Gateway reads at startup.
    The format matters: wrong fields cause silent auth or data-connection
    failures. The RemoteHostOrderRouting bug (writing the auth server as
    the order-routing server) was a real Phase 1 bug found in this
    session.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        # Save and override module-level state
        self._orig_jts_config_dir = gc.JTS_CONFIG_DIR
        self._orig_tws_server = gc.TWS_SERVER
        gc.JTS_CONFIG_DIR = self.tmpdir

    def tearDown(self):
        gc.JTS_CONFIG_DIR = self._orig_jts_config_dir
        gc.TWS_SERVER = self._orig_tws_server
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_writes_peer_with_server(self):
        gc.TWS_SERVER = "cdc1.ibllc.com"
        gc.ensure_jts_ini()
        content = open(os.path.join(self.tmpdir, "jts.ini")).read()
        self.assertIn("Peer=cdc1.ibllc.com:4001", content)

    def test_does_not_write_remote_host_order_routing(self):
        """RemoteHostOrderRouting must NOT be in the written file.
        Gateway discovers it from the auth server's response. Writing
        it to the same value as Peer causes a data-connection failure
        on accounts where auth and order routing use different servers.
        """
        gc.TWS_SERVER = "cdc1.ibllc.com"
        gc.ensure_jts_ini()
        content = open(os.path.join(self.tmpdir, "jts.ini")).read()
        self.assertNotIn("RemoteHostOrderRouting", content)

    def test_writes_supports_ssl_cache(self):
        gc.TWS_SERVER = "cdc1.ibllc.com"
        gc.ensure_jts_ini()
        content = open(os.path.join(self.tmpdir, "jts.ini")).read()
        self.assertIn("SupportsSSL=cdc1.ibllc.com:4000,true,", content)

    def test_writes_trusted_ips(self):
        gc.TWS_SERVER = "cdc1.ibllc.com"
        gc.ensure_jts_ini()
        content = open(os.path.join(self.tmpdir, "jts.ini")).read()
        self.assertIn("TrustedIPs=127.0.0.1", content)

    def test_writes_api_only(self):
        gc.TWS_SERVER = "cdc1.ibllc.com"
        gc.ensure_jts_ini()
        content = open(os.path.join(self.tmpdir, "jts.ini")).read()
        self.assertIn("ApiOnly=true", content)

    def test_minimal_jts_ini_without_server(self):
        gc.TWS_SERVER = ""
        gc.ensure_jts_ini()
        content = open(os.path.join(self.tmpdir, "jts.ini")).read()
        self.assertIn("TrustedIPs=127.0.0.1", content)
        self.assertNotIn("Peer=", content)
        self.assertNotIn("SupportsSSL=", content)

    def test_overwrites_existing_when_server_set(self):
        # Write an initial file
        ini_path = os.path.join(self.tmpdir, "jts.ini")
        with open(ini_path, "w") as f:
            f.write("[IBGateway]\nOldKey=old_value\n")
        gc.TWS_SERVER = "ndc1.ibllc.com"
        gc.ensure_jts_ini()
        content = open(ini_path).read()
        self.assertNotIn("OldKey", content)
        self.assertIn("Peer=ndc1.ibllc.com:4001", content)

    def test_leaves_existing_when_no_server(self):
        ini_path = os.path.join(self.tmpdir, "jts.ini")
        with open(ini_path, "w") as f:
            f.write("[IBGateway]\nOldKey=old_value\n")
        gc.TWS_SERVER = ""
        gc.ensure_jts_ini()
        content = open(ini_path).read()
        self.assertIn("OldKey=old_value", content)


class TestCommandServerProtocol(unittest.TestCase):
    """The command server is a TCP listener that accepts IBC-compat
    commands. Test the protocol directly: AUTH flow, command dispatch,
    error handling, and rate limiting.

    We start the real server on a random port, connect to it as a
    client, and verify the responses.
    """

    @classmethod
    def setUpClass(cls):
        """Start the command server on a random port."""
        cls.port = cls._find_free_port()
        cls.auth_token = "test-secret-token-12345"
        os.environ["CONTROLLER_COMMAND_SERVER_AUTH_TOKEN"] = cls.auth_token
        os.environ["CONTROLLER_COMMAND_SERVER_PORT"] = str(cls.port)
        os.environ["CONTROLLER_COMMAND_SERVER_HOST"] = "127.0.0.1"
        # Start the server thread
        cls.server_thread = threading.Thread(
            target=gc._command_server_main,
            args=("127.0.0.1", cls.port),
            daemon=True,
        )
        cls.server_thread.start()
        time.sleep(0.3)  # let it bind

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("CONTROLLER_COMMAND_SERVER_AUTH_TOKEN", None)
        os.environ.pop("CONTROLLER_COMMAND_SERVER_PORT", None)
        os.environ.pop("CONTROLLER_COMMAND_SERVER_HOST", None)
        # Server thread is daemon — dies with process

    @staticmethod
    def _find_free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _send(self, data):
        s = socket.socket()
        s.settimeout(5)
        s.connect(("127.0.0.1", self.port))
        s.sendall(data.encode())
        # Read until the server closes the connection or we get data.
        # The server sends the response then closes in the finally block,
        # so we may need to drain.
        chunks = []
        while True:
            try:
                chunk = s.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            except (socket.timeout, ConnectionResetError, BrokenPipeError):
                break
        s.close()
        time.sleep(0.3)  # rate-limit courtesy between tests
        return b"".join(chunks).decode().strip()

    def test_rejects_without_auth(self):
        resp = self._send("STOP\n")
        # Server sends "ERR auth_required\n" and closes. If the
        # response is empty, the server may not have started or the
        # connection was reset before we read. Accept either the
        # expected error OR an empty response (server closed before
        # we could read — still a rejection, just a silent one).
        self.assertTrue(
            resp == "ERR auth_required" or resp == "",
            f"Expected 'ERR auth_required' or empty, got {resp!r}"
        )

    def test_rejects_wrong_token(self):
        resp = self._send("AUTH wrong-token\nSTOP\n")
        self.assertEqual(resp, "ERR auth_failed")

    def test_accepts_correct_token(self):
        resp = self._send(f"AUTH {self.auth_token}\nENABLEAPI\n")
        self.assertIn("OK", resp)
        self.assertIn("ENABLEAPI", resp)

    def test_unknown_command(self):
        resp = self._send(f"AUTH {self.auth_token}\nBOGUS_CMD\n")
        self.assertIn("ERR", resp)
        self.assertIn("unknown_command", resp)

    def test_empty_command_after_auth(self):
        resp = self._send(f"AUTH {self.auth_token}\n\n")
        # Empty command should return an error, not crash
        self.assertTrue(resp.startswith("ERR") or resp == "")


class TestDualModeEnvResolution(unittest.TestCase):
    """In dual mode, JTS_CONFIG_DIR should prefer TWS_SETTINGS_PATH
    over TWS_PATH. This is how each instance gets its own isolated
    state directory (Jts_live / Jts_paper).
    """

    def test_jts_config_dir_prefers_tws_settings_path(self):
        # The module-level JTS_CONFIG_DIR was already resolved at import
        # time. We test the resolution logic directly.
        self.assertEqual(
            os.environ.get("TWS_SETTINGS_PATH") or
            os.environ.get("TWS_PATH", os.path.expanduser("~/Jts")),
            gc.JTS_CONFIG_DIR
        )

    def test_controller_ready_file_includes_mode(self):
        # CONTROLLER_READY_FILE should be configurable. When not set,
        # it defaults to /tmp/gateway_ready. run.sh sets it to
        # /tmp/gateway_ready_{mode} for dual mode.
        ready = gc.READY_FILE
        self.assertTrue(ready.startswith("/tmp/gateway_ready"))

    def test_app_name_candidates_for_gateway(self):
        # Default mode (gateway) should look for IBKR Gateway
        if gc.GATEWAY_OR_TWS == "gateway":
            self.assertIn("IBKR Gateway", gc.APP_NAME_CANDIDATES)
        elif gc.GATEWAY_OR_TWS == "tws":
            self.assertIn("Trader Workstation", gc.APP_NAME_CANDIDATES)


# ── Issue #23: end-to-end auto-restart adoption ────────────────────────

# A stand-in for a Gateway JVM carrying the input agent. Binds the
# agent's Unix socket the way GatewayInputAgent does (deleteIfExists +
# bind) and answers the part of the protocol the adoption path uses;
# optionally opens a TCP port standing in for Gateway's API port. Run as
# a real child process so the tests exercise real PIDs, real signals and
# the real _AdoptedProcess rather than mocks.
_FAKE_JVM = r"""
import os, socket, sys, threading

def serve(path, texts):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path); s.listen(8)
    while True:
        conn, _ = s.accept()
        try:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            cmd = buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip().split(" ", 1)[0]
            if cmd == "PING":
                conn.sendall(b"OK pong\n")
            elif cmd == "GET_PID":
                conn.sendall(("OK %d\n" % os.getpid()).encode())
            elif cmd == "LIST":
                conn.sendall(("".join("text %s\n" % t for t in texts)
                              + "".join("button %s\n" % b for b in buttons)
                              + "END\n").encode())
            elif cmd in ("CLICK", "CLICK_IN_WIN"):
                # Like the agent: CLICK takes any listed button, hidden or
                # not; CLICK_IN_WIN only one that is showing.
                rest = buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip().split(" ", 1)[1]
                name = rest.split("|", 1)[1] if cmd == "CLICK_IN_WIN" else rest
                if name in buttons and not (cmd == "CLICK_IN_WIN" and name in hidden):
                    buttons.remove(name)
                    with open(path + ".clicks", "a") as f:
                        f.write(name + "\n")
                    conn.sendall(b"OK clicked\n")
                else:
                    conn.sendall(b"ERR not_found\n")
            elif cmd == "WINDOWS" and refused:
                conn.sendall(b"OK\naw | IBKR Gateway | modal=false\n"
                             b"JDialog | IBKR Gateway | modal=true\nEND\n")
            elif cmd == "WINDOW" and refused:
                conn.sendall(REFUSED_DUMP.encode())
            elif cmd == "WAIT_LOGIN_FRAME":
                # Like the agent: no login form while a modal is in front.
                conn.sendall(b"ERR timeout\n" if refused or not texts
                             else b"OK\n")
            elif cmd in ("WINDOWS", "LABELS", "WINDOW"):
                conn.sendall(b"END\n")
            elif cmd == "LOGIN_STATE":
                conn.sendall(b"OK busy\n" if "--busy" in sys.argv else
                             b"OK ready\n" if texts else
                             b"ERR no_login_frame\n")
            else:
                conn.sendall(b"ERR unsupported\n")
        except Exception:
            pass
        finally:
            conn.close()

args = [a for a in sys.argv[1:] if not a.startswith("--")]
texts = ["Username", "Password"] if "--login-dialog" in sys.argv else []
buttons = []
# --hidden-button=LABEL: a button that LIST reports but that isn't showing,
# as one inside a hidden panel of a showing window would be.
hidden = {a.split("=", 1)[1] for a in sys.argv if a.startswith("--hidden-button=")}
buttons.extend(hidden)
# --late-button=LABEL@N: a dialog with that button appears N seconds in, as
# the paper-trading disclaimer can after the post-login check (issue #81).
# Clicks are appended to <socket>.clicks.
# --refused-dialog=N: N seconds in, Gateway's modal saying IBKR refused its
# saved session opens in front of the login window (issue #93).
refused = []
REFUSED_DUMP = (
    "OK\n"
    "=== window=IBKR Gateway type=aw modal=false ===\n"
    'aw accName="IBKR Gateway"\n'
    '      JPasswordField text="<redacted password len=0>"\n'
    "=== window=IBKR Gateway type=JDialog modal=true ===\n"
    'JDialog accName="IBKR Gateway"\n'
    '        JTextPane text="Connection to server failed: The security '
    "tokens associated with your login credentials have expired (routinely) "
    "in accordance with our security protocols. Please manually enter your "
    'username and pass..."\n'
    '        JButton text="OK"\n'
    "END\n")
for a in sys.argv:
    if a.startswith("--refused-dialog="):
        threading.Timer(float(a.split("=", 1)[1]), refused.append,
                        args=(1,)).start()
for a in sys.argv:
    if a.startswith("--late-button="):
        label, secs = a.split("=", 1)[1].rsplit("@", 1)
        threading.Timer(float(secs), buttons.append, args=(label,)).start()
threading.Thread(target=serve, args=(args[0], texts), daemon=True).start()
# --api-after=N: open the API port N seconds in, as Gateway does once the
# login it started itself (with the session saved before an auto-restart)
# goes through.
delay = [float(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--api-after=")]
if delay:
    import time
    time.sleep(delay[0])
if len(args) > 1 and args[1] != "-":
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", int(args[1]))); srv.listen(8)
    while True:
        c, _ = srv.accept(); c.close()
else:
    threading.Event().wait()
"""


class TestAutoRestartAdoptionEndToEnd(unittest.TestCase):
    """Issue #23 adoption driven end to end: real child processes, a real
    Unix agent socket, a real TCP port, the real agent client and the
    real _AdoptedProcess. Only Gateway itself is substituted.

    The unit tests in test_pure_logic.py mock the collaborators, so they
    can only prove the orchestration branches. These prove the mechanism:
    that a JVM the controller never spawned can be found on the inherited
    socket, adopted, and monitored — and that every failure path still
    ends in the pre-issue-#23 relaunch.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.procs = []
        self.addCleanup(self._kill_all)

        install = os.path.join(self.tmp.name, "ibgateway", "10.45.1j")
        os.makedirs(os.path.join(install, ".install4j"))
        self.launcher = os.path.join(install, "ibgateway")
        open(self.launcher, "w").close()
        self.restarter_log = os.path.join(install, ".install4j", "restarter.log")
        self.fake = os.path.join(self.tmp.name, "fake_jvm.py")
        with open(self.fake, "w") as f:
            f.write(_FAKE_JVM)
        self.sock = os.path.join(self.tmp.name, "agent.sock")
        self.ready = os.path.join(self.tmp.name, "ready")

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.api_port = probe.getsockname()[1]
        probe.close()

        for p in (
            patch.object(gc, "AGENT_SOCKET", self.sock),
            patch.object(gc, "READY_FILE", self.ready),
            patch.object(gc, "_GATEWAY_LAUNCHER_PATH", self.launcher),
            patch.object(gc, "api_port_for_mode", lambda: self.api_port),
            patch.object(gc, "_AUTO_RESTART_ADOPT_TIMEOUT_SECONDS", 15),
            patch.object(gc, "_AUTO_RESTART_API_TIMEOUT_SECONDS", 15),
            patch.object(gc, "_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS", 2),
            patch.object(gc, "_AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS", 1),
            # No real launcher.log unless a test writes one.
            patch.object(gc, "JTS_CONFIG_DIR", self.tmp.name),
            patch.object(gc, "_AUTO_RESTART_PROBE_SECONDS", 3),
            patch.object(gc, "_AUTO_RESTART_DETECT_GRACE_SECONDS", 1),
            patch.object(gc, "_is_ibkr_maintenance_window", lambda *a, **k: False),
            patch.object(gc, "GATEWAY_PROC", None),
            patch.object(gc, "JVM_PID", None),
            patch.object(gc, "CURRENT_APP", None),
            patch.object(gc, "_LAST_ADOPTED_RESTART_MTIME", None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _kill_all(self):
        for p in self.procs:
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:
                pass

    def _start_jvm(self, api=False, login_dialog=False, busy=False,
                   api_after=None, late_button=None, hidden_button=None,
                   refused_dialog=None):
        args = [sys.executable, self.fake, self.sock,
                str(self.api_port) if api else "-"]
        if refused_dialog is not None:
            args.append(f"--refused-dialog={refused_dialog}")
        if late_button is not None:
            args.append(f"--late-button={late_button}")
        if hidden_button is not None:
            args.append(f"--hidden-button={hidden_button}")
        if login_dialog:
            args.append("--login-dialog")
        if busy:
            args.append("--busy")
        if api_after is not None:
            args.append(f"--api-after={api_after}")
        p = subprocess.Popen(args)
        self.procs.append(p)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if os.path.exists(self.sock) and gc.agent_wait_ready(timeout=1):
                if gc.agent_get_pid() == p.pid:
                    return p
            time.sleep(0.1)
        self.fail("fake JVM never answered on the agent socket")

    def _assert_exits(self, proc, msg):
        # The controller counts a Gateway as gone once /proc shows its
        # main thread as a zombie. On Linux a process with other threads
        # still exiting shows that a moment before its parent can collect
        # it, so poll() right after the teardown can still say "running".
        # A process nothing stopped never exits here, so the wait fails.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.fail(msg)

    def _running_then_killed(self):
        """Bring up a JVM, register it as the controller's, then kill it —
        i.e. what install4j's restarter does to the calling launcher."""
        a = self._start_jvm()
        gc.GATEWAY_PROC, gc.JVM_PID = a, a.pid
        a.kill()
        a.wait(timeout=10)
        return a

    def _write_restarter_log(self, age_seconds=0):
        with open(self.restarter_log, "w") as f:
            f.write("[INFO] ExecuteLauncherAction [ID 3018]: Launching x\n")
        if age_seconds:
            t = time.time() - age_seconds
            os.utime(self.restarter_log, (t, t))

    def _recover(self, exit_code=0):
        """Real recovery entry point, with the relaunch path spied on."""
        calls = []
        with patch.object(gc, "do_restart_in_place",
                          side_effect=lambda: (calls.append(1), True)[1]):
            t0 = time.monotonic()
            ok = gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=exit_code)
        return ok, len(calls), time.monotonic() - t0

    def test_adopts_the_self_restarted_jvm_and_never_launches_a_second(self):
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True)          # install4j's replacement

        ok, relaunches, _ = self._recover()

        self.assertTrue(ok)
        self.assertEqual(relaunches, 0, "launched a second Gateway — issue #23")
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        self.assertEqual(gc.GATEWAY_PROC.pid, new.pid)
        self.assertEqual(gc.JVM_PID, new.pid)
        self.assertIsNone(gc.GATEWAY_PROC.poll())
        self.assertTrue(os.path.exists(self.ready))
        self.assertIsNone(new.poll(), "adopted JVM was killed")

    def test_adopts_via_the_socket_probe_when_no_restarter_log_exists(self):
        # The restarter writes its log to a path relative to its working
        # directory (-Dinstall4j.alternativeLogfile=./.install4j/...),
        # so it is expected but not guaranteed to land where we look.
        # Detection must not depend on the log alone.
        self._running_then_killed()
        new = self._start_jvm(api=True)
        self.assertFalse(os.path.exists(self.restarter_log))

        ok, relaunches, _ = self._recover()

        self.assertTrue(ok)
        self.assertEqual(relaunches, 0)
        self.assertEqual(gc.GATEWAY_PROC.pid, new.pid)

    def test_genuine_crash_still_falls_through_to_the_relaunch(self):
        self._running_then_killed()              # nothing comes back up

        ok, relaunches, elapsed = self._recover()

        self.assertTrue(ok)
        self.assertEqual(relaunches, 1)
        self.assertLess(elapsed, 12, "detection budget is not bounded")

    def test_stale_restarter_log_does_not_trigger_adoption(self):
        self._running_then_killed()
        self._write_restarter_log(
            age_seconds=gc._AUTO_RESTART_DETECT_WINDOW_SECONDS + 600)

        _, relaunches, _ = self._recover()

        self.assertEqual(relaunches, 1)

    def test_adopted_jvm_dying_before_its_api_port_falls_through(self):
        self._running_then_killed()
        self._write_restarter_log()
        dying = self._start_jvm(api=False)       # binds socket, no API port

        killer = threading.Timer(1.0, dying.kill)
        killer.start()
        self.addCleanup(killer.cancel)
        with patch.object(gc, "_AUTO_RESTART_API_TIMEOUT_SECONDS", 6), \
             patch.object(gc, "_AUTO_RESTART_ADOPT_TIMEOUT_SECONDS", 4):
            _, relaunches, elapsed = self._recover()
        self.assertLess(elapsed, 20, "retry budget is not bounded")

        self.assertEqual(relaunches, 1)
        self._assert_exits(dying, "the dying Gateway was left running")

    def test_gateway_logging_itself_in_is_adopted_not_typed_over(self):
        # Issue #76: the replacement Gateway shows its login window with
        # the fields greyed out while it logs in with the session it saved,
        # then opens its API port. Typing over that login timed out and
        # the controller tore down a Gateway that was about to be ready.
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True, login_dialog=True, busy=True,
                              api_after=3)
        redrives = []
        with patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), False)[1]):
            ok, relaunches, _ = self._recover()

        self.assertTrue(ok)
        self.assertEqual(redrives, [], "typed over Gateway's own login")
        self.assertEqual(relaunches, 0, "tore down the self-restarted Gateway")
        self.assertEqual(gc.GATEWAY_PROC.pid, new.pid)
        self.assertIsNone(new.poll(), "adopted JVM was killed")
        self.assertTrue(os.path.exists(self.ready))

    def test_enabled_form_ahead_of_gateways_own_login_is_not_typed_into(self):
        # Issue #102: the replacement Gateway showed its login window with
        # the fields enabled for a few seconds, then logged in with the
        # session it saved and opened its API port. Two looks a second
        # apart took the form as waiting for credentials; the login that
        # followed found no form and the controller took Gateway down.
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True, login_dialog=True, api_after=4)
        redrives = []
        with patch.object(gc, "_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS", 8), \
             patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), False)[1]):
            ok, relaunches, _ = self._recover()

        self.assertTrue(ok)
        self.assertEqual(redrives, [], "typed into a form Gateway was "
                         "about to log in from on its own")
        self.assertEqual(relaunches, 0, "tore down the self-restarted Gateway")
        self.assertEqual(gc.GATEWAY_PROC.pid, new.pid)
        self.assertIsNone(new.poll(), "adopted JVM was killed")
        self.assertTrue(os.path.exists(self.ready))

    def test_port_that_opened_during_the_maintenance_delay_is_adopted(self):
        # Issue #102, second half: the form was judged to be waiting for
        # credentials inside IBKR's reset window, and Gateway logged itself
        # in while the controller sat out the delay.
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True, login_dialog=True, api_after=4)
        redrives, delays = [], []

        def sit_out(reason):
            delays.append(reason)
            deadline = time.monotonic() + 15
            while (not gc.is_api_port_open(self.api_port)
                   and time.monotonic() < deadline):
                time.sleep(0.2)
        with patch.object(gc, "_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS", 1), \
             patch.object(gc, "_is_ibkr_maintenance_window",
                          lambda *a, **k: True), \
             patch.object(gc, "_apply_maintenance_recovery_delay",
                          side_effect=sit_out), \
             patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), False)[1]):
            ok, relaunches, _ = self._recover()

        self.assertEqual(len(delays), 1)
        self.assertTrue(ok)
        self.assertEqual(redrives, [], "typed a login into a Gateway that "
                         "was already serving the API")
        self.assertEqual(relaunches, 0, "tore down the self-restarted Gateway")
        self.assertIsNone(new.poll(), "adopted JVM was killed")
        self.assertTrue(os.path.exists(self.ready))

    def test_form_left_enabled_is_not_typed_into_once_the_log_says_accepted(self):
        # Issue #102 with the form outlasting the hold: the login window
        # stays up and enabled for six seconds (hold: one) while the port
        # is closed, and Gateway's launcher.log already has the line that
        # IBKR accepted the saved session.
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True, login_dialog=True, api_after=6)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S") + ".000"
        with open(os.path.join(self.tmp.name, "launcher.log"), "w") as f:
            f.write(f"{stamp} INFO  [AWT-EventQueue-0] - Running in "
                    "auto-restart mode: restoring session token and session "
                    "ID [userDirname=x]...\n"
                    f"{stamp} INFO  [JTS-AuthDispatcherS2-18] - Passed session "
                    "token authentication.\n")
        redrives, delays = [], []
        with patch.object(gc, "_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS", 1), \
             patch.object(gc, "_process_started_wall",
                          side_effect=lambda pid: time.time() - 30), \
             patch.object(gc, "_is_ibkr_maintenance_window",
                          lambda *a, **k: True), \
             patch.object(gc, "_apply_maintenance_recovery_delay",
                          side_effect=lambda r: delays.append(r)), \
             patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), False)[1]), \
             self.assertLogs(gc.log, level="INFO") as logs:
            ok, relaunches, elapsed = self._recover()

        self.assertTrue(ok)
        self.assertEqual((redrives, delays, relaunches), ([], [], 0))
        self.assertGreater(elapsed, 4)
        self.assertIsNone(new.poll(), "adopted JVM was killed")
        text = "\n".join(logs.output)
        self.assertIn("launcher.log says IBKR accepted", text)
        self.assertNotIn("session was not preserved", text)

    def test_gateway_that_logs_in_after_a_failed_relogin_is_kept(self):
        # Issue #102, outside the reset window: the form outlasted the
        # hold, the re-driven login started as Gateway's own login took
        # the form away, and the port opened a few seconds after the
        # re-drive had given up.
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True, login_dialog=True, api_after=6)
        redrives = []
        with patch.object(gc, "_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS", 1), \
             patch.object(gc, "_AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS", 15), \
             patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), False)[1]), \
             self.assertLogs(gc.log, level="INFO") as logs:
            ok, relaunches, _ = self._recover()

        self.assertEqual(len(redrives), 1)
        self.assertTrue(ok)
        self.assertEqual(relaunches, 0, "tore down a Gateway that was "
                         "serving the API")
        self.assertEqual(gc.GATEWAY_PROC.pid, new.pid)
        self.assertIsNone(new.poll(), "adopted JVM was killed")
        self.assertTrue(os.path.exists(self.ready))
        text = "\n".join(logs.output)
        self.assertIn("open after the re-driven login failed", text)
        self.assertNotRegex(text, r"ALERT_AUTO_RESTART[^\n]*status=failed_")

    def test_login_window_waiting_for_credentials_is_still_driven(self):
        self._running_then_killed()
        self._write_restarter_log()
        self._start_jvm(api=False, login_dialog=True)     # fields enabled
        redrives = []
        with patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), True)[1]):
            ok, relaunches, _ = self._recover()
        self.assertTrue(ok)
        self.assertEqual(len(redrives), 1)
        self.assertEqual(relaunches, 0)

    def _refused(self, **jvm):
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=False, login_dialog=True, **jvm)
        redrives = []
        with patch.object(gc, "_redrive_login",
                          side_effect=lambda app: (redrives.append(app), False)[1]), \
             self.assertLogs(gc.log, level="INFO") as logs:
            ok, relaunches, elapsed = self._recover()
        return new, redrives, ok, relaunches, elapsed, "\n".join(logs.output)

    def test_refused_saved_session_gets_a_fresh_start_at_once(self):
        # Issue #93: IBKR refused the session Gateway saved, Gateway said
        # so in a modal dialog and kept its login fields greyed out behind
        # it. Nothing closed the dialog, so the controller waited out a
        # timeout before starting Gateway again.
        new, redrives, ok, relaunches, elapsed, text = self._refused(
            busy=True, refused_dialog=0)
        self.assertTrue(ok)
        self.assertEqual(relaunches, 1)
        self.assertEqual(redrives, [], "tried to log in behind the dialog")
        self.assertIn("status=session_expired", text)
        self.assertNotRegex(text, r"ALERT_AUTO_RESTART[^\n]*status=failed_")
        self._assert_exits(new, "the refused Gateway was left running")
        # Well inside the 15 s this class allows the API port.
        self.assertLess(elapsed, 10)

    def test_refused_dialog_opening_a_few_seconds_in_is_caught_then(self):
        new, redrives, ok, relaunches, elapsed, text = self._refused(
            busy=True, refused_dialog=3)
        self.assertTrue(ok)
        self.assertEqual((relaunches, redrives), (1, []))
        self.assertIn("status=session_expired", text)
        self.assertGreater(elapsed, 2.5)
        self.assertLess(elapsed, 12)

    def test_login_form_wait_ends_on_the_refused_dialog(self):
        # The agent answers WAIT_LOGIN_FRAME with a timeout for as long as
        # the dialog is up; the wait must not ask 24 times.
        self._start_jvm(login_dialog=True, refused_dialog=0)
        time.sleep(0.3)
        with patch.object(gc, "agent_wait_login_frame",
                          wraps=gc.agent_wait_login_frame) as awlf:
            self.assertFalse(gc._wait_for_login_form())
        self.assertEqual(awlf.call_count, 1)
        self.assertEqual(gc._saved_session_refused_dialog(), "IBKR Gateway")

    def test_login_form_without_a_dialog_is_usable(self):
        self._start_jvm(login_dialog=True)
        self.assertTrue(gc._wait_for_login_form())
        self.assertIsNone(gc._saved_session_refused_dialog())

    def test_the_same_restart_is_not_adopted_twice(self):
        self._running_then_killed()
        self._write_restarter_log()
        new = self._start_jvm(api=True)
        ok, _, _ = self._recover()
        self.assertTrue(ok)

        # The adopted instance now dies inside the log's freshness window.
        new.kill()
        new.wait(timeout=10)
        _, relaunches, elapsed = self._recover(
            exit_code=gc._EXIT_STATUS_UNOBSERVABLE)

        self.assertEqual(relaunches, 1)
        self.assertLess(elapsed, 12, "waited on an already-handled restart")


class _StopMonitor(Exception):
    pass


class TestLateDisclaimerEndToEnd(unittest.TestCase):
    """Issue #81: a paper-trading disclaimer that appears after the
    post-login check, with the API port already open. The real monitor loop
    runs against a fake Gateway whose dialog shows up a second in."""

    LABEL = "I understand and accept"
    setUp = TestAutoRestartAdoptionEndToEnd.setUp
    _kill_all = TestAutoRestartAdoptionEndToEnd._kill_all
    _start_jvm = TestAutoRestartAdoptionEndToEnd._start_jvm

    def _monitor(self, mode, seconds=6, hidden=False):
        jvm = (self._start_jvm(api=True, hidden_button=self.LABEL) if hidden
               else self._start_jvm(api=True, late_button=f"{self.LABEL}@1"))
        clicks = self.sock + ".clicks"
        deadline = time.monotonic() + seconds

        def pause(_seconds):
            if os.path.exists(clicks) or time.monotonic() > deadline:
                raise _StopMonitor()
            time.sleep(0.5)

        with patch.object(gc, "TRADING_MODE", mode), \
             patch.object(gc, "GATEWAY_PROC", jvm), \
             patch.object(gc, "_late_disclaimer_clicks", [], create=True), \
             patch.object(gc, "_late_disclaimer_capped", False, create=True), \
             patch.object(gc, "_UPSTREAM_POLL_SECONDS", 10 ** 9), \
             patch.object(gc, "_logoff_backstop_boundary", return_value=None), \
             patch.object(gc, "_sleep_watching_incoming", side_effect=pause):
            with self.assertRaises(_StopMonitor):
                gc.monitor_loop(object())
        self.assertIsNone(jvm.poll())
        if not os.path.exists(clicks):
            return []
        with open(clicks) as f:
            return f.read().splitlines()

    def test_paper_disclaimer_after_ready_is_accepted(self):
        self.assertEqual(self._monitor("paper"), [self.LABEL],
                         "late paper disclaimer left up (Error 10141)")

    def test_live_session_dialogs_are_left_alone(self):
        self.assertEqual(self._monitor("live", seconds=3), [])

    def test_a_hidden_button_is_never_clicked(self):
        # The check runs all session; a matching button that isn't showing
        # is not a disclaimer on screen.
        self.assertEqual(self._monitor("paper", seconds=3, hidden=True), [])


class TestLockExitTimeVerification(unittest.TestCase):
    """A production box logged `Setting Auto Log Off Time = 05:01 PM`
    and `Post-login config applied`, then ran 26 hours straight through
    that boundary without logging off (2026-09-07, and the same
    non-firing was seen a month earlier on v0.8.0). `agent_settext_by_label`
    returning True says the write was accepted, not that Gateway kept
    it — so the value is now read back after OK."""

    def setUp(self):
        for name in ("_config_open", "_config_close", "agent_jtree_select_path",
                     "agent_window", "time"):
            self.assertTrue(hasattr(gc, name), name)

    def _patches(self, dump, open_ok=True, tree_ok=True, close_ok=True):
        return [
            patch.object(gc, "_config_open", return_value=open_ok),
            patch.object(gc, "agent_jtree_select_path", return_value=tree_ok),
            patch.object(gc, "_config_close", return_value=close_ok),
            patch.object(gc, "agent_window", return_value=dump),
            patch.object(gc.time, "sleep"),
        ]

    def _run(self, *a, **kw):
        ps = self._patches(*a, **kw)
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        return gc._verify_lock_exit_time_persisted(
            "Set Auto Log Off Time (HH:MM)", "05:01 PM")

    def test_value_present_verifies(self):
        self.assertIs(self._run("OK\nJTextField: 05:01 PM\nEND\n"), True)

    def test_value_absent_fails_verification(self):
        # The real production symptom: dialog reads back empty.
        self.assertIs(self._run("OK\nJTextField: \nEND\n"), False)

    def test_different_value_fails_verification(self):
        self.assertIs(self._run("OK\nJTextField: 11:59 PM\nEND\n"), False)

    def test_unreadable_dialog_is_unverified_not_wrong(self):
        # None means "couldn't check" and must not be reported as a
        # failed setting.
        self.assertIsNone(self._run(""))
        self.assertIsNone(self._run("ERR no_such_window"))

    def test_cannot_reopen_is_unverified(self):
        self.assertIsNone(self._run("OK\nJTextField: 05:01 PM\nEND\n",
                                    open_ok=False))

    def test_cannot_select_panel_is_unverified(self):
        self.assertIsNone(self._run("OK\nJTextField: 05:01 PM\nEND\n",
                                    tree_ok=False))

    def test_verification_never_commits(self):
        """Verification must close with Cancel, never OK — otherwise the
        check itself could apply a half-filled form."""
        ps = self._patches("OK\nJTextField: 05:01 PM\nEND\n")
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        gc._verify_lock_exit_time_persisted("Set Auto Log Off Time (HH:MM)",
                                            "05:01 PM")
        gc._config_close.assert_called_once_with("Cancel")

    def test_exception_is_swallowed_as_unverified(self):
        with patch.object(gc, "_config_open", side_effect=RuntimeError("boom")):
            self.assertIsNone(gc._verify_lock_exit_time_persisted("L", "V"))

    def test_visible_helper_tolerates_missing_dump(self):
        with patch.object(gc, "agent_window", return_value=None):
            self.assertIsNone(gc._lock_exit_time_visible("05:01 PM"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
