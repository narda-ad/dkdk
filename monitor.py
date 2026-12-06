"""Puffing Billy availability monitor.

Runs once in GitHub Actions (``python monitor.py --once``) or loops locally.
Secrets are read from environment variables: NTFY_TOPIC, SMTP_USER, SMTP_PASS,
and NOTIFY_EMAIL.
"""
import argparse
import json
import logging
import os
import platform
import random
import re
import smtplib
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

BASE = Path(__file__).parent
STATE_FILE = BASE / "last_notified.json"
CAL = "#datetimepicker-1"
IN_CI = bool(os.environ.get("CI"))

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(BASE / "monitor.log", encoding="utf-8")])
log = logging.getLogger("monitor")


class BookingFlowError(Exception):
    pass


def load_config() -> dict:
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    cfg.setdefault("smtp", {})
    if os.environ.get("NTFY_TOPIC"):
        cfg["ntfy_topic"] = os.environ["NTFY_TOPIC"].strip()
    if os.environ.get("SMTP_USER"):
        cfg["smtp"]["username"] = os.environ["SMTP_USER"]
    if os.environ.get("SMTP_PASS"):
        cfg["smtp"]["password"] = os.environ["SMTP_PASS"]
    if os.environ.get("NOTIFY_EMAIL"):
        cfg["notify_email"] = os.environ["NOTIFY_EMAIL"]
    cfg["smtp"].setdefault("host", "smtp.gmail.com")
    cfg["smtp"].setdefault("port", 465)
    return cfg


def email_configured(cfg: dict) -> bool:
    smtp = cfg["smtp"]
    return bool(smtp.get("username") and smtp.get("password") and cfg.get("notify_email"))


def send_email(cfg: dict, subject: str, html: str, shot: Path | None = None) -> None:
    smtp = cfg["smtp"]
    msg = MIMEMultipart()
    msg["Subject"], msg["From"], msg["To"] = subject, smtp["username"], cfg["notify_email"]
    msg.attach(MIMEText(html, "html", "utf-8"))
    if shot and shot.exists():
        msg.attach(MIMEImage(shot.read_bytes(), name=shot.name))
    if smtp["port"] == 465:
        server = smtplib.SMTP_SSL(smtp["host"], smtp["port"], timeout=30)
    else:
        server = smtplib.SMTP(smtp["host"], smtp["port"], timeout=30)
        server.starttls()
    with server:
        server.login(smtp["username"], smtp["password"].replace(" ", ""))
        server.sendmail(smtp["username"], [cfg["notify_email"]], msg.as_string())
    log.info("Email notification sent")


def send_ntfy(topic: str, title: str, message: str, url: str) -> None:
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=message.encode(),
        headers={"Title": title, "Priority": "high", "Tags": "steam_locomotive", "Click": url}, method="POST")
    urllib.request.urlopen(req, timeout=15).read()
    log.info("ntfy notification sent")


def send_desktop_notification(subject: str, message: str) -> None:
    if IN_CI:
        return
    def show():
        if platform.system() == "Windows":
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message, subject, 0x40 | 0x40000)
        else:
            print(f"*** {subject}\n{message}")
    threading.Thread(target=show, daemon=True).start()


def notify_all(cfg: dict, subject: str, text: str, html: str, shot: Path) -> bool:
    delivered = False
    if cfg.get("ntfy_topic"):
        try:
            send_ntfy(cfg["ntfy_topic"], subject, text, cfg["url"])
            delivered = True
        except Exception:
            log.exception("ntfy notification failed")
    if email_configured(cfg):
        try:
            send_email(cfg, subject, html, shot)
            delivered = True
        except Exception:
            log.exception("email notification failed")
    if not delivered:
        log.error("No notification channel succeeded")
    return delivered


def add_tickets(page: Page, tickets: dict) -> None:
    for label, qty in tickets.items():
        for _ in range(qty):
            card = page.locator(".card-fare").filter(has=page.locator("strong", has_text=re.compile(rf"^\s*{re.escape(label)}")))
            if card.count() == 0:
                raise BookingFlowError(f"No fare row starting with {label!r}")
            card.first.locator("button.plus").click()
            page.wait_for_timeout(900)
    page.wait_for_selector(".continue-button a:not(.btn--disabled)", timeout=10000)


def shown_month(page: Page) -> datetime:
    text = page.locator(f"{CAL} .datepicker-days th.picker-switch").first.inner_text().strip()
    return datetime.strptime(text, "%B %Y")


