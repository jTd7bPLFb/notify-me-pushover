# notify-me-pushover

Webhook receiver for the Android app
[`jinweijie/notify-me`](https://github.com/jinweijie/notify-me) (calls + SMS),
which logs every event and forwards it to Pushover.

Stdlib only, Python 3.9+, no dependencies.

Licence: MIT (see `LICENSE`).

## How it fits

```
notify-me (Android, Panama)  --HTTPS POST-->  Caddy  -->  notifyhook  -->  Pushover
                                                            |
                                                            +--> /var/log/notifyhook/notifyhook.jsonl
```

notify-me is a forwarder only: it can tell you *something happened*, it cannot
send or store messages. Use **SMS Gateway for Android** if you want to reply
from a web GUI or keep message history.

## Files

| file | purpose |
|---|---|
| `notifyhook.py` | the listener (POST `/hook`, GET `/health`) |
| `env.example` | config template; copy to `.env` |
| `notifyhook.service` | systemd unit |
| `Caddyfile.snippet` | reverse proxy block (TLS) |

## Install

```sh
# 1. code + config
install -d /opt/notifyhook /etc/notifyhook /var/log/notifyhook
install -m 644 notifyhook.py /opt/notifyhook/
install -m 600 env.example /etc/notifyhook/.env     # then edit it
useradd -r -s /usr/sbin/nologin notifyhook
chown notifyhook:notifyhook /var/log/notifyhook

# 2. systemd
install -m 644 notifyhook.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now notifyhook

# 3. verify
curl -s http://127.0.0.1:8099/health        # {"ok":true}
```

Then add the `Caddyfile.snippet` routes to the site that serves your FQDN and
`systemctl reload caddy`.

## Configure the phone

In notify-me -> **Webhook**:

- **Endpoint URL**: `https://<your-fqdn>/hook`
- **Webhook Headers**: `{"X-Hook-Token": "<same value as HOOK_TOKEN>"}`
- **Body template**: leave the default
  `{"type":"<TYPE>","sender":"<SENDER>","message":"<MESSAGE>","timestamp":"<TIMESTAMP>"}`

Grant SMS + Phone permissions, enable autostart, and set battery to
unrestricted. The app needs no Google account and no push service; it posts
directly.

## Test

```sh
curl -s -X POST "https://<your-fqdn>/hook" \
  -H "X-Hook-Token: $HOOK_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"type":"SMS","sender":"+50760001234","message":"test","timestamp":"1"}'
tail -1 /var/log/notifyhook/notifyhook.jsonl
```

Set `DRY_RUN=1` in `.env` first if you don't want a real Pushover notification
while wiring things up.

## Notes

- **`<TYPE>` is not documented by the project.** The first real request from the
  phone will show what value it sends. `classify()` matches `call`/`miss`/`ring`
  -> call, `sms`/`message`/`text` -> sms, anything else is kept as-is. The raw
  body is always in the log, so nothing is lost if a tag changes.
- **Auth**: `HOOK_TOKEN` is a shared secret in the header `HOOK_TOKEN_HEADER`
  (default `X-Hook-Token`). Without a token, requests are accepted only from
  127.0.0.1.
- **Response**: the handler returns 200 once the event is logged, even if
  Pushover fails. A Pushover outage must not cause a retry storm on the phone.
  Failures are recorded as `pushover_ok: false` with the reason.
- **Log** is JSON Lines, one object per event, including `raw_body`. It contains
  the SMS text, so treat the log as sensitive (`0600`, root/notifyhook owned).
- **Pushover credentials** are required to notify; without them events are
  logged only.
