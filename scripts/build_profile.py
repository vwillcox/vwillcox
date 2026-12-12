#!/usr/bin/env python3
"""Rebuild the live parts of the GitHub profile README.

Standard library only, so the Action needs no installs. Reads profile.json,
asks the GitHub API (public data only) and the blog feed, then:

  * rewrites the marked sections of README.md
  * writes assets/header-{dark,light}.svg and assets/activity-{dark,light}.svg

Every section fails soft: if a fetch breaks, that section keeps its old text.
Run locally with:  GITHUB_TOKEN=$(gh auth token) python3 scripts/build_profile.py
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "profile.json").read_text())
USER = CFG["user"]
TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
NOW = dt.datetime.now(dt.timezone.utc)
UA = "profile-readme-builder"

# --------------------------------------------------------------------------- fetch


def _request(url: str, data: bytes | None = None, accept: str = "application/vnd.github+json"):
    headers = {"User-Agent": UA, "Accept": accept}
    if TOKEN and url.startswith("https://api.github.com"):
        headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def gh(path: str):
    return json.loads(_request(f"https://api.github.com{path}"))


def gql(query: str, variables: dict):
    if not TOKEN:
        raise RuntimeError("GraphQL needs GITHUB_TOKEN")
    body = json.dumps({"query": query, "variables": variables}).encode()
    out = json.loads(_request("https://api.github.com/graphql", data=body))
    if out.get("errors"):
        raise RuntimeError(out["errors"])
    return out["data"]


def pmap(fn, items, workers=8):
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(fn, items))


def iso(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def short_date(d: dt.datetime) -> str:
    return f"{d.day} {d:%b}" if d.year == NOW.year else f"{d.day} {d:%b %Y}"


def clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= n:
        return text
    cut = text[: n - 1]
    if " " in cut[n // 2:]:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,.;:-–—+&") + "…"


def esc(text) -> str:
    return html.escape(str(text), quote=True)


def freshness(d: dt.datetime) -> str:
    age = (NOW - d).days
    return "🟢" if age < 7 else "🟡" if age < 31 else ""


# --------------------------------------------------------------------------- data


def load_repos() -> dict[str, dict]:
    """Public repos only: /users/<name>/repos never returns private ones."""
    repos, page = [], 1
    while True:
        batch = gh(f"/users/{USER}/repos?type=owner&sort=pushed&per_page=100&page={page}")
        repos += batch
        if len(batch) < 100:
            break
        page += 1
    return {r["name"]: r for r in repos if not r.get("private")}


def own_active(repos: dict) -> list[dict]:
    skip = set(CFG.get("now_exclude", []))
    live = [r for r in repos.values() if not r["fork"] and not r["archived"] and r["name"] not in skip]
    return sorted(live, key=lambda r: r["pushed_at"], reverse=True)


def last_commit(repo: dict) -> dict | None:
    try:
        commits = gh(f"/repos/{USER}/{repo['name']}/commits?per_page=8")
    except urllib.error.HTTPError:
        return None  # empty repo
    for c in commits:
        msg = c["commit"]["message"].splitlines()[0].strip()
        if msg.lower().startswith("merge "):
            continue
        return {"msg": msg, "date": iso(c["commit"]["committer"]["date"]), "url": c["html_url"]}
    return None


def latest_release(repo: dict) -> dict | None:
    try:
        rels = gh(f"/repos/{USER}/{repo['name']}/releases?per_page=5")
    except urllib.error.HTTPError:
        return None
    for r in rels:
        if r.get("draft") or not r.get("published_at"):
            continue
        return {"repo": repo["name"], "tag": r["tag_name"], "date": iso(r["published_at"]), "url": r["html_url"]}
    return None


def languages(repo: dict) -> dict[str, float]:
    """Each repo counts once, split by its own byte shares, so one huge repo can't swamp the bar."""
    try:
        langs = gh(f"/repos/{USER}/{repo['name']}/languages")
    except urllib.error.HTTPError:
        return {}
    total = sum(langs.values()) or 1
    return {k: v / total for k, v in langs.items()}


