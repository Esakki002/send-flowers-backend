"""Gift email rendering and provider transport tests: no real mail or network."""
import base64
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import httpx

import email_service
from email_template import ART_CID, ART_PATH, render_rose_email
import gift_options
from datetime import datetime, timezone, timedelta

URL = "https://sendflowers.site/rose-" + "a" * 32

class ElementInspector(HTMLParser):
    def __init__(self):
        super().__init__(); self.links=[]; self.images=[]; self.nodes=[]
    def handle_starttag(self, tag, attrs):
        self.nodes.append(tag)
        if tag == "a": self.links.append(dict(attrs).get("href"))
        if tag == "img": self.images.append(dict(attrs).get("src"))

class TemplateTests(unittest.TestCase):
    def inspect(self, html):
        p=ElementInspector();p.feed(html);return p

    def test_english_design_message_and_links(self):
        r=render_rose_email("Alex", "Maya", "Thinking of you!\nHave a lovely day.",URL)
        self.assertEqual(r.subject,"Alex sent you a digital rose")
        self.assertIn("A rose, just for you.",r.html)
        self.assertIn("Thinking of you!<br>Have a lovely day.",r.html)
        self.assertIn("Thinking of you!\nHave a lovely day.",r.text)
        p=self.inspect(r.html)
        self.assertEqual(p.links,[URL,URL])
        self.assertEqual(p.images,["cid:"+ART_CID])
        self.assertNotIn("svg",p.nodes)
        self.assertNotIn("script",p.nodes)

    def test_tamil_subject_html_plain_text(self):
        r=render_rose_email("அருண்","மாயா","இந்த ரோஜா உனக்காக!",URL,"ta")
        self.assertIn("டிஜிட்டல் ரோஜா",r.subject)
        self.assertIn('lang="ta"',r.html)
        self.assertIn("ரோஜாவைத் திறக்கவும்",r.html)
        self.assertIn("இந்த ரோஜா உனக்காக!",r.text)
        self.assertNotIn("Personal Message",r.html+r.text)

    def test_input_escaped_and_subject_header_safe(self):
        r=render_rose_email('Alex <b>\r\nBcc: attacker@example.test','Maya <img src=x>','<script>alert(1)</script> & "hi"\r\nLine 2',URL+"?hello=1&other=2")
        self.assertNotIn("\r",r.subject)
        self.assertNotIn("\n",r.subject)
        self.assertIn("&lt;img src=x&gt;",r.html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;hi&quot;<br>Line 2",r.html)
        self.assertEqual(self.inspect(r.html).links,[URL+"?hello=1&other=2"]*2)
        self.assertEqual(self.inspect(r.html).images,["cid:"+ART_CID])
        self.assertNotIn("script",self.inspect(r.html).nodes)

    def test_untrusted_url_fails(self):
        for bad in ["javascript:alert(1)", "file:///etc/passwd", "https://user@sendflowers.site/rose", "https://sendflowers.site/foo\nbar", "//sendflowers.site/foo", "https://"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError): render_rose_email("A","B","Note",bad)
        self.assertIn("http://localhost:5173/rose",render_rose_email("A","B","Note","http://localhost:5173/rose").html)

    def test_timed_email_has_no_spoilers_and_no_private_assets(self):
        current=datetime(2026,12,25,9,0,tzinfo=timezone.utc)
        order={"gift_options":{"unlockAt":gift_options.canonical_timestamp(current+timedelta(hours=1)),"photoData":"PRIVATE_PHOTO"}}
        for language in ["en","ta"]:
            with patch.object(gift_options,"now_utc",return_value=current):
                sender,recipient,content=gift_options.timed_email_content(order,"SECRET_SENDER","SECRET_RECIPIENT","SECRET_MESSAGE",language)
            result=render_rose_email(sender,recipient,content,URL,language)
            data=result.subject+result.html+result.text
            for secret in ("SECRET_SENDER","SECRET_RECIPIENT","SECRET_MESSAGE","PRIVATE_PHOTO"):
                self.assertNotIn(secret,data)
            self.assertEqual(self.inspect(result.html).links,[URL,URL])

    def test_no_art_fallback_preserves_delivery_links(self):
        r=render_rose_email("Alex","Maya","Note",URL,include_art=False)
        self.assertEqual(self.inspect(r.html).images,[])
        self.assertEqual(self.inspect(r.html).links,[URL,URL])

class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(email_service,"RESEND_API_KEY","fake_key").start()
        patch.object(email_service,"SMTP_USER","").start()
        patch.object(email_service,"SMTP_PASSWORD","").start()
        self.client=AsyncMock()
        self.client.post.return_value=httpx.Response(200,json={"id":"mock-delivery"})
        context=MagicMock();context.__aenter__=AsyncMock(return_value=self.client);context.__aexit__=AsyncMock(return_value=None)
        patch.object(email_service.httpx,"AsyncClient",return_value=context).start()
        self.smtp=patch.object(email_service.aiosmtplib,"send",AsyncMock()).start()

    async def send(self,**kw):
        return await email_service.send_rose_email(to_email="recipient@example.test",sender_name="Alex",recipient_name="Maya",message="A note.",share_url=URL,**kw)

    async def test_resend_inline_cid_and_text(self):
        result=await self.send()
        self.assertTrue(result["success"])
        self.client.post.assert_awaited_once()
        self.smtp.assert_not_awaited()
        payload=self.client.post.await_args.kwargs["json"]
        self.assertEqual(payload["to"],["recipient@example.test"])
        self.assertIn("Open your 3D rose",payload["html"])
        attachment=payload["attachments"][0]
        self.assertEqual(attachment["content_id"],ART_CID)
        self.assertEqual(attachment["content_type"],"image/png")
        self.assertEqual(base64.b64decode(attachment["content"]),ART_PATH.read_bytes())
        self.assertIn(URL,payload["text"])
        self.assertNotIn("path",attachment)

    async def test_smtp_fallback_same_cid_and_localized_text(self):
        self.client.post.return_value=httpx.Response(502,json={"message":"mock fallback"})
        with patch.object(email_service,"SMTP_USER","test@example.test"),patch.object(email_service,"SMTP_PASSWORD","fake"),patch.object(email_service,"SMTP_FROM_EMAIL","gift@example.test"):
            result=await self.send(language="ta")
        self.assertTrue(result["success"]);self.smtp.assert_awaited_once()
        sent=self.smtp.await_args.args[0]
        parsed=BytesParser(policy=policy.default).parsebytes(sent.as_bytes())
        self.assertEqual(parsed.get_content_type(),"multipart/alternative")
        html=parsed.get_body(preferencelist=("html",)).get_content()
        text=parsed.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("ரோஜாவைத் திறக்கவும்",html)
        self.assertIn(URL,text)
        inline=[p for p in parsed.walk() if p.get("Content-ID")==f"<{ART_CID}>"]
        self.assertEqual(len(inline),1)
        self.assertEqual(inline[0].get_payload(decode=True),ART_PATH.read_bytes())
        self.assertEqual(inline[0].get_content_disposition(),"inline")

    async def test_missing_image_still_sends(self):
        with patch.object(email_service,"ART_PATH",Path("/nonexistent-test-rose-art.png")):
            result=await self.send()
        self.assertTrue(result["success"])
        payload=self.client.post.await_args.kwargs["json"]
        self.assertNotIn("attachments",payload)
        self.assertNotIn("cid:",payload["html"])
        self.assertIn(URL,payload["html"])

    async def test_invalid_url_does_not_call_transport(self):
        result=await email_service.send_rose_email("recipient@example.test","Alex","Maya","Note","javascript:alert(1)")
        self.assertFalse(result["success"]);self.client.post.assert_not_awaited();self.smtp.assert_not_awaited()

class DeliveryFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_paid_and_free_email_delivery_use_new_template(self):
        import asyncio, hashlib, hmac, tempfile
        import database
        import main
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(patch.stopall)
            patch.object(database,"ORDERS_FILE",Path(tmp)/"orders.json").start()
            patch.object(database,"supabase_client",None).start()
            patch.object(database,"_lock",asyncio.Lock()).start()
            patch.object(main,"FREE_ROSE_COUPON_CODE","SENDFLOWERTOYOURPARTNER99").start()
            patch.object(main,"APP_ENV","prod").start()
            patch.object(main,"RAZORPAY_MODE","prod").start()
            patch.object(main,"is_mock_key",return_value=False).start()
            patch.object(main,"RAZORPAY_KEY_SECRET","mock_secret").start()
            patch.object(email_service,"RESEND_API_KEY","mock_resend_test").start()
            patch.object(email_service,"SMTP_USER","").start()
            patch.object(email_service,"SMTP_PASSWORD","").start()
            gateway=patch.object(main,"get_razorpay_client",MagicMock()).start()
            gateway.return_value.order.create.return_value={"id":"order_paid","amount":9900,"currency":"INR"}
            gateway.return_value.payment.fetch.return_value={"id":"pay_paid","order_id":"order_paid","amount":9900,"currency":"INR","status":"captured","captured":True}
            outgoing=AsyncMock()
            outgoing.post.return_value=httpx.Response(200,json={"id":"mock-delivery"})
            context=MagicMock();context.__aenter__=AsyncMock(return_value=outgoing);context.__aexit__=AsyncMock(return_value=None)
            patch.object(email_service.httpx,"AsyncClient",return_value=context).start()
            smtp=patch.object(email_service.aiosmtplib,"send",AsyncMock()).start()
            # A regular paid gift and a time-locked coupon gift exercise
            # the actual application -> template -> Resend JSON path.
            data=dict(senderName="Alex",recipientName="Maya",message="A personal note.",deviceId="device-abc",email="recipient@example.test",delivery="email",frontendUrl="https://sendflowers.site")
            created=await main.create_payment_order(main.CreateOrderRequest(**data))
            paid=await main.verify_payment(main.VerifyPaymentRequest(**(data|dict(razorpay_order_id="order_paid",razorpay_payment_id="pay_paid",razorpay_signature=hmac.new(b"mock_secret",b"order_paid|pay_paid",hashlib.sha256).hexdigest()))))
            self.assertTrue(paid["success"])
            first=outgoing.post.await_args.kwargs["json"]
            self.assertIn("A rose, just for you.",first["html"])
            self.assertIn("A personal note.",first["html"])
            gift_current=datetime(2026,12,25,9,0,tzinfo=timezone.utc)
            locked=main.CouponRedeemRequest(**(data|dict(senderName="PRIVATE_SENDER",recipientName="PRIVATE_RECIPIENT",message="PRIVATE_MESSAGE",language="ta",code="SENDFLOWERTOYOURPARTNER99",redemptionId="test-coupon-redemption",giftOptions={"unlockAt":gift_options.canonical_timestamp(gift_current+timedelta(hours=2))})))
            with patch.object(gift_options,"now_utc",return_value=gift_current):
                free=await main.redeem_coupon(locked)
                retry=await main.redeem_coupon(locked)
            self.assertEqual(free["cardId"],retry["cardId"])
            self.assertEqual(outgoing.post.await_count,2)
            final=outgoing.post.await_args.kwargs["json"]
            for secret in ("PRIVATE_SENDER","PRIVATE_RECIPIENT","PRIVATE_MESSAGE"):
                self.assertNotIn(secret, final["subject"]+final["html"]+final["text"])
            self.assertIn("பரிசைத் திறக்கவும்",final["html"])
            self.assertIn(free["shareUrl"], final["text"])
            self.assertEqual(final["attachments"][0]["content_id"], ART_CID)
            smtp.assert_not_awaited()
