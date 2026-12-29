"""Coupon and paid checkout tests. Use only temporary local storage and fake external services."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Disable any configured remote database before importing the application.
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_KEY"] = ""

import database
import main
from fastapi import HTTPException
from rate_limiter import SlidingWindowRateLimiter


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(database, "ORDERS_FILE", Path(self.tmp.name) / "orders.json").start()
        patch.object(database, "supabase_client", None).start()
        patch.object(database, "_lock", asyncio.Lock()).start()
        patch.object(main, "FREE_ROSE_COUPON_CODE", "SENDFLOWERTOYOURPARTNER99").start()
        self.email = patch.object(main, "send_rose_email", AsyncMock(return_value={"success": True})).start()
        self.gateway = patch.object(main, "get_razorpay_client", MagicMock()).start()
        patch.object(main, "RAZORPAY_KEY_SECRET", "fake_test_secret").start()
        self.card = dict(senderName="Sender", recipientName="Recipient", message="Hello", deviceId="device-abc")
        self.code = "SENDFLOWERTOYOURPARTNER99"

    def redeem(self, **kwargs):
        return main.CouponRedeemRequest(**(self.card | dict(code=self.code, redemptionId="request-abc",
            frontendUrl="https://sendflowers.site") | kwargs))

    def paid(self, **kwargs):
        return main.VerifyPaymentRequest(**(self.card | dict(razorpay_order_id="order_paid",
            razorpay_payment_id="pay_paid", razorpay_signature=hmac.new(b"fake_test_secret", b"order_paid|pay_paid", hashlib.sha256).hexdigest()) | kwargs))

    async def test_validate(self):
        result = await main.validate_coupon(main.CouponValidateRequest(code="  " + self.code.lower() + " "))
        self.assertEqual(result, dict(valid=True, priceInr=0, discountInr=main.ROSE_PRICE_INR))
        with self.assertRaises(HTTPException):
            await main.validate_coupon(main.CouponValidateRequest(code="wrong"))
        with patch.object(main, "FREE_ROSE_COUPON_CODE", ""):
            with self.assertRaises(HTTPException):
                await main.validate_coupon(main.CouponValidateRequest(code=self.code))

    async def test_redeem_no_payment_and_lookup(self):
        result = await main.redeem_coupon(self.redeem(email="ignored@example.test"))
        self.assertEqual(result["amount"], 0)
        self.assertRegex(result["cardId"], r"^rose-[0-9a-f]{32}$")
        self.assertEqual(result["shareUrl"], "https://sendflowers.site/" + result["cardId"])
        self.assertEqual((await main.get_card(result["cardId"]))["message"], "Hello")
        self.assertEqual((await main.get_orders(device_id="device-abc"))[0]["amount"], 0)
        self.assertEqual((await main.get_orders(device_id="device-abc"))[0]["status"], "REDEEMED")
        with self.assertRaises(HTTPException):
            await main.get_card("Recipient")
        self.email.assert_not_awaited()
        self.gateway.assert_not_called()

    async def test_invalid_or_untrusted_redeem(self):
        for req in (self.redeem(code="bad"), self.redeem(frontendUrl="https://sendflowers.site.evil.test"),
                    self.redeem(delivery="email", email="bad")):
            with self.assertRaises(HTTPException) as err:
                await main.redeem_coupon(req)
            self.assertEqual(err.exception.status_code, 400)
        self.assertEqual(await database.get_all_orders(), [])
        self.email.assert_not_awaited()
        self.gateway.assert_not_called()

    async def test_idempotency_and_concurrency(self):
        req = self.redeem(delivery="email", email="recipient@example.test")
        first, second = await asyncio.gather(main.redeem_coupon(req), main.redeem_coupon(req))
        self.assertEqual(first["cardId"], second["cardId"])
        self.assertEqual(first["cardId"], (await main.redeem_coupon(req))["cardId"])
        self.email.assert_awaited_once()
        self.assertEqual(len(await database.get_all_orders()), 1)
        different = await main.redeem_coupon(self.redeem(deviceId="device-xyz"))
        self.assertNotEqual(first["cardId"], different["cardId"])
        third = await main.redeem_coupon(self.redeem(redemptionId="request-xyz"))
        self.assertNotEqual(first["cardId"], third["cardId"])
        self.gateway.assert_not_called()

    async def test_zero_amount_in_remote_row(self):
        order = {"order_id": "coupon_test", "amount": 0, "amount_paise": 0, "status": "REDEEMED"}
        row = database._prepare_supabase_row(order)
        self.assertEqual(row["amount"], 0)
        self.assertEqual(row["amount_paise"], 0)

    async def test_paid_checkout_uses_server_price_and_stored_order(self):
        with patch.object(main, "is_mock_key", return_value=False), patch.object(main, "APP_ENV", "prod"):
            gateway = self.gateway.return_value
            gateway.order.create.return_value = dict(id="order_paid", amount=main.ROSE_PRICE_INR * 100, currency="INR")
            result = await main.create_payment_order(main.CreateOrderRequest(**self.card, amount=1))
            self.assertEqual(result["amount"], main.ROSE_PRICE_INR * 100)
            self.assertEqual(gateway.order.create.call_args.kwargs["data"]["amount"], main.ROSE_PRICE_INR * 100)
            with self.assertRaises(HTTPException):
                await main.verify_payment(self.paid(razorpay_order_id="order_fabricated"))
            gateway.payment.fetch.return_value = self.captured()
            verified = await main.verify_payment(self.paid())
            self.assertTrue(verified["success"])
            gateway.payment.fetch.assert_called_once_with("pay_paid")
            self.assertEqual((await database.get_order_by_id("order_paid"))["status"], "PAID")

    def captured(self, **kwargs):
        return dict(id="pay_paid", order_id="order_paid", amount=main.ROSE_PRICE_INR * 100,
            currency="INR", status="captured", captured=True) | kwargs

    async def real_order(self, **kwargs):
        patch.object(main, "is_mock_key", return_value=False).start()
        patch.object(main, "APP_ENV", "prod").start()
        patch.object(main, "RAZORPAY_MODE", "prod").start()
        self.gateway.return_value.order.create.return_value = dict(id="order_paid", amount=main.ROSE_PRICE_INR * 100, currency="INR")
        self.gateway.return_value.payment.fetch.return_value = self.captured()
        return await main.create_payment_order(main.CreateOrderRequest(**(self.card | kwargs)))

    async def test_authorized_and_mismatch(self):
        await self.real_order(delivery="email", email="recipient@example.test")
        for override, status in [({"status": "authorized", "captured": False}, 409),
                                ({"amount": 123}, 400), ({"currency":"USD"}, 400),
                                ({"order_id":"other"}, 400), ({"status":"failed"},400)]:
            self.gateway.return_value.payment.fetch.return_value = self.captured(**override)
            with self.assertRaises(HTTPException) as exc:
                await main.verify_payment(self.paid())
            self.assertEqual(exc.exception.status_code, status)
        self.assertEqual((await database.get_order_by_id("order_paid"))["status"], "created")
        self.email.assert_not_awaited()

    async def test_nonidentifying_conversion_logs_once(self):
        await self.real_order(analyticsSource="instagram", delivery="email", email="private@example.test")
        with self.assertLogs("sendflowers.conversion", level="INFO") as logs:
            await asyncio.gather(*[main.verify_payment(self.paid()) for _ in range(4)])
            req=self.redeem(analyticsSource="person@example.test")
            await main.redeem_coupon(req)
            await main.redeem_coupon(req)
        self.assertEqual(len(logs.output),2)
        self.assertIn('"event":"paid_verified","amount_inr":99,"source":"instagram"',logs.output[0])
        self.assertIn('"event":"free_verified","amount_inr":0,"source":"not_attributed"',logs.output[1])
        self.assertNotIn("@",str(logs.output))
        self.assertNotIn("device",str(logs.output))
        self.assertNotIn("order_paid",str(logs.output))
        self.assertIsNone(req.analyticsSource)

    async def test_pinterest_verified_conversions_and_internal_test(self):
        await self.real_order(analyticsSource="pinterest")
        with self.assertLogs("sendflowers.conversion", level="INFO") as logs:
            await main.verify_payment(self.paid())
            await main.redeem_coupon(self.redeem(analyticsSource="pinterest"))
            main.log_conversion("paid_verified", 99, "internal_test")
        self.assertEqual(len(logs.output), 3)
        self.assertIn('"event":"paid_verified","amount_inr":99,"source":"pinterest"', logs.output[0])
        self.assertIn('"event":"free_verified","amount_inr":0,"source":"pinterest"', logs.output[1])
        self.assertIn('"event":"paid_verified","amount_inr":99,"source":"not_attributed"', logs.output[2])
        self.assertIsNone(self.redeem(analyticsSource="internal_test").analyticsSource)
        self.assertIsNone(self.redeem(analyticsSource="invalid").analyticsSource)
        self.assertNotIn("@", str(logs.output))
        self.assertNotIn("device", str(logs.output))
        self.assertNotIn("order_paid", str(logs.output))

    async def test_test_mode_payment_not_counted_as_revenue(self):
        await self.real_order(analyticsSource="instagram")
        with patch.object(main, "RAZORPAY_MODE", "test"), patch.object(main.analytics_logger, "info") as log:
            self.assertTrue((await main.verify_payment(self.paid()))["success"])
            log.assert_not_called()

    async def test_concurrent_captured_and_durable_before_email(self):
        await self.real_order(delivery="email", email="recipient@example.test")
        async def mail(**kwargs):
            self.assertEqual((await database.get_order_by_id("order_paid"))["status"], "PAID")
            self.assertEqual(kwargs["to_email"], "recipient@example.test")
            return {"success": True}
        self.email.side_effect = mail
        results = await asyncio.gather(*[main.verify_payment(self.paid(message="tampered")) for _ in range(5)])
        self.assertEqual(len({r["cardId"] for r in results}), 1)
        self.email.assert_awaited_once()
        self.assertEqual((await database.get_order_by_id("order_paid"))["message"], "Hello")

    async def test_recovery_token(self):
        created = await self.real_order()
        token = created["recoveryToken"]
        self.assertNotEqual((await database.get_order_by_id("order_paid"))["recovery_hash"], token)
        with self.assertRaises(HTTPException) as err:
            await main.recover_payment(main.RecoverPaymentRequest(orderId="order_paid", recoveryToken="x"*40))
        self.assertEqual(err.exception.status_code,404)
        self.gateway.return_value.order.payments.return_value = {"items":[]}
        req=main.RecoverPaymentRequest(orderId="order_paid",recoveryToken=token)
        with self.assertRaises(HTTPException) as err:
            await main.recover_payment(req)
        self.assertEqual(err.exception.status_code,409)
        self.gateway.return_value.order.payments.return_value = {"items":[self.captured()]}
        result=await main.recover_payment(req)
        self.assertTrue(result["success"])
        self.assertEqual((await main.recover_payment(req))["cardId"], result["cardId"])
        self.assertNotIn("recovery_hash",(await main.get_orders(device_id="device-abc"))[0])

    async def test_signed_webhook_without_callback(self):
        await self.real_order(delivery="email",email="recipient@example.test")
        payload=json.dumps({"event":"payment.captured","payload":{"payment":{"entity":self.captured()}}}).encode()
        req=MagicMock()
        req.body=AsyncMock(return_value=payload)
        req.headers={"X-Razorpay-Signature":"bad"}
        with patch.object(main,"RAZORPAY_WEBHOOK_SECRET","separate-fixture-secret"):
            with self.assertRaises(HTTPException):
                await main.payment_webhook(req)
            req.headers={"X-Razorpay-Signature":hmac.new(b"separate-fixture-secret",payload,hashlib.sha256).hexdigest()}
            self.assertTrue((await main.payment_webhook(req))["received"])
            self.assertTrue((await main.payment_webhook(req))["received"])
        self.email.assert_awaited_once()
        self.assertEqual((await database.get_order_by_id("order_paid"))["status"],"PAID")

    async def test_db_write_failure_then_retry(self):
        await self.real_order(delivery="email",email="recipient@example.test")
        with patch.object(database,"finalize_created_order",AsyncMock(side_effect=database.StorageUnavailable())):
            with self.assertRaises(database.StorageUnavailable):
                await main.verify_payment(self.paid())
        self.email.assert_not_awaited()
        self.assertTrue((await main.verify_payment(self.paid()))["success"])
        self.email.assert_awaited_once()

    async def test_configured_remote_fails_closed(self):
        with patch.object(database,"SUPABASE_URL","https://example.test"):
            with self.assertRaises(database.StorageUnavailable):
                await database.save_order({"order_id":"not-written"})
            with self.assertRaises(database.StorageUnavailable):
                await database.get_order_by_id("not-written")
            with self.assertRaises(database.StorageUnavailable):
                await database.create_coupon_order({"order_id":"not-written"})
        self.assertFalse(database.ORDERS_FILE.exists())

    async def test_remote_compare_and_set(self):
        lock = threading.Lock()
        record = {"order_id":"order_paid","status":"created"}
        class Query:
            def __init__(self): self.filters={}; self.row=None
            def select(self,*a): return self
            def update(self,row): self.row=row; return self
            def eq(self,key,val): self.filters[key]=val; return self
            def limit(self,*a): return self
            def execute(self):
                with lock:
                    if not all(record.get(k)==v for k,v in self.filters.items()):
                        return SimpleNamespace(data=[])
                    if self.row is not None: record.update(self.row)
                    return SimpleNamespace(data=[dict(record)])
        class Remote:
            def table(self,name): return Query()
        one={"order_id":"order_paid","status":"PAID","card_id":"one","amount":99}
        two=one | {"card_id":"two"}
        with patch.object(database,"supabase_client",Remote()):
            results=await asyncio.gather(database.finalize_created_order(one),database.finalize_created_order(two))
        self.assertEqual(sum(won for _,won in results),1)
        self.assertEqual(len({row["card_id"] for row,_ in results}),1)
        self.assertFalse(database.ORDERS_FILE.exists())

    async def test_remote_error_no_local_fallback(self):
        remote=MagicMock()
        remote.table.side_effect=RuntimeError("simulated transient remote failure")
        with patch.object(database,"supabase_client",remote):
            for op in (database.save_order({"order_id":"not-written"}), database.get_order_by_id("not-written"),
                       database.finalize_created_order({"order_id":"not-written","status":"PAID"})):
                with self.assertRaises(database.StorageUnavailable):
                    await op
        self.assertFalse(database.ORDERS_FILE.exists())

    async def test_production_fails_closed_on_mock_or_missing_keys(self):
        await database.save_order(dict(order_id="order_mock_fake", amount=main.ROSE_PRICE_INR,
            amount_paise=main.ROSE_PRICE_INR * 100, currency="INR", status="created", is_mock=True))
        with patch.object(main, "APP_ENV", "prod"), patch.object(main, "is_mock_key", return_value=False):
            with self.assertRaises(HTTPException):
                await main.verify_payment(self.paid(razorpay_order_id="order_mock_fake"))
        with patch.object(main, "APP_ENV", "prod"), patch.object(main, "is_mock_key", return_value=True):
            with self.assertRaises(HTTPException) as err:
                await main.create_payment_order(main.CreateOrderRequest(**self.card))
            self.assertEqual(err.exception.status_code, 503)
        self.gateway.assert_not_called()

    async def test_explicit_test_mock_requires_created_order(self):
        with patch.object(main, "APP_ENV", "test"), patch.object(main, "RAZORPAY_MODE", "test"), patch.object(main, "is_mock_key", return_value=True):
            with self.assertRaises(HTTPException):
                await main.verify_payment(self.paid(razorpay_order_id="order_mock_fabricated"))
            created = await main.create_payment_order(main.CreateOrderRequest(**self.card))
            self.assertTrue(created["isMock"])
            self.assertTrue((await main.verify_payment(self.paid(razorpay_order_id=created["orderId"])))["success"])
        self.gateway.assert_not_called()

    async def test_production_requires_durable_database(self):
        with patch.object(database, "APP_ENV", "prod"), patch.object(database, "SUPABASE_URL", ""), patch.object(database, "SUPABASE_KEY", ""):
            with self.assertRaises(database.StorageUnavailable):
                await database.save_order({"order_id": "fixture", "status": "created"})
            self.assertFalse(database.ORDERS_FILE.exists())

    async def test_paid_card_id_cannot_be_guessed_from_recipient(self):
        card_id = "rose-" + "a" * 32
        await database.save_order({"order_id": "fixture", "status": "PAID", "card_id": card_id,
            "recipient_name": "Fixture Recipient", "message": "Private fixture"})
        self.assertEqual((await main.get_card(card_id))["message"], "Private fixture")
        with self.assertRaises(HTTPException) as err:
            await main.get_card("Fixture Recipient")
        self.assertEqual(err.exception.status_code, 404)

    async def test_historical_underpriced_created_order_not_fulfilled(self):
        with patch.object(main, "is_mock_key", return_value=False), patch.object(main, "APP_ENV", "prod"):
            await database.save_order(dict(order_id="order_paid", amount=1, amount_paise=100,
                currency="INR", status="created", is_mock=False))
            with self.assertRaises(HTTPException) as err:
                await main.verify_payment(self.paid())
            self.assertEqual(err.exception.status_code, 400)
            self.gateway.assert_not_called()

    async def test_coupon_rate_limits_distinct(self):
        lim = SlidingWindowRateLimiter()
        self.assertEqual(lim._get_route_bucket("/api/coupon/validate"), ("coupon_validate", 10, 60))
        self.assertEqual(lim._get_route_bucket("/api/coupon/redeem"), ("coupon_redeem", 5, 60))

if __name__ == "__main__":
    unittest.main()
