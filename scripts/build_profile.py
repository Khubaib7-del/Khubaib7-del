#!/usr/bin/env python3
"""Build every generated asset for the profile README and the dashboard page.

Writes static SVG cards to assets/cards/ and docs/data.json, which
docs/index.html turns into the interactive dashboard (hover a week or a day to
see the repos and pull requests behind it).

The cards follow a calm dashboard style: neutral dark surfaces, 1px borders,
rounded corners, small muted labels over large numbers and one blue accent.
They are fully static (no animation, no external images, system fonts only).

Data comes from the public GitHub REST API and the public contribution
calendar. A token only lifts rate limits: if it is rejected (401/403) the
script logs a warning, falls back to the next token or to unauthenticated
requests, and if a source still fails it reuses the last good values from
docs/data.json, so the job always produces cards.
"""
from __future__ import annotations

import base64
import datetime as dt
import html
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

USER = os.environ.get("PROFILE_USER", "Khubaib7-del")
ROOT = Path(__file__).resolve().parent.parent
CARDS = ROOT / "assets" / "cards"
ICONS = ROOT / "assets" / "icons"
DOCS = ROOT / "docs"

# Tokens are tried in order; an empty string means unauthenticated.
_TOKENS = [t for t in (os.environ.get("GITHUB_TOKEN", ""), os.environ.get("FALLBACK_TOKEN", "")) if t] + [""]
_tok = 0

# ── design tokens (BoardUI dark: neutral surfaces, blue-400 accent) ──
CARD, TILE, LINE, TRACK = "#171717", "#1f1f1f", "#262626", "#262626"
INK, MUTED, FAINT = "#fafafa", "#a3a3a3", "#8a8a8a"
ACCENT = "#3392ff"
POS, POS_BG, NEG, NEG_BG = "#a3e635", "#1e2a10", "#fb7185", "#2e1519"
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif"
W = 840  # README card width

SKIP_LANGS = {"Jupyter Notebook", "Makefile", "CMake", "Batchfile", "PowerShell", "Dockerfile",
              "Shell", "Procfile", "HTML", "CSS", "SCSS", "TeX", "Roff", "Smarty", "Nix", "Inno Setup"}
# Cool, restrained chart palette: lead language takes the accent.
PALETTE = [ACCENT, "#38bdf8", "#818cf8", "#2dd4bf", "#c084fc", "#a3a3a3", "#737373", "#525252"]


def warn(msg: str) -> None:
    print(f"::warning::{msg}" if os.environ.get("GITHUB_ACTIONS") else f"warning: {msg}", file=sys.stderr)


# ───────────────────────── data ─────────────────────────
def _get(url: str, data: bytes | None = None, need_token: bool = False):
    """GET/POST with the current token; on 401/403 (not a rate limit) drop to the next token."""
    global _tok
    while True:
        token = _TOKENS[_tok]
        if need_token and not token:
            raise RuntimeError("no valid token for this request")
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": "profile-builder", "Accept": "application/vnd.github+json"})
        if token and "api.github.com" in url:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read()
            return json.loads(body) if body[:1] in (b"{", b"[") else body.decode()
        except urllib.error.HTTPError as e:
            limited = e.headers.get("x-ratelimit-remaining") == "0" or e.code == 429
            if token and "api.github.com" in url and (e.code == 401 or (e.code == 403 and not limited)):
                nxt = "the fallback token" if _TOKENS[_tok + 1] else "unauthenticated requests"
                warn(f"GitHub rejected the token (HTTP {e.code}); retrying with {nxt}. "
                     "Renew the METRICS_TOKEN secret to restore full data.")
                _tok += 1
                continue
            raise


def _search(q: str, pages: int = 1) -> tuple[int, list]:
    items, total = [], 0
    for p in range(1, pages + 1):
        d = _get(f"https://api.github.com/search/issues?q={urllib.parse.quote(q)}&per_page=100&page={p}")
        total = d.get("total_count", 0)
        items += d.get("items", [])
        if len(items) >= total:
            break
    return total, items


