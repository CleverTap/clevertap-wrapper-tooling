# ct-fake-server

A fake CleverTap server for device tests. It lets a test prove **which account** each request
really went to, without the internet and without a dashboard.

It is not tied to one SDK. It only speaks the same wire format as CleverTap's server, so any
CleverTap SDK or wrapper (Flutter, React Native, native Android, native iOS) can be pointed at it.

Needs only Python 3 and `openssl`. Nothing to install.

## Why it exists

A test inside the app can check what the app *asked for*. It cannot check where the request
*went*. Example with two accounts, A and B:

| What the app does | What a wrong SDK build might do | Can the app see it? |
|---|---|---|
| `instanceB.recordEvent("Buy")` | sends "Buy" to account A | No |
| `instanceB.recordEvent("Buy")` | sends "Buy" twice | No |
| `instanceB.recordEvent("Buy")` | never sends it | No |

Every request the SDK sends carries its account in a header (`X-CleverTap-Account-ID`). So this
server writes down every request, and the test asks it afterwards. We call that list the
**witness**.

## Quick start

```bash
python3 ctfake.py start          # makes certificates, starts server + proxy, prints the details
python3 ctfake.py status
python3 ctfake.py stop
python3 ctfake.py selftest       # checks the tool itself; no phone needed
```

If a port is taken, `start` says so and stops: `cannot start: port 8888 is already in use by
another program`. Pick other ports with `--server-port` and `--proxy-port`. Use `--proxy-port 0`
to run without the proxy; that is enough for the iOS simulator.

`start` prints:

```
ctfake is running (process 4711)
  fake server : https://localhost:8443   (Android emulator: https://10.0.2.2:8443)
  proxy       : port 8888                (Android emulator: 10.0.2.2:8888)
  certificate : /tmp/ctfake/certs/ca.pem
  real CleverTap: blocked, attempts listed at /__witness/leaks
```

## Pointing an app at it

The app must do two things: **use the fake address** and **trust the test certificate**.

### Android (emulator or phone)

The Android SDK cannot use an address with a port: `10.0.2.2:8443` becomes `10.0.2.2%3A8443`
and every request fails. So Android goes through the proxy and uses a plain name.

| Step | How |
|---|---|
| Send the device's traffic through the proxy | `adb shell settings put global http_proxy 10.0.2.2:8888` |
| Give the account a fake address | `proxyDomain` and `spikyProxyDomain` = `b.ctfake.test` (any name ending in `.ctfake.test`) |
| Trust the certificate, debug builds only | a `networkSecurityConfig` that lists `certs/ca.pem` as a trust anchor |
| **After the run, always** | `adb shell settings put global http_proxy :0` |

No root is needed on the device or on the computer.

### iOS simulator

iOS builds the address as plain text, so a port works and no proxy is needed.

| Step | How |
|---|---|
| Start without the proxy | `python3 ctfake.py start --proxy-port 0` |
| Give the account a fake address | `proxyDomain` and `spikyProxyDomain` = `localhost:8443` |
| Trust the certificate | `xcrun simctl keychain <device> add-root-cert /tmp/ctfake/certs/ca.pem` |

The leak guard (below) does not cover the iOS simulator, because its traffic does not pass
through the proxy.

## Asking the witness

All addresses are on the fake server's own port.

| Address | What you get |
|---|---|
| `GET /__witness/requests` | every request seen. Add `?account=B` for one account |
| `GET /__witness/leaks` | every attempt to reach real CleverTap |
| `POST /__witness/reply` | plan one reply (see below) |
| `POST /__witness/reset` | forget everything |
| `GET /__witness/health` | `{"ok": true, "requests": 3, "leaks": 0, "planned": 0}` |

One entry of `requests`:

```json
{"account": "B", "host": "b.ctfake.test", "path": "/a1?os=Android", "method": "POST",
 "body": "[{...meta...},{\"evtName\":\"Buy\", ...}]", "headers": {...}, "ts": 1795799004.1}
```

