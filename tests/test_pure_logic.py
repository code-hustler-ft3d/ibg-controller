"""Pure-Python unit tests for gateway_controller.py helpers.

No network, no filesystem side effects. Run with:

    python3 -m unittest discover -s tests -v

or via `make test` (which gates on unittest discover).

What's covered:
  - _validate_hostname: accept DNS-label strings, reject whitespace /
    newlines / semicolons / control characters
  - _redact_logs: strip IBKR account number patterns (DU\\d+, U\\d+)
    from arbitrary strings; pass non-matching strings through
  - _coerce_yes_no: accept yes/no/true/false/1/0/on/off, return None
    for empty or unrecognized values (so the caller knows to skip)
  - generate_totp: regression test against RFC 6238 SHA1 test vectors
    using a monkey-patched time.time()
  - api_port_for_mode: returns 4001 for live, 4002 for paper
  - Issue #23 self-restart adoption: _install4j_restarter_age
    (tempdir launcher layout), _AdoptedProcess (real throwaway child
    processes; /proc-only cases skipped off Linux),
    _adopt_self_restarted_gateway orchestration (collaborators
    mocked), _recover_jvm_or_escalate ordering, attempt_reauth /
    _redrive_login split

What's NOT covered by this file (tracked separately):
  - jts.ini writer (side effects on filesystem — needs tempdir fixture)
  - Agent protocol client (needs a mock socket server)
  - Live login flow (needs real Gateway + real credentials)
"""

import os
import threading
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime


def _load_module():
    """Load gateway_controller.py from the repo root.

    Returns the module object, reusable across tests. Called once at
    import time and cached at module level so each TestCase doesn't
    pay the startup cost.

    v0.5.14: the controller no longer imports gi.repository.Atspi at
    module load (the dead AT-SPI tree-walking helpers were removed
    along with the package install in the Dockerfile), so this loader
    no longer needs to stub the gi stack in sys.modules. A bare
    ``python3 gateway_controller.py`` works on any host with stdlib.
    """
    # The module does os.environ.get for several vars at load time;
    # most are optional but the controller checks USERNAME/PASSWORD
    # only inside main(), so we don't need to set them.
    os.environ.setdefault("TRADING_MODE", "paper")

    # Controller file is the sibling of tests/ in the repo layout.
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


class TestValidateHostname(unittest.TestCase):

    def test_accepts_simple_dns_label(self):
        self.assertEqual(
            gc._validate_hostname("cdc1.ibllc.com", "TWS_SERVER"),
            "cdc1.ibllc.com",
        )

    def test_accepts_another_real_example(self):
        self.assertEqual(
            gc._validate_hostname("ndc1.ibllc.com", "TWS_SERVER"),
            "ndc1.ibllc.com",
        )

    def test_accepts_hyphen_and_digit(self):
        self.assertEqual(
            gc._validate_hostname("host-1.example-co.com", "TWS_SERVER"),
            "host-1.example-co.com",
        )

    def test_accepts_empty_string(self):
        # Empty is allowed — it means "not set", fall back to Gateway's default
        self.assertEqual(
            gc._validate_hostname("", "TWS_SERVER"),
            "",
        )

    def test_rejects_newline(self):
        with self.assertRaisesRegex(ValueError, "not a valid hostname"):
            gc._validate_hostname("cdc1.ibllc.com\n[Logon]\nEvil=yes", "TWS_SERVER")

    def test_rejects_semicolon(self):
        with self.assertRaisesRegex(ValueError, "not a valid hostname"):
            gc._validate_hostname("cdc1.ibllc.com;evil", "TWS_SERVER")

    def test_rejects_space(self):
        with self.assertRaisesRegex(ValueError, "not a valid hostname"):
            gc._validate_hostname("cdc1.ibllc.com evil", "TWS_SERVER")

    def test_rejects_shell_metachar(self):
        with self.assertRaisesRegex(ValueError, "not a valid hostname"):
            gc._validate_hostname("cdc1.ibllc.com`id`", "TWS_SERVER")

    def test_rejects_pipe(self):
        with self.assertRaisesRegex(ValueError, "not a valid hostname"):
            gc._validate_hostname("cdc1.ibllc.com|nc attacker 4444", "TWS_SERVER")

    def test_error_message_names_the_variable(self):
        # Users need to know WHICH env var was bad
        try:
            gc._validate_hostname("bad space", "TWS_SERVER_PAPER")
        except ValueError as e:
            self.assertIn("TWS_SERVER_PAPER", str(e))
            self.assertIn("bad space", str(e))
        else:
            self.fail("should have raised ValueError")


class TestRedactLogs(unittest.TestCase):

    def test_redacts_paper_account_number(self):
        s = "DU9999999 Trader Workstation Configuration (Simulated Trading)"
        result = gc._redact_logs(s)
        self.assertIn("DU[REDACTED]", result)
        self.assertNotIn("DU9999999", result)
        self.assertIn("Trader Workstation Configuration", result)

    def test_redacts_live_account_number(self):
        self.assertEqual(
            gc._redact_logs("U1234567 Live Account"),
            "U[REDACTED] Live Account",
        )

    def test_passes_through_hostname(self):
        self.assertEqual(
            gc._redact_logs("cdc1.ibllc.com"),
            "cdc1.ibllc.com",
        )

    def test_passes_through_normal_log_line(self):
        self.assertEqual(
            gc._redact_logs("Login complete. Entering monitor loop."),
            "Login complete. Entering monitor loop.",
        )

    def test_passes_through_short_number(self):
        # Only DU/U followed by 5-10 digits should match. "DU123" is
        # too short and should pass through so we don't false-positive.
        self.assertEqual(gc._redact_logs("DU123"), "DU123")

    def test_handles_non_string(self):
        # The helper is defensive — non-strings pass through
        self.assertEqual(gc._redact_logs(None), None)
        self.assertEqual(gc._redact_logs(42), 42)
        self.assertEqual(gc._redact_logs([1, 2]), [1, 2])

    def test_redacts_multiple_in_one_string(self):
        s = "DU1111111 and DU2222222 and U3333333"
        result = gc._redact_logs(s)
        self.assertNotIn("DU1111111", result)
        self.assertNotIn("DU2222222", result)
        self.assertNotIn("U3333333", result)
        self.assertEqual(
            result,
            "DU[REDACTED] and DU[REDACTED] and U[REDACTED]",
        )


class TestCoerceYesNo(unittest.TestCase):

    def test_yes_values(self):
        for v in ["yes", "Yes", "YES", "true", "True", "TRUE",
                  "1", "on", "ON"]:
            self.assertEqual(gc._coerce_yes_no(v), True, f"failed on {v!r}")

    def test_no_values(self):
        for v in ["no", "No", "NO", "false", "False", "FALSE",
                  "0", "off", "OFF"]:
            self.assertEqual(gc._coerce_yes_no(v), False, f"failed on {v!r}")

    def test_empty_returns_none(self):
        self.assertIsNone(gc._coerce_yes_no(""))
        self.assertIsNone(gc._coerce_yes_no(None))

    def test_unrecognized_returns_none(self):
        self.assertIsNone(gc._coerce_yes_no("maybe"))
        self.assertIsNone(gc._coerce_yes_no("2"))
        self.assertIsNone(gc._coerce_yes_no("junk"))

    def test_whitespace_is_stripped(self):
        self.assertEqual(gc._coerce_yes_no("  yes  "), True)
        self.assertEqual(gc._coerce_yes_no("\tno\n"), False)


class TestGenerateTotp(unittest.TestCase):
    """Verify our TOTP against RFC 6238 appendix B SHA-1 test vectors.

    RFC 6238 uses the ASCII secret "12345678901234567890" (20 bytes)
    and several reference timestamps. Our implementation takes a
    base32 secret, so we convert the ASCII to base32 first.
    """

    SECRET = "12345678901234567890"
    # Base32-encoded version of the ASCII secret
    SECRET_B32 = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

    def _at_time(self, unix_time):
        with patch.object(gc.time, "time", return_value=unix_time):
            return gc.generate_totp(self.SECRET_B32)

    def test_rfc6238_vector_59(self):
        # RFC 6238 appendix B: time=59, SHA-1 → 94287082 → last 6 digits "287082"
        self.assertEqual(self._at_time(59), "287082")

    def test_rfc6238_vector_1111111109(self):
        # RFC 6238: time=1111111109, SHA-1 → 07081804 → "081804"
        self.assertEqual(self._at_time(1111111109), "081804")

    def test_rfc6238_vector_1111111111(self):
        # RFC 6238: time=1111111111, SHA-1 → 14050471 → "050471"
        self.assertEqual(self._at_time(1111111111), "050471")

    def test_rfc6238_vector_1234567890(self):
        # RFC 6238: time=1234567890, SHA-1 → 89005924 → "005924"
        self.assertEqual(self._at_time(1234567890), "005924")

    def test_code_is_six_digits_zero_padded(self):
        # A synthetic case where the counter produces a value < 100000
        # should get zero-padded to 6 digits. We pick a time that
        # we happen to know produces such a value (the RFC vectors above
        # include "081804" which already starts with 0).
        self.assertEqual(len(self._at_time(1111111109)), 6)


class TestApiPortForMode(unittest.TestCase):
    """api_port_for_mode reads module-level TRADING_MODE. We set the
    module attribute directly for each test rather than re-importing."""

    def test_live_returns_4001(self):
        gc.TRADING_MODE = "live"
        self.assertEqual(gc.api_port_for_mode(), 4001)

    def test_paper_returns_4002(self):
        gc.TRADING_MODE = "paper"
        self.assertEqual(gc.api_port_for_mode(), 4002)


class TestDetectLoginStuckConnecting(unittest.TestCase):
    """_detect_login_stuck_connecting reads JLabel text via agent_labels
    and matches against the 'connecting to server' / 'trying for
    another' retry-loop signature. We mock agent_labels directly to
    exercise the positive + negative paths without a running agent."""

    def test_detects_connecting_to_server(self):
        with patch.object(gc, "agent_labels", return_value=[
            ("IB Gateway", "Attempt 3: connecting to server (trying for another 45 seconds)"),
        ]):
            self.assertTrue(gc._detect_login_stuck_connecting())

    def test_detects_trying_for_another(self):
        # Even if the "connecting to server" part gets truncated, the
        # "trying for another" substring alone is enough to flag the state.
        with patch.object(gc, "agent_labels", return_value=[
            ("IB Gateway", "trying for another 12 seconds"),
        ]):
            self.assertTrue(gc._detect_login_stuck_connecting())

    def test_case_insensitive(self):
        with patch.object(gc, "agent_labels", return_value=[
            ("IB Gateway", "Connecting To Server"),
        ]):
            self.assertTrue(gc._detect_login_stuck_connecting())

    def test_ignores_unrelated_labels(self):
        with patch.object(gc, "agent_labels", return_value=[
            ("IB Gateway", "Username"),
            ("IB Gateway", "Password"),
            ("IB Gateway", "Log In"),
        ]):
            self.assertFalse(gc._detect_login_stuck_connecting())

    def test_returns_false_on_empty_labels(self):
        with patch.object(gc, "agent_labels", return_value=[]):
            self.assertFalse(gc._detect_login_stuck_connecting())

    def test_returns_false_on_agent_exception(self):
        # If the agent socket is down we shouldn't raise; a false negative
        # here is safer than crashing the timeout handler.
        def boom():
            raise RuntimeError("agent socket closed")
        with patch.object(gc, "agent_labels", side_effect=boom):
            self.assertFalse(gc._detect_login_stuck_connecting())


class TestAttemptInplaceRelogin(unittest.TestCase):
    """attempt_inplace_relogin is the in-JVM relogin primitive. It must:
      - Never call launch_gateway / terminate / unlink-agent-socket
        (i.e. never touch process-lifecycle helpers).
      - Skip 'Connecting to server' progress dialogs (clicking OK on
        them cancels the login).
      - Dismiss recognized error modals via OK/Close.
      - Wait for the login frame (password text field) to reappear.
      - Re-drive handle_login on the same app reference and return its
        result.
    """

    def _fake_app(self):
        # The real app is an Atspi object; we only need something
        # identity-comparable for the assertion that handle_login was
        # called with the same reference the caller passed in.
        return object()

    def test_returns_false_when_login_frame_never_reappears(self):
        # v0.4.4: attempt_inplace_relogin probes with a short 2s timeout
        # first, then falls through to the full 120s wait if the probe
        # fails and the disposed-shell signature isn't matched. Both
        # calls return False here (frame genuinely gone), so the
        # function returns False without calling handle_login.
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[]), \
             patch.object(gc, "agent_wait_login_frame", return_value=False) as awlf, \
             patch.object(gc, "handle_login") as hl:
            self.assertFalse(gc.attempt_inplace_relogin(app))
            # Two calls: 2s probe, then 120s full wait (empty windows
            # list doesn't match the disposed-shell signature, so we
            # must not bail early).
            self.assertEqual(awlf.call_count, 2)
            hl.assert_not_called()

    def test_bails_on_disposed_shell_without_full_wait(self):
        # v0.4.4: after CCP lockout Gateway can dispose the login frame
        # entirely and transition into its post-auth "disconnected"
        # shell (single non-modal window titled "IBKR Gateway", no
        # JPasswordField anywhere). LoginManager.initiateLogin on the
        # captured reference is a silent no-op in that state, so in-JVM
        # relogin cannot recover. attempt_inplace_relogin must detect
        # the shell signature after a short probe and bail with False
        # so wait_for_api_port_with_retry escalates to container-level
        # kill+relaunch instead of burning 120s × 8 attempts.
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[
                ("ay", "IBKR Gateway", False),
             ]), \
             patch.object(gc, "agent_wait_login_frame", return_value=False) as awlf, \
             patch.object(gc, "handle_login") as hl:
            self.assertFalse(gc.attempt_inplace_relogin(app))
            # Only the 2s probe should run — NOT the full 120s wait.
            # That's the whole point: fast-fail so the outer loop
            # escalates instead of dead-waiting.
            self.assertEqual(awlf.call_count, 1)
            hl.assert_not_called()

    def test_calls_handle_login_on_same_app_when_frame_up(self):
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[]), \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=True) as hl:
            self.assertTrue(gc.attempt_inplace_relogin(app))
            # Critical: same app reference, no new JVM
            hl.assert_called_once_with(app)

    def test_propagates_handle_login_false(self):
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[]), \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=False):
            self.assertFalse(gc.attempt_inplace_relogin(app))

    def test_leaves_connecting_to_server_dialog_alone(self):
        # Clicking OK on the "Connecting to server" progress dialog
        # cancels the login. The helper MUST NOT click it.
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[
                ("frame", "Connecting to server", True),
             ]), \
             patch.object(gc, "agent_window", return_value="connecting to server (trying for another 30 seconds)"), \
             patch.object(gc, "agent_click_in_window") as click, \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=True):
            self.assertTrue(gc.attempt_inplace_relogin(app))
            click.assert_not_called()

    def test_dismisses_recognized_error_modal(self):
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[
                ("frame", "Login Error", True),
             ]), \
             patch.object(gc, "agent_window",
                          return_value="Login failed: server cannot be reached"), \
             patch.object(gc, "agent_click_in_window", return_value=True) as click, \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=True):
            self.assertTrue(gc.attempt_inplace_relogin(app))
            # Clicked OK (or Close) on the error modal
            self.assertTrue(click.called)
            first_call_title = click.call_args_list[0].args[0]
            self.assertEqual(first_call_title, "Login Error")

    def test_ignores_non_modal_windows(self):
        app = self._fake_app()
        with patch.object(gc, "agent_windows", return_value=[
                ("frame", "IBKR Gateway", False),  # not modal
             ]), \
             patch.object(gc, "agent_click_in_window") as click, \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=True):
            self.assertTrue(gc.attempt_inplace_relogin(app))
            click.assert_not_called()

    def test_swallows_agent_windows_exception(self):
        # Agent socket may flap during recovery; a transient failure
        # must not crash the retry loop. Fall through to the login-
        # frame wait regardless.
        app = self._fake_app()
        with patch.object(gc, "agent_windows", side_effect=RuntimeError("boom")), \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=True) as hl:
            self.assertTrue(gc.attempt_inplace_relogin(app))
            hl.assert_called_once_with(app)


class TestWaitForApiPortWithRetry(unittest.TestCase):
    """wait_for_api_port_with_retry is v0.4.1's outer retry loop at the
    final auth indicator (the API port). It catches both CCP-Timeout
    and stuck-connecting lockout modes that the v0.4.0 main() outer
    loop misses. Behavior contract:
      - Port opens on first call -> return True, reset CCP backoff.
      - Port timeout + no lockout signature -> sys.exit(1) (terminal
        failure: wrong creds, wrong server, network).
      - Port timeout + CCP Timeout! OR stuck-connecting -> backoff,
        attempt_inplace_relogin, retry. Same app reference throughout.
      - Cap at _INPLACE_RELOGIN_MAX_ATTEMPTS relogins then sys.exit(1)
        for container-level recovery.
      - attempt_inplace_relogin failure -> sys.exit(1).
      - Eventual success resets CCP backoff.
    """

    def _fake_app(self):
        return object()

    def test_returns_true_immediately_on_success(self):
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", return_value=True), \
             patch.object(gc, "_reset_ccp_backoff") as reset, \
             patch.object(gc, "_detect_ccp_lockout") as ccp, \
             patch.object(gc, "_detect_login_stuck_connecting") as stuck, \
             patch.object(gc, "attempt_inplace_relogin") as relogin:
            self.assertTrue(gc.wait_for_api_port_with_retry(app))
            reset.assert_called_once()
            ccp.assert_not_called()
            stuck.assert_not_called()
            relogin.assert_not_called()

    def test_retries_on_ccp_lockout_signature(self):
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", side_effect=[False, True]), \
             patch.object(gc, "_detect_ccp_lockout", return_value=True), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_apply_ccp_backoff") as backoff, \
             patch.object(gc, "_reset_ccp_backoff") as reset, \
             patch.object(gc, "attempt_inplace_relogin", return_value=True) as relogin:
            self.assertTrue(gc.wait_for_api_port_with_retry(app))
            backoff.assert_called_once()
            # Critical: same app reference, no new JVM
            relogin.assert_called_once_with(app)
            reset.assert_called_once()

    def test_retries_on_stuck_connecting_signature(self):
        # This is the bug-producing mode from v0.4.0 production: CCP
        # Timeout! never fires but the login dialog is stuck in its
        # "connecting to server" retry. Must still recover.
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", side_effect=[False, True]), \
             patch.object(gc, "_detect_ccp_lockout", return_value=False), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=True), \
             patch.object(gc, "_apply_ccp_backoff"), \
             patch.object(gc, "_reset_ccp_backoff") as reset, \
             patch.object(gc, "attempt_inplace_relogin", return_value=True) as relogin:
            self.assertTrue(gc.wait_for_api_port_with_retry(app))
            relogin.assert_called_once_with(app)
            reset.assert_called_once()

    def test_terminal_failure_when_no_lockout_signature(self):
        # Port didn't open AND neither detector fires. Since the 2026-09-30
        # field report this is no longer exit-at-once: the mode relaunches
        # its own Gateway first (_recover_mode_in_place, covered by
        # TestRecoverModeInPlace), and exits only when that fails. It must
        # still never use attempt_inplace_relogin here — that re-drives the
        # login form without 2FA and would stall on a TOTP account.
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             patch.object(gc, "_detect_ccp_lockout", return_value=False), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_diagnose_login_failure"), \
             patch.object(gc, "agent_windows", return_value=[]), \
             patch.object(gc, "agent_labels", return_value=[]), \
             patch.object(gc, "_recover_mode_in_place", return_value=False) as rec, \
             patch.object(gc, "attempt_inplace_relogin") as relogin:
            with self.assertRaises(SystemExit) as ctx:
                gc.wait_for_api_port_with_retry(app)
            self.assertEqual(ctx.exception.code, 1)
            rec.assert_called_once()
            relogin.assert_not_called()

    def test_escalates_to_jvm_restart_on_max_attempts_exceeded(self):
        # v0.4.5: port never opens, CCP always detected, relogin
        # always succeeds. Loop caps at _INPLACE_RELOGIN_MAX_ATTEMPTS
        # and escalates to JVM restart via _escalate_to_jvm_restart
        # (no more sys.exit — dual-mode run.sh doesn't restart the
        # container on single-mode exit).
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             patch.object(gc, "_detect_ccp_lockout", return_value=True), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_apply_ccp_backoff"), \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc, "attempt_inplace_relogin", return_value=True) as relogin, \
             patch.object(gc, "_escalate_to_jvm_restart", return_value=True) as escalate:
            self.assertTrue(gc.wait_for_api_port_with_retry(app))
            self.assertEqual(relogin.call_count,
                             gc._INPLACE_RELOGIN_MAX_ATTEMPTS)
            escalate.assert_called_once()

    def test_escalates_to_jvm_restart_on_relogin_false(self):
        # v0.4.5: attempt_inplace_relogin returned False (disposed
        # login frame per v0.4.4, or handle_login failed). Must NOT
        # sys.exit — escalate to long-cool-down JVM restart.
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             patch.object(gc, "_detect_ccp_lockout", return_value=True), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_apply_ccp_backoff"), \
             patch.object(gc, "attempt_inplace_relogin", return_value=False) as relogin, \
             patch.object(gc, "_escalate_to_jvm_restart", return_value=True) as escalate:
            self.assertTrue(gc.wait_for_api_port_with_retry(app))
            relogin.assert_called_once()
            escalate.assert_called_once()

    def test_respects_custom_max_attempts(self):
        # Caller can override the cap (useful for tests / debugging).
        # v0.4.5: escalation fires after the custom cap.
        app = self._fake_app()
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             patch.object(gc, "_detect_ccp_lockout", return_value=True), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_apply_ccp_backoff"), \
             patch.object(gc, "attempt_inplace_relogin", return_value=True) as relogin, \
             patch.object(gc, "_escalate_to_jvm_restart", return_value=True) as escalate:
            self.assertTrue(gc.wait_for_api_port_with_retry(app, max_attempts=3))
            self.assertEqual(relogin.call_count, 3)
            escalate.assert_called_once()


class TestEscalateToJvmRestart(unittest.TestCase):
    """_escalate_to_jvm_restart is v0.4.5's dual-mode-aware recovery
    escape hatch. It replaces sys.exit(1) on CCP-exhaustion paths
    because run.sh's final ``wait "${pid[@]}"`` does not bring the
    container down when a single mode's controller exits — the
    container stays up on the other mode's PID.

    v0.4.6 contract: on each attempt, teardown the JVM first, THEN
    cool down, THEN relaunch. The teardown-before-cool-down ordering
    is the key v0.4.6 change — keeping the JVM alive during the
    cool-down lets its internal retry loop keep IBKR's CCP limiter
    armed, defeating the cool-down.
      - Each iteration: _teardown_jvm_for_restart, then
        _apply_ccp_long_cooldown, then _relaunch_and_login_in_place.
      - Returns True as soon as _relaunch_and_login_in_place is True.
      - Retries up to _JVM_RESTART_MAX_ATTEMPTS (default 5).
      - sys.exit(1) after cap exhaustion.
      - Resets CCP backoff on success.
    """

    # v0.5.9: halt-by-default is exercised by ``TestCcpPersistentHalt``
    # below. These tests opt back into the pre-v0.5.9 loop by patching
    # ``_CCP_LOCKOUT_MAX_JVM_RESTARTS`` to a positive value, which keeps
    # the invariants they pin (teardown-before-cooldown, retry-on-failure,
    # sys.exit after cap) testable without silent defaults.

    def test_returns_true_on_first_restart_success(self):
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 5), \
             patch.object(gc, "_teardown_jvm_for_restart") as teardown, \
             patch.object(gc, "_apply_ccp_long_cooldown") as cooldown, \
             patch.object(gc, "_relaunch_and_login_in_place", return_value=True) as relaunch, \
             patch.object(gc, "_reset_ccp_backoff") as reset:
            self.assertTrue(gc._escalate_to_jvm_restart("test reason"))
            teardown.assert_called_once()
            cooldown.assert_called_once()
            relaunch.assert_called_once()
            reset.assert_called_once()

    def test_teardown_fires_before_cooldown(self):
        # v0.4.6 core invariant: JVM must be killed before the long
        # silence, not after. Otherwise the JVM's internal
        # "Attempt N: connecting to server" retry loop keeps hitting
        # IBKR throughout the cool-down and the CCP limiter never clears.
        call_order = []
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 5), \
             patch.object(gc, "_teardown_jvm_for_restart",
                          side_effect=lambda: call_order.append("teardown")), \
             patch.object(gc, "_apply_ccp_long_cooldown",
                          side_effect=lambda r, attempt=1: call_order.append(
                              f"cooldown(attempt={attempt})")), \
             patch.object(gc, "_relaunch_and_login_in_place",
                          side_effect=lambda: (call_order.append("relaunch") or True)), \
             patch.object(gc, "_reset_ccp_backoff"):
            gc._escalate_to_jvm_restart("test reason")
        # v0.5.5: cooldown is now invoked with attempt= kwarg so the
        # adaptive scaling sees the loop's 1-indexed retry counter.
        self.assertEqual(call_order, ["teardown", "cooldown(attempt=1)", "relaunch"])

    def test_retries_after_restart_failure(self):
        # Third relaunch succeeds — first two returned False. Teardown
        # and cool-down must fire before every relaunch attempt, not
        # just the first.
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 5), \
             patch.object(gc, "_teardown_jvm_for_restart") as teardown, \
             patch.object(gc, "_apply_ccp_long_cooldown") as cooldown, \
             patch.object(gc, "_relaunch_and_login_in_place",
                          side_effect=[False, False, True]) as relaunch, \
             patch.object(gc, "_reset_ccp_backoff"):
            self.assertTrue(gc._escalate_to_jvm_restart("test reason"))
            self.assertEqual(teardown.call_count, 3)
            self.assertEqual(cooldown.call_count, 3)
            self.assertEqual(relaunch.call_count, 3)

    def test_halts_after_restart_cap(self):
        # Every relaunch fails. Must stop after the cap and not loop
        # forever — by HALTING, not exiting (field report 2026-10-01: an
        # exit restarts the container, which re-authenticates at once).
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 5), \
             patch.object(gc, "_teardown_jvm_for_restart") as teardown, \
             patch.object(gc, "_apply_ccp_long_cooldown") as cooldown, \
             patch.object(gc, "_relaunch_and_login_in_place", return_value=False) as relaunch, \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc, "_halt_for_operator") as halt:
            self.assertFalse(gc._escalate_to_jvm_restart("test reason"))
            halt.assert_called_once()
            self.assertEqual(teardown.call_count, 5)
            self.assertEqual(cooldown.call_count, 5)
            self.assertEqual(relaunch.call_count, 5)


class TestCcpPersistentHalt(unittest.TestCase):
    """v0.5.9: CCP-lockout recovery is halt-by-default.

    Pre-v0.5.9, ``_escalate_to_jvm_restart`` ran 5 JVM-teardown cycles
    before giving up. On 2026-04-19 a production incident showed that
    each teardown's SIGKILL fallback re-stranded the IBKR session slot
    and extended IBKR's server-side zombie timer, so 5 retries
    compounded the lockout we were trying to clear. v0.5.9 makes the
    loop opt-in via ``CCP_LOCKOUT_MAX_JVM_RESTARTS``; default 0 emits
    ``ALERT_CCP_PERSISTENT_HALT`` and exits so an operator can clear
    the server-side state before the controller re-opens the auth
    pipe."""

    def _run_escalate_capturing_errors(self):
        errors = []
        with patch.object(gc, "_teardown_jvm_for_restart") as teardown, \
             patch.object(gc, "_apply_ccp_long_cooldown") as cooldown, \
             patch.object(gc, "_relaunch_and_login_in_place") as relaunch, \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc.log, "error",
                          side_effect=lambda msg: errors.append(msg)), \
             patch.object(gc.log, "warning"), \
             patch.object(gc, "_halt_for_operator") as halt:
            result = gc._escalate_to_jvm_restart("in-JVM relogin exhausted")
        return (result, halt), errors, teardown, cooldown, relaunch

    def test_default_env_halts_without_touching_jvm(self):
        """Default (env=0) must NOT call _teardown_jvm_for_restart —
        that's the whole point: each teardown's SIGKILL fallback is
        what re-strands the slot. Halt first, let operator intervene."""
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 0):
            (result, halt), errors, teardown, cooldown, relaunch = (
                self._run_escalate_capturing_errors())
        self.assertFalse(result)
        halt.assert_called_once()
        teardown.assert_not_called()
        cooldown.assert_not_called()
        relaunch.assert_not_called()

    def test_default_emits_ccp_persistent_halt_alert(self):
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 0):
            _ctx, errors, _t, _c, _r = self._run_escalate_capturing_errors()
        halt_hits = [m for m in errors
                     if m.startswith("ALERT_CCP_PERSISTENT_HALT ")]
        self.assertEqual(len(halt_hits), 1,
                         f"expected exactly one ALERT_CCP_PERSISTENT_HALT, "
                         f"got {len(halt_hits)}: {errors!r}")
        alert = halt_hits[0]
        self.assertIn(f"mode={gc.TRADING_MODE}", alert)
        self.assertIn('reason="in-JVM relogin exhausted"', alert)
        self.assertIn("remediation=", alert,
                      "operators need a remediation pointer in the grep line")

    def test_positive_env_preserves_old_loop_semantics(self):
        """Opt-in path: env=3 → exactly 3 teardown/cooldown/relaunch
        cycles before sys.exit. Confirms the pre-v0.5.9 behaviour is
        still reachable."""
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 3), \
             patch.object(gc, "_teardown_jvm_for_restart") as teardown, \
             patch.object(gc, "_apply_ccp_long_cooldown") as cooldown, \
             patch.object(gc, "_relaunch_and_login_in_place",
                          return_value=False) as relaunch, \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc, "_halt_for_operator") as halt:
            self.assertFalse(gc._escalate_to_jvm_restart("test"))
        halt.assert_called_once()
        self.assertEqual(teardown.call_count, 3)
        self.assertEqual(cooldown.call_count, 3)
        self.assertEqual(relaunch.call_count, 3)

    def test_positive_env_halt_alert_not_emitted_when_loop_succeeds(self):
        """Opt-in path returns True on first success — no halt alert."""
        errors = []
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 3), \
             patch.object(gc, "_teardown_jvm_for_restart"), \
             patch.object(gc, "_apply_ccp_long_cooldown"), \
             patch.object(gc, "_relaunch_and_login_in_place", return_value=True), \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc.log, "error",
                          side_effect=lambda msg: errors.append(msg)):
            gc._escalate_to_jvm_restart("test")
        halt_hits = [m for m in errors
                     if m.startswith("ALERT_CCP_PERSISTENT_HALT ")]
        self.assertEqual(halt_hits, [])


class TestRecoverJvmOrEscalate(unittest.TestCase):
    """_recover_jvm_or_escalate is v0.4.7's dual-mode-safe recovery
    helper for monitor_loop paths that previously sys.exit'd. Fast
    path via do_restart_in_place first (no cool-down); on failure
    fall through to _escalate_to_jvm_restart (silent cool-down).
    Contract: never returns False — returns True on recovery, or
    sys.exit(1) propagates from _escalate_to_jvm_restart's cap."""

    def test_returns_true_on_fast_restart_success(self):
        # Fast path succeeds — no escalation needed, no cool-down.
        with patch.object(gc, "do_restart_in_place", return_value=True) as restart, \
             patch.object(gc, "_escalate_to_jvm_restart") as escalate:
            self.assertTrue(gc._recover_jvm_or_escalate("test reason"))
            restart.assert_called_once()
            escalate.assert_not_called()

    def test_escalates_on_fast_restart_false(self):
        # do_restart_in_place returns False => escalate.
        with patch.object(gc, "do_restart_in_place", return_value=False) as restart, \
             patch.object(gc, "_escalate_to_jvm_restart",
                          return_value=True) as escalate:
            self.assertTrue(gc._recover_jvm_or_escalate("test reason"))
            restart.assert_called_once()
            escalate.assert_called_once_with("test reason")

    def test_escalates_on_fast_restart_exception(self):
        # Exception during do_restart_in_place must not propagate —
        # must be caught and routed to escalation.
        with patch.object(gc, "do_restart_in_place",
                          side_effect=RuntimeError("boom")) as restart, \
             patch.object(gc, "_escalate_to_jvm_restart",
                          return_value=True) as escalate:
            self.assertTrue(gc._recover_jvm_or_escalate("test reason"))
            restart.assert_called_once()
            escalate.assert_called_once_with("test reason")

    def test_propagates_systemexit_from_escalate_cap(self):
        # When escalate exhausts its cap and calls sys.exit(1), the
        # SystemExit must propagate up through _recover_jvm_or_escalate
        # (never swallowed).
        with patch.object(gc, "do_restart_in_place", return_value=False), \
             patch.object(gc, "_escalate_to_jvm_restart",
                          side_effect=SystemExit(1)):
            with self.assertRaises(SystemExit) as ctx:
                gc._recover_jvm_or_escalate("test reason")
            self.assertEqual(ctx.exception.code, 1)


class TestCcpLockoutStreak(unittest.TestCase):
    """v0.4.8: _detect_ccp_lockout tracks consecutive CCP lockouts.
    Streak >= 2 emits a concurrent-session warning naming that as the
    likely cause; streak >= 3 emits a structured ALERT_CCP_PERSISTENT
    ERROR token for external monitoring. _reset_ccp_backoff resets the
    streak on auth success.

    Cut future incident diagnosis time from hours (2026-04-17 incident:
    live stuck for 3h) to seconds."""

    def setUp(self):
        gc._ccp_lockout_streak = 0
        gc._ccp_backoff_seconds = 0.0

    def _run_detect_with_ccp_timeout(self):
        """Call _detect_ccp_lockout against a tempdir launcher.log
        containing the AuthTimeoutMonitor-CCP: Timeout! signature
        without a preceding NS_AUTH_START (= real CCP lockout)."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "launcher.log"), "w") as f:
                f.write("AuthTimeoutMonitor-CCP: activate\n")
                f.write("Authenticating\n")
                f.write("AuthTimeoutMonitor-CCP: Timeout!\n")
            with patch.object(gc, "JTS_CONFIG_DIR", tmpdir):
                return gc._detect_ccp_lockout(timeout=2)

    def test_streak_increments_on_each_lockout(self):
        self.assertEqual(gc._ccp_lockout_streak, 0)
        self.assertTrue(self._run_detect_with_ccp_timeout())
        self.assertEqual(gc._ccp_lockout_streak, 1)
        self.assertTrue(self._run_detect_with_ccp_timeout())
        self.assertEqual(gc._ccp_lockout_streak, 2)
        self.assertTrue(self._run_detect_with_ccp_timeout())
        self.assertEqual(gc._ccp_lockout_streak, 3)

    def test_first_lockout_no_concurrent_session_warning(self):
        with self.assertLogs("controller", level="WARNING") as ctx:
            self._run_detect_with_ccp_timeout()
        output = "\n".join(ctx.output)
        self.assertIn("CCP LOCKOUT DETECTED", output)
        self.assertNotIn("concurrent IBKR session", output)
        self.assertNotIn("ALERT_CCP_PERSISTENT", output)

    def test_second_lockout_emits_concurrent_session_warning(self):
        self._run_detect_with_ccp_timeout()  # streak=1
        with self.assertLogs("controller", level="WARNING") as ctx:
            self._run_detect_with_ccp_timeout()  # streak=2
        output = "\n".join(ctx.output)
        self.assertIn("concurrent IBKR session", output)
        self.assertIn("docs/DISCONNECT_RECOVERY.md", output)
        self.assertNotIn("ALERT_CCP_PERSISTENT", output)

    def test_third_lockout_emits_alert_token(self):
        self._run_detect_with_ccp_timeout()  # streak=1
        self._run_detect_with_ccp_timeout()  # streak=2
        with self.assertLogs("controller", level="ERROR") as ctx:
            self._run_detect_with_ccp_timeout()  # streak=3
        output = "\n".join(ctx.output)
        self.assertIn("ALERT_CCP_PERSISTENT", output)
        self.assertIn("consecutive_lockouts=3", output)
        self.assertIn("mode=", output)
        self.assertIn("suggested_action=", output)

    def test_fourth_lockout_still_emits_alert_token(self):
        for _ in range(3):
            self._run_detect_with_ccp_timeout()
        self.assertEqual(gc._ccp_lockout_streak, 3)
        with self.assertLogs("controller", level="ERROR") as ctx:
            self._run_detect_with_ccp_timeout()  # streak=4
        output = "\n".join(ctx.output)
        self.assertIn("ALERT_CCP_PERSISTENT", output)
        self.assertIn("consecutive_lockouts=4", output)

    def test_reset_ccp_backoff_resets_streak(self):
        self._run_detect_with_ccp_timeout()
        self._run_detect_with_ccp_timeout()
        self.assertEqual(gc._ccp_lockout_streak, 2)
        gc._reset_ccp_backoff()
        self.assertEqual(gc._ccp_lockout_streak, 0)

    def test_reset_streak_allows_fresh_diagnostic_cycle(self):
        # After reset, the next incident starts at streak=1 and must
        # NOT immediately emit the concurrent-session warning.
        for _ in range(3):
            self._run_detect_with_ccp_timeout()
        gc._reset_ccp_backoff()
        with self.assertLogs("controller", level="WARNING") as ctx:
            self._run_detect_with_ccp_timeout()  # fresh streak=1
        output = "\n".join(ctx.output)
        self.assertIn("CCP LOCKOUT DETECTED", output)
        self.assertNotIn("concurrent IBKR session", output)
        self.assertNotIn("ALERT_CCP_PERSISTENT", output)


class TestAlertJvmRestartExhausted(unittest.TestCase):
    """v0.4.9: after _JVM_RESTART_MAX_ATTEMPTS failed silent cool-down
    cycles, _escalate_to_jvm_restart emits the stable grep token
    ALERT_JVM_RESTART_EXHAUSTED before sys.exit(1). External monitoring
    greps this token to fire a Tier 1 push notification.

    Grep-contract for external monitors (see docs/OBSERVABILITY.md):
      ALERT_JVM_RESTART_EXHAUSTED mode=<live|paper> attempts=N reason="..."
    Stable prefix, key=value pairs, one line per terminal escalation."""

    def test_emits_alert_token_before_halting(self):
        # v0.5.9: opt into the pre-v0.5.9 JVM-restart loop so the
        # exhaustion branch is actually reachable. Default is halt.
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 5), \
             patch.object(gc, "_teardown_jvm_for_restart"), \
             patch.object(gc, "_apply_ccp_long_cooldown"), \
             patch.object(gc, "_relaunch_and_login_in_place", return_value=False), \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc, "_halt_for_operator"):
            with self.assertLogs("controller", level="ERROR") as ctx:
                gc._escalate_to_jvm_restart("unit test exhaustion")
        output = "\n".join(ctx.output)
        self.assertIn("ALERT_JVM_RESTART_EXHAUSTED", output)
        self.assertIn("mode=", output)
        self.assertIn("attempts=5", output)
        self.assertIn("reason=\"unit test exhaustion", output)

    def test_no_alert_token_on_success_path(self):
        # Successful recovery must NOT emit the terminal alert token.
        # v0.5.9: same opt-in; default halt path never even tries.
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 5), \
             patch.object(gc, "_teardown_jvm_for_restart"), \
             patch.object(gc, "_apply_ccp_long_cooldown"), \
             patch.object(gc, "_relaunch_and_login_in_place", return_value=True), \
             patch.object(gc, "_reset_ccp_backoff"):
            with self.assertLogs("controller", level="INFO") as ctx:
                gc._escalate_to_jvm_restart("should succeed")
        output = "\n".join(ctx.output)
        self.assertNotIn("ALERT_JVM_RESTART_EXHAUSTED", output)


class TestLastAuthSuccessTs(unittest.TestCase):
    """v0.4.9: _reset_ccp_backoff records a wall-clock timestamp so the
    /health endpoint can report `last_auth_success_age_seconds`. Used
    by external monitoring to alert on 'logged in earlier but hasn't
    re-authed in too long'."""

    def setUp(self):
        gc._ccp_backoff_seconds = 0.0
        gc._ccp_lockout_streak = 0
        gc._last_auth_success_ts = None

    def test_starts_as_none(self):
        self.assertIsNone(gc._last_auth_success_ts)

    def test_reset_records_timestamp(self):
        before = time.time()
        gc._reset_ccp_backoff()
        after = time.time()
        self.assertIsNotNone(gc._last_auth_success_ts)
        self.assertGreaterEqual(gc._last_auth_success_ts, before)
        self.assertLessEqual(gc._last_auth_success_ts, after)

    def test_reset_updates_timestamp_each_call(self):
        gc._reset_ccp_backoff()
        first = gc._last_auth_success_ts
        time.sleep(0.01)
        gc._reset_ccp_backoff()
        self.assertGreater(gc._last_auth_success_ts, first)


