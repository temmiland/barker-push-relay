#!/usr/bin/env python3
"""Barker Push-Relay.

Provider-neutral bridge between JMAP PushSubscription (RFC 8620 §7.2, Web Push
Protocol per RFC 8291) and Apple's APNs. Has no knowledge of Stalwart or any other
server specifics: any JMAP server that registers a push subscription with one of the
/wp/{id} URLs this service hands out can use it.

Both push paths - the one-time PushVerification handshake and every real wake push
(new mail) - are delivered as a visible alert push with generic placeholder text, so
subjects and senders stay on the mail server and device. Verification codes and
account identifiers can pass through APNs. The app fetches the real content (or confirms verification) directly
on the device, via a NotificationServiceExtension over JMAP, then suppresses the
visible notification again.

Endpoints:
  POST /subscribe              -> {subscriptionId, url}   (Bearer auth)
  POST /status                 -> {registered}            (Bearer auth)
  POST /unsubscribe/{id}                                  (Bearer auth)
  POST /wp/{id}                -> Web Push delivery point, posted to by JMAP servers
  GET  /health                 -> Liveness, registration counts with bearer auth

Env: REGISTRATION_TOKEN, APNS_KEY_PATH, APNS_KEY_ID, APNS_TEAM_ID, APNS_TOPIC,
     RELAY_BASE_URL, DB_PATH (see .env.example)
"""

import os

from aiohttp import web

from .db import init_db
from .routes import create_app

if __name__ == "__main__":
    init_db()
    web.run_app(
        create_app(), host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 8080)), access_log=None,
    )
