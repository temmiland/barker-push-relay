"""APNs delivery, including environment self-healing and dead-token cleanup.

APNs rejects a push sent to the wrong server with 400 BadDeviceToken: sandbox and
production device tokens aren't interchangeable. That's exactly what happened between
2026-08-07 and 2026-08-28 - 1497 pushes dropped in a row, unnoticed, because only
"send ok" was logged without ever looking at the response. So now: the response is
inspected, a token/environment error triggers one retry against the other
environment with the result remembered, and permanently dead registrations get deleted.

Only a verdict about the token itself counts as dead. DeviceTokenNotForTopic says that
APNS_TOPIC doesn't match the app the token belongs to - usually a configuration mistake
on this side, which would otherwise wipe every registration with the next few mails.
"""

import asyncio
import json
from enum import Enum

from aioapns import APNs, NotificationRequest, PushType

from .config import APNS_KEY, APNS_KEY_ID, APNS_TEAM_ID, APNS_TOPIC, log
from .db import delete_subscription, mark_success, update_environment

WRONG_TOPIC = "DeviceTokenNotForTopic"
WRONG_ENVIRONMENT = {"BadDeviceToken", WRONG_TOPIC}
TOKEN_GONE = {"Unregistered", "ExpiredToken", "BadDeviceToken"}

_apns_clients = {}


class Delivery(Enum):
    DELIVERED = "delivered"
    GONE = "gone"
    RETRY = "retry"


def apns_client(environment):
    use_sandbox = environment == "sandbox"
    if use_sandbox not in _apns_clients:
        _apns_clients[use_sandbox] = APNs(
            key=APNS_KEY, key_id=APNS_KEY_ID, team_id=APNS_TEAM_ID,
            topic=APNS_TOPIC, use_sandbox=use_sandbox,
        )
    return _apns_clients[use_sandbox]


def _other(environment):
    return "production" if environment == "sandbox" else "sandbox"


async def _send(device_token, environment, payload, push_type, priority):
    """A single delivery attempt. Returns the aioapns result (only raises on network errors)."""
    request = NotificationRequest(
        device_token=device_token,
        message=payload,
        push_type=push_type,
        priority=priority,
        apns_topic=APNS_TOPIC,
    )
    return await asyncio.wait_for(apns_client(environment).send_notification(request), timeout=15)


async def deliver(subscription_id, device_token, environment, payload, push_type, priority):
    """Delivers with self-healing: if the stored APNs environment no longer matches
    (a differently signed build got installed), the other one is tried and adopted
    permanently on success. If the token is invalid everywhere, the registration is
    dropped and the JMAP server gets a 410 for that URL (see `routes.handle_web_push`).
    A topic mismatch in either environment keeps the registration: with a wrong
    APNS_TOPIC, the environment the token belongs to answers DeviceTokenNotForTopic and
    the other one BadDeviceToken, so the second answer alone proves nothing."""
    result = await _send(device_token, environment, payload, push_type, priority)
    if result.is_successful:
        mark_success(subscription_id)
        return Delivery.DELIVERED

    reasons = {result.description}
    if result.description in WRONG_ENVIRONMENT:
        fallback = _other(environment)
        log.info("APNs rejected the token in %s; retrying in %s", environment, fallback)
        result = await _send(device_token, fallback, payload, push_type, priority)
        if result.is_successful:
            update_environment(subscription_id, fallback)
            mark_success(subscription_id)
            return Delivery.DELIVERED
        reasons.add(result.description)

    if WRONG_TOPIC in reasons:
        log.error("APNs rejected the topic for a device token; check that APNS_TOPIC is the app's bundle identifier")
        return Delivery.RETRY

    if result.description in TOKEN_GONE:
        delete_subscription(subscription_id)
        log.info("APNs rejected a device token permanently; registration removed")
        return Delivery.GONE

    log.warning("APNs returned status %s; delivery can be retried", result.status)
    return Delivery.RETRY


async def send_verification_push(subscription_id, device_token, environment, extra=None):
    """PushVerification code (RFC 8620 §7.2.2) as a visible alert push, just like
    `send_alert_push` - no subject/sender in the payload, only the code plus a generic
    placeholder. Until 2026-08-28 this ran over a silent content-available push
    (PushType.BACKGROUND); APNs doesn't guarantee delivery of those - in particular
    never to a user-terminated app - which left the handshake stuck indefinitely in
    some cases. The alert path gets the same reliable delivery as real mail; the
    NotificationServiceExtension recognizes the code in the payload, confirms it
    directly via JMAP, and suppresses the display afterwards - the process stays
    invisible to the user, just reliably so now."""
    payload = {
        "aps": {
            "alert": {"title": "Barker", "body": "Barker"},
            "mutable-content": 1,
        }
    }
    if extra:
        payload.update(extra)
    return await deliver(
        subscription_id, device_token, environment, payload, PushType.ALERT, 10
    )


async def send_alert_push(subscription_id, device_token, environment, changed_account_ids=None):
    """Visible placeholder alert push for new mail. Title/body are deliberately
    generic - the NotificationServiceExtension fetches the real subject/sender/preview
    directly via JMAP from the mail server only after APNs has already delivered the
    push (reliably, unlike content-available). `changedAccounts` are opaque JMAP
    accountId strings from the mail server's StateChange payload, not plaintext data -
    doesn't violate the privacy design."""
    payload = {
        "aps": {
            "alert": {"title": "Barker", "body": "Neue Mail"},
            "mutable-content": 1,
            "sound": "default",
        }
    }
    if changed_account_ids:
        payload["changedAccounts"] = changed_account_ids
        if len(json.dumps(payload).encode()) > 4096:
            del payload["changedAccounts"]
    return await deliver(
        subscription_id, device_token, environment, payload, PushType.ALERT, 10
    )