class TestHealthSnapshot(unittest.TestCase):
    """v0.4.9: /health returns a JSON snapshot of the controller's
    current state. Healthy = state==MONITORING AND api_port_open AND
    JVM process still alive. Anything else = unhealthy (HTTP 503)."""

    def setUp(self):
        gc._current_state = gc.State.MONITORING
        gc.JVM_PID = 12345
        gc.GATEWAY_PROC = MagicMock()
        gc.GATEWAY_PROC.poll.return_value = None  # alive
        gc._ccp_lockout_streak = 0
        gc._ccp_backoff_seconds = 0.0
        gc._last_auth_success_ts = None

    def tearDown(self):
        gc.GATEWAY_PROC = None
        gc.JVM_PID = None

    def test_shape_contains_required_keys(self):
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        for key in ("status", "version", "mode", "state", "jvm_pid",
                    "jvm_alive", "api_port", "api_port_open",
                    "last_auth_success_ts", "last_auth_success_age_seconds",
                    "ccp_lockout_streak", "ccp_backoff_seconds",
                    "uptime_seconds"):
            self.assertIn(key, snap, f"missing key: {key}")

    def test_healthy_when_monitoring_and_port_open(self):
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["status"], "healthy")
        self.assertTrue(snap["api_port_open"])
        self.assertTrue(snap["jvm_alive"])

    def test_unhealthy_when_not_in_monitoring_state(self):
        gc._current_state = gc.State.LOGIN
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["status"], "unhealthy")
        self.assertEqual(snap["state"], "LOGIN")

    def test_unhealthy_when_api_port_closed(self):
        with patch.object(gc, "is_api_port_open", return_value=False):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["status"], "unhealthy")
        self.assertFalse(snap["api_port_open"])

    def test_unhealthy_when_jvm_dead(self):
        gc.GATEWAY_PROC.poll.return_value = 1  # exited with code 1
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["status"], "unhealthy")
        self.assertFalse(snap["jvm_alive"])

    def test_api_port_matches_trading_mode(self):
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["api_port"], gc.api_port_for_mode())

    def test_last_auth_age_none_when_never_set(self):
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertIsNone(snap["last_auth_success_ts"])
        self.assertIsNone(snap["last_auth_success_age_seconds"])

    def test_last_auth_age_computed_from_timestamp(self):
        gc._last_auth_success_ts = time.time() - 42.0
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertGreaterEqual(snap["last_auth_success_age_seconds"], 42.0)
        self.assertLess(snap["last_auth_success_age_seconds"], 45.0)

    def test_ccp_streak_and_backoff_surfaced(self):
        gc._ccp_lockout_streak = 3
        gc._ccp_backoff_seconds = 120.0
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["ccp_lockout_streak"], 3)
        self.assertEqual(snap["ccp_backoff_seconds"], 120.0)

    def test_serializes_cleanly_to_json(self):
        import json
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        # json.dumps raises if any value isn't serializable — critical
        # for the /health endpoint since it json.dumps the snapshot.
        body = json.dumps(snap)
        self.assertIsInstance(body, str)

    def test_version_field_is_module_version(self):
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["version"], gc.__version__)

    def test_uptime_is_nonnegative(self):
        with patch.object(gc, "is_api_port_open", return_value=True):
            snap = gc._build_health_snapshot()
        self.assertGreaterEqual(snap["uptime_seconds"], 0)


class TestDetectPasswordExpiry(unittest.TestCase):
    """v0.5.0: _detect_password_expiry() parses a dialog window-dump for
    Gateway/TWS password-expiry wording and returns ``(matched, status,
    days_remaining)``. ``status`` is ``"expired"`` (login blocked) or
    ``"warning"`` (advance notice). Downstream handler emits
    ``ALERT_PASSWORD_EXPIRED status=...`` based on the three-state return.

    Grep-contract for external monitors (see docs/OBSERVABILITY.md):
      ALERT_PASSWORD_EXPIRED status=<warning|expired> mode=<live|paper> [days_remaining=N] suggested_action="..."
    """

    def test_warning_variant_with_days(self):
        dump = "Password Notice\nYour password will expire in 14 days."
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "warning")
        self.assertEqual(days, 14)

    def test_warning_variant_days_singular(self):
        dump = "Your password will expire in 1 day. Please change it."
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "warning")
        self.assertEqual(days, 1)

    def test_expired_variant_no_days(self):
        dump = "Your password has expired. You must change it now."
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "expired")
        self.assertIsNone(days)

    def test_case_insensitive(self):
        dump = "YOUR PASSWORD WILL EXPIRE IN 7 DAYS"
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "warning")
        self.assertEqual(days, 7)

    def test_no_match_on_unrelated_dialog(self):
        matched, status, days = gc._detect_password_expiry(
            "Existing session detected. Click Continue Login to proceed.")
        self.assertFalse(matched)
        self.assertIsNone(status)
        self.assertIsNone(days)

    def test_no_match_on_empty_input(self):
        matched, status, days = gc._detect_password_expiry("")
        self.assertFalse(matched)
        self.assertIsNone(status)
        self.assertIsNone(days)

    def test_no_match_on_none_input(self):
        matched, status, days = gc._detect_password_expiry(None)
        self.assertFalse(matched)
        self.assertIsNone(status)
        self.assertIsNone(days)

    def test_matches_expires_in_variant(self):
        # Some TWS builds use "expires in N days" instead of "will expire"
        dump = "Password notice: expires in 30 days."
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "warning")
        self.assertEqual(days, 30)

    def test_warning_without_days_falls_back_to_warning_status(self):
        # "will expire" with no day count — operator still gets a warning,
        # but days_remaining is None (not zero, to avoid confusion with
        # the expired variant).
        dump = "Your password will expire soon. Please change it."
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "warning")
        self.assertIsNone(days)

    def test_expired_takes_precedence_over_warning(self):
        # Defensive: a dialog that includes both phrases should resolve
        # to 'expired' since that's the blocking state.
        dump = ("Your password has expired; it will expire in 0 days "
                "if not changed.")
        matched, status, days = gc._detect_password_expiry(dump)
        self.assertTrue(matched)
        self.assertEqual(status, "expired")
        self.assertIsNone(days)


class TestDetectBadCredentials(unittest.TestCase):
    """_detect_bad_credentials() recognizes Gateway's credential-rejection
    modal wording ("Invalid username or password" and close variants) so
    handle_post_login_dialogs / attempt_inplace_relogin can emit the
    ALERT_LOGIN_FAILED grep-contract token and dismiss the dialog.

    Grep-contract for external monitors (see docs/OBSERVABILITY.md):
      ALERT_LOGIN_FAILED mode=<live|paper> reason="bad-credentials" suggested_action="..."
    """

    def test_matches_canonical_invalid_username_or_password_modal(self):
        dump = ('Connection to server failed: Invalid username or '
                'password. Please check the Caps Lock key; passwords '
                'are case sensitive.')
        self.assertTrue(gc._detect_bad_credentials(dump))

    def test_matches_two_word_user_name_spelling(self):
        # Some IBKR builds render the two-word "user name".
        self.assertTrue(gc._detect_bad_credentials(
            "Invalid user name or password."))

    def test_matches_password_is_incorrect_variant(self):
        self.assertTrue(gc._detect_bad_credentials(
            "Username or password is incorrect."))

    def test_matches_credentials_rejected_variant(self):
        self.assertTrue(gc._detect_bad_credentials(
            "Connection failed because credentials were rejected."))

    def test_case_insensitive(self):
        self.assertTrue(gc._detect_bad_credentials(
            "INVALID USERNAME OR PASSWORD"))

    def test_no_match_on_progress_dialog(self):
        self.assertFalse(gc._detect_bad_credentials(
            "Connecting to server. Please wait."))

    def test_no_match_on_password_expiry_wording(self):
        # Must not collide with the password-expiry branch that runs first.
        self.assertFalse(gc._detect_bad_credentials(
            "Your password will expire in 14 days."))

    def test_no_match_on_empty_input(self):
        self.assertFalse(gc._detect_bad_credentials(""))

    def test_no_match_on_none_input(self):
        self.assertFalse(gc._detect_bad_credentials(None))


class TestResolveSafeDismissButtons(unittest.TestCase):
    """v0.5.1: _resolve_safe_dismiss_buttons() builds the ordered
    dismiss allowlist from BYPASS_WARNING. Returns a tuple so
    click-preference is deterministic and the same order is consumed
    by both dismiss_post_login_disclaimers() and wait_for_api_port()'s
    opportunistic sweep — closing the v0.5.0 gap where BYPASS_WARNING
    only took effect in one of the two paths.
    """

    def _call_with_env(self, value):
        env = dict(os.environ)
        if value is None:
            env.pop("BYPASS_WARNING", None)
        else:
            env["BYPASS_WARNING"] = value
        with patch.dict(os.environ, env, clear=True):
            return gc._resolve_safe_dismiss_buttons()

    def test_returns_tuple_not_set(self):
        result = self._call_with_env(None)
        self.assertIsInstance(result, tuple)

    def test_defaults_present_and_ordered(self):
        result = self._call_with_env(None)
        self.assertEqual(result, gc._DEFAULT_SAFE_DISMISS_BUTTONS)

    def test_bypass_warning_empty_returns_defaults(self):
        result = self._call_with_env("")
        self.assertEqual(result, gc._DEFAULT_SAFE_DISMISS_BUTTONS)

    def test_bypass_warning_single_value_appended_after_defaults(self):
        result = self._call_with_env("Continue")
        self.assertEqual(result[: len(gc._DEFAULT_SAFE_DISMISS_BUTTONS)],
                         gc._DEFAULT_SAFE_DISMISS_BUTTONS)
        self.assertEqual(result[-1], "Continue")

    def test_bypass_warning_comma_separated_preserves_order(self):
        result = self._call_with_env("Continue,Acknowledge Acknowledge,Foo")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue", "Acknowledge Acknowledge", "Foo"))

    def test_bypass_warning_semicolon_also_parsed(self):
        result = self._call_with_env("Continue;Foo;Bar")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue", "Foo", "Bar"))

    def test_bypass_warning_refuses_bare_ok(self):
        result = self._call_with_env("Continue,OK,Foo")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue", "Foo"))

    def test_bypass_warning_refuses_ok_case_insensitive(self):
        result = self._call_with_env("ok,Ok,OK,oK,Continue")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue",))

    def test_bypass_warning_dedupes_against_defaults(self):
        # "I Accept" is already in the defaults; repeating it should
        # not produce a duplicate entry.
        result = self._call_with_env("I Accept,Continue")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue",))
        self.assertEqual(
            result.count("I Accept"), 1,
            "defaults should not be duplicated when BYPASS_WARNING repeats them")

    def test_bypass_warning_dedupes_user_repeats(self):
        result = self._call_with_env("Continue,Continue,Continue")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue",))

    def test_bypass_warning_strips_whitespace(self):
        result = self._call_with_env("  Continue  ,  Foo  ")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue", "Foo"))

    def test_bypass_warning_ignores_empty_tokens(self):
        result = self._call_with_env("Continue,,,Foo,")
        extras = result[len(gc._DEFAULT_SAFE_DISMISS_BUTTONS):]
        self.assertEqual(extras, ("Continue", "Foo"))


class TestDismissLateDisclaimer(unittest.TestCase):
    """Issue #81: the monitor loop clicks a disclaimer that appeared after
    the post-login check, in paper mode only, from the same allowlist."""

    def setUp(self):
        self.clicks = []

    def _call(self, mode="paper", buttons=(), click_ok=True, list_error=None,
              allow=("I understand and accept", "Acknowledge")):
        listing = MagicMock(side_effect=list_error) if list_error else \
            MagicMock(return_value=(set(), set(buttons)))
        with patch.object(gc, "TRADING_MODE", mode), \
             patch.object(gc, "SAFE_DISMISS_BUTTONS", tuple(allow)), \
             patch.object(gc, "_late_disclaimer_clicks", self.clicks), \
             patch.object(gc, "_late_disclaimer_capped", False), \
             patch.object(gc, "agent_list", listing), \
             patch.object(gc, "agent_click_in_window", return_value=click_ok) as click, \
             self.assertLogs(gc.log, level="DEBUG") as logs:
            gc.log.debug("start")
            result = gc._dismiss_late_disclaimer()
        return result, listing, click, logs.output

    def test_paper_clicks_the_disclaimer_and_says_so(self):
        result, _, click, out = self._call(buttons={"I understand and accept"})
        self.assertEqual(result, "I understand and accept")
        # Any showing window; the agent skips hidden or disabled buttons.
        click.assert_called_once_with("", "I understand and accept", quiet=True)
        self.assertTrue(any("WARNING" in l and "after the post-login check" in l
                            for l in out))

    def test_allowlist_order_decides_and_one_click_per_pass(self):
        result, _, click, _ = self._call(
            buttons={"Acknowledge", "I understand and accept"})
        self.assertEqual(result, "I understand and accept")
        self.assertEqual(click.call_count, 1)

    def test_bypass_warning_entries_are_honoured(self):
        result, _, _, _ = self._call(buttons={"Got it"},
                                     allow=("I understand and accept", "Got it"))
        self.assertEqual(result, "Got it")

    def test_buttons_outside_the_allowlist_are_never_clicked(self):
        result, _, click, _ = self._call(buttons={"OK", "Cancel", "Log Out"})
        self.assertIsNone(result)
        click.assert_not_called()

    def test_live_mode_does_not_look(self):
        result, listing, click, _ = self._call(
            mode="live", buttons={"I understand and accept"})
        self.assertIsNone(result)
        listing.assert_not_called()
        click.assert_not_called()

    def test_agent_error_is_swallowed(self):
        result, _, click, _ = self._call(list_error=ConnectionRefusedError())
        self.assertIsNone(result)
        click.assert_not_called()

    def test_a_button_that_keeps_coming_back_is_left_after_three_clicks(self):
        clock = {"t": 1000.0}
        with patch.object(gc.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(gc, "TRADING_MODE", "paper"), \
             patch.object(gc, "SAFE_DISMISS_BUTTONS", ("Acknowledge",)), \
             patch.object(gc, "_late_disclaimer_clicks", self.clicks), \
             patch.object(gc, "_late_disclaimer_capped", False), \
             patch.object(gc, "agent_list",
                          return_value=(set(), {"Acknowledge"})), \
             patch.object(gc, "agent_click_in_window", return_value=True) as click, \
             self.assertLogs(gc.log, level="WARNING") as logs:
            results = []
            for _ in range(8):                 # 8 passes, 5 s apart
                results.append(gc._dismiss_late_disclaimer())
                clock["t"] += 5
            self.assertEqual(click.call_count, 3)
            self.assertEqual(sum("leaving it for the operator" in l
                                 for l in logs.output), 1)
            clock["t"] += gc._LATE_DISCLAIMER_WINDOW_SECONDS   # window passes
            self.assertEqual(gc._dismiss_late_disclaimer(), "Acknowledge")
        self.assertEqual(results[:3], ["Acknowledge"] * 3)
        self.assertEqual(results[3:], [None] * 5)

    def test_a_label_with_no_showing_button_is_passed_over(self):
        # "I Accept" is listed but hidden (the agent refuses the click); the
        # disclaimer on screen has the next label.
        with patch.object(gc, "TRADING_MODE", "paper"), \
             patch.object(gc, "SAFE_DISMISS_BUTTONS", ("I Accept", "Acknowledge")), \
             patch.object(gc, "_late_disclaimer_clicks", self.clicks), \
             patch.object(gc, "_late_disclaimer_capped", False), \
             patch.object(gc, "agent_list",
                          return_value=(set(), {"I Accept", "Acknowledge"})), \
             patch.object(gc, "agent_click_in_window",
                          side_effect=[False, True]) as click:
            self.assertEqual(gc._dismiss_late_disclaimer(), "Acknowledge")
        self.assertEqual([c.args[1] for c in click.call_args_list],
                         ["I Accept", "Acknowledge"])
        self.assertEqual(len(self.clicks), 1)

    def test_the_warning_names_the_button_that_was_clicked(self):
        # Not the first listed label, which here is one that isn't showing.
        with patch.object(gc, "TRADING_MODE", "paper"), \
             patch.object(gc, "SAFE_DISMISS_BUTTONS", ("I Accept", "Acknowledge")), \
             patch.object(gc, "_late_disclaimer_clicks", self.clicks), \
             patch.object(gc, "_late_disclaimer_capped", False), \
             patch.object(gc, "agent_list",
                          return_value=(set(), {"I Accept", "Acknowledge"})), \
             patch.object(gc, "agent_click_in_window",
                          side_effect=lambda title, btn, quiet: btn == "Acknowledge"), \
             self.assertLogs(gc.log, level="WARNING") as logs:
            for _ in range(4):
                gc._dismiss_late_disclaimer()
        left = [l for l in logs.output if "leaving it for the operator" in l]
        self.assertEqual(len(left), 1)
        self.assertIn("'Acknowledge' is still showing after 3 clicks in 10 min", left[0])

    def test_failed_click_is_not_reported_as_dismissed(self):
        result, _, _, out = self._call(buttons={"I understand and accept"},
                                       click_ok=False)
        self.assertIsNone(result)
        self.assertFalse(any("WARNING" in l for l in out))


class TestShutdownAlert(unittest.TestCase):
    """v0.5.2: shutdown() emits ALERT_SHUTDOWN with a documented format.

    The grep-contract in docs/OBSERVABILITY.md promises specific key
    names (mode=, signal=, graceful=, reason=) — if a refactor drops
    or renames any of them, external monitors break silently. These
    tests pin the format so that breakage fails CI instead of surfacing
    in prod."""

    def _run_shutdown(self, signum, proc_behavior="clean",
                      clean_logout_result=None, state=None):
        """Invoke shutdown() with side effects suppressed; return the
        list of log.info messages it emitted.

        proc_behavior:
          "absent" — GATEWAY_PROC is None (no JVM started yet)
          "exited" — JVM already exited (poll returns 0)
          "clean"  — terminate() + wait() succeed
          "stuck"  — wait() raises TimeoutExpired, kill() succeeds

        clean_logout_result: tuple (success, status, reason) controlling
        what ``_attempt_state_aware_clean_logout`` returns. Default
        forces the ``failed_unreachable`` path so tests exercise the
        SIGTERM fallback unless explicitly opting into the v0.5.6
        clean-logout behaviour.

        state: controller State to pin. Default ``State.MONITORING``
        preserves the v0.5.6 behaviour the original tests were written
        against; v0.5.9 state-aware tests pass an explicit earlier
        state to exercise the pre-MONITORING paths.
        """
        import subprocess
        info_calls = []

        class FakeProc:
            def __init__(self, behavior):
                self.behavior = behavior
                self.pid = 12345

            def poll(self):
                return 0 if self.behavior == "exited" else None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                if self.behavior == "stuck":
                    raise subprocess.TimeoutExpired(cmd="x", timeout=timeout)
                return 0

            def kill(self):
                pass

        if proc_behavior == "absent":
            fake_proc = None
        else:
            fake_proc = FakeProc(proc_behavior)

        if clean_logout_result is None:
            clean_logout_result = (
                False, "failed_unreachable",
                "test stub: force SIGTERM fallback")

        if state is None:
            state = gc.State.MONITORING

        with patch.object(gc, "GATEWAY_PROC", fake_proc), \
             patch.object(gc, "gateway_proc", fake_proc), \
             patch.object(gc, "_current_state", state), \
             patch.object(gc, "_attempt_state_aware_clean_logout",
                          return_value=clean_logout_result), \
             patch.object(gc, "READY_FILE", "/tmp/nonexistent-ready-file"), \
             patch.object(gc.log, "info",
                          side_effect=lambda msg: info_calls.append(msg)), \
             patch.object(gc.log, "warning"), \
             patch("os.unlink"), \
             patch("sys.exit") as fake_exit:
            gc.shutdown(signum, None)
            fake_exit.assert_called_once_with(0)
        return info_calls

    def _find_alert(self, info_calls):
        hits = [m for m in info_calls if m.startswith("ALERT_SHUTDOWN ")]
        self.assertEqual(
            len(hits), 1,
            f"expected exactly one ALERT_SHUTDOWN line, got {len(hits)}: {info_calls!r}")
        return hits[0]

    def test_sigterm_clean_shutdown_emits_graceful_true(self):
        import signal as _signal
        calls = self._run_shutdown(_signal.SIGTERM, proc_behavior="clean")
        alert = self._find_alert(calls)
        self.assertIn("signal=SIGTERM", alert)
        self.assertIn("graceful=true", alert)
        self.assertIn(f"mode={gc.TRADING_MODE}", alert)
        self.assertIn('reason="', alert)

    def test_sigint_clean_shutdown_emits_graceful_true(self):
        import signal as _signal
        calls = self._run_shutdown(_signal.SIGINT, proc_behavior="clean")
        alert = self._find_alert(calls)
        self.assertIn("signal=SIGINT", alert)
        self.assertIn("graceful=true", alert)

    def test_stuck_jvm_emits_graceful_false(self):
        import signal as _signal
        calls = self._run_shutdown(_signal.SIGTERM, proc_behavior="stuck")
        alert = self._find_alert(calls)
        self.assertIn("graceful=false", alert)
        self.assertIn("SIGKILL", alert,
                      "graceful=false reason should mention SIGKILL for operator grep-ability")

    def test_no_gateway_proc_still_emits_graceful_true(self):
        # Controller can get SIGTERM before Gateway ever launches
        # (e.g. immediate Docker stop during image boot). ALERT_SHUTDOWN
        # must still fire so monitors see the lifecycle event.
        import signal as _signal
        calls = self._run_shutdown(_signal.SIGTERM, proc_behavior="absent")
        alert = self._find_alert(calls)
        self.assertIn("graceful=true", alert)

    def test_alert_shape_has_documented_keys_in_order(self):
        import signal as _signal
        calls = self._run_shutdown(_signal.SIGTERM, proc_behavior="clean")
        alert = self._find_alert(calls)
        # Keys appear in the order docs/OBSERVABILITY.md advertises —
        # mode, signal, graceful, reason — so grep-based extractors
        # that assume positional order don't break silently.
        mode_idx = alert.index("mode=")
        signal_idx = alert.index("signal=")
        graceful_idx = alert.index("graceful=")
        reason_idx = alert.index('reason="')
        self.assertLess(mode_idx, signal_idx)
        self.assertLess(signal_idx, graceful_idx)
        self.assertLess(graceful_idx, reason_idx)

    def test_clean_logout_success_skips_sigterm(self):
        """v0.5.6: when clean UI logout succeeds, shutdown() emits
        ALERT_CLEAN_LOGOUT status=succeeded AND ALERT_SHUTDOWN with the
        'via clean UI logout' wording, and does NOT call proc.terminate.
        """
        import signal as _signal

        clean_result = (True, "succeeded",
                        "JVM exited cleanly within 15s of WINDOW_CLOSING")
        calls = self._run_shutdown(
            _signal.SIGTERM, proc_behavior="clean",
            clean_logout_result=clean_result)

        # ALERT_CLEAN_LOGOUT fires with status=succeeded.
        logout_hits = [m for m in calls if m.startswith("ALERT_CLEAN_LOGOUT ")]
        self.assertEqual(len(logout_hits), 1)
        self.assertIn("status=succeeded", logout_hits[0])
        self.assertIn(f"mode={gc.TRADING_MODE}", logout_hits[0])

        # ALERT_SHUTDOWN still fires (lifecycle signal), graceful=true,
        # reason attributes the exit to the clean UI logout.
        alert = self._find_alert(calls)
        self.assertIn("graceful=true", alert)
        self.assertIn("clean UI logout", alert)
        self.assertIn("WINDOW_CLOSING", alert)

    def test_clean_logout_failure_falls_back_to_sigterm(self):
        """v0.5.6: when clean UI logout fails (agent unreachable), shutdown()
        emits ALERT_CLEAN_LOGOUT status=failed_* and still fires the old
        SIGTERM path, so ALERT_SHUTDOWN graceful=true still appears."""
        import signal as _signal

        clean_result = (False, "failed_unreachable",
                        "agent CLOSE_WIN did not succeed")
        calls = self._run_shutdown(
            _signal.SIGTERM, proc_behavior="clean",
            clean_logout_result=clean_result)

        logout_hits = [m for m in calls if m.startswith("ALERT_CLEAN_LOGOUT ")]
        self.assertEqual(len(logout_hits), 1)
        self.assertIn("status=failed_unreachable", logout_hits[0])

        alert = self._find_alert(calls)
        # SIGTERM path ran because clean_logout returned failure; the
        # fake proc.wait() succeeds so graceful stays true and the
        # reason is the existing "exited cleanly within 15s" wording.
        self.assertIn("graceful=true", alert)
        self.assertIn("exited cleanly within 15s", alert)

    def test_clean_logout_timeout_then_sigkill_emits_graceful_false(self):
        """v0.5.6: clean-logout timeout → SIGTERM → still stuck → SIGKILL.
        This is the worst-case compound failure path: UI close didn't
        work AND SIGTERM didn't work. Must still produce a usable
        ALERT_SHUTDOWN with graceful=false so operators see it."""
        import signal as _signal

        clean_result = (False, "failed_timeout",
                        "JVM still alive 15s after WINDOW_CLOSING")
        calls = self._run_shutdown(
            _signal.SIGTERM, proc_behavior="stuck",
            clean_logout_result=clean_result)

        logout_hits = [m for m in calls if m.startswith("ALERT_CLEAN_LOGOUT ")]
        self.assertEqual(len(logout_hits), 1)
        self.assertIn("status=failed_timeout", logout_hits[0])

        alert = self._find_alert(calls)
        self.assertIn("graceful=false", alert)
        self.assertIn("SIGKILL", alert)


class TestStateAwareShutdown(unittest.TestCase):
    """v0.5.9: SIGTERM / SIGINT during pre-MONITORING states emits a
    distinct ALERT_CLEAN_LOGOUT status label instead of falling through
    to v0.5.6's ``failed_unreachable`` (which was misleading — the
    agent wasn't unreachable, the main window just didn't exist yet).

    The status-label contract:
      INIT/LAUNCHING/AGENT_WAIT/APP_DISCOVERY/LOGIN → safe_no_session
      POST_LOGIN                                   → zombie_slot_cannot_release
      TWO_FA                                       → cancelled_pending_2fa / failed_cancel_2fa
      DISCLAIMERS…MONITORING                       → v0.5.6 monitoring path
    """

    def _run_shutdown_in_state(self, state, proc_behavior="clean",
                               clean_logout_result=None):
        helper = TestShutdownAlert()
        import signal as _signal
        return helper._run_shutdown(
            _signal.SIGTERM,
            proc_behavior=proc_behavior,
            clean_logout_result=clean_logout_result,
            state=state,
        )

    def _get_clean_logout_line(self, calls):
        hits = [m for m in calls if m.startswith("ALERT_CLEAN_LOGOUT ")]
        self.assertEqual(
            len(hits), 1,
            f"expected exactly one ALERT_CLEAN_LOGOUT, got {len(hits)}: "
            f"{calls!r}")
        return hits[0]

    def test_init_state_emits_safe_no_session(self):
        calls = self._run_shutdown_in_state(gc.State.INIT)
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=safe_no_session", line)
        # The reason must record which state we were in so operators
        # can tell "no JVM yet" from "auth not yet clicked" in logs.
        self.assertIn("state=INIT", line)

    def test_launching_state_emits_safe_no_session(self):
        calls = self._run_shutdown_in_state(gc.State.LAUNCHING)
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=safe_no_session", line)
        self.assertIn("state=LAUNCHING", line)

    def test_agent_wait_state_emits_safe_no_session(self):
        calls = self._run_shutdown_in_state(gc.State.AGENT_WAIT)
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=safe_no_session", line)

    def test_app_discovery_state_emits_safe_no_session(self):
        calls = self._run_shutdown_in_state(gc.State.APP_DISCOVERY)
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=safe_no_session", line)

    def test_login_state_emits_safe_no_session(self):
        calls = self._run_shutdown_in_state(gc.State.LOGIN)
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=safe_no_session", line)

    def test_post_login_state_emits_zombie_slot_cannot_release(self):
        """POST_LOGIN is the honest label: we have a CCP slot in flight
        but Gateway has not yet shown a main window we can WINDOW_CLOSE.
        SIGTERM here strands the slot — monitoring needs to see that
        distinctly from 'safe' and from 'close attempted'."""
        calls = self._run_shutdown_in_state(gc.State.POST_LOGIN)
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=zombie_slot_cannot_release", line)
        self.assertIn("CCP slot in flight", line)
        self.assertIn("state=POST_LOGIN", line)

    def test_pre_auth_state_does_not_call_clean_logout(self):
        """Safe-no-session paths must skip _attempt_state_aware_clean_logout
        entirely — the v0.5.6 helper needs the main window which
        doesn't exist yet, so calling it would always return
        failed_unreachable and poison the grep pipeline."""
        called = []
        helper = TestShutdownAlert()
        import signal as _signal
        with patch.object(gc, "_attempt_state_aware_clean_logout",
                          side_effect=lambda _s: called.append("x") or (
                              False, "failed_unreachable", "")):
            helper._run_shutdown(
                _signal.SIGTERM, proc_behavior="clean",
                state=gc.State.INIT,
            )
        self.assertEqual(
            called, [],
            "_attempt_state_aware_clean_logout must not be called in "
            "INIT state")

    def test_monitoring_state_still_uses_v056_clean_logout(self):
        """MONITORING must delegate to _attempt_state_aware_clean_logout
        (which under the hood calls the v0.5.6 helper). This is the
        unchanged happy path from v0.5.6."""
        clean_result = (True, "succeeded",
                        "JVM exited cleanly within 15s of WINDOW_CLOSING")
        calls = self._run_shutdown_in_state(
            gc.State.MONITORING,
            clean_logout_result=clean_result,
        )
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=succeeded", line)

    def test_no_gateway_proc_emits_safe_no_session_regardless_of_state(self):
        """If GATEWAY_PROC is None, there's no JVM to close; the correct
        status is safe_no_session no matter what state the controller
        was notionally in. Covers the 'SIGTERM before launch_gateway'
        race as well as the already-exited case."""
        calls = self._run_shutdown_in_state(
            gc.State.MONITORING, proc_behavior="absent")
        line = self._get_clean_logout_line(calls)
        self.assertIn("status=safe_no_session", line)


class TestClassifyShutdownForState(unittest.TestCase):
    """v0.5.9: pure-logic mapping from State → (attempt_close, status,
    reason). Split out so the decision table is testable without
    running the signal handler."""

    def test_pre_auth_states_skip_close_attempt(self):
        for state in (gc.State.INIT, gc.State.LAUNCHING,
                      gc.State.AGENT_WAIT, gc.State.APP_DISCOVERY,
                      gc.State.LOGIN):
            attempt, status, _reason = gc._classify_shutdown_for_state(state)
            self.assertFalse(
                attempt,
                f"{state.value}: should NOT attempt clean logout "
                "(no slot held, no UI to close)")
            self.assertEqual(status, "safe_no_session")

    def test_post_login_does_not_attempt_but_flags_zombie(self):
        attempt, status, reason = gc._classify_shutdown_for_state(
            gc.State.POST_LOGIN)
        self.assertFalse(attempt)
        self.assertEqual(status, "zombie_slot_cannot_release")
        self.assertIn("CCP slot in flight", reason)

    def test_two_fa_attempts_close_with_cancellation_label(self):
        attempt, status, _reason = gc._classify_shutdown_for_state(
            gc.State.TWO_FA)
        self.assertTrue(attempt)
        self.assertEqual(status, "cancelled_pending_2fa")

    def test_monitoring_family_attempts_close(self):
        for state in (gc.State.DISCLAIMERS, gc.State.API_WAIT,
                      gc.State.CONFIG, gc.State.READY,
                      gc.State.COMMAND_SERVER, gc.State.MONITORING):
            attempt, _status, _reason = gc._classify_shutdown_for_state(state)
            self.assertTrue(
                attempt,
                f"{state.value}: should attempt clean logout "
                "(main window rendered; WINDOW_CLOSING can land)")


class TestAttemptStateAwareCleanLogout(unittest.TestCase):
    """v0.5.9: TWO_FA path closes the 2FA dialog via the agent before
    relying on the v0.5.6 main-window close. The status labels
    cancelled_pending_2fa / failed_cancel_2fa are part of the
    ALERT_CLEAN_LOGOUT grep-contract."""

    def _fake_proc(self, poll_returns):
        class FakeProc:
            def __init__(self, values):
                self._values = list(values)
                self.pid = 12345

            def poll(self):
                if len(self._values) > 1:
                    return self._values.pop(0)
                return self._values[0]
        return FakeProc(poll_returns)

    def test_two_fa_success_cancels_pending_auth(self):
        """Agent closes the 2FA dialog and JVM exits → cancelled_pending_2fa."""
        proc = self._fake_proc([None, 0])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_CLEAN_LOGOUT_TIMEOUT_SECONDS", 5), \
             patch.object(gc, "agent_close_window",
                          return_value=True) as close:
            success, status, reason = gc._attempt_state_aware_clean_logout(
                gc.State.TWO_FA)
        self.assertTrue(success)
        self.assertEqual(status, "cancelled_pending_2fa")
        self.assertIn("2FA dialog closed", reason)
        close.assert_called_once_with("Second Factor")

    def test_two_fa_agent_rejects_returns_failed_cancel(self):
        proc = self._fake_proc([None])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "agent_close_window", return_value=False):
            success, status, reason = gc._attempt_state_aware_clean_logout(
                gc.State.TWO_FA)
        self.assertFalse(success)
        self.assertEqual(status, "failed_cancel_2fa")
        self.assertIn("falling back to SIGTERM", reason)

    def test_two_fa_timeout_returns_failed_cancel(self):
        """Agent accepts but JVM stays alive → failed_cancel_2fa, not
        the v0.5.6 failed_timeout (distinct grep label)."""
        proc = self._fake_proc([None])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_CLEAN_LOGOUT_TIMEOUT_SECONDS", 1), \
             patch.object(gc, "agent_close_window", return_value=True):
            success, status, _ = gc._attempt_state_aware_clean_logout(
                gc.State.TWO_FA)
        self.assertFalse(success)
        self.assertEqual(status, "failed_cancel_2fa")

    def test_two_fa_jvm_already_exited(self):
        """Same race semantics as v0.5.6: if JVM exits between outer
        check and here, report success without dispatching CLOSE_WIN."""
        proc = self._fake_proc([0])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "agent_close_window") as close:
            success, status, _ = gc._attempt_state_aware_clean_logout(
                gc.State.TWO_FA)
        self.assertTrue(success)
        self.assertEqual(status, "cancelled_pending_2fa")
        close.assert_not_called()

    def test_monitoring_delegates_to_v056_helper(self):
        """Non-TWO_FA states should just delegate to _attempt_clean_logout
        unchanged — no behaviour change for the v0.5.6 happy path."""
        expected = (True, "succeeded", "JVM exited cleanly within 15s")
        with patch.object(gc, "_attempt_clean_logout",
                          return_value=expected) as inner:
            result = gc._attempt_state_aware_clean_logout(
                gc.State.MONITORING)
        self.assertEqual(result, expected)
        inner.assert_called_once_with()


