#!/usr/bin/env python3
"""Generate and update SVG cards for the sufail-ai GitHub profile README."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

USERNAME = "sufail-ai"
PROFILE_REPO = "sufail-ai/sufail-ai"
ROOT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT_DIR / "assets"

ACHIEVEMENT_META: dict[str, tuple[str, str]] = {
    "pull-shark": ("Pull Shark", "Merged pull requests"),
    "yolo": ("YOLO", "Merged without review"),
    "pair-extraordinaire": ("Pair Extraordinaire", "Co-authored pull request"),
    "quickdraw": ("Quickdraw", "Fast issue / PR close"),
    "starstruck": ("Starstruck", "Created popular repository"),
    "galaxy-brain": ("Galaxy Brain", "Accepted answers"),
    "arctic-code-vault-contributor": ("Arctic Code Vault", "2020 code archive"),
    "public-sponsor": ("Public Sponsor", "GitHub Sponsors"),
    "heart-on-your-sleeve": ("Heart On Your Sleeve", "Community reaction"),
}

FALLBACK_ACHIEVEMENTS = [
    {"slug": "pull-shark", "title": "Pull Shark", "tier": "x3"},
    {"slug": "yolo", "title": "YOLO", "tier": ""},
    {"slug": "pair-extraordinaire", "title": "Pair Extraordinaire", "tier": ""},
    {"slug": "quickdraw", "title": "Quickdraw", "tier": ""},
]


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> str:
    req_headers = {"User-Agent": "sufail-ai-profile-updater"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def github_api_get(path_or_url: str, token: str | None = None) -> object:
    url = (
        path_or_url
        if path_or_url.startswith("http")
        else f"https://api.github.com{path_or_url}"
    )
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return json.loads(http_get(url, headers=headers))


def github_graphql(query: str, variables: dict[str, object], token: str) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=body,
        headers={
            "User-Agent": "sufail-ai-profile-updater",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def parse_contributions_html(raw_html: str) -> tuple[dict[str, int], int | None]:
    id_to_date: dict[str, str] = {}
    for m in re.finditer(
        r'id="(contribution-day-component-[^"]+)"[^>]*data-date="(\d{4}-\d{2}-\d{2})"'
        r'|data-date="(\d{4}-\d{2}-\d{2})"[^>]*id="(contribution-day-component-[^"]+)"',
        raw_html,
    ):
        if m.group(1):
            id_to_date[m.group(1)] = m.group(2)
        else:
            id_to_date[m.group(4)] = m.group(3)

    days: dict[str, int] = {}
    for m in re.finditer(
        r'<tool-tip[^>]*for="(contribution-day-component-[^"]+)"[^>]*>([^<]+)</tool-tip>',
        raw_html,
    ):
        cid, text = m.group(1), m.group(2).strip()
        day_str = id_to_date.get(cid)
        if not day_str:
            continue
        if text.startswith("No contributions"):
            days[day_str] = 0
        else:
            mc = re.match(r"(\d+)\s+contribution", text)
            days[day_str] = int(mc.group(1)) if mc else 0

    normalized = re.sub(r"\s+", " ", raw_html)
    m_hdr = re.search(
        r"([\d,]+)\s+contributions?\s+in\s+(?:the\s+last\s+year|\d{4})", normalized
    )
    header_total = int(m_hdr.group(1).replace(",", "")) if m_hdr else None
    return days, header_total


def parse_achievements_html(raw_html: str) -> list[dict[str, str]]:
    cards = re.findall(
        r'<a[^>]*href="[^"]*achievement=([^"&]+)[^"]*"[^>]*>(.*?)</a>',
        raw_html,
        re.S,
    )
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for slug, body in cards:
        if slug in seen:
            continue
        seen.add(slug)
        alt_m = re.search(r'alt="Achievement:\s*([^"]+)"', body)
        tier_m = re.search(r'achievement-tier-label[^>]*>([^<]+)<', body)
        title = (
            html.unescape(alt_m.group(1)).strip()
            if alt_m
            else ACHIEVEMENT_META.get(slug, (slug.replace("-", " ").title(), ""))[0]
        )
        tier = html.unescape(tier_m.group(1)).strip() if tier_m else ""
        items.append({"slug": slug, "title": title, "tier": tier})
    return items


def compute_streaks(all_days: dict[str, int], today: date) -> tuple[tuple[int, str, str], tuple[int, str, str]]:
    if not all_days:
        return (0, "", ""), (0, "", "")

    sorted_items = sorted((d, c) for d, c in all_days.items() if date.fromisoformat(d) <= today)
    if not sorted_items:
        return (0, "", ""), (0, "", "")

    max_len = 0
    max_start = ""
    max_end = ""
    cur_len = 0
    cur_start = ""
    prev_dt: date | None = None

    for d_str, count in sorted_items:
        dt = date.fromisoformat(d_str)
        if count > 0:
            if prev_dt and (dt - prev_dt).days == 1 and cur_len > 0:
                cur_len += 1
            else:
                cur_len = 1
                cur_start = d_str
            if cur_len > max_len:
                max_len = cur_len
                max_start = cur_start
                max_end = d_str
        else:
            cur_len = 0
            cur_start = ""
        prev_dt = dt

    # Current streak: allow today to have 0 commits if yesterday had >0 (active streak not yet broken today)
    by_date = dict(sorted_items)
    latest_dt = date.fromisoformat(sorted_items[-1][0])
    cursor = min(today, latest_dt)
    if by_date.get(cursor.isoformat(), 0) == 0:
        yesterday = cursor - timedelta(days=1)
        if by_date.get(yesterday.isoformat(), 0) > 0:
            cursor = yesterday

    active_len = 0
    active_end = ""
    active_start = ""
    while by_date.get(cursor.isoformat(), 0) > 0:
        if not active_end:
            active_end = cursor.isoformat()
        active_start = cursor.isoformat()
        active_len += 1
        cursor -= timedelta(days=1)

    return (max_len, max_start, max_end), (active_len, active_start, active_end)


def is_automated_commit(author_name: str, author_email: str, message: str) -> bool:
    lower_msg = message.lower()
    lower_name = author_name.lower()
    lower_email = author_email.lower()
    return (
        "github-actions[bot]" in lower_name
        or "github-actions[bot]" in lower_email
        or "[skip ci]" in lower_msg
        or lower_msg.startswith("chore: update profile")
    )


def get_local_latest_human_commit() -> tuple[datetime, str] | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(ROOT_DIR), "log", "-n", "25", "--format=%cI%x1f%an%x1f%ae%x1f%s"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return None

    for line in out.splitlines():
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            continue
        iso_dt, name, email, msg = parts
        if is_automated_commit(name, email, msg):
            continue
        return datetime.fromisoformat(iso_dt).astimezone(timezone.utc), USERNAME
    return None


def fetch_latest_commit(
    username: str,
    all_days: dict[str, int],
    now_utc: datetime,
    token: str | None,
    profile_token: str | None,
    snapshot_dir: Path | None,
) -> tuple[str, str]:
    candidates: list[tuple[datetime, str]] = []

    local_commit = get_local_latest_human_commit()
    if local_commit:
        candidates.append(local_commit)

    if profile_token:
        gql = """
        query($login: String!) {
          user(login: $login) {
            repositories(first: 15, ownerAffiliations: [OWNER, COLLABORATOR], orderBy: {field: PUSHED_AT, direction: DESC}) {
              nodes {
                name
                nameWithOwner
                isPrivate
                defaultBranchRef {
                  target {
                    ... on Commit {
                      history(first: 8) {
                        nodes {
                          committedDate
                          messageHeadline
                          author {
                            name
                            email
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
          }
        }
        """
        try:
            res = github_graphql(gql, {"login": username}, profile_token)
            repos = res.get("data", {}).get("user", {}).get("repositories", {}).get("nodes", [])
            for repo in repos:
                ref = repo.get("defaultBranchRef") or {}
                hist = (ref.get("target") or {}).get("history", {}).get("nodes", [])
                for c in hist:
                    author = c.get("author") or {}
                    if is_automated_commit(
                        author.get("name") or "",
                        author.get("email") or "",
                        c.get("messageHeadline") or "",
                    ):
                        continue
                    dt = datetime.fromisoformat(c["committedDate"].replace("Z", "+00:00"))
                    label = "private repo" if repo.get("isPrivate") else repo["name"]
                    candidates.append((dt, label))
                    break
        except Exception:
            pass
    elif snapshot_dir is None:
        try:
            repos = github_api_get(f"/users/{username}/repos?sort=pushed&per_page=10", token)
            if isinstance(repos, list):
                for repo in repos[:6]:
                    full_name = repo.get("full_name", "")
                    short_name = repo.get("name", "")
                    if not full_name:
                        continue
                    try:
                        commits = github_api_get(f"/repos/{full_name}/commits?per_page=8", token)
                        if isinstance(commits, list):
                            for c in commits:
                                commit_obj = c.get("commit") or {}
                                author_obj = commit_obj.get("author") or {}
                                committer_obj = commit_obj.get("committer") or {}
                                msg = commit_obj.get("message") or ""
                                if is_automated_commit(
                                    committer_obj.get("name") or author_obj.get("name") or "",
                                    committer_obj.get("email") or author_obj.get("email") or "",
                                    msg,
                                ):
                                    continue
                                iso = committer_obj.get("date") or author_obj.get("date")
                                if iso:
                                    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
                                    candidates.append((dt, short_name))
                                    break
                    except Exception:
                        continue
        except Exception:
            pass

        try:
            events = github_api_get(f"/users/{username}/events/public?per_page=20", token)
            if isinstance(events, list):
                for ev in events:
                    if ev.get("type") != "PushEvent":
                        continue
                    repo_name = (ev.get("repo") or {}).get("name", "")
                    commits = (ev.get("payload") or {}).get("commits") or []
                    has_human = any(
                        not is_automated_commit(
                            (c.get("author") or {}).get("name", ""),
                            (c.get("author") or {}).get("email", ""),
                            c.get("message", ""),
                        )
                        for c in commits
                    )
                    if commits and not has_human:
                        continue
                    created = ev.get("created_at")
                    if created:
                        dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                        candidates.append((dt, repo_name.split("/")[-1] or username))
        except Exception:
            pass
    else:
        repos_file = snapshot_dir / "gh_repos.json"
        if repos_file.exists():
            repos = json.loads(repos_file.read_text())
            for repo in repos[:8]:
                pushed = repo.get("pushed_at")
                if pushed:
                    dt = datetime.fromisoformat(pushed.replace("Z", "+00:00"))
                    candidates.append((dt, repo.get("name", username)))

    latest_dt, latest_repo = max(candidates, key=lambda x: x[0]) if candidates else (now_utc, username)

    # Check if contribution calendar shows activity on a newer date (e.g. private repository)
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    latest_commit_date_ist = latest_dt.astimezone(ist_tz).date()
    today_ist = now_utc.astimezone(ist_tz).date()
    active_dates = [date.fromisoformat(d) for d, c in all_days.items() if c > 0 and date.fromisoformat(d) <= today_ist]
    latest_active_date = max(active_dates) if active_dates else latest_commit_date_ist

    if not profile_token and latest_active_date > latest_commit_date_ist:
        diff_days = (today_ist - latest_active_date).days
        if diff_days == 0:
            return "Today", "private activity"
        if diff_days == 1:
            return "Yesterday", "private activity"
        return f"{diff_days} days ago", "private activity"

    delta_secs = max(0, int((now_utc - latest_dt).total_seconds()))
    if delta_secs < 60:
        rel = "just now"
    elif delta_secs < 3600:
        mins = delta_secs // 60
        rel = "1 min ago" if mins == 1 else f"{mins} mins ago"
    elif delta_secs < 86400:
        hrs = delta_secs // 3600
        rel = "1 hour ago" if hrs == 1 else f"{hrs} hours ago"
    elif delta_secs < 86400 * 30:
        days = delta_secs // 86400
        rel = "1 day ago" if days == 1 else f"{days} days ago"
    else:
        months = max(1, delta_secs // (86400 * 30))
        rel = "1 month ago" if months == 1 else f"{months} months ago"

    short_repo = latest_repo if len(latest_repo) <= 18 else latest_repo[:17] + "…"
    return rel, short_repo


def format_date_range(start_str: str, end_str: str, include_year: bool = True) -> str:
    if not start_str or not end_str:
        return ""
    s = date.fromisoformat(start_str)
    e = date.fromisoformat(end_str)
    if s == e:
        return s.strftime("%b %-d, %Y") if include_year else s.strftime("%b %-d")
    if s.year == e.year:
        if include_year:
            return f"{s.strftime('%b %-d')} – {e.strftime('%b %-d, %Y')}"
        return f"{s.strftime('%b %-d')} – {e.strftime('%b %-d')}"
    return f"{s.strftime('%b %-d, %Y')} – {e.strftime('%b %-d, %Y')}"


def render_stack_svg() -> str:
    icons = {
        "JavaScript": '<text text-anchor="middle" y="6" fill="#76efc4" font-size="16" font-weight="700">JS</text>',
        "TypeScript": '<text text-anchor="middle" y="6" fill="#76efc4" font-size="16" font-weight="700">TS</text>',
        "Python": (
            '<g transform="translate(-10.8 -10.8) scale(0.9)">'
            '<path d="M11.914 0C5.82.001 6.2 2.656 6.2 2.656l.007 2.752h5.814v.826H3.9S0 5.79 0 11.976s3.404 5.96 3.404 5.96h2.03v-2.868s-.11-3.404 3.35-3.404h5.766s3.24.052 3.24-3.13V3.285S18.28 0 11.914 0zM8.708 1.894a1.045 1.045 0 110 2.09 1.045 1.045 0 010-2.09z" fill="#76efc4"/>'
            '<path d="M12.086 24c6.094-.001 5.714-2.656 5.714-2.656l-.007-2.752h-5.814v-.826h8.121S24 18.21 24 12.024s-3.404-5.96-3.404-5.96h-2.03v2.868s.11 3.404-3.35 3.404H9.45s-3.24-.052-3.24 3.13v5.249S5.72 24 12.086 24zm3.206-1.894a1.045 1.045 0 110-2.09 1.045 1.045 0 010 2.09z" fill="#4cd9ae"/>'
            "</g>"
        ),
        "Kotlin": (
            '<polygon points="-9,-9 9,-9 0,0 9,9 -9,9" fill="#76efc4"/>'
            '<polygon points="-9,-9 9,-9 0,0 -9,0" fill="#a5ffda" opacity="0.5"/>'
        ),
        "Git": (
            '<g fill="#76efc4">'
            '<path d="M-4.5 -7V7.5 M-4.5 4 Q5.5 3 5.5 -4" stroke="#76efc4" stroke-width="2.2" fill="none"/>'
            '<circle cx="-4.5" cy="-7" r="2.8"/>'
            '<circle cx="-4.5" cy="7.5" r="2.8"/>'
            '<circle cx="5.5" cy="-4.5" r="2.8"/>'
            "</g>"
        ),
        "React": (
            '<ellipse rx="11.5" ry="4.2" transform="rotate(0)" fill="none" stroke="#76efc4" stroke-width="1.35"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(60)" fill="none" stroke="#76efc4" stroke-width="1.35"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(120)" fill="none" stroke="#76efc4" stroke-width="1.35"/>'
            '<circle r="2.2" fill="#76efc4"/>'
        ),
        "React Native": (
            '<rect x="-7.5" y="-11.5" width="15" height="23" rx="2.8" fill="none" stroke="#4cd9ae" stroke-width="1.4"/>'
            '<line x1="-2" y1="-9" x2="2" y2="-9" stroke="#4cd9ae" stroke-width="1.2" stroke-linecap="round"/>'
            '<g transform="translate(0 1)">'
            '<ellipse rx="5.2" ry="2" transform="rotate(0)" fill="none" stroke="#76efc4" stroke-width="1.1"/>'
            '<ellipse rx="5.2" ry="2" transform="rotate(60)" fill="none" stroke="#76efc4" stroke-width="1.1"/>'
            '<ellipse rx="5.2" ry="2" transform="rotate(120)" fill="none" stroke="#76efc4" stroke-width="1.1"/>'
            '<circle r="1.2" fill="#76efc4"/>'
            "</g>"
        ),
        "Flutter": (
            '<g transform="translate(-10.8 -10.8) scale(0.9)">'
            '<path d="M14.314 0L2.3 12 6 15.7 21.684.013h-7.357z" fill="#76efc4"/>'
            '<path d="M14.328 11.072L7.857 17.53l6.47 6.47H21.7l-6.46-6.468 6.46-6.46h-7.37z" fill="#4cd9ae"/>'
            "</g>"
        ),
        "Electron.js": (
            '<circle r="11" fill="none" stroke="#4cd9ae" stroke-width="1.1" stroke-dasharray="15 5" opacity="0.7"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(35)" fill="none" stroke="#76efc4" stroke-width="1.3"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(-35)" fill="none" stroke="#76efc4" stroke-width="1.3"/>'
            '<circle r="2.1" fill="#76efc4"/>'
            '<circle cx="9.2" cy="-5.3" r="1.6" fill="#a5ffda"/>'
            '<circle cx="-9.2" cy="5.3" r="1.6" fill="#a5ffda"/>'
        ),
        "Node.js": (
            '<polygon points="0,-11.5 10,-5.8 10,5.8 0,11.5 -10,5.8 -10,-5.8" fill="none" stroke="#76efc4" stroke-width="1.5"/>'
            '<text text-anchor="middle" y="4.5" fill="#76efc4" font-size="11.5" font-weight="700">JS</text>'
        ),
        "Express": '<text text-anchor="middle" y="6" fill="#76efc4" font-size="16" font-weight="700">ex</text>',
        "MongoDB": (
            '<path d="M0 -11.5 Q-10 0 0 10.5 Q10 0 0 -11.5" fill="#76efc4"/>'
            '<path d="M0 -2V12" stroke="#102c2a" stroke-width="1.6"/>'
        ),
        "PostgreSQL": (
            '<path d="M-2 -10 C-8 -10 -11 -5 -9.5 1 C-8.5 4.5 -5.5 5 -3.5 3.5 C-3.5 6.5 -1.5 8 1 8 L1.5 11.5 L4.2 11.5 L3.8 6.8 C7 6 10 2.5 10 -2.5 C10 -7.2 5.5 -10 -2 -10 Z" fill="none" stroke="#76efc4" stroke-width="1.5" stroke-linejoin="round"/>'
            '<path d="M-5.5 -4.5 C-8 -3 -8 1 -5.5 2.5" fill="none" stroke="#4cd9ae" stroke-width="1.3" stroke-linecap="round"/>'
            '<circle cx="2" cy="-3.5" r="1.3" fill="#76efc4"/>'
            '<path d="M4.2 2 L6.8 4.8" stroke="#a5ffda" stroke-width="1.4" stroke-linecap="round"/>'
        ),
    }

    rows = [
        (["JavaScript", "TypeScript", "Python", "Kotlin", "Git"], 18),
        (["React", "React Native", "Flutter", "Electron.js"], 19),
        (["Node.js", "Express", "MongoDB", "PostgreSQL"], 19),
    ]

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 228" font-family="Arial, sans-serif">',
        "<title>Technologies</title>",
        '<rect width="960" height="228" fill="#070f12" rx="18"/>',
    ]

    y = 24.0
    for items, font_size in rows:
        n = len(items)
        gap = 12.0 if n == 5 else 14.0
        card_w = (904.0 - (n - 1) * gap) / n
        for idx, name in enumerate(items):
            px = 28.0 + idx * (card_w + gap)
            parts.append(
                f'<rect x="{px:.1f}" y="{y:.1f}" width="{card_w:.1f}" height="52" rx="13" fill="#0b181c" stroke="#1a3a37"/>'
            )
            parts.append(
                f'<g transform="translate({px + 26:.1f} {y + 26:.1f})">'
                '<rect x="-18" y="-18" width="36" height="36" rx="9" fill="#102c2a" stroke="#215149"/>'
                f"{icons[name]}"
                "</g>"
            )
            parts.append(
                f'<text x="{px + 54:.1f}" y="{y + 32.5:.1f}" font-size="{font_size}" font-weight="600" fill="#deeee9">{escape(name)}</text>'
            )
        y += 64.0

    parts.append("</svg>")
    return "".join(parts)


def achievement_icon(slug: str) -> str:
    if slug == "pull-shark":
        return (
            '<path d="M-8 6 C-6 -3 -1 -9 6 -10 C4 -3 5 2 9 6 Z" fill="#76efc4" opacity="0.9"/>'
            '<path d="M-9 8 H9" stroke="#a5ffda" stroke-width="1.8" stroke-linecap="round"/>'
        )
    if slug == "yolo":
        return (
            '<path d="M2 -10 L-7 1 H0 L-2 10 L7 -1 H0 Z" fill="#76efc4"/>'
        )
    if slug == "pair-extraordinaire":
        return (
            '<circle cx="-4.5" cy="-4" r="3.5" fill="none" stroke="#76efc4" stroke-width="1.7"/>'
            '<circle cx="4.5" cy="-4" r="3.5" fill="none" stroke="#4cd9ae" stroke-width="1.7"/>'
            '<path d="M-10 7 C-10 3 -7.5 1.5 -4.5 1.5 C-1.5 1.5 1 3 1 7" fill="none" stroke="#76efc4" stroke-width="1.7" stroke-linecap="round"/>'
            '<path d="M-1 7 C-1 3 1.5 1.5 4.5 1.5 C7.5 1.5 10 3 10 7" fill="none" stroke="#4cd9ae" stroke-width="1.7" stroke-linecap="round"/>'
        )
    if slug == "quickdraw":
        return (
            '<circle r="8.5" fill="none" stroke="#76efc4" stroke-width="1.6"/>'
            '<path d="M0 -5 V0 L4 2.5" fill="none" stroke="#a5ffda" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
            '<path d="M-3 -10.5 H3" stroke="#4cd9ae" stroke-width="1.8" stroke-linecap="round"/>'
        )
    return '<polygon points="0,-10 3,-3 10,-2 5,3 6,10 0,6 -6,10 -5,3 -10,-2 -3,-3" fill="#76efc4"/>'


def render_achievements_svg(achievements: list[dict[str, str]]) -> str:
    items = achievements or FALLBACK_ACHIEVEMENTS
    n = len(items)
    gap = 14.0
    card_w = (904.0 - (n - 1) * gap) / n
    title_size = 16 if n <= 4 else 14
    sub_size = 12.5 if n <= 4 else 11.5

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 156" font-family="Arial, sans-serif">',
        "<title>GitHub Achievements</title>",
        '<rect width="960" height="156" fill="#070f12" rx="18"/>',
    ]

    for idx, item in enumerate(items):
        slug = item["slug"]
        title = item.get("title") or ACHIEVEMENT_META.get(slug, (slug, ""))[0]
        subtitle = ACHIEVEMENT_META.get(slug, (title, "GitHub Achievement"))[1]
        tier = item.get("tier", "")
        px = 28.0 + idx * (card_w + gap)
        cx = px + card_w / 2.0

        parts.append(
            f'<rect x="{px:.1f}" y="20" width="{card_w:.1f}" height="116" rx="14" fill="#0b181c" stroke="#1a3a37"/>'
        )
        if tier:
            pill_w = 34.0
            pill_x = px + card_w - pill_w - 12.0
            parts.append(
                f'<rect x="{pill_x:.1f}" y="30" width="{pill_w:.1f}" height="20" rx="10" fill="#133831" stroke="#3aa98b"/>'
                f'<text x="{pill_x + pill_w / 2:.1f}" y="44" text-anchor="middle" font-size="11.5" font-weight="700" fill="#76efc4">{escape(tier)}</text>'
            )

        ring_stroke = "#76efc4" if tier else "#215149"
        parts.append(
            f'<g transform="translate({cx:.1f} 56)">'
            f'<circle r="21" fill="#102c2a" stroke="{ring_stroke}" stroke-width="1.4"/>'
            f"{achievement_icon(slug)}"
            "</g>"
        )
        parts.append(
            f'<text x="{cx:.1f}" y="100" text-anchor="middle" font-size="{title_size}" font-weight="700" fill="#deeee9">{escape(title)}</text>'
            f'<text x="{cx:.1f}" y="120" text-anchor="middle" font-size="{sub_size}" fill="#8fafab">{escape(subtitle)}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def dot_color(count: int) -> str:
    if count <= 0:
        return "#173033"
    if count <= 3:
        return "#176359"
    if count <= 8:
        return "#249c83"
    if count <= 15:
        return "#4cd9ae"
    return "#a5ffda"


def render_activity_svg(
    rolling_days: dict[str, int],
    rolling_total: int | None,
    longest_streak: tuple[int, str, str],
    current_streak: tuple[int, str, str],
    last_commit_text: str,
    last_commit_context: str,
) -> str:
    dates = sorted(rolling_days.keys())
    if not dates:
        raise ValueError("No contribution dates available")

    total_contribs = rolling_total if rolling_total is not None else sum(rolling_days.values())
    start_dt = date.fromisoformat(dates[0])
    end_dt = date.fromisoformat(dates[-1])

    # Align columns to Sunday-start weeks (row 0 = Sun ... row 6 = Sat)
    start_sunday = start_dt - timedelta(days=(start_dt.weekday() + 1) % 7)
    weeks_map: dict[int, list[tuple[str, int, int]]] = {}
    for d_str in dates:
        dt = date.fromisoformat(d_str)
        col = (dt - start_sunday).days // 7
        row = (dt.weekday() + 1) % 7
        weeks_map.setdefault(col, []).append((d_str, row, rolling_days[d_str]))

    cols = sorted(weeks_map.keys())
    if len(cols) > 53:
        keep = set(cols[-53:])
        weeks_map = {i: weeks_map[c] for i, c in enumerate(sorted(keep))}
    else:
        weeks_map = {i: weeks_map[c] for i, c in enumerate(cols)}

    num_cols = len(weeks_map)
    x_step = 17.0
    start_x = 38.0 if num_cols <= 53 else 28.0

    # Month labels: show label at the first column where the 1st (or month change) appears, avoiding overlap
    month_labels: list[tuple[float, str]] = []
    seen_months: set[tuple[int, int]] = set()
    last_label_x = -100.0
    for col_idx in range(num_cols):
        entries = weeks_map[col_idx]
        first_dt = date.fromisoformat(entries[0][0])
        # Prefer labeling the month when the 1st of a month falls in this column (or col 0 if >= 4 days)
        chosen_dt = None
        for d_str, _, _ in entries:
            dt = date.fromisoformat(d_str)
            if dt.day == 1:
                chosen_dt = dt
                break
        if chosen_dt is None and col_idx == 0 and len(entries) >= 4:
            chosen_dt = first_dt
        if chosen_dt:
            ym = (chosen_dt.year, chosen_dt.month)
            lx = start_x + col_idx * x_step - 5.0
            if ym not in seen_months and lx - last_label_x >= 44.0:
                seen_months.add(ym)
                month_labels.append((lx, chosen_dt.strftime("%b")))
                last_label_x = lx

    if start_dt.year == end_dt.year:
        range_label = f"{start_dt.strftime('%b').upper()} — {end_dt.strftime('%b %Y').upper()}"
    else:
        range_label = f"{start_dt.strftime('%b %Y').upper()} — {end_dt.strftime('%b %Y').upper()}"

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 308" font-family="Arial, sans-serif">',
        f"<title>{escape(USERNAME)} · contributions &amp; stats</title>",
        '<rect width="960" height="308" fill="#070f12" rx="18"/>',
        "<style>@keyframes shine{0%,25%,100%{opacity:0}12%{opacity:.8}}"
        ".light{opacity:0;animation:shine 8s ease-in-out infinite}"
        "@media(prefers-reduced-motion:reduce){.light{animation:none}}</style>",
        f'<text x="28" y="45" font-size="30" font-weight="700" fill="#76efc4">{total_contribs:,} contributions</text>',
        f'<text x="932" y="44" text-anchor="end" font-size="22" font-weight="400" fill="#91b8b4">{escape(range_label)}</text>',
    ]

    for lx, m_text in month_labels:
        parts.append(
            f'<text x="{lx:.0f}" y="78" font-size="17" font-weight="400" fill="#8fafab">{escape(m_text)}</text>'
        )

    for col_idx in range(num_cols):
        cx = start_x + col_idx * x_step
        delay = col_idx * 0.084
        for d_str, row, cnt in sorted(weeks_map[col_idx], key=lambda t: t[1]):
            cy = 104 + row * 18
            fill = dot_color(cnt)
            parts.append(
                f'<circle cx="{cx:.0f}" cy="{cy}" r="6.2" fill="{fill}"><title>{d_str} · {cnt}</title></circle>'
            )
            if cnt > 0:
                parts.append(
                    f'<circle class="light" cx="{cx:.0f}" cy="{cy}" r="6" fill="#d0fff1" style="animation-delay:{delay:.3f}s"/>'
                )

    # Bottom stats strip
    long_len, long_start, long_end = longest_streak
    cur_len, cur_start, cur_end = current_streak
    long_range = format_date_range(long_start, long_end, include_year=True)
    cur_range = format_date_range(cur_start, cur_end, include_year=False) if cur_len > 0 else "No commits today"

    long_val = f"{long_len} day" if long_len == 1 else f"{long_len} days"
    cur_val = f"{cur_len} day" if cur_len == 1 else f"{cur_len} days"

    parts.append('<line x1="28" y1="234" x2="932" y2="234" stroke="#132b2f" stroke-width="1"/>')

    # Longest streak block
    parts.append(
        '<g transform="translate(28 250)">'
        '<path d="M5.5 0.5 C7.5 3.2 8.5 5 8.5 7 A4 4 0 0 1 0.5 7 C0.5 4.8 2 3.2 3.2 2 C3.4 3.4 4.2 4 4.8 4 C4.4 2.5 4.8 1.4 5.5 0.5 Z" fill="#76efc4"/>'
        '<text x="15" y="10" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#8fafab">LONGEST STREAK</text>'
        f'<text x="0" y="36" font-size="20" font-weight="700" fill="#76efc4">{escape(long_val)}'
        f'<tspan font-size="13" font-weight="400" fill="#91b8b4"> · {escape(long_range)}</tspan></text>'
        "</g>"
    )

    # Current streak block
    parts.append(
        '<g transform="translate(365 250)">'
        '<path d="M5.5 0.5 L1 6.5 H5 L3.8 11.5 L9.5 5 H5.5 Z" fill="#4cd9ae"/>'
        '<text x="15" y="10" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#8fafab">CURRENT STREAK</text>'
        f'<text x="0" y="36" font-size="20" font-weight="700" fill="#deeee9">{escape(cur_val)}'
        f'<tspan font-size="13" font-weight="400" fill="#91b8b4"> · {escape(cur_range)}</tspan></text>'
        "</g>"
    )

    # Last commit block
    parts.append(
        '<g transform="translate(658 250)">'
        '<circle cx="5.5" cy="5.5" r="3" fill="none" stroke="#76efc4" stroke-width="1.8"/>'
        '<line x1="0" y1="5.5" x2="2.5" y2="5.5" stroke="#76efc4" stroke-width="1.8" stroke-linecap="round"/>'
        '<line x1="8.5" y1="5.5" x2="11" y2="5.5" stroke="#76efc4" stroke-width="1.8" stroke-linecap="round"/>'
        '<text x="16" y="10" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#8fafab">LAST COMMIT</text>'
        f'<text x="0" y="36" font-size="20" font-weight="700" fill="#76efc4">{escape(last_commit_text)}'
        f'<tspan font-size="13" font-weight="400" fill="#91b8b4"> · {escape(last_commit_context)}</tspan></text>'
        "</g>"
    )

    parts.append("</svg>")
    return "".join(parts)


def load_data(snapshot_dir: Path | None) -> tuple[dict[str, int], dict[str, int], int | None, list[dict[str, str]], datetime]:
    token = os.environ.get("GITHUB_TOKEN") or None
    now_utc = datetime.now(timezone.utc)
    ist_today = now_utc.astimezone(timezone(timedelta(hours=5, minutes=30))).date()

    if snapshot_dir:
        rolling_html = (snapshot_dir / "gh_contrib_now.html").read_text()
        rolling_days, rolling_total = parse_contributions_html(rolling_html)

        all_days: dict[str, int] = {}
        for y in range(2024, ist_today.year + 1):
            p = snapshot_dir / f"gh_contrib_{y}.html"
            if p.exists():
                ydays, _ = parse_contributions_html(p.read_text())
                all_days.update(ydays)

        ach_file = snapshot_dir / "gh_achievements.html"
        achievements = parse_achievements_html(ach_file.read_text()) if ach_file.exists() else FALLBACK_ACHIEVEMENTS
        return rolling_days, all_days, rolling_total, achievements, now_utc

    start_year = 2024
    try:
        user_info = github_api_get(f"/users/{USERNAME}", token)
        if isinstance(user_info, dict) and user_info.get("created_at"):
            start_year = int(user_info["created_at"][:4])
    except Exception:
        pass

    xhr_headers = {"X-Requested-With": "XMLHttpRequest"}
    rolling_html = http_get(
        f"https://github.com/users/{USERNAME}/contributions",
        headers=xhr_headers,
    )
    rolling_days, rolling_total = parse_contributions_html(rolling_html)

    all_days: dict[str, int] = {}
    for year in range(start_year, ist_today.year + 1):
        try:
            y_html = http_get(
                f"https://github.com/users/{USERNAME}/contributions?from={year}-01-01&to={year}-12-31",
                headers=xhr_headers,
            )
            y_days, _ = parse_contributions_html(y_html)
            all_days.update(y_days)
        except urllib.error.URLError:
            continue

    if not all_days:
        all_days = dict(rolling_days)

    achievements = FALLBACK_ACHIEVEMENTS
    try:
        ach_html = http_get(f"https://github.com/{USERNAME}?tab=achievements")
        parsed_ach = parse_achievements_html(ach_html)
        if parsed_ach:
            achievements = parsed_ach
    except Exception:
        pass

    return rolling_days, all_days, rolling_total, achievements, now_utc


def update_readme_cache_bust(assets_to_hash: dict[str, str]) -> None:
    readme_path = ROOT_DIR / "README.md"
    if not readme_path.exists():
        return
    content = readme_path.read_text(encoding="utf-8")
    updated = content
    for filename, svg_text in assets_to_hash.items():
        digest = hashlib.sha256(svg_text.encode("utf-8")).hexdigest()[:8]
        target_url = f"https://raw.githubusercontent.com/{PROFILE_REPO}/main/assets/{filename}?v={digest}"
        pattern = re.compile(
            rf'(?:\./assets/{re.escape(filename)}|https://raw\.githubusercontent\.com/{re.escape(PROFILE_REPO)}/main/assets/{re.escape(filename)})(?:\?v=[0-9a-f]+)?'
        )
        updated = pattern.sub(target_url, updated)
    if updated != content:
        readme_path.write_text(updated, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Update GitHub profile SVG assets.")
    parser.add_argument("--include-stack", action="store_true", help="Regenerate assets/stack.svg too.")
    parser.add_argument("--snapshot-dir", type=Path, default=None, help="Optional directory with cached gh_* HTML/JSON files.")
    args = parser.parse_args()

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    if args.include_stack:
        stack_svg = render_stack_svg()
        ET.fromstring(stack_svg)
        (ASSETS_DIR / "stack.svg").write_text(stack_svg, encoding="utf-8")

    rolling_days, all_days, rolling_total, achievements, now_utc = load_data(args.snapshot_dir)
    ist_today = now_utc.astimezone(timezone(timedelta(hours=5, minutes=30))).date()
    longest_streak, current_streak = compute_streaks(all_days, ist_today)

    token = os.environ.get("GITHUB_TOKEN") or None
    profile_token = os.environ.get("PROFILE_TOKEN") or None
    last_commit_text, last_commit_context = fetch_latest_commit(
        USERNAME, all_days, now_utc, token, profile_token, args.snapshot_dir
    )

    achievements_svg = render_achievements_svg(achievements)
    ET.fromstring(achievements_svg)
    (ASSETS_DIR / "achievements.svg").write_text(achievements_svg, encoding="utf-8")

    activity_svg = render_activity_svg(
        rolling_days=rolling_days,
        rolling_total=rolling_total,
        longest_streak=longest_streak,
        current_streak=current_streak,
        last_commit_text=last_commit_text,
        last_commit_context=last_commit_context,
    )
    ET.fromstring(activity_svg)
    (ASSETS_DIR / "activity.svg").write_text(activity_svg, encoding="utf-8")

    update_readme_cache_bust(
        {
            "stack.svg": (ASSETS_DIR / "stack.svg").read_text(encoding="utf-8"),
            "achievements.svg": achievements_svg,
            "activity.svg": activity_svg,
        }
    )

    print(
        f"Updated SVGs: total={rolling_total}, longest={longest_streak}, "
        f"current={current_streak}, last_commit='{last_commit_text} · {last_commit_context}', "
        f"achievements={len(achievements)}"
    )


if __name__ == "__main__":
    main()
