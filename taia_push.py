import os
import sys
import logging
import imaplib
import email
import time
import re
import subprocess
from email.header import decode_header, make_header
from datetime import datetime, timezone, timedelta
import requests

GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASS = os.environ.get("GMAIL_APP_PASS")
WORKER_URL = os.environ.get("WORKER_URL")
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "12"))
RETRY_DELAY = int(os.environ.get("RETRY_DELAY", "300"))
REPO = os.environ.get("GITHUB_REPOSITORY", "GithubChonlei/taia-line-push")
BKK_TZ = timezone(timedelta(hours=7))

STATE_FILE = ".last_taia_push"
SUBJECT_TAG = "[TAIA-REPORT]"
PDF_DIR = "pdf"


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


def get_pdf_attachment(mail, msg_id):
    """Download the first PDF attachment. Returns (filename, bytes) or (None, None)."""
    status, data = mail.fetch(msg_id, "(RFC822)")
    if status != "OK" or not data or not data[0]:
        return None, None
    raw = data[0][1]
    msg = email.message_from_bytes(raw)
    for part in msg.walk():
        fn = part.get_filename()
        if not fn:
            continue
        try:
            fn = str(make_header(decode_header(fn)))
        except Exception:
            pass
        if not fn.lower().endswith(".pdf"):
            continue
        payload = part.get_payload(decode=True)
        if payload:
            return fn, payload
    return None, None


def load_last_pushed():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def save_last_pushed(message_id):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(message_id)


def _git(args, check=False):
    return subprocess.run(
        ["git"] + args, capture_output=True, text=True, check=check
    )


def publish_pdf(pdf_name, pdf_bytes):
    """Commit the PDF into the repo and return its public Pages URL."""
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', pdf_name)
    os.makedirs(PDF_DIR, exist_ok=True)
    path = os.path.join(PDF_DIR, safe_name)
    with open(path, "wb") as f:
        f.write(pdf_bytes)

    _git(["config", "user.name", "github-actions[bot]"])
    _git(["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    _git(["add", path])

    c = _git(["commit", "-m", f"chore: add {safe_name}"])
    out = (c.stdout or "") + (c.stderr or "")
    if c.returncode != 0 and "nothing to commit" not in out:
        raise RuntimeError(f"git commit failed: {out.strip()[:300]}")

    p = _git(["push"])
    if p.returncode != 0:
        _git(["pull", "--rebase", "origin", "main"])
        p = _git(["push"])
        if p.returncode != 0:
            raise RuntimeError(f"git push failed: {((p.stdout or '') + (p.stderr or '')).strip()[:300]}")

    owner, name = REPO.split("/")
    return f"https://{owner.lower()}.github.io/{name}/{path}"


def wait_public(url, tries=30, delay=10):
    for i in range(tries):
        try:
            r = requests.head(url, timeout=10, allow_redirects=True)
            if r.status_code == 200:
                return True
            logging.info(f"page check {i + 1}/{tries}: {r.status_code}")
        except Exception as e:
            logging.info(f"page check {i + 1}/{tries}: {e}")
        time.sleep(delay)
    return False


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

            pdf_name, pdf_bytes = get_pdf_attachment(mail, found["id"])
            mail.logout()

            if not pdf_bytes:
                logger.warning("No PDF attachment in email")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY)
                continue

            logger.info(f"PDF attachment: {pdf_name} ({len(pdf_bytes)} bytes)")

            pdf_url = publish_pdf(pdf_name, pdf_bytes)
            logger.info(f"PDF published: {pdf_url}")

            if not wait_public(pdf_url):
                raise RuntimeError("PDF page not reachable yet")

            payload = {
                "pdf_url": pdf_url,
                "html_url": pdf_url,
                "title": "TAIA Farmer Daily",
                "subtitle": "รายงานเกษตรรายวัน",
            }
            r = requests.post(WORKER_URL + "/pdf", json=payload, timeout=20)
            body = (r.text or "").strip()
            logger.info(f"Worker reply: {r.status_code} | {body[:200]}")

            # The Worker always answers 200 even when LINE rejects the message.
            # Keep the body for diagnosis, but never gate on it: a wrong guess
            # makes the retry loop push the same card again every cycle.
            if r.status_code == 200:
                save_last_pushed(found["message_id"])
                logger.info(f"State saved: {found['message_id']}")
                sys.exit(0)

        except Exception as e:
            logger.warning(f"Attempt {attempt}/{MAX_RETRIES} failed: {e}")

        if attempt < MAX_RETRIES:
            logger.info(f"Retry in {RETRY_DELAY}s...")
            time.sleep(RETRY_DELAY)

    logger.error("Push failed after all retries")
    sys.exit(1)


if __name__ == "__main__":
    main()
