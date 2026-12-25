"""Gift options use temp storage, fake dates, fake gateway, no real mail."""
import asyncio
import base64
import hashlib
import hmac
import os
from datetime import datetime, timezone, timedelta
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from PIL import Image
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError

os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_KEY"] = ""
import database
import gift_options
import main

START = datetime(2026,12,25,9,0,tzinfo=timezone.utc)
UNLOCK = START + timedelta(hours=1)
def photo_url(size=(16,16), fmt="JPEG"):
    image=Image.new("RGB",size,(220,20,60))
    buf=BytesIO()
    image.save(buf,format=fmt,comment=b"private-metadata-test")
    return gift_options.JPEG_PREFIX + base64.b64encode(buf.getvalue()).decode()

class GiftValidationTests(unittest.TestCase):
    def test_validates_photo_and_strips_metadata(self):
        options=gift_options.GiftOptions(color="pink",background="christmas",photoData=photo_url(),unlockAt="2026-12-25T15:30:00+05:30")
        self.assertEqual(options.unlockAt,"2026-12-25T10:00:00Z")
        with patch.object(gift_options,"now_utc",return_value=START):
            clean=gift_options.prepare_new_options(options)
        self.assertNotIn(b"private-metadata-test",gift_options.checked_jpeg(clean.photoData))
        self.assertLessEqual(len(gift_options.checked_jpeg(clean.photoData)),102400)

    def test_invalid_photo_and_options(self):
        for bad in [
            "data:image/png;base64,AAAA",gift_options.JPEG_PREFIX+"!!!!",
            photo_url(fmt="PNG"),photo_url(size=(1025,1)),photo_url()[:-4],
            gift_options.JPEG_PREFIX+base64.b64encode(b"\xff\xd8"+b"x"*102401+b"\xff\xd9").decode(),
        ]:
            with self.assertRaises(ValidationError):
                gift_options.GiftOptions(photoData=bad)
        for bad in [{"color":"blue"},{"background":"other"},{"surprise":"true"},{"unlockAt":"2026-12-25T10:00:00"},{"unlockAt":"garbage"}]:
            with self.assertRaises(ValidationError):
                gift_options.GiftOptions(**bad)

    def test_locked_card_http_cache_and_exact_body(self):
        record={"status":"PAID","card_id":"rose-"+"a"*32,"sender_name":"hidden","message":"hidden",
                "language":"ta","gift_options":{"unlockAt":gift_options.canonical_timestamp(UNLOCK)}}
        with patch.object(database,"get_order_by_card_id",AsyncMock(return_value=record)), patch.object(gift_options,"now_utc",return_value=START), TestClient(main.app) as client:
            res=client.get("/api/card/"+record["card_id"])
        self.assertEqual(res.status_code,200)
        self.assertIn("no-store",res.headers["cache-control"])
        self.assertEqual(set(res.json()),{"locked","unlockAt","serverTime","language"})
        self.assertEqual(res.json()["language"],"ta")

    def test_invalid_input_http_does_not_echo(self):
        payload={"senderName":"private-sender","recipientName":"private-recipient","message":"private-message",
                 "giftOptions":{"photoData":"data:image/jpeg;base64,PRIVATE-PHOTO-INVALID"}}
        with TestClient(main.app) as client:
            res=client.post("/api/payment/create-order",json=payload)
        self.assertEqual(res.status_code,422)
        self.assertNotIn("private",res.text.lower())

class GiftFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(database,"ORDERS_FILE",Path(self.tmp.name)/"orders.json").start()
        patch.object(database,"supabase_client",None).start()
        patch.object(database,"_lock",asyncio.Lock()).start()
        patch.object(main,"FREE_ROSE_COUPON_CODE","SENDFLOWERTOYOURPARTNER99").start()
        patch.object(main,"APP_ENV","prod").start()
        patch.object(main,"RAZORPAY_MODE","prod").start()
        patch.object(main,"is_mock_key",return_value=False).start()
        patch.object(main,"RAZORPAY_KEY_SECRET","fake_secret").start()
        self.email=patch.object(main,"send_rose_email",AsyncMock(return_value={"success":True})).start()
        self.gateway=patch.object(main,"get_razorpay_client",MagicMock()).start()
        self.gateway.return_value.order.create.return_value={"id":"order_paid","amount":9900,"currency":"INR"}
        self.gateway.return_value.payment.fetch.return_value=self.captured()
        self.card=dict(senderName="Secret Sender",recipientName="Secret Recipient",message="Secret Message",deviceId="device-abc",email="recipient@example.test",delivery="email",audioData="secret-audio")
        self.options={"color":"purple","background":"christmas","surprise":True,"photoData":photo_url(),"unlockAt":gift_options.canonical_timestamp(UNLOCK)}

    def captured(self):
        return {"id":"pay_paid","order_id":"order_paid","amount":9900,"currency":"INR","captured":True,"status":"captured"}

    def coupon(self, **kwargs):
        return main.CouponRedeemRequest(**(self.card|{"code":"SENDFLOWERTOYOURPARTNER99","redemptionId":"redemption-1","giftOptions":self.options}|kwargs))

    def payment(self, **kwargs):
        return main.VerifyPaymentRequest(**(self.card|{"razorpay_order_id":"order_paid","razorpay_payment_id":"pay_paid",
            "razorpay_signature":hmac.new(b"fake_secret",b"order_paid|pay_paid",hashlib.sha256).hexdigest()}|kwargs))

    async def assert_locked(self, card_id):
        response=Response()
        data=await main.get_card(card_id,response=response)
        self.assertEqual(set(data),{"locked","unlockAt","serverTime","language"})
        self.assertTrue(data["locked"])
        self.assertIn("no-store",response.headers["cache-control"])
        history=await main.get_orders(device_id="device-abc")
        self.assertEqual(len(history),1)
        self.assertTrue(history[0]["locked"])
        self.assertEqual(history[0]["card_id"],card_id)
        self.assertNotIn("Secret",str(history))
        self.assertNotIn("secret-audio",str(history))
        self.assertNotIn("photoData",str(history))
        self.assertNotIn("recipient@example.test",str(history))
        self.assertEqual(await main.get_orders(email="recipient@example.test"),[])
        args=self.email.await_args.kwargs
        self.assertNotIn("Secret",str(args))
        self.assertIn("surprise",args["message"])

    async def test_locked_coupon_redeem_and_matured_retry(self):
        with patch.object(gift_options,"now_utc",return_value=START):
            result=await main.redeem_coupon(self.coupon())
            await self.assert_locked(result["cardId"])
        with patch.object(gift_options,"now_utc",return_value=UNLOCK):
            card=await main.get_card(result["cardId"])
            self.assertEqual(card["message"],self.card["message"])
            self.assertEqual(card["giftOptions"]["background"],"christmas")
            self.assertTrue(card["giftOptions"]["photoData"].startswith(gift_options.JPEG_PREFIX))
            self.assertEqual((await main.redeem_coupon(self.coupon()))["cardId"],result["cardId"])
            self.assertNotIn("photoData",str(await main.get_orders(device_id="device-abc")))
            self.assertEqual(await main.get_orders(email="recipient@example.test"),[])
        self.email.assert_awaited_once()
        self.gateway.assert_not_called()

    async def test_payment_keeps_canonical_options_and_locks(self):
        with patch.object(gift_options,"now_utc",return_value=START):
            created=await main.create_payment_order(main.CreateOrderRequest(**self.card,giftOptions=self.options))
            result=await main.verify_payment(self.payment(message="callback tampered",giftOptions={"color":"red"}))
            await self.assert_locked(result["cardId"])
            self.assertTrue((await main.recover_payment(main.RecoverPaymentRequest(orderId="order_paid",recoveryToken=created["recoveryToken"])))["success"])
        self.email.assert_awaited_once()
        with patch.object(gift_options,"now_utc",return_value=UNLOCK+timedelta(seconds=1)):
            card=await main.get_card(result["cardId"])
            self.assertEqual(card["message"],"Secret Message")
            self.assertEqual(card["giftOptions"]["color"],"purple")
            self.assertNotIn("photoData",str(await main.get_orders(device_id="device-abc")))

    async def test_recovery_can_finalize_after_deadline_without_revalidation(self):
        with patch.object(gift_options,"now_utc",return_value=START):
            created=await main.create_payment_order(main.CreateOrderRequest(**self.card,giftOptions=self.options))
        self.gateway.return_value.order.payments.return_value={"items":[self.captured()]}
        with patch.object(gift_options,"now_utc",return_value=UNLOCK):
            result=await main.recover_payment(main.RecoverPaymentRequest(orderId="order_paid",recoveryToken=created["recoveryToken"]))
            self.assertEqual((await main.get_card(result["cardId"]))["message"],"Secret Message")
            self.assertEqual(self.email.await_args.kwargs["message"],"Secret Message")

    async def test_mature_or_far_future_rejected_before_gateway(self):
        for time in (START, START+timedelta(days=366)):
            options=self.options|{"unlockAt":gift_options.canonical_timestamp(time)}
            with patch.object(gift_options,"now_utc",return_value=START):
                with self.assertRaises(HTTPException) as exc:
                    await main.create_payment_order(main.CreateOrderRequest(**self.card,giftOptions=options))
                self.assertEqual(exc.exception.status_code,400)
                with self.assertRaises(HTTPException):
                    await main.redeem_coupon(self.coupon(giftOptions=options))
        self.gateway.assert_not_called()
        self.email.assert_not_awaited()

    async def test_legacy_email_lookup_and_jsonb_roundtrip(self):
        order=dict(order_id="old",card_id="legacy",status="PAID",amount=99,device_id="device-legacy",email="legacy@example.test",message="legacy message",recipient_name="Legacy Recipient")
        await database.save_order(order)
        self.assertEqual((await main.get_card("legacy"))["message"],"legacy message")
        self.assertNotIn("giftOptions",await main.get_card("legacy"))
        self.assertEqual((await main.get_orders(email="legacy@example.test"))[0]["order_id"],"old")
        options=self.options.copy()
        custom={"order_id":"gift", "details":{"giftOptions":options},"amount":99}
        self.assertEqual(gift_options.stored_options(database._row_to_order(database._prepare_supabase_row(custom))),options)