class TestAttemptCleanLogout(unittest.TestCase):
    """v0.5.6: _attempt_clean_logout drives the UI-level close path
    instead of relying on JVM shutdown hooks. The three status values
    (succeeded / failed_unreachable / failed_timeout) are part of the
    ALERT_CLEAN_LOGOUT grep-contract, so the tests pin the mapping
    from agent behaviour → status."""

    def _fake_proc(self, poll_returns):
        """Return a FakeProc whose poll() walks a list of return values
        (one per call). Once exhausted, stays at the last value."""
        class FakeProc:
            def __init__(self, values):
                self._values = list(values)
                self.pid = 12345

            def poll(self):
                if len(self._values) > 1:
                    return self._values.pop(0)
                return self._values[0]
        return FakeProc(poll_returns)

    def test_succeeded_when_jvm_exits_within_timeout(self):
        """Agent accepts CLOSE_WIN, JVM exits on the second poll."""
        proc = self._fake_proc([None, None, 0])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "agent_close_window", return_value=True):
            success, status, reason = gc._attempt_clean_logout(timeout_seconds=5)
        self.assertTrue(success)
        self.assertEqual(status, "succeeded")
        self.assertIn("exited cleanly", reason)

    def test_failed_unreachable_when_agent_rejects(self):
        """Agent CLOSE_WIN returns False (socket missing, EDT stalled
        before we could post). No polling wait — we bail immediately so
        caller can SIGTERM promptly."""
        proc = self._fake_proc([None])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "agent_close_window", return_value=False):
            success, status, reason = gc._attempt_clean_logout(timeout_seconds=5)
        self.assertFalse(success)
        self.assertEqual(status, "failed_unreachable")
        self.assertIn("falling back to SIGTERM", reason)

    def test_failed_timeout_when_jvm_stays_alive(self):
        """Agent accepts CLOSE_WIN but JVM never exits — WindowListener
        is stalled. Caller falls back to SIGTERM."""
        proc = self._fake_proc([None])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "agent_close_window", return_value=True):
            success, status, reason = gc._attempt_clean_logout(timeout_seconds=1)
        self.assertFalse(success)
        self.assertEqual(status, "failed_timeout")
        self.assertIn("still alive", reason)

    def test_jvm_already_exited_reports_succeeded_without_agent_call(self):
        """If the JVM exited on its own between the outer check and
        here, we report success without dispatching CLOSE_WIN."""
        proc = self._fake_proc([0])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "agent_close_window") as fake_close:
            success, status, reason = gc._attempt_clean_logout(timeout_seconds=5)
        self.assertTrue(success)
        self.assertEqual(status, "succeeded")
        self.assertIn("already exited", reason)
        fake_close.assert_not_called()

    def test_timeout_respects_env_default(self):
        """When timeout_seconds is None, uses _CLEAN_LOGOUT_TIMEOUT_SECONDS."""
        proc = self._fake_proc([None])
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_CLEAN_LOGOUT_TIMEOUT_SECONDS", 1), \
             patch.object(gc, "agent_close_window", return_value=True):
            success, status, _ = gc._attempt_clean_logout()
        self.assertFalse(success)
        self.assertEqual(status, "failed_timeout")


class TestAdaptiveCooldown(unittest.TestCase):
    """v0.5.5: CCP long cool-down scales with restart-attempt index.

    Pins the scaling curve so a refactor can't silently revert to the
    fixed-duration behaviour. That fixed 1200s was enough for IBKR's
    rate limiter but not long enough to outlast a stranded session slot
    from a prior unclean teardown — the root cause of the persistent
    lockout pattern (see memory/project_ccp_concurrent_session.md).
    """

    def test_attempt_1_returns_base(self):
        self.assertEqual(gc._compute_adaptive_cooldown(1, 1200, 1.5, 3600), 1200)

    def test_attempt_2_scales_by_multiplier(self):
        self.assertEqual(gc._compute_adaptive_cooldown(2, 1200, 1.5, 3600), 1800)

    def test_attempt_3_scales_again(self):
        self.assertEqual(gc._compute_adaptive_cooldown(3, 1200, 1.5, 3600), 2700)

    def test_caps_at_max(self):
        # 1200 * 1.5^10 = ~69k, clamped to 3600.
        self.assertEqual(gc._compute_adaptive_cooldown(11, 1200, 1.5, 3600), 3600)

    def test_multiplier_1_restores_legacy_fixed_behaviour(self):
        # Opt-out env for operators who prefer the pre-v0.5.5 curve.
        for attempt in range(1, 6):
            self.assertEqual(
                gc._compute_adaptive_cooldown(attempt, 1200, 1.0, 3600),
                1200,
                f"attempt={attempt} with mult=1.0 should stay at base")

    def test_nonpositive_attempt_treated_as_base(self):
        # Defensive: the docstring promises attempt <= 0 == 1.
        self.assertEqual(gc._compute_adaptive_cooldown(0, 1200, 1.5, 3600), 1200)
        self.assertEqual(gc._compute_adaptive_cooldown(-3, 1200, 1.5, 3600), 1200)

    def test_return_is_int(self):
        # time.sleep accepts float, but the log line reads better with an
        # int and operators grep on round-number durations.
        self.assertIsInstance(gc._compute_adaptive_cooldown(2, 1200, 1.5, 3600), int)


class TestUncleanShutdownAlert(unittest.TestCase):
    """v0.5.5: _teardown_jvm_for_restart() emits ALERT_JVM_UNCLEAN_SHUTDOWN
    when SIGKILL is required, so operators can see when a restart likely
    stranded an IBKR session slot."""

    class _FakeProc:
        def __init__(self, behavior):
            self.behavior = behavior  # "clean" | "stuck" | "terminate_raises"
            self.pid = 12345
            self._killed = False

        def poll(self):
            return None  # alive at teardown entry

        def terminate(self):
            if self.behavior == "terminate_raises":
                raise OSError("simulated terminate failure")

        def wait(self, timeout=None):
            if self.behavior == "stuck" and not self._killed:
                import subprocess
                raise subprocess.TimeoutExpired(cmd="x", timeout=timeout)
            return 0

        def kill(self):
            self._killed = True

    def _run_teardown(self, behavior, clean_logout_result=None):
        """Run _teardown_jvm_for_restart with a FakeProc of ``behavior``.

        ``clean_logout_result`` defaults to failure so the existing SIGTERM
        path is exercised; override to test the v0.5.6 success path."""
        if clean_logout_result is None:
            clean_logout_result = (
                False, "failed_unreachable",
                "test stub: force SIGTERM fallback")
        warning_calls = []
        info_calls = []
        fake = self._FakeProc(behavior)
        with patch.object(gc, "GATEWAY_PROC", fake), \
             patch.object(gc, "_attempt_clean_logout",
                          return_value=clean_logout_result), \
             patch.object(gc.log, "warning",
                          side_effect=lambda msg: warning_calls.append(msg)), \
             patch.object(gc.log, "info",
                          side_effect=lambda msg: info_calls.append(msg)), \
             patch.object(gc.log, "error"), \
             patch("os.unlink"):
            gc._teardown_jvm_for_restart()
        return warning_calls, info_calls

    def test_clean_teardown_does_not_emit_alert(self):
        warnings, _ = self._run_teardown("clean")
        alerts = [w for w in warnings if "ALERT_JVM_UNCLEAN_SHUTDOWN" in w]
        self.assertEqual(
            alerts, [],
            f"clean teardown should not emit ALERT_JVM_UNCLEAN_SHUTDOWN, got {warnings!r}")

    def test_sigkill_required_emits_alert(self):
        warnings, _ = self._run_teardown("stuck")
        alerts = [w for w in warnings if "ALERT_JVM_UNCLEAN_SHUTDOWN" in w]
        self.assertEqual(len(alerts), 1,
                         f"expected exactly one ALERT_JVM_UNCLEAN_SHUTDOWN, got {warnings!r}")
        alert = alerts[0]
        # Grep-contract pins:
        self.assertIn(f"mode={gc.TRADING_MODE}", alert)
        self.assertIn("pid=12345", alert)
        self.assertIn('reason="', alert)
        self.assertIn("SIGKILL", alert,
                      "reason should mention SIGKILL for operator grep")
        self.assertIn('implication="', alert,
                      "implication= field documents the suspected consequence")

    def test_terminate_exception_emits_alert(self):
        # Defensive path: if terminate() itself raises, the teardown
        # log captures it AND we still emit the ALERT so the stranded
        # session hypothesis is visible in the log trail.
        warnings, _ = self._run_teardown("terminate_raises")
        alerts = [w for w in warnings if "ALERT_JVM_UNCLEAN_SHUTDOWN" in w]
        self.assertEqual(len(alerts), 1)
        self.assertIn("OSError", alerts[0])

    def test_clean_logout_success_skips_sigterm_path(self):
        """v0.5.6: when clean logout succeeds, teardown emits
        ALERT_CLEAN_LOGOUT status=succeeded and does NOT emit
        ALERT_JVM_UNCLEAN_SHUTDOWN, even if the FakeProc is configured
        to be stuck — because terminate() is never called."""
        clean_result = (True, "succeeded",
                        "JVM exited cleanly within 15s of WINDOW_CLOSING")
        warnings, info = self._run_teardown(
            "stuck", clean_logout_result=clean_result)
        unclean_alerts = [w for w in warnings if "ALERT_JVM_UNCLEAN_SHUTDOWN" in w]
        self.assertEqual(
            unclean_alerts, [],
            f"clean logout success should skip SIGTERM entirely, got {warnings!r}")
        logout_alerts = [m for m in info if m.startswith("ALERT_CLEAN_LOGOUT ")]
        self.assertEqual(len(logout_alerts), 1)
        self.assertIn("status=succeeded", logout_alerts[0])
        self.assertIn(f"mode={gc.TRADING_MODE}", logout_alerts[0])
        self.assertIn("pid=12345", logout_alerts[0])

    def test_clean_logout_failure_emits_alert_and_falls_through(self):
        """v0.5.6: clean logout failure emits ALERT_CLEAN_LOGOUT status=
        failed_* AND continues to the SIGTERM path. With a stuck JVM,
        both ALERT_CLEAN_LOGOUT and ALERT_JVM_UNCLEAN_SHUTDOWN should
        appear — showing operators the full compound-failure picture."""
        clean_result = (False, "failed_timeout",
                        "JVM still alive 15s after WINDOW_CLOSING")
        warnings, info = self._run_teardown(
            "stuck", clean_logout_result=clean_result)
        logout_alerts = [m for m in info if m.startswith("ALERT_CLEAN_LOGOUT ")]
        unclean_alerts = [w for w in warnings if "ALERT_JVM_UNCLEAN_SHUTDOWN" in w]
        self.assertEqual(len(logout_alerts), 1)
        self.assertIn("status=failed_timeout", logout_alerts[0])
        self.assertEqual(len(unclean_alerts), 1,
                         "SIGTERM fallback still runs on clean-logout failure")


