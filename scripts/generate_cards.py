#!/usr/bin/env python3
"""Generate monochrome SVG profile cards from live GitHub GraphQL contribution data.

Uses Python standard library only so it runs in GitHub Actions with zero pip installs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

GRAPHQL_URL = "https://api.github.com/graphql"
DEFAULT_USERNAME = "Armaghan-Bashir-ch"
MONTH_NAMES = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

CONTRIBUTIONS_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
""".strip()


def resolve_token() -> str:
    for env_name in ("PROFILE_STATS_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        token = proc.stdout.strip()
        if token:
            return token
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass

    raise RuntimeError(
        "No GitHub token found. Set PROFILE_STATS_TOKEN or GITHUB_TOKEN, or authenticate via `gh auth login`."
    )


def rolling_twelve_months(today: dt.date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    total_months = today.year * 12 + (today.month - 1)
    for offset in range(11, -1, -1):
        idx = total_months - offset
        year, month0 = divmod(idx, 12)
        months.append((year, month0 + 1))
    return months


def fetch_contributions_from_profile_html(
    username: str, start_date: dt.date, end_date: dt.date
) -> list[tuple[dt.date, int]]:
    """Fetch day-by-day contribution counts directly from GitHub's public profile calendar.

    Unlike default Actions GITHUB_TOKEN GraphQL queries (which lack `read:user` and drop
    private-repo contributions), GitHub's public `/users/<login>/contributions` endpoint
    reflects the user's exact profile contribution graph including private contributions.
    """
    by_date: dict[dt.date, int] = {}
    for yr in range(start_date.year, end_date.year + 1):
        url = f"https://github.com/users/{username}/contributions?from={yr}-01-01&to={yr}-12-31"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"{username}-profile-cards",
                "Accept": "text/html,application/xhtml+xml",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", errors="replace")

        id_to_date = dict(
            re.findall(
                r'id="(contribution-day-component-[^"]+)"[^>]*data-date="(\d{4}-\d{2}-\d{2})"',
                html,
            )
        )
        if not id_to_date:
            id_to_date = {
                cid: d_str
                for d_str, cid in re.findall(
                    r'data-date="(\d{4}-\d{2}-\d{2})"[^>]*id="(contribution-day-component-[^"]+)"',
                    html,
                )
            }
        tooltips = re.findall(
            r'<tool-tip[^>]*for="(contribution-day-component-[^"]+)"[^>]*>([^<]+)</tool-tip>',
            html,
        )
        if not id_to_date or not tooltips:
            raise RuntimeError(f"Profile HTML calendar returned no day tooltips for {username} ({yr})")

        for cid, txt in tooltips:
            d_str = id_to_date.get(cid)
            if not d_str:
                continue
            day_date = dt.date.fromisoformat(d_str)
            if start_date <= day_date <= end_date:
                m = re.match(r"(\d+)\s+contribution", txt.strip())
                by_date[day_date] = int(m.group(1)) if m else 0

    if not by_date:
        raise RuntimeError(f"No contribution days parsed from profile HTML for {username}")

    days: list[tuple[dt.date, int]] = []
    cursor = start_date
    while cursor <= end_date:
        days.append((cursor, by_date.get(cursor, 0)))
        cursor += dt.timedelta(days=1)
    return days


def fetch_contributions(username: str, token: str | None, start_date: dt.date, end_date: dt.date) -> list[tuple[dt.date, int]]:
    try:
        return fetch_contributions_from_profile_html(username, start_date, end_date)
    except Exception as html_err:
        if not token:
            raise RuntimeError(f"Profile HTML fetch failed ({html_err}) and no GraphQL token available") from html_err

    payload = json.dumps(
        {
            "query": CONTRIBUTIONS_QUERY,
            "variables": {
                "login": username,
                "from": f"{start_date.isoformat()}T00:00:00Z",
                "to": f"{end_date.isoformat()}T23:59:59Z",
            },
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"{username}-profile-cards",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub GraphQL HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub GraphQL request failed: {exc}") from exc

    if body.get("errors"):
        raise RuntimeError(f"GitHub GraphQL errors: {body['errors']}")

    user = (body.get("data") or {}).get("user")
    if not user:
        raise RuntimeError(f"GitHub user not found: {username}")

    weeks = user["contributionsCollection"]["contributionCalendar"]["weeks"]
    by_date: dict[dt.date, int] = {}
    for week in weeks:
        for day in week["contributionDays"]:
            day_date = dt.date.fromisoformat(day["date"])
            if start_date <= day_date <= end_date:
                by_date[day_date] = int(day["contributionCount"])

    days: list[tuple[dt.date, int]] = []
    cursor = start_date
    while cursor <= end_date:
        days.append((cursor, by_date.get(cursor, 0)))
        cursor += dt.timedelta(days=1)
    return days


def compute_stats(
    days: list[tuple[dt.date, int]],
    rolling_start: dt.date,
    today: dt.date,
    months: list[tuple[int, int]],
) -> dict:
    rolling_days = [(d, c) for d, c in days if rolling_start <= d <= today]

    total_contributions = sum(c for _, c in rolling_days)
    active_days = sum(1 for _, c in rolling_days if c > 0)

    peak_streak = 0
    current_streak = 0
    for _, count in rolling_days:
        if count > 0:
            current_streak += 1
            if current_streak > peak_streak:
                peak_streak = current_streak
        else:
            current_streak = 0

    monthly_totals: dict[tuple[int, int], int] = {m: 0 for m in months}
    for day_date, count in days:
        key = (day_date.year, day_date.month)
        if key in monthly_totals:
            monthly_totals[key] += count

    series = [
        {
            "year": year,
            "month": month,
            "label": MONTH_NAMES[month - 1],
            "count": monthly_totals[(year, month)],
        }
        for year, month in months
    ]

    return {
        "total_contributions": total_contributions,
        "active_days": active_days,
        "peak_streak": peak_streak,
        "months": series,
    }


def monotone_cubic_bezier_path(points: list[tuple[float, float]]) -> str:
    """Build a C1-smooth cubic Bezier SVG path with zero overshoot (Fritsch-Carlson)."""
    n = len(points)
    if n == 0:
        return ""
    if n == 1:
        return f"M {points[0][0]:.1f} {points[0][1]:.1f}"

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    hs = [xs[i + 1] - xs[i] for i in range(n - 1)]
    deltas = [(ys[i + 1] - ys[i]) / hs[i] for i in range(n - 1)]

    tangents = [0.0] * n
    tangents[0] = deltas[0]
    tangents[-1] = deltas[-1]
    for i in range(1, n - 1):
        if deltas[i - 1] * deltas[i] <= 0.0:
            tangents[i] = 0.0
        else:
            tangents[i] = 0.5 * (deltas[i - 1] + deltas[i])

    for i in range(n - 1):
        if deltas[i] == 0.0:
            tangents[i] = 0.0
            tangents[i + 1] = 0.0
        else:
            alpha = tangents[i] / deltas[i]
            beta = tangents[i + 1] / deltas[i]
            mag = math.hypot(alpha, beta)
            if mag > 3.0:
                scale = 3.0 / mag
                tangents[i] = scale * alpha * deltas[i]
                tangents[i + 1] = scale * beta * deltas[i]

    parts = [f"M {xs[0]:.0f} {ys[0]:.1f}"]
    for i in range(n - 1):
        h = hs[i]
        cp1x = xs[i] + h / 3.0
        cp1y = ys[i] + (h / 3.0) * tangents[i]
        cp2x = xs[i + 1] - h / 3.0
        cp2y = ys[i + 1] - (h / 3.0) * tangents[i + 1]
        parts.append(
            f"C {cp1x:.1f} {cp1y:.1f}, {cp2x:.1f} {cp2y:.1f}, {xs[i + 1]:.0f} {ys[i + 1]:.1f}"
        )
    return " ".join(parts)


def render_hero_svg(total_contributions: int, active_days: int, peak_streak: int) -> str:
    contribs_text = f"{total_contributions:,}"
    contribs_font_size = 22 if len(contribs_text) >= 7 else 26

    return f"""<svg width="840" height="168" viewBox="0 0 840 168" fill="none" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <linearGradient id="cardBg" x1="0" y1="0" x2="840" y2="168" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#0b0b0e"/>
      <stop offset="55%" stop-color="#070709"/>
      <stop offset="100%" stop-color="#0d0d11"/>
    </linearGradient>
    <linearGradient id="topEdge" x1="0" y1="0" x2="840" y2="0" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0"/>
      <stop offset="50%" stop-color="#ffffff" stop-opacity="0.34"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </linearGradient>
    <radialGradient id="blobLight" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.28"/>
      <stop offset="55%" stop-color="#d4d4d8" stop-opacity="0.11"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="blobSoft" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#e4e4e7" stop-opacity="0.22"/>
      <stop offset="60%" stop-color="#a1a1aa" stop-opacity="0.08"/>
      <stop offset="100%" stop-color="#a1a1aa" stop-opacity="0"/>
    </radialGradient>
    <filter id="lavaBlur" x="-40%" y="-40%" width="180%" height="180%">
      <feGaussianBlur stdDeviation="24"/>
    </filter>
    <pattern id="dots" width="20" height="20" patternUnits="userSpaceOnUse">
      <circle cx="1.5" cy="1.5" r="0.8" fill="#ffffff" fill-opacity="0.065"/>
    </pattern>
    <clipPath id="clipCard">
      <rect x="1" y="1" width="838" height="166" rx="14"/>
    </clipPath>
  </defs>

  <style>
    .sans {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Helvetica, Arial, sans-serif; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace; }}
    .title-mono {{ font-family: "JetBrains Mono", "Fira Code", "SF Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}

    /* Prime-number periods (13s, 19s, 23s, 29s) so blobs never loop in lockstep */
    @keyframes driftA {{
      0%   {{ transform: translate(0px, 0px) scale(1, 1); }}
      28%  {{ transform: translate(150px, -28px) scale(1.18, 0.88); }}
      62%  {{ transform: translate(75px, 34px) scale(0.92, 1.15); }}
      100% {{ transform: translate(0px, 0px) scale(1, 1); }}
    }}
    @keyframes driftB {{
      0%   {{ transform: translate(0px, 0px) scale(1, 1); }}
      33%  {{ transform: translate(-140px, 30px) scale(1.14, 0.9); }}
      67%  {{ transform: translate(90px, -24px) scale(0.88, 1.16); }}
      100% {{ transform: translate(0px, 0px) scale(1, 1); }}
    }}
    @keyframes driftC {{
      0%   {{ transform: translate(0px, 0px) scale(1, 1); }}
      40%  {{ transform: translate(-120px, -32px) scale(1.22, 0.86); }}
      75%  {{ transform: translate(65px, 26px) scale(0.9, 1.12); }}
      100% {{ transform: translate(0px, 0px) scale(1, 1); }}
    }}
    @keyframes driftD {{
      0%   {{ transform: translate(0px, 0px) scale(1, 1); }}
      50%  {{ transform: translate(175px, 22px) scale(0.85, 1.2); }}
      100% {{ transform: translate(0px, 0px) scale(1, 1); }}
    }}
    @keyframes blink {{
      0%, 49% {{ opacity: 1; }}
      50%, 100% {{ opacity: 0; }}
    }}
    @keyframes pillShine {{
      0%, 100% {{ stroke-opacity: 0.14; fill-opacity: 0.64; }}
      50% {{ stroke-opacity: 0.34; fill-opacity: 0.52; }}
    }}

    .lava-a {{ transform-box: fill-box; transform-origin: center; animation: driftA 13s ease-in-out infinite; }}
    .lava-b {{ transform-box: fill-box; transform-origin: center; animation: driftB 19s ease-in-out infinite; }}
    .lava-c {{ transform-box: fill-box; transform-origin: center; animation: driftC 23s ease-in-out infinite; }}
    .lava-d {{ transform-box: fill-box; transform-origin: center; animation: driftD 29s ease-in-out infinite; }}
    .cursor {{ animation: blink 1.05s steps(1, end) infinite; }}
    .p1 rect {{ animation: pillShine 4.8s ease-in-out 0.0s infinite; }}
    .p2 rect {{ animation: pillShine 4.8s ease-in-out 1.1s infinite; }}
    .p3 rect {{ animation: pillShine 4.8s ease-in-out 2.2s infinite; }}
  </style>

  <!-- Card Background + Monochrome Lava Lamp Layer -->
  <g clip-path="url(#clipCard)">
    <rect x="1" y="1" width="838" height="166" rx="14" fill="url(#cardBg)"/>

    <!-- Organic Monochrome Lava Blobs -->
    <g filter="url(#lavaBlur)">
      <ellipse class="lava-a" cx="150" cy="70" rx="125" ry="64" fill="url(#blobLight)"/>
      <ellipse class="lava-b" cx="460" cy="115" rx="145" ry="70" fill="url(#blobSoft)"/>
      <ellipse class="lava-c" cx="720" cy="58" rx="135" ry="68" fill="url(#blobLight)"/>
      <ellipse class="lava-d" cx="290" cy="140" rx="115" ry="56" fill="url(#blobSoft)"/>
    </g>

    <!-- Subtle Glass Dot Grid + Specular Top Hairline -->
    <rect x="1" y="1" width="838" height="166" fill="url(#dots)"/>
    <rect x="80" y="1" width="680" height="1" fill="url(#topEdge)"/>
  </g>
  <rect x="0.75" y="0.75" width="838.5" height="166.5" rx="14" stroke="#ffffff" stroke-opacity="0.15" stroke-width="1"/>

  <!-- Left Column: Sleek Compact Frosted Terminal -->
  <rect x="28" y="47" width="382" height="78" rx="10" fill="#050507" fill-opacity="0.76" stroke="#ffffff" stroke-opacity="0.14" stroke-width="1"/>
  <circle cx="42" cy="60.5" r="2.7" fill="#ff5f56" fill-opacity="0.85"/>
  <circle cx="52" cy="60.5" r="2.7" fill="#ffbd2e" fill-opacity="0.85"/>
  <circle cx="62" cy="60.5" r="2.7" fill="#27c93f" fill-opacity="0.85"/>
  <text x="76" y="64" class="title-mono" font-size="11" font-weight="600" letter-spacing="0.05em" fill="#b8b8c0">Armaghan Bashir</text>
  <text x="396" y="63.5" text-anchor="end" class="mono" font-size="9" letter-spacing="0.06em" fill="#52525b">zsh</text>
  <line x1="29" y1="74" x2="409" y2="74" stroke="#ffffff" stroke-opacity="0.08"/>
  <text x="42" y="104.5" class="mono" font-size="14" fill="#71717a">~/dev</text>
  <text x="91" y="104.5" class="mono" font-size="14" fill="#a1a1aa">❯</text>
  <rect class="cursor" x="107" y="92.5" width="2.2" height="14" rx="1" fill="#ffffff"/>

  <!-- Right Column: 3 Anchored Glass Metric Pills -->
  <g class="p1">
    <rect x="436" y="34" width="128" height="104" rx="10" fill="#08080a" fill-opacity="0.62" stroke="#ffffff" stroke-opacity="0.13" stroke-width="1"/>
    <text x="452" y="59" class="mono" font-size="10" letter-spacing="0.02em" fill="#71717a">Contributions</text>
    <text x="452" y="97" class="sans" font-size="{contribs_font_size}" font-weight="700" fill="#ffffff">{contribs_text}</text>
    <text x="452" y="119" class="mono" font-size="10" fill="#a1a1aa">past 12 months</text>
  </g>

  <g class="p2">
    <rect x="576" y="34" width="116" height="104" rx="10" fill="#08080a" fill-opacity="0.62" stroke="#ffffff" stroke-opacity="0.13" stroke-width="1"/>
    <text x="592" y="59" class="mono" font-size="10" letter-spacing="0.02em" fill="#71717a">Active</text>
    <text x="592" y="97" class="sans" font-size="26" font-weight="700" fill="#ffffff">{active_days}d</text>
    <text x="592" y="119" class="mono" font-size="10" fill="#a1a1aa">active days</text>
  </g>

  <g class="p3">
    <rect x="704" y="34" width="108" height="104" rx="10" fill="#08080a" fill-opacity="0.62" stroke="#ffffff" stroke-opacity="0.13" stroke-width="1"/>
    <text x="720" y="59" class="mono" font-size="10" letter-spacing="0.02em" fill="#71717a">Streak</text>
    <text x="720" y="97" class="sans" font-size="26" font-weight="700" fill="#ffffff">{peak_streak}d</text>
    <text x="720" y="119" class="mono" font-size="10" fill="#a1a1aa">peak run</text>
  </g>
</svg>
"""


def render_activity_svg(months: list[dict]) -> str:
    x_start = 34.0
    x_end = 806.0
    y_top = 60.0
    y_bottom = 176.0

    counts = [m["count"] for m in months]
    max_count = max(counts) if counts else 0

    points: list[tuple[float, float]] = []
    for idx, count in enumerate(counts):
        x = round(x_start + idx * (x_end - x_start) / (len(months) - 1))
        if max_count > 0:
            y = y_bottom - (count / max_count) * (y_bottom - y_top)
        else:
            y = y_bottom
        points.append((float(x), round(y, 1)))

    curve_d = monotone_cubic_bezier_path(points)
    area_d = f"{curve_d} L {points[-1][0]:.0f} {y_bottom:.0f} L {points[0][0]:.0f} {y_bottom:.0f} Z"

    # Peak index: highest monthly count (tie-broken toward most recent month)
    peak_idx = -1
    if max_count > 0:
        for idx, count in enumerate(counts):
            if count == max_count:
                peak_idx = idx

    start_x, start_y = points[0]
    curr_x, curr_y = points[-1]

    dot_lines = [
        f'  <circle class="ring-ping" cx="{curr_x:.0f}" cy="{curr_y:.1f}" r="4" stroke="#ffffff" stroke-width="1.2" fill="none"/>',
        f'  <circle cx="{curr_x:.0f}" cy="{curr_y:.1f}" r="3.6" fill="#ffffff"/>',
        f'  <circle cx="{start_x:.0f}" cy="{start_y:.1f}" r="2.6" fill="#e4e4e7"/>',
    ]
    if 0 < peak_idx < len(points) - 1:
        px, py = points[peak_idx]
        dot_lines.append(f'  <circle cx="{px:.0f}" cy="{py:.1f}" r="2.6" fill="#e4e4e7"/>')

    label_lines: list[str] = []
    for idx, item in enumerate(months):
        x = int(points[idx][0])
        anchor = "end" if idx == len(months) - 1 else "middle"
        if idx == len(months) - 1:
            color = "#e4e4e7"
        elif idx == 0 or idx == peak_idx:
            color = "#71717a"
        else:
            color = "#52525b"
        label_lines.append(
            f'  <text x="{x}" y="198" text-anchor="{anchor}" class="mono" font-size="9.5" fill="{color}">{item["label"]}</text>'
        )

    dots_block = "\n".join(dot_lines)
    labels_block = "\n".join(label_lines)

    return f"""<svg width="840" height="220" viewBox="0 0 840 220" fill="none" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <linearGradient id="bgAct" x1="0" y1="0" x2="840" y2="220" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#0e0e11"/>
      <stop offset="55%" stop-color="#09090b"/>
      <stop offset="100%" stop-color="#101014"/>
    </linearGradient>
    <linearGradient id="areaGradFull" x1="0" y1="56" x2="0" y2="176" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.22"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </linearGradient>
    <linearGradient id="topEdgeAct" x1="0" y1="0" x2="840" y2="0" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0"/>
      <stop offset="50%" stop-color="#ffffff" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </linearGradient>
    <pattern id="dotsAct" width="20" height="20" patternUnits="userSpaceOnUse">
      <circle cx="1.5" cy="1.5" r="0.8" fill="#ffffff" fill-opacity="0.045"/>
    </pattern>
    <clipPath id="clipAct">
      <rect x="1" y="1" width="838" height="218" rx="14"/>
    </clipPath>
  </defs>

  <style>
    .mono {{ font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace; }}
    @keyframes travelPulseFull {{
      0% {{ stroke-dashoffset: 1080; }}
      100% {{ stroke-dashoffset: -140; }}
    }}
    @keyframes pingFull {{
      0% {{ r: 3.5; opacity: 0.9; }}
      100% {{ r: 13; opacity: 0; }}
    }}
    .pulse-beam {{
      stroke-dasharray: 96 1124;
      animation: travelPulseFull 4.4s linear infinite;
    }}
    .ring-ping {{
      animation: pingFull 2.2s cubic-bezier(0, 0, 0.2, 1) infinite;
    }}
  </style>

  <g clip-path="url(#clipAct)">
    <rect x="1" y="1" width="838" height="218" rx="14" fill="url(#bgAct)"/>
    <rect x="1" y="1" width="838" height="218" fill="url(#dotsAct)"/>
    <rect x="80" y="1" width="680" height="1" fill="url(#topEdgeAct)"/>
  </g>
  <rect x="0.75" y="0.75" width="838.5" height="218.5" rx="14" stroke="#ffffff" stroke-opacity="0.14" stroke-width="1"/>

  <!-- Pure Minimal Header -->
  <text x="28" y="33" class="mono" font-size="11.5" font-weight="600" letter-spacing="0.03em" fill="#a1a1aa">Activity</text>

  <!-- Subtle Horizontal Gridlines -->
  <line x1="28" y1="68" x2="812" y2="68" stroke="#ffffff" stroke-opacity="0.06" stroke-dasharray="3 4"/>
  <line x1="28" y1="122" x2="812" y2="122" stroke="#ffffff" stroke-opacity="0.06" stroke-dasharray="3 4"/>
  <line x1="28" y1="176" x2="812" y2="176" stroke="#ffffff" stroke-opacity="0.11"/>

  <!-- Full-Width Rolling 12-Month Curve -->
  <path
    d="{area_d}"
    fill="url(#areaGradFull)"/>

  <path
    d="{curve_d}"
    stroke="#a1a1aa" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>

  <path class="pulse-beam"
    d="{curve_d}"
    stroke="#ffffff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>

  <!-- Start, Peak, and Live Current Dots -->
{dots_block}

  <!-- Rolling 12 Month Labels -->
{labels_block}
</svg>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate live rolling-12-month GitHub profile SVG cards.")
    parser.add_argument(
        "--username",
        default=os.environ.get("GITHUB_USERNAME")
        or os.environ.get("GITHUB_REPOSITORY_OWNER")
        or DEFAULT_USERNAME,
        help="GitHub username to query (default: Armaghan-Bashir-ch).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "assets",
        help="Output directory for SVG files (default: ../assets).",
    )
    args = parser.parse_args()

    try:
        token = resolve_token()
    except RuntimeError:
        token = None
    today = dt.datetime.now(dt.timezone.utc).date()
    months = rolling_twelve_months(today)
    first_month_start = dt.date(months[0][0], months[0][1], 1)
    rolling_start = today - dt.timedelta(days=364)
    query_start = min(rolling_start, first_month_start)

    days = fetch_contributions(args.username, token, query_start, today)
    stats = compute_stats(days, rolling_start, today, months)

    hero_svg = render_hero_svg(
        total_contributions=stats["total_contributions"],
        active_days=stats["active_days"],
        peak_streak=stats["peak_streak"],
    )
    activity_svg = render_activity_svg(stats["months"])

    args.out_dir.mkdir(parents=True, exist_ok=True)
    hero_path = args.out_dir / "hero-terminal.svg"
    activity_path = args.out_dir / "activity.svg"
    hero_path.write_text(hero_svg, encoding="utf-8")
    activity_path.write_text(activity_svg, encoding="utf-8")

    month_summary = " ".join(f"{m['label']}:{m['count']}" for m in stats["months"])
    print(
        f"Generated cards for {args.username} ({rolling_start.isoformat()}..{today.isoformat()}): "
        f"contributions={stats['total_contributions']:,}, active={stats['active_days']}d, streak={stats['peak_streak']}d"
    )
    print(f"Monthly series: {month_summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
