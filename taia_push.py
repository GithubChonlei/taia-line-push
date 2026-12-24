import os
import sys
import logging
import imaplib
import email
import time
import re
from email.header import decode_header, make_header
from datetime import datetime, timezone, timedelta
import requests

GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASS = os.environ.get("GMAIL_APP_PASS")
WORKER_URL = os.environ.get("WORKER_URL")
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "12"))
RETRY_DELAY = int(os.environ.get("RETRY_DELAY", "300"))
BKK_TZ = timezone(timedelta(hours=7))

STATE_FILE = ".last_taia_push"
SUBJECT_TAG = "[TAIA-REPORT]"


def create_logger():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    return logging.getLogger("TAIA")


def connect_imap():
    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    mail.login(GMAIL_USER, GMAIL_APP_PASS)
    return mail


def decode_subject(raw):
    try:
        return str(make_header(decode_header(raw or "")))
    except Exception:
        return raw or ""


def find_latest_report(mail):
    """Return the newest mail whose decoded Subject contains [TAIA-REPORT].

    NOTE: do NOT use IMAP 'SUBJECT "[TAIA-REPORT]"'. Gmail treats [ ] as its own
    search syntax, which silently drops the filter and returns unrelated mail.
    """
    mail.select("inbox")
    now = datetime.now(BKK_TZ)
    search_date = (now - timedelta(hours=26)).strftime('%d-%b-%Y')
    status, data = mail.search(None, f'(SINCE "{search_date}")')
    if status != "OK" or not data[0]:
        return None

    candidates = []
    for msg_id in data[0].split():
        try:
            status, hdr = mail.fetch(
                msg_id, "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE MESSAGE-ID)])"
            )
            if status != "OK" or not hdr or not hdr[0]:
                continue
            raw = hdr[0][1].decode("utf-8", errors="replace")
        except Exception:
            continue
        msg = email.message_from_string(raw)
        subj = decode_subject(msg.get("Subject", ""))
        if SUBJECT_TAG in subj:
            candidates.append({
                "id": msg_id,
                "subject": subj,
                "date": msg.get("Date", ""),
                "message_id": (msg.get("Message-ID", "") or "").strip(),
            })

    if not candidates:
        return None
    return candidates[-1]


def fetch_email_html(mail, msg_id):
    status, data = mail.fetch(msg_id, "(RFC822)")
    if status != "OK":
        return ""
    raw = data[0][1]
    msg = email.message_from_bytes(raw)
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            return part.get_payload(decode=True).decode("utf-8", errors="replace")
    return ""


def load_last_pushed():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def save_last_pushed(message_id):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(message_id)


def main():
    logger = create_logger()
    logger.info("TAIA Push Started")

    if not WORKER_URL:
        logger.error("WORKER_URL not configured")
        sys.exit(1)

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            mail = connect_imap()
            found = find_latest_report(mail)

            if not found:
                logger.warning(
                    f"Attempt {attempt}/{MAX_RETRIES}: no {SUBJECT_TAG} mail in last 26h"
                )
                mail.logout()
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY)
                continue

            logger.info(f"Found: {found['subject']} | {found['date']}")

            last = load_last_pushed()
            if found["message_id"] and found["message_id"] == last:
                logger.info(f"Already pushed ({last}), skip")
                mail.logout()
                sys.exit(0)

            html = fetch_email_html(mail, found["id"])
            mail.logout()

            if not html:
                logger.warning("No HTML content in email")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY)
                continue

            urls = re.findall(r'https://[^\s"<>\']+', html)
            if not urls:
                logger.warning("No URL found in email")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY)
                continue

            payload = {
                "pdf_url": urls[0],
                "html_url": urls[1] if len(urls) > 1 else "",
                "title": "TAIA Farmer Daily",
                "subtitle": "รายงานเกษตรรายวัน",
            }
            r = requests.post(WORKER_URL + "/pdf", json=payload, timeout=15)
            logger.info(f"Sent to LINE: {r.status_code}, PDF: {urls[0]}")

            if r.status_code == 200:
                save_last_pushed(found["message_id"])
                logger.info(f"State saved: {found['message_id']}")

            sys.exit(0)

        except Exception as e:
            logger.warning(f"Attempt {attempt}/{MAX_RETRIES} failed: {e}")
            if attempt < MAX_RETRIES:
                logger.info(f"Retry in {RETRY_DELAY}s...")
                time.sleep(RETRY_DELAY)

    logger.error("Report not found after all retries")
    sys.exit(1)


if __name__ == "__main__":
    main()