def calendar() -> list[tuple[str, int]]:
    if _TOKENS[_tok]:
        q = {"query": "query($u:String!){user(login:$u){contributionsCollection{contributionCalendar{"
                      "weeks{contributionDays{date contributionCount}}}}}}", "variables": {"u": USER}}
        try:
            d = _get("https://api.github.com/graphql", json.dumps(q).encode(), need_token=True)
            weeks = d["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
            return [(x["date"], x["contributionCount"]) for w in weeks for x in w["contributionDays"]]
        except Exception as e:  # noqa: BLE001
            warn(f"GraphQL calendar failed ({e}); reading the public contributions page instead")
    page = _get(f"https://github.com/users/{USER}/contributions")
    ids = {cid: date for date, cid in re.findall(r'data-date="([\d-]+)" id="([^"]+)"', page)}
    days = []
    for cid, txt in re.findall(r'for="([^"]+)"[^>]*>([^<]*)</tool-tip>', page):
        if cid in ids:
            m = re.match(r"(\d[\d,]*) contribution", txt)
            days.append((ids[cid], int(m.group(1).replace(",", "")) if m else 0))
    if not days:
        raise RuntimeError("contribution calendar came back empty")
    return sorted(days)


def previous() -> dict | None:
    """Last good data, rebuilt from docs/data.json, so a failed source never blanks a card."""
    f = DOCS / "data.json"
    if not f.exists():
        return None
    try:
        p = json.loads(f.read_text())
    except ValueError:
        return None
    commits = [{"repo": r, "date": w["start"]} for w in p.get("weeks", []) for r, n in w.get("commits", {}).items()
               for _ in range(n)]
    prs = [pr for w in p.get("weeks", []) for pr in w.get("prs", [])]
    return {"user": p.get("user", USER), "generated": p.get("generated", ""), "days": p.get("days", []),
            "repos": p.get("repos", []), "languages": p.get("languages", {}), "commits": commits, "prs": prs,
            "pr_total": p.get("pr_total", len(prs)), "issues": p.get("issues", 0), "reviewed": p.get("reviewed", 0)}


def gather(prev: dict | None) -> dict:
    prev = prev or {}
    days = calendar()
    since = days[0][0]
    repos = [r for r in _get(f"https://api.github.com/users/{USER}/repos?per_page=100&type=owner")
             if not r["fork"] and not r["archived"]]
    lang_bytes: Counter = Counter()
    commits: list[dict] = []
    for r in repos:
        if r["name"].lower() != USER.lower():
            try:
                for k, v in _get(r["languages_url"]).items():
                    if k not in SKIP_LANGS:
                        lang_bytes[k] += v
            except Exception as e:  # noqa: BLE001
                warn(f"languages for {r['name']} failed: {e}")
        for p in range(1, 11):
            try:
                batch = _get(f"https://api.github.com/repos/{USER}/{r['name']}/commits"
                             f"?author={USER}&since={since}T00:00:00Z&per_page=100&page={p}")
            except Exception:  # noqa: BLE001  (empty repos answer 409)
                break
            if not isinstance(batch, list) or not batch:
                break
            commits += [{"repo": r["name"], "date": c["commit"]["author"]["date"][:10]} for c in batch]
            if len(batch) < 100:
                break
    if not lang_bytes and prev.get("languages"):
        warn("no language data this run; keeping the previous breakdown")
        lang_bytes = Counter(prev["languages"])
    try:
        pr_total, prs = _search(f"author:{USER} type:pr created:>={since}", pages=3)
        pr_list = [{"title": i["title"], "repo": i["repository_url"].rsplit("/", 1)[-1], "url": i["html_url"],
                    "date": i["created_at"][:10],
                    "merged": bool((i.get("pull_request") or {}).get("merged_at"))} for i in prs]
    except Exception as e:  # noqa: BLE001
        warn(f"pull request search failed ({e}); keeping previous PR data")
        pr_total, pr_list = prev.get("pr_total", 0), prev.get("prs", [])
    try:
        issues, _ = _search(f"author:{USER} type:issue")
        reviewed, _ = _search(f"reviewed-by:{USER} type:pr -author:{USER}")
    except Exception as e:  # noqa: BLE001
        warn(f"issue search failed ({e}); keeping previous counts")
        issues, reviewed = prev.get("issues", 0), prev.get("reviewed", 0)
    return {"user": USER, "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
            "days": days, "repos": [{"name": r["name"], "stars": r["stargazers_count"], "lang": r["language"],
                                    "url": r["html_url"]} for r in repos],
            "languages": dict(lang_bytes.most_common()), "commits": commits, "prs": pr_list,
            "pr_total": pr_total, "issues": issues, "reviewed": reviewed}


def derive(d: dict) -> dict:
    days = [(dt.date.fromisoformat(a), c) for a, c in d["days"]]
    longest = run = 0
    for _, c in days:
        run = run + 1 if c else 0
        longest = max(longest, run)
    seq = days[:-1] if days and days[-1][1] == 0 else days
    cur = 0
    for _, c in reversed(seq):
        if not c:
            break
        cur += 1
    weeks, index = [], {}
    if days:
        first = days[0][0] - dt.timedelta(days=(days[0][0].weekday() + 1) % 7)  # Sunday on or before
        for day, c in days:
            w = (day - first).days // 7
            while len(weeks) <= w:
                weeks.append({"start": (first + dt.timedelta(weeks=len(weeks))).isoformat(), "total": 0,
                              "commits": Counter(), "prs": []})
            weeks[w]["total"] += c
            index[day] = w
    for c in d["commits"]:
        w = index.get(dt.date.fromisoformat(c["date"]))
        if w is not None:
            weeks[w]["commits"][c["repo"]] += 1
    for p in d["prs"]:
        w = index.get(dt.date.fromisoformat(p["date"]))
        if w is not None:
            weeks[w]["prs"].append(p)
    for w in weeks:
        w["commits"] = dict(w["commits"].most_common())
    best = max(days, key=lambda x: x[1]) if days else (dt.date.today(), 0)
    weekday = [0] * 7
    for day, c in days:
        weekday[(day.weekday() + 1) % 7] += c  # Sun..Sat
    counts = [c for _, c in days]
    last30, prev30 = sum(counts[-30:]), sum(counts[-60:-30])
    change = (last30 - prev30) / prev30 if prev30 else None
    merged = sum(1 for p in d["prs"] if p["merged"])
    return {"total": sum(counts), "active": sum(1 for c in counts if c), "span": len(days),
            "current": cur, "longest": longest, "best_day": [best[0].isoformat(), best[1]],
            "weeks": weeks, "weekday": weekday, "commit_total": len(d["commits"]),
            "repos_committed": len({c["repo"] for c in d["commits"]}), "merged": merged,
            "pr_count": len(d["prs"]), "last30": last30, "prev30": prev30, "change30": change}


# ───────────────────────── svg helpers ─────────────────────────
def esc(s) -> str:
    return html.escape(str(s))


def frame(w: int, h: int, body: str, title: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'role="img" aria-label="{esc(title)}"><title>{esc(title)}</title>'
            f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="18" fill="{CARD}" stroke="{LINE}"/>'
            f'{body}</svg>\n')


def text(x, y, s, size=13, fill=INK, weight=400, anchor="start", ls=0):
    extra = f' letter-spacing="{ls}"' if ls else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" fill="{fill}" font-family="{FONT}" font-size="{size}" '
            f'font-weight="{weight}" text-anchor="{anchor}"{extra}>{esc(s)}</text>')


