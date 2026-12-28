# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2026-12-29

### Security

- Validate registration and JMAP push requests before delivery.
- Keep callback identifiers out of application access logs and limit public health responses to liveness.
- Exclude local credentials and SQLite from the Docker build context and run the container with an unprivileged user.

- Remove `pip` from the container image after installing the dependencies.

### Added

- `POST /status` tells the app whether a registration still exists for its device, so it
  can register again after the relay lost its database.

### Fixed

- Remove a registration when APNs reports its device token as expired (`ExpiredToken`) and
  answer 410. The JMAP server used to get a 503 and kept repeating a push that can't arrive.
- Deliver pushes when SQLite can't be written, for example with a full disk. The delivery
  used to fail, or was answered with 503 after it had succeeded, which repeated the
  notification.
- Upgrade the database in a single transaction. If the first start after an update was
  interrupted, the next one could delete registrations that were still in use.
- Answer malformed requests (deeply nested JSON, broken compression, unpaired surrogates)
  with 400 instead of 500 or 503.
- Rotate the container log. Requests to unknown callback URLs could fill the disk.
- Keep registrations when APNs rejects the topic. A wrong `APNS_TOPIC` used to delete
  every registration that received a push.
- Remove registrations of all devices once nobody has used them for 180 days, or for 30
  days without any delivery. Entries that had delivered a push used to stay forever, and
  the others were only cleaned up when the same device registered again.
- Answer pushes for unknown or expired registrations with HTTP 410 instead of 200, so the
  JMAP server notices that nobody receives them.
- Return HTTP 503 when APNs delivery can be retried.
- Start a fresh Docker Compose deployment with a writable SQLite volume.
- Use a single database statement to prune old, unused registrations.

### Changed

- Renamed the project from "midway-push-relay" to "barker-push-relay" (container/router
  names, `APNS_TOPIC`, `RELAY_BASE_URL`, push alert title)
- `PushVerification` handshake switched from a silent `content-available` push to a
  visible alert push - APNs doesn't guarantee delivery of silent pushes (in particular
  never to a user-terminated app), which left the handshake stuck indefinitely in some
  cases; alert pushes get the same reliable delivery as real mail
- Subscription pruning now only removes registrations that were never confirmed
  delivered AND are older than the grace period, instead of pruning by age alone (the
  first version deleted the only working endpoints)
- Split the single `relay.py` script into a package (`src/relay/`: `config`, `db`,
  `apns_client`, `routes`, `__main__`) for maintainability; Docker image now runs
  `python -m relay`
- `docker-compose.yml` no longer hardcodes the domain or service name - both now come
  from `PUSH_RELAY_HOST`/`PUSH_RELAY_NAME` in `.env`, so a rename/redeploy only touches
  `.env`

## Notes

Deployed via Docker Compose behind Traefik; see the README for the redeploy procedure
that preserves `push.db` and `apns-key.p8` across renames/moves.

[Unreleased]: https://github.com/temmiland/barker-push-relay/compare/0.1.0...HEAD
[0.1.0]: https://github.com/temmiland/barker-push-relay/releases/tag/0.1.0
