#!/usr/bin/env python3
"""
Daily email digest for the government website change detector.

Run after check.py. Reads what changed, keeps only entries that are new
since the last digest, and mails a plain, readable summary.

    python send_digest.py              # send the digest
    python send_digest.py --dry-run    # print it, write preview.html, send nothing
    python send_digest.py --test       # send a one-line delivery test
    python send_digest.py --since-hours 72   # widen the window

Credentials come from config.yaml, overridden by MAIL_USERNAME /
MAIL_PASSWORD / MAIL_TO environment variables if those are set.
"""

import argparse
import json
import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from pathlib import Path

import yaml

ROOT = Path(__file__).parent
DATA_DIR = ROOT / "docs" / "data"
CHANGES_PATH = DATA_DIR / "changes.json"
STATUS_PATH = DATA_DIR / "status.json"
SENT_PATH = DATA_DIR / "last_email.json"
PREVIEW_PATH = ROOT / "preview_email.html"

IST = timezone(timedelta(hours=5, minutes=30))
UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config() -> dict:
    cfg = {}
    try:
        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        print("config.yaml missing — using environment variables only")

    email_cfg = cfg.get("email", {}) or {}
    email_cfg["username"] = os.environ.get("MAIL_USERNAME") or email_cfg.get("username", "")
    email_cfg["app_password"] = (
        os.environ.get("MAIL_PASSWORD") or email_cfg.get("app_password", "")
    ).replace(" ", "")
    if os.environ.get("MAIL_TO"):
        email_cfg["to"] = [
            a.strip() for a in os.environ["MAIL_TO"].split(",") if a.strip()
        ]
    email_cfg.setdefault("host", "smtp.gmail.com")
    email_cfg.setdefault("port", 465)
    email_cfg.setdefault("from_name", "Govt Watch")
    email_cfg.setdefault("subject_prefix", "[Govt watch]")
    email_cfg.setdefault("max_lookback_hours", 26)
    cfg["email"] = email_cfg
    cfg.setdefault("site", {})
    return cfg


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


# --------------------------------------------------------------------------
# Selecting what to report
# --------------------------------------------------------------------------

def parse_utc(ts: str) -> datetime:
    return datetime.strptime(ts, UTC_FMT).replace(tzinfo=timezone.utc)


def select_changes(changes: list, since: datetime) -> list:
    picked = []
    for c in changes:
        try:
            if parse_utc(c["time"]) >= since:
                picked.append(c)
        except Exception:
            continue
    return picked


def group_by_site(changes: list) -> list:
    """[(site_name, site_url, tier, [entries])] — core sites first."""
    groups = {}
    for c in changes:
        key = c["site"]
        groups.setdefault(key, {"site": key, "url": c.get("url", ""),
                                "tier": c.get("tier", "broad"), "entries": []})
        groups[key]["entries"].append(c)
    out = list(groups.values())
    out.sort(key=lambda g: (g["tier"] != "core", g["site"].lower()))
    return out


