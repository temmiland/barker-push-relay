import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import AioHTTPTestCase
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


class RelayTests(AioHTTPTestCase):
    async def get_application(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        key = path / "test.p8"
        key.write_text("test fixture; no APNs connection")
        environment = {
            "REGISTRATION_TOKEN": "relay-test-token",
            "APNS_KEY_ID": "TESTKEY",
            "APNS_TEAM_ID": "TESTTEAM",
            "APNS_TOPIC": "com.example.barker",
            "APNS_KEY_PATH": str(key),
            "RELAY_BASE_URL": "https://relay.example.com",
            "DB_PATH": str(path / "subscriptions.db"),
        }
        with patch.dict(os.environ, environment):
            from relay import db, routes
        self.enterContext(patch.object(db, "DB_PATH", environment["DB_PATH"]))
        db.init_db()
        self.db = db
        self.routes = routes
        self.auth = {"Authorization": "Bearer relay-test-token"}
        self.device = "A1" * 32
        return routes.create_app()

    async def subscribe(self):
        response = await self.client.post(
            "/subscribe", headers=self.auth, json={"deviceToken": self.device, "apnsEnvironment": "sandbox"}
        )
        self.assertEqual(response.status, 200)
        result = await response.json()
        subscription_id = result["subscriptionId"]
        self.assertEqual(result["url"], f"https://relay.example.com/wp/{subscription_id}")
        return subscription_id

    async def test_health_and_registration_authorization(self):
        response = await self.client.post("/subscribe", json={"deviceToken": self.device})
        self.assertEqual(response.status, 401)
        await self.subscribe()
        response = await self.client.get("/health")
        self.assertEqual(await response.json(), {"ok": True})
        response = await self.client.get("/health", headers=self.auth)
        self.assertEqual(await response.json(), {"ok": True, "subscriptions": 1, "devices": 1})

    async def test_invalid_registration_input(self):
        inputs = [[], {"deviceToken": self.device, "apnsEnvironment": "unknown"}, {"deviceToken": 123}]
        for value in inputs:
            response = await self.client.post("/subscribe", headers=self.auth, json=value)
            self.assertEqual(response.status, 400)

    async def test_unsubscribe_and_reject_obsolete_callbacks(self):
        subscription_id = await self.subscribe()
        response = await self.client.post(f"/unsubscribe/{subscription_id}", headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertIsNone(self.db.find_subscription(subscription_id))
        with patch.object(self.routes, "send_alert_push", new_callable=AsyncMock) as send:
            response = await self.client.post(f"/wp/{subscription_id}", json={"changed": {}})
            self.assertEqual(response.status, 410)
            send.assert_not_awaited()

    async def test_status_reports_whether_the_device_is_registered(self):
        subscription_id = await self.subscribe()

        async def registered(subscription, device):
            response = await self.client.post(
                "/status", headers=self.auth, json={"subscriptionId": subscription, "deviceToken": device}
            )
            self.assertEqual(response.status, 200)
            return (await response.json())["registered"]

        self.assertTrue(await registered(subscription_id, self.device))
        self.assertFalse(await registered(subscription_id, "B2" * 32))
        self.assertFalse(await registered("unknown", self.device))
        self.db.delete_subscription(subscription_id)
        self.assertFalse(await registered(subscription_id, self.device))

        body = {"subscriptionId": subscription_id, "deviceToken": self.device}
        self.assertEqual((await self.client.post("/status", json=body)).status, 401)
        for invalid in [{}, {"deviceToken": self.device}, {**body, "subscriptionId": 1}, {**body, "deviceToken": "x"}]:
            response = await self.client.post("/status", headers=self.auth, json=invalid)
            self.assertEqual(response.status, 400)

    async def test_expired_device_token_is_reported_as_gone(self):
        from relay import apns_client

        for reason in ("Unregistered", "ExpiredToken"):
            subscription_id = await self.subscribe()
            expired = SimpleNamespace(is_successful=False, description=reason, status="410")
            with patch.object(apns_client, "_send", new_callable=AsyncMock, return_value=expired) as send:
                for _ in range(2):
                    response = await self.client.post(f"/wp/{subscription_id}", json={"changed": {}})
                    self.assertEqual(response.status, 410)
                send.assert_awaited_once()
            self.assertIsNone(self.db.find_subscription(subscription_id))

    async def test_failing_bookkeeping_does_not_repeat_a_delivered_push(self):
        from relay import apns_client

        subscription_id = await self.subscribe()
        with self.db._connect() as connection:
            connection.execute(
                "CREATE TRIGGER full BEFORE UPDATE ON subscriptions "
                "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
            )
        rejected = SimpleNamespace(is_successful=False, description="BadDeviceToken", status="400")
        delivered = SimpleNamespace(is_successful=True)
        with (patch.object(apns_client, "_send", new_callable=AsyncMock, side_effect=[rejected, delivered]) as send,
              self.assertLogs("relay", "ERROR")):
            response = await self.client.post(f"/wp/{subscription_id}", json={"changed": {}})
        self.assertEqual(response.status, 200)
        self.assertEqual(send.await_count, 2)

    async def test_wrong_topic_keeps_the_registration(self):
        from relay import apns_client

        def rejected(reason):
            return SimpleNamespace(is_successful=False, description=reason, status="400")

        subscription_id = await self.subscribe()
        topic, token = rejected("DeviceTokenNotForTopic"), rejected("BadDeviceToken")
        for answers in ([topic, token], [token, topic], [topic, topic]):
            with (patch.object(apns_client, "_send", new_callable=AsyncMock, side_effect=answers),
                  self.assertLogs("relay", "ERROR") as logs):
                response = await self.client.post(f"/wp/{subscription_id}", json={"changed": {}})
            self.assertEqual(response.status, 503)
            self.assertIn("APNS_TOPIC", logs.output[0])
            self.assertEqual(self.db.find_subscription(subscription_id), (self.device.lower(), "sandbox"))

    async def test_state_change_and_transient_delivery_failure(self):
        subscription_id = await self.subscribe()
        path = f"/wp/{subscription_id}"
        payload = {"@type": "StateChange", "changed": {"account-1": {"Email": "state"}}}
        with patch.object(self.routes, "send_alert_push", new_callable=AsyncMock) as send:
            send.side_effect = [self.routes.Delivery.DELIVERED, self.routes.Delivery.RETRY, TimeoutError()]
            response = await self.client.post(path, json=payload)
            self.assertEqual(response.status, 200)
            send.assert_awaited_once_with(subscription_id, self.device.lower(), "sandbox", ["account-1"])
            for _ in range(2):
                response = await self.client.post(path, json=payload)
                self.assertEqual(response.status, 503)
        self.assertIsNotNone(self.db.find_subscription(subscription_id))

    async def test_verification_and_invalid_callback(self):
        subscription_id = await self.subscribe()
        path = f"/wp/{subscription_id}"
        verification = {"@type": "PushVerification", "verificationCode": "test-code", "pushSubscriptionId": "jmap-id"}
        with patch.object(self.routes, "send_verification_push", new_callable=AsyncMock) as send:
            send.return_value = self.routes.Delivery.DELIVERED
            response = await self.client.post(path, json=verification)
            self.assertEqual(response.status, 200)
            send.assert_awaited_once_with(
                subscription_id, self.device.lower(), "sandbox",
                {"verificationCode": "test-code", "pushSubscriptionId": "jmap-id"},
            )
        response = await self.client.post(path, json={"changed": []})
        self.assertEqual(response.status, 400)
        lone_surrogate = b'{"@type": "PushVerification", "verificationCode": "\\ud800", "pushSubscriptionId": "a"}'
        for body in (b"[" * 16000, b"{", lone_surrogate):
            response = await self.client.post(path, data=body)
            self.assertEqual(response.status, 400)
        response = await self.client.post(path, data=b"x" * (17 * 1024))
        self.assertEqual(response.status, 413)
        response = await self.client.post(path, data=b"no gzip", headers={"Content-Encoding": "gzip"})
        self.assertEqual(response.status, 400)

    async def test_apns_fallback_and_dead_tokens(self):
        from relay import apns_client

        rejected = SimpleNamespace(is_successful=False, description="BadDeviceToken", status="400")
        delivered = SimpleNamespace(is_successful=True)
        subscription_id = await self.subscribe()
        with patch.object(apns_client, "_send", new_callable=AsyncMock) as send:
            send.side_effect = [rejected, delivered]
            result = await apns_client.send_alert_push(subscription_id, self.device.lower(), "sandbox")
            self.assertIs(result, apns_client.Delivery.DELIVERED)
            self.assertEqual([call.args[1] for call in send.await_args_list], ["sandbox", "production"])
        self.assertEqual(self.db.find_subscription(subscription_id)[1], "production")
        with patch.object(apns_client, "_send", new_callable=AsyncMock) as send:
            send.side_effect = [rejected, rejected]
            result = await apns_client.send_alert_push(subscription_id, self.device.lower(), "production")
            self.assertIs(result, apns_client.Delivery.GONE)
        self.assertIsNone(self.db.find_subscription(subscription_id))

    def set_days_ago(self, subscription_id, **columns):
        with self.db._connect() as connection:
            for column, days in columns.items():
                date = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
                connection.execute(f"UPDATE subscriptions SET {column} = ? WHERE id = ?", (date, subscription_id))

    async def test_pruning_removes_only_registrations_nobody_uses(self):
        delivered, undelivered, abandoned, checked = [await self.subscribe() for _ in range(4)]
        self.set_days_ago(delivered, created_at=400, last_success=179, last_used=179)
        self.set_days_ago(undelivered, created_at=31)
        self.set_days_ago(abandoned, created_at=400, last_success=181, last_used=181)
        self.set_days_ago(checked, created_at=400, last_success=390, last_used=1)
        self.db.prune_unused_subscriptions()
        self.assertIsNotNone(self.db.find_subscription(delivered))
        self.assertIsNone(self.db.find_subscription(undelivered))
        self.assertIsNone(self.db.find_subscription(abandoned))
        self.assertIsNotNone(self.db.find_subscription(checked))

    async def test_pushes_and_status_checks_count_as_use(self):
        pushed, checked, foreign = [await self.subscribe() for _ in range(3)]
        for subscription_id in (pushed, checked, foreign):
            self.set_days_ago(subscription_id, created_at=31)
        with patch.object(self.routes, "send_alert_push", new_callable=AsyncMock) as send:
            send.return_value = self.routes.Delivery.RETRY
            await self.client.post(f"/wp/{pushed}", json={"changed": {}})
        for subscription_id, device in ((checked, self.device), (foreign, "B2" * 32)):
            await self.client.post(
                "/status", headers=self.auth, json={"subscriptionId": subscription_id, "deviceToken": device}
            )
        self.db.prune_unused_subscriptions()
        self.assertIsNotNone(self.db.find_subscription(pushed))
        self.assertIsNotNone(self.db.find_subscription(checked))
        self.assertIsNone(self.db.find_subscription(foreign))

    async def test_migration_starts_a_new_grace_period(self):
        old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
        with self.db._connect() as connection:
            connection.execute("DROP TABLE subscriptions")
            connection.execute(
                "CREATE TABLE subscriptions (id TEXT PRIMARY KEY, device_token TEXT NOT NULL, "
                "environment TEXT NOT NULL, created_at TEXT, last_success TEXT)"
            )
            connection.execute("INSERT INTO subscriptions VALUES ('old', 'aa', 'sandbox', ?, ?)", (old, old))
        self.db.init_db()
        self.db.init_db()
        self.db.prune_unused_subscriptions()
        self.assertIsNotNone(self.db.find_subscription("old"))

    async def test_interrupted_migration_starts_over(self):
        old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
        with self.db._connect() as connection:
            connection.execute("DROP TABLE subscriptions")
            connection.execute(
                "CREATE TABLE subscriptions (id TEXT PRIMARY KEY, device_token TEXT NOT NULL, "
                "environment TEXT NOT NULL, created_at TEXT, last_success TEXT)"
            )
            connection.execute("INSERT INTO subscriptions VALUES ('old', 'aa', 'sandbox', ?, ?)", (old, old))
        with patch.object(self.db, "_now", side_effect=sqlite3.OperationalError("disk is full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.db.init_db()
        self.db.init_db()
        self.db.prune_unused_subscriptions()
        self.assertIsNotNone(self.db.find_subscription("old"))

    async def test_pruning_runs_while_the_relay_is_up(self):
        subscription_id = await self.subscribe()
        self.set_days_ago(subscription_id, created_at=31)
        with patch.object(self.routes, "PRUNE_INTERVAL_SECONDS", 0):
            context = self.routes._prune_daily(None)
            await anext(context)
            await asyncio.sleep(0.01)
            with self.assertRaises(StopAsyncIteration):
                await anext(context)
        self.assertIsNone(self.db.find_subscription(subscription_id))

    async def test_large_account_list_still_produces_a_valid_alert(self):
        from relay import apns_client

        with patch.object(apns_client, "deliver", new_callable=AsyncMock) as send:
            await apns_client.send_alert_push("id", self.device, "sandbox", ["a" * 4096])
            self.assertNotIn("changedAccounts", send.await_args.args[3])

    async def test_apns_client_accepts_an_in_memory_p8_key(self):
        from relay import apns_client

        key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        with patch.object(apns_client, "APNS_KEY", key), patch.dict(apns_client._apns_clients, clear=True):
            self.assertIsInstance(apns_client.apns_client("sandbox"), apns_client.APNs)


if __name__ == "__main__":
    unittest.main()
