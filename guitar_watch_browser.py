#!/usr/bin/env python3
"""
Watch the Toronto Public Library Musical Instrument Lending Library and push a
notification when anything you care about lands on a shelf.

Branches: Parkdale, Downsview, York Woods. Instruments cannot be placed on
hold, so speed of notice is the entire game.

Two tiers:
  * PRIORITY items are checked every run (default: every 10 min).
  * Everything else is swept once an hour, to keep runs short.

Local use:
    pip install playwright && playwright install chromium
    export NTFY_TOPIC=your-topic
    python3 guitar_watch_browser.py --all --show
"""

import argparse
import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from email.message import EmailMessage

from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# The collection. (bib id, label, group)
# bib id = the digits after "S234C" in the record URL.
# Items marked priority=True are checked on every single run.
# ---------------------------------------------------------------------------
CATALOGUE = [
    # --- guitars & fretted -------------------------------------------------
    ("3403233", "Guitar, Acoustic (Right-handed, Full Size)", "guitar", True),
    ("4336082", "Acoustic Guitar, 12-String",                 "guitar", True),
    ("3802229", "Bass Guitar",                                "guitar", False),
    ("3403235", "Acoustic Bass",                              "guitar", False),
    ("3403223", "Banjo",                                      "guitar", False),
    ("3403224", "Mandolin",                                   "guitar", False),
    ("4347025", "Ukulele - Baritone",                         "ukulele", False),
    ("3422811", "Ukulele - Concert",                          "ukulele", False),
    ("4779480", "Ukulele - Resonator",                        "ukulele", False),
    ("3668753", "Ukulele - Soprano",                          "ukulele", False),
    ("3668758", "Ukulele - Tenor",                            "ukulele", False),
    ("4370384", "Guitar Bow",                                 "accessory", False),
    # --- strings -----------------------------------------------------------
    ("4347026", "Autoharp",                                   "strings", False),
    ("4329437", "Dulcimer",                                   "strings", False),
    ("3900081", "Electric Oud",                               "strings", False),
    ("4351134", "Oud",                                        "strings", False),
    ("4522986", "Electric Violin",                            "strings", False),
    ("4795269", "Lyre Harp, 16 Strings",                      "strings", False),
    ("3900083", "Small Harp",                                 "strings", False),
    ("3869519", "Viola",                                      "strings", False),
    # --- keyboards ---------------------------------------------------------
    ("3403238", "Keyboard, 88-note",                          "keyboard", False),
    ("3403237", "Keyboard, 61-note",                          "keyboard", False),
    ("3961097", "Keyboard, 49-note",                          "keyboard", False),
    ("3900080", "Keyboard, 44-note",                          "keyboard", False),
    ("3422818", "Accordion",                                  "keyboard", False),
    ("3452841", "Concertina",                                 "keyboard", False),
    ("4729195", "Harmonium",                                  "keyboard", False),
    # --- percussion --------------------------------------------------------
    ("3968834", "African Double Bell",                        "percussion", False),
    ("4387584", "Bellaphone",                                 "percussion", False),
    ("3403243", "Bongo Drum",                                 "percussion", False),
    ("3968832", "Cabasa",                                     "percussion", False),
    ("3403240", "Cajon Drum",                                 "percussion", False),
    ("4347022", "Castanets",                                  "percussion", False),
    ("4508615", "Children's Percussion Kit",                  "percussion", False),
    ("4347003", "Chimes",                                     "percussion", False),
    ("4189650", "Conga Drum",                                 "percussion", False),
    ("3403244", "Dholak Drum",                                "percussion", False),
    ("3403242", "Djembe African Drum",                        "percussion", False),
    ("3403241", "Doumbek Drum",                               "percussion", False),
    ("4329487", "Frame Drum",                                 "percussion", False),
    ("4347010", "Kalimba",                                    "percussion", False),
    ("4347000", "Maracas",                                    "percussion", False),
    ("4779613", "Ocean Drum",                                 "percussion", False),
    ("4347006", "Practice Pad Drum",                          "percussion", False),
    ("3968833", "Shekere",                                    "percussion", False),
    ("4508616", "Steel Tongue Drum",                          "percussion", False),
    ("3403245", "Tabla Set",                                  "percussion", False),
    ("3869520", "Tambourine",                                 "percussion", False),
    ("3900084", "Talking Drum",                               "percussion", False),
    ("3403239", "Xylophone",                                  "percussion", False),
    # --- gear --------------------------------------------------------------
    ("3764941", "Amplifier",                                  "gear", False),
    ("3889239", "Amplifier Cable",                            "gear", False),
    ("4684162", "Monitor Amplifier",                          "gear", False),
    ("4508617", "Theremin",                                   "gear", False),
]