class TestIBKRMaintenanceWindow(unittest.TestCase):
    """v0.5.10: IBKR's daily server-side maintenance window (published
    23:45-00:15 ET) forcibly shuts down every Gateway session with exit
    code 0. Our recovery logic detects the window (widened to 23:30-00:30
    ET for safety) via wallclock and delays re-auth so IBKR's auth server
    can finish draining the prior session before we try again.

    These tests confirm the window predicate is correct across the
    boundary — including the midnight cross (t >= 23:30 OR t < 00:30) —
    so both the cold-start guard and the mid-run code-0 recovery path
    behave consistently.
    """

    def _et(self, hour, minute=0):
        """Build a tz-aware datetime at hour:minute America/New_York on
        an arbitrary date. Date choice is immaterial — the predicate
        only reads the time-of-day component."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime(2026, 4, 21, hour, minute,
                        tzinfo=ZoneInfo("America/New_York"))

    def test_at_23_30_is_in_window_lower_boundary(self):
        self.assertTrue(gc._is_ibkr_maintenance_window(self._et(23, 30)))

    def test_at_23_29_is_outside_window(self):
        self.assertFalse(gc._is_ibkr_maintenance_window(self._et(23, 29)))

    def test_at_23_46_is_in_window_matches_incident(self):
        # 2026-04-20/21 incident: JVM exited code 0 at 23:45 ET and
        # re-auth'd 8s later → CCP LOCKOUT. This is the canonical case.
        self.assertTrue(gc._is_ibkr_maintenance_window(self._et(23, 46)))

    def test_at_00_00_is_in_window_crosses_midnight(self):
        self.assertTrue(gc._is_ibkr_maintenance_window(self._et(0, 0)))

    def test_ibkr_published_resets_are_covered(self):
        # IBKR's system status page, checked 2026-10-03: North America
        # resets 00:15-01:45 ET Sunday-Friday and 00:00-02:00 ET Saturday.
        # The old window ended at 00:30 and missed most of both.
        for h, m in ((0, 15), (0, 30), (1, 0), (1, 45), (1, 59)):
            self.assertTrue(gc._is_ibkr_maintenance_window(self._et(h, m)),
                            f"{h:02d}:{m:02d} ET is inside IBKR's reset")

    def test_at_02_00_is_outside_window_upper_boundary_exclusive(self):
        self.assertFalse(gc._is_ibkr_maintenance_window(self._et(2, 0)))

    def _windows(self, raw, tz=""):
        with patch.dict(os.environ, {"IBKR_RESET_WINDOWS": raw,
                                     "IBKR_RESET_TZ": tz}):
            return gc._reset_windows_from_env()

    def test_a_window_that_does_not_cross_midnight(self):
        # A Europe-hosted account: 06:25-07:45 CET.
        windows, tz = self._windows("06:25-07:45", "Europe/Berlin")
        self.assertEqual(tz, "Europe/Berlin")
        with patch.object(gc, "_RESET_WINDOWS", windows):
            self.assertTrue(gc._is_ibkr_maintenance_window(self._et(7, 0)))
            self.assertFalse(gc._is_ibkr_maintenance_window(self._et(8, 0)))
            self.assertFalse(gc._is_ibkr_maintenance_window(self._et(0, 0)))

    def test_several_windows(self):
        # APAC publishes two resets a day.
        windows, _ = self._windows("04:45-06:05, 20:15-21:15", "Asia/Hong_Kong")
        with patch.object(gc, "_RESET_WINDOWS", windows):
            self.assertTrue(gc._is_ibkr_maintenance_window(self._et(5, 0)))
            self.assertTrue(gc._is_ibkr_maintenance_window(self._et(20, 30)))
            self.assertFalse(gc._is_ibkr_maintenance_window(self._et(12, 0)))

    def test_a_typo_falls_back_instead_of_disabling_the_guard(self):
        with _capture_controller_errors():
            windows, tz = self._windows("23:30 to 02:00")
        self.assertEqual(tz, "America/New_York")
        with patch.object(gc, "_RESET_WINDOWS", windows):
            self.assertTrue(gc._is_ibkr_maintenance_window(self._et(1, 0)))

    def test_at_noon_is_outside_window(self):
        self.assertFalse(gc._is_ibkr_maintenance_window(self._et(12, 0)))

    def test_at_evening_is_outside_window(self):
        self.assertFalse(gc._is_ibkr_maintenance_window(self._et(18, 0)))


class TestMaintenanceRecoveryDelay(unittest.TestCase):
    """v0.5.10: the delay itself is the mitigation. Verify the default
    duration, env-var-driven override (via the module-level constant),
    and that the delay helper emits the stable ALERT token so operators
    can distinguish this benign delay from a real CCP cascade."""

    def test_default_is_480_seconds_eight_minutes(self):
        self.assertEqual(gc._CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS_DEFAULT, 480)

    def test_apply_delay_sleeps_configured_duration(self):
        with patch("gateway_controller.time.sleep") as mock_sleep:
            gc._apply_maintenance_recovery_delay("test reason")
        mock_sleep.assert_called_once_with(
            gc._CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS)

    def test_apply_delay_emits_alert_token_with_fields(self):
        with self.assertLogs("controller", level="INFO") as cm:
            with patch("gateway_controller.time.sleep"):
                gc._apply_maintenance_recovery_delay("code-0 in window")
        combined = "\n".join(cm.output)
        self.assertIn("ALERT_IBKR_MAINTENANCE_RECOVERY", combined)
        self.assertIn(
            f"delay_seconds={gc._CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS}",
            combined)
        self.assertIn(f"mode={gc.TRADING_MODE}", combined)
        self.assertIn('reason="code-0 in window"', combined)


class TestRecoverJvmMaintenanceGuard(unittest.TestCase):
    """v0.5.10: ``_recover_jvm_or_escalate`` must call the delay helper
    BEFORE attempting the fast restart when ``exit_code == 0`` and we're
    inside the maintenance window. At any other time (non-zero exit, or
    code 0 outside the window) the guard must not fire — code-0 exits
    outside the window are typically IBKR session kicks or auto-logoffs
    and benefit from the fast-restart path.

    We patch ``do_restart_in_place`` to return True so the function
    returns on the happy path without needing to construct a full JVM
    recovery environment.
    """

    def setUp(self):
        # These test the v0.5.10 guard, not issue #23 adoption. Without
        # this patch each one runs the real adoption path first and pays
        # its full detection budget (grace + socket probe) on a host that
        # has neither a restarter.log nor an agent socket.
        p = patch.object(gc, "_adopt_self_restarted_gateway",
                         return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_code_0_in_window_calls_delay_before_restart(self):
        call_order = []
        with patch("gateway_controller._is_ibkr_maintenance_window",
                   return_value=True), \
             patch("gateway_controller._apply_maintenance_recovery_delay",
                   side_effect=lambda r: call_order.append("delay")) as mock_delay, \
             patch("gateway_controller.do_restart_in_place",
                   side_effect=lambda: (call_order.append("restart"), True)[1]):
            result = gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0)
        self.assertTrue(result)
        self.assertEqual(call_order, ["delay", "restart"])
        mock_delay.assert_called_once()

    def test_code_0_outside_window_skips_delay(self):
        with patch("gateway_controller._is_ibkr_maintenance_window",
                   return_value=False), \
             patch("gateway_controller._apply_maintenance_recovery_delay") as mock_delay, \
             patch("gateway_controller.do_restart_in_place",
                   return_value=True):
            gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0)
        mock_delay.assert_not_called()

    def test_non_zero_exit_skips_delay_even_in_window(self):
        # Non-zero exit codes are crashes, not IBKR cooperative
        # shutdowns. Even if the wallclock happens to fall inside the
        # maintenance window, the guard must not apply — fast restart
        # is still the right response.
        with patch("gateway_controller._is_ibkr_maintenance_window",
                   return_value=True), \
             patch("gateway_controller._apply_maintenance_recovery_delay") as mock_delay, \
             patch("gateway_controller.do_restart_in_place",
                   return_value=True):
            gc._recover_jvm_or_escalate(
                "JVM exited with code 143", exit_code=143)
        mock_delay.assert_not_called()

    def test_no_exit_code_preserves_pre_v0_5_10_behaviour(self):
        # Callers that don't pass exit_code (none exist in the current
        # code base but the kwarg defaults to None for future-proofing)
        # should never trigger the guard. Equivalent to "we don't know
        # if this was a maintenance exit, so don't delay".
        with patch("gateway_controller._is_ibkr_maintenance_window",
                   return_value=True), \
             patch("gateway_controller._apply_maintenance_recovery_delay") as mock_delay, \
             patch("gateway_controller.do_restart_in_place",
                   return_value=True):
            gc._recover_jvm_or_escalate("unspecified")
        mock_delay.assert_not_called()


class TestResolveTwofaDevice(unittest.TestCase):
    def test_explicit_wins(self):
        self.assertEqual(gc._resolve_twofa_device("IB Key", True), "IB Key")
        self.assertEqual(
            gc._resolve_twofa_device("  Mobile Authenticator app  ", False),
            "Mobile Authenticator app")

    def test_default_totp(self):
        self.assertEqual(gc._resolve_twofa_device("", True),
                         "Mobile Authenticator app")
        self.assertEqual(gc._resolve_twofa_device(None, True),
                         "Mobile Authenticator app")

    def test_default_non_totp(self):
        self.assertEqual(gc._resolve_twofa_device("", False), "IB Key")
        self.assertEqual(gc._resolve_twofa_device("   ", False), "IB Key")


class TestTwofaRequestedMethod(unittest.TestCase):
    def test_finds_enter_method_code_label(self):
        labels = [("Second Factor Authentication", "Some heading"),
                  ("Second Factor Authentication", "Enter Mobile Authenticator app code")]
        self.assertEqual(gc._twofa_requested_method(labels),
                         "Enter Mobile Authenticator app code")

    def test_none_when_no_prompt(self):
        labels = [("Second Factor Authentication", "Please authenticate"),
                  ("Second Factor Authentication", "OK")]
        self.assertIsNone(gc._twofa_requested_method(labels))

    def test_none_on_empty(self):
        self.assertIsNone(gc._twofa_requested_method([]))

    def test_window_scoped_extraction_from_full_label_set(self):
        # Regression for v0.7.0-rc1: agent_labels() returns labels from
        # ALL windows; we must scope by window TITLE (not by passing a
        # title substring to agent_labels, which filters by label text
        # and silently dropped the prompt). Given the realistic full set,
        # window-scoping must still find the 2FA prompt.
        full = [
            ("IBKR Gateway", "Connecting to server"),
            ("IBKR Gateway", "Account"),
            ("Second Factor Authentication", "Enter Mobile Authenticator app code"),
            ("Second Factor Authentication", "OK"),
        ]
        self.assertEqual(
            gc._twofa_requested_method(full, window_substr="Second Factor"),
            "Enter Mobile Authenticator app code")

    def test_window_scope_excludes_other_windows(self):
        # An "Enter ... code" label in some OTHER window must not be
        # picked when scoping to the 2FA window.
        labels = [("Some Other Dialog", "Enter card code")]
        self.assertIsNone(
            gc._twofa_requested_method(labels, window_substr="Second Factor"))


class TestTwofaMethodMismatch(unittest.TestCase):
    def test_match_is_not_mismatch(self):
        self.assertFalse(gc._twofa_method_mismatch(
            "Enter Mobile Authenticator app code", "Mobile Authenticator app"))

    def test_positive_mismatch(self):
        # Dialog wants IB Key, we can only do Mobile Authenticator (TOTP).
        self.assertTrue(gc._twofa_method_mismatch(
            "Enter IB Key code", "Mobile Authenticator app"))

    def test_lenient_when_no_prompt(self):
        # Unknown/absent prompt → never block (no regression for
        # single-method or unrecognized dialogs).
        self.assertFalse(gc._twofa_method_mismatch(None, "Mobile Authenticator app"))
        self.assertFalse(gc._twofa_method_mismatch("", "Mobile Authenticator app"))

    def test_lenient_when_no_desired(self):
        self.assertFalse(gc._twofa_method_mismatch("Enter IB Key code", ""))

    def test_head_token_match(self):
        # Env value slightly differs from the dialog wording but the
        # distinctive head token ("mobile authenticator") still matches.
        self.assertFalse(gc._twofa_method_mismatch(
            "Enter Mobile Authenticator app code", "Mobile Authenticator"))


class TestTwofaSelectorPresent(unittest.TestCase):
    # Dumps modeled on the agent's real WINDOW output for the two
    # account-dependent shapes of the Second Factor dialog (issue #20
    # ground truth; harness-verified 2026-08-14).

    SELECTOR_DUMP = (
        "OK\n"
        "=== window=Second Factor Authentication type=JDialog modal=true ===\n"
        "JDialog accName=\"Second Factor Authentication\"\n"
        "  JRootPane\n"
        "    JPanel\n"
        "      JTextArea text=\"Select second factor device\"\n"
        "      JScrollPane\n"
        "        JViewport\n"
        "          JList\n"
        "      JPanel\n"
        "        JButton text=\"OK\"\n"
        "        JButton text=\"Cancel\"\n"
        "        JButton text=\"Help\"\n"
        "END\n"
    )

    LINK_DUMP = (
        "=== window=Second Factor Authentication type=JDialog modal=true ===\n"
        "JDialog accName=\"Second Factor Authentication\"\n"
        "  JRootPane\n"
        "    JPanel\n"
        "      JLabel text=\"Enter Mobile Authenticator app code\"\n"
        "      JTextField\n"
        "      JLabel text=\"Change input method\" hidden\n"
        "      JButton text=\"OK\"\n"
        "      JButton text=\"Cancel\"\n"
    )

    def test_detects_selector_variant(self):
        self.assertTrue(gc._twofa_selector_present(self.SELECTOR_DUMP))

    def test_link_variant_is_not_selector(self):
        # The pre-defaulted code dialog (issue #7 spike shape) must NOT
        # trigger the selector path — it goes straight to the v0.7.0
        # method-prompt check.
        self.assertFalse(gc._twofa_selector_present(self.LINK_DUMP))

    def test_agent_error_paths_are_lenient(self):
        # agent_window() returns "" on socket errors; never treat that
        # as a selector.
        self.assertFalse(gc._twofa_selector_present(""))
        self.assertFalse(gc._twofa_selector_present(None))


class TestHandle2faSelectorFlow(unittest.TestCase):
    """Orchestration tests for handle_2fa's device-selector path
    (#20/#21), with every agent_* wrapper stubbed at the module
    boundary and time.sleep no-op'd. The scenarios mirror the
    mock-dialog harness runs that validated the merge (2026-08-14):
    switch rejected server-side → dedicated ALERT reason; switch
    accepted → full selector → code-entry → TOTP flow; no selector →
    the v0.7.0 flow untouched (leniency invariant).
    """

    TWOFA_WINDOWS = [("JDialog", "Second Factor Authentication", True)]
    PROMPT_LABELS = [("Second Factor Authentication",
                      "Enter Mobile Authenticator app code")]

    def _run(self, *, window_dump, labels, jlist_ok=True):
        """Drive handle_2fa with a canned dialog shape. Returns
        (result, mocks dict, captured ERROR log lines)."""
        mocks = {}
        with patch.object(gc, "TOTP_SECRET", "JBSWY3DPEHPK3PXP"), \
             patch.object(gc, "is_api_port_open", return_value=False), \
             patch.object(gc, "agent_windows",
                          return_value=self.TWOFA_WINDOWS), \
             patch.object(gc, "agent_window",
                          return_value=window_dump), \
             patch.object(gc, "agent_labels", return_value=labels), \
             patch.object(gc, "agent_jlist_select",
                          return_value=jlist_ok) as jls, \
             patch.object(gc, "agent_settext_in_window",
                          return_value=True) as stw, \
             patch.object(gc, "agent_click_in_window",
                          return_value=True) as cw, \
             patch.object(gc, "generate_totp", return_value="123456"), \
             patch.object(gc.time, "sleep"):
            mocks["jlist"] = jls
            mocks["settext"] = stw
            mocks["click"] = cw
            with _capture_controller_errors() as errors:
                result = gc.handle_2fa(None)
        return result, mocks, errors

    def test_the_2fa_wait_records_a_closed_existing_session_prompt(self):
        gc._existing_session_continued_this_jvm = True
        gc._existing_session_closed_after_continue = False
        self.addCleanup(setattr, gc, "_existing_session_continued_this_jvm", False)
        self.addCleanup(setattr, gc, "_existing_session_closed_after_continue", False)
        self._run(window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP, labels=[])
        self.assertTrue(gc._existing_session_closed_after_continue)

    def test_switch_rejected_fails_with_dedicated_reason(self):
        # Selector detected, selection + OK succeed, but no
        # "Enter <method> code" prompt ever appears (IBKR rejected the
        # switch server-side). Must fail loud with the dedicated
        # reason, and must NOT attempt to type the code.
        result, mocks, errors = self._run(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=[])
        self.assertFalse(result)
        self.assertTrue(any(
            'reason="2FA device switch produced no code-entry dialog"'
            in line for line in errors),
            f"dedicated ALERT reason missing from: {errors}")
        mocks["jlist"].assert_called_once_with(
            "Second Factor", "Mobile Authenticator app")
        mocks["settext"].assert_not_called()

    KICKED_WINDOWS = [("aw", "Attempt 2: Authenticating...", False),
                      ("aw", "IBKR Gateway", False),
                      ("bg", "Re-login is required", True)]

    def _run_kicked(self, *, kicked):
        """Selector accepted, no code prompt, and after the selection the
        windows are either the #37 kicked-session set (Re-login modal) or
        an unremarkable set. Returns the captured ERROR lines."""
        state = {"selected": False}

        def windows():
            if state["selected"]:
                return (self.KICKED_WINDOWS if kicked
                        else [("aw", "IBKR Gateway", False)])
            return self.TWOFA_WINDOWS

        def jlist(*_a, **_k):
            state["selected"] = True
            return True

        with patch.object(gc, "TOTP_SECRET", "JBSWY3DPEHPK3PXP"), \
             patch.object(gc, "is_api_port_open", return_value=False), \
             patch.object(gc, "agent_windows", side_effect=windows), \
             patch.object(gc, "agent_window",
                          return_value=TestTwofaSelectorPresent.SELECTOR_DUMP), \
             patch.object(gc, "agent_labels", return_value=[]), \
             patch.object(gc, "agent_jlist_select", side_effect=jlist), \
             patch.object(gc, "agent_settext_in_window", return_value=True), \
             patch.object(gc, "agent_click_in_window", return_value=True), \
             patch.object(gc, "generate_totp", return_value="123456"), \
             patch.object(gc.time, "sleep"):
            with _capture_controller_errors() as errors:
                result = gc.handle_2fa(None)
        self.assertFalse(result)
        return errors

    def test_kicked_session_names_the_relogin_dialog(self):
        # Issue #37: when the switch gets the session kicked, Gateway puts
        # a "Re-login is required" modal on screen. The operator is
        # staring at it, so the log must name it rather than guessing at
        # a server-side rejection.
        errors = self._run_kicked(kicked=True)
        self.assertTrue(
            any("Re-login is required" in line for line in errors),
            f"kicked-session diagnosis missing from: {errors}")
        self.assertTrue(any(
            'reason="2FA device switch produced no code-entry dialog"'
            in line for line in errors),
            "the stable ALERT reason must not change")

    def test_no_relogin_dialog_reports_the_windows_instead(self):
        # Same failure without the modal: don't claim the session was
        # kicked. Dump what was on screen so the next report carries it.
        errors = self._run_kicked(kicked=False)
        self.assertFalse(
            any("is showing 'Re-login is required'" in line
                for line in errors),
            f"must not assert a kick that wasn't observed: {errors}")
        self.assertTrue(
            any("Windows on screen:" in line and "IBKR Gateway" in line
                for line in errors),
            f"observed windows missing from: {errors}")

    def test_switch_accepted_completes_totp_flow(self):
        # Selector detected and, after selection, the code-entry
        # prompt appears — the flow must continue through the normal
        # v0.7.0 prompt check and type the TOTP.
        result, mocks, errors = self._run(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=self.PROMPT_LABELS)
        self.assertTrue(result)
        mocks["jlist"].assert_called_once_with(
            "Second Factor", "Mobile Authenticator app")
        mocks["settext"].assert_called_once_with("Second Factor", "123456")
        # OK clicked twice: once on the selector, once on the code dialog.
        self.assertEqual(mocks["click"].call_count, 2)

    def test_jlist_failure_fails_loud(self):
        result, mocks, errors = self._run(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=[], jlist_ok=False)
        self.assertFalse(result)
        self.assertTrue(any(
            'reason="JLIST_SELECT on 2FA device selector failed"'
            in line for line in errors))
        mocks["settext"].assert_not_called()

    def test_no_selector_runs_v070_flow_untouched(self):
        # Link-variant dump (code dialog): JLIST_SELECT must never be
        # called and the pre-existing flow must succeed — the
        # no-regression guarantee for single-method and link-variant
        # accounts.
        result, mocks, errors = self._run(
            window_dump=TestTwofaSelectorPresent.LINK_DUMP,
            labels=self.PROMPT_LABELS)
        self.assertTrue(result)
        mocks["jlist"].assert_not_called()
        mocks["settext"].assert_called_once_with("Second Factor", "123456")
        self.assertEqual(mocks["click"].call_count, 1)


class TestDetectPasskeyFlow(unittest.TestCase):
    NORMAL_LOGIN = [
        ("JFrame", "IBKR Gateway", False),
        ("aV", "Second Factor Authentication", True),
    ]

    def test_matches_each_signature(self):
        for title in ("Passkey", "WebAuthn ceremony",
                      "Insert your Security Key", "JxBrowser"):
            with self.subTest(title=title):
                windows = [("JFrame", title, True)]
                self.assertIsNotNone(gc._detect_passkey_flow(windows))

    def test_case_insensitive(self):
        self.assertEqual(
            gc._detect_passkey_flow([("x", "USE YOUR PASSKEY", True)]),
            "passkey")

    def test_normal_login_is_not_passkey(self):
        self.assertIsNone(gc._detect_passkey_flow(self.NORMAL_LOGIN))

    def test_empty_and_none_title(self):
        self.assertIsNone(gc._detect_passkey_flow([]))
        self.assertIsNone(gc._detect_passkey_flow([("x", None, False)]))


class TestHandle2faPasskeyFlow(unittest.TestCase):
    PASSKEY_WINDOWS = [
        ("JFrame", "IBKR Gateway", False),
        ("aV", "Security Key Authentication", True),
    ]

    def test_passkey_window_fails_loud_without_typing(self):
        # A passkey ceremony window in the 2FA wait must fail with the
        # dedicated reason and never type a TOTP code (we don't drive
        # WebAuthn — that would mean holding the user's private key).
        with patch.object(gc, "TOTP_SECRET", "JBSWY3DPEHPK3PXP"), \
             patch.object(gc, "is_api_port_open", return_value=False), \
             patch.object(gc, "agent_windows",
                          return_value=self.PASSKEY_WINDOWS), \
             patch.object(gc, "agent_settext_in_window",
                          return_value=True) as stw, \
             patch.object(gc, "generate_totp", return_value="123456"), \
             patch.object(gc.time, "sleep"):
            with _capture_controller_errors() as errors:
                result = gc.handle_2fa(None)
        self.assertFalse(result)
        self.assertTrue(any(
            'reason="passkey/WebAuthn 2FA flow - unattended login '
            'not supported"' in line for line in errors),
            f"passkey ALERT reason missing from: {errors}")
        stw.assert_not_called()


class _capture_controller_errors:
    """Context manager collecting ERROR-level lines from the
    'controller' logger without failing when none are emitted
    (assertLogs raises on zero records; success paths emit none)."""

    def __enter__(self):
        import logging

        class _ListHandler(logging.Handler):
            def __init__(self, sink):
                super().__init__(level=logging.ERROR)
                self.sink = sink

            def emit(self, record):
                self.sink.append(record.getMessage())

        self.lines = []
        self.handler = _ListHandler(self.lines)
        logging.getLogger("controller").addHandler(self.handler)
        return self.lines

    def __exit__(self, *exc):
        import logging
        logging.getLogger("controller").removeHandler(self.handler)
        return False


# ── Issue #23: Gateway self-restart adoption ───────────────────────────

def _sleeper():
    """Spawn a throwaway child that idles until killed."""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


class TestLoginButtonLabels(unittest.TestCase):
    """Gateway renames the Log In button per mode. Probing the wrong one
    first made every paper login emit a spurious ERROR-level
    `agent CLICK 'Log In': ERR not_found` immediately before succeeding
    — harmless, but it false-positives any "ERROR means page someone"
    rule. Found in the v0.9.0 pre-release spike."""

    def test_paper_tries_paper_label_first(self):
        self.assertEqual(gc._login_button_labels("paper"),
                         ("Paper Log In", "Log In"))

    def test_live_tries_plain_label_first(self):
        self.assertEqual(gc._login_button_labels("live"),
                         ("Log In", "Paper Log In"))

    def test_both_labels_always_offered(self):
        for mode in ("paper", "live"):
            self.assertEqual(set(gc._login_button_labels(mode)),
                             {"Log In", "Paper Log In"})

    def test_defaults_to_module_trading_mode(self):
        with patch.object(gc, "TRADING_MODE", "paper"):
            self.assertEqual(gc._login_button_labels()[0], "Paper Log In")
        with patch.object(gc, "TRADING_MODE", "live"):
            self.assertEqual(gc._login_button_labels()[0], "Log In")


class TestAgentClickInWindowQuiet(unittest.TestCase):
    """quiet=True on agent_click_in_window: a miss logs DEBUG, not ERROR,
    because the monitor loop's disclaimer check calls it every few seconds."""

    def _miss(self, quiet, **req):
        with patch.object(gc, "_agent_request", **req), \
             patch.object(gc.log, "error") as err, \
             patch.object(gc.log, "debug") as dbg:
            self.assertFalse(gc.agent_click_in_window("", "I Accept", quiet=quiet))
        return err, dbg

    def test_failure_logs_error_by_default(self):
        err, dbg = self._miss(False, return_value="ERR not_found")
        err.assert_called_once()
        dbg.assert_not_called()

    def test_quiet_failure_and_exception_log_debug(self):
        for req in ({"return_value": "ERR not_found"},
                    {"side_effect": OSError("boom")}):
            err, dbg = self._miss(True, **req)
            err.assert_not_called()
            dbg.assert_called_once()

    def test_sends_an_empty_title_for_any_window(self):
        with patch.object(gc, "_agent_request", return_value="OK") as req:
            self.assertTrue(gc.agent_click_in_window("", "I Accept", quiet=True))
        req.assert_called_once_with("CLICK_IN_WIN |I Accept")


class TestAgentClickQuiet(unittest.TestCase):
    """quiet=True demotes an expected miss to DEBUG so routine probes
    don't look like failures; real failures must stay at ERROR."""

    def test_failure_logs_error_by_default(self):
        with patch.object(gc, "_agent_request", return_value="ERR not_found"), \
             patch.object(gc.log, "error") as err, \
             patch.object(gc.log, "debug") as dbg:
            self.assertFalse(gc.agent_click("Log In"))
            err.assert_called_once()
            dbg.assert_not_called()

    def test_quiet_failure_logs_debug(self):
        with patch.object(gc, "_agent_request", return_value="ERR not_found"), \
             patch.object(gc.log, "error") as err, \
             patch.object(gc.log, "debug") as dbg:
            self.assertFalse(gc.agent_click("Log In", quiet=True))
            err.assert_not_called()
            dbg.assert_called_once()

    def test_quiet_exception_also_demoted(self):
        with patch.object(gc, "_agent_request", side_effect=OSError("boom")), \
             patch.object(gc.log, "error") as err, \
             patch.object(gc.log, "debug") as dbg:
            self.assertFalse(gc.agent_click("X", quiet=True))
            err.assert_not_called()
            dbg.assert_called_once()

    def test_success_never_logs(self):
        with patch.object(gc, "_agent_request", return_value="OK"), \
             patch.object(gc.log, "error") as err, \
             patch.object(gc.log, "debug") as dbg:
            self.assertTrue(gc.agent_click("Log In", quiet=True))
            err.assert_not_called()
            dbg.assert_not_called()


class TestInstall4jRestarterAge(unittest.TestCase):
    """_install4j_restarter_age is the only trigger for self-restart
    detection: seconds since install4j last wrote
    <launcher dir>/.install4j/restarter.log, or None when the file is
    missing / stale / the launcher is unknown."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = os.path.join(self.tmp.name, "ibgateway", "10.45.1j")
        os.makedirs(os.path.join(d, ".install4j"))
        self.launcher = os.path.join(d, "ibgateway")
        open(self.launcher, "w").close()
        self.log_path = os.path.join(d, ".install4j", "restarter.log")
        self._orig_launcher = gc._GATEWAY_LAUNCHER_PATH
        gc._GATEWAY_LAUNCHER_PATH = self.launcher

    def tearDown(self):
        gc._GATEWAY_LAUNCHER_PATH = self._orig_launcher
        self.tmp.cleanup()

    def _write_log(self, age_seconds=0):
        with open(self.log_path, "w") as f:
            f.write("[INFO] Finished\n")
        t = time.time() - age_seconds
        os.utime(self.log_path, (t, t))

    def test_log_path_sits_next_to_launcher(self):
        self.assertEqual(gc._install4j_restarter_log_path(), self.log_path)

    def test_missing_log_is_none(self):
        self.assertIsNone(gc._install4j_restarter_age())

    def test_fresh_log_reports_age(self):
        self._write_log(age_seconds=3)
        age = gc._install4j_restarter_age()
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 0.0)
        self.assertLess(age, 10.0)

    def test_stale_log_is_none(self):
        # Yesterday's restart (or a file left on a persistent volume)
        # must not be mistaken for a restart in progress.
        self._write_log(age_seconds=gc._AUTO_RESTART_DETECT_WINDOW_SECONDS + 60)
        self.assertIsNone(gc._install4j_restarter_age())

    def test_future_mtime_clamps_to_zero(self):
        self._write_log(age_seconds=-30)
        self.assertEqual(gc._install4j_restarter_age(), 0.0)

    def test_far_future_log_is_none(self):
        # Clock skew between the container and a persistent settings
        # volume must not make every clean exit look like a restart.
        self._write_log(age_seconds=-(gc._AUTO_RESTART_DETECT_WINDOW_SECONDS + 60))
        self.assertIsNone(gc._install4j_restarter_age())

    def test_unknown_launcher_is_none(self):
        gc._GATEWAY_LAUNCHER_PATH = None
        with patch.object(gc, "find_gateway_launcher", return_value=None):
            self.assertIsNone(gc._install4j_restarter_log_path())
            self.assertIsNone(gc._install4j_restarter_age())

    def test_falls_back_to_launcher_discovery(self):
        gc._GATEWAY_LAUNCHER_PATH = None
        self._write_log()
        with patch.object(gc, "find_gateway_launcher",
                          return_value=self.launcher):
            self.assertIsNotNone(gc._install4j_restarter_age())


class TestInstall4jRestarterDiscrimination(unittest.TestCase):
    """install4j's restarter is itself a JVM that inherits
    INSTALL4J_ADD_VM_PARAMS, so it loads our agent and answers GET_PID
    with its own PID for the seconds it lives. Adopting it would mean
    monitoring a process that exits immediately. Both fixtures below are
    real cmdlines captured 2026-09-06 — the restarter from running the
    binary in a container off the release image, Gateway from the live
    container's JVM."""

    RESTARTER = (
        "/usr/local/zulu17.60.17-ca-fx-jre17.0.16-linux_aarch64/bin/java "
        "--add-opens java.desktop/java.awt=ALL-UNNAMED "
        "-Dinstall4j.alternativeLogfile=./.install4j/restarter.log "
        "-javaagent:/home/ibgateway/gateway-input-agent.jar=/tmp/probe.sock "
        "-Djava.security.manager=allow -classpath "
        "/home/ibgateway/Jts/ibgateway/10.45.1g/.install4j/i4jruntime.jar:"
        "/home/ibgateway/Jts/ibgateway/10.45.1g/.install4j/launcher3257f6f9.jar "
        "install4j.App1256852828Id640 640 11 /tmp/marker.sh ")

    GATEWAY = (
        "/usr/local/zulu17.60.17-ca-fx-jre17.0.16-linux_aarch64/bin/java "
        "-splash:/home/ibgateway/Jts/ibgateway/10.45.1g/.install4j/s_clyey9.png "
        "--add-opens=java.base/java.util=ALL-UNNAMED "
        "-javaagent:/home/ibgateway/gateway-input-agent.jar="
        "/tmp/gateway-input-live.sock -classpath "
        "/home/ibgateway/Jts/ibgateway/10.45.1g/.install4j/i4jruntime.jar "
        "-VjtsConfigDir=/home/ibgateway/Jts_live -VinstallerType=standalone ")

    def test_identifies_the_restarter(self):
        self.assertTrue(gc._cmdline_is_install4j_restarter(self.RESTARTER))

    def test_does_not_mistake_gateway_for_the_restarter(self):
        # Both carry i4jruntime.jar and our -javaagent, so neither is a
        # usable discriminator; only the restarter's own log flag is.
        self.assertFalse(gc._cmdline_is_install4j_restarter(self.GATEWAY))
        self.assertIn("i4jruntime.jar", self.GATEWAY)
        self.assertIn("gateway-input-agent.jar", self.GATEWAY)

    def test_unknown_cmdline_is_not_the_restarter(self):
        # No /proc (macOS) must read as "not the restarter", leaving the
        # adoption retry to cover it rather than refusing to adopt.
        self.assertFalse(gc._cmdline_is_install4j_restarter(None))
        self.assertFalse(gc._cmdline_is_install4j_restarter(""))

    def test_own_process_is_not_the_restarter(self):
        self.assertFalse(gc._is_install4j_restarter_pid(os.getpid()))

    def test_cmdline_of_a_missing_pid_is_none(self):
        self.assertIsNone(gc._process_cmdline(2 ** 22 + 12345))

    @unittest.skipUnless(os.path.isdir("/proc"), "needs Linux /proc")
    def test_reads_a_real_cmdline(self):
        self.assertIn("python", (gc._process_cmdline(os.getpid()) or "").lower())


class TestAdoptedProcess(unittest.TestCase):
    """_AdoptedProcess must look enough like subprocess.Popen for
    monitor_loop, _teardown_jvm_for_restart, shutdown() and the health
    snapshot: pid / poll() / returncode / terminate() / kill() / wait().
    The exit status of a non-child is not observable, so a gone process
    reports the _EXIT_STATUS_UNOBSERVABLE sentinel — never 0."""

    def test_live_process_polls_none(self):
        p = _sleeper()
        try:
            a = gc._AdoptedProcess(p.pid)
            self.assertEqual(a.pid, p.pid)
            self.assertIsNone(a.poll())
            self.assertIsNone(a.returncode)
        finally:
            p.kill()
            p.wait()

    def test_terminate_then_wait_reports_unobservable_exit(self):
        p = _sleeper()
        a = gc._AdoptedProcess(p.pid)
        a.terminate()
        p.wait(timeout=10)  # reap so it's not a zombie on Linux
        self.assertEqual(a.wait(timeout=5), gc._EXIT_STATUS_UNOBSERVABLE)
        self.assertEqual(a.poll(), gc._EXIT_STATUS_UNOBSERVABLE)
        self.assertIsNotNone(a.poll())
        self.assertNotEqual(a.returncode, 0)

    def test_wait_times_out_while_alive(self):
        p = _sleeper()
        try:
            a = gc._AdoptedProcess(p.pid)
            with self.assertRaises(subprocess.TimeoutExpired):
                a.wait(timeout=0.3)
        finally:
            p.kill()
            p.wait()

    def test_kill_is_honoured(self):
        p = _sleeper()
        a = gc._AdoptedProcess(p.pid)
        a.kill()
        p.wait(timeout=10)
        self.assertEqual(a.poll(), gc._EXIT_STATUS_UNOBSERVABLE)

    def test_signals_are_withheld_when_identity_no_longer_matches(self):
        # The adopted PID is not our child: between adoption and teardown
        # the kernel can recycle it. Signalling then would kill an
        # unrelated process.
        p = _sleeper()
        try:
            a = gc._AdoptedProcess(p.pid)
            with patch.object(gc._AdoptedProcess, "_alive", lambda self: False), \
                 patch.object(gc.os, "kill") as kill:
                a.terminate()
                a.kill()
                kill.assert_not_called()
        finally:
            p.kill()
            p.wait()

    def test_signals_to_gone_process_do_not_raise(self):
        p = _sleeper()
        pid = p.pid
        p.kill()
        p.wait()
        a = gc._AdoptedProcess(pid)
        a.terminate()
        a.kill()
        self.assertEqual(a.poll(), gc._EXIT_STATUS_UNOBSERVABLE)

    def test_unreaped_zombie_counts_as_exited(self):
        # In the container the self-restarted JVM is reparented to
        # run.sh; if its exit were ever left unreaped, os.kill(pid, 0)
        # would still succeed on the zombie. /proc's state must win —
        # and where there is no /proc, the WNOHANG reap must. Without
        # one of the two a dead JVM looks alive forever and teardown
        # burns its whole SIGTERM grace on it (caught by the end-to-end
        # adoption tests in test_core_logic.py).
        p = _sleeper()
        a = gc._AdoptedProcess(p.pid)
        p.kill()
        time.sleep(0.5)  # dead but deliberately not yet reaped
        try:
            self.assertEqual(a.poll(), gc._EXIT_STATUS_UNOBSERVABLE)
        finally:
            p.wait()

    @unittest.skipUnless(os.path.isdir("/proc"), "needs Linux /proc")
    def test_proc_stat_parses_state_and_starttime(self):
        stat = gc._proc_stat(os.getpid())
        self.assertIsNotNone(stat)
        state, starttime = stat
        self.assertIn(state, ("R", "S", "D"))
        self.assertIsInstance(starttime, int)

    def test_proc_stat_missing_is_none(self):
        self.assertIsNone(gc._proc_stat(2 ** 22 + 12345))


class TestSavedSessionAcceptedSignal(unittest.TestCase):
    """_saved_session_accepted_since: Gateway's launcher.log line saying
    IBKR accepted the saved session, counted only when it was written by
    the Gateway that just restarted."""

    # The line as Gateway 10.50.1h wrote it on 2026-11-28.
    LINE = ("{stamp} INFO  [JTS-AuthDispatcherS2-18] - "
            "Passed session token authentication.")

    @staticmethod
    def _stamp(t):
        from datetime import datetime
        return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S.%f")[:23]

    def _check(self, lines, started, raw=None):
        with tempfile.TemporaryDirectory() as d:
            if lines is not None or raw is not None:
                with open(os.path.join(d, "launcher.log"), "w") as f:
                    f.write(raw if raw is not None else "\n".join(lines) + "\n")
            with patch.object(gc, "JTS_CONFIG_DIR", d):
                return gc._saved_session_accepted_since(started)

    def _line(self, t):
        return self.LINE.format(stamp=self._stamp(t))

    def test_line_written_after_the_restart_counts(self):
        now = time.time()
        noise = f"{self._stamp(now - 2)} INFO  [JTS-Login-14] - Authenticating"
        later = f"{self._stamp(now)} INFO  [x] - Authentication completed."
        self.assertTrue(self._check([noise, self._line(now - 1), later],
                                    started=now - 3))

    def test_line_from_an_earlier_restart_does_not(self):
        now = time.time()
        self.assertFalse(self._check([self._line(now - 86400)],
                                     started=now - 3))
        self.assertFalse(self._check([self._line(now - 10)], started=now - 3))

    def test_earlier_and_current_restart_both_in_the_file(self):
        now = time.time()
        self.assertTrue(self._check(
            [self._line(now - 86400), self._line(now - 1)], started=now - 3))

    def test_restart_with_no_such_line_after_an_earlier_one_that_had_it(self):
        now = time.time()
        restoring = (f"{self._stamp(now - 2)} INFO  [AWT-EventQueue-0] - Running "
                     "in auto-restart mode: restoring session token and "
                     "session ID")
        self.assertFalse(self._check([self._line(now - 86400), restoring],
                                     started=now - 3))

    def test_no_log_no_start_time_or_no_line(self):
        now = time.time()
        self.assertFalse(self._check(None, started=now - 3))
        self.assertFalse(self._check([self._line(now - 1)], started=None))
        self.assertFalse(self._check(["nothing of the kind"], started=now - 3))
        self.assertFalse(self._check([], started=now - 3))

    def test_stamp_that_cannot_be_read_does_not_count(self):
        now = time.time()
        self.assertFalse(self._check(
            ["23:30:18.133 Passed session token authentication."],
            started=now - 3))
        self.assertFalse(self._check(
            ["Passed session token authentication."], started=now - 3))

    def test_gateway_logging_in_another_time_zone_does_not_count(self):
        # Five hours ahead reads as the future, five behind as before the
        # restart: no usable line, and the caller watches the form.
        now = time.time()
        self.assertFalse(self._check([self._line(now + 5 * 3600)],
                                     started=now - 3))
        self.assertFalse(self._check([self._line(now - 5 * 3600)],
                                     started=now - 3))

    def test_line_is_found_far_from_the_end_of_a_long_log(self):
        now = time.time()
        filler = [f"{self._stamp(now)} INFO  [x] - " + "y" * 100] * 1500
        self.assertTrue(self._check([self._line(now - 1)] + filler,
                                    started=now - 3))

    def test_wording_is_the_line_both_gateway_versions_wrote(self):
        self.assertIn(gc._SAVED_SESSION_ACCEPTED_LOG_LINE,
                      "23:30:18.133 Passed session token authentication.")
        self.assertIn(gc._SAVED_SESSION_ACCEPTED_LOG_LINE, self._line(0))


class TestProcessStartedWall(unittest.TestCase):
    def _with_proc(self, stat, proc_stat="cpu 1 2 3\nbtime 1700000000\n"):
        from unittest.mock import mock_open
        files = {"/proc/4242/stat": stat, "/proc/stat": proc_stat}

        def opener(path, *a, **k):
            if path not in files or files[path] is None:
                raise FileNotFoundError(path)
            return mock_open(read_data=files[path])()
        with patch("builtins.open", side_effect=opener), \
             patch.object(gc.os, "sysconf", return_value=100):
            return gc._process_started_wall(4242)

    # Field 22 (starttime) is 123400 ticks: 1234 s after boot.
    STAT = ("4242 ({comm}) S 1 4242 4242 0 -1 4194560 1 2 3 4 5 6 7 8 20 0 "
            "40 0 123400 1000 2000 0 0 0")

    def test_start_time_is_boot_time_plus_ticks(self):
        self.assertEqual(self._with_proc(self.STAT.format(comm="java")),
                         1700000000 + 1234)

    def test_command_name_with_spaces_and_brackets(self):
        self.assertEqual(
            self._with_proc(self.STAT.format(comm="my (odd) java 9")),
            1700000000 + 1234)

    def test_unreadable_proc_is_none(self):
        self.assertIsNone(self._with_proc(None))
        self.assertIsNone(self._with_proc("garbage"))
        self.assertIsNone(self._with_proc(self.STAT.format(comm="java"),
                                          proc_stat="cpu 1 2 3\n"))

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs Linux /proc")
    def test_this_process_started_before_now_and_not_long_ago(self):
        started = gc._process_started_wall(os.getpid())
        self.assertIsNotNone(started)
        self.assertLessEqual(started, time.time() + 1)
        self.assertGreater(started, time.time() - 6 * 3600)


class TestAdoptSelfRestartedGateway(unittest.TestCase):
    """_adopt_self_restarted_gateway orchestration: only acts on a
    fresh restarter.log, waits for the NEW JVM's agent, repoints the
    globals before waiting on the API port, and reports True only when
    the adopted Gateway is serving (port open, or login re-driven)."""

    _GLOBALS = ("GATEWAY_PROC", "CURRENT_APP", "JVM_PID",
                "_command_server_app",
                "_AUTO_RESTART_ADOPT_TIMEOUT_SECONDS",
                "_AUTO_RESTART_API_TIMEOUT_SECONDS",
                "_AUTO_RESTART_DETECT_GRACE_SECONDS",
                "_AUTO_RESTART_PROBE_SECONDS",
                "_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS",
                "_AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS")

    def setUp(self):
        self._saved = {k: getattr(gc, k) for k in self._GLOBALS}
        # Shorter than the loop's 1 s poll, so an enabled form seen on two
        # polls in a row has been held; the tests of the hold set their own.
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 0.5
        # One look at the API port after a re-driven login fails; the tests
        # of that wait set their own.
        gc._AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS = 0
        gc.GATEWAY_PROC = None
        gc.CURRENT_APP = None
        gc._command_server_app = None
        gc.JVM_PID = 27
        gc._AUTO_RESTART_ADOPT_TIMEOUT_SECONDS = 1
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 2
        gc._AUTO_RESTART_DETECT_GRACE_SECONDS = 0
        # Off by default here so each test says explicitly whether it is
        # exercising the restarter.log path or the socket-probe fallback.
        gc._AUTO_RESTART_PROBE_SECONDS = 0

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(gc, k, v)

    def _adopting(self, **overrides):
        """Patch the collaborators for a successful adoption; override
        individual ones per test."""
        cfg = dict(
            age=1.0, new_pid=5020, alive=True, port_open=True,
            texts=set(), buttons=set(), redrive=True, login_state=None,
            maintenance=False, refused=None, accepted=False,
        )
        cfg.update(overrides)
        stack = [
            patch.object(gc, "_install4j_restarter_age", return_value=cfg["age"]),
            patch.object(gc, "_wait_for_self_restarted_agent",
                         return_value=cfg["new_pid"]),
            patch.object(gc._AdoptedProcess, "_alive", return_value=cfg["alive"]),
            patch.object(gc, "is_api_port_open", return_value=cfg["port_open"]),
            patch.object(gc, "agent_list",
                         return_value=(cfg["texts"], cfg["buttons"])),
            patch.object(gc, "agent_windows", return_value=[]),
            patch.object(gc, "_saved_session_refused_dialog",
                         return_value=cfg["refused"]),
            patch.object(gc, "agent_click", return_value=True),
            patch.object(gc, "_redrive_login", return_value=cfg["redrive"]),
            patch.object(gc, "signal_ready"),
            patch.object(gc, "agent_login_state",
                         return_value=cfg["login_state"]),
            # The real check reads the clock: between 23:30 and 02:00 ET
            # every re-drive would sit out the 8-minute maintenance delay.
            patch.object(gc, "_is_ibkr_maintenance_window",
                         return_value=cfg["maintenance"]),
            # Never a real /proc or launcher.log.
            patch.object(gc, "_process_started_wall", return_value=1000.0),
            patch.object(gc, "_saved_session_accepted_since",
                         return_value=cfg["accepted"]),
        ]
        return stack

    def _run(self, stack, exit_code=0):
        mocks = {}
        for p in stack:
            m = p.start()
            self.addCleanup(p.stop)
            mocks[p.attribute] = m
        result = gc._adopt_self_restarted_gateway("JVM exited with code 0",
                                                   exit_code=exit_code)
        return result, mocks

    def test_not_a_self_restart_returns_false_untouched(self):
        # No restarter.log and the probe disabled: nothing to adopt.
        result, mocks = self._run(self._adopting(age=None))
        self.assertFalse(result)
        mocks["_wait_for_self_restarted_agent"].assert_not_called()
        self.assertIsNone(gc.GATEWAY_PROC)
        self.assertEqual(gc.JVM_PID, 27)

    def test_socket_probe_adopts_when_no_restarter_log_is_written(self):
        # Verified 2026-09-06 on Gateway 10.45.1g: the install4j restarter
        # ships but writes no restarter.log. A live JVM answering our
        # agent socket that we did not spawn is direct evidence of a
        # self-restart, so adoption must not depend on the log alone.
        gc._AUTO_RESTART_PROBE_SECONDS = 5
        result, mocks = self._run(self._adopting(age=None))
        self.assertTrue(result)
        self.assertEqual(gc.JVM_PID, 5020)
        # The probe result is reused; no second wait for the same JVM.
        wait = mocks["_wait_for_self_restarted_agent"]
        wait.assert_called_once()
        self.assertEqual(wait.call_args[0][:2], (27, 5))
        mocks["signal_ready"].assert_called_once()

    def test_restarter_on_the_socket_counts_as_detection(self):
        # The restarter answering our socket is conclusive evidence of a
        # self-restart even with no usable restarter.log — but it must
        # not itself be adopted; we wait for the Gateway JVM it launches.
        gc._AUTO_RESTART_PROBE_SECONDS = 5
        stack = self._adopting(age=None)

        def wait(old, timeout, exclude=(), seen_restarter=None):
            if seen_restarter is not None and not seen_restarter:
                seen_restarter.append(99)      # restarter seen, no Gateway yet
                return None
            return 5020                         # Gateway's JVM arrives

        stack[1] = patch.object(gc, "_wait_for_self_restarted_agent",
                                side_effect=wait)
        result, mocks = self._run(stack)
        self.assertTrue(result)
        self.assertEqual(gc.JVM_PID, 5020)
        self.assertEqual(mocks["_wait_for_self_restarted_agent"].call_count, 2)

    def test_socket_probe_finding_nothing_falls_through(self):
        gc._AUTO_RESTART_PROBE_SECONDS = 5
        result, _ = self._run(self._adopting(age=None, new_pid=None))
        self.assertFalse(result)
        self.assertIsNone(gc.GATEWAY_PROC)
        self.assertEqual(gc.JVM_PID, 27)

    def test_socket_probe_skipped_on_a_crash(self):
        # A non-zero exit is a crash, not a self-restart: the relaunch
        # path owns it and must not be delayed by the probe.
        gc._AUTO_RESTART_PROBE_SECONDS = 5
        result, mocks = self._run(self._adopting(age=None), exit_code=1)
        self.assertFalse(result)
        mocks["_wait_for_self_restarted_agent"].assert_not_called()

    def test_grace_recheck_catches_restarter_write_after_exit(self):
        # The restarter's first write can trail the code-0 exit by a
        # couple of seconds; a short re-check window covers it.
        gc._AUTO_RESTART_DETECT_GRACE_SECONDS = 3
        ages = iter([None, None, 1.0])
        stack = self._adopting()
        stack[0] = patch.object(gc, "_install4j_restarter_age",
                                side_effect=lambda: next(ages, 1.0))
        result, mocks = self._run(stack)
        self.assertTrue(result)
        self.assertGreaterEqual(mocks["_install4j_restarter_age"].call_count, 3)

    def test_no_grace_for_nonzero_exit(self):
        # A crash (non-zero code) is not a self-restart candidate;
        # don't spend the grace window on it.
        gc._AUTO_RESTART_DETECT_GRACE_SECONDS = 3
        result, mocks = self._run(self._adopting(age=None), exit_code=1)
        self.assertFalse(result)
        self.assertEqual(mocks["_install4j_restarter_age"].call_count, 1)

    def test_no_new_agent_falls_through_without_adopting(self):
        result, mocks = self._run(self._adopting(new_pid=None))
        self.assertFalse(result)
        self.assertIsNone(gc.GATEWAY_PROC)
        self.assertEqual(gc.JVM_PID, 27)
        mocks["signal_ready"].assert_not_called()

    def test_adopts_when_api_port_opens(self):
        result, mocks = self._run(self._adopting())
        self.assertTrue(result)
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        self.assertEqual(gc.GATEWAY_PROC.pid, 5020)
        self.assertEqual(gc.JVM_PID, 5020)
        self.assertEqual(gc.CURRENT_APP.get_process_id(), 5020)
        self.assertIs(gc._command_server_app, gc.CURRENT_APP)
        mocks["signal_ready"].assert_called_once()
        mocks["_redrive_login"].assert_not_called()
        wait = mocks["_wait_for_self_restarted_agent"]
        wait.assert_called_once()
        self.assertEqual(wait.call_args[0][0], 27)      # old pid
        self.assertIn("exclude", wait.call_args[1])

    def test_login_dialog_means_session_not_preserved_and_is_driven(self):
        result, mocks = self._run(self._adopting(
            port_open=False, texts={"Username", "Password"}))
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        self.assertEqual(
            mocks["_redrive_login"].call_args[0][0].get_process_id(), 5020)
        # _redrive_login signals readiness itself; adoption must not
        # double-signal.
        mocks["signal_ready"].assert_not_called()

    def test_login_failure_falls_through_with_proc_repointed(self):
        result, mocks = self._run(self._adopting(
            port_open=False, texts={"Username"}, redrive=False))
        self.assertFalse(result)
        # The adopted instance is left as GATEWAY_PROC so the fallback's
        # teardown terminates it instead of no-op'ing on a dead Popen.
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        self.assertEqual(gc.GATEWAY_PROC.pid, 5020)

    def test_api_timeout_falls_through_with_proc_repointed(self):
        result, mocks = self._run(self._adopting(port_open=False))
        self.assertFalse(result)
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        mocks["signal_ready"].assert_not_called()

    def test_adopted_jvm_dying_falls_through(self):
        result, mocks = self._run(self._adopting(alive=False, port_open=True))
        self.assertFalse(result)
        mocks["signal_ready"].assert_not_called()

    def test_same_restarter_log_is_not_adopted_twice(self):
        # The log stays "fresh" for 120s. An adopted JVM that dies inside
        # that window is a failed restart, not a second self-restart —
        # going through the adoption wait again just delays recovery.
        saved = gc._LAST_ADOPTED_RESTART_MTIME
        try:
            stack = self._adopting()
            stack.append(patch.object(gc, "_install4j_restarter_mtime",
                                      return_value=1234.5))
            gc._LAST_ADOPTED_RESTART_MTIME = 1234.5
            result, mocks = self._run(stack)
            self.assertFalse(result)
            mocks["_wait_for_self_restarted_agent"].assert_not_called()
        finally:
            gc._LAST_ADOPTED_RESTART_MTIME = saved

    def test_records_restarter_mtime_when_it_acts(self):
        saved = gc._LAST_ADOPTED_RESTART_MTIME
        try:
            gc._LAST_ADOPTED_RESTART_MTIME = None
            stack = self._adopting()
            stack.append(patch.object(gc, "_install4j_restarter_mtime",
                                      return_value=999.0))
            result, _ = self._run(stack)
            self.assertTrue(result)
            self.assertEqual(gc._LAST_ADOPTED_RESTART_MTIME, 999.0)
        finally:
            gc._LAST_ADOPTED_RESTART_MTIME = saved

    def test_retries_when_first_candidate_dies(self):
        # install4j's restarter chain can briefly expose a JVM that isn't
        # the replacement Gateway. Falling straight through to a relaunch
        # on the first dead candidate would re-create the issue #23 race.
        gc._AUTO_RESTART_ADOPT_TIMEOUT_SECONDS = 8
        stack = self._adopting()
        stack[1] = patch.object(gc, "_wait_for_self_restarted_agent",
                                side_effect=[5020, 5021])
        stack[2] = patch.object(gc._AdoptedProcess, "_alive",
                                lambda self: self.pid != 5020)
        result, mocks = self._run(stack)
        self.assertTrue(result)
        self.assertEqual(mocks["_wait_for_self_restarted_agent"].call_count, 2)
        self.assertEqual(gc.JVM_PID, 5021)
        # The dead candidate must not be offered again.
        self.assertIn(5020, mocks["_wait_for_self_restarted_agent"]
                      .call_args[1]["exclude"])

    def test_maintenance_guard_applies_before_a_full_relogin(self):
        # Adoption itself needs no auth, so it runs ahead of the v0.5.10
        # guard — but this branch does re-auth, inside the window where
        # IBKR's auth server is still draining.
        stack = self._adopting(port_open=False, texts={"Username"},
                               maintenance=True)
        stack.append(patch.object(gc, "_apply_maintenance_recovery_delay"))
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_apply_maintenance_recovery_delay"].assert_called_once()
        mocks["_redrive_login"].assert_called_once()

    def test_disclaimers_dismissed_while_waiting(self):
        opened = iter([False, True])
        stack = self._adopting(buttons={"Accept"})
        stack[3] = patch.object(gc, "is_api_port_open",
                                side_effect=lambda *a, **k: next(opened, True))
        with patch.object(gc, "SAFE_DISMISS_BUTTONS", ["Accept"]):
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["agent_click"].assert_called_with("Accept")

    # Issue #76: after a daily auto-restart Gateway restores its saved
    # session and logs in with it on its own. Its login window shows during
    # that login with the fields greyed out, which is not "session lost".

    def _sequence(self, stack, name, values):
        """Replace one collaborator with a fixed sequence; the last value
        repeats."""
        values = list(values)
        it = iter(values)
        idx = next(i for i, p in enumerate(stack) if p.attribute == name)
        stack[idx] = patch.object(gc, name,
                                  side_effect=lambda *a, **k: next(it, values[-1]))
        return stack

    def test_gateway_logging_itself_in_is_waited_for_not_typed_over(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(texts={"Username", "Password"},
                               login_state="busy")
        self._sequence(stack, "is_api_port_open", [False, False, True])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()
        mocks["signal_ready"].assert_called_once()
        self.assertEqual(gc.JVM_PID, 5020)
        text = "\n".join(logs.output)
        self.assertEqual(text.count("logging in with the session it saved"), 1)
        self.assertIn("status=adopted", text)
        self.assertNotIn("session was not preserved", text)

    def test_own_login_that_gives_up_is_then_driven(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"})
        self._sequence(stack, "agent_login_state", ["busy", "ready", "ready"])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        self.assertIn("didn't complete and the login fields are enabled again",
                      "\n".join(logs.output))

    def test_ready_fields_get_a_second_look_before_typing(self):
        # "ready" right after the window appears may be the moment before
        # Gateway starts its own login; the port opening next means it did.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(texts={"Username", "Password"},
                               login_state="ready")
        self._sequence(stack, "is_api_port_open", [False, True])
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()

    def test_fields_ready_twice_means_login_is_needed(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready")
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        self.assertEqual(mocks["agent_login_state"].call_count, 2)
        self.assertIn("session was not preserved", "\n".join(logs.output))

    # Issue #102: Gateway can show the form enabled for a few seconds on
    # its way to logging in with its saved session. Two polls a second
    # apart both landed in that gap, inside the reset window: the
    # controller slept 480 s, typed a login into a Gateway that had been
    # serving the API for eight minutes, found no form, and took it down.

    def test_shipped_hold_outlasts_the_gap_seen_in_issue_102(self):
        # In the reporter's logs the API port opened at most 9 s after
        # Gateway began restoring its session, and the form read as
        # enabled somewhere inside those seconds.
        hold = self._saved["_AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS"]
        self.assertGreaterEqual(hold, 20)
        self.assertLess(hold, self._saved["_AUTO_RESTART_API_TIMEOUT_SECONDS"])

    def test_enabled_form_is_not_typed_into_while_the_hold_runs(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 10
        stack = self._adopting(texts={"Username", "Password"},
                               login_state="ready", maintenance=True)
        stack.append(patch.object(gc, "_apply_maintenance_recovery_delay"))
        # Enabled on three polls in a row, then Gateway's own login is in.
        self._sequence(stack, "is_api_port_open", [False, False, False, True])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()
        mocks["_apply_maintenance_recovery_delay"].assert_not_called()
        mocks["signal_ready"].assert_called_once()
        text = "\n".join(logs.output)
        self.assertIn("status=adopted", text)
        self.assertIn("session preserved", text)
        self.assertNotIn("session was not preserved", text)

    def test_form_enabled_for_the_whole_hold_is_driven(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 2.5
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready")
        t0 = time.monotonic()
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        self.assertGreaterEqual(time.monotonic() - t0, 2.5)
        self.assertGreaterEqual(mocks["agent_login_state"].call_count, 3)

    def test_hold_starts_over_when_the_form_goes_away(self):
        # Enabled, gone, enabled again: the second showing gets its own
        # hold, not what is left of the first.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 1.5
        form = ({"Username", "Password"}, set())
        stack = self._adopting(port_open=False, login_state="ready")
        self._sequence(stack, "agent_list", [form, form, (set(), set()), form])
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        # Polls 1-2 start a hold, poll 3 has no form, polls 4-6 run a new one.
        self.assertGreaterEqual(mocks["agent_list"].call_count, 6)

    def _after_the_delay(self, stack, name, value):
        """Make one collaborator answer ``value`` from the moment the
        maintenance delay has been sat out."""
        idx = next(i for i, p in enumerate(stack) if p.attribute == name)
        before = stack[idx].kwargs["return_value"]
        state = {"done": False}
        stack[idx] = patch.object(
            gc, name,
            side_effect=lambda *a, **k: value if state["done"] else before)
        stack.append(patch.object(
            gc, "_apply_maintenance_recovery_delay",
            side_effect=lambda *a, **k: state.update(done=True)))
        return stack

    def test_port_open_after_the_maintenance_delay_is_adopted(self):
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", maintenance=True)
        self._after_the_delay(stack, "is_api_port_open", True)
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_apply_maintenance_recovery_delay"].assert_called_once()
        mocks["_redrive_login"].assert_not_called()
        mocks["signal_ready"].assert_called_once()
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        text = "\n".join(logs.output)
        self.assertIn("status=adopted", text)
        self.assertNotIn("status=failed_login", text)

    def test_port_open_after_the_delay_is_adopted_on_an_older_agent(self):
        # No LOGIN_STATE answer: no hold, but the look after the delay
        # still comes before any typing.
        stack = self._adopting(port_open=False, texts={"Username"},
                               login_state=None, maintenance=True)
        self._after_the_delay(stack, "is_api_port_open", True)
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()

    def test_form_still_enabled_after_the_delay_is_driven_once(self):
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", maintenance=True)
        stack.append(patch.object(gc, "_apply_maintenance_recovery_delay"))
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        # One delay, one login, and the reason logged once.
        mocks["_apply_maintenance_recovery_delay"].assert_called_once()
        mocks["_redrive_login"].assert_called_once()
        self.assertEqual(
            "\n".join(logs.output).count("session was not preserved"), 1)

    def test_own_login_under_way_after_the_delay_is_waited_for(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 3
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", maintenance=True)
        self._after_the_delay(stack, "agent_login_state", "busy")
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_redrive_login"].assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("status=failed_api_timeout", text)
        self.assertIn("3s of the maintenance delay while Gateway was "
                      "logging in with its saved session", text)

    def test_saved_session_dialog_after_the_delay_starts_gateway_again(self):
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", maintenance=True)
        self._after_the_delay(stack, "_saved_session_refused_dialog",
                              "Login failed")
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_redrive_login"].assert_not_called()
        self.assertIn("status=session_expired", "\n".join(logs.output))

    def test_wait_after_the_delay_gets_a_full_timeout(self):
        # The delay is far longer than the adoption timeout; the look
        # afterwards must not find its deadline already spent.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 2
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", maintenance=True)
        self._after_the_delay(stack, "agent_login_state", "busy")
        delay = next(p for p in stack
                     if p.attribute == "_apply_maintenance_recovery_delay")
        mark = delay.kwargs["side_effect"]
        clock = {"skew": 0.0}
        real = time.monotonic

        def sat_out(*a, **k):
            clock["skew"] += 480
            mark()
        stack[stack.index(delay)] = patch.object(
            gc, "_apply_maintenance_recovery_delay", side_effect=sat_out)
        polls_after = []
        idx = next(i for i, p in enumerate(stack)
                   if p.attribute == "agent_login_state")
        answer = stack[idx].kwargs["side_effect"]

        def state(*a, **k):
            if clock["skew"]:
                polls_after.append(1)
            return answer()
        stack[idx] = patch.object(gc, "agent_login_state", side_effect=state)
        with patch.object(gc.time, "monotonic",
                          side_effect=lambda: real() + clock["skew"]):
            result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_redrive_login"].assert_not_called()
        self.assertGreaterEqual(len(polls_after), 2)

    def test_no_answer_on_login_state_is_held_like_an_enabled_form(self):
        # A Gateway busy logging itself in is the one most likely to miss
        # the 3 s LOGIN_STATE is given. No answer is not "waiting for
        # credentials": the form is held, and the port opening wins.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 10
        stack = self._adopting(texts={"Username"}, login_state=None)
        self._sequence(stack, "is_api_port_open", [False, False, True])
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()
        mocks["signal_ready"].assert_called_once()

    def test_no_answer_mid_hold_does_not_cut_the_hold_short(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 10
        stack = self._adopting(texts={"Username", "Password"})
        self._sequence(stack, "agent_login_state", ["ready", None, "ready"])
        self._sequence(stack, "is_api_port_open", [False, False, False, True])
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()

    def test_no_answer_on_login_state_does_not_stall_adoption(self):
        # An agent without LOGIN_STATE: the login window is still driven,
        # once it has been up for the hold.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 1.5
        stack = self._adopting(port_open=False, texts={"Username"},
                               login_state=None)
        t0 = time.monotonic()
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        self.assertGreaterEqual(time.monotonic() - t0, 1.5)

    # Issue #102, PR #103: a re-driven login that fails on a Gateway whose
    # API port then opens. That Gateway is logged in; taking it down ends
    # a working session to log in again.

    def _failing_redrive_then(self, stack, port_values):
        """Re-drive fails; from then on the API port answers
        ``port_values`` in turn (the last one repeats)."""
        state = {"failed": False}
        values = list(port_values)
        it = iter(values)
        idx = next(i for i, p in enumerate(stack)
                   if p.attribute == "is_api_port_open")
        stack[idx] = patch.object(
            gc, "is_api_port_open",
            side_effect=lambda *a, **k: (next(it, values[-1])
                                         if state["failed"] else False))
        idx = next(i for i, p in enumerate(stack)
                   if p.attribute == "_redrive_login")
        stack[idx] = patch.object(
            gc, "_redrive_login",
            side_effect=lambda app: state.update(failed=True) or False)
        return stack

    def test_shipped_wait_after_a_failed_relogin_covers_the_port_opening(self):
        # The reporter's preserved-session nights: port open about 13 s
        # after adoption.
        self.assertGreaterEqual(
            self._saved["_AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS"], 20)

    def test_port_open_right_after_a_failed_relogin_keeps_the_gateway(self):
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready")
        self._failing_redrive_then(stack, [True])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_called_once()
        mocks["signal_ready"].assert_called_once()
        text = "\n".join(logs.output)
        self.assertIn("status=adopted", text)
        self.assertIn("open after the re-driven login failed", text)
        self.assertNotIn("status=failed_login", text)

    def test_port_opening_seconds_after_a_failed_relogin_keeps_the_gateway(self):
        gc._AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready")
        self._failing_redrive_then(stack, [False, False, True])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["signal_ready"].assert_called_once()
        self.assertNotIn("status=failed_login", "\n".join(logs.output))

    def test_port_still_closed_after_the_wait_is_failed_login(self):
        gc._AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS = 2
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready")
        self._failing_redrive_then(stack, [False])
        t0 = time.monotonic()
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        self.assertGreaterEqual(time.monotonic() - t0, 2)
        mocks["signal_ready"].assert_not_called()
        self.assertIn("status=failed_login", "\n".join(logs.output))
        # Left as GATEWAY_PROC so the fallback takes it down.
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)

    def test_gateway_that_exits_during_the_wait_is_failed_login(self):
        gc._AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS = 30
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready")
        self._failing_redrive_then(stack, [False])
        alive = {"n": 0}
        idx = next(i for i, p in enumerate(stack) if p.attribute == "_alive")

        def still_alive(*a, **k):
            # Alive through the loop and the re-drive, gone once the
            # wait after it has taken its first look.
            alive["n"] += 1
            return alive["n"] <= 3
        stack[idx] = patch.object(gc._AdoptedProcess, "_alive",
                                  side_effect=still_alive)
        t0 = time.monotonic()
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("status=failed_login", "\n".join(logs.output))

    def test_refused_session_dialog_after_a_failed_relogin_is_not_waited_on(self):
        gc._AUTO_RESTART_RELOGIN_PORT_GRACE_SECONDS = 30
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", redrive=False)
        self._sequence(stack, "_saved_session_refused_dialog",
                       [None, None, "IBKR Gateway"])
        t0 = time.monotonic()
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, _ = self._run(stack)
        self.assertFalse(result)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("status=session_expired", "\n".join(logs.output))

    def test_login_state_not_asked_without_a_login_window(self):
        result, mocks = self._run(self._adopting(port_open=False))
        self.assertFalse(result)
        mocks["agent_login_state"].assert_not_called()

    def test_own_login_never_finishing_times_out_and_says_why(self):
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="busy")
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_redrive_login"].assert_not_called()
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        text = "\n".join(logs.output)
        self.assertIn("status=failed_api_timeout", text)
        self.assertIn("while Gateway was logging in with its saved session",
                      text)


    # Issue #93: IBKR refused the session Gateway saved before its restart
    # (weekly re-authentication, or the session ended overnight). Gateway
    # says so in a modal dialog and keeps its login form disabled behind
    # it, so a login on that Gateway waited 120 s and then fell back.

    def test_refused_session_dialog_goes_straight_to_a_fresh_start(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", refused="IBKR Gateway")
        t0 = time.monotonic()
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        self.assertLess(time.monotonic() - t0, 2, "waited instead of returning")
        mocks["_redrive_login"].assert_not_called()
        mocks["agent_click"].assert_not_called()
        # Still pointing at the adopted Gateway, so the fallback's
        # teardown stops it before the fresh start.
        self.assertIsInstance(gc.GATEWAY_PROC, gc._AdoptedProcess)
        alert = [r for r in logs.records if "ALERT_AUTO_RESTART" in r.getMessage()]
        self.assertEqual(len(alert), 1)
        self.assertIn("status=session_expired", alert[0].getMessage())
        self.assertIn("IBKR refused the session", alert[0].getMessage())
        # Expected every week: not a warning.
        self.assertEqual(alert[0].levelname, "INFO")

    def test_refused_session_dialog_ends_the_wait_on_greyed_out_fields(self):
        # Without the check this sits out the whole API timeout.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="busy")
        self._sequence(stack, "_saved_session_refused_dialog",
                       [None, "IBKR Gateway"])
        t0 = time.monotonic()
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        self.assertLess(time.monotonic() - t0, 5)
        mocks["_redrive_login"].assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("status=session_expired", text)
        self.assertNotIn("failed_api_timeout", text)

    def test_dialog_that_opens_after_the_login_started_is_named_too(self):
        # The form read as ready, the login was started, and the dialog
        # came up a moment later: the login fails fast (see
        # TestWaitForLoginForm) and the reason is still the refused session.
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", redrive=False)
        self._sequence(stack, "_saved_session_refused_dialog",
                       [None, None, "IBKR Gateway"])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_redrive_login"].assert_called_once()
        text = "\n".join(logs.output)
        self.assertIn("status=session_expired", text)
        self.assertNotIn("status=failed_login", text)

    def test_failed_login_without_the_dialog_is_still_failed_login(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 10
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", redrive=False)
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, _ = self._run(stack)
        self.assertFalse(result)
        text = "\n".join(logs.output)
        self.assertIn("status=failed_login", text)
        self.assertNotIn("session_expired", text)

    # Issue #102: Gateway's own log says when IBKR accepted the session it
    # saved. From that line on the login window is not a request for
    # credentials, however long it stays up.

    def test_accepted_session_is_never_typed_into_however_long_the_form_shows(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 0.5
        stack = self._adopting(texts={"Username", "Password"},
                               login_state="ready", accepted=True,
                               maintenance=True)
        stack.append(patch.object(gc, "_apply_maintenance_recovery_delay"))
        # Enabled, port closed, for four polls: eight times the hold.
        self._sequence(stack, "is_api_port_open",
                       [False, False, False, False, True])
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()
        mocks["_apply_maintenance_recovery_delay"].assert_not_called()
        mocks["signal_ready"].assert_called_once()
        mocks["_saved_session_accepted_since"].assert_called_with(1000.0)
        text = "\n".join(logs.output)
        self.assertEqual(text.count("launcher.log says IBKR accepted"), 1)
        self.assertIn("status=adopted", text)
        self.assertNotIn("session was not preserved", text)

    def test_accepted_line_is_read_once_then_remembered(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        stack = self._adopting(texts={"Username", "Password"},
                               login_state="ready", accepted=True)
        self._sequence(stack, "is_api_port_open",
                       [False, False, False, True])
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_saved_session_accepted_since"].assert_called_once()

    def test_accepted_line_that_appears_during_the_hold_ends_it(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 20
        gc._AUTO_RESTART_LOGIN_FORM_HOLD_SECONDS = 1.5
        stack = self._adopting(texts={"Username", "Password"},
                               login_state="ready")
        self._sequence(stack, "_saved_session_accepted_since", [False, True])
        self._sequence(stack, "is_api_port_open",
                       [False, False, False, False, True])
        result, mocks = self._run(stack)
        self.assertTrue(result)
        mocks["_redrive_login"].assert_not_called()

    def test_accepted_session_whose_port_never_opens_is_started_again(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 2
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", accepted=True)
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_redrive_login"].assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("status=failed_api_timeout", text)
        self.assertIn("although Gateway's launcher.log says IBKR accepted",
                      text)

    def test_log_is_not_read_when_the_port_is_open_or_no_form_shows(self):
        result, mocks = self._run(self._adopting(accepted=True))
        self.assertTrue(result)
        mocks["_saved_session_accepted_since"].assert_not_called()
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 2
        result, mocks = self._run(self._adopting(port_open=False,
                                                 accepted=True))
        self.assertFalse(result)
        mocks["_saved_session_accepted_since"].assert_not_called()

    def test_greyed_out_form_is_waited_for_without_reading_the_log(self):
        gc._AUTO_RESTART_API_TIMEOUT_SECONDS = 2
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="busy", accepted=True)
        result, mocks = self._run(stack)
        self.assertFalse(result)
        mocks["_saved_session_accepted_since"].assert_not_called()

    def test_refused_session_dialog_still_wins_over_the_log(self):
        stack = self._adopting(port_open=False, texts={"Username", "Password"},
                               login_state="ready", accepted=True,
                               refused="IBKR Gateway")
        with self.assertLogs(gc.log, level="INFO") as logs:
            result, mocks = self._run(stack)
        self.assertFalse(result)
        self.assertIn("status=session_expired", "\n".join(logs.output))

    def test_session_carried_over_is_adopted_without_reading_dialogs_first(self):
        # The port is checked before anything else: a good restart costs
        # no extra agent requests.
        result, mocks = self._run(self._adopting())
        self.assertTrue(result)
        mocks["_saved_session_refused_dialog"].assert_not_called()


def _window_dump(*sections):
    """A WINDOW reply as the agent writes it: one section per window."""
    out = ["OK"]
    for title, modal, lines in sections:
        out.append(f"=== window={title} type={'JDialog' if modal else 'aw'} "
                   f"modal={'true' if modal else 'false'} ===")
        out.extend(lines)
    out.append("END")
    return "\n".join(out)


# Gateway 10.50.1f, launcher key Session_expired_login_again, behind
# "Connection to server failed" (Gateway_login_error), as the agent's
# WINDOW dump shows it: tags stripped, cut at 200 characters.
_REFUSED_TEXT = (
    "Connection to server failed: The security tokens associated with your "
    "login credentials have expired (routinely) in accordance with our "
    "security protocols. Please manually enter your username and password "
    "to access IB Gateway. Auto Restart Information")[:200] + "..."
_LOGIN_FRAME = ("IBKR Gateway", False, [
    'aw accName="IBKR Gateway"',
    '      JTextField accName="Username"',
    '      JPasswordField text="<redacted password len=0>"',
    '      JButton text="Log In"'])


def _modal(text, title="IBKR Gateway"):
    return (title, True, [
        f'JDialog accName="{title}"',
        "  JRootPane",
        "      JOptionPane",
        f'        JTextPane text="{text}"',
        '        JButton text="OK"'])


class TestSavedSessionRefusedDialog(unittest.TestCase):
    """_saved_session_refused_dialog finds Gateway's "security tokens ...
    have expired" modal (issue #93) and nothing else."""

    def _find(self, windows, dump=None, windows_exc=None, dump_exc=None):
        with patch.object(gc, "agent_windows", return_value=windows,
                          side_effect=windows_exc), \
             patch.object(gc, "agent_window", return_value=dump,
                          side_effect=dump_exc) as aw, \
             patch.object(gc, "agent_click_in_window") as click, \
             patch.object(gc, "agent_click") as click2, \
             patch.object(gc, "agent_close_window") as close:
            found = gc._saved_session_refused_dialog()
        click.assert_not_called()
        click2.assert_not_called()
        close.assert_not_called()
        return found, aw

    _BOTH = [("aw", "IBKR Gateway", False), ("JDialog", "IBKR Gateway", True)]

    def test_the_dialog_is_found_by_its_text(self):
        found, _ = self._find(
            self._BOTH, _window_dump(_LOGIN_FRAME, _modal(_REFUSED_TEXT)))
        self.assertEqual(found, "IBKR Gateway")

    def test_text_cut_at_200_characters_still_has_the_phrase(self):
        self.assertLessEqual(len(_REFUSED_TEXT), 203)
        self.assertRegex(_REFUSED_TEXT, gc._SAVED_SESSION_REFUSED_MATCH)

    def test_line_breaks_inside_the_phrase_do_not_hide_it(self):
        text = ("Connection to server failed: The security  tokens associated "
                "with your login\tcredentials have   expired (routinely)")
        found, _ = self._find(self._BOTH, _window_dump(_modal(text)))
        self.assertEqual(found, "IBKR Gateway")

    def test_no_modal_means_no_dump_is_asked_for(self):
        found, aw = self._find([("aw", "IBKR Gateway", False)])
        self.assertIsNone(found)
        aw.assert_not_called()

    def test_the_same_words_in_a_window_that_is_not_modal_do_not_count(self):
        frame = ("IBKR Gateway", False, [f'JLabel text="{_REFUSED_TEXT}"'])
        other = _modal("Connecting to server...", title="Gateway")
        found, _ = self._find(
            [("aw", "IBKR Gateway", False), ("JDialog", "Gateway", True)],
            _window_dump(frame, other))
        self.assertIsNone(found)

    def test_other_gateway_error_dialogs_are_not_this_one(self):
        for text in (
            "Connection to server failed: Invalid username or password. "
            "Please check the Caps Lock key; passwords are case sensitive.",
            "Connection to server failed: javax.net.ssl.SSLHandshakeException",
            "Your connection was lost. Would you like to re-login?",
            "Your password will expire in 5 days.",
            "Second Factor Authentication",
        ):
            with self.subTest(text=text):
                found, _ = self._find(self._BOTH, _window_dump(_modal(text)))
                self.assertIsNone(found)

    def test_the_refused_session_is_not_read_as_a_wrong_password(self):
        # "credentials have expired" must not trip the halt for rejected
        # credentials.
        self.assertFalse(gc._detect_bad_credentials(_REFUSED_TEXT))

    def test_agent_errors_read_as_no_dialog(self):
        self.assertIsNone(self._find(None, windows_exc=OSError("gone"))[0])
        self.assertIsNone(
            self._find(self._BOTH, dump_exc=TimeoutError("slow"))[0])


class TestWaitForLoginForm(unittest.TestCase):
    """_wait_for_login_form: the 120 s wait for a usable login form, cut
    short when the dialog in front of it is the refused-session one."""

    def _wait(self, frame, refused):
        frame, refused = list(frame), list(refused)
        fi, ri = iter(frame), iter(refused)
        with patch.object(gc, "agent_wait_login_frame",
                          side_effect=lambda **k: next(fi, frame[-1])) as awlf, \
             patch.object(gc, "_saved_session_refused_dialog",
                          side_effect=lambda: next(ri, refused[-1])) as dlg:
            ok = gc._wait_for_login_form()
        return ok, awlf, dlg

    def test_form_ready_at_once(self):
        ok, awlf, dlg = self._wait([True], [None])
        self.assertTrue(ok)
        self.assertEqual(awlf.call_count, 1)
        dlg.assert_not_called()

    def test_form_that_takes_a_while_is_still_waited_for(self):
        # A Gateway that needs 12 s to draw its login window.
        ok, awlf, _ = self._wait([False, False, True], [None])
        self.assertTrue(ok)
        self.assertEqual(awlf.call_count, 3)

    def test_gives_up_after_the_same_120_seconds_as_before(self):
        ok, awlf, dlg = self._wait([False], [None])
        self.assertFalse(ok)
        self.assertEqual(awlf.call_count, 24)
        self.assertEqual(
            sum(c.kwargs["timeout_ms"] for c in awlf.call_args_list), 120_000)
        # Only the last slice reports the timeout as an error.
        self.assertEqual([c.kwargs["quiet"] for c in awlf.call_args_list],
                         [True] * 23 + [False])
        self.assertEqual(dlg.call_count, 24)

    def test_refused_session_dialog_ends_the_wait_after_one_slice(self):
        with self.assertLogs(gc.log, level="WARNING") as logs:
            ok, awlf, _ = self._wait([False], ["IBKR Gateway"])
        self.assertFalse(ok)
        self.assertEqual(awlf.call_count, 1)
        self.assertIn("refused its saved session", "\n".join(logs.output))

    def test_dialog_that_opens_mid_wait_ends_it_then(self):
        ok, awlf, _ = self._wait([False], [None, None, "IBKR Gateway"])
        self.assertFalse(ok)
        self.assertEqual(awlf.call_count, 3)

    def test_handle_login_reports_what_is_in_front_of_the_form(self):
        windows = [("aw", "IBKR Gateway", False), ("JDialog", "Notice", True)]
        dump = _window_dump(_LOGIN_FRAME, _modal("Something new from IBKR",
                                                 title="Notice"))
        with patch.object(gc, "agent_wait_login_frame", return_value=False), \
             patch.object(gc, "agent_windows", return_value=windows), \
             patch.object(gc, "agent_window", return_value=dump), \
             patch.object(gc, "agent_settext_login_user") as user, \
             self.assertLogs(gc.log, level="ERROR") as logs:
            self.assertFalse(gc.handle_login(object()))
        user.assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("Login dialog never appeared", text)
        self.assertIn("('JDialog', 'Notice', True)", text)
        self.assertIn("modal [Notice]", text)
        self.assertIn("Something new from IBKR", text)
        # The login frame's own section is not dumped.
        self.assertNotIn("Log In", text)

    def test_quiet_timeout_is_not_logged_as_an_error(self):
        with patch.object(gc, "_agent_request", return_value="ERR timeout"), \
             self.assertNoLogs(gc.log, level="ERROR"):
            self.assertFalse(gc.agent_wait_login_frame(timeout_ms=5000,
                                                       quiet=True))
        with patch.object(gc, "_agent_request", return_value="ERR timeout"), \
             self.assertLogs(gc.log, level="ERROR"):
            self.assertFalse(gc.agent_wait_login_frame(timeout_ms=5000))

    def test_unreachable_agent_is_reported_once_not_per_slice(self):
        with patch.object(gc, "_agent_request",
                          side_effect=FileNotFoundError("no socket")), \
             patch.object(gc, "agent_windows", side_effect=OSError("gone")), \
             self.assertLogs(gc.log, level="ERROR") as logs:
            self.assertFalse(gc._wait_for_login_form())
        self.assertEqual(len(logs.output), 1)


class TestAgentLoginState(unittest.TestCase):
    """agent_login_state maps the agent's LOGIN_STATE reply (#76)."""

    def _state(self, reply=None, exc=None):
        kw = {"side_effect": exc} if exc else {"return_value": reply}
        with patch.object(gc, "_agent_request", **kw) as req:
            state = gc.agent_login_state()
        return state, req

    def test_ready(self):
        state, req = self._state("OK ready")
        self.assertEqual(state, "ready")
        req.assert_called_once_with("LOGIN_STATE", timeout=3)

    def test_busy(self):
        self.assertEqual(self._state("OK busy")[0], "busy")

    def test_no_login_frame_is_none(self):
        self.assertIsNone(self._state("ERR no_login_frame")[0])

    def test_older_agent_is_none(self):
        self.assertIsNone(self._state("ERR unknown_command=LOGIN_STATE")[0])

    def test_socket_error_is_none(self):
        self.assertIsNone(self._state(exc=OSError("timed out"))[0])


class TestSetTextLoginTimeout(unittest.TestCase):
    """The agent waits up to 10 s for the login box to be enabled before
    answering SETTEXT_LOGIN_*; the controller's socket timeout must
    outlast that wait (#76: it gave up at exactly 10 s)."""

    def test_both_commands_outlast_the_agent_wait(self):
        for fn, cmd in ((gc.agent_settext_login_user, "SETTEXT_LOGIN_USER"),
                        (gc.agent_settext_login_password,
                         "SETTEXT_LOGIN_PASSWORD")):
            with patch.object(gc, "_agent_request", return_value="OK") as req:
                self.assertTrue(fn("x"))
            line = req.call_args[0][0]
            self.assertTrue(line.startswith(cmd + " "))
            self.assertGreater(req.call_args[1]["timeout"], 10)

    def test_timeout_is_logged_without_the_password(self):
        with patch.object(gc, "_agent_request",
                          side_effect=socket.timeout("timed out")), \
             self.assertLogs(gc.log, level="ERROR") as logs:
            self.assertFalse(gc.agent_settext_login_password("s3cret-pw"))
        self.assertNotIn("s3cret-pw", "\n".join(logs.output))


class TestRecoverAdoptsSelfRestartFirst(unittest.TestCase):
    """_recover_jvm_or_escalate ordering for issue #23: adoption runs
    before the maintenance-window guard and the fast restart, only when
    the old JVM is gone and AUTO_RESTART_ADOPT is on; every adoption
    failure falls through to the previous behaviour."""

    def setUp(self):
        self._saved = {k: getattr(gc, k) for k in
                       ("GATEWAY_PROC", "_AUTO_RESTART_ADOPT")}
        gc.GATEWAY_PROC = None
        gc._AUTO_RESTART_ADOPT = True

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(gc, k, v)

    def test_adoption_success_skips_relaunch(self):
        with patch.object(gc, "_adopt_self_restarted_gateway",
                          return_value=True) as adopt, \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=True), \
             patch.object(gc, "_apply_maintenance_recovery_delay") as delay, \
             patch.object(gc, "do_restart_in_place") as restart, \
             patch.object(gc, "_escalate_to_jvm_restart") as escalate:
            self.assertTrue(gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0))
            adopt.assert_called_once_with("JVM exited with code 0", exit_code=0)
            delay.assert_not_called()   # ordered BEFORE the 8-min guard
            restart.assert_not_called()
            escalate.assert_not_called()

    def test_adoption_failure_falls_through_to_fast_restart(self):
        with patch.object(gc, "_adopt_self_restarted_gateway",
                          return_value=False), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False), \
             patch.object(gc, "do_restart_in_place", return_value=True) as restart, \
             patch.object(gc, "_teardown_jvm_for_restart") as teardown:
            self.assertTrue(gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0))
            restart.assert_called_once()
            teardown.assert_not_called()  # nothing was adopted

    def test_half_adopted_instance_is_torn_down_before_fallback(self):
        adopted = MagicMock(spec=gc._AdoptedProcess)
        adopted.pid = 5020
        adopted.poll.return_value = None

        def _adopt_but_fail(reason, *, exit_code=None):
            gc.GATEWAY_PROC = adopted
            return False

        with patch.object(gc, "_adopt_self_restarted_gateway",
                          side_effect=_adopt_but_fail), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False), \
             patch.object(gc, "do_restart_in_place", return_value=True) as restart, \
             patch.object(gc, "_teardown_jvm_for_restart") as teardown:
            self.assertTrue(gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0))
            teardown.assert_called_once()
            restart.assert_called_once()

    def test_adoption_exception_falls_through(self):
        with patch.object(gc, "_adopt_self_restarted_gateway",
                          side_effect=RuntimeError("boom")), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False), \
             patch.object(gc, "do_restart_in_place", return_value=True) as restart:
            self.assertTrue(gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0))
            restart.assert_called_once()

    def test_env_kill_switch_disables_adoption(self):
        gc._AUTO_RESTART_ADOPT = False
        with patch.object(gc, "_adopt_self_restarted_gateway") as adopt, \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False), \
             patch.object(gc, "do_restart_in_place", return_value=True):
            self.assertTrue(gc._recover_jvm_or_escalate(
                "JVM exited with code 0", exit_code=0))
            adopt.assert_not_called()

    def test_alive_jvm_skips_adoption(self):
        # "monitor_loop re-auth failed" arrives with the JVM still up;
        # adoption only makes sense once the old JVM is gone.
        gc.GATEWAY_PROC = MagicMock()
        gc.GATEWAY_PROC.poll.return_value = None
        with patch.object(gc, "_adopt_self_restarted_gateway") as adopt, \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False), \
             patch.object(gc, "do_restart_in_place", return_value=True):
            self.assertTrue(gc._recover_jvm_or_escalate("monitor_loop re-auth failed"))
            adopt.assert_not_called()

    def test_unobservable_exit_gets_maintenance_guard(self):
        # An adopted JVM's exit code can't be observed; treat it like 0
        # for the v0.5.10 guard (conservative). A real crash (non-zero)
        # still bypasses the guard.
        with patch.object(gc, "_adopt_self_restarted_gateway", return_value=False), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=True), \
             patch.object(gc, "_apply_maintenance_recovery_delay") as delay, \
             patch.object(gc, "do_restart_in_place", return_value=True):
            gc._recover_jvm_or_escalate(
                "adopted Gateway JVM exited",
                exit_code=gc._EXIT_STATUS_UNOBSERVABLE)
            delay.assert_called_once()
            delay.reset_mock()
            gc._recover_jvm_or_escalate("JVM exited with code 1", exit_code=1)
            delay.assert_not_called()

    def test_env_parse_defaults_on(self):
        self.assertIs(gc._coerce_yes_no("yes") is not False, True)
        self.assertIs(gc._coerce_yes_no("no") is not False, False)
        # Unrecognised values must not silently disable the fix.
        self.assertIs(gc._coerce_yes_no("banana") is not False, True)


