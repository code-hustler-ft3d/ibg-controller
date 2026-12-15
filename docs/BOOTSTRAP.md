# Bootstrap: finding your `TWS_SERVER`

IB accounts are bound to regional IBKR data centers. IB Gateway needs to
connect to the correct one to authenticate. The controller asks you to
provide the hostname via `TWS_SERVER` (or `TWS_SERVER_PAPER`) because
Gateway itself has no built-in way to auto-discover it from a cold start —
Gateway's first-run flow relies on the user picking a region in a GUI
dropdown, which isn't viable for headless Docker.

## The hostnames

| Region | Live / Paper hostname |
|---|---|
| North America (New York)   | `ndc1.ibllc.com` |
| North America (Chicago)    | `cdc1.ibllc.com` |
| Europe (Zurich)            | `zdc1.ibllc.com` |
| Asia (Hong Kong)           | `hdc1.ibllc.com` |
| Asia (Singapore)           | `sdc1.ibllc.com` |
| Asia (China Mainland)      | `mcgw1.ibllc.com.cn` |

Please refer to
[the official guide](https://www.interactivebrokers.com/docs/excel/activex/best-practice-configure-tws-ib-gateway-for-active-x/connected-ib-server-location-in-tws)
for more details.

Your server hostname **does not depend on where you live** — it depends on
where IBKR provisioned your account. Users in New York can have accounts
on `cdc1`; users in Zurich can have accounts on `ndc1`. You also may have
live and paper on different servers (e.g. live on
`ndc1` and paper on `cdc1`).

## Three ways to find out

### 1. Run Gateway interactively via VNC and check its settings

Use a private env file with your Gateway credentials and
`VNC_SERVER_PASSWORD`. Choose a fresh volume for this account. If you
already persist the whole `Jts` directory, follow the
[upgrade guide](UPGRADING.md#gateway-settings-volumes) first.
These examples use an image that provides a writable
`/home/ibgateway/settings` directory. On older images, ensure the
mounted directory is writable by UID 1000 before starting Gateway.

```bash
docker run --rm -d --name gateway-bootstrap \
    --env-file /path/to/bootstrap.env \
    -e USE_IBG_CONTROLLER=no -e TRADING_MODE=live \
    -e TWS_SETTINGS_PATH=/home/ibgateway/settings \
    -p 127.0.0.1:5900:5900 \
    -v gateway-settings:/home/ibgateway/settings \
    ghcr.io/code-hustler-ft3d/ibg-controller:latest
```

Connect to `localhost:5900` with a VNC client and complete login,
including 2FA. Check the server and stop the container before starting
another session.

```bash
docker exec gateway-bootstrap grep '^Peer=' /home/ibgateway/settings/jts.ini
# Peer=cdc1.ibllc.com:4001
docker stop -t 90 gateway-bootstrap
```

The host before `:4001` is your `TWS_SERVER` if you need to bootstrap a
new settings directory. To reuse this one, keep the same volume and
settings path as shown [below](#persisting-the-right-state).

### 2. Check your IB Account Management portal

Log in to https://www.interactivebrokers.com, go to Account Management →
Settings → User Settings → Connection Information. The server hostname
is listed there (IBKR sometimes calls it "primary connection server").

### 3. Email IB support

Open a ticket: "what is the TWS data center hostname for my account?"
They will tell you. Same-day response usually.

## What happens if you guess wrong

- **If you set `TWS_SERVER` to a server that isn't yours**: Gateway
  connects, IBKR's auth server rejects the login with "this user is not
  known here" or similar. The controller logs the error and exits.
- **If you leave `TWS_SERVER` unset**: Gateway uses its built-in default
  (`ndc1.ibllc.com`). This works for many US accounts. If your account
  is elsewhere, Gateway fails the TLS handshake on the misc URLs port
  (`ndc1.ibllc.com:4000`) with `SSLHandshakeException — Remote host
  terminated the handshake`. The controller logs this and times out.
- **If you set `TWS_SERVER` to an unreachable hostname**: TCP connect
  fails, Gateway retries, eventually times out.

Check `launcher.log` in the Gateway settings directory. In the example
above the path is `/home/ibgateway/settings/launcher.log`.

## If your first cold-start gets locked out by IBKR's rate limiter

We've observed IBKR's auth server sometimes refuse fresh password-based
logins for several minutes (or longer) after a burst of failed attempts
from the same account. Two visible patterns:

1. **CCP silent timeout** — Gateway logs a 20-second silent
   `AuthTimeoutMonitor-CCP: Timeout!` in `launcher.log` with no dialog
   on-screen. Gateway 10.45.1c swallows the corresponding IBKR error
   message; on 10.44.1g the same state sometimes surfaces a dialog
   instead.
2. **Stuck-connecting retry loop** — Gateway's login dialog stays up
   showing `Attempt N: connecting to server (trying for another XX
   seconds)`. The auth protocol never starts, so no `Timeout!` line is
   logged — the only signal is the dialog text.

**As of v0.4.0 the controller handles both modes automatically** by
applying an exponential backoff (60s → 120s → 240s → 480s → 600s cap)
between retries *and* recovering via in-JVM relogin on the existing
Gateway process — the same pattern IBC uses. Previous versions
(v0.2.2–v0.3.2) killed and relaunched the JVM on each retry, which
IBKR's auth server saw as a fresh handshake and kept the lockout
armed; the ramp never cleared. Look for these log lines:

```
CCP LOCKOUT DETECTED ...
CCP backoff: waiting 60s before next auth attempt
```

or

```
Login dialog stuck in 'connecting to server' retry loop ...
CCP backoff: waiting 120s before next auth attempt
```

The right behavior on your end is **let it run** — the controller will
back off increasingly between attempts until IBKR allows the session
through. Total recovery often takes 5–60 minutes.

If after a full hour of the backoff cycle paper or live still hasn't
authenticated, check:

1. You're sending the right username for the trading mode (live mode
   wants your live userid, paper mode wants `TWS_USERID_PAPER` — the
   controller handles this swap automatically, but double-check your
   env)
2. Your `TWS_SERVER` / `TWS_SERVER_PAPER` matches what your account
   actually uses (see "The hostnames" above)

If a clean retry from a known-good config still fails, the issue is
almost certainly account-side (wrong server, wrong userid, account
locked), not the controller. Gateway's `launcher.log` will confirm
the CCP-Timeout case — you'll see the `Authenticating` → `Timeout!`
pattern with nothing in between. The stuck-connecting case won't show
in `launcher.log`; check the controller's own logs for the "stuck in
'connecting to server'" warning instead.

## Persisting the right state

Gateway saves its `SupportsSSL` cache in `jts.ini`. Persist the settings
directory separately. A volume over `/home/ibgateway/Jts` also persists
the Gateway installation and can hide a new version on upgrade.

This Compose example reuses the volume from the VNC example. For a new
installation, create it first with `docker volume create gateway-settings`.
Use a separate volume for each independent deployment.

```yaml
services:
  ib-gateway:
    image: ghcr.io/code-hustler-ft3d/ibg-controller:latest
    env_file: /path/to/controller.env
    environment:
      TRADING_MODE: live
      TWS_SETTINGS_PATH: /home/ibgateway/settings
    volumes:
      - gateway-settings:/home/ibgateway/settings

volumes:
  gateway-settings:
    external: true
```

For `TRADING_MODE: both`, use a dedicated volume at the same mount point
and set `TWS_SETTINGS_PATH: /home/ibgateway/settings/Jts`. The entrypoint
appends `_live` and `_paper`, keeping both directories inside the volume.
A single-mode `jts.ini` at the volume root won't seed these directories.

Omit `TWS_SERVER` and `TWS_SERVER_PAPER` when reusing saved settings.
An explicit server tells the controller to rewrite the corresponding
`jts.ini` on startup.

## Pre-seeding `SupportsSSL` manually

If you can't run Gateway interactively and don't want to guess, the
controller automatically writes a `SupportsSSL` cache entry in the
`jts.ini` it creates when `TWS_SERVER` is set. The entry uses today's
date. This has been enough to get Gateway past the SSL handshake in our
real-credential testing — no other pre-seeding required.