RECORD_URL = "https://tpl.bibliocommons.com/v2/record/S234C{bib}"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

# What you want to be told about lives in watchlist.txt, so you can change it
# from your phone without touching code. See read_watchlist() below.
WATCHLIST_FILE = os.environ.get("WATCHLIST_FILE", "watchlist.txt")
BRANCHES = [b.strip().lower() for b in os.environ.get("BRANCHES", "").split(",") if b.strip()]

PHONES = {
    "parkdale": "416-393-7686",
    "downsview": "416-395-5720",
    "york woods": "416-395-5980",
}

UNAVAILABLE_MARKERS = (
    "on loan", "checked out", "in transit", "workroom", "being fixed",
    "mended", "repair", "bindery", "search in progress", "not available",
    "unavailable", "missing", "lost", "claimed", "damaged", "withdrawn",
    "on order", "in process", "processing", "billed", "holdshelf",
    "holds shelf", "reserved", "reference", "not for loan", "staff",
    "display", "storage",
)


def is_available(status):
    s = " ".join(status.lower().split())
    return bool(s) and not any(m in s for m in UNAVAILABLE_MARKERS)


def branch_ok(branch):
    return not BRANCHES or any(b in branch.lower() for b in BRANCHES)


def phone_for(branch):
    for k, v in PHONES.items():
        if k in branch.lower():
            return v
    return ""


def read_watchlist(path=None):
    """
    watchlist.txt -- one thing per line. Edit it on your phone via GitHub's
    web UI; the next run picks it up. Lines can be:

        acoustic guitar     a name, or any part of one
        ukulele             a whole category
        !acoustic guitar    a "!" prefix = check this one every run (fast lane)
        all                 everything
        # a comment

    Returns (matched, fast, unmatched_lines). Unmatched lines are reported
    loudly -- a typo here means silence, which is indistinguishable from
    "nothing came back".
    """
    path = path or WATCHLIST_FILE
    try:
        raw = open(path).read().splitlines()
    except FileNotFoundError:
        print(f"  ! no {path} found -- watching the default priority items only")
        return [c for c in CATALOGUE if c[3]], [c[0] for c in CATALOGUE if c[3]], []

    matched, fast, unmatched = {}, set(), []
    for line in raw:
        line = line.split("#")[0].strip()
        if not line:
            continue
        hot = line.startswith("!")
        term = line.lstrip("!").strip().lower()
        if not term:
            continue
        if term == "all":
            for c in CATALOGUE:
                matched[c[0]] = c
                if hot:
                    fast.add(c[0])
            continue
        hits = [c for c in CATALOGUE
                if term == c[2].lower() or term in c[1].lower()]
        if not hits:
            unmatched.append(line)
            continue
        for c in hits:
            matched[c[0]] = c
            if hot:
                fast.add(c[0])
    return list(matched.values()), fast, unmatched


def selected(full_sweep):
    watched, fast, unmatched = read_watchlist()
    for line in unmatched:
        print(f"  ! watchlist line matched nothing: {line!r}", file=sys.stderr)
    if not watched:
        print("  ! watchlist is empty -- nothing will be watched", file=sys.stderr)
    for bib, label, group, default_prio in watched:
        if full_sweep or bib in fast or (not fast and default_prio):
            yield bib, label, group