CAL_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks { contributionDays { date contributionCount } }
      }
    }
  }
}"""


def calendar() -> dict:
    data = gql(CAL_QUERY, {"login": USER})["user"]["contributionsCollection"]["contributionCalendar"]
    days = [(dt.date.fromisoformat(d["date"]), d["contributionCount"])
            for w in data["weeks"] for d in w["contributionDays"]]
    weeks = [(dt.date.fromisoformat(w["contributionDays"][0]["date"]),
              sum(d["contributionCount"] for d in w["contributionDays"])) for w in data["weeks"]]
    longest = run = 0
    for _, n in days:
        run = run + 1 if n else 0
        longest = max(longest, run)
    current = 0
    for i, (_, n) in enumerate(reversed(days)):
        if n:
            current += 1
        elif i > 0:  # today with nothing yet doesn't break the streak
            break
    active_days = sum(1 for _, n in days if n)
    return {"total": data["totalContributions"], "weeks": weeks, "longest": longest,
            "current": current, "active_days": active_days}


def blog_posts() -> list[dict]:
    raw = urllib.request.urlopen(
        urllib.request.Request(CFG["blog_feed"], headers={"User-Agent": UA}), timeout=20).read()
    root = ET.fromstring(raw)
    posts = []
    for item in root.iter("item"):
        posts.append({"title": item.findtext("title", "").strip(),
                      "url": item.findtext("link", "").strip(),
                      "date": parsedate_to_datetime(item.findtext("pubDate"))})
    posts.sort(key=lambda p: p["date"], reverse=True)
    return posts[: CFG.get("blog_count", 4)]


# --------------------------------------------------------------------------- markdown


def repo_link(name: str) -> str:
    return f"https://github.com/{USER}/{name}"


def md_now(active: list[dict], commits: dict) -> str:
    rows = []
    for r in active:
        c = commits.get(r["name"])
        when = c["date"] if c and c["date"] > iso(r["pushed_at"]) else iso(r["pushed_at"])
        lang = r.get("language") or ""
        desc = clip(r.get("description") or "", 110)
        note = ""
        if c:
            note = f'<br><sub>↳ <a href="{esc(c["url"])}">{esc(clip(c["msg"], 72))}</a></sub>'
        rows.append(
            "<tr>"
            f'<td>{freshness(when)}&nbsp;<a href="{repo_link(r["name"])}"><b>{esc(r["name"])}</b></a>'
            + (f'<br><sub>{esc(lang)}</sub>' if lang else "") + "</td>"
            f"<td>{esc(desc)}{note}</td>"
            f'<td align="right"><sub>{short_date(when).replace(" ", "&nbsp;")}</sub></td>'
            "</tr>")
    return ('<table>\n<tr><th align="left">Project</th><th align="left">What it is · last change</th>'
            '<th align="right">Pushed</th></tr>\n' + "\n".join(rows) + "\n</table>")


def md_releases(rels: list[dict]) -> str:
    if not rels:
        return "<sub>No releases in the last few months.</sub>"
    parts = [f'<a href="{esc(r["url"])}"><code>{esc(r["repo"])} {esc(r["tag"])}</code></a>'
             f'&nbsp;<sub>{short_date(r["date"])}</sub>' for r in rels]
    return "🚀 <b>Fresh releases:</b>&nbsp; " + " &nbsp;·&nbsp; ".join(parts)


def md_groups(repos: dict) -> str:
    cells = []
    for g in CFG["groups"]:
        lines = []
        for name, blurb in g["items"]:
            r = repos.get(name)
            if not r:  # private, renamed or gone: never show it
                print(f"  note: {name} is not a public repo, skipped", file=sys.stderr)
                continue
            extras = []
            if r["stargazers_count"]:
                extras.append(f"★&nbsp;{r['stargazers_count']}")
            dot = freshness(iso(r["pushed_at"]))
            if dot:
                extras.append(dot)
            meta = (" <sub>" + " ".join(extras) + "</sub>") if extras else ""
            lines.append(f'<a href="{repo_link(name)}"><b>{esc(name)}</b></a>{meta}'
                         f"<br><sub>{esc(blurb)}</sub>")
        if lines:
            cells.append(f"<h4>{esc(g['title'])}</h4>\n" + "<br>\n".join(lines))
    rows = []
    for i in range(0, len(cells), 2):
        pair = cells[i:i + 2]
        tds = "".join(f'<td valign="top" width="50%">\n{c}\n</td>' for c in pair)
        if len(pair) == 1:
            tds = tds.replace('<td valign="top" width="50%">', '<td valign="top" colspan="2">')
        rows.append(f"<tr>{tds}</tr>")
    return "<table>\n" + "\n".join(rows) + "\n</table>"


def md_blog(posts: list[dict]) -> str:
    return "\n".join(f'- <sub>{short_date(p["date"])}</sub> &nbsp;[{p["title"]}]({p["url"]})' for p in posts)


# --------------------------------------------------------------------------- svg

SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,'Liberation Mono',monospace"

THEMES = {
    "dark": {"bg": "#0f141b", "panel": "#161b22", "border": "#30363d", "text": "#e6edf3",
             "muted": "#8b949e", "faint": "#262d36", "accent": "#f2a600", "accent2": "#4fc3d9",
             "bar": "#f2a600",
             "series": ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"],
             "other": "#6e7681"},
    "light": {"bg": "#ffffff", "panel": "#f6f8fa", "border": "#d0d7de", "text": "#1f2328",
              "muted": "#59636e", "faint": "#e4e8ec", "accent": "#b45309", "accent2": "#0e7490",
              "bar": "#c26a00",
              "series": ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"],
              "other": "#8c959f"},
}


def svg_header(t: dict, now_repo: dict | None, cal: dict | None, public_count: int) -> str:
    import math

    W, H = 900, 240
    cx, cy = 125, 120
    parts = []

    def ring(radius: float, count: int, period: float, size: float, clockwise: bool, cls: str):
        for i in range(count):
            ang = (i / count) * 2 * math.pi - math.pi / 2
            x, y = cx + radius * math.cos(ang), cy + radius * math.sin(ang)
            deg = math.degrees(ang) + (90 if clockwise else -90)
            s = size
            path = f"M{-s * .55:.1f},{-s:.1f} L{s * .55:.1f},0 L{-s * .55:.1f},{s:.1f}"
            step = i if clockwise else (count - i)
            delay = -(period - step * period / count)
            parts.append(f'<path class="{cls}" d="{path}" transform="translate({x:.1f},{y:.1f}) rotate({deg:.1f})" '
                         f'style="animation-delay:{delay:.2f}s"/>')

    ring(92, 30, 3.6, 6.5, True, "c1")
    ring(66, 20, 2.8, 5.0, False, "c2")

    rows = []
    if now_repo:
        rows.append(("NOW", f"{now_repo['name']} · {clip(now_repo.get('description') or '', 60 - len(now_repo['name']))}"))
    if cal:
        rows.append(("YEAR", f"{cal['total']:,} contributions · {cal['active_days']} active days · {public_count} public repos"))
    rows.append(("BASE", f"{CFG['location']} · {CFG['site']}"))

    row_svg = []
    y0 = 142
    for i, (label, value) in enumerate(rows):
        y = y0 + i * 24
        row_svg.append(f'<text x="262" y="{y}" class="lbl">{esc(label)}</text>'
                       f'<text x="318" y="{y}" class="val">{esc(value)}</text>')
    y_prompt = y0 + len(rows) * 24
    row_svg.append(f'<text x="262" y="{y_prompt}" class="lbl">~ $<tspan class="cur" dx="6">█</tspan></text>')

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-labelledby="t d">
<title id="t">{esc(CFG['name'])}</title>
<desc id="d">{esc(CFG['tagline'])} {' · '.join(f'{a}: {b}' for a, b in rows)}</desc>
<style>
.c1,.c2{{fill:none;stroke:{t['faint']};stroke-width:2.6;stroke-linecap:round;stroke-linejoin:round}}
.c1{{animation:sweep1 3.6s linear infinite}}
.c2{{animation:sweep2 2.8s linear infinite}}
@keyframes sweep1{{0%{{stroke:{t['accent']}}}25%{{stroke:{t['faint']}}}100%{{stroke:{t['faint']}}}}}
@keyframes sweep2{{0%{{stroke:{t['accent2']}}}30%{{stroke:{t['faint']}}}100%{{stroke:{t['faint']}}}}}
.name{{font:700 34px {SANS};fill:{t['text']}}}
.tag{{font:400 16px {SANS};fill:{t['muted']}}}
.lbl{{font:700 12.5px {MONO};fill:{t['accent']};letter-spacing:1px}}
.val{{font:400 13.5px {MONO};fill:{t['text']}}}
.init{{font:700 26px {MONO};fill:{t['text']};letter-spacing:2px}}
.cur{{fill:{t['accent']};animation:blink 1.1s steps(1) infinite}}
@keyframes blink{{50%{{fill-opacity:0}}}}
@media (prefers-reduced-motion:reduce){{.c1,.c2,.cur{{animation:none}}}}
</style>
<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="14" fill="{t['panel']}" stroke="{t['border']}"/>
<circle cx="{cx}" cy="{cy}" r="106" fill="none" stroke="{t['faint']}" stroke-width="1"/>
<circle cx="{cx}" cy="{cy}" r="50" fill="{t['bg']}" stroke="{t['border']}" stroke-width="1"/>
{''.join(parts)}
<text x="{cx}" y="{cy + 9}" text-anchor="middle" class="init">VW</text>
<text x="260" y="66" class="name">{esc(CFG['name'])}</text>
<text x="261" y="94" class="tag">{esc(CFG['tagline'])}</text>
<line x1="262" y1="113" x2="{W - 36}" y2="113" stroke="{t['border']}"/>
{''.join(row_svg)}
</svg>
"""


