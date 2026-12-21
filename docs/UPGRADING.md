# Upgrading

Short reference for moving an existing `ibg-controller` deployment
from one version to the next. The [CHANGELOG](../CHANGELOG.md) is the
authoritative list of what changed; this file is the operator-facing
how-to.

## Version scheme

`ibg-controller` is pre-1.0 and follows [SemVer](https://semver.org/)
with the pre-1.0 caveat: **minor bumps in the `0.x` series are
allowed to contain breaking changes**. Every release that does
contain one calls it out in the **Removed** or **Changed** sections
of the CHANGELOG, and in this file under the corresponding version.

What's covered by the stability contract regardless of version:

- Names and key structure of `ALERT_*` log tokens
  ([`OBSERVABILITY.md`](OBSERVABILITY.md)).
- Field names and semantics of the `/health` JSON shape.
- Env var names listed in the README's env table.

Changes to any of those within `0.x` will still be called out — the
contract is "we won't break it *silently*", not "we won't break it".

## The upgrade workflow

### Gateway settings volumes

Check the mounts before replacing a Docker container. Substitute your
container name for `ibkr`.

```bash
docker inspect -f '{{range .Mounts}}{{println .Destination .Name}}{{end}}' ibkr
```

A mount over `/home/ibgateway/Jts` hides the image's Gateway installation.
After an image upgrade the controller may start the old launcher, or
startup may fail with `JAVA_HEAP_SIZE` set. A missing launcher warning
also warrants checking any custom install path or version. If you
already store settings separately and the installation is visible,
keep your existing mounts.

**Single mode with a named volume at Jts.** Pull or build the target
image first. Back up the volume and save your deployment configuration
and old image reference. Treat backups as sensitive because they can
include session tokens.

The example below stops the container and copies settings from the
read-only source into an empty volume. Keep the original for rollback.
Substitute your source volume name from the inspection above, a new
destination name and your target image tag.

```bash
OLD=gateway-jts
NEW=gateway-settings
IMAGE=ghcr.io/code-hustler-ft3d/ibg-controller:vX.Y.Z
docker image inspect "$IMAGE" >/dev/null &&
docker volume inspect "$OLD" >/dev/null &&
docker stop -t 90 ibkr &&
docker volume create "$NEW" &&
docker run --rm --network none --entrypoint bash \
  --mount "type=volume,src=$OLD,dst=/old,readonly,volume-nocopy" \
  --mount "type=volume,src=$NEW,dst=/home/ibgateway/settings" \
  "$IMAGE" -ec '
    dest=/home/ibgateway/settings
    test -s /old/jts.ini || { echo "Missing source jts.ini"; exit 1; }
    shopt -s dotglob nullglob
    files=("$dest"/*)
    [ "${#files[@]}" -eq 0 ] || { echo "Destination is not empty"; exit 1; }
    for f in /old/*; do
      case "${f##*/}" in ibgateway|jts.ini.tmpl) continue ;; esac
      cp -a -- "$f" "$dest/"
    done
    cmp /old/jts.ini "$dest/jts.ini"
  '
```

Continue only after a successful copy. Replace the old mount with
`-v gateway-settings:/home/ibgateway/settings` and set
`-e TWS_SETTINGS_PATH=/home/ibgateway/settings`. Use your actual new
volume name. For a bind mount, copy the same settings into a separate
host directory writable by UID 1000. See the
[Compose example](BOOTSTRAP.md#persisting-the-right-state) for both layouts
and how server overrides affect saved settings.

**Dual mode.** Check both settings paths before removing any container.
The defaults are `/home/ibgateway/Jts_live` and `/home/ibgateway/Jts_paper`,
outside `Jts`. If separately persisted, keep those mounts and remove
only the mount covering the installation. If they live in the container,
stop it and use `docker cp -a` to save both directories before recreating
it. Restore them as `Jts_live` and `Jts_paper` under a writable volume
mounted at `/home/ibgateway/settings`. Set
`TWS_SETTINGS_PATH=/home/ibgateway/settings/Jts` for this layout.

After recreation, check the paths in the controller logs and verify
each mode's settings and health. The launcher path should include the
expected Gateway version. Keep backups until verification is complete.

```bash
docker logs ibkr 2>&1 | grep -E 'Gateway launcher:|Gateway config dir'
```

### Docker image (built locally from source)

```bash
cd ibg-controller
git fetch --tags
git checkout vX.Y.Z                    # the tag you want
make                                    # rebuild the agent jar + stage controller
docker build -t ibg-controller:vX.Y.Z .
```

Recreate the container with the new image and your existing deployment
options, applying any mount changes above. Allow a clean shutdown with
`docker stop -t 90 ibkr` before replacement.

### Release tarball (prebuilt)

```bash
VER=X.Y.Z
curl -sSLO https://github.com/code-hustler-ft3d/ibg-controller/releases/download/v${VER}/ibg-controller-${VER}.tar.gz
tar -xzf ibg-controller-${VER}.tar.gz
cd ibg-controller-${VER}
DESTDIR=/home/ibgateway ./install.sh
# Restart the Gateway container so the new controller + agent are picked up
docker restart ibkr
```

### Rollback

Stop the upgraded container cleanly. Redeploy the previous image with
its saved environment and Gateway settings. If you changed the settings
layout, restore the original mounts and `TWS_SETTINGS_PATH` together.

## Per-version notes

Only versions that need operator attention are listed. If a version
isn't listed, it contained only additive changes that don't require
anything from you.

### Unreleased

If Gateway offers both IB Key and Passkey, the controller can select
Passkey before pressing Authenticate. Set `TWOFA_DEVICE=Passkey` and
`PASSKEY_AUTHENTICATE=yes`, with `TWOFACTOR_CODE` unset. A TOTP secret
combined with `TWOFA_DEVICE=Passkey` stops automation at the selector.
If Gateway goes straight to the Passkey prompt, keep your existing
[Passkey configuration](../README.md#2fa).

For TOTP accounts the controller now checks for the English device
selector during the lockout wait and can select the configured device
sooner. No new setting is required. If the selector changes before
confirmation or the code prompt disappears, the controller stops that
attempt. Verify a full login before relying on unattended operation.

### v0.20.2

If you followed the earlier bootstrap example and mounted a volume at
`/home/ibgateway/Jts`, [move the settings to a separate volume](#gateway-settings-volumes)
before upgrading. Otherwise the old Gateway may still run, or startup
may fail with `JAVA_HEAP_SIZE` set. The new warning leaves your files
in place. Deployments that already keep the installation and settings
separate need no changes.

### v0.20.0

- **A Gateway that IBKR's weekly full re-authentication disconnects is
  relaunched within about a minute, not after
  `UPSTREAM_DOWN_GRACE_SECONDS`.** Nothing to do. When Gateway shows
  its dialog saying IBKR refused its saved session ("The security
  tokens associated with your login credentials have expired
  (routinely) ..."), the check that sees it raises `ALERT_UPSTREAM_DOWN`
  and `/health` turns 503 then, with a short `down_seconds` (30 or 60
  in field reports, against the full grace before). With an unattended login
  (`TWOFACTOR_CODE` set, or `UPSTREAM_RELAUNCH=yes`) the relaunch
  follows at once. If you alert on `ALERT_UPSTREAM_DOWN`, expect it
  earlier on those mornings.
- The grace you set still applies to every other disconnect, to an
  outage that began inside the reset window, and to a second refusal
  within an hour of the first.

### v0.19.1

- **`AUTO_RESTART_TIME` inside IBKR's reset window: a Gateway that kept
  its session is no longer stopped and logged in again** (issue #102).
  Nothing to do. If your logs show `ALERT_IBKR_MAINTENANCE_RECOVERY ...
  reason="self-restarted Gateway needs a full re-login"` followed ten
  minutes later by `ALERT_AUTO_RESTART status=failed_login`, with the
  API reachable in between, that was this; those nights now end in
  `status=adopted`. The controller now also reads Gateway's
  `launcher.log` for the line saying IBKR accepted the saved session,
  and does not type a login once it is there. When the session really
  is gone, the login on the restarted Gateway starts 30 s later than
  before, and `status=failed_login` comes 30 s after that login fails.
  `status=adopted` has one new `reason`, `API port ... open after the
  re-driven login failed`: Gateway logged in while a login from the
  controller was failing, and is kept.

### v0.19.0

- **The image is built from Ubuntu and IBKR's installer, not on
  gnzsnz's image.** Nothing to do if you pull the release image: env
  vars, ports, volumes, the `ibgateway` user (1000:1000), paths and
  start-up hooks (`START_SCRIPTS`, `X_SCRIPTS`, `IBC_SCRIPTS`,
  `CONTROLLER_SCRIPTS`) are the same, and `USE_IBG_CONTROLLER=no` still
  starts IBC 3.24.2. Gateway moves from 10.50.1g to 10.50.1h.
- **If you build the image yourself with `--build-arg
  UPSTREAM_IMAGE=...`**, that argument is gone. A bare `docker build .`
  still builds the release's pins. For another Gateway version pass
  `IB_GATEWAY_VERSION` and both installer checksums; see "Build the
  ibg-controller image" in [`FROM_IBC.md`](FROM_IBC.md).
- **If you install ibg-controller into your own image**
  ([`MIGRATION.md`](MIGRATION.md)), nothing changes: the release tarball
  is the same.
- Images up to v0.18.x stay published and unchanged.

### v0.18.0

- **The image runs ibg-controller unless told otherwise.** Until now it
  started IBC unless `USE_IBG_CONTROLLER` was exactly `yes`.
  - You set `USE_IBG_CONTROLLER=yes`: nothing changes.
  - You set nothing and want IBC: add `USE_IBG_CONTROLLER=no`. With
    `CUSTOM_CONFIG=yes` (your own IBC `config.ini`) the image keeps
    starting IBC anyway and logs a notice asking you to choose.
  - You set nothing and your settings are env vars: the controller reads
    the same ones (`TWS_USERID`, `TWS_PASSWORD`, `TRADING_MODE`,
    `TWOFACTOR_CODE`, ...). At start-up it lists any IBC settings it
    doesn't honor. See [`FROM_IBC.md`](FROM_IBC.md).
  - You wrote `true`, `1`, `on` or `"yes"` with its quotes: that started
    IBC before, without a word. It now starts ibg-controller. `false`,
    `0` and `off` mean `no`. Any other value stops the container with
    `USE_IBG_CONTROLLER='...' is not a value this image understands`.
  The first log lines say which one is running: `Login automation:
  ibg-controller` or `Login automation: IBC`.
- **If you are switched from IBC, the controller's `/health` starts
  listening on port 8080 inside the container.** It is read-only status
  (state, version, ports, timings; no credentials or account data) and
  is reachable from outside only if you publish that port or share a
  Docker network. `CONTROLLER_HEALTH_SERVER_PORT=` (empty) turns it off;
  the Docker healthcheck then fails, so override or disable that too.
  The command server stays off unless you set
  `CONTROLLER_COMMAND_SERVER_PORT`.
- **The Docker healthcheck reports healthy on the IBC path.** It asks the
  controller's `/health`, which nothing serves when IBC runs, so those
  containers showed unhealthy for good. If something of yours restarts
  unhealthy containers, it no longer has that reason to.

### v0.17.2

- **New `ALERT_AUTO_RESTART status=session_expired`.** With
  `AUTO_RESTART_TIME`, the night IBKR wants a full login (the weekly
  re-authentication) used to end in `status=failed_login` (WARNING)
  after a 120 s wait. It now logs `status=session_expired` (INFO) and
  starts the fresh Gateway at once. Nothing to do unless a monitor of
  yours matches the status values by name: add the new one. A monitor
  that pages on `failed_*` stops paging for that night.

### v0.17.0

- **Ubuntu 26.04 base, Gateway 10.50.1g.** Release images build on
  gnzsnz's 10.50.1g, which moved from Ubuntu 24.04 to 26.04: Python
  3.14, bash 5.3, and Ubuntu's Rust coreutils for `date`, `seq`,
  `sleep`, `tr` and most other core commands (the GNU ones are installed
  as `gnudate`, `gnuseq`, and so on). Nothing to do for a container run
  as shipped. If you build an image on top of this one, install packages
  by their 26.04 names and check scripts of your own that rely on
  GNU-only options.

### v0.16.0

- **IB Gateway 10.50.1f.** Release images move from 10.45.1j to the
  current stable line. Your first login runs on the new Gateway version;
  settings in an existing `Jts` volume carry over.
- **With only one of `AUTO_LOGOFF_TIME` / `AUTO_RESTART_TIME` set, the
  controller selects that mode.** Only `AUTO_RESTART_TIME`: Gateway now
  restarts at that time and keeps the session, instead of logging off at
  its default 11:45 PM; with IB Key that means a re-approval about weekly
  instead of nightly. Only `AUTO_LOGOFF_TIME`: if you had switched Gateway
  to Auto restart over VNC, it goes back to Auto logoff, the mode your env
  asks for.
- **With TOTP, another session of the same username is now taken over.**
  IBKR shows "Existing session detected" after the TOTP code is accepted,
  which the controller didn't answer, so the login failed and the other
  session (Client Portal on the web, desktop TWS) stayed. With the
  default `primary` it now continues once per Gateway launch, which logs
  the other session out. If that session logs back in, the controller
  gives way and halts with `ALERT_EXISTING_SESSION_CONFLICT` instead of
  taking it again. Set `EXISTING_SESSION_DETECTED_ACTION` to `secondary`
  or `manual` to always keep the other session.
- **AM times work.** If you'd set a PM time to work around the AM
  limitation, you can now use the time you meant.

### v0.15.1

- **`TWS_ACCEPT_INCOMING` is honored.** If you carried
  `TWS_ACCEPT_INCOMING=accept` or `reject` over from IBC, the controller
  now answers the "Accept incoming connection" dialog accordingly; it
  used to leave it waiting. Unset or `manual`: no change.

### v0.15.0

- **`/health` can now be 503 while the API port is open.** A new state,
  `UPSTREAM_DOWN`, means Gateway has reported no connection to IBKR for
  10 minutes outside the reset window. With an unattended login
  (`TWOFACTOR_CODE` set) the controller then relaunches that mode (10,
  20, 40, then 60 minutes apart); with IB Key, a passkey or a VNC login
  it only reports. `UPSTREAM_RELAUNCH=yes|no` changes that. **What
  changes for you:** if a monitor restarts containers on a 503, make it
  defer while `upstream_recovery_active` is `true` — a container restart
  also logs out the other mode. `ALERT_UPSTREAM_DOWN` is the page;
  `UPSTREAM_RESTORED` is the all-clear.
- **The controller logs off for Gateway when its own timer misses.**
  Only for a logoff time you set with AM or PM (`05:01 PM`) that Gateway
  showed back on that login — no `AUTO_LOGOFF_TIME`, or a bare or
  24-hour time, no change. If you have one, expect an occasional
  `LOGOFF_BACKSTOP` line 5 to 60 minutes after it, then the usual relogin
  (a phone approval if you use IB Key). That is the logoff you
  configured; Gateway was sometimes skipping it. It stays off when
  `TIME_ZONE` and `TZ` disagree, since Gateway's 05:01 PM would not be
  the controller's: set both to the same zone.
- **The reset window is wider:** 23:30-02:00 ET instead of 23:30-00:30,
  matching IBKR's published North America schedule. A clean exit or a
  cold start between 00:30 and 02:00 ET now waits the 8-minute re-auth
  delay. Accounts hosted in Asia: set `IBKR_RESET_WINDOWS` and
  `IBKR_RESET_TZ`.

### v0.14.0

- **Rejected credentials now halt instead of retrying.** When Gateway
  says the username or password is invalid, the controller dismisses the
  dialog and halts: the container stays up, `/health` reports
  `"state": "HALTED"`, and `ALERT_HALTED` follows `ALERT_LOGIN_FAILED
  reason="bad-credentials"`. The weaker launcher.log fingerprint (IBKR
  answered the handshake, then the auth timer expired) halts when two
  consecutive attempts show it. Before, the login was retried, and with
  heal-in-place plus a restart policy that meant indefinitely, which
  risks IBKR locking the account. **What changes for you:** after fixing
  `TWS_USERID` / `TWS_PASSWORD`, restart the container yourself. The
  generic "Login failed" / "Authentication failed" wordings stay
  alert-only.

### v0.13.0

- **A persistent CCP lockout now halts instead of exiting.** When the
  controller gives up on a CCP lockout (`ALERT_CCP_PERSISTENT_HALT`, or
  `ALERT_JVM_RESTART_EXHAUSTED` with `CCP_LOCKOUT_MAX_JVM_RESTARTS` set),
  it releases the IBKR session cleanly and then stays up with `/health`
  reporting `"state": "HALTED"`, followed by `ALERT_HALTED`. It used to
  exit, and since v0.12.0 a live exit restarts the container: a fresh
  container re-authenticated at once against the slot that was still
  held, which is the loop the halt exists to prevent, and endless under
  an unlimited restart policy. **What changes for you:** after clearing
  the slot (log into IBKR Mobile as that user), restart the container
  yourself, exactly as the alert's remediation already said. A monitor
  that keys on `HALTED` now covers both halts.
- **Unlimited `on-failure` (v0.12.1's advice) needs this release.** On
  older versions a persistent CCP lockout exits and restarts into the same
  lockout, endlessly. One case still retries under any restart policy:
  rejected credentials (`ALERT_LOGIN_FAILED reason="bad-credentials"`) —
  stop the container until the password is fixed.

### v0.12.1

- **A dead port forwarder now restarts itself.** `run.sh` watches each
  mode's socat wrapper alongside the controllers and restarts one that
  exits, with that mode's ports. Previously the wrapper restarted socat
  but nothing restarted the wrapper: a field report saw 4003/4004
  refused for about 29 hours while `/health` stayed green.
- **`/health` gains `socat_port` and `socat_port_open`.** Additive, and
  not counted into `status`. If you monitor client reachability, read
  `socat_port_open` or probe 4003/4004 directly — not 4001, which can
  be fine while every client is cut off. Give it a grace period: it
  reads false briefly after each login, before the forwarder starts.
- **Drop the retry count from your restart policy.** Use `on-failure`,
  not `on-failure:3`. Docker never resets that count after a healthy
  run — only when you start or recreate the container — so three exits
  spread over months use it up for good. Checked in Docker's source.
  The controller bounds its own retries, so unlimited restarts can't
  storm.

### v0.12.0

- **A mode that fails to log in now heals itself first.** On the
  failure behind the 2026-09-30 incident (the API port never opening
  after login) and on a 2FA failure that isn't the operator's to fix,
  the controller relaunches its own Gateway and logs in again, up to
  three times with pauses of 60, 120 and 240 s. The relaunch runs the
  full pipeline including 2FA, and the other mode in a dual-mode
  container is not touched. Only if that fails does the controller exit.
- **Dual mode: when a controller does exit, live takes priority.** If
  live's controller exits, paper is stopped cleanly and the container
  exits non-zero, so Docker's restart policy brings both back. If
  paper's exits, live keeps running undisturbed and paper returns on the
  next restart; the container reports unhealthy until then. Previously
  either one dying was masked by the other and nothing restarted it — a
  field report lost about nine hours of live trading that way.
- **Set a restart policy if you haven't.** The README examples now
  include `on-failure:3`. Without a restart policy, a controller that
  gives up stops the container for good.
- **`post-auth-no-progress` no longer tells you to check your password
  first.** It isn't the bad-credentials signature and has been seen to
  clear on a plain retry. The message now leads with retrying.

### v0.11.1

- **A clean Gateway exit no longer logs at `ERROR`.** A scheduled Lock
  and Exit logoff exits with code 0, and that was logged at `ERROR`
  alongside real faults. It now logs at `INFO` and names the configured
  schedule. **If you alert on `ERROR` lines you will see fewer of them**,
  which is the point; nothing about the recovery changed.
- **Two new tokens**: `ALERT_HALTED` (the controller stopped on purpose
  and nothing will proceed until a person acts) and
  `ALERT_2FA_MANUAL_WINDOW` (a 300 s window where finishing the login
  over VNC still rescues the session). Both are additive — grep-by-prefix
  monitors need no change.
- **Known limitation, now stated**: an AM `AUTO_LOGOFF_TIME` or
  `AUTO_RESTART_TIME` cannot be written. Gateway keeps AM/PM in a
  separate control the agent cannot reach, so an AM value is stored as PM
  and `ALERT_CONFIG_NOT_APPLIED` fires on every login. The controller now
  warns before the write. Use a PM time or an external scheduler.
- **If anything in your stack restarts unhealthy containers**, read the
  note in the README: a halted container answers 503 on `/health` by
  design, and a Kubernetes liveness probe, Swarm, an autoheal sidecar or
  a "restart unhealthy" monitor will restart it and recreate the login
  loop the halt prevents. Point liveness at `/ready`.

### v0.11.0

- **A 2FA failure you have to fix now halts instead of exiting.** When
  the account's 2FA setup is the blocker — two methods enabled, a
  `TWOFA_DEVICE` matching no entry in Gateway's list, or a passkey
  prompt without `PASSKEY_AUTHENTICATE` — the controller waits 300 s
  for a manual login over VNC and then stops, holding the container up
  with `/health` answering 503 and state `HALTED`. Previously it exited
  with status 1, and a container with a restart policy re-ran the same
  failing login every few minutes, which is how accounts reach IBKR's
  rate limiter. **If your orchestration watches for container exits,
  watch the health check instead** — a halted container is up and
  unhealthy, not gone. Transient agent failures still exit as before.

### v0.10.0

- **Optional passkey support (PR #29).** New env var
  `PASSKEY_AUTHENTICATE` (default unset = off). Nothing changes unless
  you set it to `yes`, in which case the controller presses
  **Authenticate** on Gateway's passkey prompt and leaves the WebAuthn
  ceremony to an authenticator you run alongside the container. Without
  it, a passkey prompt fails loudly exactly as in v0.8.1 and v0.9.0, now
  with a `remediation=` hint on the alert line. One new additive
  `ALERT_2FA_FAILED` reason, `"passkey Authenticate lookup failed"` —
  grep-by-prefix monitors need no change.

- **A Lock and Exit schedule that doesn't stick is now reported (#30).**
  If you set `AUTO_LOGOFF_TIME` or `AUTO_RESTART_TIME`, the controller
  now re-opens Configure → Settings after applying it and reads the
  value back, closing with Cancel. This adds a few seconds to the
  post-login config pass. If Gateway didn't keep the value, you get a
  new ERROR-level token,
  `ALERT_CONFIG_NOT_APPLIED mode=… setting="…" env_var=… requested="…" reason="…"`,
  meaning the daily logoff or restart will not happen. It is worth
  paging on: the session stays healthy, which is exactly why a missing
  schedule otherwise goes unnoticed. If the dialog can't be read, a
  WARNING says the value is unverified instead. Nothing to change unless
  the token fires; if it does, an external scheduled restart is the
  reliable substitute.
- **A mis-shaped `TWOFACTOR_CODE` now stops the controller at startup
  (#32).** The value must be the base32 secret from IBKR's Mobile
  Authenticator enrolment. A generated six-digit code, or anything else
  that isn't base32, now exits with status 2 and
  `ALERT_2FA_FAILED reason="TWOFACTOR_CODE is not a base32 secret"`
  before any login attempt. Previously the same value got through a full
  username/password login and then crashed with a Python traceback at
  the 2FA dialog. Deployments with a valid secret, or with it unset for
  IB Key, are unaffected. If you see the token, put the secret in
  `TWOFACTOR_CODE` (or `TWOFACTOR_CODE_FILE`) and restart.
- **The 2FA device selector tolerates case and spacing (#34).** On
  multi-method accounts, `TWOFA_DEVICE` is now matched against Gateway's
  device list without regard to case, whitespace or HTML markup, as long
  as exactly one entry matches. When nothing matches, the controller log
  lists the entries it found (`have=[…]`). This is a change to the
  in-JVM agent, so it only takes effect from the new image, not by
  swapping the controller script. No configuration change is needed.

### v0.9.0

- **If you set `AUTO_RESTART_TIME`, the controller no longer relaunches
  Gateway after Gateway's own daily restart (issue #23).** It detects
  install4j's restarter (by the mtime of `.install4j/restarter.log`
  next to the launcher), waits for the instance Gateway is bringing up,
  adopts it, and resumes monitoring — typically a few seconds, with no
  login and no second factor, instead of the previous race that ended
  in a cold login every night. **Default-on behaviour change.** If you
  need the old behaviour, set `AUTO_RESTART_ADOPT=no`.
  - New env vars: `AUTO_RESTART_ADOPT` (default `yes`),
    `AUTO_RESTART_ADOPT_TIMEOUT_SECONDS` (default `90`),
    `AUTO_RESTART_PROBE_SECONDS` (default `15`).
  - **Small added latency on clean exits.** When a code-0 exit leaves no
    fresh `restarter.log`, the controller spends up to 5 s re-checking
    for a late one and up to `AUTO_RESTART_PROBE_SECONDS` asking the
    agent socket whether a Gateway JVM it didn't spawn is already
    running, before falling through to the relaunch. Worst case ~20 s
    added to a clean-exit recovery; crashes (non-zero exit) are
    unaffected. Set `AUTO_RESTART_PROBE_SECONDS=0` to drop the probe.
  - New log token: `ALERT_AUTO_RESTART` (INFO on `status=adopted`,
    WARNING on the `failed_*` statuses). Grep-by-prefix monitors need
    no change; add it if you want nightly visibility.
  - Watch for on the first night after upgrading:
    `ALERT_AUTO_RESTART mode=… status=adopted` at your configured
    restart time. A `failed_*` status means the controller fell back to
    the pre-fix relaunch for that night — the details are in the
    `AUTORESTART:` lines above it.
  - Pure Python, no agent-jar change — pull the new image or, if you
    build from source, `make`.
- **The upstream Gateway base moved 10.45.1g → 10.45.1j** (still the
  gnzsnz `:stable` line). Live-validated on a real dual-mode account:
  both modes reach `MONITORING`, login and 2FA drive cleanly, no
  `ALERT_*` tokens. On arm64 the image also sheds 112 MB of x86-64
  browser payload that could never execute there.
- **If you build the image yourself, `docker build .` now produces the
  release base by default.** `UPSTREAM_IMAGE` previously defaulted to
  the moving `:stable` tag, which meant a bare build could silently use
  a stale cached base and label it `unknown`. Override
  `--build-arg UPSTREAM_IMAGE=` to build against a different Gateway,
  and pass `IB_GATEWAY_VERSION=` with it so the image label stays
  honest.
  - If you don't set `AUTO_RESTART_TIME`, Gateway never restarts
    itself, so neither signal fires and every exit takes the existing
    recovery path — apart from the added detection delay above.

### v0.8.1

- **Passkey/WebAuthn accounts now fail loudly instead of hanging
  (issue #22).** IBKR forced some regions (Hong Kong, Japan as of
  2026-08) off TOTP onto passkeys; Gateway then opens a browser flow a
  headless container can't satisfy. The controller detects it and emits
  `ALERT_2FA_FAILED reason="passkey/WebAuthn 2FA flow - unattended login
  not supported"` (a new additive reason — grep-by-prefix monitors need
  no change). No unattended workaround exists for a passkey-forced
  account; the fix is account-side (switch back to Mobile Authenticator
  if offered) or attended login via VNC. Pure Python, no agent-jar
  change — pull the new image or, if you build from source, `make`.

### v0.8.0

Multi-method 2FA, continued from v0.7.0 (issues #7, #20 / PR #21):

- Gateway's multi-method dialog turns out to have **two
  account-dependent shapes**: the pre-defaulted code dialog v0.7.0
  handles, and a device-selector list. The controller now detects and
  drives both. This supersedes the v0.7.0 note below that said the
  switch control couldn't be driven — it can be driven mechanically,
  but IBKR **rejects the mid-challenge switch server-side**, so the
  operator remediation is unchanged: set your preferred method to the
  one matching `TWOFACTOR_CODE` (Client Portal → Settings → User
  Settings → Security → Secure Login System).
- Selector-shaped accounts that previously saw a false
  `2FA handled successfully` followed by a dead login now get a clear
  failure. If your monitoring matches `ALERT_2FA_FAILED` reasons,
  three new values exist: `"2FA device switch produced no code-entry
  dialog"`, `"JLIST_SELECT on 2FA device selector failed"`,
  `"CLICK_IN_WIN OK on 2FA device selector failed"`
  ([OBSERVABILITY.md](OBSERVABILITY.md)).
- **The agent jar changed** (new `JLIST_SELECT` command), so pull the
  new image — or if you build/install from source, rebuild so the new
  jar is picked up.

### v0.7.0

**Multi-method 2FA fix (issue #7) + a small log-redaction hardening.**

If your IBKR account has a **single** 2FA method: nothing changes.

If your account has **more than one** 2FA method (e.g. IB Key + Mobile
Authenticator), Gateway defaults the login dialog to one of them. The
controller now reads which method the dialog is asking for and:
- **types the TOTP only if it matches** the method `TWOFACTOR_CODE`
  satisfies (default: Mobile Authenticator). This is the case that
  already worked — it still works.
- **fails clearly if Gateway defaulted to a different method**, with
  `ALERT_2FA_FAILED reason="2FA method mismatch"` and a remediation
  line — instead of silently typing the code into the wrong method
  (the old behavior that produced the #7 failure).

**If you hit the mismatch failure:** set your IBKR account's preferred
2FA method to the one matching `TWOFACTOR_CODE` (Mobile Authenticator),
so Gateway defaults to it. Automated *switching* away from Gateway's
default is not implemented yet (the dialog's switch control is a hidden
link we haven't been able to drive safely — see #7). You can also set
`TWOFA_DEVICE` if your dialog's method wording differs from the default.

This release is pure Python (no agent-jar change), but pulling the new
image is the normal upgrade path.

### v0.6.3

**Security fix — upgrade recommended.** A plaintext IBKR password
could be written to the controller's logs.

The in-JVM agent's window dump emitted `JPasswordField` contents
(`getText()` returns the plaintext password), and the controller's
login-failure diagnostic logs that dump at ERROR level. So if the
`Log In` button click failed, your password could appear in
`docker logs` — the output the bug-report template asks for.

It was **not** an every-run leak: it required a login-button-click
failure with the password field populated. But the latent path
shipped through v0.6.2.

v0.6.3 masks `JPasswordField` at the agent (`<redacted password
len=N>`, never the value), routes the login-failure and TEST_MODE
dumps through `_redact_logs` for account numbers, and makes the
agent's `GETTEXT` refuse password fields.

**Action:**
- Pull v0.6.3 and redeploy (rebuild the image so the new agent jar
  is picked up — this fix is in the Java agent, not just the Python).
- If you ran v0.6.2 or earlier and **shared or aggregated controller
  logs from a login failure**, treat those logs as
  password-bearing and rotate the IBKR password. Logs from
  successful logins are unaffected (the dump only fires on the
  failure path).

### v0.6.2

**No breaking changes.** Real fix for the dual-mode post-login config
bug that v0.6.1's diagnostic logging surfaced.

Symptom (pre-v0.6.2 in dual mode): paper applied `READ_ONLY_API` /
`TWS_MASTER_CLIENT_ID` / etc. correctly; live silently failed at the
"open Configure → Settings dialog" step with `agent CLICK 'Settings':
ERR not_found type=button name=Settings` in the v0.6.1 logs.

Root cause: live mode emerges from 2FA + Authenticating overlays
into the CONFIG state with the EDT still processing window
tear-down. `_config_open()`'s 0.3 s sleep between the Configure
click and the Settings click was enough on a quiescent EDT (paper,
which skips 2FA) but not on a busy one (live), so the Settings
JMenuItem wasn't yet findable in `Window.getWindows()` when the
agent looked for it.

Fix: wait for the window stack to settle (no modal dialogs, no
Authenticating overlay), raise the inter-click delay to 1.0 s,
and add an outer 3-attempt retry as a backstop. Cost on the success
path is ~1 s of additional wait per CONFIG transition.

**No operator action required for the redeploy** beyond pulling the
new image. Anyone who was hitting the bug should see the live-mode
post-login config knobs (`READ_ONLY_API`, `TWS_MASTER_CLIENT_ID`,
`AUTO_LOGOFF_TIME`, `AUTO_RESTART_TIME`) actually apply this
release.

What you'll notice in the logs:

```
HH:MM:SS [INFO] [live] Post-login config env: ... READ_ONLY_API='no' (coerced=False) ...
HH:MM:SS [INFO] [live] Applying post-login configuration from env vars
HH:MM:SS [INFO] [live]   Navigating to API → Settings
HH:MM:SS [INFO] [live]   Setting Read-Only API = False
```

— with `[live]` prefixes that v0.6.1 introduced and the apply path
that v0.6.2 unblocks.

### v0.6.1

**No breaking changes.** Operational improvement for dual-mode
deployments: every log line now carries a `[live]` or `[paper]`
prefix so dual-mode containers' interleaved stdout in
`docker logs <container>` is finally attributable.

The new format is:

```
<timestamp> [<LEVEL>] [<mode>] <message>
```

In single-mode (`TRADING_MODE=live` or `TRADING_MODE=paper`) the
prefix is informative but non-noisy. In dual-mode
(`TRADING_MODE=both`) it lets you tell `[live]` and `[paper]` lines
apart at a glance.

`handle_post_login_config()` also logs the env-var values it
observed (on both the apply and the skip paths) so it's now
explicit which knobs each controller saw vs. perceived as empty.
Useful for diagnosing env-transmission bugs in compose / Docker
secrets / orchestrator setups.

**Action for monitoring consumers:** any log-grep that anchors
strictly on the level bracket plus the next token (e.g.
`^[0-9:]+ \[INFO\] (Applying|Post-login)`) needs to accommodate the
new `[<mode>] ` segment between them. Greps that match
`ALERT_*` tokens elsewhere in the line are unaffected — the
ALERT tokens already include `mode=<value>` per
[OBSERVABILITY.md](OBSERVABILITY.md)'s grep-contract.

### v0.6.0

**Breaking change for anyone still on the `USE_PYATSPI2_CONTROLLER`
env-var name.** The toggle was renamed to `USE_IBG_CONTROLLER` in
v0.5.13, with the old name honored as a deprecated alias and a
startup warning printed by `run.sh`. v0.6.0 removes the alias.

If your `docker-compose.yml` / `.env` / `docker run -e` invocation
still says:

```yaml
USE_PYATSPI2_CONTROLLER: "yes"
```

rename it to:

```yaml
USE_IBG_CONTROLLER: "yes"
```

before pulling v0.6.0. After the upgrade, if `USE_IBG_CONTROLLER` is
unset (because the old name was the only thing in the env file),
`run.sh` falls through to the IBC path — same behavior as if the
toggle had never been set, but probably not what you wanted.

If you don't see the warning `USE_PYATSPI2_CONTROLLER is deprecated;
rename to USE_IBG_CONTROLLER` in your v0.5.13 / v0.5.14 logs, you've
already migrated and there is nothing to do.

**Why a v0.6.0 minor bump for one env-var rename:** the project's
stability contract (in this file, just above the per-version notes)
calls minor bumps the boundary for breaking changes in pre-1.0. v0.6.0
is the right shape; v0.5.15 would have been a SemVer violation. The
change is small in size but has the contract weight of a minor bump.

**Why not keep the alias longer:** the project just started getting
public attention but has effectively zero deployed consumers outside
the maintainer's own stack. Removing the alias now while breakage
cost is low beats letting it linger as cruft for a year of imagined
backwards compat.

### v0.5.14

**No breaking changes.** Finishes the v0.5.13 cleanup by removing the
dead Python helpers in `gateway_controller.py` that referenced
`gi.repository.Atspi`, then dropping the apt packages those imports
required.

- `gateway_controller.py` no longer does `import gi` or
  `from gi.repository import Atspi` at module load. Removed: the
  `find_descendant`, `wait_for`, `get_states`, `_dump_tree`,
  `_read_text`, `set_text(node, ...)`, `click(node)` helpers
  (zero live callers — all UI work routes through `agent_*` calls).
  `_StubApp` was renamed to `_AppHandle` and slimmed to the two
  methods callers actually use (`get_name()`, `get_process_id()`).
  `CONTROLLER_TEST_MODE=1`'s post-Log-In tree dump now uses the
  agent's `WINDOW` command instead of the (empty) AT-SPI tree.
- `Dockerfile` drops `python3-gi`, `gir1.2-atspi-2.0`, and
  `at-spi2-core` from apt install. The runtime layer is now just
  `python3 matchbox-window-manager curl` on top of the upstream
  `gnzsnz/ib-gateway` base.
- `tests/test_pure_logic.py` no longer needs to mock `gi` /
  `gi.repository` / `gi.repository.Atspi` in `sys.modules` to load
  the controller — `python3 gateway_controller.py` works on any host
  with stdlib.
- `smoke-test-image` CI job no longer installs `python3-gi`/etc.
  on the runner; the import succeeding without them is now the
  regression guard.

**No operator action required for the prebuilt GHCR image** beyond
the redeploy. Image size shrinks by ~5 MB (the gi/Atspi stack and
its transitive deps).

If you maintain a fork that still imports `gi.repository.Atspi`
directly from `gateway_controller.py`, those imports won't be there
on v0.5.14 — pin to your fork's branch, not `:latest`.

### v0.5.13

**No breaking changes for image consumers.** Image cleanup — drops
the AT-SPI / ATK install steps and JRE accessibility-bridge
configuration that v0.5.12 made dead weight. Specifically:

- `Dockerfile` no longer installs `gir1.2-atspi-2.0`-related-only
  packages (`libatk-wrapper-java`, `libatk-wrapper-java-jni`,
  `dbus-x11`) or writes `accessibility.properties` /
  `libatk-wrapper.so` into the JRE. The bridge they served was
  disabled in v0.5.12 and there are no consumers.
- `docker/run.sh` no longer starts a D-Bus session bus or
  `at-spi-bus-launcher` / `at-spi2-registryd`. The `stop_ibc`
  shutdown sequence drops the matching teardown.
- `-Xbootclasspath/a:/usr/share/java/java-atk-wrapper.jar` is
  removed from the JVM args (the JAR is no longer in the image).
  `-Djavax.accessibility.assistive_technologies=` stays in place
  as defense-in-depth.
- All user-facing docs (README, MIGRATION, ARCHITECTURE, CONTRIBUTING)
  now reflect the post-v0.5.12 reality.

**Env-var rename — backwards compatible.** The historical
`USE_PYATSPI2_CONTROLLER=yes` toggle is renamed to
`USE_IBG_CONTROLLER=yes`. The old name is honored as a deprecated
alias and `run.sh` prints a one-line warning at startup so existing
compose files keep working. Update at your leisure.

**If you build your own image** based on the Dockerfile in this
repo: the runtime apt-install line shrinks to
`python3 matchbox-window-manager curl` and the JRE-config `RUN`
block is gone. Pull the new `Dockerfile` and rebuild. If you've
forked the Dockerfile, drop the AT-SPI packages and the
accessibility.properties write yourself when you bring the fork
forward.

**No operator action required for the prebuilt GHCR image** beyond
the redeploy. Image size shrinks slightly; nothing changes at
runtime.

### v0.5.12

**No breaking changes.** Image-internal fix for the most common
cause of `CCP LOCKOUT DETECTED` warnings — they were almost always
an intra-JVM `AtkWrapper` deadlock, not an IBKR-side rate-limit
kick. The 20-second `AuthTimeoutMonitor-CCP` timer was firing
locally because `JTS-Login-*` was parked in `AtkUtil.invokeInSwing`
waiting on a `FutureTask` that the AWT EventQueue couldn't run
(itself stuck at `AtkWrapper$6.dispatchEvent`). IBKR was never
reached. See CHANGELOG.md v0.5.12 for the SIGQUIT thread-dump
evidence.

v0.5.12 disables the AT-SPI bridge inside the JVM by passing
`-Djavax.accessibility.assistive_technologies=` (empty value).
`AtkWrapper` is never instantiated. The deadlock is structurally
impossible. Login UI work that previously used pyatspi tree-walking
now goes through the in-JVM `gateway-input-agent` socket — which is
pure Swing/AWT and unaffected by the disable.

**No operator action required beyond the redeploy.**

- No compose changes.
- No env var changes.
- No Dockerfile changes (the JRE's `accessibility.properties` file
  is left as-is; the runtime JVM flag overrides it).

What you'll notice in the logs:

- The `APP_DISCOVERY` line changed from
  `Waiting for IBKR Gateway in the AT-SPI desktop tree` to
  `Resolving Gateway app handle (agent-reported PID)`.
- Cold-start time is faster — no 2-second AT-SPI-tree poll cycles
  before login starts.
- `CCP LOCKOUT DETECTED` should be much rarer. If you still see
  it, see [DISCONNECT_RECOVERY.md → CCP lockout
  triage](DISCONNECT_RECOVERY.md#scenario-ccp-lockout-concurrent-ibkr-session)
  to distinguish a real broker-side lockout from the
  (now-impossible) deadlock signature.
- A new diagnostic file:
  `/tmp/jvm_console_${TRADING_MODE}.log` captures Gateway's JVM
  stdout/stderr. SIGQUIT (`kill -3 <jvm_pid>`) thread dumps land
  here. Pre-v0.5.12 the JVM streams were redirected to `/dev/null`.

### v0.5.10

**No breaking changes.** Additive bugfix for the IBKR daily-maintenance
CCP cascade. 2026-04-20/21 production incident: at 23:45:12 ET both
live and paper Gateway JVMs exited cleanly (code 0) when IBKR's
server-side maintenance window (~23:45-00:15 ET) forcibly shut down
every session. The existing recovery path re-auth'd ~8 seconds later
into a still-draining IBKR auth server, every re-auth was silently
dropped, and a CCP LOCKOUT cascade fired `ALERT_CCP_PERSISTENT_HALT`
on both modes before paper recovered ~35 min later (live was still
halted 60 min later when the operator intervened).

v0.5.10 adds a wallclock-driven maintenance-window guard:

- When the JVM exits with code 0 AND the current time is inside
  23:30-00:30 `America/New_York` (widened slightly around IBKR's
  published window), sleep `CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS`
  (default 480 = 8 min) before touching IBKR's auth server.
- Same guard on cold start — a container booting inside the window
  delays before clicking Log In. `on-failure` restart policies
  otherwise drive a fresh container straight into the same landmine.
- Non-zero exits (crashes, SIGTERM, SIGKILL) bypass the guard —
  they're not maintenance shutdowns and still get the fast-restart
  path.

No operator action required beyond the redeploy. No config change.
The TZ is hardcoded to `America/New_York` inside the guard and is
*not* read from the container's `TIME_ZONE` env — IBKR's window is
ET-anchored regardless of where the container thinks it lives, so
setting `TIME_ZONE=Europe/London` won't shift the guard off of ET.

New env var (optional; default is 8 min):

| Var | Default | When to tune |
|---|---|---|
| `CCP_MAINTENANCE_RECOVERY_DELAY_SECONDS` | `480` (8 min) | Tune upward if empirical data shows IBKR's server-side drain takes longer in your region. Tune downward only if you have strong evidence the drain finishes faster — otherwise you're giving up the mitigation. |

New grep-contract token (INFO-level, emitted once per recovery-path
entry when the guard fires):

```
ALERT_IBKR_MAINTENANCE_RECOVERY delay_seconds=480 mode=live reason="JVM exited with code 0"
```

What to watch after upgrading:

- If your containers previously fired `ALERT_CCP_PERSISTENT_HALT` in
  the 23:45-00:15 ET band, you should now see
  `ALERT_IBKR_MAINTENANCE_RECOVERY` in its place and a clean re-auth
  ~8 min later. The halt should still fire for genuine CCP lockouts
  outside the window (IBKR Mobile-kick remediation unchanged).
- `ALERT_IBKR_MAINTENANCE_RECOVERY` is expected and benign — the
  delay itself is the mitigation, not an error. Don't page on it.
  Wire it to a low-priority INFO channel if you want visibility into
  how often the guard fires.
- Dual-mode deployments (`TRADING_MODE=both`) emit the token
  independently per mode — expect live and paper each to fire once
  per maintenance cycle.

### v0.5.9

**BEHAVIOR CHANGE — read this before upgrading.** The automatic
CCP-lockout-triggered JVM restart loop is now **opt-in**. Pre-v0.5.9,
when the controller saw a persistent CCP lockout it fell into
`_escalate_to_jvm_restart` and cycled up to 5 SIGTERM-grace-SIGKILL
teardown attempts with adaptive cool-downs between them. v0.5.9 emits
the new `ALERT_CCP_PERSISTENT_HALT` grep token and `sys.exit(1)`
immediately by default. The restart loop is still available — you opt
in by setting `CCP_LOCKOUT_MAX_JVM_RESTARTS` to a positive integer.

Why the flip: a 2026-04-19 production incident traced 24h of stuck
state across live + paper accounts to the escalation loop itself.
Each teardown's SIGKILL fallback re-stranded the IBKR session slot
and extended IBKR's server-side zombie timer, so the 5 retries
compounded the lockout they were trying to clear instead of
resolving it. v0.5.6's clean UI logout (`WINDOW_CLOSING`) reduced how
often a teardown ends in SIGKILL but doesn't help in the post-CCP
disposed-shell state where Gateway's main window isn't findable —
exactly the state `_escalate_to_jvm_restart` runs in. The safer
default is "stop and page a human"; the loop is still there for
operators who decided the recovery vs. lockout-compounding tradeoff
the other way.

Also fixed in v0.5.9: SIGTERMs received before `MONITORING` state
(e.g., during boot, during LOGIN, while the 2FA dialog is up) no
longer emit a misleading `status=failed_unreachable` `ALERT_CLEAN_LOGOUT`.
Pre-auth states now emit `status=safe_no_session`, `POST_LOGIN` emits
`status=zombie_slot_cannot_release`, and `TWO_FA` tries to cancel
the in-flight 2FA dialog and emits `status=cancelled_pending_2fa` or
`status=failed_cancel_2fa`.

**If your deployment depended on the old auto-recovery behaviour**,
set `CCP_LOCKOUT_MAX_JVM_RESTARTS=5` to keep pre-v0.5.9 semantics.
For most operators, the recommended default is to **leave it at 0
and wire `ALERT_CCP_PERSISTENT_HALT` to paging** — the historical
"recovery" path was adding to the problem more often than it was
resolving it.

New env var (opt-in; default preserves halt-by-default behaviour):

| Var | Default | When to tune |
|---|---|---|
| `CCP_LOCKOUT_MAX_JVM_RESTARTS` | `0` | Set to `5` to restore the pre-v0.5.9 auto-restart loop (5 SIGKILL-capable teardowns with adaptive cool-downs). Supersedes `JVM_RESTART_MAX_ATTEMPTS`. Leave at `0` unless you have automation downstream that expects auto-recovery and no operator paging. |

New grep-contract statuses on `ALERT_CLEAN_LOGOUT`:
`safe_no_session`, `zombie_slot_cannot_release`,
`cancelled_pending_2fa`, `failed_cancel_2fa`. See
[`OBSERVABILITY.md`](OBSERVABILITY.md#alert_clean_logout) for the
full 7-status table.

What to watch after upgrading:

- `ALERT_CCP_PERSISTENT_HALT` (ERROR): new paging target. If this
  fires, the runbook is in the alert's `remediation=` field —
  **log into IBKR Mobile as this username** (iOS or Android). Per
  IBKR's docs, mobile login auto-logs-out all TWS/Gateway sessions
  and is the reliable kick for both concurrent and stranded slots.
  Then restart the container. IBKR's web Client Portal does NOT
  kick the slot (read-only concurrent; production-validated), so
  don't rely on it. Until the operator runs through this, the
  controller process stays exited.
- `ALERT_CLEAN_LOGOUT status=failed_unreachable` rate should drop
  sharply. Pre-v0.5.9, every boot-time SIGTERM (e.g., `docker stop`
  during the first 30s) emitted this — noisy and misleading. v0.5.9
  reclassifies those as `safe_no_session`.
- If you set `CCP_LOCKOUT_MAX_JVM_RESTARTS` to a positive value, the
  existing v0.5.5 alerts (`ALERT_JVM_UNCLEAN_SHUTDOWN`,
  `ALERT_JVM_RESTART_EXHAUSTED`) still apply. The loop behaviour is
  unchanged beyond the cap now coming from the new env var instead
  of the internal `_JVM_RESTART_MAX_ATTEMPTS` constant.

### v0.5.6

**No breaking changes.** Attacks the root cause of the stranded-session
CCP lockout that v0.5.5 contained but did not eliminate. Where v0.5.5
made the JVM teardown *safer* (longer grace, adaptive cool-down,
visibility), v0.5.6 makes it *correct*: the controller now dispatches a
UI-level window-close to Gateway's main window before any SIGTERM,
firing Gateway's own `WindowListener` — the same code path as a user
clicking the X button — which performs an ordered CCP session-close
server-side. If the clean close succeeds within
`CLEAN_LOGOUT_TIMEOUT_SECONDS` (default 15s), SIGTERM is skipped
entirely and no stranded slot is produced. If it fails (agent
unreachable, or JVM doesn't exit in time), the controller falls
through to v0.5.5's SIGTERM + grace → SIGKILL → adaptive cool-down
defenses.

Upgrade is strictly additive: best case, stranded slots stop
happening; worst case, you're back to v0.5.5 behaviour.

What to watch after upgrading:

- New `ALERT_CLEAN_LOGOUT` (INFO) emits on every teardown and
  lifecycle shutdown. `status=succeeded` is the happy path and the
  dominant case. `status=failed_unreachable` points at the agent /
  Gateway UI not being ready (rare after auth succeeds).
  `status=failed_timeout` means the UI close was delivered but
  Gateway's close handler didn't exit the JVM in time — if you see
  this alongside subsequent `ALERT_CCP_PERSISTENT`, raise
  `CLEAN_LOGOUT_TIMEOUT_SECONDS` before touching anything else. See
  [`OBSERVABILITY.md`](OBSERVABILITY.md#alert_clean_logout).

New env vars (all optional, all defaulted):

| Var | Default | When to tune |
|---|---|---|
| `CLEAN_LOGOUT_TIMEOUT_SECONDS` | `15` | Bump to 30 if `ALERT_CLEAN_LOGOUT status=failed_timeout` is frequent and correlates with follow-up `ALERT_CCP_PERSISTENT`. Lower only if you want to intentionally fall through to SIGTERM faster. |

v0.5.5's env vars (`JVM_TEARDOWN_GRACE_SECONDS`, `CCP_COOLDOWN_*`)
all still apply — they now govern the fallback path when the clean
logout fails, rather than every teardown.

### v0.5.5

**No breaking changes.** Defensive fix for a CCP-lockout failure mode
diagnosed on 2026-04-18: when a mid-life JVM restart had to SIGKILL
an unresponsive Gateway, IBKR's server sometimes held the session
slot past the then-fixed 1200s cool-down, so the *next* auth attempt
from the same controller hit silent-drop lockout even though no
concurrent web or mobile session existed. Symptoms looked identical
to the "log out of IBKR elsewhere" scenario from v0.4.7, but the
remediation was different — the stranded slot was ours, held
server-side until IBKR's timeout drained it.

What v0.5.5 changes:

- **Adaptive long cool-down.** After a CCP-triggered JVM restart, the
  controller now scales its silent wait by attempt index: 1200s →
  1800s → 2700s → 3600s (capped) → 3600s for the default
  `CCP_COOLDOWN_MULTIPLIER=1.5`. This gives IBKR escalating quiet
  time to drain any stranded slot before we next auth. Operators who
  want the old fixed-duration behaviour can set
  `CCP_COOLDOWN_MULTIPLIER=1.0`.
- **Extended SIGTERM grace for mid-life restarts.** Teardown now
  waits 30s (was hardcoded 20s) before escalating to SIGKILL,
  reducing the rate at which teardowns strand a slot in the first
  place. Tunable via `JVM_TEARDOWN_GRACE_SECONDS`. Distinct from the
  15s lifecycle-shutdown window in the SIGTERM handler, which is
  unchanged.
- **New `ALERT_JVM_UNCLEAN_SHUTDOWN` log token (WARNING)** fires on
  every SIGKILL-escalated teardown. Use it to correlate with
  subsequent `ALERT_CCP_PERSISTENT` emissions — if the pattern is
  "unclean shutdown → CCP lockout that *doesn't* clear after the
  adaptive cool-down", raise `CCP_COOLDOWN_MAX_SECONDS` above 3600.
  See
  [`OBSERVABILITY.md`](OBSERVABILITY.md#alert_jvm_unclean_shutdown).

New env vars (all optional, all defaulted):

| Var | Default | When to tune |
|---|---|---|
| `JVM_TEARDOWN_GRACE_SECONDS` | `30` | Bump to 60 if `ALERT_JVM_UNCLEAN_SHUTDOWN` is frequent — host is likely under CPU/memory pressure. |
| `CCP_COOLDOWN_SECONDS` | `1200` | Base cool-down duration. Unchanged from v0.5.4's internal default; just now tunable. |
| `CCP_COOLDOWN_MAX_SECONDS` | `3600` | Raise above 3600 only if lockouts keep firing after the cap is already being hit. |
| `CCP_COOLDOWN_MULTIPLIER` | `1.5` | Set to `1.0` to restore v0.5.4's fixed-duration behaviour. |

**If you're running pre-v0.5.5 and seeing the symptom** (persistent
CCP lockout on a mode you know has no concurrent session), the
manual remediation is: `docker stop` the container, **log into
IBKR Mobile as the affected username** (mobile login auto-logs-out
all TWS/Gateway sessions — the reliable kick for stranded slots),
then `docker start`. IBKR's web Client Portal is NOT effective here
(read-only concurrent for TWS slots; production-validated not to
kick). Once you're on v0.5.5+ the adaptive cool-down plus v0.5.6's
clean-logout path prevents most strandings before they happen.

### v0.5.4

**No breaking changes.** Polish + release-pipeline fix:

- `release-image.yml` now actually fires on tag push (v0.5.3's
  trigger was suppressed by GitHub's recursion guard). v0.5.4 is the
  first tag whose image, SBOM, and cosign attestation publish
  automatically end-to-end. No operator action required — just
  `docker pull ghcr.io/code-hustler-ft3d/ibg-controller:v0.5.4`.
- If you deployed v0.5.3 by building locally, you can keep that
  deployment; there is no functional difference in the controller
  between 0.5.3 and 0.5.4. Upgrade whenever convenient.
- If you want v0.5.3's image retroactively (e.g. to pin a known
  deployment by digest), a maintainer can invoke `gh workflow run
  "Release image" -f tag=v0.5.3` from the Actions tab to backfill
  it. File an issue if you need this.
- New community touchpoints: `CONTRIBUTING.md`, a feature-request
  template, and a question template. Nothing to upgrade — these
  just make it easier to extend or ask about the controller.

### v0.5.3

**No breaking changes.** Supply chain additions:

- Pre-built images are now published to GHCR on every tag:
  `ghcr.io/code-hustler-ft3d/ibg-controller:v0.5.3` (and `:0.5`,
  `:latest`). If you were building locally with `docker build`, you
  can switch to `docker pull` instead, but the local-build path is
  not deprecated.
- Every image is cosign-signed keyless. If you want to enforce
  signature verification in your deployment (recommended), see
  [`SECURITY.md`](../SECURITY.md) for the `cosign verify` recipe.
- SBOM is attached to the image as a signed attestation and to the
  GitHub release as `sbom.spdx.json`.

No action required — the existing `.env` and deployment flow keep
working. Wire up cosign verification at your leisure.

### v0.5.2

**No breaking changes.** Additive:

- New `ALERT_SHUTDOWN` log token (INFO-level) emitted on SIGTERM /
  SIGINT. Optional to wire up — it helps distinguish
  operator-initiated restarts from JVM crashes in dashboards. See
  [`OBSERVABILITY.md`](OBSERVABILITY.md#alert_shutdown) for the
  recommended threshold on `graceful=false` occurrences.
- New [`FROM_IBC.md` unsupported-IBC-keys matrix](FROM_IBC.md#unsupported-ibc-keys)
  for users on IBC evaluating a switch.

### v0.5.1

**No breaking changes.** Bug fix + new alert token:

- `BYPASS_WARNING` is now honored in both dismissal code paths (was
  only honored in the opportunistic post-login sweep before). If you
  had `BYPASS_WARNING` set and were seeing post-login disclaimers
  *still* block, v0.5.1 fixes that. No action required.
- New `ALERT_LOGIN_FAILED` token. Wire your alerting on it to catch a
  rotated-password-not-yet-mirrored-into-env scenario before the CCP
  streak escalates and IBKR locks the account.

### v0.5.0

**No breaking changes.** New tooling + alert:

- `scripts/ibc_config_to_env.py` one-shot migration tool for users
  coming from IBC. Also in the release tarball at the root.
- `ALERT_PASSWORD_EXPIRED` token. Surfaces the IBKR password-rotation
  warning dialog (with `days_remaining=N` when available) and the
  login-blocking expired variant. Wire alerting on this — IBC doesn't
  surface it this cleanly.

### v0.4.0

**Breaking behaviour change worth knowing about.** Auth-recovery
paths no longer invoke `do_restart_in_place` on credential failures.
Instead, a new in-JVM relogin sequence matches IBC's
`LoginManager.initiateLogin` semantics, staying in one JVM. This
avoids feeding IBKR's CCP rate limiter during retry loops. If you
had monitoring counting JVM restarts as a liveness signal, note that
a healthy running-but-reauthing controller will now show fewer JVM
restarts than previously.

## Watch for in your logs after an upgrade

First 30 minutes on a new version:

```bash
docker logs -f ibkr 2>&1 | grep -E 'ALERT_|ERROR|CRITICAL'
```

First successful login cycle confirms the upgrade is healthy:

```bash
curl -sf http://ibkr:8080/health | jq
# Expect: "status":"healthy", "state":"MONITORING", and
# the "version" field reflects the new release.
```

If `/health` reports the old version number, the image rebuild
didn't pick up the new controller — check your Dockerfile's `COPY`
step and rebuild without cache (`docker build --no-cache`).
