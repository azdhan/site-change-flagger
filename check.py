#!/usr/bin/env python3
"""
Govt website change detector — MediaNama beat edition.

For every site in sites.yaml:
  1. Fetch the page. Static HTTP first; if the page is JavaScript-rendered
     (Next.js govt portals etc.) fall back to headless Chromium.
  2. Extract visible text + every hyperlink.
  3. Compare against the site's MEMORY of everything ever seen there
     (not just the previous fetch — this makes bilingual sites,
     rotating banners and lazy-loaded sections false-alarm-proof).
     Anything the memory has never seen is NEW.
  4. Filter: tier "core" sites report everything; tier "broad" sites
     report only new items that match a keyword in beat.yaml.
  5. Record additions in docs/data/changes.json (dashboard),
     docs/feed.xml (RSS) and alert.txt (daily email body).

Removals are not tracked. A line vanishing from a page is never news.

Designed to run daily inside GitHub Actions; also runs locally:

    python check.py                 # full run over every site
    python check.py --site meity    # only sites whose slug/name matches
    python check.py --limit 5       # quick smoke test

Email is sent by send_digest.py (called by the workflow), not here.
"""

import argparse
import hashlib
import html
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urldefrag

import requests
import urllib3
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
SNAP_DIR = ROOT / "snapshots"
DATA_DIR = ROOT / "docs" / "data"
FEED_PATH = ROOT / "docs" / "feed.xml"
ALERT_PATH = ROOT / "alert.txt"

MAX_CHANGELOG_ENTRIES = 3000   # keep the JSON changelog from growing forever
MAX_ADDED_LINES = 25           # preview lines stored per change
MAX_NEW_LINKS = 40             # links stored per change
FEED_ENTRIES = 100
MEMORY_MAX_ITEMS = 8000        # forget the coldest lines once a site grows past this
SITE_TIMEOUT_SECONDS = 240     # hard ceiling per site; a hung portal never stalls the run
WORKERS = 6                    # sites fetched in parallel

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or hashlib.md5(name.encode()).hexdigest()[:10]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def fetch(url: str) -> str:
    """Fetch a URL with retries. Government sites often have broken TLS
    chains, so fall back to unverified TLS rather than failing."""
    last_err = None
    for attempt in range(3):
        for verify in (True, False):
            try:
                resp = requests.get(
                    url, headers=HEADERS, timeout=45,
                    verify=verify, allow_redirects=True,
                )
                resp.raise_for_status()
                if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                    resp.encoding = resp.apparent_encoding or "utf-8"
                return resp.text
            except requests.exceptions.SSLError as e:
                last_err = e
                continue  # retry immediately without verification
            except Exception as e:
                last_err = e
                break     # non-TLS error: back off and retry the loop
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"fetch failed after retries: {last_err}")