class TestAttemptReauthSplit(unittest.TestCase):
    """attempt_reauth keeps its contract after the _redrive_login split:
    no login dialog => True without driving anything; dialog => the
    result of _redrive_login."""

    def test_no_dialog_is_noop_true(self):
        with patch.object(gc, "agent_list", return_value=(set(), set())), \
             patch.object(gc, "_redrive_login") as redrive:
            self.assertTrue(gc.attempt_reauth(None))
            redrive.assert_not_called()

    def test_dialog_delegates_to_redrive(self):
        app = object()
        with patch.object(gc, "agent_list", return_value=({"Username"}, set())), \
             patch.object(gc, "_redrive_login", return_value=False) as redrive:
            self.assertFalse(gc.attempt_reauth(app))
            redrive.assert_called_once_with(app)


class TestValidateTotpSecret(unittest.TestCase):
    """Issue #7 follow-up: a six-digit *generated* code pasted into
    TWOFACTOR_CODE used to crash the controller with an uncaught
    binascii.Error the moment the 2FA dialog appeared. Validate at
    startup and say what's wrong instead."""

    RFC_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

    def test_empty_means_ib_key_mode_and_is_fine(self):
        self.assertIsNone(gc._validate_totp_secret(""))

    def test_valid_secret_passes(self):
        self.assertIsNone(gc._validate_totp_secret(self.RFC_SEED))

    def test_lowercase_and_padding_tolerated(self):
        self.assertIsNone(gc._validate_totp_secret(self.RFC_SEED.lower()))
        self.assertIsNone(gc._validate_totp_secret("GEZDGNBV"))          # unpadded
        self.assertIsNone(gc._validate_totp_secret("GEZDGNBVGY======"))  # padded

    def test_six_digit_code_is_named_as_the_mistake(self):
        msg = gc._validate_totp_secret("123456")
        self.assertIsNotNone(msg)
        self.assertIn("generated 6-digit code", msg)
        self.assertIn("SECRET", msg)

    def test_eight_digit_code_is_named_too(self):
        self.assertIn("generated 8-digit code", gc._validate_totp_secret("12345678"))

    def test_non_base32_garbage_is_explained(self):
        msg = gc._validate_totp_secret("not-a-secret!")
        self.assertIsNotNone(msg)
        self.assertIn("not valid base32", msg)

    def test_spaces_get_a_targeted_hint(self):
        spaced = " ".join(self.RFC_SEED[i:i+4] for i in range(0, len(self.RFC_SEED), 4))
        msg = gc._validate_totp_secret(spaced)
        self.assertIsNotNone(msg)
        self.assertIn("Removing the spaces would make it valid", msg)

    def test_generate_totp_never_sees_a_value_validation_rejects(self):
        # The guarantee main() relies on: anything the validator passes,
        # generate_totp can decode without raising.
        for ok in ("", self.RFC_SEED, self.RFC_SEED.lower(), "GEZDGNBV"):
            if gc._validate_totp_secret(ok) is None and ok:
                self.assertRegex(gc.generate_totp(ok), r"^\d{6}$")


# ── PR #29: passkey prompt handling ────────────────────────────────────

_TOTP_DIALOG = (
    "OK\n=== window='Second Factor Authentication' ===\n"
    "JLabel: Enter Mobile Authenticator code\nJTextField: \n"
    "JButton: OK\nJButton: Cancel\nEND\n")
_PASSKEY_DIALOG = (
    "OK\n=== window='Second Factor Authentication' ===\n"
    "JTextArea: Use your Passkey device to complete authentication\n"
    "JButton: Authenticate >\nJButton: Cancel\nEND\n")
_RFC_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # RFC 6238 test vector, not a real seed


class TestPasskeyPromptPresent(unittest.TestCase):
    """Pure decision helper (CONTRIBUTING: keep the decision in a helper
    and test it directly)."""

    def test_detects_prompt(self):
        self.assertTrue(gc._passkey_prompt_present(_PASSKEY_DIALOG))

    def test_case_and_whitespace_insensitive(self):
        self.assertTrue(gc._passkey_prompt_present(
            "OK\nJTextArea: USE  YOUR\n  passkey   DEVICE now\nEND\n"))

    def test_totp_dialog_is_not_a_passkey_prompt(self):
        self.assertFalse(gc._passkey_prompt_present(_TOTP_DIALOG))

    def test_empty_and_none_are_false(self):
        self.assertFalse(gc._passkey_prompt_present(""))
        self.assertFalse(gc._passkey_prompt_present(None))


class TestHandle2faWithPasskeyHandler(unittest.TestCase):
    """Drives the real handle_2fa with a mock agent. The point is not the
    passkey feature in isolation but that adding it leaves every existing
    2FA flow untouched: TOTP still types a code and never presses
    Authenticate; the IB Key push loop still leaves the dialog alone.
    Four cases, all run on PR #29's commit before it was merged."""

    def _drive(self, dump, *, totp, gate, port=None, windows=None):
        calls = {"typed": [], "clicked": [], "consulted": 0}
        port_seq = iter(port or [False] * 200)
        win_seq = iter(windows or [[("dialog", "Second Factor Authentication", True)]] * 200)

        def window_dump(title=""):
            calls["consulted"] += 1
            return dump

        with patch.object(gc, "TOTP_SECRET", totp), \
             patch.object(gc, "_PASSKEY_AUTHENTICATE", gate), \
             patch.object(gc, "agent_windows", side_effect=lambda: next(win_seq, [])), \
             patch.object(gc, "agent_window", side_effect=window_dump), \
             patch.object(gc, "agent_list", return_value=(set(), {"Authenticate >"})), \
             patch.object(gc, "agent_labels", return_value=[
                 ("Second Factor Authentication", "Enter Mobile Authenticator code")]), \
             patch.object(gc, "agent_settext_in_window",
                          side_effect=lambda _w, t: calls["typed"].append(t) or True), \
             patch.object(gc, "agent_click_in_window",
                          side_effect=lambda _w, l: calls["clicked"].append(l) or True), \
             patch.object(gc, "agent_click", return_value=True), \
             patch.object(gc, "is_api_port_open",
                          side_effect=lambda *a, **k: next(port_seq, True)), \
             patch.object(gc, "_detect_passkey_flow", return_value=None), \
             patch.object(gc, "_reset_ccp_backoff"), \
             patch.object(gc, "time") as fake_time:
            ticks = iter(range(0, 10_000_000, 3))
            fake_time.monotonic.side_effect = lambda: next(ticks)
            fake_time.sleep = lambda *_: None
            with self.assertLogs(gc.log, level="INFO") as logs:
                result = gc.handle_2fa(object())
        calls["log"] = "\n".join(logs.output)
        calls["auth_clicks"] = [l for l in calls["clicked"] if l.startswith("Authenticate")]
        return result, calls

    def test_totp_flow_unchanged_with_gate_on(self):
        result, c = self._drive(_TOTP_DIALOG, totp=_RFC_SEED, gate=True)
        self.assertTrue(result)
        self.assertEqual(len(c["typed"]), 1)
        self.assertRegex(c["typed"][0], r"^\d{6}$")
        self.assertEqual(c["auth_clicks"], [])
        self.assertGreaterEqual(c["consulted"], 1, "handler must run, not be bypassed")

    def test_totp_flow_unchanged_with_gate_off(self):
        result, c = self._drive(_TOTP_DIALOG, totp=_RFC_SEED, gate=False)
        self.assertTrue(result)
        self.assertEqual(len(c["typed"]), 1)
        self.assertEqual(c["auth_clicks"], [])

    def test_passkey_dialog_gate_on_presses_authenticate_never_types(self):
        result, c = self._drive(_PASSKEY_DIALOG, totp=_RFC_SEED, gate=True)
        self.assertTrue(result)
        self.assertEqual(c["typed"], [], "a TOTP code must never be typed into a passkey dialog")
        self.assertEqual(c["auth_clicks"], ["Authenticate >"])

    def test_passkey_dialog_no_totp_gate_on(self):
        result, c = self._drive(_PASSKEY_DIALOG, totp="", gate=True)
        self.assertTrue(result)
        self.assertEqual(c["typed"], [])
        self.assertEqual(c["auth_clicks"], ["Authenticate >"])

    def test_passkey_dialog_gate_off_fails_loud_and_touches_nothing(self):
        # Default behaviour: same reason string as v0.8.1's browser-window
        # detection, so existing monitors keep matching; no click, no code.
        result, c = self._drive(_PASSKEY_DIALOG, totp=_RFC_SEED, gate=False)
        self.assertFalse(result)
        self.assertEqual(c["typed"], [])
        self.assertEqual(c["auth_clicks"], [])
        self.assertIn('ALERT_2FA_FAILED', c["log"])
        self.assertIn('passkey/WebAuthn 2FA flow - unattended login not supported', c["log"])
        self.assertIn('PASSKEY_AUTHENTICATE=yes', c["log"])

    def test_ib_key_push_flow_unchanged(self):
        # No TOTP secret, normal dialog: the loop the issue #23 reporter
        # and every IB Key user runs. Dialog is dismissed on the 3rd poll
        # and the port opens — success must arrive that way, untouched.
        dialog = [("dialog", "Second Factor Authentication", True)]
        result, c = self._drive(_TOTP_DIALOG, totp="", gate=True,
                                port=[False, False, True],
                                windows=[[dialog[0]], [dialog[0]]] + [[]] * 100)
        self.assertTrue(result)
        self.assertEqual(c["typed"], [])
        self.assertEqual(c["auth_clicks"], [])
        self.assertGreaterEqual(c["consulted"], 1, "handler runs in the IB Key loop too")


class TestTwofaSelectorTiming(unittest.TestCase):
    title = "Second Factor Authentication"
    selector = TestTwofaSelectorPresent.SELECTOR_DUMP

    def setUp(self):
        self.now = 0
        self.dump = self.selector
        self.windows = [("JDialog", self.title, True)]
        self.requests = []
        self.selected = "OK selected=Passkey"
        self.after_ok = ""
        self.prompt_at = None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logfile = os.path.join(tmp.name, "launcher.log")
        settings = patch.dict(os.environ, TWOFA_DEVICE="Passkey", TWOFA_EXIT_INTERVAL="8")
        settings.start()
        self.addCleanup(settings.stop)
        clock = MagicMock()
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self.advance
        clock.time.side_effect = lambda: 1700000000 + self.now
        patches = patch.multiple(
            gc, time=clock, JTS_CONFIG_DIR=tmp.name, _PASSKEY_AUTHENTICATE=True,
            _last_auth_success_ts=None, _ccp_backoff_seconds=0.0,
            _existing_session_closed_after_continue=False,
            TOTP_SECRET="", _ccp_lockout_streak=0, _twofa_needs_operator=False,
            _last_jlist_response="", agent_windows=lambda: self.windows,
            agent_window=lambda title: self.dump, is_api_port_open=lambda port: False,
            _agent_multiline=lambda *a, **kw: self.dump, _agent_request=self.request)
        patches.start()
        self.addCleanup(patches.stop)

    def advance(self, seconds):
        self.now += seconds
        if self.prompt_at is not None and self.now >= self.prompt_at:
            self.dump = _PASSKEY_DIALOG

    def request(self, command):
        self.requests.append(command)
        if command.startswith("JLIST_SELECT "):
            return self.selected
        if command.endswith("|OK"):
            self.dump = self.after_ok
        return "OK"

    def test_live_selector_shortens_wait_then_survives_gap(self):
        self.assertFalse(gc._detect_ccp_lockout(before_2fa=True))
        self.assertEqual(self.now, 0)
        self.prompt_at = 3
        self.assertTrue(gc.handle_2fa(None))
        self.assertEqual(self.requests, [
            f"JLIST_SELECT {self.title}|Passkey", f"CLICK_IN_WIN {self.title}|OK",
            f"CLICK_IN_WIN {self.title}|Authenticate >"])

    def test_old_log_cannot_shortcut_new_attempt(self):
        self.dump = ""
        with open(self.logfile, "w") as f:
            f.write("Authenticating\nNS_AUTH_START\nAuthTimeoutMonitor-CCP: activate\n")
        def tick(seconds):
            self.advance(seconds)
            if self.now == 2:
                with open(self.logfile, "a") as f:
                    f.write("Authenticating\nAuthTimeoutMonitor-CCP: Timeout!\n")
        gc.time.sleep.side_effect = tick
        self.assertTrue(gc._detect_ccp_lockout(before_2fa=True))
        self.assertEqual(gc._ccp_lockout_streak, 1)
        self.assertEqual(self.now, 2)

    def test_timeout_wins_even_with_a_selector(self):
        with open(self.logfile, "w") as f:
            f.write("Authenticating\nAuthTimeoutMonitor-CCP: Timeout!\n")
        self.assertTrue(gc._detect_ccp_lockout(before_2fa=True))
        self.assertFalse(self.requests)

    def test_no_selector_permission_does_not_probe_or_select(self):
        for gate, secret, device in [(False, "", "Passkey"), (True, "", ""),
                                     (True, "", "IB Key"), (True, _RFC_SEED, "Passkey")]:
            with self.subTest(gate=gate, device=device), \
                 patch.object(gc, "_PASSKEY_AUTHENTICATE", gate), \
                 patch.object(gc, "TOTP_SECRET", secret), \
                 patch.dict(os.environ, TWOFA_DEVICE=device):
                with patch.object(gc, "_agent_multiline") as probe:
                    self.assertFalse(gc._detect_ccp_lockout(timeout=2, before_2fa=True))
                    probe.assert_not_called()
                if not secret:
                    self.assertIsNone(gc._handle_passkey_dialog(self.title, 10))
                self.assertFalse(self.requests)

    def test_conflicting_totp_does_not_select_or_type(self):
        with patch.object(gc, "TOTP_SECRET", _RFC_SEED), \
             patch.object(gc, "agent_settext_in_window") as type_code:
            self.assertFalse(gc.handle_2fa(None))
            type_code.assert_not_called()
        self.assertTrue(gc._twofa_needs_operator)
        self.assertFalse(self.requests)

    def test_failed_ok_is_not_retried(self):
        with patch.object(gc, "agent_click_in_window", return_value=False) as click:
            self.assertFalse(gc.handle_2fa(None))
            click.assert_called_once_with(self.title, "OK")
        self.assertEqual(len(self.requests), 1)

    def test_no_second_selection_or_false_approval(self):
        for self.after_ok in ("", self.selector):
            self.dump, self.now, self.requests = self.selector, 0, []
            self.assertFalse(gc.handle_2fa(None))
            self.assertEqual(len(self.requests), 2)
            self.assertTrue(gc._twofa_needs_operator)

    def test_rejects_ambiguous_inactive_and_partial_windows(self):
        for self.dump in (self.selector * 2, self.selector.replace("modal=true", "modal=false"),
                          self.selector.replace('device"', 'device" hidden'), self.selector[:-5]):
            self.assertFalse(gc.handle_2fa(None))
            self.assertFalse(self.requests)

    def test_no_confirmation_after_failed_or_mismatched_selection(self):
        for self.selected in ("ERR jlist_item_not_found", "ERR jlist_item_ambiguous",
                              "OK selected=IB Key"):
            self.requests.clear()
            self.assertFalse(gc.handle_2fa(None))
            self.assertEqual(self.requests, [f"JLIST_SELECT {self.title}|Passkey"])

    def test_no_confirmation_after_window_changes(self):
        with patch.object(gc, "agent_window", side_effect=[self.selector, _TOTP_DIALOG]):
            self.assertFalse(gc.handle_2fa(None))
        self.assertEqual(self.requests, [f"JLIST_SELECT {self.title}|Passkey"])



    def configure_totp(self):
        os.environ.pop("TWOFA_DEVICE", None)
        gc._PASSKEY_AUTHENTICATE = False
        gc.TOTP_SECRET = _RFC_SEED
        self.selected = "OK selected=Mobile Authenticator app"

    def test_early_totp_selection_and_code_only_after_prompt(self):
        self.configure_totp()
        with open(self.logfile, "w") as f:
            f.write("AuthTimeoutMonitor-CCP: Timeout!\nAuthTimeoutMonitor-CCP: activate\n")
        def probe(command, timeout):
            self.assertEqual(command, "WINDOW Second Factor")
            self.assertLessEqual(timeout, 1)
            return self.selector if self.now >= 2 else "OK\nEND"
        with patch.object(gc, "_agent_multiline", side_effect=probe):
            self.assertFalse(gc._detect_ccp_lockout(before_2fa=True))
        self.assertEqual(self.now, 2)
        self.assertFalse(self.requests)
        self.assertTrue(gc.handle_post_login_dialogs(None))
        self.after_ok = _TOTP_DIALOG
        with patch.object(gc, "agent_labels", side_effect=[
                [], [], [(self.title, "Enter Mobile Authenticator app code")],
                [(self.title, "Enter Mobile Authenticator app code")]]), \
             patch.object(gc, "generate_totp", return_value="123456"), \
             patch.object(gc, "agent_settext_in_window", return_value=True) as enter:
            self.assertTrue(gc.handle_2fa(None))
            enter.assert_called_once_with("Second Factor", "123456")
        self.assertLess(self.now, 10)
        self.assertEqual(self.requests, [
            "JLIST_SELECT Second Factor|Mobile Authenticator app",
            "CLICK_IN_WIN Second Factor|OK", "CLICK_IN_WIN Second Factor|OK"])

    def test_totp_never_confirms_a_changed_selector(self):
        self.configure_totp()
        with patch.object(gc, "agent_window", side_effect=[
                self.selector, self.selector, _TOTP_DIALOG]):
            self.assertFalse(gc.handle_2fa(None))
        self.assertEqual(self.requests, ["JLIST_SELECT Second Factor|Mobile Authenticator app"])

    def test_totp_does_not_type_when_code_prompt_disappears(self):
        self.configure_totp()
        with patch.object(gc, "agent_labels", side_effect=[
                [(self.title, "Enter Mobile Authenticator app code")], [], [], []]), \
             patch.object(gc, "generate_totp") as generate:
            self.assertFalse(gc.handle_2fa(None))
            generate.assert_not_called()

    def test_no_early_return_for_other_dialogs_or_agent_errors(self):
        self.configure_totp()
        for self.dump in ("", "OK\nEND", _TOTP_DIALOG, _PASSKEY_DIALOG, self.selector * 2,
                          self.selector.replace("modal=true", "modal=false"), self.selector[:-5]):
            self.now = 0
            with self.subTest(dump=self.dump):
                self.assertFalse(gc._detect_ccp_lockout(timeout=3, before_2fa=True))
                self.assertEqual(self.now, 3)
                self.assertFalse(self.requests)

    def test_post_failure_poll_ignores_visible_selector(self):
        self.configure_totp()
        with patch.object(gc, "_agent_multiline") as probe:
            self.assertFalse(gc._detect_ccp_lockout(timeout=3))
            self.assertEqual(self.now, 3)
            probe.assert_not_called()

    def test_current_lockout_takes_priority_over_totp_selector(self):
        self.configure_totp()
        with open(self.logfile, "w") as f:
            f.write("Authenticating\nNS_AUTH_START\nAuthTimeoutMonitor-CCP: activate\n"
                    "Authenticating\nAuthTimeoutMonitor-CCP: Timeout!\n")
        with patch.object(gc, "_agent_multiline") as probe:
            self.assertTrue(gc._detect_ccp_lockout(before_2fa=True))
            probe.assert_not_called()
        self.assertEqual(gc._ccp_lockout_streak, 1)


