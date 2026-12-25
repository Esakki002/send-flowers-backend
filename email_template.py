"""Email-client-safe gift artwork and localized transactional copy.

The image is a static branded illustration, never the recipient's photo,
message or a screenshot of their real gift. Both delivery paths use the
same Content-ID and text fallback.
"""
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
import re

ART_CID = "sendflowers-rose-art"
ART_FILENAME = "rose-email-art.png"
ART_PATH = Path(__file__).resolve().parent / "templates" / ART_FILENAME

@dataclass(frozen=True)
class RoseEmail:
    subject: str
    html: str
    text: str

def _one_line(value: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()

def _safe_url(value: str) -> str:
    if not isinstance(value, str) or re.search(r"\s|[\x00-\x1f\x7f]", value):
        raise ValueError("Invalid gift link")
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.password is not None:
        raise ValueError("Invalid gift link")
    return value

def _paragraph(value: str) -> str:
    return escape(value.replace("\r\n", "\n").replace("\r", "\n")).replace("\n", "<br>")

def render_rose_email(sender_name: str, recipient_name: str, message: str,
                      share_url: str, language: str = "en", *, include_art: bool = True) -> RoseEmail:
    """Blank recipient is the intentionally anonymized timed-gift delivery.

    The existing gift service redacts sender, recipient, and message while
    locked. This renderer also suppresses identity in that generic layout.
    """
    url = _safe_url(share_url)
    ta = language == "ta"
    personal = bool(recipient_name.strip())
    sender = _one_line(sender_name)
    recipient = _one_line(recipient_name)
    if ta:
        subject = f"{sender} உங்களுக்கு ஒரு டிஜிட்டல் ரோஜாவை அனுப்பியுள்ளார்" if personal else "உங்களுக்காக ஒரு டிஜிட்டல் ரோஜா காத்திருக்கிறது"
        title = "உங்களுக்காக ஒரு ரோஜா" if personal else "உங்களுக்காக ஓர் ஆச்சரியம்"
        eyebrow = "உங்களுக்கான அன்புப் பரிசு"
        greeting = f"வணக்கம் {recipient}," if personal else ""
        detail = f"{sender} உங்களுக்காக ஒரு 3D டிஜிட்டல் ரோஜாவை அனுப்பியுள்ளார்." if personal else "உங்களுக்காக ஒரு பரிசு காத்திருக்கிறது. கீழே உள்ள இணைப்பைத் திறக்கவும்."
        note_label = "உங்களுக்கான அன்புச் செய்தி" if personal else "உங்கள் பரிசைப் பற்றி"
        cta = "ரோஜாவைத் திறக்கவும்" if personal else "பரிசைத் திறக்கவும்"
        fallback = "பொத்தான் வேலை செய்யவில்லை என்றால், இந்த இணைப்பைத் திறக்கவும்:"
        footer = "ஒருபோதும் வாடாத ஒரு டிஜிட்டல் ரோஜா."
        alt = "ரோஜாவும் கடித உறையும்"
    else:
        subject = f"{sender} sent you a digital rose" if personal else "A digital rose is waiting for you"
        title = "A rose, just for you." if personal else "A little surprise awaits."
        eyebrow = "A GIFT MADE FOR YOU"
        greeting = f"Hi {recipient}," if personal else ""
        detail = f"{sender} sent you a 3D digital rose." if personal else "Someone sent you a gift. Follow the link below to open it when it is ready."
        note_label = "A NOTE FOR YOU" if personal else "YOUR GIFT"
        cta = "Open your 3D rose" if personal else "Open your gift"
        fallback = "If the button doesn't work, open this link:"
        footer = "A digital rose that never wilts."
        alt = "Illustration of a rose tucked into an envelope"
    # No personal message in the subject or preheader; no user data in image.
    # HTML and header contexts are escaped separately.
    preheader = detail
    hurl = escape(url, quote=True)
    greet_html = f'<p style="margin:0 0 7px;font-size:16px;font-weight:bold;color:#41242e;line-height:1.5;">{escape(greeting)}</p>' if greeting else ""
    text_parts = [subject, greeting, detail, f"{note_label}:\n{message}", f"{cta}:\n{url}", f"SendFlowers\n{footer}"]
    plain_text = "\n\n".join(p for p in text_parts if p)
    art_html = f'''<tr><td align="center" style="padding:20px 22px 0;">
<img src="cid:{ART_CID}" width="514" alt="{escape(alt, quote=True)}" style="display:block;border:0;width:100%;max-width:514px;height:auto;border-radius:14px;color:#8c2d49;font-size:14px;">
</td></tr>''' if include_art else ""
    html = f'''<!DOCTYPE html>
<html lang="{'ta' if ta else 'en'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>{escape(subject)}</title>
</head>
<body style="margin:0;padding:0;background-color:#fbf2ed;color:#41242e;font-family:Arial,Helvetica,'Noto Sans Tamil',sans-serif;">
<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;mso-hide:all;">{escape(preheader)}</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" bgcolor="#fbf2ed" style="background-color:#fbf2ed;width:100%;">
<tr><td align="center" style="padding:24px 12px;">
<!--[if mso]><table role="presentation" width="560" align="center" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" bgcolor="#fffdfb" style="width:100%;max-width:560px;background-color:#fffdfb;border:1px solid #e8d8d2;border-radius:20px;">
<tr><td bgcolor="#fffdfb" align="center" style="padding:21px 20px 17px;border-bottom:1px solid #eee0da;border-radius:20px 20px 0 0;">
<span style="font-family:Georgia,'Times New Roman','Noto Sans Tamil',serif;font-size:25px;font-weight:bold;color:#8c2d49;letter-spacing:-.5px;">SendFlowers</span>
</td></tr>
{art_html}
<tr><td align="center" style="padding:24px 23px 19px;">
<p style="margin:0 0 10px;font-size:11px;font-weight:bold;letter-spacing:1.6px;color:#93616a;line-height:1.5;">{escape(eyebrow)}</p>
<h1 style="margin:0 0 17px;font-family:Georgia,'Times New Roman','Noto Sans Tamil',serif;font-size:30px;line-height:1.25;font-weight:normal;color:#4b2734;">{escape(title)}</h1>
{greet_html}
<p style="margin:0;font-size:16px;line-height:1.65;color:#6e4c56;overflow-wrap:anywhere;">{escape(detail)}</p>
</td></tr>
<tr><td style="padding:0 22px 22px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#faf1ed" style="width:100%;background-color:#faf1ed;border:1px solid #ebdbd2;border-left:3px solid #ab566b;border-radius:10px;">
<tr><td style="padding:16px 17px;">
<p style="margin:0 0 9px;font-size:11px;font-weight:bold;letter-spacing:1.2px;color:#986475;line-height:1.5;">{escape(note_label)}</p>
<p style="margin:0;font-size:16px;line-height:1.65;color:#50333c;overflow-wrap:anywhere;word-break:break-word;">{_paragraph(message)}</p>
</td></tr></table>
</td></tr>
<tr><td align="center" style="padding:0 22px 26px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:352px;">
<tr><td align="center" bgcolor="#8c2d49" style="background-color:#8c2d49;border:1px solid #8c2d49;border-radius:10px;mso-padding-alt:15px 12px;">
<a href="{hurl}" target="_blank" rel="noopener noreferrer" style="display:block;padding:15px 12px;mso-padding-alt:0;color:#ffffff;font-size:16px;font-weight:bold;text-decoration:none;line-height:1.5;">{escape(cta)} <span aria-hidden="true">&#8594;</span></a>
</td></tr>
</table>
<p style="margin:19px 0 5px;font-size:12px;line-height:1.5;color:#795b65;">{escape(fallback)}</p>
<a href="{hurl}" style="color:#8c2d49;font-size:12px;line-height:1.5;text-decoration:underline;overflow-wrap:anywhere;word-break:break-all;">{hurl}</a>
</td></tr>
<tr><td align="center" bgcolor="#f7ebe5" style="background-color:#f7ebe5;border-top:1px solid #ead8d1;border-radius:0 0 20px 20px;padding:18px 20px;">
<p style="margin:0 0 4px;font-size:13px;font-weight:bold;color:#8c2d49;">SendFlowers</p>
<p style="margin:0;font-size:12px;line-height:1.55;color:#795b65;">{escape(footer)}</p>
</td></tr>
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr></table>
</body></html>'''
    return RoseEmail(subject=subject, html=html, text=plain_text)

def generate_rose_email_html(sender_name: str, recipient_name: str, message: str,
                             share_url: str, language: str = "en") -> str:
    return render_rose_email(sender_name, recipient_name, message, share_url, language).html