def tw(s: str, size: float, weight: int = 400) -> float:
    """Rough text width for layout (errs wide, so system-font differences never collide)."""
    narrow = sum(1 for ch in s if ch in "il.,:;'|1 ")
    return (len(s) - narrow * .55) * size * (.6 if weight >= 600 else .56)


def rrect(x, y, w, h, r, fill, stroke=None):
    s = f' stroke="{stroke}"' if stroke else ""
    return f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{r}" fill="{fill}"{s}/>'


def mix(a: str, b: str, t: float) -> str:
    """t of colour a over colour b."""
    ca = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    cb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x * t + y * (1 - t)):02x}" for x, y in zip(ca, cb))


def icon_uri(name: str) -> str:
    raw = (ICONS / f"{name}.svg").read_text().replace("#242938", "#262626")
    return "data:image/svg+xml;base64," + base64.b64encode(raw.encode()).decode()


def num(n: int) -> str:
    return f"{n:,}"


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def fmt_day(iso: str) -> str:
    d = dt.date.fromisoformat(iso[:10])
    return f"{d.strftime('%b')} {d.day}"


def arc(cx, cy, r, a0, a1) -> str:
    """SVG arc path from angle a0 to a1 (degrees, 0 = 3 o'clock, clockwise)."""
    x0, y0 = cx + r * math.cos(math.radians(a0)), cy + r * math.sin(math.radians(a0))
    x1, y1 = cx + r * math.cos(math.radians(a1)), cy + r * math.sin(math.radians(a1))
    large = 1 if (a1 - a0) % 360 > 180 else 0
    return f"M{x0:.2f},{y0:.2f} A{r},{r} 0 {large} 1 {x1:.2f},{y1:.2f}"