def fetch_rendered(url: str) -> str:
    """Render a JavaScript-heavy page (Next.js/React govt portals) in
    headless Chromium and return the final HTML. Requires playwright."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        # Full Chromium in new-headless mode with automation hints hidden —
        # the old headless shell gets 403'd by Akamai on many govt sites.
        browser = p.chromium.launch(
            headless=True,
            channel="chromium",
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            ctx = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                ignore_https_errors=True,
                viewport={"width": 1366, "height": 768},
                locale="en-IN",
            )
            page = ctx.new_page()
            page.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
            )
            resp = page.goto(url, timeout=90000, wait_until="domcontentloaded")
            if resp and resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status} from {url}")
            try:
                page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                pass  # some pages poll forever; take what we have
            page.wait_for_timeout(3000)
            # scroll through the page so lazy-loaded sections (footers,
            # notice lists) are actually rendered before we snapshot
            page.evaluate(
                """async () => {
                    await new Promise(resolve => {
                        let total = 0;
                        const step = () => {
                            window.scrollBy(0, 700); total += 700;
                            if (total >= document.body.scrollHeight || total > 25000) resolve();
                            else setTimeout(step, 150);
                        };
                        step();
                    });
                }"""
            )
            page.wait_for_timeout(2000)
            # cookie/consent banners appear inconsistently between visits —
            # remove them so they never register as a "change"
            page.evaluate(
                """() => {
                    const rx = /cookie|consent|gdpr/i;
                    document.querySelectorAll('div,section,aside,dialog').forEach(el => {
                        const marker = String(el.id) + ' ' + String(el.className);
                        const text = el.innerText || '';
                        if (rx.test(marker) && text.length > 0 && text.length < 2500)
                            el.remove();
                    });
                }"""
            )
            return page.content()
        finally:
            browser.close()


BLOCK_MARKERS = re.compile(
    r"(?i)access denied|request unsuccessful|attention required|"
    r"errors\.edgesuite\.net|pardon our interruption|just a moment|"
    r"gateway time-?out|bad gateway|service unavailable|"
    r"internal server error|openresty|too many requests"
)


def looks_blocked(snap: dict) -> bool:
    """True when the fetched page is a bot-protection or server-error page."""
    return len(snap["lines"]) < 15 and any(
        BLOCK_MARKERS.search(ln) for ln in snap["lines"]
    )


def is_sparse(snap: dict) -> bool:
    """True when a fetch produced too little content to be the real page
    (typical of client-side-rendered apps or bot walls)."""
    return len(snap["lines"]) < 15 and len(snap["links"]) < 5


DEAD_NETWORK = re.compile(
    r"(?i)failed to resolve|name or service not known|connection refused|"
    r"connecttimeout|timed out|network is unreachable|no route to host"
)


def browser_might_help(err: Exception) -> bool:
    """A real browser often clears WAF/bot walls (403, 429, reset sockets)
    that plain HTTPS hits, but it can never help a host that does not answer
    DNS or refuses the connection. Skip those so a dead portal does not
    burn a minute of browser time on every run."""
    return not DEAD_NETWORK.search(str(err))


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def extract(url: str, html_text: str, ignore_res: list) -> dict:
    """Return normalized visible text lines + all links on the page."""
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "iframe", "svg"]):
        tag.decompose()

    raw_lines = (ln.strip() for ln in soup.get_text("\n").splitlines())
    lines, seen = [], set()
    for ln in raw_lines:
        ln = re.sub(r"\s+", " ", ln)
        if len(ln) < 3:
            continue
        if any(rx.search(ln) for rx in ignore_res):
            continue
        if ln in seen:  # dedupe repeated nav items
            continue
        seen.add(ln)
        lines.append(ln)

    links, seen_links = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "mailto:", "tel:", "#")) or not href:
            continue
        absolute = urldefrag(urljoin(url, href)).url
        if not absolute.startswith("http"):
            continue
        text = clean_link_text(a.get_text(" ", strip=True))[:200]
        if absolute in seen_links:
            continue
        seen_links.add(absolute)
        links.append({"url": absolute, "text": text})

    return {"lines": lines, "links": links}


DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# Material/UI icon names get glued onto link text by plenty of govt portals
# ("open_in_new View Event", "arrow_forward_ios Next"). They are chrome.
ICON_TOKENS = re.compile(
    r"(?i)\b(open_in_new|north_east|call_made|launch|double_arrow|read_more|"
    r"arrow_forward_ios|arrow_forward|arrow_back_ios|arrow_back|"
    r"keyboard_arrow_(right|left|up|down)|chevron_(right|left|up|down)|"
    r"expand_more|expand_less|download_for_offline)\b"
)


def clean_link_text(text: str) -> str:
    """Strip icon names and stray arrows, collapse whitespace."""
    text = ICON_TOKENS.sub(" ", text or "")
    text = re.sub(r"[\u2190-\u21FF\u25B6\u25C0]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def script_of(text: str) -> str:
    return "deva" if DEVANAGARI.search(text) else "latin"


def dominant_script(lines: list) -> str:
    """Which script most of the page is in right now. Bilingual govt sites
    randomly serve Hindi or English; we must not treat that as a change."""
    if not lines:
        return "latin"
    deva = sum(1 for ln in lines if DEVANAGARI.search(ln))
    return "deva" if deva > len(lines) / 2 else "latin"


def seed_memory(snap: dict) -> dict:
    return {
        "lines": {ln: 0 for ln in snap["lines"]},
        "links": {l["url"]: 0 for l in snap["links"]},
    }


def trim_memory(memory: dict) -> None:
    """Forget the oldest lines/links once a site's memory gets huge, so
    snapshots stay a manageable size for a 125-site repo. Insertion order
    is page order, so the tail is the freshest content."""
    for key in ("lines", "links"):
        bucket = memory.get(key, {})
        if len(bucket) > MEMORY_MAX_ITEMS:
            memory[key] = dict(list(bucket.items())[-MEMORY_MAX_ITEMS:])


def additions(memory: dict, snap: dict) -> dict:
    """Content in this fetch that the site's memory has never seen."""
    return {
        "added_lines": [ln for ln in snap["lines"] if ln not in memory["lines"]],
        "new_links": [l for l in snap["links"] if l["url"] not in memory["links"]],
    }


