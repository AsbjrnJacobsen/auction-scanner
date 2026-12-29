import logging
import smtplib
import ssl
from email.mime.text import MIMEText

from app.config import SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM, ALERT_EMAIL_TO

log = logging.getLogger("notifier")


def send_email(subject: str, body: str) -> bool:
    """True only when the mail was actually handed to the SMTP server."""
    if not SMTP_HOST or not ALERT_EMAIL_TO:
        log.warning("SMTP not configured - skipping email: %s", subject)
        return False
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM
    msg["To"] = ALERT_EMAIL_TO
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            # Without a context, Python does not check who the server is.
            server.starttls(context=ssl.create_default_context())
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_FROM, [ALERT_EMAIL_TO], msg.as_string())
        log.info("Sent email: %s", subject)
        return True
    except Exception as e:
        log.error("Failed to send email '%s': %s", subject, e)
        return False


def deal_alert(item: dict) -> bool:
    subject = f"[Auction scanner] Good deal: {item['title']} ({item['deal_score']:.1f}x)"
    body = (
        f"{item['title']}\n"
        f"Auction house: {item['site_name']}\n"
        f"Current bid: {item['current_bid']} {item['currency']}\n"
        f"Estimated total value: {item['estimated_total_value']} DKK "
        f"(deal score {item['deal_score']:.2f}x)\n"
        f"Closes: {item['closing_at']}\n"
        f"Location: {item['location']}\n\n"
        f"Reasoning: {item['valuation_reasoning']}\n\n"
        f"Link: {item['url']}\n"
    )
    return send_email(subject, body)


def closing_soon_alert(item: dict) -> bool:
    subject = f"[Auction scanner] Closing soon: {item['title']}"
    body = (
        f"{item['title']} closes soon and is still a good deal "
        f"({item['deal_score']:.2f}x).\n\n"
        f"Current bid: {item['current_bid']} {item['currency']}\n"
        f"Closes: {item['closing_at']}\n"
        f"Link: {item['url']}\n"
    )
    return send_email(subject, body)