# ───────────────────────── cards ─────────────────────────
def header() -> str:
    h = 128
    body = (f'<circle cx="64" cy="64" r="32" fill="{TILE}" stroke="{LINE}"/>'
            + text(64, 71, "KN", 19, INK, 600, "middle")
            + text(116, 60, "Khubaib Nazeer", 32, INK, 600, ls=-.5)
            + text(117, 89, "Software developer · learning AI engineering", 16, MUTED)
            + text(W - 32, 70, "khubaibnazeer.me", 13.5, FAINT, 400, "end"))
    return frame(W, h, body, "Khubaib Nazeer — Software developer · learning AI engineering")


SOCIAL = {
    "portfolio": '<circle cx="26" cy="26" r="9" fill="none" stroke="{c}" stroke-width="1.7"/><path d="M17 26h18M26 17c3 3 3 15 0 18M26 17c-3 3-3 15 0 18" fill="none" stroke="{c}" stroke-width="1.7"/>',
    "linkedin": '<path fill="{c}" d="M18.5 22h3.4v11h-3.4zM20.2 16.6a2 2 0 1 1 0 4 2 2 0 0 1 0-4zM24.2 22h3.3v1.5h.05c.46-.87 1.58-1.8 3.26-1.8 3.49 0 4.13 2.3 4.13 5.28V33h-3.4v-5.4c0-1.29-.03-2.95-1.8-2.95-1.8 0-2.07 1.4-2.07 2.86V33h-3.4z"/>',
    "email": '<rect x="16" y="19" width="20" height="14" rx="2.5" fill="none" stroke="{c}" stroke-width="1.7"/><path d="M17 20.5l9 6.5 9-6.5" fill="none" stroke="{c}" stroke-width="1.7" stroke-linejoin="round"/>',
    "x": '<path fill="{c}" d="M29.6 17h3.1l-6.8 7.8 8 10.2h-6.3l-4.9-6.4-5.6 6.4H14l7.3-8.3L13.7 17h6.4l4.4 5.9zm-1.1 16.2h1.7L19.2 18.7h-1.8z"/>',
}


def social(name: str) -> str:
    body = f'<circle cx="26" cy="26" r="25.5" fill="{CARD}" stroke="{LINE}"/>' + SOCIAL[name].replace("{c}", INK)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="52" height="52" viewBox="0 0 52 52" role="img" '
            f'aria-label="{name}"><title>{name}</title>{body}</svg>\n')