def confirm_added(first: dict, second: dict) -> dict:
    """Keep only additions that appear in BOTH fetches of this run — kills
    false alarms from rotating banners and lazy-loaded sections."""
    added2 = set(second["added_lines"])
    urls2 = {l["url"] for l in second["new_links"]}
    return {
        "added_lines": [l for l in first["added_lines"] if l in added2],
        "new_links": [l for l in first["new_links"] if l["url"] in urls2],
    }


def absorb(memory: dict, snap: dict) -> None:
    """Fold this fetch into memory. Everything seen is remembered; nothing
    is ever 'removed', because removals are not reported at all."""
    for ln in snap["lines"]:
        memory["lines"].setdefault(ln, 0)
    for l in snap["links"]:
        memory["links"].setdefault(l["url"], 0)


# --------------------------------------------------------------------------
# Beat filter
# --------------------------------------------------------------------------

def compile_res(patterns: list) -> list:
    out = []
    for p in patterns:
        try:
            out.append(re.compile(p))
        except re.error as e:
            print(f"  WARNING: bad regex {p!r}: {e}")
    return out


def matches_beat(text: str, url: str, keyword_res: list) -> bool:
    """True when a link/line is on the MediaNama beat."""
    hay = f"{text} {url}".lower()
    return any(k.search(hay) for k in keyword_res)


def is_noise(text: str, url: str, noise_res: list) -> bool:
    """Match each pattern against the label and the URL separately — joining
    them first breaks every ^...$ anchored pattern on a trailing space."""
    for rx in noise_res:
        if text and rx.search(text):
            return True
        if url and rx.search(url):
            return True
    return False


def filter_for_beat(added: dict, tier: str, keyword_res: list,
                    noise_res: list) -> dict:
    """Drop navigation chrome on every site; then, unless this is a core
    beat site, keep only items that match a MediaNama beat keyword."""
    links = [
        l for l in added["new_links"]
        if not is_noise(l["text"], l["url"], noise_res)
    ]
    lines = [
        ln for ln in added["added_lines"]
        if not is_noise(ln, "", noise_res)
    ]
    if tier == "core":
        return {"added_lines": lines, "new_links": links}
    return {
        "added_lines": [ln for ln in lines if matches_beat(ln, "", keyword_res)],
        "new_links": [
            l for l in links
            if matches_beat(l["text"] or "", l["url"], keyword_res)
        ],
    }