class TestPasskeyGateEnvParsing(unittest.TestCase):
    def test_default_off(self):
        self.assertIs(gc._coerce_yes_no("") is True, False)

    def test_yes_enables(self):
        self.assertIs(gc._coerce_yes_no("yes") is True, True)

    def test_garbage_stays_off(self):
        # An unrecognised value must not silently enable a 2FA behaviour.
        self.assertIs(gc._coerce_yes_no("banana") is True, False)


class TestOperatorHalt(unittest.TestCase):
    """A 2FA failure only a human can clear must not exit into Docker's
    restart policy: that re-runs the identical login every few minutes and
    walks the account into IBKR's rate limiter (#20, #37). Transient agent
    failures keep the old exit behaviour, where a restart can genuinely
    help.
    """

    WINDOWS = [("JDialog", "Second Factor Authentication", True)]
    PROMPT_LABELS = [("Second Factor Authentication",
                      "Enter Mobile Authenticator app code")]

    KICKED_WINDOWS = [("aw", "IBKR Gateway", False),
                      ("bg", "Re-login is required", True)]

    def _handle_2fa(self, *, window_dump, labels, settext=True, jlist=True,
                    kicked=False, jlist_response=""):
        """Drive handle_2fa. ``kicked`` swaps the window list for the #37
        kicked-session set once the device has been selected."""
        state = {"selected": False}

        def windows():
            if kicked and state["selected"]:
                return self.KICKED_WINDOWS
            return self.WINDOWS

        def select(*_a, **_k):
            state["selected"] = True
            return jlist

        with patch.object(gc, "TOTP_SECRET", "JBSWY3DPEHPK3PXP"), \
             patch.object(gc, "_last_jlist_response", jlist_response), \
             patch.object(gc, "is_api_port_open", return_value=False), \
             patch.object(gc, "agent_windows", side_effect=windows), \
             patch.object(gc, "agent_window", return_value=window_dump), \
             patch.object(gc, "agent_labels", return_value=labels), \
             patch.object(gc, "agent_jlist_select", side_effect=select), \
             patch.object(gc, "agent_settext_in_window", return_value=settext), \
             patch.object(gc, "agent_click_in_window", return_value=True), \
             patch.object(gc, "generate_totp", return_value="123456"), \
             patch.object(gc.time, "sleep"):
            with _capture_controller_errors():
                return gc.handle_2fa(None)

    def test_kicked_switch_is_operator_actionable(self):
        # The kicked session announces itself with the Re-login modal.
        gc._twofa_needs_operator = False
        self.assertFalse(self._handle_2fa(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=[], kicked=True))
        self.assertTrue(gc._twofa_needs_operator)

    def test_missing_prompt_without_the_modal_still_exits(self):
        # Same 15 s timeout, no Re-login modal: the prompt may just not
        # have rendered on a slow round-trip. Halting on that would strand
        # a container that a restart would have fixed.
        gc._twofa_needs_operator = False
        self.assertFalse(self._handle_2fa(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=[], kicked=False))
        self.assertFalse(gc._twofa_needs_operator)

    def test_unmatched_device_name_is_operator_actionable(self):
        # The agent answered: TWOFA_DEVICE names nothing in the list, so
        # restarting types the same wrong name at the same list.
        gc._twofa_needs_operator = False
        self.assertFalse(self._handle_2fa(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=[], jlist=False,
            jlist_response="ERR jlist_item_not_found want=Nope have=[IB Key]"))
        self.assertTrue(gc._twofa_needs_operator)

    def test_jlist_socket_error_still_exits(self):
        # No reply from the agent — a transport problem, not a config one.
        gc._twofa_needs_operator = False
        self.assertFalse(self._handle_2fa(
            window_dump=TestTwofaSelectorPresent.SELECTOR_DUMP,
            labels=[], jlist=False, jlist_response=""))
        self.assertFalse(gc._twofa_needs_operator)

    def test_agent_hiccup_is_not_operator_actionable(self):
        # A failed SETTEXT is a transient agent problem, not a config one:
        # this path must keep exiting so the container can restart.
        gc._twofa_needs_operator = False
        self.assertFalse(self._handle_2fa(
            window_dump=TestTwofaSelectorPresent.LINK_DUMP,
            labels=self.PROMPT_LABELS, settext=False))
        self.assertFalse(gc._twofa_needs_operator)

    def test_flag_resets_between_invocations(self):
        # do_restart_in_place and the re-auth path call handle_2fa too; a
        # stale flag from an earlier failure must not halt a later run.
        gc._twofa_needs_operator = True
        self._handle_2fa(window_dump=TestTwofaSelectorPresent.LINK_DUMP,
                         labels=self.PROMPT_LABELS)
        self.assertFalse(gc._twofa_needs_operator)

    def test_rescue_window_uses_the_plain_probe(self):
        # wait_for_api_port_with_retry re-drives the login up to 8 times,
        # which is precisely the storm this path exists to avoid.
        with patch.object(gc, "wait_for_api_port", return_value=True) as plain, \
             patch.object(gc, "wait_for_api_port_with_retry") as retry, \
             _capture_controller_errors():
            self.assertTrue(gc._await_manual_login(timeout=1))
        plain.assert_called_once()
        retry.assert_not_called()

    def test_halt_emits_a_greppable_token(self):
        # Field report 2026-09-27: ALERT_2FA_FAILED alone can't tell
        # "exited, Docker will retry" from "halted, nothing will proceed",
        # and those need opposite operator responses. ALERT_CCP_PERSISTENT_HALT
        # set the precedent for a halt-specific token.
        before = gc._current_state
        try:
            with patch.object(gc.time, "sleep"), \
                 _capture_controller_errors() as errors:
                gc._halt_for_operator("two methods on the account", cycles=0)
            self.assertTrue(
                any("ALERT_HALTED" in line and "state=HALTED" in line
                    for line in errors),
                f"halt token missing from: {errors}")
        finally:
            gc._current_state = before

    def test_rescue_window_announces_itself(self):
        # The 300 s window is the only moment operator action still helps,
        # so it has to be alertable at window-open, not after it lapsed.
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             _capture_controller_errors() as errors:
            self.assertFalse(gc._await_manual_login(timeout=7))
        self.assertTrue(
            any("ALERT_2FA_MANUAL_WINDOW" in line and "timeout_seconds=7" in line
                for line in errors),
            f"rescue-window token missing from: {errors}")

    def test_halt_sets_state_and_keeps_saying_why(self):
        before = gc._current_state
        try:
            with patch.object(gc.time, "sleep") as slept, \
                 _capture_controller_errors() as errors:
                gc._halt_for_operator("two methods on the account", cycles=2)
            self.assertEqual(gc._current_state, gc.State.HALTED)
            self.assertEqual(slept.call_count, 2)
            self.assertTrue(
                any("two methods on the account" in line for line in errors),
                f"halt reason missing from: {errors}")
        finally:
            gc._current_state = before

class TestMeridiemAndLogHygiene(unittest.TestCase):
    """Field report 2026-09-27: Gateway's Lock and Exit time is a composite
    editor — digits in one text component, AM/PM in a separate control the
    agent never reaches. Writing "11:39 AM" committed OK and Gateway stored
    11:39 PM. AM values are therefore unsatisfiable today, and the operator
    gets a recurring ALERT_CONFIG_NOT_APPLIED with no env-level remedy
    unless we say so up front.
    """

    def test_am_and_pm_select_the_matching_radio(self):
        # AM/PM are radio buttons beside the digits (IBC sets them the same
        # way); selecting the right one is what makes an AM time stick.
        for value, radio in (("11:39 AM", "AM"), ("05:01 pm", "PM")):
            with patch.object(gc, "_agent_request", return_value="OK changed") as req:
                self.assertTrue(gc._set_meridiem(value))
            req.assert_called_once_with(f"JCHECK {gc.CONFIG_WINDOW_TITLE_SUBSTR}|{radio}|true")

    def test_values_without_am_pm_leave_the_radios_alone(self):
        with patch.object(gc, "_agent_request") as req:
            self.assertFalse(gc._set_meridiem("23:45"))
        req.assert_not_called()

    def test_unreachable_radio_is_reported(self):
        with patch.object(gc, "_agent_request", return_value="ERR not_found"), \
             self.assertLogs("controller", level="WARNING"):
            self.assertFalse(gc._set_meridiem("11:39 AM"))

    def test_account_numbers_are_stripped_from_window_titles(self):
        # The config window title embeds the account number, so any log line
        # that prints window titles leaks it. _redact_logs existed for this
        # and three call sites bypassed it.
        line = ("2FA wait: windows -> [('aV', 'DU1234567 Trader Workstation "
                "Configuration (Simulated Trading)', True)]")
        red = gc._redact_logs(line)
        self.assertNotIn("DU1234567", red)
        self.assertIn("Trader Workstation Configuration", red)

class TestPostAuthNoProgressDiagnosis(unittest.TestCase):
    """Field report 2026-09-30: post-auth-no-progress led with "wrong
    username or password", and an operator nearly audited a correct
    password. The same account logged in on its third plain retry. The
    bad-credentials signature is different (a CCP Timeout! after the
    handshake), so this one must lead with retry.
    """

    HANDSHAKE_ONLY = "Authenticating\nReceived NS_AUTH_START: 1\n"
    HANDSHAKE_THEN_TIMEOUT = ("Authenticating\nReceived NS_AUTH_START: 1\n"
                              "AuthTimeoutMonitor-CCP: Timeout!\n")

    def _diagnose(self, content, sibling_ready=False):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "launcher.log"), "w") as f:
                f.write(content)
            if sibling_ready:
                open(os.path.join(d, "gateway_ready_paper"), "w").close()
            with patch.object(gc, "JTS_CONFIG_DIR", d), \
                 patch.object(gc, "READY_FILE", os.path.join(d, "gateway_ready_live")), \
                 _capture_controller_errors() as errors:
                gc._diagnose_login_failure()
        return errors

    def test_leads_with_retry_not_credentials(self):
        errors = self._diagnose(self.HANDSHAKE_ONLY)
        self.assertTrue(any('reason="post-auth-no-progress"' in l for l in errors))
        first_cause = next(l for l in errors if "(1)" in l)
        self.assertIn("Retry", first_cause)
        self.assertNotIn("TWS_PASSWORD", first_cause)
        alert = next(l for l in errors if "ALERT_LOGIN_FAILED" in l)
        self.assertIn("retry before auditing credentials", alert)

    def test_says_the_handshake_rules_out_bad_credentials(self):
        errors = self._diagnose(self.HANDSHAKE_ONLY)
        self.assertTrue(any("not the bad-credentials signature" in l for l in errors))

    def test_names_the_sibling_mode_when_it_is_logged_in(self):
        with_sibling = self._diagnose(self.HANDSHAKE_ONLY, sibling_ready=True)
        without = self._diagnose(self.HANDSHAKE_ONLY, sibling_ready=False)
        self.assertTrue(any("other trading mode is logged in" in l for l in with_sibling))
        self.assertFalse(any("other trading mode is logged in" in l for l in without))

    def test_bad_credentials_signature_is_unchanged(self):
        errors = self._diagnose(self.HANDSHAKE_THEN_TIMEOUT)
        self.assertTrue(any('reason="bad-credentials"' in l for l in errors))
        self.assertFalse(any("post-auth-no-progress" in l for l in errors))

    def test_final_state_dump_redacts_the_account_number(self):
        # The config window title embeds the account number; the terminal
        # dump printed window titles and labels raw.
        title = "U1234567 Trader Workstation Configuration"
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             patch.object(gc, "_detect_ccp_lockout", return_value=False), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_diagnose_login_failure"), \
             patch.object(gc, "agent_windows", return_value=[("aw", title, False)]), \
             patch.object(gc, "agent_labels", return_value=[(title, "API Type")]), \
             patch.object(gc, "_recover_mode_in_place", return_value=False), \
             _capture_controller_errors() as errors:
            with self.assertRaises(SystemExit):
                gc.wait_for_api_port_with_retry(None)
        dump = [l for l in errors if "windows:" in l or "label [" in l]
        self.assertTrue(dump, f"no dump lines in: {errors}")
        self.assertFalse(any("U1234567" in l for l in dump), dump)



class TestRecoverModeInPlace(unittest.TestCase):
    """Field report 2026-09-30: a transient login failure made the live
    controller exit, and in dual mode nothing restarted it for about nine
    hours. A mode now relaunches its own Gateway before giving up, using the
    relaunch path that runs 2FA, so the other mode is never disturbed.
    """

    def setUp(self):
        gc._twofa_needs_operator = False
        # Never read a real launcher.log (the image has a Jts directory).
        p = patch.object(gc, "_latest_login_rejected_credentials",
                         return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_recovers_on_a_later_attempt(self):
        with patch.object(gc, "do_restart_in_place", side_effect=[False, True]) as r, \
             patch.object(gc.time, "sleep") as slept, \
             _capture_controller_errors():
            self.assertTrue(gc._recover_mode_in_place("probe"))
        self.assertEqual(r.call_count, 2)
        self.assertEqual([c.args[0] for c in slept.call_args_list], [60, 120])

    def test_bounded_and_backs_off(self):
        with patch.object(gc, "do_restart_in_place", return_value=False) as r, \
             patch.object(gc.time, "sleep") as slept, \
             _capture_controller_errors():
            self.assertFalse(gc._recover_mode_in_place("probe"))
        self.assertEqual(r.call_count, gc._MODE_RECOVERY_ATTEMPTS)
        self.assertEqual([c.args[0] for c in slept.call_args_list], [60, 120, 240])

    def test_an_exception_counts_as_a_failed_attempt(self):
        with patch.object(gc, "do_restart_in_place",
                          side_effect=[RuntimeError("boom"), True]), \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors():
            self.assertTrue(gc._recover_mode_in_place("probe"))

    def test_operator_actionable_2fa_is_not_retried(self):
        # Retrying a 2FA failure only a person can clear is the storm the
        # halt exists to prevent: rescue window, then halt, no second try.
        def fails_needing_operator():
            gc._twofa_needs_operator = True
            return False
        with patch.object(gc, "do_restart_in_place",
                          side_effect=fails_needing_operator) as r, \
             patch.object(gc, "_await_manual_login", return_value=False), \
             patch.object(gc, "_halt_for_operator") as halt, \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors():
            self.assertFalse(gc._recover_mode_in_place("probe"))
        self.assertEqual(r.call_count, 1)
        halt.assert_called_once()

    def test_api_port_failure_heals_instead_of_exiting(self):
        with patch.object(gc, "wait_for_api_port", return_value=False), \
             patch.object(gc, "_detect_ccp_lockout", return_value=False), \
             patch.object(gc, "_detect_login_stuck_connecting", return_value=False), \
             patch.object(gc, "_diagnose_login_failure"), \
             patch.object(gc, "agent_windows", return_value=[]), \
             patch.object(gc, "agent_labels", return_value=[]), \
             patch.object(gc, "_recover_mode_in_place", return_value=True) as rec, \
             _capture_controller_errors():
            self.assertTrue(gc.wait_for_api_port_with_retry(None))
        rec.assert_called_once()



class TestHealthReportsTheForwarder(unittest.TestCase):
    """Field report 2026-09-27: the forwarder died, every client was cut off
    for ~29 hours, and /health stayed green because nothing looked at the
    published port. /health now reports it alongside the API port, without
    folding it into "status".
    """

    def _snapshot(self, socat_port):
        env = {"SOCAT_PORT": str(socat_port)} if socat_port is not None else {}
        with patch.dict(os.environ, env, clear=False), \
             patch.object(gc, "api_port_for_mode", return_value=1):
            if socat_port is None:
                os.environ.pop("SOCAT_PORT", None)
            return gc._build_health_snapshot()

    def test_open_listener_reads_true(self):
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]
        try:
            snap = self._snapshot(port)
        finally:
            srv.close()
        self.assertEqual(snap["socat_port"], port)
        self.assertIs(snap["socat_port_open"], True)

    def test_nothing_listening_reads_false(self):
        probe = socket.socket(); probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]; probe.close()
        snap = self._snapshot(port)
        self.assertEqual(snap["socat_port"], port)
        self.assertIs(snap["socat_port_open"], False)

    def test_outside_the_image_it_is_null(self):
        snap = self._snapshot(None)
        self.assertIsNone(snap["socat_port"])
        self.assertIsNone(snap["socat_port_open"])

    def test_status_ignores_the_forwarder(self):
        # Counting it would flap every login: run.sh starts socat a moment
        # after the controller signals ready.
        probe = socket.socket(); probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]; probe.close()
        with patch.object(gc, "_current_state", gc.State.MONITORING), \
             patch.object(gc, "is_api_port_open", side_effect=lambda p=None: p != port), \
             patch.object(gc, "GATEWAY_PROC", MagicMock(poll=MagicMock(return_value=None))), \
             patch.dict(os.environ, {"SOCAT_PORT": str(port)}):
            snap = gc._build_health_snapshot()
        self.assertIs(snap["socat_port_open"], False)
        self.assertEqual(snap["status"], "healthy")



class TestCcpHaltStaysUp(unittest.TestCase):
    """Field report 2026-10-01: the CCP lockout halt exited by design, and
    since v0.12.0 a live exit restarts the container. A fresh container
    re-authenticates at once against a slot that is still held, which is
    the 2026-04-19 loop the halt exists to prevent; with an unlimited
    restart policy it never ends. Both terminal CCP paths now halt.
    """

    def test_default_halt_never_exits_the_process(self):
        with patch.object(gc, "_CCP_LOCKOUT_MAX_JVM_RESTARTS", 0), \
             patch.object(gc, "_halt_for_operator") as halt, \
             _capture_controller_errors():
            try:
                gc._escalate_to_jvm_restart("probe")
            except SystemExit:  # pragma: no cover - the regression itself
                self.fail("the CCP halt must not exit: an exit restarts the "
                          "container, which re-authenticates at once")
        halt.assert_called_once()
        self.assertIn("CCP", halt.call_args.args[0])

    def test_release_kills_only_a_jvm_that_ignores_sigterm(self):
        # SIGKILL strands the IBKR slot, so it is the last resort: only
        # after the clean logout and SIGTERM both failed.
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = subprocess.TimeoutExpired("java", 30)
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_attempt_clean_logout",
                          return_value=(False, "failed_timeout", "stalled")), \
             _capture_controller_errors():
            gc._quiet_jvm_for_halt()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()

    def test_release_stops_at_a_clean_logout(self):
        proc = MagicMock()
        proc.poll.return_value = None
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_attempt_clean_logout",
                          return_value=(True, "ok", "closed")), \
             _capture_controller_errors():
            gc._quiet_jvm_for_halt()
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()

    def test_release_skips_a_jvm_that_is_already_gone(self):
        proc = MagicMock()
        proc.poll.return_value = 0
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_attempt_clean_logout") as logout:
            gc._quiet_jvm_for_halt()
        logout.assert_not_called()



class TestCredentialHalt(unittest.TestCase):
    """A rejected password halts instead of being retried. Since v0.12.0 a
    failed login is relaunched three times and then the container restarts,
    so a wrong password was retried indefinitely, and IBKR locks an account
    after repeated failures. Gateway's own rejection dialog halts at once;
    the weaker launcher.log fingerprint halts when two consecutive attempts
    show it.
    """

    REJECTED = ("Connection to server failed: Invalid username or password. "
                "Please check the Caps Lock key; passwords are case sensitive.\nOK")
    FINGERPRINT = ("Authenticating\nReceived NS_AUTH_START: 1\n"
                   "AuthTimeoutMonitor-CCP: Timeout!\n")

    def setUp(self):
        gc._twofa_needs_operator = False

    def _latest(self, content):
        with tempfile.TemporaryDirectory() as d:
            if content is not None:
                with open(os.path.join(d, "launcher.log"), "w") as f:
                    f.write(content)
            with patch.object(gc, "JTS_CONFIG_DIR", d):
                return gc._latest_login_rejected_credentials()

    # --- the launcher.log fingerprint, scoped to the latest attempt ---

    def test_fingerprint_on_the_latest_attempt(self):
        self.assertTrue(self._latest(self.FINGERPRINT))

    def test_handshake_without_timeout_is_not_a_rejection(self):
        # post-auth-no-progress: cleared on a plain retry in the field.
        self.assertFalse(self._latest(
            "Authenticating\nReceived NS_AUTH_START: 1\n"))

    def test_lines_from_different_attempts_do_not_combine(self):
        # An earlier silent CCP timeout plus a later answered handshake.
        # The whole-file diagnosis reads that as bad credentials; the
        # scoped check must not.
        log = ("Authenticating\nAuthTimeoutMonitor-CCP: Timeout!\n"
               "Authenticating\nReceived NS_AUTH_START: 1\n")
        self.assertFalse(self._latest(log))

    def test_a_new_attempt_in_progress_hides_the_old_rejection(self):
        self.assertFalse(self._latest(self.FINGERPRINT + "Authenticating\n"))

    def test_missing_log_is_not_a_rejection(self):
        self.assertFalse(self._latest(None))

    # --- recovery halts on two consecutive fingerprints ---

    def _recover(self, fingerprints, maintenance=False):
        with patch.object(gc, "_latest_login_rejected_credentials",
                          side_effect=fingerprints), \
             patch.object(gc, "_is_ibkr_maintenance_window",
                          return_value=maintenance), \
             patch.object(gc, "do_restart_in_place", return_value=False) as r, \
             patch.object(gc, "_halt_for_operator") as halt, \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors() as errors:
            result = gc._recover_mode_in_place("probe")
        self.errors = errors
        return result, r, halt

    def test_two_consecutive_fingerprints_halt_after_one_relaunch(self):
        result, relaunch, halt = self._recover([True, True])
        self.assertFalse(result)
        self.assertEqual(relaunch.call_count, 1)
        halt.assert_called_once()
        self.assertIn("TWS_PASSWORD", halt.call_args.args[0])

    def test_one_fingerprint_gets_one_more_try(self):
        # Entry clean, first relaunch shows it, second relaunch shows it.
        result, relaunch, halt = self._recover([False, True, True])
        self.assertEqual(relaunch.call_count, 2)
        halt.assert_called_once()

    def test_the_fingerprint_halt_raises_the_alert_monitors_page_on(self):
        # Relaunched attempts run no diagnosis, so without this a halt from
        # two relaunches in a row carried no ALERT_LOGIN_FAILED at all.
        _result, _relaunch, halt = self._recover([False, True, True])
        alerts = [e for e in self.errors
                  if e.startswith("ALERT_LOGIN_FAILED ")
                  and 'reason="bad-credentials"' in e]
        self.assertEqual(len(alerts), 1)
        self.assertIn("IBKR-side stall", halt.call_args.args[0])

    def test_maintenance_window_fingerprints_never_halt(self):
        # Field report 2026-10-02: a server-side stall can leave the same
        # fingerprint, and IBKR's maintenance window is when one is likely.
        result, relaunch, halt = self._recover([True] * 4, maintenance=True)
        self.assertFalse(result)
        self.assertEqual(relaunch.call_count, gc._MODE_RECOVERY_ATTEMPTS)
        halt.assert_not_called()

    def test_interrupted_fingerprints_never_halt(self):
        result, relaunch, halt = self._recover([True, False, True, False])
        self.assertFalse(result)
        self.assertEqual(relaunch.call_count, gc._MODE_RECOVERY_ATTEMPTS)
        halt.assert_not_called()

    # --- Gateway's own rejection dialog halts where it is seen ---

    def _post_login(self, body):
        with patch.object(gc, "agent_windows",
                          return_value=[("x", "Login failed", True)]), \
             patch.object(gc, "agent_window", return_value=body), \
             patch.object(gc, "agent_click_in_window", return_value=True) as click, \
             patch.object(gc, "_halt_for_operator") as halt, \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors():
            gc.handle_post_login_dialogs(object())
        return click, halt

    def test_rejection_dialog_after_login_halts(self):
        click, halt = self._post_login(self.REJECTED)
        click.assert_called()  # dismissed first, so VNC shows the login form
        halt.assert_called_once()

    def test_password_expiry_warning_does_not_halt(self):
        _click, halt = self._post_login(
            "Your password will expire in 5 days.\nOK")
        halt.assert_not_called()

    def _relogin(self, body):
        with patch.object(gc, "agent_windows",
                          return_value=[("x", "Login", True)]), \
             patch.object(gc, "agent_window", return_value=body), \
             patch.object(gc, "agent_click_in_window", return_value=True), \
             patch.object(gc, "agent_wait_login_frame", return_value=True), \
             patch.object(gc, "handle_login", return_value=True), \
             patch.object(gc, "_halt_for_operator") as halt, \
             _capture_controller_errors():
            gc.attempt_inplace_relogin(object())
        return halt

    def test_rejection_dialog_during_relogin_halts(self):
        self._relogin(self.REJECTED).assert_called_once()

    def test_generic_login_failed_wording_does_not_halt(self):
        # Can also come from a second-factor failure: alert only.
        self._relogin("Login failed. Please try again.\nOK").assert_not_called()