TOOLKIT = [
    ("Languages", ["c", "cpp", "py", "js", "ts", "rust", "assembly"]),
    ("Frontend", ["html", "css", "tailwind", "bootstrap", "react"]),
    ("Backend and data", ["nodejs", "express", "postgres", "mongodb", "mongoose", "mongodb-atlas"]),
    ("Tools", ["git", "github", "vscode", "pycharm", "postman"]),
    ("AI tools", ["claude-code", "codex", "hark-pro"]),
]


def toolkit() -> str:
    size, gap, row_h, top = 36, 12, 60, 12
    h = top * 2 + row_h * len(TOOLKIT)
    body = ""
    for r, (label, icons) in enumerate(TOOLKIT):
        y = top + r * row_h
        if r:
            body += f'<line x1="28" y1="{y}" x2="{W - 28}" y2="{y}" stroke="{LINE}"/>'
        body += text(28, y + row_h / 2 + 5, label, 13.5, MUTED)
        for i, name in enumerate(icons):
            body += (f'<image x="{200 + i * (size + gap)}" y="{y + (row_h - size) / 2}" width="{size}" '
                     f'height="{size}" href="{icon_uri(name)}"/>')
        if label == "AI tools":
            body += text(200 + len(icons) * (size + gap) + 8, y + row_h / 2 + 5,
                         "Claude Code, Codex, Hark Pro", 13.5, INK)
    return frame(W, h, body, "Toolkit")


PROJECTS = [
    ("GitAtlas", "Turns any GitHub repo into a 3D world: a city view, dependency graphs and commit history.",
     ["React", "Three.js", "TypeScript"], "gitatlas"),
    ("Thruline", "Shared memory, a decision log and a review queue for AI coding agents. One Rust binary.",
     ["Rust", "TypeScript", "MCP"], "thruline"),
    ("Selvard", "Android security app. Link, permission and DNS checks all run on the device.",
     ["Kotlin", "Android"], "selvard"),
    ("CogniVision", "Detects attention and cheating behaviour in classroom video, at 90.1% validation accuracy.",
     ["PyTorch", "YOLOv8", "FastAPI"], "cognivision"),
    ("Bite Balance", "Meal planner with nutrition tracking, JWT auth and a PostgreSQL API.",
     ["React", "Node.js", "PostgreSQL"], "bite-balance"),
    ("POP Rush", "Balloon-popping arcade game written in x86 Assembly, with three game modes.",
     ["x86 Assembly", "DOS"], "pop-rush"),
]


def wrap(s: str, n: int) -> list[str]:
    out, line = [], ""
    for word in s.split():
        if line and len(line) + len(word) + 1 > n:
            out.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    return out + [line]


def project(i: int) -> str:
    name, desc, stack, _ = PROJECTS[i]
    w, h = 410, 176
    arrow = (f'<path d="M{w - 40},{46} L{w - 30},{36} M{w - 38},{36} H{w - 30} V{44}" fill="none" '
             f'stroke="{FAINT}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>')
    body = text(24, 44, name, 18, INK, 600) + arrow
    body += "".join(text(24, 74 + j * 20, ln, 13.5, MUTED) for j, ln in enumerate(wrap(desc, 48)[:3]))
    x = 24
    for s in stack:
        cw = tw(s, 12) + 20
        body += rrect(x, h - 44, cw, 24, 8, TILE, LINE) + text(x + cw / 2, h - 28, s, 12, MUTED, 400, "middle")
        x += cw + 8
    return frame(w, h, body, name)


def now() -> str:
    h = 160
    tiles = [("Building", "Oxyn UI", ["Rust UI components for AI agents,", "co-built with Ismail Qureshi."]),
             ("Learning", "AI engineering", ["RAG, agents and evals."])]
    body = ""
    tw_ = (W - 28 * 2 - 12) / 2
    for i, (label, title, sub) in enumerate(tiles):
        x = 28 + i * (tw_ + 12)
        body += rrect(x, 24, tw_, h - 48, 14, TILE)
        body += text(x + 20, 52, label, 12.5, MUTED) + text(x + 20, 78, title, 18, INK, 600)
        body += "".join(text(x + 20, 104 + j * 19, ln, 13, MUTED) for j, ln in enumerate(sub))
    return frame(W, h, body, "Now: building Oxyn UI, learning AI engineering")