def make_entry(slug: str, name: str, url: str, run_time: str, tier: str,
               added: dict) -> dict:
    added_lines = added["added_lines"]
    new_links = added["new_links"]
    parts = []
    if new_links:
        parts.append(f"{len(new_links)} new link{'s' if len(new_links) != 1 else ''}")
    if added_lines:
        parts.append(f"{len(added_lines)} new text block{'s' if len(added_lines) != 1 else ''}")
    return {
        "id": hashlib.md5(f"{slug}{run_time}".encode()).hexdigest()[:12],
        "site": name,
        "url": url,
        "tier": tier,
        "time": run_time,
        "summary": ", ".join(parts),
        "added_lines": added_lines[:MAX_ADDED_LINES],
        "added_lines_total": len(added_lines),
        "new_links": new_links[:MAX_NEW_LINKS],
        "new_links_total": len(new_links),
    }


# --------------------------------------------------------------------------
# Output artifacts
# --------------------------------------------------------------------------

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def build_feed(changes: list):
    """Write an RSS 2.0 feed of the most recent changes."""
    items = []
    for c in changes[:FEED_ENTRIES]:
        link_bits = "".join(
            f"&lt;li&gt;&lt;a href=&quot;{html.escape(l['url'])}&quot;&gt;"
            f"{html.escape(l['text'] or l['url'])}&lt;/a&gt;&lt;/li&gt;"
            for l in c.get("new_links", [])[:10]
        )
        desc = html.escape(c["summary"])
        if c.get("added_lines"):
            desc += "&lt;br&gt;&lt;b&gt;New text:&lt;/b&gt; " + html.escape(
                " | ".join(c["added_lines"][:5])
            )
        if link_bits:
            desc += "&lt;br&gt;&lt;b&gt;New links:&lt;/b&gt;&lt;ul&gt;" + link_bits + "&lt;/ul&gt;"
        pub = datetime.strptime(c["time"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        ).strftime("%a, %d %b %Y %H:%M:%S GMT")
        items.append(
            "<item>"
            f"<title>{html.escape(c['site'])}: {html.escape(c['summary'])}</title>"
            f"<link>{html.escape(c['url'])}</link>"
            f"<guid isPermaLink=\"false\">{c['id']}</guid>"
            f"<pubDate>{pub}</pubDate>"
            f"<description>{desc}</description>"
            "</item>"
        )
    feed = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Govt Website Change Alerts</title>"
        "<link>https://github.com/</link>"
        "<description>Automated change detection for monitored government websites</description>"
        f"<lastBuildDate>{datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')}</lastBuildDate>"
        + "".join(items)
        + "</channel></rss>"
    )
    FEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    FEED_PATH.write_text(feed, encoding="utf-8")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def check_site(site: dict, ignore_res: list):
    """Fetch one site, picking static vs browser rendering. Returns
    (snapshot, renderer)."""
    url = site["url"]
    renderer = "browser" if site.get("render") else site.get("_last_renderer")

    snap = None
    static_err = None
    if renderer != "browser":
        try:
            snap = extract(url, fetch(url), ignore_res)
            if is_sparse(snap):
                print("  page looks JS-rendered; retrying with headless browser")
                renderer = "browser"
        except Exception as e:
            if not browser_might_help(e):
                raise
            static_err = e
            print("  static fetch blocked; retrying with headless browser")
            renderer = "browser"
    if renderer == "browser":
        try:
            rendered = extract(url, fetch_rendered(url), ignore_res)
            if snap is None or len(rendered["lines"]) > len(snap["lines"]):
                snap = rendered
            else:
                renderer = "static"
        except ImportError:
            print("  playwright not installed — using static HTML only")
            renderer = "static"
            if snap is None:
                if static_err is not None:
                    raise static_err
                snap = extract(url, fetch(url), ignore_res)
        except Exception:
            if snap is None:
                raise static_err if static_err is not None else RuntimeError(
                    "browser render failed and no static copy"
                )
            print("  browser render failed; keeping static copy")
            renderer = "static"
    return snap, (renderer or "static")