class TestUpstreamWatchdog(unittest.TestCase):
    """Field report 2026-10-03: Gateway lost IBKR for ~17 h while /health
    said healthy, because the API port stays open when the upstream link is
    gone. The watchdog reads Gateway's own status label instead.
    """

    CONNECTED = [("IBKR Gateway", "Interactive Brokers API Server"),
                 ("IBKR Gateway", "connected"),
                 ("IBKR Gateway", "Market Data Farm"),
                 ("IBKR Gateway", "ON: usfarm"),
                 ("IBKR Gateway", "API Client"),
                 ("IBKR Gateway", "1 connected")]

    def setUp(self):
        gc._upstream_reset()
        gc._upstream_connected = None
        gc._upstream_grace_skipped_at = None
        gc._upstream_grace_kept_for = None
        gc._twofa_needs_operator = False
        self.prev_state = gc._current_state
        gc._current_state = gc.State.MONITORING
        self.addCleanup(self._restore)
        for p in (patch.dict(os.environ, {"UPSTREAM_RELAUNCH": "yes"}),
                  patch.object(gc, "_latest_login_rejected_credentials",
                               return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def _restore(self):
        gc._upstream_reset()
        gc._upstream_connected = None
        gc._upstream_grace_skipped_at = None
        gc._upstream_grace_kept_for = None
        gc._current_state = self.prev_state

    # --- reading Gateway's label ---

    def _read(self, labels):
        with patch.object(gc, "agent_labels", return_value=labels):
            return gc._read_upstream_connected()

    def test_reads_connected(self):
        self.assertIs(self._read(self.CONNECTED), True)

    def test_reads_disconnected(self):
        labels = list(self.CONNECTED)
        labels[1] = ("IBKR Gateway", "disconnected")
        self.assertIs(self._read(labels), False)

    def test_api_client_count_is_not_mistaken_for_the_server_state(self):
        # "1 connected" belongs to API Client; with the server label
        # missing the state is unknown, not connected.
        self.assertIsNone(self._read(self.CONNECTED[2:]))

    def test_only_known_values_count(self):
        # A blank, a new wording or a translation is unknown, never a
        # reason to relaunch (audit 2026-10-04).
        for value in ("", "connecting", "verbunden", "OFF"):
            labels = list(self.CONNECTED)
            labels[1] = ("IBKR Gateway", value)
            self.assertIsNone(self._read(labels), repr(value))

    def test_unreadable_agent_is_unknown(self):
        with patch.object(gc, "agent_labels", side_effect=OSError("gone")):
            self.assertIsNone(gc._read_upstream_connected())

    # --- the tick ---

    def _tick(self, reading, now, in_window=False, dialog=None):
        with patch.object(gc, "_read_upstream_connected", return_value=reading), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=in_window), \
             patch.object(gc, "_saved_session_refused_dialog", return_value=dialog), \
             patch.object(gc, "_capture_upstream_diagnostics") as cap, \
             _capture_controller_errors() as errors:
            due = gc._tick_result = gc._upstream_tick(now)
        return due, errors, cap

    def test_declares_after_the_full_grace_and_alerts_once(self):
        self._tick(False, 1000.0)
        due, errors, _ = self._tick(False, 1000.0 + gc._UPSTREAM_GRACE_SECONDS - 1)
        self.assertFalse(due)
        self.assertFalse(gc._upstream_recovery)
        due, errors, cap = self._tick(False, 1000.0 + gc._UPSTREAM_GRACE_SECONDS)
        self.assertTrue(due)
        self.assertTrue(gc._upstream_recovery)
        self.assertEqual(gc._current_state, gc.State.UPSTREAM_DOWN)
        self.assertEqual(sum(e.startswith("ALERT_UPSTREAM_DOWN ") for e in errors), 1)
        cap.assert_called_once()  # evidence logged before any relaunch
        _due, errors, _ = self._tick(False, 1000.0 + gc._UPSTREAM_GRACE_SECONDS + 30)
        self.assertFalse(any(e.startswith("ALERT_UPSTREAM_DOWN ") for e in errors))

    def test_any_other_reading_restarts_the_count(self):
        self._tick(False, 1000.0)
        self._tick(None, 1300.0)   # unreadable: the run is broken
        self._tick(False, 1330.0)
        due, _, _ = self._tick(False, 1330.0 + gc._UPSTREAM_GRACE_SECONDS - 1)
        self.assertFalse(due)
        due, _, _ = self._tick(False, 1330.0 + gc._UPSTREAM_GRACE_SECONDS)
        self.assertTrue(due)

    def test_reset_window_reports_the_truth_but_does_not_act(self):
        self._tick(False, 0.0, in_window=True)
        due, errors, _ = self._tick(False, 7200.0, in_window=True)
        self.assertFalse(due)
        self.assertFalse(gc._upstream_recovery)
        fields = gc._upstream_health_fields()
        self.assertIs(fields["upstream_connected"], False)
        self.assertIsNotNone(fields["upstream_down_seconds"])
        self.assertFalse(any(e.startswith("ALERT_") for e in errors))

    def test_grace_counts_only_time_outside_the_window(self):
        self._tick(False, 0.0, in_window=True)
        self._tick(False, 3600.0, in_window=False)   # window just ended
        due, _, _ = self._tick(False, 3600.0 + gc._UPSTREAM_GRACE_SECONDS - 1)
        self.assertFalse(due)
        due, _, _ = self._tick(False, 3600.0 + gc._UPSTREAM_GRACE_SECONDS)
        self.assertTrue(due)

    def test_refused_session_dialog_relaunches_without_the_grace(self):
        # Field reports, weekly re-authentications in a row: Gateway sat
        # behind this dialog for the whole grace, then the relaunch logged
        # in at the first try.
        self._tick(False, 1000.0)
        due, errors, cap = self._tick(False, 1030.0, dialog="IBKR Gateway")
        self.assertTrue(due)
        self.assertTrue(gc._upstream_recovery)
        self.assertEqual(gc._current_state, gc.State.UPSTREAM_DOWN)
        alert = [e for e in errors if e.startswith("ALERT_UPSTREAM_DOWN ")]
        self.assertEqual(len(alert), 1)
        self.assertIn("down_seconds=30 ", alert[0])
        cap.assert_called_once()

    def test_refused_session_dialog_after_the_window_waits_the_grace(self):
        # Logins right after the reset window get the full margin, dialog
        # or not.
        self._tick(False, 0.0, in_window=True)
        due, _, _ = self._tick(False, 3600.0, dialog="IBKR Gateway")
        self.assertFalse(due)
        due, _, _ = self._tick(False, 3600.0 + gc._UPSTREAM_GRACE_SECONDS - 1,
                               dialog="IBKR Gateway")
        self.assertFalse(due)
        due, _, _ = self._tick(False, 3600.0 + gc._UPSTREAM_GRACE_SECONDS,
                               dialog="IBKR Gateway")
        self.assertTrue(due)

    def _refused_then_relaunched_and_connected(self):
        """One refusal answered at once: the dialog at 1030, a relaunch
        that logs in, and a connected reading at 1150."""
        self._tick(False, 1000.0)
        due, _, _ = self._tick(False, 1030.0, dialog="IBKR Gateway")
        self.assertTrue(due)
        # What _upstream_relaunch does once the relaunch has logged in.
        gc._upstream_relaunches += 1
        gc._upstream_reset(keep_backoff=True)
        self._tick(True, 1150.0)
        self.assertEqual(gc._upstream_relaunches, 0)

    def test_second_refusal_within_the_hour_waits_the_grace(self):
        # A Gateway that logs in, reads connected and drops behind the
        # dialog again starts a new outage with the relaunch count at
        # zero. Without a limit every refusal is answered with a full
        # login a few minutes after the last one.
        self._refused_then_relaunched_and_connected()
        grace = gc._UPSTREAM_GRACE_SECONDS
        self._tick(False, 1180.0)
        with self.assertLogs(gc.log, "INFO") as logs:
            due, errors, _ = self._tick(False, 1210.0, dialog="IBKR Gateway")
            self.assertFalse(due)
            self.assertEqual(errors, [])
            due, _, _ = self._tick(False, 1180.0 + grace - 1,
                                   dialog="IBKR Gateway")
            self.assertFalse(due)
        said = [m for m in logs.output if "again within the hour" in m]
        self.assertEqual(len(said), 1, "said once per outage, not per check")
        due, errors, _ = self._tick(False, 1180.0 + grace,
                                    dialog="IBKR Gateway")
        self.assertTrue(due)
        alert = [e for e in errors if e.startswith("ALERT_UPSTREAM_DOWN ")]
        self.assertEqual(len(alert), 1)
        self.assertIn(f"down_seconds={grace} ", alert[0])

    def test_refusal_an_hour_after_the_last_skips_the_grace_again(self):
        self._refused_then_relaunched_and_connected()
        again = 1030.0 + gc._UPSTREAM_GRACE_SKIP_INTERVAL
        self._tick(False, again - 30)
        due, errors, _ = self._tick(False, again, dialog="IBKR Gateway")
        self.assertTrue(due)
        alert = [e for e in errors if e.startswith("ALERT_UPSTREAM_DOWN ")]
        self.assertIn("down_seconds=30 ", alert[0])

    def test_connected_reading_ends_recovery(self):
        self._tick(False, 0.0)
        self._tick(False, float(gc._UPSTREAM_GRACE_SECONDS))
        self.assertTrue(gc._upstream_recovery)
        due, _, _ = self._tick(True, gc._UPSTREAM_GRACE_SECONDS + 30.0)
        self.assertFalse(due)
        self.assertFalse(gc._upstream_recovery)
        self.assertEqual(gc._current_state, gc.State.MONITORING)
        self.assertIsNone(gc._upstream_health_fields()["upstream_down_seconds"])

    def test_unknown_reading_during_recovery_keeps_recovering(self):
        # After a failed relaunch the main window may not exist at all.
        self._tick(False, 0.0)
        self._tick(False, float(gc._UPSTREAM_GRACE_SECONDS))
        self._tick(None, gc._UPSTREAM_GRACE_SECONDS + 30.0)
        self.assertTrue(gc._upstream_recovery)

    def test_blip_is_logged_quietly_without_the_all_clear_token(self):
        # IBKR's nightly reset drops the link every night; only an outage
        # that raised ALERT_UPSTREAM_DOWN gets UPSTREAM_RESTORED.
        self._tick(False, 0.0)
        with patch.object(gc, "_read_upstream_connected", return_value=True), \
             self.assertLogs("controller", level="INFO") as cm:
            gc._upstream_tick(120.0)
        self.assertFalse(any("UPSTREAM_RESTORED" in m for m in cm.output))
        self.assertTrue(any("reconnected to IBKR after 120s" in m for m in cm.output))

    def test_without_unattended_login_it_reports_but_does_not_relaunch(self):
        # IB Key, passkey or VNC logins need a person: a relaunch would mean
        # a phone prompt at 2 AM or a halt. Report, don't act.
        with patch.dict(os.environ, {"UPSTREAM_RELAUNCH": ""}), \
             patch.object(gc, "TOTP_SECRET", ""):
            self._tick(False, 0.0)
            due, errors, cap = self._tick(False, float(gc._UPSTREAM_GRACE_SECONDS))
        self.assertFalse(due)
        self.assertFalse(gc._upstream_recovery)
        self.assertEqual(gc._current_state, gc.State.UPSTREAM_DOWN)
        alert = [e for e in errors if e.startswith("ALERT_UPSTREAM_DOWN ")]
        self.assertEqual(len(alert), 1)
        self.assertIn("not relaunching", alert[0])
        cap.assert_called_once()

    def test_unattended_login_relaunches_by_default(self):
        with patch.dict(os.environ, {"UPSTREAM_RELAUNCH": ""}), \
             patch.object(gc, "TOTP_SECRET", "JBSWY3DPEHPK3PXP"):
            self._tick(False, 0.0)
            due, _, _ = self._tick(False, float(gc._UPSTREAM_GRACE_SECONDS))
        self.assertTrue(due)

    def test_explicit_no_turns_relaunching_off(self):
        with patch.dict(os.environ, {"UPSTREAM_RELAUNCH": "no"}), \
             patch.object(gc, "TOTP_SECRET", "JBSWY3DPEHPK3PXP"):
            self.assertFalse(gc._upstream_relaunch_enabled())

    def test_reset_window_pushes_a_due_relaunch_past_its_end(self):
        gc._upstream_declared = True
        gc._upstream_recovery = True
        gc._upstream_next_relaunch_at = 100.0
        self._tick(False, 200.0, in_window=True)
        self.assertGreaterEqual(gc._upstream_next_relaunch_at,
                                200.0 + gc._UPSTREAM_GRACE_SECONDS)

    # --- relaunching ---

    def _relaunch(self, ok):
        with patch.object(gc, "do_restart_in_place", return_value=ok) as r, \
             patch.object(gc, "_halt_for_operator") as halt, \
             patch.object(gc, "_await_manual_login", return_value=False), \
             _capture_controller_errors():
            gc._upstream_relaunch()
        return r, halt

    def test_failed_relaunches_back_off_to_hourly(self):
        gc._upstream_recovery = True
        delays = []
        with patch.object(gc.time, "monotonic", return_value=0.0):
            for _ in range(5):
                self._relaunch(False)
                delays.append(gc._upstream_next_relaunch_at)
            countdown = gc._upstream_health_fields()["next_relaunch_in_seconds"]
        self.assertEqual(delays, [600, 1200, 2400, 3600, 3600])
        self.assertEqual(gc._current_state, gc.State.UPSTREAM_DOWN)
        self.assertEqual(countdown, 3600)

    def test_backoff_survives_a_relaunch_that_logged_in_but_did_not_reconnect(self):
        # Without this, a label that keeps reading disconnected after a good
        # login relaunched every ~11 minutes forever.
        gc._upstream_recovery = True
        gc._upstream_declared = True
        with patch.object(gc.time, "monotonic", return_value=0.0):
            self._relaunch(True)
        self.assertEqual(gc._upstream_relaunches, 1)
        self._tick(False, 1000.0)
        due, _, _ = self._tick(False, 1000.0 + gc._UPSTREAM_GRACE_SECONDS)
        self.assertFalse(due)   # next one waits, it doesn't fire at once
        self.assertEqual(gc._upstream_next_relaunch_at,
                         1000.0 + gc._UPSTREAM_GRACE_SECONDS + 600)

    def test_ccp_lockout_on_a_relaunch_goes_to_the_ccp_handling(self):
        gc._upstream_recovery = True
        prev = gc._ccp_lockout_streak
        self.addCleanup(setattr, gc, "_ccp_lockout_streak", prev)
        def relaunch_hits_ccp():
            gc._ccp_lockout_streak += 1
            return False
        with patch.object(gc, "do_restart_in_place", side_effect=relaunch_hits_ccp), \
             patch.object(gc, "_escalate_to_jvm_restart", return_value=False) as esc, \
             _capture_controller_errors():
            gc._upstream_relaunch()
        esc.assert_called_once()
        self.assertFalse(gc._upstream_recovery)

    def test_two_relaunches_with_the_credential_fingerprint_halt(self):
        gc._upstream_recovery = True
        with patch.object(gc, "_latest_login_rejected_credentials", return_value=True), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False):
            _r, halt = self._relaunch(False)
            halt.assert_not_called()
            _r, halt = self._relaunch(False)
            halt.assert_called_once()

    def test_successful_relaunch_ends_recovery(self):
        gc._upstream_recovery = True
        gc._upstream_down_since = 0.0
        with patch.object(gc.time, "monotonic", return_value=1890.0), \
             self.assertLogs("controller", level="INFO") as cm:
            self._relaunch(True)
        self.assertFalse(gc._upstream_recovery)
        self.assertEqual(gc._current_state, gc.State.MONITORING)
        # Both all-clear forms carry the same keys monitors parse.
        self.assertTrue(any("UPSTREAM_RESTORED mode=" in m
                            and "down_seconds=1890" in m and "relaunches=1" in m
                            for m in cm.output), cm.output)

    def test_operator_only_2fa_failure_still_halts(self):
        gc._upstream_recovery = True
        def fails_needing_operator():
            gc._twofa_needs_operator = True
            return False
        with patch.object(gc, "do_restart_in_place", side_effect=fails_needing_operator), \
             patch.object(gc, "_halt_for_operator") as halt, \
             patch.object(gc, "_await_manual_login", return_value=False), \
             _capture_controller_errors():
            gc._upstream_relaunch()
        halt.assert_called_once()

    def _capture(self, windows, dumps):
        with patch.object(gc, "agent_windows", return_value=windows), \
             patch.object(gc, "agent_window", side_effect=lambda t: dumps[t]), \
             patch.object(gc, "agent_labels", return_value=[]), \
             patch.object(gc, "_launcher_log_tail", return_value=[]), \
             self.assertLogs("controller", level="WARNING") as cm:
            gc._capture_upstream_diagnostics()
        return "\n".join(cm.output)

    def test_capture_keeps_a_same_titled_modal_text(self):
        # 2026-10-03: the error modal shared the main frame's title, and
        # WINDOW dumps both, frame first. A long frame must not crowd out
        # the modal's text.
        frame = "\n".join(["=== window=IBKR Gateway type=JFrame ==="]
                          + [f"  JLabel text=row {i}" for i in range(80)])
        modal = ("=== window=IBKR Gateway type=JDialog modal=true ===\n"
                 "  JTextArea text=Connection to server failed: Failed send "
                 "NSMsg - javax.net.ssl.SSLHandshakeException\n"
                 "  JButton text=OK")
        out = self._capture([("aw", "IBKR Gateway", False),
                             ("x", "IBKR Gateway", True)],
                            {"IBKR Gateway": f"OK\n{frame}\n{modal}\nEND"})
        self.assertIn("SSLHandshakeException", out)
        self.assertNotIn("row 79", out)

    def test_capture_reads_the_re_login_modal(self):
        # 2026-10-04: a differently titled modal after Gateway's own retries.
        dump = ("OK\n=== window=Re-login is required type=aY modal=true ===\n"
                "  JTextArea text=Your connection was lost. Would you like to "
                "re-login?\n  JButton text=Re-login\n  JButton text=Cancel\nEND")
        out = self._capture([("aw", "IBKR Gateway", False),
                             ("C", "Attempt 36: Authenticating...", False),
                             ("aY", "Re-login is required", True)],
                            {"Re-login is required": dump})
        self.assertIn("Your connection was lost", out)

    def test_health_reports_recovery_and_turns_unhealthy(self):
        gc._upstream_recovery = True
        gc._upstream_connected = False
        gc._current_state = gc.State.UPSTREAM_DOWN
        with patch.object(gc, "is_api_port_open", return_value=True), \
             patch.object(gc, "GATEWAY_PROC", MagicMock(**{"poll.return_value": None, "pid": 7})):
            snap = gc._build_health_snapshot()
        self.assertEqual(snap["status"], "unhealthy")
        self.assertEqual(snap["state"], "UPSTREAM_DOWN")
        self.assertIs(snap["upstream_recovery_active"], True)
        self.assertIs(snap["upstream_connected"], False)


class _StopLoop(Exception):
    pass


class TestMonitorLoopUpstream(unittest.TestCase):
    """The monitor loop end to end, on a fake clock: during an outage the
    watchdog owns recovery and the CCP escalation paths stay out of it."""

    def setUp(self):
        gc._upstream_reset()
        gc._upstream_connected = None
        gc._upstream_grace_skipped_at = None
        gc._upstream_grace_kept_for = None
        gc._twofa_needs_operator = False
        self.prev_state = gc._current_state
        gc._current_state = gc.State.MONITORING
        self.addCleanup(self._restore)
        for p in (patch.dict(os.environ, {"UPSTREAM_RELAUNCH": "yes"}),
                  patch.object(gc, "_latest_login_rejected_credentials",
                               return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def _restore(self):
        gc._upstream_reset()
        gc._upstream_connected = None
        gc._upstream_grace_skipped_at = None
        gc._upstream_grace_kept_for = None
        gc._current_state = self.prev_state

    def _run(self, seconds, reading=False, jvm_alive=True, port_open=True,
             relaunch_ok=False):
        clock = {"t": 0.0}

        def fake_sleep(dt):
            clock["t"] += dt
            if clock["t"] > seconds:
                raise _StopLoop()

        # Escalation paths end the run (they continue without sleeping, so
        # the fake clock would never reach the end), and the assertions
        # below then show they were reached.
        proc = MagicMock(pid=11, returncode=0)
        proc.poll.return_value = None if jvm_alive else 0
        with patch.object(gc.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(gc.time, "sleep", side_effect=fake_sleep), \
             patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_read_upstream_connected", return_value=reading), \
             patch.object(gc, "_is_ibkr_maintenance_window", return_value=False), \
             patch.object(gc, "_capture_upstream_diagnostics"), \
             patch.object(gc, "_logoff_backstop_boundary", return_value=None), \
             patch.object(gc, "is_api_port_open",
                          side_effect=lambda *_: port_open(gc._upstream_recovery)
                          if callable(port_open) else port_open), \
             patch.object(gc, "do_restart_in_place", return_value=relaunch_ok) as relaunch, \
             patch.object(gc, "_recover_jvm_or_escalate",
                          side_effect=_StopLoop) as recover, \
             patch.object(gc, "_escalate_to_jvm_restart",
                          side_effect=_StopLoop) as escalate, \
             patch.object(gc, "attempt_reauth") as reauth, \
             _capture_controller_errors() as errors:
            with self.assertRaises(_StopLoop):
                gc.monitor_loop(object())
        return relaunch, recover, escalate, reauth, errors

    def test_outage_relaunches_on_schedule(self):
        relaunch, recover, escalate, reauth, errors = self._run(2400)
        # First reading at 30 s, declared and relaunched at 630 s, again at
        # 1230 s; the next waits 1200 s, until 2430 s, past this run's end.
        self.assertEqual(relaunch.call_count, 2)
        self.assertEqual(sum(e.startswith("ALERT_UPSTREAM_DOWN ") for e in errors), 1)
        recover.assert_not_called()
        escalate.assert_not_called()

    def test_closed_port_during_recovery_is_not_escalated(self):
        # A relaunch that cannot log in leaves the port closed. Before the
        # outage is declared the port is open, as it was in the field.
        relaunch, recover, escalate, reauth, _ = self._run(
            2400, port_open=lambda recovering: not recovering)
        self.assertEqual(relaunch.call_count, 2)
        reauth.assert_not_called()
        recover.assert_not_called()
        escalate.assert_not_called()

    def test_dead_jvm_during_recovery_waits_for_the_watchdog(self):
        gc._upstream_recovery = True
        gc._upstream_next_relaunch_at = 10_000.0
        relaunch, recover, escalate, _, _ = self._run(900, reading=None, jvm_alive=False)
        recover.assert_not_called()
        escalate.assert_not_called()
        relaunch.assert_not_called()

    def test_gateway_self_restart_during_recovery_is_adopted(self):
        # Issue #23: Gateway's own nightly restart must be adopted, or the
        # next relaunch starts a second Gateway beside it.
        gc._upstream_recovery = True
        gc._upstream_declared = True
        gc._upstream_next_relaunch_at = 10_000.0
        self.addCleanup(setattr, gc, "_upstream_dead_jvm", None)
        with patch.object(gc, "_adopt_self_restarted_gateway",
                          return_value=False) as adopt:
            self._run(300, reading=None, jvm_alive=False)
        adopt.assert_called_once()   # once per exited JVM, not every loop

    def test_a_halt_on_another_thread_stops_the_loop(self):
        # A login the command server started can halt on its own thread;
        # the monitor loop must not go on recovering with the same login.
        gc._current_state = gc.State.HALTED
        relaunch, recover, escalate, reauth, _ = self._run(
            1200, reading=False, jvm_alive=False, port_open=False)
        relaunch.assert_not_called()
        recover.assert_not_called()
        escalate.assert_not_called()
        reauth.assert_not_called()

    def test_healthy_upstream_never_relaunches(self):
        relaunch, recover, escalate, reauth, errors = self._run(3000, reading=True)
        relaunch.assert_not_called()
        self.assertFalse(any(e.startswith("ALERT_") for e in errors))


class TestLogoffBackstop(unittest.TestCase):
    """Gateway's Lock and Exit timer fired on 1 of 5 observed days. When the
    same JVM is still up 5 minutes past AUTO_LOGOFF_TIME, log off for it."""

    def setUp(self):
        self.prev = (gc._JVM_STARTED_WALL, gc._logoff_backstop_done_for,
                     gc._logoff_backstop_warned, gc._logoff_backstop_armed,
                     gc._logoff_backstop_armed_at)
        gc._logoff_backstop_done_for = None
        gc._logoff_backstop_warned = False
        gc._logoff_backstop_armed = True  # as after a verified read-back
        self.addCleanup(self._restore)

    def _restore(self):
        (gc._JVM_STARTED_WALL, gc._logoff_backstop_done_for,
         gc._logoff_backstop_warned, gc._logoff_backstop_armed,
         gc._logoff_backstop_armed_at) = self.prev

    def test_parses_the_formats_operators_use(self):
        p = gc._parse_wall_clock
        self.assertEqual(p("05:01 PM"), (17, 1))
        self.assertEqual(p("5:01 pm"), (17, 1))
        self.assertEqual(p("12:00 AM"), (0, 0))
        self.assertEqual(p("12:30 PM"), (12, 30))
        self.assertEqual(p("11:39 AM"), (11, 39))
        self.assertEqual(p("17:01"), (17, 1))
        self.assertEqual(p("00:30"), (0, 30))

    def test_refuses_what_it_would_have_to_guess(self):
        for v in ("05:01", "12:00", "13:01 PM", "25:00", "17:61", "", "noon"):
            self.assertIsNone(gc._parse_wall_clock(v), v)

    def _boundary(self, now, started, env=None):
        env = {"AUTO_LOGOFF_TIME": "05:01 PM", "AUTO_RESTART_TIME": "", **(env or {})}
        gc._JVM_STARTED_WALL = started
        gc._logoff_backstop_armed_at = started
        with patch.dict(os.environ, env):
            return gc._logoff_backstop_boundary(now)

    def test_acts_five_minutes_after_a_missed_boundary(self):
        day = datetime(2026, 10, 2)
        started = day.replace(hour=13, minute=57)
        self.assertIsNone(self._boundary(day.replace(hour=17, minute=5, second=59), started))
        b = self._boundary(day.replace(hour=17, minute=6), started)
        self.assertEqual(b, day.replace(hour=17, minute=1))

    def test_a_jvm_started_after_the_boundary_waits_for_tomorrow(self):
        day = datetime(2026, 10, 2)
        self.assertIsNone(self._boundary(day.replace(hour=17, minute=40),
                                         day.replace(hour=17, minute=30)))

    def test_acts_once_per_boundary(self):
        day = datetime(2026, 10, 2)
        gc._logoff_backstop_done_for = day.replace(hour=17, minute=1)
        self.assertIsNone(self._boundary(day.replace(hour=17, minute=20),
                                         day.replace(hour=9)))

    def test_never_acts_unless_gateway_confirmed_the_users_time(self):
        # The operator's rule: nobody gets a logoff they didn't set. Not
        # armed covers Gateway in auto-restart mode (no logoff field), an
        # AM value stored as PM, and a read-back that failed or couldn't run.
        gc._logoff_backstop_armed = False
        day = datetime(2026, 10, 2)
        self.assertIsNone(self._boundary(day.replace(hour=17, minute=20),
                                         day.replace(hour=9)))

    def test_no_logoff_time_set_means_no_backstop(self):
        day = datetime(2026, 10, 2)
        self.assertIsNone(self._boundary(day.replace(hour=17, minute=20),
                                         day.replace(hour=9),
                                         {"AUTO_LOGOFF_TIME": ""}))

    def _config(self, verified, env):
        base = {"AUTO_LOGOFF_TIME": "", "AUTO_RESTART_TIME": "",
                "TWS_MASTER_CLIENT_ID": "", "READ_ONLY_API": ""}
        gc._logoff_backstop_armed = False
        with patch.dict(os.environ, {**base, **env}), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=True), \
             patch.object(gc, "agent_settext_by_label", return_value=True), \
             patch.object(gc, "_config_close", return_value=True), \
             patch.object(gc, "_wait_config_committed", return_value=True), \
             patch.object(gc, "_verify_lock_exit_time_persisted", return_value=verified), \
             patch.object(gc, "_gateway_zone_matches_local", return_value=True), \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors():
            gc.handle_post_login_config()
        return gc._logoff_backstop_armed

    def test_config_step_arms_only_on_a_verified_logoff_time(self):
        self.assertTrue(self._config(True, {"AUTO_LOGOFF_TIME": "05:01 PM"}))
        self.assertFalse(self._config(False, {"AUTO_LOGOFF_TIME": "11:39 AM"}))
        self.assertFalse(self._config(None, {"AUTO_LOGOFF_TIME": "05:01 PM"}))
        # A verified restart time is Gateway's own restart, not a logoff.
        self.assertFalse(self._config(True, {"AUTO_RESTART_TIME": "11:45 PM"}))

    def test_a_new_jvm_starts_disarmed(self):
        gc._logoff_backstop_armed = True
        with patch.object(gc, "find_gateway_launcher", return_value="/x/ibgateway"), \
             patch.object(gc.subprocess, "Popen", return_value=MagicMock(pid=5)), \
             patch("builtins.open", MagicMock()), \
             patch.object(gc.os, "makedirs"), \
             _capture_controller_errors():
            try:
                gc.launch_gateway()
            except Exception:
                pass
        self.assertFalse(gc._logoff_backstop_armed)

    def test_a_session_that_logged_in_after_the_boundary_is_left_alone(self):
        # JVM launched 16:50, login held up until 17:25 by a CCP backoff or
        # a 2FA wait: Gateway would log it off tomorrow, so must we.
        day = datetime(2026, 10, 2)
        gc._JVM_STARTED_WALL = day.replace(hour=16, minute=50)
        with patch.dict(os.environ, {"AUTO_LOGOFF_TIME": "05:01 PM",
                                     "AUTO_RESTART_TIME": ""}):
            gc._logoff_backstop_armed_at = day.replace(hour=17, minute=25)
            self.assertIsNone(gc._logoff_backstop_boundary(day.replace(hour=17, minute=26)))

    def test_not_more_than_an_hour_late(self):
        day = datetime(2026, 10, 2)
        self.assertIsNone(self._boundary(day.replace(hour=18, minute=2),
                                         day.replace(hour=9)))

    def test_a_boundary_just_before_midnight_still_fires(self):
        day = datetime(2026, 10, 2)
        b = self._boundary(datetime(2026, 10, 3, 0, 4), day.replace(hour=9),
                           {"AUTO_LOGOFF_TIME": "11:58 PM"})
        self.assertEqual(b, day.replace(hour=23, minute=58))

    def test_zone_mismatch_keeps_it_off(self):
        import tempfile as _tf
        with _tf.TemporaryDirectory() as d:
            with open(os.path.join(d, "jts.ini"), "w") as f:
                f.write("[IBGateway]\nTimeZone=Pacific/Kiritimati\n")
            with patch.object(gc, "JTS_CONFIG_DIR", d), \
                 self.assertLogs("controller", level="WARNING"):
                self.assertFalse(gc._gateway_zone_matches_local())
            with open(os.path.join(d, "jts.ini"), "w") as f:
                f.write("[IBGateway]\n")
            with patch.object(gc, "JTS_CONFIG_DIR", d):
                self.assertTrue(gc._gateway_zone_matches_local())

    def test_config_step_does_not_arm_on_a_zone_mismatch(self):
        base = {"AUTO_LOGOFF_TIME": "05:01 PM", "AUTO_RESTART_TIME": "",
                "TWS_MASTER_CLIENT_ID": "", "READ_ONLY_API": ""}
        gc._logoff_backstop_armed = False
        with patch.dict(os.environ, base), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=True), \
             patch.object(gc, "agent_settext_by_label", return_value=True), \
             patch.object(gc, "_config_close", return_value=True), \
             patch.object(gc, "_wait_config_committed", return_value=True), \
             patch.object(gc, "_verify_lock_exit_time_persisted", return_value=True), \
             patch.object(gc, "_gateway_zone_matches_local", return_value=False), \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors():
            gc.handle_post_login_config()
        self.assertFalse(gc._logoff_backstop_armed)

    def _visible(self, expected, summary):
        dump = f"OK\n  JLabel text=Set Auto Log Off Time (HH:MM)\n  JLabel text=at {summary}\nEND"
        with patch.object(gc, "agent_window", return_value=dump):
            return gc._lock_exit_time_visible(expected)

    def test_read_back_compares_am_pm_times_exactly(self):
        self.assertFalse(self._visible("1:01 PM", "11:01 PM"))   # was a substring hit
        self.assertTrue(self._visible("5:01 PM", "05:01 PM"))
        self.assertTrue(self._visible("05:01 PM", "05:01 PM"))
        self.assertFalse(self._visible("11:39 AM", "11:39 PM"))
        self.assertTrue(self._visible("05:01", "05:01 PM"))     # bare: substring as before

    def test_restart_mode_is_left_to_adoption(self):
        day = datetime(2026, 10, 2)
        self.assertIsNone(self._boundary(day.replace(hour=17, minute=20),
                                         day.replace(hour=9),
                                         {"AUTO_RESTART_TIME": "11:45 PM"}))

    def test_a_24_hour_time_does_not_arm_it(self):
        # The read-back would match only the typed text, not how Gateway
        # read it, so the backstop stays off for "17:01".
        day = datetime(2026, 10, 2)
        with _capture_controller_errors():
            self.assertIsNone(self._boundary(day.replace(hour=17, minute=20),
                                             day.replace(hour=9),
                                             {"AUTO_LOGOFF_TIME": "17:01"}))

    def test_ambiguous_time_is_refused_with_one_warning(self):
        day = datetime(2026, 10, 2)
        with self.assertLogs("controller", level="WARNING") as cm:
            self.assertIsNone(self._boundary(day.replace(hour=17, minute=20),
                                             day.replace(hour=9),
                                             {"AUTO_LOGOFF_TIME": "05:01"}))
            self._boundary(day.replace(hour=17, minute=21), day.replace(hour=9),
                           {"AUTO_LOGOFF_TIME": "05:01"})
            gc.log.warning("end")
        self.assertEqual(sum("Logoff backstop off" in m for m in cm.output), 1)

    def test_run_logs_off_cleanly_and_says_so(self):
        proc = MagicMock(pid=24)
        proc.poll.return_value = None
        gc._JVM_STARTED_WALL = datetime(2026, 10, 2, 13, 57)
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_attempt_clean_logout",
                          return_value=(True, "succeeded", "exited")), \
             self.assertLogs("controller", level="INFO") as cm:
            gc._run_logoff_backstop(datetime(2026, 10, 2, 17, 1))
        self.assertTrue(any("LOGOFF_BACKSTOP mode=" in m and "boundary=17:01" in m
                            for m in cm.output))
        proc.terminate.assert_not_called()

    def test_run_falls_back_to_sigterm(self):
        proc = MagicMock(pid=24)
        proc.poll.return_value = None
        gc._JVM_STARTED_WALL = datetime(2026, 10, 2, 13, 57)
        with patch.object(gc, "GATEWAY_PROC", proc), \
             patch.object(gc, "_attempt_clean_logout",
                          return_value=(False, "failed_timeout", "stalled")), \
             self.assertLogs("controller", level="INFO"):
            gc._run_logoff_backstop(datetime(2026, 10, 2, 17, 1))
        proc.terminate.assert_called_once()
        proc.kill.assert_not_called()

class TestApiPortFromEnvAndProduct(unittest.TestCase):
    """Issue #58: the API port assumed Gateway's 4001/4002, so with TWS
    every readiness and health check probed a port TWS doesn't listen on."""

    def _port(self, env, product="gateway", mode="live"):
        with patch.dict(os.environ, env), \
             patch.object(gc, "GATEWAY_OR_TWS", product), \
             patch.object(gc, "TRADING_MODE", mode):
            return gc.api_port_for_mode()

    def test_run_sh_export_wins(self):
        # run.sh exports API_PORT per mode; on Gateway it is 4001 / 4002,
        # so nothing changes there.
        self.assertEqual(self._port({"API_PORT": "4001"}), 4001)
        self.assertEqual(self._port({"API_PORT": "7497"}, "tws", "paper"), 7497)
        # A port that differs from every default, so the export is what's read.
        self.assertEqual(self._port({"API_PORT": "4011"}), 4011)

    def test_product_defaults_without_the_export(self):
        self.assertEqual(self._port({"API_PORT": ""}), 4001)
        self.assertEqual(self._port({"API_PORT": ""}, mode="paper"), 4002)
        self.assertEqual(self._port({"API_PORT": ""}, "tws"), 7496)
        self.assertEqual(self._port({"API_PORT": ""}, "tws", "paper"), 7497)

    def test_garbage_falls_back_to_the_default(self):
        self.assertEqual(self._port({"API_PORT": "abc"}), 4001)
        self.assertEqual(self._port({"API_PORT": "99999"}, "tws"), 7496)


class TestIncomingConnectionDialog(unittest.TestCase):
    """Issue #58: TWS_ACCEPT_INCOMING, as IBC's AcceptIncomingConnectionAction:
    a label containing "Accept incoming connection"; accept clicks OK or Yes,
    reject clicks No, manual (the default) leaves it alone."""

    LABEL = ("Accept Incoming Connection",
             "Accept incoming connection attempt from 172.17.0.5?")
    WINDOWS = [("aw", "Trader Workstation", False),
               ("x", "Accept Incoming Connection", True)]

    def setUp(self):
        gc._incoming_last_windows = None
        gc._incoming_warned.clear()

    def _handle(self, action, labels=None, click=True, windows=None):
        with patch.dict(os.environ, {"TWS_ACCEPT_INCOMING": action}), \
             patch.object(gc, "agent_windows", return_value=windows or self.WINDOWS) as wins, \
             patch.object(gc, "agent_labels",
                          return_value=[self.LABEL] if labels is None else labels) as lab, \
             patch.object(gc, "agent_click_in_window",
                          side_effect=(lambda t, b: click(b)) if callable(click)
                          else (lambda t, b: click)) as clk, \
             _capture_controller_errors():
            done = gc._handle_incoming_connection_dialog()
        return done, wins, lab, clk

    def test_manual_and_unset_do_nothing(self):
        for action in ("", "manual", "MANUAL"):
            done, wins, _lab, clk = self._handle(action)
            self.assertFalse(done)
            wins.assert_not_called()
            clk.assert_not_called()

    def test_accept_clicks_ok(self):
        done, _w, _l, clk = self._handle("accept")
        self.assertTrue(done)
        clk.assert_called_once_with("Accept Incoming Connection", "OK")

    def test_accept_falls_back_to_yes(self):
        done, _w, _l, clk = self._handle("Accept", click=lambda b: b == "Yes")
        self.assertTrue(done)
        self.assertEqual([c.args[1] for c in clk.call_args_list], ["OK", "Yes"])

    def test_reject_clicks_no(self):
        done, _w, _l, clk = self._handle("reject")
        self.assertTrue(done)
        clk.assert_called_once_with("Accept Incoming Connection", "No")

    def test_no_dialog_no_click(self):
        done, _w, _l, clk = self._handle("accept", labels=[])
        self.assertFalse(done)
        clk.assert_not_called()

    def test_labels_read_only_when_the_window_list_changes(self):
        self._handle("accept", labels=[])                 # nothing there
        _d, _w, lab, _c = self._handle("accept", labels=[])
        lab.assert_not_called()                            # same windows: skip
        _d, _w, lab, _c = self._handle(
            "accept", windows=self.WINDOWS + [("y", "Other", True)])
        lab.assert_called_once()

    def test_two_dialogs_with_the_title_are_left_alone(self):
        # "Yes" could otherwise land on the other dialog (a confirmation).
        windows = [("aw", "IBKR Gateway", False),
                   ("x", "IBKR Gateway", True),
                   ("y", "IBKR Gateway", True)]
        done, _w, _l, clk = self._handle(
            "accept", labels=[("IBKR Gateway", self.LABEL[1])], windows=windows)
        self.assertFalse(done)
        clk.assert_not_called()

    def test_main_frame_sharing_the_title_is_refused(self):
        # If the dialog only has Yes/No, the "OK" pass would fall through
        # to the main frame with the same title (security audit 2026-10-09).
        windows = [("aw", "IBKR Gateway", False), ("x", "IBKR Gateway", True)]
        done, _w, _l, clk = self._handle(
            "accept", labels=[("IBKR Gateway", self.LABEL[1])], windows=windows)
        self.assertFalse(done)
        clk.assert_not_called()

    def test_empty_title_is_refused(self):
        # "" is contained in every title, so the click could land anywhere.
        done, _w, _l, clk = self._handle(
            "accept", labels=[("", self.LABEL[1])],
            windows=[("aw", "Trader Workstation", False), ("x", "", True)])
        self.assertFalse(done)
        clk.assert_not_called()

    def test_invalid_value_is_left_to_the_operator(self):
        with self.assertLogs("controller", level="WARNING") as cm:
            done, wins, _l, clk = self._handle("yes")
            self._handle("yes")
        self.assertFalse(done)
        clk.assert_not_called()
        self.assertEqual(sum("not understood" in m for m in cm.output), 1)

    def test_monitor_pause_checks_every_second_only_when_set(self):
        with patch.dict(os.environ, {"TWS_ACCEPT_INCOMING": ""}), \
             patch.object(gc.time, "sleep") as sl, \
             patch.object(gc, "_handle_incoming_connection_dialog") as h:
            gc._sleep_watching_incoming(5)
        sl.assert_called_once_with(5)
        h.assert_not_called()
        with patch.dict(os.environ, {"TWS_ACCEPT_INCOMING": "accept"}), \
             patch.object(gc.time, "sleep") as sl, \
             patch.object(gc, "_handle_incoming_connection_dialog") as h, \
             _capture_controller_errors():
            gc._sleep_watching_incoming(5)
        self.assertEqual(sl.call_count, 5)
        self.assertEqual(h.call_count, 5)

class TestRedactLogsUsernames(unittest.TestCase):
    """The upstream watchdog logs dialog text and launcher.log lines
    verbatim; configured usernames must not reach docker logs."""

    def test_usernames_are_masked(self):
        with patch.dict(os.environ, {"TWS_USERID": "liveuser9",
                                     "TWS_USERID_PAPER": "paperuser7"}):
            out = gc._redact_logs("login liveuser9 / paperuser7 for U1234567")
        self.assertNotIn("liveuser9", out)
        self.assertNotIn("paperuser7", out)
        self.assertNotIn("1234567", out)
        self.assertEqual(out.count("[USER]"), 2)

    def test_usernames_are_masked_in_any_case(self):
        with patch.dict(os.environ, {"TWS_USERID": "LiveUser9", "TWS_USERID_PAPER": ""}):
            self.assertNotIn("liveuser9", gc._redact_logs("user liveuser9 / LIVEUSER9").lower())

    def test_advisor_and_broker_accounts_are_masked(self):
        for acct in ("F1234567", "DF1234567", "I1234567", "DI1234567", "DU1234567"):
            self.assertNotIn("1234567", gc._redact_logs(f"account {acct}"), acct)

    def test_short_or_empty_names_are_not_used(self):
        # A one- or two-character value would mangle ordinary text.
        with patch.dict(os.environ, {"TWS_USERID": "ab", "TWS_USERID_PAPER": ""}):
            self.assertEqual(gc._redact_logs("about cabs"), "about cabs")

class TestSecurityHardening(unittest.TestCase):
    """Security audit 2026-10-09."""

    def setUp(self):
        self.prev_state = gc._current_state
        self.addCleanup(setattr, gc, "_current_state", self.prev_state)

    # --- the command server can't undo a halt or overlap a relaunch ---

    def test_commands_refuse_to_log_in_while_halted(self):
        gc._current_state = gc.State.HALTED
        with patch.object(gc, "do_restart_in_place") as restart, \
             patch.object(gc, "attempt_reauth") as reauth:
            self.assertTrue(gc._handle_command("RESTART").startswith("ERR RESTART: halted"))
            self.assertTrue(gc._handle_command("RECONNECTACCOUNT").startswith(
                "ERR RECONNECTACCOUNT: halted"))
        restart.assert_not_called()
        reauth.assert_not_called()

    def test_restart_refused_while_another_relaunch_runs(self):
        gc._current_state = gc.State.MONITORING
        held, release = threading.Event(), threading.Event()
        def hold():
            with gc._restart_lock:
                held.set()
                release.wait(5)
        t = threading.Thread(target=hold, daemon=True)
        t.start()
        held.wait(5)
        try:
            with patch.object(gc, "do_restart_in_place") as restart:
                reply = gc._handle_command("RESTART")
            self.assertIn("already in progress", reply)
            restart.assert_not_called()
        finally:
            release.set()
            t.join(5)

    def test_relaunch_lock_is_reentrant(self):
        # TWOFA_TIMEOUT_ACTION=restart relaunches from inside a relaunch.
        calls = []
        def relaunch():
            calls.append(1)
            return gc.do_restart_in_place() if len(calls) == 1 else True
        result = {}
        def run():
            with patch.object(gc, "_teardown_jvm_for_restart"), \
                 patch.object(gc, "_relaunch_and_login_in_place", side_effect=relaunch):
                result["ok"] = gc.do_restart_in_place()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "nested relaunch deadlocked")
        self.assertTrue(result.get("ok"))

    # --- /health can't be stalled by an idle connection ---

    def test_idle_connection_does_not_stall_ready(self):
        import socket as _socket
        import urllib.request as _url
        prev = (gc._health_server_thread, gc._health_server_httpd)
        gc._health_server_thread = gc._health_server_httpd = None
        with patch.dict(os.environ, {"CONTROLLER_HEALTH_SERVER_PORT": "0",
                                     "CONTROLLER_HEALTH_SERVER_HOST": "127.0.0.1"}):
            gc.start_health_server()
        httpd = gc._health_server_httpd
        try:
            self.assertIsNotNone(httpd)
            port = httpd.server_address[1]
            idle = _socket.create_connection(("127.0.0.1", port))   # sends nothing
            try:
                with _url.urlopen(f"http://127.0.0.1:{port}/ready", timeout=3) as r:
                    self.assertEqual(r.status, 200)
            finally:
                idle.close()
        finally:
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            gc._health_server_thread, gc._health_server_httpd = prev

    # --- Gateway's JVM doesn't get the controller's secrets ---

    def test_secrets_stay_out_of_gateways_environment(self):
        secrets = {"TWS_PASSWORD": "pw1", "TWS_PASSWORD_PAPER": "pw2",
                   "TWOFACTOR_CODE": "JBSWY3DPEHPK3PXP",
                   "CONTROLLER_COMMAND_SERVER_AUTH_TOKEN": "tok",
                   "VNC_SERVER_PASSWORD": "vnc"}
        with patch.dict(os.environ, secrets), \
             patch.object(gc, "find_gateway_launcher", return_value="/x/ibgateway"), \
             patch.object(gc, "apply_warm_state"), \
             patch.object(gc, "ensure_jts_ini"), \
             patch.object(gc.subprocess, "Popen", return_value=MagicMock(pid=5)) as popen, \
             patch("builtins.open", MagicMock()), \
             _capture_controller_errors():
            try:
                gc.launch_gateway()
            except Exception:
                pass
        self.assertTrue(popen.called, "launch_gateway never reached Popen")
        env = popen.call_args.kwargs.get("env", {})
        for k in secrets:
            self.assertNotIn(k, env, k)

