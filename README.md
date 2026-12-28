# Barker Push Relay

A self-hosted bridge for [Barker](https://github.com/temmiland/barker). It receives
JMAP `PushVerification` and `StateChange` requests and forwards them through Apple
Push Notification service (APNs).

Barker fetches subjects, senders and message content directly from the JMAP server.
APNs receives generic alert text and, as applicable, the JMAP verification code
or account identifiers. The relay stores APNs device tokens and callback identifiers
in SQLite. Each callback URL authorizes delivery for one registration. Keep it
private and exclude callback paths from reverse-proxy access logs.

## Docker Compose

1. Copy `.env.example` to `.env` and set `REGISTRATION_TOKEN`, `RELAY_BASE_URL` and
   the Apple Developer team, key ID and app bundle identifier.
2. Place the Apple APNs key at `./apns-key.p8`. The container runs with UID and GID
   10001. Give that UID or GID read access to the key on Linux. For example, grant
   UID 10001 read access with `setfacl -m u:10001:r apns-key.p8`. Keep access
   restricted to your operator account and the relay.
3. Run `docker compose up -d --build` and check `http://127.0.0.1:8080/health`.
4. Route the hostname from `RELAY_BASE_URL` to the relay through an HTTPS reverse
   proxy. The Docker host port binds to loopback by default. On an existing Traefik
   setup with an external Docker network named `proxy`, use the supplied override.

```bash
docker compose -f docker-compose.yml -f compose.traefik.yml up -d --build
```

Set `PUSH_RELAY_HOST` to the public hostname. Set `TRAEFIK_CERT_RESOLVER` if your
resolver has a name other than `letsencrypt`. The JMAP server must be able to reach
the public HTTPS URL.

Open **Settings -> Accounts -> Push relay** in Barker and enter the base URL and
registration token. On iPhone and iPad, the account page is **Manage Accounts**.
Use an APNs key and topic for your signed Barker build.

### Existing installations

Compose now keeps SQLite in the `data` named volume. To move an older deployment
with a bind-mounted `push.db`, stop the old relay, back up the database and copy it
into the volume before the first start. This writes it as the relay's own user, who
has to be able to change it:

```bash
docker compose build
docker compose run --rm --no-deps -T push-relay sh -c 'cat > /data/push.db' < push.db
docker compose up -d
```

Reuse the same public base URL and APNs key to preserve installed subscriptions. Keep reverse-proxy logging disabled for
`/wp/` paths, including any logs written by Traefik.

## Run locally

Requires Python 3.12. Copy and fill in `.env.example`, then run from the project root.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
set -a
source .env
set +a
PYTHONPATH=src python -m relay
```

The relay listens on `127.0.0.1:8080` by default. When running directly, use
`HOST`, `PORT` or `DB_PATH` to override the listener and SQLite file. The default
database is `push.db` in the working directory. The APNs key path is relative to
the working directory unless you supply an absolute one.

## HTTP endpoints

| Method and path | Authorization | Behavior |
| --- | --- | --- |
| `POST /subscribe` | Bearer token | Registers an APNs device and returns `subscriptionId` and a JMAP callback URL |
| `POST /status` | Bearer token | Takes `subscriptionId` and `deviceToken` and returns `registered`: whether that registration exists for that device |
| `POST /unsubscribe/{id}` | Bearer token | Removes the registration |
| `POST /wp/{id}` | Private callback URL | Handles a JMAP push. Returns 503 when delivery can be retried and 410 when the registration no longer exists |
| `GET /health` | Optional bearer token | Returns liveness. An authorized request also receives registration counts |

The relay expects JSON. It supports plaintext JMAP push notifications and validates
the object before forwarding it. Unknown or removed registrations receive HTTP 410
without an APNs request, so the JMAP server can drop the subscription. Barker checks
its registration with `/status` when it becomes active and registers again if the relay
lost it.

A registration is removed when APNs reports its device token as invalid or expired. Once a day the
relay also removes registrations without any push or `/status` check for 180 days, or
for 30 days if no push was ever delivered. A wrong `APNS_TOPIC` keeps registrations and
answers 503. The relay log then names the setting.

## Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

Tests use SQLite in a temporary directory, local HTTP and a simulated APNs transport.

## License and Security

Copyright (c) 2026 temmiland. Licensed under [AGPL-3.0](LICENSE).
See [SECURITY.md](SECURITY.md) for private reporting.