def process_site(site: dict, ignore_res: list, keyword_res: list,
                 noise_res: list, status: dict, run_time: str) -> tuple:
    """Check one site. Returns (changelog entry or None, updated status dict).

    Deliberately isolated: any failure here is recorded against the site and
    the run carries on, so one dead portal can't sink 120 good ones.
    """
    name, url = site["name"], site["url"]
    tier = site.get("tier", "broad")
    slug = slugify(name)
    snap_path = SNAP_DIR / f"{slug}.json"
    st = status.get(slug, {})
    st.update({"name": name, "url": url, "tier": tier, "last_checked": run_time})

    old_snap = load_json(snap_path, None)
    site["_last_renderer"] = old_snap.get("renderer") if old_snap else None

    print(f"[{name}] fetching {url} ...")
    try:
        new_snap, renderer = check_site(site, ignore_res)
    except Exception as e:
        print(f"  ERROR: {e}")
        st["ok"] = False
        st["error"] = str(e)[:300]
        return None, st

    if looks_blocked(new_snap):
        print("  blocked/error page served — keeping previous snapshot")
        st["ok"] = False
        st["error"] = "Site served a blocked/error page this run"
        return None, st

    if is_sparse(new_snap):
        # A near-empty page must never become a baseline: the next real
        # fetch would then look like hundreds of new items at once.
        print("  page too thin to trust — keeping previous snapshot")
        st["ok"] = False
        st["error"] = (f"page too thin to trust "
                       f"({len(new_snap['lines'])} lines, "
                       f"{len(new_snap['links'])} links)")
        return None, st

    st["ok"] = True
    st.pop("error", None)

    entry = None

    if old_snap is None:
        memory = seed_memory(new_snap)
        st["baseline_at"] = run_time
        print(f"  baseline created ({len(new_snap['lines'])} lines, "
              f"{len(new_snap['links'])} links)")
    else:
        memory = old_snap.get("memory") or seed_memory(old_snap)
        added = additions(memory, new_snap)
        fetch_script = dominant_script(new_snap["lines"])

        if added["added_lines"] or added["new_links"]:
            # Re-fetch once: additions must appear in BOTH fetches to be
            # reported, otherwise rotating banners cause false alarms.
            print("  change suspected — re-fetching to confirm")
            try:
                if renderer == "browser":
                    second = extract(url, fetch_rendered(url), ignore_res)
                else:
                    second = extract(url, fetch(url), ignore_res)
                if not looks_blocked(second) and not is_sparse(second):
                    added = confirm_added(added, additions(memory, second))
                    new_snap = second
            except Exception as e:
                print(f"  confirmation fetch failed ({e}); reporting first result")

        # When the site flips display language (Hindi <-> English), the
        # translated lines are "new" to memory but not news — absorb them
        # silently. New links still alert: URLs are language-free.
        prev_script = old_snap.get("script") or dominant_script(old_snap["lines"])
        cur_script = dominant_script(new_snap["lines"])
        if cur_script != prev_script and added["added_lines"]:
            translated = [ln for ln in added["added_lines"]
                          if script_of(ln) == cur_script]
            if translated:
                print(f"  language flip ({prev_script} -> {cur_script}): "
                      f"absorbed {len(translated)} translated lines silently")
            added["added_lines"] = [ln for ln in added["added_lines"]
                                    if script_of(ln) != cur_script]

        # Beat filter: broad-tier sites only report news on the MediaNama
        # beat; core-tier sites report everything new.
        on_beat = filter_for_beat(added, tier, keyword_res, noise_res)
        dropped = (len(added["added_lines"]) - len(on_beat["added_lines"])
                   + len(added["new_links"]) - len(on_beat["new_links"]))
        if dropped and tier != "core":
            print(f"  {dropped} new item(s) off-beat — not reported")

        absorb(memory, new_snap)
        trim_memory(memory)

        if on_beat["added_lines"] or on_beat["new_links"]:
            entry = make_entry(slug, name, url, run_time, tier, on_beat)
            st["last_change"] = run_time
            print(f"  CHANGED: {entry['summary']}")
        else:
            print("  no on-beat change")

    new_snap["renderer"] = renderer
    new_snap["fetched_at"] = run_time
    new_snap["script"] = dominant_script(new_snap["lines"])
    new_snap["memory"] = memory
    save_json(snap_path, new_snap)
    return entry, st