class TestExistingSessionDuringApiWait(unittest.TestCase):
    """Issue #63: with TOTP, IBKR reports a competing session only after
    the code is accepted, so "Existing session detected" appeared while the
    controller waited for the API port, where nothing looked for it."""

    DIALOG = [("C", "Authenticating...", False), ("aw", "IBKR Gateway", False),
              ("aS", "Existing session detected", True)]

    def _wait(self, dismiss_on_answer, port_opens_after_answer):
        state = {"answered": False}
        clock = {"t": 0.0}

        def answer():
            state["answered"] = True
            return True

        def windows():
            gone = state["answered"] and dismiss_on_answer
            return self.DIALOG[:2] if gone else self.DIALOG

        def sleep(dt):
            clock["t"] += dt

        with patch.object(gc.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(gc.time, "sleep", side_effect=sleep), \
             patch.object(gc, "is_api_port_open",
                          side_effect=lambda *_: port_opens_after_answer and state["answered"]), \
             patch.object(gc, "agent_list", return_value=([], [])), \
             patch.object(gc, "agent_windows", side_effect=windows), \
             patch.object(gc, "handle_existing_session_dialog", side_effect=answer) as h, \
             _capture_controller_errors():
            ok = gc.wait_for_api_port(timeout=30)
        return ok, h

    def test_dialog_is_answered_and_the_port_then_opens(self):
        ok, h = self._wait(dismiss_on_answer=True, port_opens_after_answer=True)
        self.assertTrue(ok)
        h.assert_called_once()

    def test_a_poll_without_the_dialog_records_that_it_closed(self):
        # After the controller continued past a prompt, a poll that no
        # longer lists it means a later prompt is IBKR asking again.
        gc._existing_session_continued_this_jvm = True
        gc._existing_session_closed_after_continue = False
        self.addCleanup(setattr, gc, "_existing_session_continued_this_jvm", False)
        self.addCleanup(setattr, gc, "_existing_session_closed_after_continue", False)
        self._wait(dismiss_on_answer=True, port_opens_after_answer=False)
        self.assertTrue(gc._existing_session_closed_after_continue)

    def test_a_dialog_left_up_is_handled_once_not_every_poll(self):
        # A dialog that stays up must not be re-handled (and re-logged)
        # every half second for the rest of the wait.
        ok, h = self._wait(dismiss_on_answer=False, port_opens_after_answer=False)
        self.assertFalse(ok)
        h.assert_called_once()

    def test_manual_action_clicks_nothing(self):
        clock = {"t": 0.0}
        with patch.dict(os.environ, {"EXISTING_SESSION_DETECTED_ACTION": "manual"}), \
             patch.object(gc.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(gc.time, "sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)), \
             patch.object(gc, "is_api_port_open", return_value=False), \
             patch.object(gc, "agent_list", return_value=([], [])), \
             patch.object(gc, "agent_windows", return_value=self.DIALOG), \
             patch.object(gc, "agent_click_in_window") as click, \
             _capture_controller_errors():
            self.assertFalse(gc.wait_for_api_port(timeout=10))
        click.assert_not_called()

    def test_vnc_rescue_window_leaves_the_dialog_to_the_operator(self):
        clock = {"t": 0.0}
        with patch.object(gc.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(gc.time, "sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)), \
             patch.object(gc, "is_api_port_open", return_value=False), \
             patch.object(gc, "agent_list", return_value=([], [])), \
             patch.object(gc, "agent_windows", return_value=self.DIALOG), \
             patch.object(gc, "handle_existing_session_dialog") as h, \
             _capture_controller_errors():
            gc._await_manual_login(timeout=10)
        h.assert_not_called()

    def test_no_dialog_no_handling(self):
        clock = {"t": 0.0}
        with patch.object(gc.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(gc.time, "sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)), \
             patch.object(gc, "is_api_port_open", side_effect=[False, True]), \
             patch.object(gc, "agent_list", return_value=([], [])), \
             patch.object(gc, "agent_windows", return_value=self.DIALOG[:2]), \
             patch.object(gc, "handle_existing_session_dialog") as h, \
             _capture_controller_errors():
            self.assertTrue(gc.wait_for_api_port(timeout=30))
        h.assert_not_called()


class TestCompetingSessionDiagnosis(unittest.TestCase):
    """Issue #63: a competing session was diagnosed as an SSL handshake
    failure, because SSL errors from other requests sit in the log."""

    LOG = ("09:40:01 SSLHandshakeException fetching a misc URL\n"
           "09:50:14 Authenticating\n"
           "09:50:15 Passed token authentication.\n"
           "09:50:15 Authentication completed.\n"
           "09:50:15 Competition detected: from IP=203.0.113.9 logged at=...\n")

    def _diagnose(self, content):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "launcher.log"), "w") as f:
                f.write(content)
            with patch.object(gc, "JTS_CONFIG_DIR", d), \
                 _capture_controller_errors() as errors:
                gc._diagnose_login_failure()
        return errors

    def test_competing_session_wins_over_old_ssl_noise(self):
        errors = self._diagnose(self.LOG)
        self.assertTrue(any("COMPETING SESSION" in e for e in errors))
        self.assertFalse(any("SSL HANDSHAKE" in e for e in errors))
        self.assertFalse(any("203.0.113.9" in e for e in errors))  # no IP echoed

    def test_competition_in_an_earlier_attempt_does_not_count(self):
        # The latest attempt timed out with no answer: that is what gets
        # diagnosed, not the earlier competition or the older SSL noise.
        log = self.LOG + "09:55:00 Authenticating\n09:55:20 AuthTimeoutMonitor-CCP: Timeout!\n"
        errors = self._diagnose(log)
        self.assertTrue(any("SILENTLY DROPPED" in e for e in errors), errors)
        self.assertFalse(any("COMPETING SESSION" in e for e in errors))
        self.assertFalse(any("SSL HANDSHAKE" in e for e in errors))


class TestAutoRestartSelection(unittest.TestCase):
    """Issue #65: Gateway starts in Auto logoff mode (11:45 PM), and the
    restart time field only exists once "Auto restart" is selected. With
    exactly one time set, the env decides the mode."""

    LOGOFF = "Set Auto Log Off Time (HH:MM)"
    RESTART = "Set Auto Restart Time (HH:MM)"

    def _config(self, env, shown, field_appears=True, write_ok=True,
                already_selected=False, switch_back_fails=False):
        panel = {"label": shown}
        radios = []

        def request(cmd):
            name = cmd.split("|")[1]
            radios.append(name)
            if name not in ("Auto restart", "Auto logoff", "AM", "PM"):
                return "ERR not_found"
            if switch_back_fails and name.startswith("Auto l"):
                return "ERR not_found"   # the switch back to Auto logoff fails
            if name.startswith("Auto r") and field_appears:
                if panel["label"] == self.RESTART and already_selected:
                    return "OK unchanged value=true"
                panel["label"] = self.RESTART
            if name.startswith("Auto l") and field_appears:
                panel["label"] = self.LOGOFF
            if already_selected and name.startswith("Auto r"):
                return "OK unchanged value=true"
            return "OK changed from=false to=true"

        base = {"AUTO_LOGOFF_TIME": "", "AUTO_RESTART_TIME": "",
                "TWS_MASTER_CLIENT_ID": "", "READ_ONLY_API": ""}
        with patch.dict(os.environ, {**base, **env}), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=True), \
             patch.object(gc, "_lock_exit_label_shown",
                          side_effect=lambda label: panel["label"] == label), \
             patch.object(gc, "agent_settext_by_label",
                          side_effect=lambda t, label, v: (write_ok and panel["label"] == label)
                          if label in (self.LOGOFF, self.RESTART) else True) as st, \
             patch.object(gc, "_agent_request", side_effect=request), \
             patch.object(gc, "_config_close", return_value=True) as close, \
             patch.object(gc, "_wait_config_committed", return_value=True), \
             patch.object(gc, "_verify_lock_exit_time_persisted", return_value=True), \
             patch.object(gc, "_gateway_zone_matches_local", return_value=True), \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors() as errors:
            gc.handle_post_login_config()
        self.closed_with = [c.args[0] if c.args else "OK" for c in close.call_args_list]
        return radios, st, errors, panel["label"]

    def test_restart_time_alone_selects_auto_restart_first(self):
        radios, st, _e, label = self._config({"AUTO_RESTART_TIME": "08:00 PM"}, self.LOGOFF)
        self.assertEqual(radios[0], "Auto restart")
        self.assertIn("PM", radios)
        self.assertEqual(label, self.RESTART)
        self.assertTrue(any(c.args[1] == self.RESTART for c in st.call_args_list))

    def test_a_panel_already_in_the_right_mode_is_left_alone(self):
        # The futures box: logoff time only, panel already in logoff mode.
        radios, _st, _e, _l = self._config({"AUTO_LOGOFF_TIME": "05:01 PM"}, self.LOGOFF)
        self.assertNotIn("Auto logoff", radios)
        self.assertNotIn("Auto restart", radios)

    def test_logoff_time_alone_switches_restart_mode_back(self):
        # Dropping AUTO_RESTART_TIME must bring nightly logoffs back.
        radios, _st, _e, label = self._config({"AUTO_LOGOFF_TIME": "05:01 PM"}, self.RESTART)
        self.assertEqual(radios[0], "Auto logoff")
        self.assertEqual(label, self.LOGOFF)

    def test_with_both_set_the_mode_is_left_alone(self):
        radios, _st, _e, _l = self._config(
            {"AUTO_RESTART_TIME": "08:00 PM", "AUTO_LOGOFF_TIME": "05:01 PM"}, self.LOGOFF)
        self.assertFalse(any(r.startswith("Auto ") for r in radios))

    def test_failed_write_switches_back_and_alerts(self):
        # Never save Auto restart with a time we didn't set.
        radios, _st, errors, label = self._config(
            {"AUTO_RESTART_TIME": "08:00 PM"}, self.LOGOFF, write_ok=False)
        self.assertEqual(radios[0], "Auto restart")
        self.assertIn("Auto logoff", radios)        # switched back
        self.assertEqual(label, self.LOGOFF)
        self.assertTrue(any(e.startswith("ALERT_CONFIG_NOT_APPLIED ") for e in errors))

    def test_other_casing_is_tried(self):
        replies = {"Auto restart": "ERR not_found", "Auto Restart": "OK changed"}
        with patch.object(gc, "_agent_request",
                          side_effect=lambda cmd: replies[cmd.split("|")[1]]) as req:
            self.assertEqual(gc._select_lock_exit_radio(*gc._RESTART_RADIO), "changed")
        self.assertEqual([c.args[0].split("|")[1] for c in req.call_args_list],
                         ["Auto restart", "Auto Restart"])

    def test_a_mode_that_was_already_selected_is_not_switched_back(self):
        # If the label check misses a mode that was already right, a failed
        # write must not "switch back" into the other mode.
        radios, _st, errors, _l = self._config(
            {"AUTO_RESTART_TIME": "08:00 PM"}, None, write_ok=False, already_selected=True)
        self.assertNotIn("Auto logoff", radios)
        self.assertFalse(any(e.startswith("ALERT_CONFIG_NOT_APPLIED ") for e in errors))

    def test_a_failed_switch_back_discards_the_dialog(self):
        # TWS_MASTER_CLIENT_ID is a real change, so OK would have saved
        # the switched mode along with it.
        radios, _st, errors, _l = self._config(
            {"AUTO_RESTART_TIME": "08:00 PM", "TWS_MASTER_CLIENT_ID": "7"}, self.LOGOFF,
            write_ok=False, switch_back_fails=True)
        self.assertIn("Cancel", self.closed_with)
        self.assertNotIn("OK", self.closed_with)
        # The discarded setting is reported, not silently dropped.
        self.assertTrue(any("ALERT_CONFIG_NOT_APPLIED" in e and "TWS_MASTER_CLIENT_ID" in e
                            for e in errors))
        self.assertTrue(any("could not switch back" in e for e in errors))

    def test_an_invalid_read_only_value_is_not_reported_as_discarded(self):
        _r, _st, errors, _l = self._config(
            {"AUTO_RESTART_TIME": "08:00 PM", "READ_ONLY_API": "maybe"}, self.LOGOFF,
            write_ok=False, switch_back_fails=True)
        self.assertFalse(any("env_var=READ_ONLY_API" in e and "discarded" in e for e in errors))


class TestReadOnlyApiReadBack(unittest.TestCase):
    """Issue #69: READ_ONLY_API=no was logged as set, yet the API still
    answered with error 321. After OK the controller re-opens the dialog
    and reads Read-Only API back, as it does for the Lock and Exit time."""

    def _config(self, env, verified=True, jcheck_ok=True):
        base = {"AUTO_LOGOFF_TIME": "", "AUTO_RESTART_TIME": "",
                "TWS_MASTER_CLIENT_ID": "", "READ_ONLY_API": ""}
        with patch.dict(os.environ, {**base, **env}), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=True), \
             patch.object(gc, "agent_jcheck", return_value=jcheck_ok), \
             patch.object(gc, "_config_close", return_value=True), \
             patch.object(gc, "_wait_config_committed", return_value=True), \
             patch.object(gc, "_verify_read_only_api_persisted",
                          return_value=verified) as verify, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="INFO") as cm, \
             _capture_controller_errors() as errors:
            gc.handle_post_login_config()
        return verify, cm.output, errors

    def test_a_kept_value_is_reported_verified(self):
        verify, out, errors = self._config({"READ_ONLY_API": "no"})
        verify.assert_called_once_with(False)
        self.assertTrue(any("Verified: Read-Only API reads back as False" in m for m in out))
        self.assertEqual(errors, [])

    def test_a_value_gateway_did_not_keep_alerts(self):
        _v, _out, errors = self._config({"READ_ONLY_API": "no"}, verified=False)
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith("ALERT_CONFIG_NOT_APPLIED "))
        self.assertIn('setting="Read-Only API" env_var=READ_ONLY_API requested="no"', errors[0])
        self.assertIn("cannot place or change orders", errors[0])

    def test_the_alert_names_the_other_direction_too(self):
        _v, _out, errors = self._config({"READ_ONLY_API": "yes"}, verified=False)
        self.assertIn('requested="yes"', errors[0])
        self.assertIn("API clients can place orders", errors[0])

    def test_an_unreadable_value_is_unverified_not_wrong(self):
        _v, out, errors = self._config({"READ_ONLY_API": "no"}, verified=None)
        self.assertEqual(errors, [])
        self.assertTrue(any("Could not verify Read-Only API" in m for m in out))

    def test_no_read_back_when_it_was_not_set(self):
        verify, _o, _e = self._config({"READ_ONLY_API": "no"}, jcheck_ok=False)
        verify.assert_not_called()
        verify, _o, _e = self._config({"TWS_MASTER_CLIENT_ID": "7"})
        verify.assert_not_called()

    def _verify(self, jstate_reply, tree_ok=True):
        with patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=tree_ok) as tree, \
             patch.object(gc, "_agent_request", return_value=jstate_reply) as req, \
             patch.object(gc, "_config_close", return_value=True) as close, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="DEBUG"):
            gc.log.debug("start")
            result = gc._verify_read_only_api_persisted(False)
        return result, tree, req, close

    def test_the_read_back_reads_the_api_settings_box_and_cancels(self):
        result, tree, req, close = self._verify("OK value=false")
        self.assertIs(result, True)
        self.assertEqual(tree.call_args.args[1], "API/Settings")
        req.assert_called_once_with(f"JSTATE {gc.CONFIG_WINDOW_TITLE_SUBSTR}|Read-Only API")
        close.assert_called_once_with("Cancel")

    def test_a_ticked_box_reads_back_false(self):
        result, _t, _r, close = self._verify("OK value=true")
        self.assertIs(result, False)
        close.assert_called_once_with("Cancel")

    def test_an_agent_error_is_unverified(self):
        result, _t, _r, close = self._verify("ERR not_found jtoggle=Read-Only API")
        self.assertIsNone(result)
        close.assert_called_once_with("Cancel")
        result, _t, req, close = self._verify("OK value=false", tree_ok=False)
        self.assertIsNone(result)
        req.assert_not_called()
        close.assert_called_once_with("Cancel")


class TestBypassOrderPrecautions(unittest.TestCase):
    """Issue #68: BYPASS_ORDER_PRECAUTIONS ticks or unticks Gateway's
    bypass box on API → Precautions, under whichever of its two labels
    Gateway shows, and reads it back after OK. Unset leaves it alone."""

    SHORT, LONG = gc._BYPASS_PRECAUTIONS_LABELS

    def _config(self, env, shown=SHORT, tree_ok=True, jcheck_ok=True,
                verified=True, committed=True):
        base = {"AUTO_LOGOFF_TIME": "", "AUTO_RESTART_TIME": "",
                "TWS_MASTER_CLIENT_ID": "", "READ_ONLY_API": "",
                "BYPASS_ORDER_PRECAUTIONS": ""}

        def agent(cmd):   # JSTATE, asked to find which label is showing
            label = cmd.split("|", 1)[1]
            if shown == "ambiguous":
                return f"ERR jcheck_ambiguous jtoggle={label} matches=2"
            return "OK value=false" if label == shown else f"ERR not_found jtoggle={label}"

        with patch.dict(os.environ, {**base, **env}), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=tree_ok) as tree, \
             patch.object(gc, "_agent_request", side_effect=agent) as req, \
             patch.object(gc, "agent_jcheck", return_value=jcheck_ok) as jcheck, \
             patch.object(gc, "_config_close", return_value=True) as close, \
             patch.object(gc, "_wait_config_committed", return_value=committed), \
             patch.object(gc, "_verify_checkbox_persisted", return_value=verified) as verify, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="INFO") as cm, \
             _capture_controller_errors() as errors:
            gc.handle_post_login_config()
        return {"tree": [c.args[1] for c in tree.call_args_list], "req": req,
                "jcheck": jcheck, "verify": verify,
                "closes": [c.args[0] for c in close.call_args_list],
                "out": cm.output, "errors": errors}

    def test_yes_ticks_the_box_and_reads_it_back(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"})
        self.assertEqual(r["tree"], ["API/Precautions"])
        r["jcheck"].assert_called_once_with(gc.CONFIG_WINDOW_TITLE_SUBSTR, self.SHORT, True)
        r["verify"].assert_called_once_with("API/Precautions", self.SHORT, True)
        self.assertEqual(r["closes"], ["OK"])
        self.assertTrue(any(f"Verified: {self.SHORT} reads back as True" in m for m in r["out"]))
        self.assertEqual(r["errors"], [])

    def test_the_longer_label_is_used_when_gateway_shows_it(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "no"}, shown=self.LONG)
        r["jcheck"].assert_called_once_with(gc.CONFIG_WINDOW_TITLE_SUBSTR, self.LONG, False)
        r["verify"].assert_called_once_with("API/Precautions", self.LONG, False)
        self.assertTrue(any(f"Verified: {self.LONG} reads back as False" in m for m in r["out"]))
        self.assertFalse(any("not_found" in m for m in r["out"]))   # the other label, asked quietly
        self.assertEqual(r["errors"], [])

    def test_a_missing_or_disabled_box_alerts_and_saves_nothing(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, shown=None)
        r["jcheck"].assert_not_called()
        r["verify"].assert_not_called()
        self.assertEqual(r["closes"], ["Cancel"])
        self.assertEqual(len(r["errors"]), 1, r["errors"])
        self.assertIn('env_var=BYPASS_ORDER_PRECAUTIONS requested="yes"', r["errors"][0])
        self.assertIn("not showing, or is disabled", r["errors"][0])

    def test_a_page_it_cannot_reach_alerts(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, tree_ok=False)
        r["req"].assert_not_called()
        self.assertIn("could not select API → Precautions", r["errors"][0])

    def test_a_click_that_fails_alerts_under_the_label_shown(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, shown=self.LONG, jcheck_ok=False)
        r["verify"].assert_not_called()
        self.assertIn("could not be set", r["errors"][0])
        self.assertIn(f'setting="{self.LONG}"', r["errors"][0])

    def test_two_matching_boxes_are_named_as_such(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, shown="ambiguous")
        r["jcheck"].assert_not_called()
        self.assertIn("more than one box", r["errors"][0])

    def test_a_value_gateway_did_not_keep_alerts_both_ways(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, verified=False)
        self.assertEqual(len(r["errors"]), 1, r["errors"])
        self.assertIn(f'setting="{self.SHORT}" env_var=BYPASS_ORDER_PRECAUTIONS', r["errors"][0])
        self.assertIn("still go through order precautions", r["errors"][0])
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "no"}, verified=False)
        self.assertIn("still bypass order precautions", r["errors"][0])

    def test_an_unreadable_value_is_unverified_not_wrong(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, verified=None)
        self.assertEqual(r["errors"], [])
        self.assertTrue(any(f"Could not verify {self.SHORT}" in m for m in r["out"]))

    def test_an_unclosed_dialog_reports_it_unsaved(self):
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "yes"}, committed=False)
        r["verify"].assert_not_called()
        self.assertEqual(len(r["errors"]), 1, r["errors"])
        self.assertIn("env_var=BYPASS_ORDER_PRECAUTIONS", r["errors"][0])
        self.assertIn("did not close after OK", r["errors"][0])

    def test_unset_or_unrecognised_leaves_the_box_alone(self):
        for value in ("", "maybe"):
            r = self._config({"BYPASS_ORDER_PRECAUTIONS": value, "READ_ONLY_API": "no"})
            self.assertNotIn("API/Precautions", r["tree"])
            r["req"].assert_not_called()
            self.assertFalse(any(c.args[1] in gc._BYPASS_PRECAUTIONS_LABELS
                                 for c in r["jcheck"].call_args_list))
        self.assertTrue(any("BYPASS_ORDER_PRECAUTIONS='maybe' (coerced=None)" in m
                            for m in r["out"]))
        self.assertTrue(any("BYPASS_ORDER_PRECAUTIONS='maybe' isn't one of yes/no" in m
                            for m in r["out"]))
        r = self._config({"BYPASS_ORDER_PRECAUTIONS": "", "READ_ONLY_API": "no"})
        self.assertFalse(any("isn't one of" in m for m in r["out"]))


class TestConfigCommitWait(unittest.TestCase):
    """Issue #69: Gateway 10.50.1f answers OK with a notice when the commit
    newly selects Auto restart, and saves the rest of the dialog only once
    it's answered. The notice is a modal titled "IBKR Gateway", like the
    main frame, so the controller recognises it by its text, acknowledges
    it, and waits for the dialog to close before reading anything back."""

    MAIN = ("aw", "IBKR Gateway", False)
    CONFIG = ("ai", "DU1234567 Trader Workstation Configuration (Simulated Trading)", False)
    MODAL = ("bI", "IBKR Gateway", True)
    # WINDOW dumps as 10.50.1f printed them on 2026-10-12, trimmed.
    FRAME_DUMP = ('=== window=IBKR Gateway type=aw ===\n'
                  'aw accName="IBKR Gateway"\n'
                  '  JLabel text="API Server: connected"\n')
    NOTICE_DUMP = FRAME_DUMP + (
        '=== window=IBKR Gateway type=bI modal=true ===\n'
        'bI accName="IBKR Gateway"\n'
        '  ew text="You have elected to have your trading platform restart '
        'automatically on a daily basis. There are some considerations you would '
        'need to take into account if you select the auto restart: please click he..."\n'
        '  gX text="OK"\n')
    OTHER_DUMP = FRAME_DUMP + (
        '=== window=IBKR Gateway type=bI modal=true ===\n'
        'bI accName="IBKR Gateway"\n'
        '  ew text="Account DU1234567: time change requires restart to take effect."\n'
        '  gX text="OK"\n')

    def _wait(self, frames, dump=NOTICE_DUMP, click_ok=True, timeout=5.0):
        seq = iter(frames)
        with patch.object(gc, "agent_windows", side_effect=lambda: next(seq, frames[-1])), \
             patch.object(gc, "agent_window", return_value=dump) as window, \
             patch.object(gc, "agent_click_in_window", return_value=click_ok) as click, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="DEBUG") as cm:
            gc.log.debug("start")
            result = gc._wait_config_committed(timeout)
        return result, click, window, cm.output

    def test_a_dialog_that_closed_needs_nothing(self):
        result, click, window, _out = self._wait([[self.MAIN]])
        self.assertIs(result, True)
        click.assert_not_called()
        window.assert_not_called()

    def test_a_dialog_still_saving_without_a_modal_reads_no_dumps(self):
        result, click, window, _out = self._wait([[self.MAIN, self.CONFIG]] * 3
                                                 + [[self.MAIN]])
        self.assertIs(result, True)
        click.assert_not_called()
        window.assert_not_called()

    def test_the_notice_is_acknowledged_then_the_dialog_closes(self):
        result, click, _window, out = self._wait([[self.MAIN, self.CONFIG, self.MODAL],
                                                  [self.MAIN, self.CONFIG, self.MODAL],
                                                  [self.MAIN]])
        self.assertIs(result, True)
        click.assert_called_once_with("IBKR Gateway", "OK")
        self.assertEqual(sum("Acknowledged Gateway's Automatic Restart notice" in m
                             for m in out), 1)

    def test_a_notice_still_up_after_3_s_is_clicked_again(self):
        result, click, _window, _out = self._wait([[self.MAIN, self.CONFIG, self.MODAL]] * 8
                                                  + [[self.MAIN]])
        self.assertIs(result, True)
        self.assertEqual(click.call_count, 2)

    def test_another_gateway_modal_is_left_alone_and_reported(self):
        result, click, _window, out = self._wait([[self.MAIN, self.CONFIG, self.MODAL]],
                                                 dump=self.OTHER_DUMP, timeout=2.0)
        self.assertIs(result, False)
        click.assert_not_called()
        self.assertTrue(any("still open after OK" in m and "IBKR Gateway" in m
                            for m in out))
        self.assertTrue(any("time change requires restart" in m for m in out))
        self.assertFalse(any("API Server" in m for m in out))   # main frame skipped
        self.assertFalse(any("DU1234567" in m for m in out))

    def test_two_gateway_modals_are_both_left_for_the_operator(self):
        # CLICK_IN_WIN would press the first OK it finds in either, so an
        # error modal showing alongside the notice could be dismissed unseen.
        both = self.NOTICE_DUMP + self.OTHER_DUMP[len(self.FRAME_DUMP):]
        result, click, _window, out = self._wait(
            [[self.MAIN, self.CONFIG, self.MODAL, self.MODAL]], dump=both, timeout=2.0)
        self.assertIs(result, False)
        click.assert_not_called()
        self.assertTrue(any("restart automatically" in m for m in out))
        self.assertTrue(any("time change requires restart" in m for m in out))

    def test_a_slow_agent_stops_at_the_deadline(self):
        clock = iter(range(0, 1000, 5))   # every reading 5 s later
        with patch.object(gc.time, "monotonic", side_effect=lambda: next(clock)), \
             patch.object(gc, "agent_windows",
                          return_value=[self.MAIN, self.CONFIG]) as windows, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="WARNING"):
            result = gc._wait_config_committed(15.0)
        self.assertIs(result, False)
        self.assertEqual(windows.call_count, 3)   # not 30 polls

    def test_an_unreadable_window_list_is_unknown(self):
        result, click, _window, _out = self._wait([[]])
        self.assertIsNone(result)
        click.assert_not_called()

    def test_an_unclosed_dialog_reports_each_setting_and_reads_nothing_back(self):
        env = {"AUTO_LOGOFF_TIME": "05:01 PM", "AUTO_RESTART_TIME": "",
               "TWS_MASTER_CLIENT_ID": "7", "READ_ONLY_API": "no"}
        with patch.dict(os.environ, env), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=True), \
             patch.object(gc, "agent_settext_by_label", return_value=True), \
             patch.object(gc, "agent_jcheck", return_value=True), \
             patch.object(gc, "_lock_exit_label_shown", return_value=True), \
             patch.object(gc, "_set_meridiem"), \
             patch.object(gc, "_config_close", return_value=True) as close, \
             patch.object(gc, "_wait_config_committed", return_value=False), \
             patch.object(gc, "_verify_read_only_api_persisted") as ro, \
             patch.object(gc, "_verify_lock_exit_time_persisted") as lock, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="INFO") as cm, \
             _capture_controller_errors() as errors:
            gc.handle_post_login_config()
        alerts = [e for e in errors if e.startswith("ALERT_CONFIG_NOT_APPLIED ")]
        self.assertEqual(len(alerts), 3, errors)
        for want in ('env_var=TWS_MASTER_CLIENT_ID requested="7"',
                     'env_var=READ_ONLY_API requested="no"',
                     'env_var=AUTO_LOGOFF_TIME requested="05:01 PM"'):
            self.assertTrue(any(want in a and "did not close after OK" in a for a in alerts),
                            want)
        ro.assert_not_called()
        lock.assert_not_called()
        self.assertEqual([c.args[0] for c in close.call_args_list], ["OK"])
        self.assertFalse(any("Post-login config committed" in m for m in cm.output))


    def test_an_unconfirmed_close_reads_nothing_back(self):
        env = {"AUTO_LOGOFF_TIME": "", "AUTO_RESTART_TIME": "10:35 PM",
               "TWS_MASTER_CLIENT_ID": "", "READ_ONLY_API": "no"}
        with patch.dict(os.environ, env), \
             patch.object(gc, "_config_open", return_value=True), \
             patch.object(gc, "agent_jtree_select_path", return_value=True), \
             patch.object(gc, "agent_settext_by_label", return_value=True), \
             patch.object(gc, "agent_jcheck", return_value=True), \
             patch.object(gc, "_lock_exit_label_shown", return_value=True), \
             patch.object(gc, "_set_meridiem"), \
             patch.object(gc, "_config_close", return_value=True), \
             patch.object(gc, "_wait_config_committed", return_value=None), \
             patch.object(gc, "_verify_read_only_api_persisted") as ro, \
             patch.object(gc, "_verify_lock_exit_time_persisted") as lock, \
             patch.object(gc.time, "sleep"), \
             self.assertLogs("controller", level="INFO") as cm:
            self.assertTrue(gc.handle_post_login_config())
        ro.assert_not_called()
        lock.assert_not_called()
        self.assertTrue(any("not reading settings back" in m for m in cm.output))
        self.assertFalse(any("Verified" in m for m in cm.output))

class TestExistingSessionTakeoverLimit(unittest.TestCase):
    """IBKR's prompt, answered as IBC did: continue once per Gateway launch;
    if IBKR asks again during the same launch, the other session logged
    back in and is in use, so give way and halt. Plus a backstop: three
    takeovers across launches within two hours halt too."""

    def setUp(self):
        gc._existing_session_takeovers.clear()
        gc._existing_session_click_times.clear()
        gc._existing_session_continued_this_jvm = False
        gc._existing_session_closed_after_continue = False
        self.addCleanup(gc._existing_session_takeovers.clear)
        self.addCleanup(setattr, gc, "_existing_session_closed_after_continue", False)
        self.addCleanup(setattr, gc, "_existing_session_continued_this_jvm", False)

    def _answer(self, action="primary", labels=(), closes=True):
        with patch.dict(os.environ, {"EXISTING_SESSION_DETECTED_ACTION": action}), \
             patch.object(gc, "agent_labels", return_value=list(labels)), \
             patch.object(gc, "_wait_existing_session_closed", return_value=closes), \
             patch.object(gc, "agent_click_in_window", return_value=True) as click, \
             patch.object(gc, "_halt_for_operator") as halt, \
             patch.object(gc.time, "sleep"), \
             _capture_controller_errors() as errors:
            ok = gc.handle_existing_session_dialog()
        return ok, click, halt, errors

    def test_first_prompt_continues_second_gives_way(self):
        ok, click, halt, _e = self._answer()
        self.assertTrue(ok)
        self.assertEqual(click.call_args.args[1], "Continue Login")
        ok, click, halt, errors = self._answer()
        self.assertFalse(ok)
        self.assertEqual(click.call_args.args[1], "Cancel")
        halt.assert_called_once()
        self.assertTrue(any(e.startswith("ALERT_EXISTING_SESSION_CONFLICT ") for e in errors))

    def test_the_same_prompt_seen_again_before_it_closes_is_not_a_second_one(self):
        # CLICK_IN_WIN returns before Swing processes the click, so a poll
        # right after it can still list the dialog we just answered. That
        # must not count as IBKR asking again.
        ok, click, halt, _e = self._answer(closes=False)   # click queued, still showing
        self.assertTrue(ok)
        ok, click, halt, _e = self._answer(closes=True)    # same dialog, then it closes
        self.assertTrue(ok)
        halt.assert_not_called()
        click.assert_not_called()                          # nothing clicked twice
        ok, click, halt, _e = self._answer()               # a genuinely new prompt
        self.assertFalse(ok)
        halt.assert_called_once()

    def test_a_poll_that_saw_the_dialog_gone_counts(self):
        # The answered prompt closed between polls (after the 10 s wait):
        # the polling loop records it, so a later prompt is a second one.
        self._answer(closes=False)
        gc._note_existing_session_absent()
        ok, click, halt, _e = self._answer()
        self.assertFalse(ok)
        halt.assert_called_once()

    def test_absent_before_any_continue_records_nothing(self):
        gc._note_existing_session_absent()
        self.assertFalse(gc._existing_session_closed_after_continue)

    def test_an_agent_error_is_never_read_as_closed(self):
        for raw in ("", "ERR timeout"):
            with patch.object(gc, "_agent_multiline", return_value=raw):
                self.assertIsNone(gc._existing_session_shown())
        with patch.object(gc, "_agent_multiline", side_effect=OSError):
            self.assertIsNone(gc._existing_session_shown())
        with patch.object(gc, "_existing_session_shown", return_value=None), \
             patch.object(gc.time, "sleep"):
            self.assertFalse(gc._wait_existing_session_closed(timeout=0.01))
        with patch.object(gc, "_agent_multiline",
                          return_value="OK\nJDialog | Existing session detected | modal=true\nEND"):
            self.assertTrue(gc._existing_session_shown())
        with patch.object(gc, "_agent_multiline",
                          return_value="OK\nJFrame | IBKR Gateway | modal=false\nEND"):
            self.assertIs(gc._existing_session_shown(), False)

    def test_re_polls_of_the_answered_prompt_do_not_trigger_the_backoff(self):
        self._answer(closes=False)
        for _ in range(gc._EXISTING_SESSION_BACKOFF_THRESHOLD + 2):
            self._answer(closes=False)
        self.assertEqual(len(gc._existing_session_click_times), 1)

    def test_adoption_resets_it_too(self):
        src = open(gc.__file__, encoding="utf-8").read()
        block = src[src.index("GATEWAY_PROC = _AdoptedProcess(new_pid)"):][:400]
        self.assertIn("_existing_session_continued_this_jvm = False", block)
        self.assertIn("_existing_session_closed_after_continue = False", block)

    def test_a_new_gateway_may_continue_again(self):
        self._answer()
        gc._existing_session_continued_this_jvm = False   # what launch_gateway does
        ok, click, halt, _e = self._answer()
        self.assertTrue(ok)
        halt.assert_not_called()

    def test_launching_gateway_resets_it(self):
        gc._existing_session_continued_this_jvm = True
        with patch.object(gc, "find_gateway_launcher", return_value="/x/ibgateway"), \
             patch.object(gc, "apply_warm_state"), patch.object(gc, "ensure_jts_ini"), \
             patch.object(gc.subprocess, "Popen", return_value=MagicMock(pid=5)), \
             patch("builtins.open", MagicMock()), _capture_controller_errors():
            try:
                gc.launch_gateway()
            except Exception:
                pass
        self.assertFalse(gc._existing_session_continued_this_jvm)

    def test_fourth_takeover_in_two_hours_halts_instead(self):
        # Spread over separate launches, so the per-launch rule never trips.
        for _ in range(3):
            gc._existing_session_continued_this_jvm = False
            ok, _c, halt, _e = self._answer()
            self.assertTrue(ok)
            halt.assert_not_called()
        gc._existing_session_continued_this_jvm = False
        ok, click, halt, errors = self._answer()
        self.assertFalse(ok)
        click.assert_not_called()
        halt.assert_called_once()
        self.assertTrue(any(e.startswith("ALERT_EXISTING_SESSION_CONFLICT ") for e in errors))

    def test_old_takeovers_age_out(self):
        gc._existing_session_takeovers.extend([gc.time.monotonic() - 3 * 3600] * 3)
        ok, _c, halt, _e = self._answer()
        self.assertTrue(ok)
        halt.assert_not_called()

    def test_secondary_never_takes_over_or_halts(self):
        for _ in range(5):
            ok, click, halt, _e = self._answer("secondary")
        halt.assert_not_called()
        self.assertEqual(click.call_args.args[1], "Cancel")

    def test_ibkrs_prompt_is_logged_with_the_address_masked(self):
        labels = [("Existing session detected", "IP 8.8.8.8 connected at 09:28:28 10/10/2026 UTC"),
                  ("IBKR Gateway", "unrelated")]
        with self.assertLogs("controller", level="INFO") as cm:
            self._answer(labels=labels)
        prompt = [m for m in cm.output if "IBKR: IP" in m]
        self.assertEqual(len(prompt), 1)
        self.assertIn("[IP] connected at 09:28:28", prompt[0])
        self.assertFalse(any("unrelated" in m for m in cm.output))


class TestIpMasking(unittest.TestCase):
    """The existing-session dialog names the other session's address, and
    the upstream watchdog logs dialog text verbatim."""

    def test_public_addresses_are_masked(self):
        out = gc._redact_logs("IP 8.8.8.8 connected; v6 2606:4700:4700::1111")
        self.assertNotIn("8.8.8.8", out)
        self.assertNotIn("2606:4700", out)
        self.assertEqual(out.count("[IP]"), 2)

    def test_an_address_ending_a_sentence_is_masked(self):
        self.assertEqual(gc._redact_logs("connected from 81.2.69.160."), "connected from [IP].")

    def test_private_addresses_times_and_versions_stay(self):
        line = "client 172.17.0.5 at 09:50:15.157 on 10.50.1f via 127.0.0.1"
        self.assertEqual(gc._redact_logs(line), line)



if __name__ == "__main__":
    unittest.main(verbosity=2)