def goto_month(page: Page, target: datetime) -> None:
    for _ in range(14):
        cur = shown_month(page)
        diff = (target.year - cur.year) * 12 + target.month - cur.month
        if diff == 0:
            break
        direction = "next" if diff > 0 else "prev"
        btn = page.locator(f"{CAL} .datepicker-days th.{direction}").first
        if "disabled" in (btn.get_attribute("class") or ""):
            raise BookingFlowError(f"Calendar cannot go {direction} to {target:%B %Y}")
        btn.click()
        page.wait_for_timeout(1500)
    else:
        raise BookingFlowError(f"Could not navigate calendar to {target:%B %Y}")
    page.wait_for_selector(f"{CAL} td.day[title]", timeout=15000)


def check_date(page: Page, date_str: str) -> tuple[bool, list[str]]:
    day = datetime.strptime(date_str, "%Y-%m-%d")
    goto_month(page, day)
    cell = page.locator(f"{CAL} td.day:not(.old):not(.new)[data-day='{day:%d/%m/%Y}']").first
    if cell.count() == 0:
        log.warning("Calendar cell for %s not found", date_str)
        return False, []
    classes = (cell.get_attribute("class") or "").split()
    title = cell.get_attribute("title") or ""
    available = title == "Available" and "disabled" not in classes
    routes = cell.locator(".detailedAvailability__Swatch").evaluate_all("els => els.map(e => e.getAttribute('tooltip'))")
    log.info("Checked %s -> available=%s title=%r routes=%s", date_str, available, title, routes)
    return available, routes


def check_availability(cfg: dict, headed: bool = False) -> tuple[dict, Path]:
    shot = BASE / "last_check.png"
    dates = [d for d in sorted(cfg["dates"]) if datetime.strptime(d, "%Y-%m-%d").date() >= datetime.now().date()]
    if not dates:
        raise BookingFlowError("All configured dates are in the past")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=cfg.get("headless", True) and not headed)
        page = browser.new_page(viewport={"width": 1280, "height": 1100})
        try:
            page.goto(cfg["url"], wait_until="domcontentloaded", timeout=45000)
            add_tickets(page, cfg["tickets"])
            page.locator(".continue-button a").first.click()
            page.wait_for_selector(f"{CAL} td.day", timeout=20000)
            found = {}
            for date_str in dates:
                ok, routes = check_date(page, date_str)
                if ok:
                    found[date_str] = routes
            page.screenshot(path=str(shot))
            return found, shot
        except Exception:
            page.screenshot(path=str(BASE / "debug_error.png"))
            raise
        finally:
            browser.close()


def in_cooldown(cfg: dict, dates: list[str]) -> bool:
    if not STATE_FILE.exists():
        return False
    try:
        state = json.loads(STATE_FILE.read_text())
        return sorted(state["dates"]) == sorted(dates) and datetime.now() - datetime.fromisoformat(state["time"]) < timedelta(minutes=cfg["renotify_cooldown_min"])
    except Exception:
        return False


def run_once(cfg: dict, headed: bool = False) -> None:
    found, shot = check_availability(cfg, headed)
    if not found:
        log.info("No availability for %s", cfg["dates"])
        return
    dates = sorted(found)
    subject = f"Puffing Billy tickets available: {', '.join(dates)}"
    send_desktop_notification(subject, subject + "\n" + cfg["url"])
    if in_cooldown(cfg, dates):
        log.info("Availability found but still within re-notify cooldown")
        return
    lines = [f"{d}: {', '.join(found[d]) or 'see site'}" for d in dates]
    text = "\n".join(lines) + "\nTap to open the booking page."
    html = f"<p>{subject}</p><ul>{''.join(f'<li>{line}</li>' for line in lines)}</ul><p><a href='{cfg['url']}'>Book now</a></p>"
    if notify_all(cfg, subject, text, html, shot):
        STATE_FILE.write_text(json.dumps({"time": datetime.now().isoformat(), "dates": dates}))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    if args.test_notify:
        ok = notify_all(cfg, "Puffing Billy monitor test", "Notification setup works.", "<p>Notification setup works.</p>", BASE / "last_check.png")
        raise SystemExit(0 if ok else 1)
    while True:
        try:
            run_once(cfg, args.headed)
        except Exception:
            log.exception("Check failed (see debug_error.png)")
            if args.once:
                raise SystemExit(1)
        if args.once:
            return
        time.sleep(random.randint(cfg["check_interval_min_sec"], cfg["check_interval_max_sec"]))


if __name__ == "__main__":
    main()