def overview(d: dict, x: dict) -> str:
    h = 312
    gen = d.get("generated", "")[:10] or dt.date.today().isoformat()
    g = dt.date.fromisoformat(gen)
    body = text(28, 42, "Contributions in the last year", 14, MUTED)
    body += text(W - 28, 42, f"Updated {g.day} {g.strftime('%b %Y')}", 12, FAINT, 400, "end")
    big = num(x["total"])
    body += text(28, 96, big, 46, INK, 600, ls=-1)
    if x["change30"] is not None:
        ch = x["change30"]
        label = f"{'+' if ch >= 0 else '−'}{abs(ch) * 100:.1f}%"
        pw = tw(label, 13, 600) + 18
        body += rrect(28, 112, pw, 24, 8, POS_BG if ch >= 0 else NEG_BG)
        body += text(28 + pw / 2, 129, label, 13, POS if ch >= 0 else NEG, 600, "middle")
        body += text(28 + pw + 10, 129, "last 30 days vs the 30 before", 12.5, FAINT)

    # most active weekdays: rounded bars on tracks
    wd, peak = x["weekday"], max(x["weekday"] + [1])
    bx, by, bh, bw, pitch = 430, 52, 76, 16, 26
    body += text(bx, 42, "By weekday", 12.5, FAINT)
    for i, v in enumerate(wd):
        cx = bx + i * pitch
        body += rrect(cx, by, bw, bh, 8, TRACK)
        vh = max(bw, bh * v / peak)
        body += rrect(cx, by + bh - vh, bw, vh, 8, ACCENT if v == peak else "#525252")
        body += text(cx + bw / 2, by + bh + 18, "SMTWTFS"[i], 11.5, FAINT, 400, "middle")

    # pull request merge rate: half gauge
    merge = x["merged"] / x["pr_count"] if x["pr_count"] else 0
    gx, gy, gr = 718, 120, 64
    body += f'<path d="{arc(gx, gy, gr, 180, 360)}" fill="none" stroke="{TRACK}" stroke-width="12" stroke-linecap="round"/>'
    if merge > 0:
        body += (f'<path d="{arc(gx, gy, gr, 180, 180 + 180 * min(merge, .999))}" fill="none" stroke="{ACCENT}" '
                 f'stroke-width="12" stroke-linecap="round"/>')
    body += text(gx, gy - 14, f"{round(merge * 100)}%", 24, INK, 600, "middle")
    body += text(gx, gy + 6, "PRs merged", 12, MUTED, 400, "middle")

    tiles = [("Commits", num(x["commit_total"]), f"in {x['repos_committed']} repos"),
             ("Pull requests", num(d["pr_total"]), f"{x['merged']} merged"),
             ("Active days", num(x["active"]), f"of the last {x['span']}"),
             ("Top streak", f"{x['longest']} days", "longest run"),
             ("Current streak", f"{x['current']} days", "and counting" if x["current"] else "starts today"),
             ("Best day", num(x["best_day"][1]), fmt_day(x["best_day"][0]))]
    tx0, ty, gap = 28, 168, 10
    tw_ = (W - 56 - gap * 5) / 6
    for i, (k, v, sub) in enumerate(tiles):
        tx = tx0 + i * (tw_ + gap)
        body += rrect(tx, ty, tw_, 116, 14, TILE)
        body += (text(tx + 16, ty + 30, k, 12, MUTED) + text(tx + 16, ty + 70, v, 22, INK, 600)
                 + text(tx + 16, ty + 94, sub, 12, FAINT))
    return frame(W, h, body, "GitHub overview")


def heat_levels(days: list[tuple[str, int]]):
    nz = sorted(c for _, c in days if c)
    if not nz:
        return lambda c: 0
    q = [nz[min(len(nz) - 1, int(len(nz) * f))] for f in (.25, .5, .75)]
    return lambda c: 0 if c == 0 else 1 if c <= q[0] else 2 if c <= q[1] else 3 if c <= q[2] else 4