# ---------------------------------------------------------------------------
# Scrape + parse
# ---------------------------------------------------------------------------
def scrape(page, bib):
    page.goto(RECORD_URL.format(bib=bib), wait_until="domcontentloaded", timeout=60000)
    for label in ("View location availability", "Availability details",
                  "Title availability", "View availability"):
        for el in page.get_by_text(re.compile(label, re.I)).all()[:3]:
            try:
                el.click(timeout=2500)
                page.wait_for_timeout(600)
            except Exception:
                pass
    try:
        page.wait_for_selector(
            "text=/On Loan|Available|Check Shelf|Workroom|In Transit/i", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    return page.inner_text("body")


def parse(text):
    """
    Copies render as:
        Downsview
        Musical Instrument - Guitar
        GUITAR <TAB> On Loan <TAB> Sep 12, 2026
    """
    lines = [ln.rstrip() for ln in text.splitlines()]
    copies, branch = [], ""
    for i, line in enumerate(lines):
        bare = line.strip()
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if bare and "\t" not in line and nxt.lower().startswith("musical instrument"):
            branch = bare
            continue
        if "\t" in line:
            cells = [c.strip() for c in line.split("\t") if c.strip()]
            if len(cells) >= 2:
                copies.append({"branch": branch or "?", "call": cells[0],
                               "status": cells[1],
                               "due": cells[2] if len(cells) > 2 else ""})
    return copies


# ---------------------------------------------------------------------------
# Notifications  (one batched push per run, never one per instrument)
# ---------------------------------------------------------------------------
def _ntfy(title, body, url):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
    req = urllib.request.Request(
        f"{server}/{topic}", data=body.encode("utf-8"),
        headers={"Title": title.encode("ascii", "ignore").decode(),
                 "Priority": "high", "Tags": "guitar", "Click": url},
        method="POST")
    urllib.request.urlopen(req, timeout=20).read()
    return True


def _telegram(title, body, url):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": f"{title}\n{body}\n{url}"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                           data=data, timeout=20).read()
    return True


def _email(title, body, url):
    host, to = os.environ.get("SMTP_HOST"), os.environ.get("EMAIL_TO")
    if not (host and to):
        return False
    msg = EmailMessage()
    msg["Subject"], msg["To"] = title, to
    msg["From"] = os.environ.get("EMAIL_FROM", os.environ.get("SMTP_USER", to))
    msg.set_content(f"{body}\n\n{url}")
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587)), timeout=30) as s:
        s.starttls()
        if os.environ.get("SMTP_USER"):
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)
    return True


def notify(title, body, url):
    sent = []
    for name, fn in (("ntfy", _ntfy), ("telegram", _telegram), ("email", _email)):
        try:
            if fn(title, body, url):
                sent.append(name)
        except Exception as e:
            print(f"  ! {name} failed: {e}", file=sys.stderr)
    if not sent:
        print("  ! no notification channel configured (set NTFY_TOPIC)", file=sys.stderr)
    return sent