def main(argv=None):
    ap = argparse.ArgumentParser(description="Govt website change detector")
    ap.add_argument("--site", default=None,
                    help="only check sites whose slug or name contains this")
    ap.add_argument("--limit", type=int, default=None, help="check at most N sites")
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args(argv)

    config = yaml.safe_load((ROOT / "sites.yaml").read_text(encoding="utf-8"))
    sites = config.get("sites", [])
    ignore_res = compile_res(config.get("ignore_patterns", []))

    beat = yaml.safe_load((ROOT / "beat.yaml").read_text(encoding="utf-8"))
    keyword_res = [re.compile(re.escape(k.lower())) for k in beat.get("keywords", [])]
    noise_res = compile_res(beat.get("noise", []))

    if args.site:
        needle = args.site.lower()
        sites = [s for s in sites
                 if needle in slugify(s["name"]) or needle in s["name"].lower()]
        if not sites:
            print(f"No site matched {args.site!r}")
            return 1
    if args.limit:
        sites = sites[:args.limit]

    changes_path = DATA_DIR / "changes.json"
    status_path = DATA_DIR / "status.json"
    changelog = load_json(changes_path, [])
    status = load_json(status_path, {})

    run_time = now_utc()
    alerts = []
    print(f"Checking {len(sites)} site(s) — {run_time}\n")

    def work(site):
        entry, st = process_site(site, ignore_res, keyword_res, noise_res,
                                 status, run_time)
        return site, entry, st

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(work, s): s for s in sites}
        for fut, site in futures.items():
            try:
                _, entry, st = fut.result(timeout=SITE_TIMEOUT_SECONDS)
            except FutureTimeout:
                slug = slugify(site["name"])
                st = status.get(slug, {})
                st.update({"name": site["name"], "url": site["url"],
                           "tier": site.get("tier", "broad"),
                           "last_checked": run_time, "ok": False,
                           "error": "timed out"})
                entry = None
                print(f"[{site['name']}] TIMED OUT after {SITE_TIMEOUT_SECONDS}s")
            except Exception as e:
                slug = slugify(site["name"])
                st = status.get(slug, {})
                st.update({"name": site["name"], "url": site["url"],
                           "tier": site.get("tier", "broad"),
                           "last_checked": run_time, "ok": False,
                           "error": str(e)[:300]})
                entry = None
                print(f"[{site['name']}] FAILED: {e}")
            status[slugify(site["name"])] = st
            if entry:
                alerts.append(entry)

    alerts.sort(key=lambda a: (a["tier"] != "core", a["site"]))
    changelog = alerts + changelog
    changelog = changelog[:MAX_CHANGELOG_ENTRIES]
    save_json(changes_path, changelog)
    save_json(status_path, status)
    build_feed(changelog)

    broken = [s for s in status.values() if s.get("ok") is False]
    if alerts:
        lines = [f"{len(alerts)} website(s) changed — {run_time}", ""]
        for a in alerts:
            lines.append(f"* {a['site']} — {a['summary']}")
            lines.append(f"  {a['url']}")
            for ln in a["added_lines"][:5]:
                lines.append(f"  + {ln[:150]}")
            for l in a["new_links"][:8]:
                label = l["text"] or "(link)"
                lines.append(f"  -> {label[:100]}: {l['url']}")
            lines.append("")
        ALERT_PATH.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n{len(alerts)} change(s) detected — alert.txt written")
    else:
        ALERT_PATH.unlink(missing_ok=True)
        print("\nNo on-beat changes detected on any site.")

    print(f"Unreachable this run: {len(broken)}")
    for s in broken[:15]:
        print(f"  - {s['name']}: {s.get('error', 'failed')[:80]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
