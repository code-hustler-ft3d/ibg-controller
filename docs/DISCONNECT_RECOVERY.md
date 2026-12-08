# Disconnect Recovery Playbook

Scenarios the controller can run into where it cannot recover on its
own, and what the operator needs to do. Everything here is about
*controller-side* behavior — if you're running `ibg-controller` inside
a larger stack (connector, database, message bus), your own services
have their own recovery procedures that are out of scope for this
document.

See also:
- [Observability](OBSERVABILITY.md) for how to *detect* that a scenario
  is happening (the `/health` endpoint and `ALERT_*` log tokens).
- [Architecture](ARCHITECTURE.md) for *why* these scenarios exist at all.
- The [Troubleshooting section in the README](../README.md#troubleshooting)
  for common first-login failures (AT-SPI bridge not loaded, "Existing
  session detected" loops, agent PID discovery failure).

---

## Scenario: CCP lockout (concurrent IBKR session)

> **Triage first (v0.5.12+):** the `CCP LOCKOUT DETECTED` warning
> name is a misnomer. Pre-v0.5.12 the most common cause was an
> **intra-JVM `AtkWrapper` deadlock** that timed out the
> `AuthTimeoutMonitor-CCP` 20 s timer locally — IBKR was never
> reached. Before applying the IBKR-Mobile kick playbook below,
> confirm the failure is actually broker-side:
>
> - **Was Gateway running v0.5.12+?** If not (or if the JVM cmdline
>   doesn't carry `-Djavax.accessibility.assistive_technologies=`),
>   your "lockout" was almost certainly the deadlock — recovery is
>   `docker compose restart`, not an IBKR Mobile login.
> - **Does `launcher.log` contain `NS_AUTH_START`** for the affected
>   mode? If yes, IBKR was reached and this is a real broker-side
>   lockout. Continue with the playbook below.
> - **Did `JTS-Login-*` ever park in `AtkUtil.invokeInSwing`** in a
>   SIGQUIT thread dump (`/tmp/jvm_console_${TRADING_MODE}.log` from
>   v0.5.12+)? If yes, it was the deadlock — upgrade and retry.
>
> The rest of this scenario covers genuine broker-side lockouts
> (concurrent session holding the auth slot).

**TL;DR**: another TWS/Gateway session (or a stranded slot from a
prior unclean teardown) is holding the auth slot for your account.
The controller cannot see or clear it. **Log into IBKR Mobile as the
affected username** — mobile login force-logs-out all TWS/Gateway
sessions and is the reliable kick path. The web Client Portal does
NOT kick the slot.

### Symptoms

- Logs show repeated lockouts, each one followed by an exponential or
  long silent cool-down, and none of them clear:
  ```
  CCP LOCKOUT DETECTED — IBKR's auth server silently dropped the auth request (no NS_AUTH_START before Timeout)
  CCP backoff: waiting 60s before next auth attempt
  ...
  JVM restart attempt 1/5: tearing down JVM before long cool-down
  JVM restart attempt 1/5: cool-down complete, launching fresh JVM
  CCP LOCKOUT DETECTED — IBKR's auth server silently dropped the auth request
  ```
- After the second lockout in a row, the controller flags it:
  ```
  CCP lockout has hit 2 times in a row. Most common cause is a concurrent IBKR session (another TWS/Gateway) or a stranded slot from a prior unclean teardown on the live account. Remediation: log into IBKR Mobile as this username — mobile login auto-logs-out all TWS/Gateway sessions and is the reliable kick path. IBKR Client Portal (web) login does NOT kick the slot. See docs/DISCONNECT_RECOVERY.md — scenario 'CCP lockout (concurrent IBKR session)'.
  ```
- On the third+ lockout, the structured alert token fires:
  ```
  ALERT_CCP_PERSISTENT consecutive_lockouts=3 mode=live suggested_action="log into IBKR Mobile as this username to force-log-out the held TWS/Gateway slot; IBKR Client Portal (web) does NOT kick the slot"
  ```
- `/health` shows:
  ```json
  { "status": "unhealthy",
    "state": "MONITORING",
    "api_port_open": false,
    "ccp_lockout_streak": 3,
    "ccp_backoff_seconds": 1200.0, ... }
  ```
- In dual-mode: typically one mode (usually `live`) is affected while
  the other (`paper`) is fine. They're different IBKR accounts with
  independent auth slots.

### Root cause

**Another TWS-class session is holding the auth slot, or a stranded
slot from a prior unclean teardown hasn't drained yet.** In
descending order of frequency:
1. A separate TWS or Gateway instance running somewhere else (a
   previous container you forgot to shut down, a desktop TWS left on,
   another `ibg-controller` against the same account, an IBC
   deployment).
2. A **stranded self-session** from a prior SIGKILL'd Gateway of ours
   (pre-v0.5.6 pattern, or v0.5.6+ when the clean-logout path
   fallback fires). IBKR holds the slot server-side until the
   operator kicks it or its internal timeout drains (observed >8h).
3. IBKR Mobile app logged in on the same username (mobile holds a
   TWS-class slot).
4. IBKR web portal (`https://www.interactivebrokers.com/`) — usually
   NOT the cause; the web portal is read-only concurrent for TWS auth
   slots, and logging in or out of it does not kick a held slot.

IBKR's CCP (Client Connection Processor) allows only one active session
per account. When a second login is attempted, CCP **silently drops**
the handshake — the Gateway sends its auth request, CCP does not reply
with `NS_AUTH_START`, and after 20 seconds Gateway logs
`AuthTimeoutMonitor-CCP: Timeout!` to `launcher.log`. There's no error
dialog, no bounce message. The controller sees only the silent drop
and interprets it as rate limiting.

Long cool-downs (the v0.4.6 silent cool-down that kills the JVM before
sleeping 20 min) are designed to give IBKR's rate limiter time to
clear. They do NOT help with concurrent sessions — only logging out
elsewhere does.

### Recovery

```bash
# 1. Confirm the pattern. If you see this token, it's concurrent-session
#    with very high probability.
docker logs --tail=200 <container> 2>&1 | grep ALERT_CCP_PERSISTENT

# 2. Or check the streak via /health:
curl -s http://<container>:8080/health | jq '.ccp_lockout_streak'
# streak >= 3 → almost certainly concurrent session
```

Then on your end:

1. **Log into IBKR Mobile as the affected username** (iOS or Android).
   Per IBKR's own docs: *"When you log in to your IBKR Mobile
   application, all other TWS sessions will automatically be logged
   out."* This is the reliable kick path — it works for both genuine
   concurrent sessions and for stranded slots from a prior unclean
   teardown. Complete any mobile-side TOTP; the kick happens as soon
   as the mobile app authenticates.

2. **Stop any other TWS-class session on the same account.** Desktop
   TWS, another ibg-controller container, another IBC deployment.
   Otherwise these will re-grab the slot and you'll ping-pong with
   step 1.

3. **Skip the web Client Portal.** It's read-only concurrent for TWS
   auth slots — logging in or out of it does NOT kick a held slot
   (confirmed in production: 8h of web-portal logout attempts did not
   release a stranded slot).

4. **Wait for the next auto-retry.** Do NOT manually restart the
   container — the controller is already in a retry loop, and
   restarting mid-cool-down can re-arm CCP for a fresh cycle. On
   v0.5.9+ with `CCP_LOCKOUT_MAX_JVM_RESTARTS=0`, the controller will
   eventually emit `ALERT_CCP_PERSISTENT_HALT` and exit instead of
   looping; after you've done step 1 you can safely
   `docker compose restart` in that case (see the halt scenario
   below).

5. **If you're in the middle of a 20-min silent cool-down** and want
   to skip it: `docker compose restart <container>` is allowed but
   only safe if you've completed step 1 first. Otherwise you'll
   restart into the same lockout.

### Verification

```bash
docker logs -f <container> 2>&1 | \
  grep -E "CCP backoff reset|JVM restart succeeded|STATE: READY|heartbeat API port"
```

Expected sequence after you log out elsewhere:
```
CCP backoff reset — auth succeeded
2FA dialog detected: ...
Typing TOTP code into the 2FA dialog
[STATE: READY]
Monitor: JVM pid=<n>, heartbeat API port <4001|4002> every 30s
```

Then `/health` returns `200` with `"status":"healthy"`.

### Prevention

- **Don't log into IBKR Mobile while the Gateway is running.** Mobile
  login auto-logs-out all TWS/Gateway sessions by design — this is
  the #1 controllable cause of an in-band CCP lockout.
- **Don't run concurrent TWS-class sessions on the same account.**
  Desktop TWS, another ibg-controller, another IBC. Any two of these
  against the same credentials hold each other's slots.
- **Web portal is safer than mobile** (read-only concurrent for TWS
  slots) but not zero-risk — if you log in there and IBKR prompts
  any kind of session migration, the Gateway can still lose its
  slot. Treat it as: OK to use occasionally, don't rely on it.
- For longer-term setups: ask IBKR support whether your account
  supports an **API-only sub-user** dedicated to the Gateway. This
  avoids login conflicts with the primary credentials. Not all
  account types support this.

---

## Scenario: 2FA automation failed

**TL;DR**: the controller couldn't get past the Second Factor
Authentication dialog. Either the TOTP couldn't be typed, or no 2FA
dialog ever appeared. Check your `TWOFACTOR_CODE` env var, or connect
via VNC and enter the code manually.

### Symptoms

- `ALERT_2FA_FAILED` token in logs:
  ```
  ALERT_2FA_FAILED mode=live reason="agent SETTEXT_IN_WIN on 2FA dialog failed"
  ```
  or
  ```
  ALERT_2FA_FAILED mode=live reason="2FA dialog timeout; TWOFA_TIMEOUT_ACTION=exit"
  ```
- `/health` shows `state` stuck in `TWO_FA` or the process has exited.

### Root causes

1. **Wrong or missing `TWOFACTOR_CODE`** — the base32 TOTP secret from
   IBKR's Mobile Authenticator setup QR code wasn't set, or was set to
   the 6-digit code instead of the secret.
2. **Dialog shape changed** — Gateway version updated and the agent
   can't find the TOTP input field anymore (rare; the controller's
   dialog catalog is maintained for the tested version).
3. **IB Key push mode enabled** — account uses IB Key push
   notifications rather than TOTP. The controller *does* handle IB Key
   wait mode, but if the operator doesn't tap Approve on their phone
   within `TWOFA_EXIT_INTERVAL` (default 120s), the wait times out.
4. **Multi-method account defaulting to the wrong method** — the
   account has more than one 2FA method and Gateway pre-picked one
   `TWOFACTOR_CODE` can't satisfy. Reasons `"2FA method mismatch"` and
   `"2FA device switch produced no code-entry dialog"` are this case
   (the second means the controller selected the right device but
   IBKR rejected the mid-challenge switch server-side — issue #20).
   Fix on the account side: set the preferred second-factor method to
   the one matching `TWOFACTOR_CODE` in Client Portal → Settings →
   User Settings → Security → Secure Login System, or drop to a
   single method.
5. **Passkey / WebAuthn account** — reason `"passkey/WebAuthn 2FA flow
   - unattended login not supported"`. IBKR moved the account off TOTP
   onto a passkey; Gateway opens a browser (jxbrowser) expecting a
   hardware security key, which a headless container can't present.
   There is no unattended recovery: switch the account back to Mobile
   Authenticator if IBKR still offers it, or log in attended via VNC.
   On arm64, Gateway currently ships no jxbrowser build at all, so the
   flow can't even run — an upstream IBKR installer gap (issue #22).

### Recovery

1. **Verify the TOTP secret**. It's the base32 string from the IBKR
   Mobile Authenticator setup — typically 32 characters, looks like
   `JBSWY3DPEHPK3PXP...`. Not the 6-digit code you type on your
   phone. Set it via `TWOFACTOR_CODE` or the `TWOFACTOR_CODE_FILE`
   Docker secrets pattern.

2. **For IB Key push users**: log into your IBKR mobile app first,
   then restart the container and approve the push notification
   promptly. Increase `TWOFA_EXIT_INTERVAL=300` if 120s is too tight.

3. **Manual VNC recovery**: the shipped image runs x11vnc on port
   5900. Connect with your VNC password (`VNC_SERVER_PASSWORD` env),
   and enter the TOTP manually. The controller's fall-through path
   (`TWOFA_TIMEOUT_ACTION=none`) then waits for the API port to open.

### Verification

```
[STATE: TWO_FA]
2FA dialog detected: ...
Typing TOTP code into the 2FA dialog
Clicking OK in 2FA dialog
2FA handled successfully
[STATE: DISCLAIMERS]
```

---

## Scenario: JVM restart limit exhausted

**TL;DR**: the controller has tried five silent-cool-down-and-relaunch
cycles and none of them worked. It's about to `sys.exit(1)`. Check
account credentials, then restart the container manually.

### Symptoms

- `ALERT_JVM_RESTART_EXHAUSTED` token in logs, emitted exactly once
  before the controller exits:
  ```
  ALERT_JVM_RESTART_EXHAUSTED mode=live attempts=5 reason="5 in-JVM relogins exhausted in main CCP pre-loop"
  ```
- In dual-mode containers, the affected mode's PID dies but the
  container stays up on the other mode's PID — `/health` for the
  dead mode becomes unreachable (connection refused) while the
  surviving mode's `/health` still responds.

### Root cause

The controller has a hard cap (`_JVM_RESTART_MAX_ATTEMPTS`, default
5) on how many times it will kill the JVM, sleep 20 minutes silent,
and relaunch before giving up. Hitting this cap usually means:
1. A **persistent concurrent session** that the operator hasn't
   cleared — see the CCP lockout scenario above.
2. **Credentials are actually wrong** for the current trading mode
   (e.g., live `TWS_USERID` set to a paper user, or password
   changed on IBKR's side).
3. **Account is locked** on IBKR's side (too many bad password
   attempts, compliance hold, etc.).

### Recovery

1. **Verify account by logging into IBKR web portal from a browser.**
   If the web login itself is failing (wrong password, account locked,
   2FA not working), fix that first — the controller cannot recover
   from an account-side issue.

2. **Then log out of the web portal** before restarting the container
   (else you'll immediately hit CCP lockout from the concurrent
   session you just created).

3. `docker compose restart <container>`.

4. Watch for a clean `[STATE: READY]` within 2 minutes.

### In dual-mode: your surviving mode keeps working

The dual-mode `run.sh` waits on both live and paper controller PIDs
(`wait "${pid[@]}"`), so one mode exiting does not bring the container
down. If live is dead but paper is still serving, you can safely keep
running paper while you debug live — just be aware the live socat
forwarder still exists and will reject connections.

---

## Scenario: Gateway JVM crashed mid-session

**TL;DR**: the controller detects a dead JVM in its monitor loop and
attempts an in-place restart. This is usually automatic — no operator
action needed unless it escalates to `ALERT_JVM_RESTART_EXHAUSTED`.

### Symptoms

- Monitor logs show:
  ```
  Monitor: JVM pid=12345 exited with code 0 (re-auth needed)
  ```
  or
  ```
  Monitor: API port 4001 closed without warning
  ```
- `/health` flips to `unhealthy` with `jvm_alive: false`.

### Root cause

IBKR-side session disconnect, Gateway internal crash, or an overnight
session kick. Some IBKR accounts get disconnected after long silence;
the controller recovers by relaunching.

### Recovery

The controller's `_recover_jvm_or_escalate` helper (v0.4.7+) handles
this automatically:
0. If install4j's `restarter.log` was just written, this was Gateway's
   own auto-restart, not a crash — adopt the new instance instead of
   relaunching (see the next scenario).
1. Fast in-place restart (`do_restart_in_place`) — no cool-down.
2. If the fast path fails, fall through to
   `_escalate_to_jvm_restart` (v0.4.6 silent cool-down).
3. If that also hits the 5-attempt cap, see the JVM restart exhausted
   scenario above.

Operator action is only needed if the exhausted token fires.

---

## Scenario: Gateway's own daily auto-restart (`AUTO_RESTART_TIME`)

**TL;DR**: with an auto-restart time configured, Gateway restarts
*itself* every day and keeps the session — no login, no second
factor. The controller adopts the new JVM instead of launching its
own. No operator action needed; `ALERT_AUTO_RESTART status=adopted`
once per night per mode is the expected signal.

### Symptoms

- Monitor logs show, at the configured time:
  ```
  Gateway JVM exited with code 0
  AUTORESTART: install4j restarter ran 0s ago (/home/ibgateway/Jts/ibgateway/10.45.1j/.install4j/restarter.log)
  AUTORESTART: Gateway is restarting itself — NOT launching a second instance (old pid=27); waiting up to 90s for the new JVM's agent on /tmp/gateway-input-live.sock
  AUTORESTART: adopted Gateway pid=5020 (was 27) after 0s
  ALERT_AUTO_RESTART mode=live status=adopted old_pid=27 new_pid=5020 elapsed_seconds=3 reason="API port 4001 open — session preserved across Gateway's auto-restart, no login and no second factor required"
  ```
- `/health` flips to `unhealthy` for a few seconds (`jvm_alive:
  false`, then a new `jvm_pid`) and back to `healthy`.
- The restarted Gateway may show its login window for a few seconds
  with the username and password greyed out: it is logging in with the
  session it saved before restarting. The controller waits for that
  (`AUTORESTART: Gateway is logging in with the session it saved before
  restarting ...`, v0.16.3) and the API port opening ends in
  `status=adopted`.
- The login window can also show with the fields enabled for a few
  seconds before Gateway starts that login. Once Gateway's
  `launcher.log` has `Passed session token authentication` from the
  restarted Gateway, the controller does not type at all and waits for
  the API port. Without that line, the controller types into
  it only after the window has stayed up and not greyed out, with the
  API port closed, for 30 s; the port opening first ends in
  `status=adopted`. If a login the controller typed there fails and the
  API port opens within 30 s, Gateway is logged in and is kept, also as
  `status=adopted` (v0.19.1).
- On the night of IBKR's weekly full re-authentication the session is
  *not* preserved, and neither is one that ended before the restart
  (Gateway lost its connection and was left at "Re-login is required",
  issue #93). Gateway (checked on 10.50.1f) says so in a modal dialog, "Connection to
  server failed: The security tokens associated with your login
  credentials have expired (routinely) ...", and keeps its login form
  disabled until the dialog is closed. The controller recognises the
  dialog, stops the restarted instance and starts a fresh Gateway,
  which logs in with a second factor as usual
  (`status=session_expired`, v0.17.2). Before v0.17.2 it waited 120 s
  for the login form first (`status=failed_login`).
- Where the login window is simply left waiting for credentials, with
  no dialog in front, the controller drives the normal re-auth
  pipeline on it (`status=adopted` with `reason="session not
  preserved; ..."`, and a second factor is required as usual).

### Root cause

Gateway's Lock-and-Exit "Set Auto Restart Time" makes the JVM spawn
install4j's `.install4j/restarter`, which shuts the calling launcher
down and re-executes it. The replacement restores the session token
the old instance saved and logs in with it, so no credentials or
second factor are needed while IBKR still accepts that session. Before the issue #23 fix the controller treated the
code-0 exit as a crash and launched a **second** Gateway about two
seconds before install4j launched its own: two instances on one X
display and one settings dir, the agent drove the wrong window,
login failed, the controller halted, and the container restart policy
brought it back as a cold login — with an IB Key push every night and
1-2 h without a usable session.

### Recovery

Automatic, and never on a wall-clock comparison against
`AUTO_RESTART_TIME` (whose timezone the controller cannot know). Two
signals, in order:

1. **install4j's own evidence** — the mtime of `restarter.log` next to
   the launcher.
2. **A live JVM the controller didn't spawn**, answering on the agent
   socket within `AUTO_RESTART_PROBE_SECONDS` of a clean exit. Not
   every install4j build writes `restarter.log` (Gateway 10.45.1g's
   restarter writes none), so this fallback keeps the fix working where
   the log never appears.

Every failure inside the adoption path (neither signal, a stale log, no
new JVM within `AUTO_RESTART_ADOPT_TIMEOUT_SECONDS`, an API port that
never opens) falls through to the previous behaviour, i.e. the fast
in-place relaunch, after tearing down any half-adopted instance.

If the adopted path misbehaves in your deployment, set
`AUTO_RESTART_ADOPT=no` to restore always-relaunch (and expect the
nightly cold login back). Diagnostics: the `ALERT_AUTO_RESTART`
`status=` value, the `AUTORESTART:` progress lines, and install4j's
`restarter.log` itself.

---

## Scenario: IBKR daily maintenance window (v0.5.10+)

**TL;DR**: IBKR runs a daily server-side reset — published for North
America as 00:15-01:45 ET Sunday-Friday and 00:00-02:00 ET on Saturday
— during which every Gateway/TWS session can receive a cooperative
shutdown (JVM exit code 0). The controller detects this via wallclock
and delays the next auth attempt 8 minutes so IBKR's auth server can
drain the prior session. No operator action needed.

### Symptoms

- Monitor logs show `Gateway JVM exited with code 0` at ~23:45 ET
  (live and paper typically within seconds of each other if you run
  `TRADING_MODE=both`).
- Immediately followed by:
  ```
  ALERT_IBKR_MAINTENANCE_RECOVERY delay_seconds=480 mode=live reason="JVM exited with code 0"
  Inside IBKR's reset window (23:30-02:00 America/New_York); sleeping 480s before re-auth ...
  ```
- ~8 min later: controller re-auths cleanly and API port reopens.
- `/health` flips to `unhealthy` during the delay (`jvm_alive: false`)
  and back to `healthy` after the re-auth succeeds.

### Root cause

IBKR's daily server-side maintenance. Gateway's cooperative exit
on this path is a clean shutdown — not a crash, not a session kick,
not CCP rate limiting. But IBKR's auth server doesn't finish
draining the prior session for tens of seconds to minutes, and any
re-auth during that drain is **silently dropped** (no error, no
dialog, no log line from Gateway's side). Pre-v0.5.10, the
controller re-auth'd within ~8 seconds of the exit and tripped this
silent-drop repeatedly — cascading into CCP LOCKOUT on both modes,
multiple `ALERT_CCP_PERSISTENT_HALT` fires, and hours of stuck
state (2026-04-20/21 incident).

### Recovery

Automatic. The `_is_ibkr_maintenance_window` check in
`_recover_jvm_or_escalate` adds the delay before any re-auth when the
wallclock sits inside the reset window: 23:30-02:00 ET by default
(23:30-00:30 before v0.15.0), set with `IBKR_RESET_WINDOWS` and
`IBKR_RESET_TZ` for accounts hosted in Asia. Cold starts
inside the window apply the same guard before the first Log In click.

Tune `CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS` upward if you see
`ALERT_CCP_PERSISTENT` firing within a few minutes of
`ALERT_IBKR_MAINTENANCE_RECOVERY` — the 8-min default wasn't enough
to outlast the drain in your region.

### Prevention

- Don't `docker restart` an `ibg-controller` container during
  the reset window (23:30-02:00 ET by default). The cold-start guard catches this case but you'll
  sit with `jvm_alive: false` for 8 min instead of just riding
  through the maintenance exit cleanly.
- If your orchestrator's restart policy can force a container recycle
  inside this window (e.g., health-check timeouts that fire because
  `/health` is `unhealthy` during the delay), extend the health-check
  tolerance to > `CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS` during the
  reset window. Otherwise the orchestrator will recycle the
  container, the cold-start guard applies again, and you oscillate.

### How this differs from a real CCP lockout

| Signal | Maintenance window | CCP lockout |
|---|---|---|
| Wallclock | inside the reset window (23:30-02:00 ET by default) | anytime |
| JVM exit code preceding it | 0 (cooperative) | any — or no exit at all |
| First alert emitted | `ALERT_IBKR_MAINTENANCE_RECOVERY` (INFO) | `ALERT_CCP_PERSISTENT` (WARNING) after streak ≥ 3 |
| Operator action | ❌ not needed | ✅ log into IBKR Mobile |
| Auto-recovery | ✅ after the configured delay | ❌ |

---

## Scenario: Gateway disconnected from IBKR (v0.15.0+)

**TL;DR**: Gateway's main window says "Interactive Brokers API Server:
disconnected", often behind a "Connection to server failed" modal, and
it doesn't reconnect by itself. Its API port stays open, so clients
connect and every request times out. The controller notices from the
label and after 10 minutes outside IBKR's reset window reports
`UPSTREAM_DOWN`, at once when Gateway shows its dialog saying IBKR
refused its saved session (the weekly full re-authentication) and the
outage began outside the window. It does that at most once an hour: a
second refusal within the hour waits the 10 minutes. With an unattended
login (`TWOFACTOR_CODE` set) it
also relaunches that mode, backing off to hourly until a relaunch logs
in or Gateway reports connected; otherwise it only reports, and you
restart once IBKR is reachable (`UPSTREAM_RELAUNCH` sets this).

### Symptoms

- `/health`: `upstream_connected: false`, `upstream_down_seconds`
  climbing; after the grace period `state: "UPSTREAM_DOWN"` and 503.
- `ALERT_UPSTREAM_DOWN`, followed by the captured window list, modal
  text, labels and `launcher.log` tail, then a relaunch.
- `UPSTREAM_RESTORED` once Gateway is connected again (only after an
  `ALERT_UPSTREAM_DOWN`; nightly-reset blips log a plain line).

### Root cause

Seen 2026-10-03: a reconnect failed with `SSLHandshakeException:
Remote host terminated the handshake`, Gateway showed the modal, and
stayed disconnected for about 17 hours. Dismissing the modal did not
start a reconnect; restarting did.

### Operator action

With relaunching on: usually none. Don't restart the container while
`upstream_recovery_active` is `true`: that also logs out the other
mode, and the controller is already relaunching on a schedule
(`next_relaunch_in_seconds`). If it keeps failing for hours, check
IBKR's system status page. With relaunching off
(`upstream_recovery_active: false`): restart the container once IBKR is
reachable.

---

## Summary: which scenarios are auto-recoverable?

| Scenario | Auto-recovery | Operator action | Detection |
|---|---|---|---|
| Short API port flap | ✅ next monitor cycle | ❌ not needed | `/health` flips briefly |
| Gateway JVM crash | ✅ in-place restart | ❌ not needed | `jvm_alive: false` in `/health` |
| Gateway's own daily auto-restart | ✅ adopts the new JVM | ❌ not needed | `ALERT_AUTO_RESTART status=adopted` at `AUTO_RESTART_TIME` |
| IBKR daily maintenance window | ✅ 8-min delay + re-auth | ❌ not needed | `ALERT_IBKR_MAINTENANCE_RECOVERY` inside the reset window |
| Gateway disconnected from IBKR, port still open | ✅ with an unattended login: relaunch after 10 min (at once behind the saved-session-refused dialog, at most once an hour), backing off to hourly | ✅ otherwise: restart once IBKR is reachable | `ALERT_UPSTREAM_DOWN`, `state: "UPSTREAM_DOWN"` |
| Gateway skips its scheduled logoff | ✅ the controller logs off 5 min later | ❌ not needed | `LOGOFF_BACKSTOP` |
| CCP rate limiter tripped (genuine) | ✅ silent cool-down | ❌ not needed (wait up to 20 min) | `ccp_backoff_seconds > 0` |
| **CCP lockout — concurrent/stranded session** | ❌ cannot auto-recover | ✅ log into IBKR Mobile (force-kicks TWS slot; web Portal does NOT) | `ALERT_CCP_PERSISTENT` + `ccp_lockout_streak >= 3` |
| **2FA automation failed** | ❌ cannot auto-recover | ✅ fix `TWOFACTOR_CODE` or VNC-enter | `ALERT_2FA_FAILED` |
| **JVM restart cap exhausted** | ❌ process exits | ✅ verify account, restart container | `ALERT_JVM_RESTART_EXHAUSTED` |

The three unrecoverable scenarios all emit structured `ALERT_*` log
tokens — wire your monitoring to grep for those prefixes. See
[`OBSERVABILITY.md`](OBSERVABILITY.md) for the full token contract.