A test then checks plain facts:

| Check | Passes when | Fails when |
|---|---|---|
| requests from B whose body has `"Buy"` | exactly 1 | 0 (lost) or 2 (sent twice) |
| requests from A whose body has `"Buy"` | exactly 0 | 1 (went to the wrong account) |

Count **exactly**, never "at least one". "At least one" cannot see a duplicate.

## Planning a reply

By default the server answers like CleverTap does when it has nothing to say: `{}`, and
`{"vars": {}}` for a variables fetch.

A test can plan one reply for one account:

```bash
curl --cacert /tmp/ctfake/certs/ca.pem https://localhost:8443/__witness/reply \
  -d '{"account": "B", "match": "wzrk_fetch", "body": {"vars": {"price": 99}}}'
```

| Field | Meaning |
|---|---|
| `account` | only this account gets it |
| `match` | only a request whose body contains this text gets it. Leave out to match any request |
| `body` | the JSON to answer with |
| `times` | how many times to use it. Default 1 |

Example: plan `{"vars": {"price": 99}}` for B, then fetch variables on A and on B. B must read
99. A must still read its own default. If A reads 99, a value crossed between accounts.

The same works for an in-app (`"body": {"inapp_notifs": [ ... ]}`).

## The leak guard

A test run must never reach real CleverTap. It can happen by accident: one lost setting, and an
account has no fake address and calls `clevertap-prod.com`.

The proxy catches every connection to real CleverTap (`clevertap-prod.com`, `wzrkt.com`,
`clevertap.com`) and sends it to the fake server instead. Nothing leaves the computer.

| | Without the guard | With the guard |
|---|---|---|
| Where the request goes | production | the fake server |
| What the test sees | nothing wrong | `/__witness/leaks` names the host and the account |
| Normal `requests` list | unchanged | unchanged: a leaked request is **not** counted there |

So a test should end with "leaks is empty". One leak gives two entries: the connection (host
only), then the request (host and account).

Turn the guard off only for a run that is *meant* to use real CleverTap:
`python3 ctfake.py start --allow-real-clevertap`.

## Lessons built into this tool

Each was found by a failing run on a real device.

| Lesson | What happens otherwise |
|---|---|
| An account with a fake address must have **no region** | the region wins and the account calls real CleverTap. Android SDK: `CtApi.getActualDomain` checks the region first. iOS: a config takes a region or an address, not both, and the Flutter plugin keeps the region |
| A variables fetch must be answered with a `vars` object | `fetchVariables()` never completes |
| Android cannot use a port in the address | every request fails with `%3A` in the URL |
| A test in-app needs `"hasPortrait": true, "hasLandscape": true` | the SDK closes it at once on a landscape screen |
| A test push needs `"wzrk_rnv": "true"` | "Notification Viewed" is never sent |
| On Android 13+ grant the notification permission **after** the app is installed | `pm grant` reports success for a missing app, and the push is not drawn |
| Every wait in a test needs a time limit | one missing callback hangs the whole run |

## Files

| File | What it is |
|---|---|
| `ctfake.py` | the command: start, stop, status, selftest |
| `fake_server.py` | the fake server and the witness |
| `proxy.py` | the proxy and the leak guard |
| `make_certs.sh` | makes the test certificate authority and the server certificate |
| `selftest.py` | checks all of the above in a few seconds |

Everything of one run is in one folder (`--dir`, default `/tmp/ctfake`): the certificates, a log
of what the proxy did (`ctfake.log`), and every request and leak (`requests.jsonl`), kept after
the run so a failure can be studied.

## Security notes

- No key or certificate is stored in this repo. `make_certs.sh` makes them on the machine that
  runs the tests.
- The server certificate also names real CleverTap hosts. That is what lets the leak guard read
  a leaked request and name its account. It only works on a device that was deliberately told
  to trust the test certificate authority. Never add `ca.pem` to a release build or to a
  personal phone, and delete the run folder when done.
