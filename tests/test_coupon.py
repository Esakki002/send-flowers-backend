"""Coupon and paid checkout tests. Use only temporary local storage and fake external services."""
import asyncio
import os
from pathlib import Path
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
        self.card = dict(senderName="Sender", recipientName="Recipient", message="Hello", deviceId="device-abc")
        self.code = "SENDFLOWERTOYOURPARTNER99"

    def redeem(self, **kwargs):
        return main.CouponRedeemRequest(**(self.card | dict(code=self.code, redemptionId="request-abc",
            frontendUrl="https://sendflowers.site") | kwargs))

    def paid(self, **kwargs):
        return main.VerifyPaymentRequest(**(self.card | dict(razorpay_order_id="order_paid",
            razorpay_payment_id="pay_paid", razorpay_signature="signature") | kwargs))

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
            verified = await main.verify_payment(self.paid())
            self.assertTrue(verified["success"])
            gateway.utility.verify_payment_signature.assert_called_once()
            self.assertEqual((await database.get_order_by_id("order_paid"))["status"], "PAID")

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

    async def test_coupon_rate_limits_distinct(self):
        lim = SlidingWindowRateLimiter()
        self.assertEqual(lim._get_route_bucket("/api/coupon/validate"), ("coupon_validate", 10, 60))
        self.assertEqual(lim._get_route_bucket("/api/coupon/redeem"), ("coupon_redeem", 5, 60))

if __name__ == "__main__":
    unittest.main()
