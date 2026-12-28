"""SQLite storage for push subscriptions.

Deliberately plain sqlite3 instead of aiosqlite: at personal-use traffic levels
this is nowhere near where that would matter.
"""

import contextlib
import sqlite3
from datetime import datetime, timedelta, timezone

from .config import DB_PATH, log

# Cleanup of old registrations - handled carefully. Age alone says NOTHING about
# whether a registration is still needed: a mail server's verified, actively used
# subscription can be months old, while new, unconfirmed ones pile up daily. An
# earlier version of this pruning failed on exactly that (it threw away the only
# working endpoints on 2026-08-28). What counts is the time since a registration was
# last used: a push from the JMAP server or a status check by the app. Both stop once
# the app is gone and its JMAP subscription has expired.
#
# Never successfully delivered: the handshake didn't get through and the app has
# registered again since.
PRUNE_UNDELIVERED_AFTER_DAYS = 30
# Delivered before: long enough for an account that hardly gets mail, on a device that
# is rarely opened. If one is removed after all, its next push is answered with 410 and
# the app registers again when it is opened.
PRUNE_UNUSED_AFTER_DAYS = 180


def _connect():
    return sqlite3.connect(DB_PATH)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _record(statement, parameters):
    """Writes a note about a registration that a push must not depend on. With a full disk,
    delivery used to fail, or was reported as failed after it had succeeded, so the JMAP
    server sent the same push again and again."""
    try:
        with contextlib.closing(_connect()) as conn:
            conn.execute(statement, parameters)
            conn.commit()
    except sqlite3.Error as error:
        log.error("Could not update a registration (%s)", error)


def init_db():
    with contextlib.closing(_connect()) as conn:
        # One transaction: sqlite3 would commit each ALTER TABLE by itself. A start
        # interrupted right after one would leave the new column empty for good, and pruning
        # would take the registrations in use for abandoned ones.
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        _migrate(conn)
        conn.commit()


def _migrate(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subscriptions ("
        "id TEXT PRIMARY KEY, device_token TEXT NOT NULL, environment TEXT NOT NULL)"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(subscriptions)")}
    if "created_at" not in columns:
        conn.execute("ALTER TABLE subscriptions ADD COLUMN created_at TEXT")
    # Timestamp of the last *successful* delivery.
    if "last_success" not in columns:
        conn.execute("ALTER TABLE subscriptions ADD COLUMN last_success TEXT")
    # Timestamp of the last push or status check (see pruning above). Rows from before this
    # column start their grace period now, since nothing is known about their use.
    if "last_used" not in columns:
        conn.execute("ALTER TABLE subscriptions ADD COLUMN last_used TEXT")
        conn.execute("UPDATE subscriptions SET last_used = ?", (_now(),))
    # Existing rows have no created_at and would be permanently exempt from the age
    # rule. They get the migration timestamp.
    conn.execute(
        "UPDATE subscriptions SET created_at = ? WHERE created_at IS NULL",
        (_now(),),
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_subscriptions_device ON subscriptions (device_token)"
    )


def insert_subscription(subscription_id, device_token, environment):
    conn = _connect()
    conn.execute(
        "INSERT INTO subscriptions (id, device_token, environment, created_at) VALUES (?, ?, ?, ?)",
        (subscription_id, device_token, environment, _now()),
    )
    conn.commit()
    conn.close()


def prune_unused_subscriptions():
    """Removes the registrations of all devices that nobody has used for longer than
    their grace period (see above). There's deliberately no count cap: it had no
    criterion besides age and therefore caught exactly the wrong entries."""
    now = datetime.now(timezone.utc)
    undelivered, unused = (
        (now - timedelta(days=days)).isoformat()
        for days in (PRUNE_UNDELIVERED_AFTER_DAYS, PRUNE_UNUSED_AFTER_DAYS)
    )
    conn = _connect()
    removed = conn.execute(
        "DELETE FROM subscriptions WHERE COALESCE(last_used, created_at) "
        "< CASE WHEN last_success IS NULL THEN ? ELSE ? END",
        (undelivered, unused),
    ).rowcount
    conn.commit()
    conn.close()
    if removed:
        log.info("Pruned %d unused registration(s)", removed)


def mark_used(subscription_id):
    _record("UPDATE subscriptions SET last_used = ? WHERE id = ?", (_now(), subscription_id))


def mark_success(subscription_id):
    _record("UPDATE subscriptions SET last_success = ? WHERE id = ?", (_now(), subscription_id))


def update_environment(subscription_id, environment):
    _record("UPDATE subscriptions SET environment = ? WHERE id = ?", (environment, subscription_id))


def delete_subscription(subscription_id):
    conn = _connect()
    conn.execute("DELETE FROM subscriptions WHERE id = ?", (subscription_id,))
    conn.commit()
    conn.close()


def find_subscription(subscription_id):
    conn = _connect()
    row = conn.execute(
        "SELECT device_token, environment FROM subscriptions WHERE id = ?",
        (subscription_id,),
    ).fetchone()
    conn.close()
    return row


def subscription_stats():
    conn = _connect()
    total, devices = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT device_token) FROM subscriptions"
    ).fetchone()
    conn.close()
    return total, devices