def item_lines(entry: dict) -> list:
    """Flatten one change entry into (label, url, kind) tuples, links first."""
    items = []
    seen = set()
    for l in entry.get("new_links", []):
        label = (l.get("text") or "").strip() or l["url"]
        if label in seen:
            continue
        seen.add(label)
        items.append((label, l["url"], "link"))
    link_labels = {i[0].lower() for i in items}
    for ln in entry.get("added_lines", []):
        if ln.lower() in link_labels:
            continue
        items.append((ln, "", "text"))
    return items


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def ist_stamp(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%a, %d %b %Y, %I:%M %p IST")


def build_digest(changes: list, status: dict, run_time: datetime,
                 cfg: dict, wide: bool = False) -> dict:
    groups = group_by_site(changes)
    checked = len(status)
    broken = [s for s in status.values() if s.get("ok") is False]
    total_items = sum(len(item_lines(e)) for c in changes for e in [c])
    site_count = len(groups)

    day = run_time.astimezone(IST).strftime("%d %b %Y")
    if changes:
        subject = (f"{cfg['email']['subject_prefix']} {total_items} update"
                   f"{'s' if total_items != 1 else ''} across {site_count} "
                   f"govt site{'s' if site_count != 1 else ''} — {day}")
    else:
        subject = f"{cfg['email']['subject_prefix']} quiet day — {day}"

    # ---------------- plain text ----------------
    txt = []
    txt.append(f"Govt website watch — {ist_stamp(run_time)}")
    txt.append(f"{checked} central government sites checked, "
               f"{len(broken)} unreachable.")
    txt.append("")
    if not changes:
        txt.append("Nothing on the MediaNama beat changed since the last run.")
        txt.append("")
    for g in groups:
        tag = "core beat" if g["tier"] == "core" else "beat match"
        txt.append(f"== {g['site']} ({tag})")
        txt.append(f"   {g['url']}")
        for entry in g["entries"]:
            for label, url, kind in item_lines(entry):
                marker = "-" if kind == "link" else "~"
                txt.append(f"   {marker} {label}")
                if url:
                    txt.append(f"     {url}")
        txt.append("")
    if broken:
        txt.append("Could not be checked this run:")
        for s in broken[:20]:
            txt.append(f"  - {s['name']}: {(s.get('error') or 'failed')[:90]}")
        if len(broken) > 20:
            txt.append(f"  …and {len(broken) - 20} more")
        txt.append("")
    dashboard = cfg.get("site", {}).get("dashboard_url")
    if dashboard:
        txt.append(f"Dashboard: {dashboard}")
    txt.append("Sent daily at 5:00 AM IST by site-change-flagger.")
    text = "\n".join(txt)

    # ---------------- html ----------------
    def esc(s: str) -> str:
        return (s.replace("&", "&amp;").replace("<", "&lt;")
                 .replace(">", "&gt;").replace('"', "&quot;"))

    blocks = []
    for g in groups:
        rows = []
        for entry in g["entries"]:
            for label, url, kind in item_lines(entry):
                if url:
                    body = (f'<a href="{esc(url)}" style="color:#1a4fa0;'
                            f'text-decoration:none">{esc(label)}</a>')
                else:
                    body = esc(label)
                rows.append(
                    '<tr><td style="padding:6px 0 6px 14px;border-left:2px solid '
                    f'#dfe3e8;font-size:14px;line-height:1.45;color:#1a1a1a">{body}</td></tr>'
                )
        tag = "core beat" if g["tier"] == "core" else "beat match"
        tag_colour = "#0b6b2f" if g["tier"] == "core" else "#6b5200"
        tag_bg = "#e8f5ec" if g["tier"] == "core" else "#fdf3d8"
        blocks.append(
            '<div style="margin:0 0 26px">'
            f'<div style="font-size:15px;font-weight:600;color:#111">'
            f'<a href="{esc(g["url"])}" style="color:#111;text-decoration:none">'
            f'{esc(g["site"])}</a>'
            f'<span style="font-size:11px;font-weight:600;color:{tag_colour};'
            f'background:{tag_bg};border-radius:4px;padding:2px 6px;'
            f'margin-left:8px;vertical-align:middle">{tag}</span></div>'
            f'<table role="presentation" cellpadding="0" cellspacing="0" '
            f'width="100%" style="margin-top:7px">{"".join(rows)}</table>'
            '</div>'
        )

    if changes:
        inner = "".join(blocks)
    else:
        inner = ('<p style="font-size:14px;color:#4a4a4a;margin:0 0 8px">'
                 'Nothing on the MediaNama beat changed since the last run.</p>'
                 '<p style="font-size:13px;color:#777;margin:0">'
                 'The watcher still runs every morning — this is a quiet day, '
                 'not a failure.</p>')

    broken_html = ""
    if broken:
        names = "".join(
            f'<li style="margin:2px 0">{esc(s["name"])} — '
            f'{esc((s.get("error") or "failed")[:80])}</li>'
            for s in broken[:20]
        )
        broken_html = (
            '<div style="margin-top:28px;padding-top:16px;border-top:1px solid #e6e6e6">'
            f'<div style="font-size:12px;font-weight:600;color:#8a4b00;'
            f'margin-bottom:6px">Could not be checked ({len(broken)})</div>'
            f'<ul style="margin:0;padding-left:18px;font-size:12px;color:#666">'
            f'{names}</ul></div>'
        )

    dashboard = cfg.get("site", {}).get("dashboard_url")
    footer_link = (f' · <a href="{esc(dashboard)}" style="color:#666">dashboard</a>'
                   if dashboard else "")

    html_doc = f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#f6f6f4">
<div style="max-width:640px;margin:0 auto;padding:26px 20px 34px;background:#ffffff;
 font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif">
  <div style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;
   color:#8a8a8a;margin-bottom:6px">Govt website watch</div>
  <h1 style="font-size:19px;font-weight:600;color:#111;margin:0 0 6px">
   {ist_stamp(run_time)}</h1>
  <p style="font-size:13px;color:#555;margin:0 0 24px">
   {checked} central government sites checked · {len(broken)} unreachable ·
   beat: MediaNama tech policy
  </p>
  {inner}
  {broken_html}
  <div style="margin-top:30px;font-size:11px;color:#8a8a8a;line-height:1.6">
   Daily at 5:00 AM IST · site-change-flagger
   {footer_link}
  </div>
</div></body></html>"""

    return {"subject": subject, "text": text, "html": html_doc}


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------

def send(subject: str, text: str, html_doc: str, cfg: dict) -> None:
    ec = cfg["email"]
    if not ec.get("enabled", True):
        print("Email disabled in config.yaml — nothing sent.")
        return
    username = ec.get("username")
    password = ec.get("app_password", "").replace(" ", "")
    to = ec.get("to") or []
    if not username or not password:
        raise SystemExit("No MAIL_USERNAME / MAIL_PASSWORD available — cannot send.")
    if not to:
        raise SystemExit("No recipient configured in config.yaml email.to")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((ec.get("from_name", "Govt Watch"), username))
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(text)
    msg.add_alternative(html_doc, subtype="html")

    host = ec.get("host", "smtp.gmail.com")
    port = int(ec.get("port", 465))
    try:
        with smtplib.SMTP_SSL(host, port, timeout=45) as s:
            s.login(username, password)
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        print(f"SSL send on {host}:{port} failed ({e}); trying STARTTLS on 587")
        with smtplib.SMTP(host, 587, timeout=45) as s:
            s.starttls()
            s.login(username, password)
            s.send_message(msg)
    print(f"Sent to {', '.join(to)} — {subject}")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description="Email the daily govt-watch digest")
    ap.add_argument("--dry-run", action="store_true", help="print, don't send")
    ap.add_argument("--test", action="store_true", help="send a delivery test")
    ap.add_argument("--since-hours", type=int, default=None)
    args = ap.parse_args(argv)

    cfg = load_config()
    now = datetime.now(timezone.utc)

    if args.test:
        subject = f"{cfg['email']['subject_prefix']} delivery test"
        body = ("This is a delivery test from site-change-flagger.\n\n"
                "If you can read this, the daily 5 AM digest will reach you.")
        html_doc = (f'<p style="font-family:sans-serif">This is a delivery test '
                    f'from <b>site-change-flagger</b>.<br>If you can read this, '
                    f'the daily 5 AM digest will reach you.</p>')
        if args.dry_run:
            print(subject, "\n\n", body)
            return 0
        send(subject, body, html_doc, cfg)
        return 0

    changes = load_json(CHANGES_PATH, [])
    status = load_json(STATUS_PATH, {})
    sent = load_json(SENT_PATH, {})

    lookback = args.since_hours or int(cfg["email"].get("max_lookback_hours", 26))
    since = now - timedelta(hours=lookback)
    if sent.get("last_change_time"):
        try:
            since = max(since, parse_utc(sent["last_change_time"]))
        except Exception:
            pass

    picked = select_changes(changes, since)
    digest = build_digest(picked, status, now, cfg,
                          wide=bool(args.since_hours))

    if args.dry_run:
        PREVIEW_PATH.write_text(digest["html"], encoding="utf-8")
        print(digest["subject"])
        print("-" * 60)
        print(digest["text"])
        print("-" * 60)
        print(f"HTML preview: {PREVIEW_PATH}")
        return 0

    send(digest["subject"], digest["text"], digest["html"], cfg)

    newest = max((c["time"] for c in picked), default=None)
    if newest:
        sent["last_change_time"] = newest
    sent["last_sent_at"] = now.strftime(UTC_FMT)
    sent["last_count"] = len(picked)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SENT_PATH.write_text(json.dumps(sent, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