# ---------------------------------------------------------------------------
MONTHS = {m: i for i, m in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


def parse_date(txt):
    """'Sep 12, 2026' -> date, or None."""
    m = re.match(r"([A-Za-z]{3})[a-z]*\s+(\d{1,2}),?\s+(\d{4})", txt.strip())
    if not m or m.group(1)[:3].title() not in MONTHS:
        return None
    try:
        return date(int(m.group(3)), MONTHS[m.group(1)[:3].title()], int(m.group(2)))
    except ValueError:
        return None


def summarise(copies):
    """
    Collapse a copy list into per-branch counts plus the soonest *future*
    return. Past-due dates are counted as overdue rather than treated as
    upcoming -- an item three weeks overdue may never come back, and showing
    it as the next return would be misleading.
    """
    today = date.today()
    by_branch, soonest, overdue = {}, None, 0
    for c in copies:
        b = by_branch.setdefault(c["branch"], {"available": 0, "out": 0, "other": 0,
                                               "overdue": 0, "soonest": ""})
        if is_available(c["status"]):
            b["available"] += 1
        elif "loan" in c["status"].lower() or c["due"]:
            b["out"] += 1
        else:
            b["other"] += 1
        d = parse_date(c["due"])
        if not d:
            continue
        if d < today:
            b["overdue"] += 1
            overdue += 1
            continue
        cur = parse_date(b["soonest"])
        if not cur or d < cur:
            b["soonest"] = c["due"]
        if not soonest or d < soonest:
            soonest = d
    return by_branch, (soonest.strftime("%b %d, %Y") if soonest else ""), overdue


# ---------------------------------------------------------------------------
# Dashboard: a circulation-desk card catalogue, rendered to static HTML
# ---------------------------------------------------------------------------
DASH_CSS = """
:root{
  --card:#e9dcbe; --card-edge:#d3c09a; --ink:#1c1b18; --ink-soft:#5c5648;
  --stamp-out:#8b2e22; --stamp-in:#2c5d42; --desk:#3a3730; --rule:#b9a882;
}
*{box-sizing:border-box}
body{margin:0;background:var(--desk);color:var(--ink);
  font-family:"Courier Prime",ui-monospace,monospace;
  background-image:repeating-linear-gradient(90deg,rgba(0,0,0,.05) 0 2px,transparent 2px 7px);}
.wrap{max-width:720px;margin:0 auto;padding:20px 14px 64px}
header{color:var(--card);margin:8px 0 22px}
h1{font-family:"Zilla Slab",Georgia,serif;font-weight:700;font-size:clamp(26px,7vw,40px);
  line-height:1.05;margin:0 0 6px;letter-spacing:-.01em}
.sub{font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:#c9bda2;margin:0}
.meta{margin-top:12px;font-size:12px;color:#a89c84}
.count{display:inline-block;border:1px solid #6d6657;padding:3px 9px;margin-right:6px;
  border-radius:2px;color:#e9dcbe}
.count.hot{background:var(--stamp-in);border-color:var(--stamp-in);color:#eef3ee}
section h2{font-family:"Zilla Slab",Georgia,serif;color:var(--card);font-size:15px;
  letter-spacing:.18em;text-transform:uppercase;margin:30px 0 12px;font-weight:600;
  border-bottom:1px solid #5d5748;padding-bottom:6px}
.card{position:relative;background:var(--card);border:1px solid var(--card-edge);
  border-radius:2px;padding:14px 16px 30px;margin:0 0 12px;
  box-shadow:0 1px 0 #cbb891, 0 6px 14px rgba(0,0,0,.22)}
.card::after{content:"";position:absolute;left:50%;bottom:8px;width:15px;height:15px;
  margin-left:-7px;border-radius:50%;background:var(--desk);
  box-shadow:inset 0 1px 2px rgba(0,0,0,.5)}
.card.free{background:#eee6cd;border-color:#b6c9b6}
.callno{font-size:10px;letter-spacing:.2em;text-transform:uppercase;color:var(--ink-soft)}
.name{font-family:"Zilla Slab",Georgia,serif;font-size:19px;font-weight:600;
  margin:2px 0 10px;line-height:1.2}
.stamp{position:absolute;top:12px;right:12px;transform:rotate(-6deg);
  border:2px solid var(--stamp-out);color:var(--stamp-out);font-size:10px;font-weight:700;
  letter-spacing:.16em;padding:3px 7px;border-radius:2px;opacity:.85}
.stamp.in{border-color:var(--stamp-in);color:var(--stamp-in);opacity:1}
table{width:100%;border-collapse:collapse;font-size:12.5px}
td{padding:4px 0;border-bottom:1px dotted var(--rule);vertical-align:top}
td.b{color:var(--ink);width:38%}
td.n{color:var(--ink-soft);text-align:right;white-space:nowrap}
.due{font-size:12px;color:var(--ink-soft);margin-top:9px;
  border-top:1px solid var(--rule);padding-top:7px}
.due b{color:var(--ink);font-weight:700}
a.call{display:inline-block;margin-top:9px;color:var(--stamp-in);font-weight:700;
  font-size:13px;text-decoration:none;border-bottom:1.5px solid var(--stamp-in)}
a.rec{color:var(--ink-soft);font-size:11px;text-decoration:none;border-bottom:1px dotted}
footer{color:#8e836e;font-size:11.5px;margin-top:34px;line-height:1.7}
footer a{color:#b3a68c}
@media(prefers-reduced-motion:no-preference){
  .card{animation:rise .35s ease-out both}
  @keyframes rise{from{opacity:0;transform:translateY(6px)}}
}
"""


def render_dashboard(state, path="docs/index.html"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    items = [v for v in state.values() if isinstance(v, dict) and v.get("label")]
    free = sorted([i for i in items if i.get("available")], key=lambda x: x["label"])
    out = sorted([i for i in items if not i.get("available")],
                 key=lambda x: (not parse_date(x.get("soonest", "")),
                                parse_date(x.get("soonest", "")) or date.max,
                                x["label"]))
    checked = max((i.get("checked", "") for i in items), default="")

    def card(i):
        e = html.escape
        cls = "card free" if i.get("available") else "card"
        stamp = ("<span class='stamp in'>ON SHELF</span>" if i.get("available")
                 else "<span class='stamp'>ALL OUT</span>")
        rows = ""
        for b, d in sorted(i.get("branches", {}).items()):
            bits = []
            if d.get("available"):
                bits.append(f"{d['available']} on shelf")
            if d.get("out"):
                bits.append(f"{d['out']} out")
            if d.get("other"):
                bits.append(f"{d['other']} held back")
            if d.get("overdue"):
                bits.append(f"{d['overdue']} overdue")
            rows += f"<tr><td class='b'>{e(b)}</td><td class='n'>{e(', '.join(bits))}</td></tr>"
        tail = ""
        if i.get("available") and i.get("at"):
            br = i["at"][0]
            ph = phone_for(br)
            tail = (f"<div class='due'>Waiting at <b>{e(', '.join(i['at']))}</b></div>"
                    + (f"<a class='call' href='tel:{ph.replace('-','')}'>Call {e(br)} "
                       f"{e(ph)}</a>" if ph else ""))
        elif i.get("soonest"):
            d = parse_date(i["soonest"])
            days = (d - date.today()).days if d else None
            when = ("today" if days == 0 else "tomorrow" if days == 1
                    else f"in {days} days" if days and days > 0 else "")
            label = f"<b>{e(i['soonest'])}</b>" + (f" &middot; {when}" if when else "")
            tail = f"<div class='due'>Next due back {label}</div>"
        elif i.get("overdue"):
            tail = ("<div class='due'>No return date &mdash; every copy is "
                    "<b>overdue</b>. Ask the branch whether they expect it back.</div>")
        rec = (f"<a class='rec' target='_blank' rel='noopener' "
               f"href='{RECORD_URL.format(bib=i['bib'])}'>catalogue record</a>"
               if i.get("bib") else "")
        return (f"<article class='{cls}'>{stamp}"
                f"<div class='callno'>{e(i.get('group','') or 'instrument')} &middot; "
                f"{i.get('copies',0)} copies</div>"
                f"<h3 class='name'>{e(i['label'])}</h3>"
                f"<table>{rows}</table>{tail}<div style='margin-top:8px'>{rec}</div></article>")

    body = ""
    if free:
        body += "<section><h2>On the shelf now</h2>" + "".join(card(i) for i in free) + "</section>"
    else:
        body += ("<section><h2>On the shelf now</h2><article class='card'>"
                 "<h3 class='name'>Nothing available</h3>"
                 "<div class='due'>Every instrument is out. This page refreshes itself "
                 "every 10 minutes, and your phone gets a push the moment that changes."
                 "</div></article></section>")
    body += "<section><h2>Currently out</h2>" + "".join(card(i) for i in out) + "</section>"

    doc = f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Instrument desk &middot; TPL lending library</title>
<meta name="color-scheme" content="dark light">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Courier+Prime:wght@400;700&family=Zilla+Slab:wght@600;700&display=swap" rel="stylesheet">
<style>{DASH_CSS}</style></head><body><div class="wrap">
<header>
  <p class="sub">Toronto Public Library &middot; circulation desk</p>
  <h1>Instrument desk</h1>
  <div class="meta">
    <span class="count {'hot' if free else ''}">{len(free)} on shelf</span>
    <span class="count">{len(out)} out</span>
    <br><br>Last checked {html.escape(checked)}
  </div>
</header>
{body}
<footer>
  Instruments can&rsquo;t be reserved. When something frees up, call the branch and ask
  them to keep it behind the desk until you arrive.<br><br>
  Parkdale 416-393-7686 &middot; Downsview 416-395-5720 &middot; York Woods 416-395-5980<br><br>
  <a href="https://tpl.ca/using-the-library/services/borrow-a-musical-instrument/">Lending library details</a>
</footer>
</div></body></html>"""
    with open(path, "w") as f:
        f.write(doc)
    return path


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def run(full_sweep=False, show=False, seed=False, force=False):
    state = load_state()
    first_run = not state
    now = datetime.now(timezone.utc).astimezone()
    stamp = now.strftime("%Y-%m-%d %H:%M %Z")
    items = list(selected(full_sweep))

    mode = "FULL SWEEP" if full_sweep else "priority only"
    print(f"[{stamp}] {mode}: {len(items)} instruments")
    if first_run or seed:
        print("  (first run -- recording current state, no alerts this time)")

    newly, problems = [], 0

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(
            locale="en-CA",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
        ctx.set_default_timeout(30000)
        page = ctx.new_page()

        for bib, label, group in items:
            try:
                copies = parse(scrape(page, bib))
            except Exception as e:
                print(f"  ! {label}: {e}", file=sys.stderr)
                problems += 1
                continue

            if not copies:
                print(f"  ? {label}: parsed 0 copies")
                with open(f"debug-{bib}.txt", "w") as f:
                    f.write(scrape(page, bib))
                problems += 1
                continue

            hits = [c for c in copies if is_available(c["status"]) and branch_ok(c["branch"])]
            where = sorted({c["branch"] for c in hits})
            was = state.get(bib, {}).get("available", False)
            by_branch, soonest, overdue = summarise(copies)
            state[bib] = {"bib": bib, "label": label, "group": group,
                          "available": bool(hits), "at": where,
                          "copies": len(copies), "branches": by_branch,
                          "soonest": soonest, "overdue": overdue,
                          "checked": stamp}

            flag = f"AVAILABLE at {', '.join(where)}" if hits else f"{len(copies)} out"
            print(f"  - {label}: {flag}")
            if show:
                for c in copies:
                    print(f"      {c['branch']}: {c['status']} {c['due']}")

            if hits and (not was or force) and not (first_run or seed):
                newly.append((label, where))

        browser.close()

    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
    try:
        print(f"  dashboard -> {render_dashboard(state)}")
    except Exception as e:
        print(f"  ! dashboard render failed: {e}", file=sys.stderr)

    if newly:
        lines = []
        for label, where in newly:
            w = ", ".join(where)
            ph = phone_for(where[0]) if where else ""
            lines.append(f"- {label} @ {w}" + (f" ({ph})" if ph else ""))
        title = (f"{newly[0][0]} available" if len(newly) == 1
                 else f"{len(newly)} instruments available")
        body = "\n".join(lines) + "\n\nCall the branch to hold it before you travel."
        sent = notify(title, body, "https://tpl.ca/using-the-library/services/borrow-a-musical-instrument/")
        print(f">> NOTIFIED ({len(newly)} new) via {', '.join(sent) or 'nothing'}")
    else:
        avail = [v["label"] for v in state.values() if v.get("available")]
        print(f"= nothing new. Currently available: {', '.join(avail) if avail else 'none'}")

    return 1 if problems and problems == len(items) else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--all", action="store_true", help="sweep the whole collection")
    p.add_argument("--show", action="store_true", help="print every copy")
    p.add_argument("--seed", action="store_true", help="record state without alerting")
    p.add_argument("--force", action="store_true", help="alert even if already alerted")
    p.add_argument("--test-notify", action="store_true")
    p.add_argument("--interval", type=int, help="loop forever, N seconds apart")
    a = p.parse_args()

    if a.test_notify:
        print("sent via:", ", ".join(notify("Test", "Notifications work.",
              RECORD_URL.format(bib="3403233"))) or "nothing")
        sys.exit(0)

    # In CI the hourly full sweep is triggered by the :03 run.
    full = a.all or os.environ.get("FULL_SWEEP") == "1"

    if a.interval:
        while True:
            run(full_sweep=full, show=a.show, seed=a.seed, force=a.force)
            time.sleep(a.interval)
    else:
        sys.exit(run(full_sweep=full, show=a.show, seed=a.seed, force=a.force))