RAMP = [TRACK, mix(ACCENT, CARD, .3), mix(ACCENT, CARD, .52), mix(ACCENT, CARD, .76), ACCENT]


def heatmap(d: dict, x: dict) -> str:
    h = 236
    days = d["days"]
    lvl = heat_levels(days)
    first = dt.date.fromisoformat(days[0][0])
    first -= dt.timedelta(days=(first.weekday() + 1) % 7)
    gx, gy, pitch, cell = 62, 76, 14.0, 11
    body = text(28, 42, "Activity", 14, MUTED)
    body += text(W - 28, 42, f"{num(x['total'])} contributions on {x['active']} days", 12.5, FAINT, 400, "end")
    last_month = None
    for iso, c in days:
        day = dt.date.fromisoformat(iso)
        col, row = (day - first).days // 7, (day.weekday() + 1) % 7
        cx = gx + col * pitch
        body += rrect(cx, gy + row * pitch, cell, cell, 3, RAMP[lvl(c)])
        if row == 0 and day.month != last_month and day.day <= 7 and col < 52:
            body += text(cx, gy - 10, day.strftime("%b"), 11.5, FAINT)
            last_month = day.month
    for row, lab in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        body += text(28, gy + row * pitch + 9.5, lab, 11.5, FAINT)
    ly = gy + 7 * pitch + 30
    body += text(28, ly, f"Top streak {x['longest']} days  ·  Current streak {x['current']} days", 12.5, FAINT)
    lx = W - 28 - 5 * 15 - 34
    body += text(lx - 8, ly, "Less", 11.5, FAINT, 400, "end")
    for i, col in enumerate(RAMP):
        body += rrect(lx + i * 15, ly - 10, 11, 11, 3, col)
    body += text(lx + 5 * 15 + 4, ly, "More", 11.5, FAINT)
    return frame(W, h, body, "Contribution heatmap")


def activity(d: dict, x: dict) -> str:
    h = 262
    weeks = x["weeks"][-53:]
    n = len(weeks)
    left, right, top, ph = 28, 28, 76, 110
    pitch = (W - left - right) / n
    bw = min(9.0, pitch * .62)
    peak = max([wk["total"] for wk in weeks] + [1])
    pr_peak = max([len(wk["prs"]) for wk in weeks] + [1])
    avg = sum(wk["total"] for wk in weeks) / max(1, n)
    bi = max(range(n), key=lambda i: weeks[i]["total"])
    body = text(28, 42, "Weekly contributions", 14, MUTED)
    body += (rrect(W - 260, 32, 10, 10, 3, ACCENT) + text(W - 244, 41, "Contributions", 12, FAINT)
             + rrect(W - 140, 32, 10, 10, 3, "#737373") + text(W - 124, 41, "Pull requests", 12, FAINT))
    body += text(28, 62, f"{avg:.0f} a week on average, peak {num(weeks[bi]['total'])} in the week of "
                         f"{fmt_day(weeks[bi]['start'])}", 12.5, FAINT)
    pr_top = top + ph + 12
    last = None
    for i, wk in enumerate(weeks):
        cx = left + i * pitch + (pitch - bw) / 2
        body += rrect(cx, top, bw, ph, bw / 2, TRACK)
        if wk["total"]:
            vh = max(bw, ph * wk["total"] / peak)
            body += rrect(cx, top + ph - vh, bw, vh, bw / 2, ACCENT)
        npr = len(wk["prs"])
        body += rrect(cx, pr_top, bw, 24, bw / 2, TRACK)
        if npr:
            vh = max(bw, 24 * npr / pr_peak)
            body += rrect(cx, pr_top + 24 - vh, bw, vh, bw / 2, "#737373")
        m = wk["start"][5:7]
        if m != last and 0 < i < n - 2:
            body += text(cx + bw / 2, h - 22, dt.date.fromisoformat(wk["start"]).strftime("%b"), 11.5, FAINT,
                         400, "middle")
        last = m
    return frame(W, h, body, "Weekly contributions and pull requests")


