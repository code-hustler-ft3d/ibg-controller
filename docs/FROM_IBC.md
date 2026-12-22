# Migrating from IBC

A practical playbook for moving an IBC-based IB Gateway deployment to
`ibg-controller`. Covers the env-var mapping, the one-shot migration
tool, a cutover recipe, a rollback path, and behavior differences
worth knowing about.

IBC was retired on 1 September 2026. Its repository is archived, and
further work is limited to a planned final release and significant bug
fixes.

This guide targets the **Gateway / headless Docker** use case that
most `gnzsnz/ib-gateway-docker` users are on. TWS migration has the
same mapping but isn't yet live-validated — see the [What works
table](../README.md#what-works) in the README before you
commit to it for TWS.

## TL;DR

```bash
# 1. Run the one-shot tool against your existing IBC config.ini
./ibc_config_to_env.py /path/to/your/IBC/config.ini > .env

# 2. Review .env — especially anything in the warning lines on stderr
vim .env

# 3. Stand up a paper-mode container next to your existing one,
#    pointing at .env. Observe for 72 hours, then cut live over.
docker run -d --name ibkr-new --env-file .env \
  -e TRADING_MODE=paper \
  -p 127.0.0.1:4002:4004 \
  your-ibg-controller-image
```

## Env-var mapping (IBC → ibg-controller)

All rows are what `./ibc_config_to_env.py` produces automatically.
Keys not listed here fall into one of three buckets: handled
implicitly (no env var needed), unsupported (no controller
equivalent), or unknown (the tool emits a warning so you can
review). The tool's `--help` output lists every key it knows about.

### Credentials

| IBC key | controller env | Notes |
|---|---|---|
| `IbLoginId` | `TWS_USERID` | Straight rename. With `--trading-mode paper`, becomes `TWS_USERID_PAPER`. |
| `IbPassword` | `TWS_PASSWORD` | Same. Prefer `TWS_PASSWORD_FILE` (Docker secrets) over inline. |
| `TradingMode` | `TRADING_MODE` | `live` / `paper` / `both` (ibg-controller extension — runs both modes in one container). |

### 2FA

| IBC key | controller env | Notes |
|---|---|---|
| `TwoFactorDevice` / `SecondFactorDevice` | `TWOFA_DEVICE` | v0.7.0+: honored on multi-method accounts — the controller checks Gateway's 2FA prompt / device selector against it and fails loudly on a mismatch instead of typing the code into the wrong method. Defaults to `Mobile Authenticator app` when `TWOFACTOR_CODE` is set; single-method accounts can ignore it. To select Passkey, also set `PASSKEY_AUTHENTICATE=yes` and leave `TWOFACTOR_CODE` unset. See [2FA](../README.md#2fa). |
| `SecondFactorAuthenticationExitInterval` | `TWOFA_EXIT_INTERVAL` | Same value (seconds). |
| `ExitAfterSecondFactorAuthenticationTimeout` | `TWOFA_TIMEOUT_ACTION` | `yes` → `exit`, `no` → `none`. ibg-controller also supports `restart` (in-place relogin). |
| `ReloginAfterSecondFactorAuthenticationTimeout` | `RELOGIN_AFTER_TWOFA_TIMEOUT` | Same yes/no. |

### Post-login / session

| IBC key | controller env | Notes |
|---|---|---|
| `ExistingSessionDetectedAction` | `EXISTING_SESSION_DETECTED_ACTION` | `primary` / `primaryoverride` / `secondary` / `manual`. |
| `ReadOnlyApi` | `READ_ONLY_API` | yes/no. |
| `BypassOrderPrecautions` | `BYPASS_ORDER_PRECAUTIONS` | yes/no: Configure → Settings → API → Precautions → Bypass Order Precautions for API Orders. Separate from `BypassWarning`, which is about dialog buttons. |
| `AutoRestartTime` | `AUTO_RESTART_TIME` | `HH:MM AM/PM`. |
| `IbAutoClosedown` | — | Set `AUTO_LOGOFF_TIME=HH:MM` directly; the controller drives the Gateway field with that value. |
| `AllowBlindTrading` | `ALLOW_BLIND_TRADING` | yes/no. |
| `BypassWarning` | `BYPASS_WARNING` | **Different shape**. IBC's yes/no maps to a comma-separated allowlist of exact button labels. Review what dialogs your Gateway actually shows and list them: `BYPASS_WARNING="Yes,Continue,Acknowledge"`. |
| `SaveTwsSettingsAt` | `SAVE_TWS_SETTINGS` | Same. |
| `TimeZone` | `TIME_ZONE` | Same. |
| `AcceptIncomingConnectionAction` | `TWS_ACCEPT_INCOMING` | `accept` / `reject` / `manual` (default). Same dialog and buttons as IBC; adding your clients to Trusted IPs is safer than `accept`. |
| `TwsSettingsPath` | `TWS_SETTINGS_PATH` | Same. |

### Command server

| IBC key | controller env | Notes |
|---|---|---|
| `CommandServerPort` | `CONTROLLER_COMMAND_SERVER_PORT` | Same. In dual-mode, paper auto-offsets to `port+1`. |
| `IbControllerPort` | `CONTROLLER_COMMAND_SERVER_PORT` | Legacy IBC alias — same target. |
| `BindAddress` | `CONTROLLER_COMMAND_SERVER_HOST` | Same. Defaults to `0.0.0.0` so Docker port forwarding works. Set `CONTROLLER_COMMAND_SERVER_AUTH_TOKEN`: `-p 127.0.0.1:7462:7462` keeps the host's network out, but not other containers on the same Docker network. |
| `ControlFrom` | — | IBC uses an IP allowlist. ibg-controller uses an auth token instead: set `CONTROLLER_COMMAND_SERVER_AUTH_TOKEN=<random-secret>` and clients send `AUTH <token>\n` before each command. See [README.md §Security](../README.md#security). |

### Unsupported IBC keys

Grouped by decision reason. The `ibc_config_to_env.py` tool warns on
stderr whenever it sees any of these in your `config.ini`. If you
**rely** on a row tagged *not supported*, the controller has no
equivalent and adding one isn't on the roadmap. Rows tagged
*workaround* have an alternate path.

#### FIX CTCI mode — not supported

| IBC key | Why no controller equivalent |
|---|---|
| `FIX` | FIX CTCI (order routing over FIX protocol) isn't a code path the controller's auth/2FA/restart logic covers. Running the controller against a Gateway process in FIX mode hasn't been validated and isn't a goal for v0.x. If you need FIX, IBC's final releases still cover it. |
| `FIXLoginId` | Same as `FIX`. |
| `FIXPassword` | Same as `FIX`. |

#### Headless Docker makes them no-ops — silently ignored

| IBC key | Why |
|---|---|
| `MinimizeMainWindow` | The Gateway main window is never shown to a user in headless Docker; there's nothing to minimize. |
| `MaximizeMainWindow` | Same reason. |
| `StoreSettingsOnServer` | The controller doesn't override Gateway's own default here; whatever your IBKR account-level settings dictate is what you get. Explicitly setting this via IBC in a Docker deployment had no observable effect and won't here. |

#### Config-shape mismatch — workaround available

| IBC key | Workaround |
|---|---|
| `CustomConfig` | The controller reads env vars directly, not a rendered `config.ini`. If you had an IBC-side `CustomConfig` that pulled from a templated file, move those same knobs into env vars in your `.env` / Docker compose / secrets manager. `ibc_config_to_env.py` handles the rename from IBC keys; the outer templating layer stays yours. |
| `SuppressInfoMessages` | Controller logging is governed by `CONTROLLER_DEBUG=1` only — there's one verbosity knob, not per-message filters. If you want a specific message silenced, open an issue with the exact line and why. |
| `LogComponents` | Same reason as `SuppressInfoMessages`. |
| `BypassWarning` | **Different shape**: IBC's `yes`/`no` becomes the controller's comma-separated allowlist of exact button labels. `BYPASS_WARNING="Yes,Continue,Acknowledge"`. Review the button text your Gateway actually shows and list each verbatim. The built-in allowlist already covers the common ones (`I Agree`, `Accept`, `Close`, `Continue`). IBC's generic "dismiss any warning" semantics is intentionally narrower here — an explicit allowlist avoids auto-clicking a button the operator didn't expect. |
| `AcceptNonBrokerageAccountWarning` | Same as `BypassWarning`: add the exact button text (e.g. `I Accept`) to `BYPASS_WARNING`. |
| `IbAutoClosedown` | Set `AUTO_LOGOFF_TIME=HH:MM` directly — the controller drives Gateway's Auto Log Off Time field with that value. |
| `ClosedownAt` | Use `AUTO_LOGOFF_TIME` (for Gateway-driven logoff) or `AUTO_RESTART_TIME` (for an in-JVM restart cycle) — IBC's process-level `ClosedownAt` timer has no controller equivalent; use Gateway's own schedulers via these env vars. |
| `ControlFrom` | Use an auth token instead of an IP allowlist: set `CONTROLLER_COMMAND_SERVER_AUTH_TOKEN=<random-secret>` and have clients send `AUTH <token>\n` before each command. See [`README.md` §Security](../README.md#security). This is strictly more portable than IP allowlisting in Docker/Kubernetes environments where source IPs change. |
| `SendTWSLogsToConsole` | No equivalent — Gateway's own logs go to `launcher.log` inside the container, and `docker logs` captures controller stdout/stderr. If you need Gateway's own launcher log outside the container, `docker cp` it or mount `/var/log` as a volume. |
| `IbDir` | You don't normally need to set this in Docker; the image puts Gateway at a fixed path. If you're installing on a host machine and Gateway lives somewhere non-standard, use `TWS_PATH`. |

#### Already handled implicitly — no-op from you

These IBC keys describe behaviors the controller already does by
default. You don't need to set anything.

| IBC key | What the controller does by default |
|---|---|
| `LogToConsole` | Controller always logs to stdout/stderr. |

(`TwoFactorDevice` / `SecondFactorDevice` used to be listed here; as
of v0.7.0 they map to `TWOFA_DEVICE` — see the 2FA table above.)

If you find an IBC key not covered here, run it through
`ibc_config_to_env.py` — the tool's warnings surface anything it
doesn't know about so you can decide what to do.

## The one-shot tool

`./ibc_config_to_env.py` (shipped in the release tarball at the root,
next to `install.sh`) parses an IBC `config.ini` and emits env
mappings in your choice of format:

```bash
# Docker --env-file format (default)
./ibc_config_to_env.py config.ini > .env

# Flags to paste into `docker run`
./ibc_config_to_env.py --format docker config.ini

# YAML block for docker-compose.yml
./ibc_config_to_env.py --format compose config.ini

# Dual-mode paper credentials (renames IbLoginId → TWS_USERID_PAPER)
./ibc_config_to_env.py --trading-mode paper config.ini
```

Warnings go to stderr — always read them before trusting the output.
The tool is intentionally conservative: when IBC's semantics don't
cleanly map to one controller env var, it warns rather than guessing.

## Cutover recipe

### 1. Build the ibg-controller image

```bash
git clone https://github.com/code-hustler-ft3d/ibg-controller
cd ibg-controller
make                         # builds agent jar + stages controller
docker build -t ibg-controller:local .
```

The shipped `Dockerfile` builds the whole image from Ubuntu and IBKR's
Gateway installer. Its defaults are the pins the release images use
(Ubuntu by digest, the installer by SHA-256), so a bare `docker build .`
reproduces what we publish. The installers are read from this
repository's
[`build-inputs` release](https://github.com/code-hustler-ft3d/ibg-controller/releases/tag/build-inputs),
which keeps them byte for byte as IBKR served them: IBKR's own URL
serves only the current build of each channel.

To build with a different Gateway, pass its version and both checksums.
For example a newer line from IBKR's `latest` channel, e.g. for the
in-app browser the passkey flow uses:

```bash
docker build -t ibg-controller:edge \
  --build-arg IB_GATEWAY_VERSION=10.53.1a \
  --build-arg IB_GATEWAY_SHA256_X64=eba6b0f8fe9164586343b7637065a95a7480a4be72792e608ea0252cf594229b \
  --build-arg IB_GATEWAY_SHA256_ARM=10e3cb68d8597ae761b171d6f8c97bfeb9e4a1fc31130fa55ba5dcb0ae646e2d .
```

The build fails if a downloaded file doesn't match its checksum. For a
version that isn't in the `build-inputs` release, also pass
`IB_GATEWAY_INSTALLER_URL`: a directory URL holding
`ibgateway-<version>-standalone-linux-x64.sh` and `...-linux-arm.sh`.
Up to v0.18.x the build took a base image instead
(`--build-arg UPSTREAM_IMAGE=...`); that argument is gone.

CI covers that line as a build-and-boot check. The login, 2FA and
dialog handlers are verified against the pinned stable line (see the
README's Requirements) only, so treat a `latest`-based image as unverified for those paths.

### 2. Convert your IBC config

```bash
./scripts/ibc_config_to_env.py /path/to/IBC/config.ini > .env.new
```

Review `.env.new` and the stderr warnings. The most common manual
fix is `BYPASS_WARNING`: IBC's `yes` becomes the controller's exact
comma-separated allowlist, and the right list depends on which
dialogs your Gateway actually surfaces. If in doubt, start with
`BYPASS_WARNING=""` (the built-in allowlist covers the common ones)
and add labels if you see a specific dialog blocking the flow in
your logs.

### 3. Stand up a paper-mode container alongside your existing IBC one

Do NOT cut the live side over directly. Run paper-mode for at least
72 hours to catch login flow issues, then swap live.

```bash
docker run -d --name ibkr-new \
  --env-file .env.new \
  -e TRADING_MODE=paper \
  -e TWS_SERVER_PAPER=<your-regional-server> \
  -p 127.0.0.1:4002:4004 \
  -p 127.0.0.1:8080:8080 \
  ibg-controller:local
```

Watch the logs (`docker logs -f ibkr-new`) through a full login cycle
including any 2FA prompt. Confirm:

- `CONTROLLER: READY` appears
- `curl http://127.0.0.1:8080/health` returns `{"status":"healthy",...}`
- Your trading client on port 4002 connects cleanly

### 4. Observe for 72 hours

Look for any of the `ALERT_*` tokens in the logs:

```bash
docker logs ibkr-new 2>&1 | grep -E 'ALERT_(CCP_PERSISTENT|JVM_RESTART_EXHAUSTED|2FA_FAILED|PASSWORD_EXPIRED)'
```

See [docs/OBSERVABILITY.md](OBSERVABILITY.md) for what each one
means and [docs/DISCONNECT_RECOVERY.md](DISCONNECT_RECOVERY.md) for
operator playbooks.

### 5. Cut live over

Once paper is clean, repeat the process for live:

```bash
docker stop ibkr-ibc            # the old IBC container
docker run -d --name ibkr-live \
  --env-file .env.new \
  -e TRADING_MODE=live \
  -e TWS_SERVER=<your-regional-server> \
  -p 127.0.0.1:4001:4003 \
  -p 127.0.0.1:8081:8080 \
  ibg-controller:local
```

Or, if you want both modes in one container, use
`TRADING_MODE=both` — ibg-controller runs two isolated Gateway JVMs
with per-mode state directories, and the command + health servers
auto-offset by one on the paper side.

## Rollback path

The old IBC container still exists (`docker ps -a`) unless you
deleted it. Stop the new one, start the old one:

```bash
docker stop ibkr-live
docker start ibkr-ibc
```

No shared state between them — each container has its own
`/home/ibgateway/Jts` settings directory. Rolling back is
zero-destructive.

If you've already deleted the IBC container and need to rebuild it:
IBC's own image is still available on Docker Hub and works with the
same `config.ini` you were using before.

## Behavior differences worth knowing

1. **Per-mode credentials in dual-mode**. IBC runs one process per
   mode; ibg-controller can run both modes in one container. In that
   mode you set `TWS_USERID` + `TWS_PASSWORD` for live and
   `TWS_USERID_PAPER` + `TWS_PASSWORD_PAPER` for paper. The migration
   tool's `--trading-mode paper` flag renames the IBC keys accordingly
   if you're going that route.

2. **Command server auth model**. IBC gates the command server by
   source-IP allowlist (`ControlFrom`). ibg-controller gates it by
   token (`CONTROLLER_COMMAND_SERVER_AUTH_TOKEN`). Token is
   verified with `hmac.compare_digest` to resist timing attacks. If
   the token is unset the server runs in IBC-compat no-auth mode and
   logs a loud warning.

3. **CCP lockout recovery**. IBC keeps hitting Gateway's login on a
   fixed retry cadence. ibg-controller runs an exponential backoff
   (60s → 120s → 240s → 480s → 600s cap) and does the relogin
   *in-JVM* (matches IBC's own `LoginManager.initiateLogin` semantics
   but without the JVM-restart churn that re-arms IBKR's rate
   limiter). If concurrent-session lockout persists it escalates to
   a silent cool-down with the JVM killed — see
   [docs/DISCONNECT_RECOVERY.md](DISCONNECT_RECOVERY.md).

4. **Observability surface**. ibg-controller adds a first-class
   `/health` HTTP endpoint (default port 8080) and stable
   `ALERT_*` grep tokens in the logs. IBC has neither — if you've
   been tailing IBC logs for known strings, the
   [OBSERVABILITY.md](OBSERVABILITY.md) contract gives you proper
   versioned signals to alert on instead.

5. **`BYPASS_WARNING` shape**. As noted above, IBC's `yes` becomes a
   list of exact button labels. This is strictly *safer* than IBC's
   approach — clicking "OK" on Gateway's "Connecting to server..."
   progress modal cancels the in-progress login, so a blanket
   allow-all could silently break your cold start. The
   [ARCHITECTURE.md](ARCHITECTURE.md) file has the investigation
   behind that deny-list.

6. **Password expiry**. IBC's `PasswordExpiryWarningDialogHandler`
   just dismisses the warning. ibg-controller (v0.5.0+) dismisses it
   *and* emits `ALERT_PASSWORD_EXPIRED` with `status=warning`
   (`days_remaining=N` when the dialog reports it) or `status=expired`
   when login is already blocked, so your monitoring can rotate the
   password *before* the account locks out and escalate differently
   once it has.

7. **ib_async's `Watchdog`**. `ib_async.Watchdog`, like ib_insync's
   before it, starts and restarts Gateway through its `IBC` class,
   which runs IBC's start scripts, so it needs an IBC installation.
   With ibg-controller the container does that part: it logs in,
   relaunches Gateway when it dies and recovers a lost session. Connect
   with a plain `IB()` and reconnect when the API port comes back;
   `/health` and the `ALERT_*` log lines say what the container is
   doing in between.

## Questions / gotchas

**Do I need to change my trading-client (gnzsnz-style socat port)
configuration?** No. The controller doesn't touch the socat
forwarder or the ports your trading code connects to. The swap is
transparent to the client side.

**What about the `run.sh`?** The shipped `Dockerfile` swaps in an
ibg-controller-aware `run.sh` that dispatches to the controller
instead of IBC's jar, unless `USE_IBG_CONTROLLER=no` (before v0.18.0:
only when `USE_IBG_CONTROLLER=yes`). If you're building
a custom image, pick up `docker/run.sh` from the release tarball.

**Where's the `.env`? Can I commit it?** Keep credentials out of git.
Use Docker secrets (`TWS_PASSWORD_FILE=/run/secrets/tws_password`),
or an untracked `.env.local` sourced only at `docker run` time. The
migration tool emits raw values because that's what IBC's
`config.ini` has; it's on you to replace them with secret references
before the file leaves your machine.

**I hit a dialog the controller doesn't handle.** File an issue with
the window dump (set `CONTROLLER_DEBUG=1` to get one in the logs).
Each new dialog handler is ~20 lines once the shape is known. PRs
welcome.