def bar_path(x: float, y_base: float, w: float, h: float, r: float = 4) -> str:
    """Column anchored to the baseline with only the data end rounded."""
    r = min(r, w / 2, h)
    top = y_base - h
    return (f"M{x:.1f},{y_base:.1f} V{top + r:.1f} Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{top:.1f} {x + w:.1f},{top + r:.1f} V{y_base:.1f} Z")


def svg_activity(t: dict, cal: dict, langs: list[tuple[str, float]], lang_repos: int) -> str:
    W, H = 900, 318
    L, R = 40, 30
    plot_w = W - L - R
    base_y, plot_h = 196, 96
    weeks = cal["weeks"]
    n = len(weeks)
    slot = plot_w / n
    bw = max(3.0, slot - 4)
    peak = max(c for _, c in weeks) or 1
    # tidy gridline step
    step = next(s for s in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000) if peak / s <= 3)
    parts = []
    for v in range(step, peak + 1, step):
        y = base_y - plot_h * v / peak
        parts.append(f'<line x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}" stroke="{t["faint"]}" stroke-dasharray="2 4"/>'
                     f'<text x="{L - 8}" y="{y + 4:.1f}" class="ax" text-anchor="end">{v}</text>')
    peak_i = max(range(n), key=lambda i: weeks[i][1])
    last_month = None
    for i, (start, count) in enumerate(weeks):
        x = L + i * slot + (slot - bw) / 2
        if count:
            h = max(2.0, plot_h * count / peak)
            parts.append(f'<path d="{bar_path(x, base_y, bw, h)}" fill="{t["bar"]}"/>')
        if start.month != last_month and start.day <= 7:
            parts.append(f'<text x="{x:.1f}" y="{base_y + 18}" class="ax">{start:%b}</text>')
            last_month = start.month
    px = L + peak_i * slot + slot / 2
    py = base_y - plot_h
    parts.append(f'<text x="{px:.1f}" y="{py - 7:.1f}" class="pk" text-anchor="middle">{weeks[peak_i][1]}</text>')
    parts.append(f'<line x1="{L}" x2="{W - R}" y1="{base_y}" y2="{base_y}" stroke="{t["border"]}"/>')

    # language strip
    ly = 254
    total = sum(v for _, v in langs) or 1
    x = L
    gap = 2
    segs = []
    for i, (name, v) in enumerate(langs):
        w = plot_w * v / total
        color = t["other"] if name == "Other" else t["series"][i]
        segs.append((name, v / total, color, x, w))
        x += w
    clip_id = "langclip"
    strip = [f'<clipPath id="{clip_id}"><rect x="{L}" y="{ly}" width="{plot_w}" height="10" rx="4"/></clipPath>',
             f'<g clip-path="url(#{clip_id})">']
    for name, share, color, sx, sw in segs:
        strip.append(f'<rect x="{sx:.1f}" y="{ly}" width="{max(0.0, sw - gap):.1f}" height="10" fill="{color}"/>')
    strip.append("</g>")
    lx = L
    for name, share, color, _, _ in segs:
        label = f"{name} {share * 100:.0f}%"
        strip.append(f'<circle cx="{lx + 5}" cy="{ly + 31}" r="5" fill="{color}"/>'
                     f'<text x="{lx + 15}" y="{ly + 35}" class="lg">{esc(label)}</text>')
        lx += 30 + len(label) * 7.3

    stats = [(f"{cal['total']:,}", "contributions"), (str(cal["active_days"]), "active days"),
             (f"{cal['longest']}d", "longest streak"), (f"{cal['current']}d", "current streak")]
    stat_svg = []
    sx = W - R
    for value, label in reversed(stats):
        stat_svg.append(f'<text x="{sx}" y="44" class="sv" text-anchor="end">{esc(value)}</text>'
                        f'<text x="{sx}" y="60" class="sl" text-anchor="end">{esc(label)}</text>')
        sx -= 118

    desc = (f"{cal['total']} contributions in the last 12 months, {cal['active_days']} active days, "
            f"longest streak {cal['longest']} days, busiest week {weeks[peak_i][1]}. Languages: "
            + ", ".join(f"{n} {s * 100:.0f}%" for n, s, *_ in segs))
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-labelledby="t d">
<title id="t">Activity over the last 12 months</title>
<desc id="d">{esc(desc)}</desc>
<style>
.h{{font:600 16px {SANS};fill:{t['text']}}}
.sub{{font:400 12px {SANS};fill:{t['muted']}}}
.sv{{font:700 20px {SANS};fill:{t['text']}}}
.sl{{font:400 11px {SANS};fill:{t['muted']}}}
.ax{{font:400 11px {SANS};fill:{t['muted']}}}
.pk{{font:600 11px {SANS};fill:{t['text']}}}
.lg{{font:400 12px {SANS};fill:{t['text']}}}
</style>
<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="14" fill="{t['panel']}" stroke="{t['border']}"/>
<text x="{L - 10}" y="40" class="h">Contributions per week</text>
<text x="{L - 10}" y="59" class="sub">Last 12 months · updated {NOW:%-d %b %Y}</text>
{''.join(stat_svg)}
{''.join(parts)}
<text x="{L - 10}" y="{ly - 10}" class="sub">Languages across {lang_repos} projects pushed this year</text>
{''.join(strip)}
</svg>
"""


# --------------------------------------------------------------------------- readme


def replace_section(text: str, key: str, body: str) -> str:
    pat = re.compile(rf"(<!-- {key}:start -->)(.*?)(<!-- {key}:end -->)", re.S)
    if not pat.search(text):
        print(f"  warning: marker {key} not found in README", file=sys.stderr)
        return text
    return pat.sub(lambda m: f"{m.group(1)}\n{body}\n{m.group(3)}", text)


def section(name: str, fn):
    try:
        out = fn()
        print(f"  ok: {name}")
        return out
    except Exception:  # keep the old content for this section
        print(f"  FAILED: {name}\n{traceback.format_exc()}", file=sys.stderr)
        return None


def main() -> int:
    print(f"Building profile for {USER} at {NOW:%Y-%m-%d %H:%M} UTC")
    try:
        repos = load_repos()
    except Exception:
        traceback.print_exc()
        return 1
    active = own_active(repos)
    now_list = active[: CFG.get("now_count", 6)]

    commits = section("commits", lambda: dict(zip([r["name"] for r in now_list], pmap(last_commit, now_list)))) or {}

    def releases():
        found = [r for r in pmap(latest_release, active[:20]) if r]
        fresh = [r for r in found if (NOW - r["date"]).days <= CFG.get("release_days", 90)]
        return sorted(fresh, key=lambda r: r["date"], reverse=True)[: CFG.get("release_count", 4)]

    rels = section("releases", releases)

    def lang_mix():
        recent = [r for r in active if (NOW - iso(r["pushed_at"])).days <= 365]
        mix: dict[str, float] = {}
        for shares in pmap(languages, recent):
            for k, v in shares.items():
                mix[k] = mix.get(k, 0) + v
        top = sorted(mix.items(), key=lambda kv: kv[1], reverse=True)
        head, rest = top[:6], sum(v for _, v in top[6:])
        if rest:
            head.append(("Other", rest))
        return head, len(recent)

    langs = section("languages", lang_mix)
    cal = section("calendar", calendar)
    posts = section("blog", blog_posts)

    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    for mode, theme in THEMES.items():
        (assets / f"header-{mode}.svg").write_text(svg_header(theme, now_list[0] if now_list else None, cal, len(repos)))
        if cal and langs:
            (assets / f"activity-{mode}.svg").write_text(svg_activity(theme, cal, *langs))

    readme_path = ROOT / "README.md"
    old = readme_path.read_text()
    new = replace_section(old, "now", md_now(now_list, commits))
    if rels is not None:
        new = replace_section(new, "releases", md_releases(rels))
    new = replace_section(new, "projects", md_groups(repos))
    if posts:
        new = replace_section(new, "blog", md_blog(posts))

    # Only move the "updated" stamp when something else changed, so quiet days make no commit.
    strip_stamp = lambda s: re.sub(r"<!-- updated:start -->.*?<!-- updated:end -->", "", s, flags=re.S)
    if strip_stamp(new) != strip_stamp(old):
        new = replace_section(new, "updated", f"<sub>Refreshed by a GitHub Action · {NOW:%-d %b %Y, %H:%M} UTC</sub>")
    if new != old:
        readme_path.write_text(new)
        print("README updated")
    else:
        print("README unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
