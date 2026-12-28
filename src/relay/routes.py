"""HTTP routes: subscribe/status/unsubscribe, web-push delivery point, health check."""

import asyncio
import contextlib
import json
import re
import secrets
import sqlite3

from aiohttp import web

from .apns_client import Delivery, send_alert_push, send_verification_push
from .config import REGISTRATION_TOKEN, RELAY_BASE_URL, log
from .db import (
    delete_subscription, find_subscription, insert_subscription, mark_used,
    prune_unused_subscriptions, subscription_stats,
)

PRUNE_INTERVAL_SECONDS = 24 * 60 * 60


def _authorized(request):
    received = request.headers.get("Authorization", "").encode(errors="surrogateescape")
    return secrets.compare_digest(received, f"Bearer {REGISTRATION_TOKEN}".encode())


def _require_bearer(request):
    if not _authorized(request):
        raise web.HTTPUnauthorized(text="unauthorized")


async def _read_object(request):
    try:
        body = json.loads(await request.read())
        # An escaped lone surrogate parses, but can be written neither to SQLite nor to APNs.
        json.dumps(body, ensure_ascii=False).encode()
    except (ValueError, RecursionError, web.RequestPayloadError):
        raise web.HTTPBadRequest(text="invalid JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return body


def _device_token(body):
    device_token = body.get("deviceToken")
    if not isinstance(device_token, str) or not re.fullmatch(r"(?:[a-fA-F0-9]{2}){1,256}", device_token):
        raise web.HTTPBadRequest(text="invalid deviceToken")
    return device_token.lower()


async def handle_subscribe(request):
    _require_bearer(request)
    body = await _read_object(request)
    device_token = _device_token(body)
    environment = body.get("apnsEnvironment", "production")
    if environment not in ("sandbox", "production"):
        raise web.HTTPBadRequest(text="invalid apnsEnvironment")
    subscription_id = secrets.token_urlsafe(32)
    insert_subscription(subscription_id, device_token, environment)
    return web.json_response({
        "subscriptionId": subscription_id,
        "url": f"{RELAY_BASE_URL}/wp/{subscription_id}",
    })


async def handle_status(request):
    """Whether a registration still exists and points at the given device. Lets the app
    notice that this relay lost or dropped it, which the JMAP subscription doesn't show.
    The identifier travels in the body, so it stays out of access logs."""
    _require_bearer(request)
    body = await _read_object(request)
    device_token = _device_token(body)
    subscription_id = body.get("subscriptionId")
    if not isinstance(subscription_id, str) or not subscription_id:
        raise web.HTTPBadRequest(text="invalid subscriptionId")
    row = find_subscription(subscription_id)
    registered = row is not None and row[0] == device_token
    if registered:
        mark_used(subscription_id)
    return web.json_response({"registered": registered})


async def handle_unsubscribe(request):
    _require_bearer(request)
    delete_subscription(request.match_info["subscription_id"])
    return web.json_response({"ok": True})


def _gone():
    """Tells the JMAP server that nothing listens at this URL any more. A 2xx here hid
    dead registrations for good. 410 is the Web Push answer for an expired subscription
    (RFC 8030 §7.3): servers may drop the PushSubscription, others give up after their
    usual attempts. A 5xx would only have them repeat a push that can't succeed."""
    return web.HTTPGone(text="unknown registration")


async def handle_web_push(request):
    subscription_id = request.match_info["subscription_id"]
    row = find_subscription(subscription_id)

    if row is None:
        log.warning("Push for an unknown registration rejected")
        raise _gone()
    device_token, environment = row
    payload = await _read_object(request)
    kind = payload.get("@type", "StateChange")
    if kind == "PushVerification":
        code = payload.get("verificationCode")
        jmap_id = payload.get("pushSubscriptionId", subscription_id)
        if (not isinstance(code, str) or not code or len(json.dumps(code)) > 1024
                or not isinstance(jmap_id, str) or not jmap_id or len(json.dumps(jmap_id)) > 256):
            raise web.HTTPBadRequest(text="invalid PushVerification")
        extra = {"verificationCode": code, "pushSubscriptionId": jmap_id}
        send = send_verification_push
        args = (extra,)
    elif kind == "StateChange":
        changed = payload.get("changed")
        if not isinstance(changed, dict) or any(not isinstance(value, dict) for value in changed.values()):
            raise web.HTTPBadRequest(text="invalid StateChange")
        send = send_alert_push
        args = (list(changed) or None,)
    else:
        raise web.HTTPBadRequest(text="unsupported JMAP push type")
    # Before the delivery: an APNs outage or a wrong topic must not make a registration
    # look abandoned.
    mark_used(subscription_id)
    try:
        result = await send(subscription_id, device_token, environment, *args)
    except Exception as error:
        log.error("Push delivery failed (%s)", type(error).__name__)
        raise web.HTTPServiceUnavailable(text="push delivery failed") from None
    if result is Delivery.GONE:
        raise _gone()
    if result is Delivery.RETRY:
        raise web.HTTPServiceUnavailable(text="push delivery failed")
    return web.json_response({"ok": True})


async def handle_health(request):
    if not _authorized(request):
        return web.json_response({"ok": True})
    total, devices = subscription_stats()
    return web.json_response({"ok": True, "subscriptions": total, "devices": devices})


async def _prune_daily(app):
    async def run():
        while True:
            try:
                prune_unused_subscriptions()
            except sqlite3.Error as error:
                log.error("Pruning failed (%s)", type(error).__name__)
            await asyncio.sleep(PRUNE_INTERVAL_SECONDS)

    task = asyncio.create_task(run())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def create_app():
    app = web.Application(client_max_size=16 * 1024)
    app.cleanup_ctx.append(_prune_daily)
    app.add_routes([
        web.get("/health", handle_health),
        web.post("/subscribe", handle_subscribe),
        web.post("/status", handle_status),
        web.post("/unsubscribe/{subscription_id}", handle_unsubscribe),
        web.post("/wp/{subscription_id}", handle_web_push),
    ])
    return app