def languages(d: dict) -> str:
    h = 276
    items = list(d["languages"].items())
    total = sum(v for _, v in items) or 1
    top = items[:7]
    rest = sum(v for _, v in items[7:])
    if rest:
        top.append(("Other", rest))
    cx, cy, r, sw = 136, 146, 70, 18
    body = text(28, 42, "Languages by code size", 14, MUTED)
    body += f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{TRACK}" stroke-width="{sw}"/>'
    start, gapdeg = -90.0, 2.2 if len(top) > 1 else 0
    for i, (name, v) in enumerate(top):
        span = 360 * v / total
        if span - gapdeg > .4:
            body += (f'<path d="{arc(cx, cy, r, start + gapdeg / 2, start + span - gapdeg / 2)}" fill="none" '
                     f'stroke="{PALETTE[i]}" stroke-width="{sw}"/>')
        start += span
    body += text(cx, cy + 4, f"{top[0][1] / total * 100:.0f}%", 28, INK, 600, "middle")
    body += text(cx, cy + 26, top[0][0], 13, MUTED, 400, "middle")
    lead = top[0][1] / total
    for i, (name, v) in enumerate(top):
        col, row = i // 4, i % 4
        lx, ly = 278 + col * 276, 84 + row * 42
        frac = v / total
        body += rrect(lx, ly - 10, 10, 10, 3, PALETTE[i]) + text(lx + 18, ly, name, 14, INK, 500)
        body += text(lx + 248, ly, f"{frac * 100:.1f}%", 13, MUTED, 400, "end")
        body += rrect(lx + 18, ly + 9, 230, 6, 3, TRACK)
        body += rrect(lx + 18, ly + 9, max(6, 230 * frac / lead), 6, 3, PALETTE[i])
    repos = len([r for r in d["repos"] if r["name"].lower() != USER.lower()])
    body += text(278, h - 22, f"{human_bytes(total)} of code across {repos} repositories", 12.5, FAINT)
    return frame(W, h, body, "Languages by code size")


def main() -> None:
    CARDS.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)
    prev = previous()
    cache = os.environ.get("PROFILE_CACHE")
    if cache and Path(cache).exists():
        d = json.loads(Path(cache).read_text())
    else:
        try:
            d = gather(prev)
        except Exception as e:  # noqa: BLE001
            if not prev or not prev["days"]:
                raise
            warn(f"could not refresh GitHub data ({e}); rebuilding cards from the last good data "
                 f"({prev['generated'][:10]})")
            d = prev
        if cache:
            Path(cache).write_text(json.dumps(d))
    x = derive(d)
    out = {"header.svg": header(), "toolkit.svg": toolkit(), "now.svg": now(),
           "overview.svg": overview(d, x), "calendar.svg": heatmap(d, x),
           "activity.svg": activity(d, x), "languages.svg": languages(d)}
    out.update({f"social-{n}.svg": social(n) for n in SOCIAL})
    out.update({f"project-{p[3]}.svg": project(i) for i, p in enumerate(PROJECTS)})
    for name, body in out.items():
        (CARDS / name).write_text(body, encoding="utf-8")
    dash = {"user": d["user"], "generated": d["generated"], "derived": {k: v for k, v in x.items() if k != "weeks"},
            "weeks": x["weeks"], "days": d["days"], "languages": d["languages"], "pr_total": d["pr_total"],
            "issues": d["issues"], "reviewed": d["reviewed"], "repos": d["repos"]}
    (DOCS / "data.json").write_text(json.dumps(dash, separators=(",", ":")), encoding="utf-8")
    kb = sum(len(b.encode()) for b in out.values()) / 1024
    print(f"wrote {len(out)} cards ({kb:.0f} KB) and docs/data.json")


if __name__ == "__main__":
    main()
