#!/usr/bin/env python3
"""Generate and update SVG cards for the sufail-ai GitHub profile README."""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import subprocess
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

USERNAME = "sufail-ai"
PROFILE_REPO = "sufail-ai/sufail-ai"
ROOT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT_DIR / "assets"
BADGES_DIR = ASSETS_DIR / "badges"

LOCAL_BADGE_URLS: dict[str, str] = {
    "pull-shark": "https://github.githubassets.com/assets/pull-shark-silver-0643f87ac9fd.png",
    "yolo": "https://github.githubassets.com/assets/yolo-default-be0bbff04951.png",
    "pair-extraordinaire": "https://github.githubassets.com/assets/pair-extraordinaire-default-579438a20e01.png",
    "quickdraw": "https://github.githubassets.com/assets/quickdraw-default-39c6aec8ff89.png",
}

_BADGE_CACHE: dict[tuple[str, str], str] = {}
_BADGE_LOCK = threading.Lock()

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

_PAST_YEAR_CACHE: dict[int, dict[str, int]] = {}
_PAST_YEAR_LOCK = threading.Lock()
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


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
        img_m = re.search(r'src="([^"]+)"', body)
        title = (
            html.unescape(alt_m.group(1)).strip()
            if alt_m
            else ACHIEVEMENT_META.get(slug, (slug.replace("-", " ").title(), ""))[0]
        )
        tier = html.unescape(tier_m.group(1)).strip() if tier_m else ""
        img_url = html.unescape(img_m.group(1)).strip() if img_m else ""
        items.append({"slug": slug, "title": title, "tier": tier, "img_url": img_url})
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
    lower_name = author_name.strip().lower()
    lower_email = author_email.strip().lower()
    return (
        lower_name == "github-actions"
        or "[bot]" in lower_name
        or "[bot]" in lower_email
        or "[skip ci]" in lower_msg
        or lower_msg.startswith("chore: update profile")
    )


def fetch_public_repo_names(username: str, limit: int = 12) -> list[str]:
    try:
        raw = http_get(f"https://github.com/{username}?tab=repositories", timeout=10)
        repos = re.findall(rf'href="/{re.escape(username)}/([^"/]+)"[^>]*itemprop="name codeRepository"', raw)
        seen: list[str] = []
        for name in repos:
            if name not in seen:
                seen.append(name)
            if len(seen) >= limit:
                break
        return seen
    except Exception:
        return []


def fetch_atom_commits(repo_full_name: str) -> list[dict[str, str]]:
    try:
        raw = http_get(f"https://github.com/{repo_full_name}/commits.atom", timeout=10)
        root = ET.fromstring(raw)
        out: list[dict[str, str]] = []
        for entry in root.findall("atom:entry", _ATOM_NS):
            updated = (entry.findtext("atom:updated", "", _ATOM_NS) or "").strip()
            title = (entry.findtext("atom:title", "", _ATOM_NS) or "").strip()
            author_el = entry.find("atom:author", _ATOM_NS)
            name = (author_el.findtext("atom:name", "", _ATOM_NS) if author_el is not None else "") or ""
            uri = (author_el.findtext("atom:uri", "", _ATOM_NS) if author_el is not None else "") or ""
            if updated:
                out.append({"date": updated, "name": name.strip(), "email": uri.strip(), "msg": title})
        return out
    except Exception:
        return []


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
        api_ok = False
        try:
            repos = github_api_get(f"/users/{username}/repos?sort=pushed&per_page=10", token)
            if isinstance(repos, list):
                api_ok = True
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

        if not api_ok or not candidates:
            repo_names = fetch_public_repo_names(username, limit=5) or [username]
            with ThreadPoolExecutor(max_workers=5) as pool:
                for repo_name, atom_entries in zip(
                    repo_names,
                    pool.map(lambda r: fetch_atom_commits(f"{username}/{r}"), repo_names),
                ):
                    for entry in atom_entries:
                        if is_automated_commit(entry["name"], entry["email"], entry["msg"]):
                            continue
                        dt = datetime.fromisoformat(entry["date"].replace("Z", "+00:00"))
                        candidates.append((dt, repo_name))
                        break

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
        "JavaScript": '<text text-anchor="middle" y="6" fill="#e2e8f0" font-size="16" font-weight="700">JS</text>',
        "TypeScript": '<text text-anchor="middle" y="6" fill="#e2e8f0" font-size="16" font-weight="700">TS</text>',
        "Python": (
            '<g transform="translate(-10.8 -10.8) scale(0.9)">'
            '<path d="M11.914 0C5.82.001 6.2 2.656 6.2 2.656l.007 2.752h5.814v.826H3.9S0 5.79 0 11.976s3.404 5.96 3.404 5.96h2.03v-2.868s-.11-3.404 3.35-3.404h5.766s3.24.052 3.24-3.13V3.285S18.28 0 11.914 0zM8.708 1.894a1.045 1.045 0 110 2.09 1.045 1.045 0 010-2.09z" fill="#e2e8f0"/>'
            '<path d="M12.086 24c6.094-.001 5.714-2.656 5.714-2.656l-.007-2.752h-5.814v-.826h8.121S24 18.21 24 12.024s-3.404-5.96-3.404-5.96h-2.03v2.868s.11 3.404-3.35 3.404H9.45s-3.24-.052-3.24 3.13v5.249S5.72 24 12.086 24zm3.206-1.894a1.045 1.045 0 110-2.09 1.045 1.045 0 010 2.09z" fill="#60a5fa"/>'
            "</g>"
        ),
        "Kotlin": (
            '<polygon points="-9,-9 9,-9 0,0 9,9 -9,9" fill="#60a5fa"/>'
            '<polygon points="-9,-9 9,-9 0,0 -9,0" fill="#e2e8f0" opacity="0.65"/>'
        ),
        "Git": (
            '<g fill="#e2e8f0">'
            '<path d="M-4.5 -7V7.5 M-4.5 4 Q5.5 3 5.5 -4" stroke="#60a5fa" stroke-width="2.2" fill="none"/>'
            '<circle cx="-4.5" cy="-7" r="2.8"/>'
            '<circle cx="-4.5" cy="7.5" r="2.8"/>'
            '<circle cx="5.5" cy="-4.5" r="2.8"/>'
            "</g>"
        ),
        "React": (
            '<ellipse rx="11.5" ry="4.2" transform="rotate(0)" fill="none" stroke="#60a5fa" stroke-width="1.35"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(60)" fill="none" stroke="#60a5fa" stroke-width="1.35"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(120)" fill="none" stroke="#60a5fa" stroke-width="1.35"/>'
            '<circle r="2.2" fill="#e2e8f0"/>'
        ),
        "React Native": (
            '<rect x="-7.5" y="-11.5" width="15" height="23" rx="2.8" fill="none" stroke="#60a5fa" stroke-width="1.4"/>'
            '<line x1="-2" y1="-9" x2="2" y2="-9" stroke="#60a5fa" stroke-width="1.2" stroke-linecap="round"/>'
            '<g transform="translate(0 1)">'
            '<ellipse rx="5.2" ry="2" transform="rotate(0)" fill="none" stroke="#e2e8f0" stroke-width="1.1"/>'
            '<ellipse rx="5.2" ry="2" transform="rotate(60)" fill="none" stroke="#e2e8f0" stroke-width="1.1"/>'
            '<ellipse rx="5.2" ry="2" transform="rotate(120)" fill="none" stroke="#e2e8f0" stroke-width="1.1"/>'
            '<circle r="1.2" fill="#e2e8f0"/>'
            "</g>"
        ),
        "Flutter": (
            '<g transform="translate(-10.8 -10.8) scale(0.9)">'
            '<path d="M14.314 0L2.3 12 6 15.7 21.684.013h-7.357z" fill="#e2e8f0"/>'
            '<path d="M14.328 11.072L7.857 17.53l6.47 6.47H21.7l-6.46-6.468 6.46-6.46h-7.37z" fill="#60a5fa"/>'
            "</g>"
        ),
        "Electron.js": (
            '<circle r="11" fill="none" stroke="#60a5fa" stroke-width="1.1" stroke-dasharray="15 5" opacity="0.7"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(35)" fill="none" stroke="#e2e8f0" stroke-width="1.3"/>'
            '<ellipse rx="11.5" ry="4.2" transform="rotate(-35)" fill="none" stroke="#e2e8f0" stroke-width="1.3"/>'
            '<circle r="2.1" fill="#e2e8f0"/>'
            '<circle cx="9.2" cy="-5.3" r="1.6" fill="#93c5fd"/>'
            '<circle cx="-9.2" cy="5.3" r="1.6" fill="#93c5fd"/>'
        ),
        "Node.js": (
            '<polygon points="0,-11.5 10,-5.8 10,5.8 0,11.5 -10,5.8 -10,-5.8" fill="none" stroke="#60a5fa" stroke-width="1.5"/>'
            '<text text-anchor="middle" y="4.5" fill="#e2e8f0" font-size="11.5" font-weight="700">JS</text>'
        ),
        "Express": '<text text-anchor="middle" y="6" fill="#e2e8f0" font-size="16" font-weight="700">ex</text>',
        "MongoDB": (
            '<path d="M0 -11.5 Q-10 0 0 10.5 Q10 0 0 -11.5" fill="#e2e8f0"/>'
            '<path d="M0 -2V12" stroke="#0f1f3d" stroke-width="1.6"/>'
        ),
        "PostgreSQL": (
            '<path d="M-2 -10 C-8 -10 -11 -5 -9.5 1 C-8.5 4.5 -5.5 5 -3.5 3.5 C-3.5 6.5 -1.5 8 1 8 L1.5 11.5 L4.2 11.5 L3.8 6.8 C7 6 10 2.5 10 -2.5 C10 -7.2 5.5 -10 -2 -10 Z" fill="none" stroke="#e2e8f0" stroke-width="1.5" stroke-linejoin="round"/>'
            '<path d="M-5.5 -4.5 C-8 -3 -8 1 -5.5 2.5" fill="none" stroke="#60a5fa" stroke-width="1.3" stroke-linecap="round"/>'
            '<circle cx="2" cy="-3.5" r="1.3" fill="#e2e8f0"/>'
            '<path d="M4.2 2 L6.8 4.8" stroke="#93c5fd" stroke-width="1.4" stroke-linecap="round"/>'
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
        '<rect width="960" height="228" fill="#060b16" rx="18"/>',
    ]

    y = 24.0
    for items, font_size in rows:
        n = len(items)
        gap = 12.0 if n == 5 else 14.0
        card_w = (904.0 - (n - 1) * gap) / n
        for idx, name in enumerate(items):
            px = 28.0 + idx * (card_w + gap)
            parts.append(
                f'<rect x="{px:.1f}" y="{y:.1f}" width="{card_w:.1f}" height="52" rx="13" fill="#0b1426" stroke="#1b3154"/>'
            )
            parts.append(
                f'<g transform="translate({px + 26:.1f} {y + 26:.1f})">'
                '<rect x="-18" y="-18" width="36" height="36" rx="9" fill="#0f1f3d" stroke="#27477a"/>'
                f"{icons[name]}"
                "</g>"
            )
            parts.append(
                f'<text x="{px + 54:.1f}" y="{y + 32.5:.1f}" font-size="{font_size}" font-weight="600" fill="#f1f5f9">{escape(name)}</text>'
            )
        y += 64.0

    parts.append("</svg>")
    return "".join(parts)


def achievement_icon(slug: str) -> str:
    if slug == "pull-shark":
        return (
            '<path d="M-8 6 C-6 -3 -1 -9 6 -10 C4 -3 5 2 9 6 Z" fill="#e2e8f0" opacity="0.95"/>'
            '<path d="M-9 8 H9" stroke="#60a5fa" stroke-width="1.8" stroke-linecap="round"/>'
        )
    if slug == "yolo":
        return (
            '<path d="M2 -10 L-7 1 H0 L-2 10 L7 -1 H0 Z" fill="#e2e8f0"/>'
        )
    if slug == "pair-extraordinaire":
        return (
            '<circle cx="-4.5" cy="-4" r="3.5" fill="none" stroke="#e2e8f0" stroke-width="1.7"/>'
            '<circle cx="4.5" cy="-4" r="3.5" fill="none" stroke="#60a5fa" stroke-width="1.7"/>'
            '<path d="M-10 7 C-10 3 -7.5 1.5 -4.5 1.5 C-1.5 1.5 1 3 1 7" fill="none" stroke="#e2e8f0" stroke-width="1.7" stroke-linecap="round"/>'
            '<path d="M-1 7 C-1 3 1.5 1.5 4.5 1.5 C7.5 1.5 10 3 10 7" fill="none" stroke="#60a5fa" stroke-width="1.7" stroke-linecap="round"/>'
        )
    if slug == "quickdraw":
        return (
            '<circle r="8.5" fill="none" stroke="#60a5fa" stroke-width="1.6"/>'
            '<path d="M0 -5 V0 L4 2.5" fill="none" stroke="#e2e8f0" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
            '<path d="M-3 -10.5 H3" stroke="#93c5fd" stroke-width="1.8" stroke-linecap="round"/>'
        )
    return '<polygon points="0,-10 3,-3 10,-2 5,3 6,10 0,6 -6,10 -5,3 -10,-2 -3,-3" fill="#e2e8f0"/>'


def get_badge_data_uri(slug: str, img_url: str = "") -> str | None:
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        return None
    cache_key = (slug, img_url)
    with _BADGE_LOCK:
        if cache_key in _BADGE_CACHE:
            return _BADGE_CACHE[cache_key]

    local_path = BADGES_DIR / f"{slug}.png"
    raw_bytes: bytes | None = None
    mime = "image/png"

    if local_path.exists() and (not img_url or img_url == LOCAL_BADGE_URLS.get(slug)):
        raw_bytes = local_path.read_bytes()
    elif img_url.startswith("https://github.githubassets.com/"):
        try:
            req = urllib.request.Request(img_url, headers={"User-Agent": "sufail-ai-profile-updater"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw_bytes = resp.read()
            if img_url.lower().endswith(".webp"):
                mime = "image/webp"
        except Exception:
            if local_path.exists():
                raw_bytes = local_path.read_bytes()
    elif local_path.exists():
        raw_bytes = local_path.read_bytes()

    if not raw_bytes:
        return None

    uri = f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('ascii')}"
    with _BADGE_LOCK:
        _BADGE_CACHE[cache_key] = uri
    return uri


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
        '<rect width="960" height="156" fill="#060b16" rx="18"/>',
    ]

    for idx, item in enumerate(items):
        slug = item["slug"]
        title = item.get("title") or ACHIEVEMENT_META.get(slug, (slug, ""))[0]
        subtitle = ACHIEVEMENT_META.get(slug, (title, "GitHub Achievement"))[1]
        tier = item.get("tier", "")
        img_url = item.get("img_url", "")
        px = 28.0 + idx * (card_w + gap)
        cx = px + card_w / 2.0

        parts.append(
            f'<rect x="{px:.1f}" y="20" width="{card_w:.1f}" height="116" rx="14" fill="#0b1426" stroke="#1b3154"/>'
        )
        if tier:
            pill_w = 34.0
            pill_x = px + card_w - pill_w - 12.0
            parts.append(
                f'<rect x="{pill_x:.1f}" y="30" width="{pill_w:.1f}" height="20" rx="10" fill="#142a4f" stroke="#60a5fa"/>'
                f'<text x="{pill_x + pill_w / 2:.1f}" y="44" text-anchor="middle" font-size="11.5" font-weight="700" fill="#e2e8f0">{escape(tier)}</text>'
            )

        ring_stroke = "#93c5fd" if tier else "#27477a"
        data_uri = get_badge_data_uri(slug, img_url)
        if data_uri:
            icon_markup = (
                f'<circle r="25" fill="#0f1f3d" stroke="{ring_stroke}" stroke-width="1.2"/>'
                f'<image x="-24" y="-24" width="48" height="48" href="{data_uri}"/>'
            )
        else:
            icon_markup = (
                f'<circle r="21" fill="#0f1f3d" stroke="{ring_stroke}" stroke-width="1.4"/>'
                f"{achievement_icon(slug)}"
            )

        parts.append(
            f'<g transform="translate({cx:.1f} 54)">'
            f"{icon_markup}"
            "</g>"
        )
        parts.append(
            f'<text x="{cx:.1f}" y="102" text-anchor="middle" font-size="{title_size}" font-weight="700" fill="#f1f5f9">{escape(title)}</text>'
            f'<text x="{cx:.1f}" y="121" text-anchor="middle" font-size="{sub_size}" fill="#94a3b8">{escape(subtitle)}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def dot_color(count: int) -> str:
    if count <= 0:
        return "#121e36"
    if count <= 3:
        return "#1b3563"
    if count <= 8:
        return "#285499"
    if count <= 15:
        return "#60a5fa"
    return "#e2e8f0"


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

    visible_start_dt = date.fromisoformat(min(d for d, _, _ in weeks_map[0]))
    if visible_start_dt.year == end_dt.year:
        range_label = f"{visible_start_dt.strftime('%b').upper()} — {end_dt.strftime('%b %Y').upper()}"
    else:
        range_label = f"{visible_start_dt.strftime('%b %Y').upper()} — {end_dt.strftime('%b %Y').upper()}"

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 308" font-family="Arial, sans-serif">',
        f"<title>{escape(USERNAME)} · contributions &amp; stats</title>",
        '<rect width="960" height="308" fill="#060b16" rx="18"/>',
        "<style>@keyframes shine{0%,25%,100%{opacity:0}12%{opacity:.85}}"
        ".light{opacity:0;animation:shine 8s ease-in-out infinite}"
        "@media(prefers-reduced-motion:reduce){.light{animation:none}}</style>",
        f'<text x="28" y="45" font-size="30" font-weight="700" fill="#e2e8f0">{total_contribs:,} contributions</text>',
        f'<text x="932" y="44" text-anchor="end" font-size="22" font-weight="400" fill="#94a3b8">{escape(range_label)}</text>',
    ]

    for lx, m_text in month_labels:
        parts.append(
            f'<text x="{lx:.0f}" y="78" font-size="17" font-weight="400" fill="#94a3b8">{escape(m_text)}</text>'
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
                    f'<circle class="light" cx="{cx:.0f}" cy="{cy}" r="6" fill="#f8fafc" style="animation-delay:{delay:.3f}s"/>'
                )

    # Bottom stats strip
    long_len, long_start, long_end = longest_streak
    cur_len, cur_start, cur_end = current_streak
    long_range = format_date_range(long_start, long_end, include_year=True)
    cur_range = format_date_range(cur_start, cur_end, include_year=False) if cur_len > 0 else "No commits today"

    long_val = f"{long_len} day" if long_len == 1 else f"{long_len} days"
    cur_val = f"{cur_len} day" if cur_len == 1 else f"{cur_len} days"

    parts.append('<line x1="28" y1="234" x2="932" y2="234" stroke="#13233d" stroke-width="1"/>')

    # Longest streak block
    parts.append(
        '<g transform="translate(28 250)">'
        '<path d="M5.5 0.5 C7.5 3.2 8.5 5 8.5 7 A4 4 0 0 1 0.5 7 C0.5 4.8 2 3.2 3.2 2 C3.4 3.4 4.2 4 4.8 4 C4.4 2.5 4.8 1.4 5.5 0.5 Z" fill="#60a5fa"/>'
        '<text x="15" y="10" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#94a3b8">LONGEST STREAK</text>'
        f'<text x="0" y="36" font-size="20" font-weight="700" fill="#e2e8f0">{escape(long_val)}'
        f'<tspan font-size="13" font-weight="400" fill="#94a3b8"> · {escape(long_range)}</tspan></text>'
        "</g>"
    )

    # Current streak block
    parts.append(
        '<g transform="translate(365 250)">'
        '<path d="M5.5 0.5 L1 6.5 H5 L3.8 11.5 L9.5 5 H5.5 Z" fill="#93c5fd"/>'
        '<text x="15" y="10" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#94a3b8">CURRENT STREAK</text>'
        f'<text x="0" y="36" font-size="20" font-weight="700" fill="#f1f5f9">{escape(cur_val)}'
        f'<tspan font-size="13" font-weight="400" fill="#94a3b8"> · {escape(cur_range)}</tspan></text>'
        "</g>"
    )

    # Last commit block
    parts.append(
        '<g transform="translate(658 250)">'
        '<circle cx="5.5" cy="5.5" r="3" fill="none" stroke="#60a5fa" stroke-width="1.8"/>'
        '<line x1="0" y1="5.5" x2="2.5" y2="5.5" stroke="#60a5fa" stroke-width="1.8" stroke-linecap="round"/>'
        '<line x1="8.5" y1="5.5" x2="11" y2="5.5" stroke="#60a5fa" stroke-width="1.8" stroke-linecap="round"/>'
        '<text x="16" y="10" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#94a3b8">LAST COMMIT</text>'
        f'<text x="0" y="36" font-size="20" font-weight="700" fill="#93c5fd">{escape(last_commit_text)}'
        f'<tspan font-size="13" font-weight="400" fill="#94a3b8"> · {escape(last_commit_context)}</tspan></text>'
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
    xhr_headers = {"X-Requested-With": "XMLHttpRequest"}

    def fetch_rolling() -> tuple[dict[str, int], int | None]:
        raw = http_get(f"https://github.com/users/{USERNAME}/contributions", headers=xhr_headers)
        return parse_contributions_html(raw)

    def fetch_year(year: int) -> tuple[int, dict[str, int]]:
        can_cache = year < ist_today.year - 1 or (year < ist_today.year and (ist_today.month > 1 or ist_today.day > 2))
        if can_cache:
            with _PAST_YEAR_LOCK:
                cached = _PAST_YEAR_CACHE.get(year)
                if cached is not None:
                    return year, dict(cached)
        try:
            y_html = http_get(
                f"https://github.com/users/{USERNAME}/contributions?from={year}-01-01&to={year}-12-31",
                headers=xhr_headers,
            )
            y_days, _ = parse_contributions_html(y_html)
            if can_cache and y_days:
                with _PAST_YEAR_LOCK:
                    _PAST_YEAR_CACHE[year] = dict(y_days)
            return year, y_days
        except urllib.error.URLError:
            return year, {}

    def fetch_ach() -> list[dict[str, str]]:
        try:
            ach_html = http_get(f"https://github.com/{USERNAME}?tab=achievements")
            parsed_ach = parse_achievements_html(ach_html)
            if parsed_ach:
                return parsed_ach
        except Exception:
            pass
        return FALLBACK_ACHIEVEMENTS

    years = list(range(start_year, ist_today.year + 1))
    with ThreadPoolExecutor(max_workers=6) as pool:
        fut_rolling = pool.submit(fetch_rolling)
        fut_ach = pool.submit(fetch_ach)
        fut_years = [pool.submit(fetch_year, y) for y in years]

        rolling_days, rolling_total = fut_rolling.result()
        achievements = fut_ach.result()
        all_days: dict[str, int] = {}
        for fy in fut_years:
            _, y_days = fy.result()
            all_days.update(y_days)

    if not all_days:
        all_days = dict(rolling_days)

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


def fetch_commit_hours(
    username: str,
    token: str | None,
    profile_token: str | None,
    snapshot_dir: Path | None,
) -> tuple[list[int], int]:
    ist = timezone(timedelta(hours=5, minutes=30))
    hours = [0] * 24
    total_samples = 0

    def add_commit(iso_date: str | None, name: str, email: str, msg: str) -> None:
        nonlocal total_samples
        if not iso_date or is_automated_commit(name, email, msg):
            return
        low = (name + " " + email).lower()
        if "sufail" not in low and "slx" not in low:
            return
        dt = datetime.fromisoformat(iso_date.replace("Z", "+00:00")).astimezone(ist)
        hours[dt.hour] += 1
        total_samples += 1

    if snapshot_dir:
        snap_file = snapshot_dir / "gh_repo_commits.json"
        if snap_file.exists():
            for c in json.loads(snap_file.read_text()):
                add_commit(c.get("date"), c.get("name", ""), c.get("email", ""), c.get("msg", ""))
        return hours, total_samples

    gql_token = profile_token or token
    if gql_token:
        gql = """
        query($login: String!) {
          user(login: $login) {
            repositories(first: 30, ownerAffiliations: [OWNER, COLLABORATOR], orderBy: {field: PUSHED_AT, direction: DESC}) {
              nodes {
                defaultBranchRef {
                  target {
                    ... on Commit {
                      history(first: 60) {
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
            res = github_graphql(gql, {"login": username}, gql_token)
            repos = res.get("data", {}).get("user", {}).get("repositories", {}).get("nodes", [])
            for repo in repos:
                ref = repo.get("defaultBranchRef") or {}
                hist = (ref.get("target") or {}).get("history", {}).get("nodes", [])
                for c in hist:
                    author = c.get("author") or {}
                    add_commit(
                        c.get("committedDate"),
                        author.get("name") or "",
                        author.get("email") or "",
                        c.get("messageHeadline") or "",
                    )
            if total_samples > 0:
                return hours, total_samples
        except Exception:
            pass

    try:
        repos = github_api_get(f"/users/{username}/repos?sort=pushed&per_page=20", token)
        if isinstance(repos, list):
            full_names = [r.get("full_name", "") for r in repos if r.get("full_name")]

            def fetch_repo_commits(full_name: str) -> list[dict]:
                try:
                    data = github_api_get(f"/repos/{full_name}/commits?per_page=50", token)
                    return data if isinstance(data, list) else []
                except Exception:
                    return []

            with ThreadPoolExecutor(max_workers=6) as pool:
                for commits in pool.map(fetch_repo_commits, full_names):
                    for c in commits:
                        cm = c.get("commit") or {}
                        author = cm.get("author") or {}
                        committer = cm.get("committer") or {}
                        add_commit(
                            author.get("date") or committer.get("date"),
                            f"{author.get('name', '')} {committer.get('name', '')}",
                            f"{author.get('email', '')} {committer.get('email', '')}",
                            cm.get("message") or "",
                        )
    except Exception:
        pass

    if total_samples == 0:
        repo_names = fetch_public_repo_names(username, limit=15) or [username]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for entries in pool.map(lambda r: fetch_atom_commits(f"{username}/{r}"), repo_names):
                for entry in entries:
                    add_commit(entry["date"], entry["name"], entry["email"], entry["msg"])

    return hours, total_samples


def format_hour_12(hour24: int) -> str:
    h = hour24 % 24
    if h == 0:
        return "12 AM"
    if h < 12:
        return f"{h} AM"
    if h == 12:
        return "12 PM"
    return f"{h - 12} PM"


def compute_archetype(
    hours: list[int],
    rolling_days: dict[str, int],
    all_days: dict[str, int],
    longest_streak: tuple[int, str, str],
) -> dict[str, object]:
    total_h = sum(hours)
    night_pct = (sum(hours[21:24]) + sum(hours[0:4])) / total_h if total_h else 0.0
    early_pct = sum(hours[5:11]) / total_h if total_h else 0.0

    wd = [0] * 7
    for d_str, cnt in rolling_days.items():
        wd[date.fromisoformat(d_str).weekday()] += cnt
    total_c = sum(wd)
    weekend_pct = (wd[5] + wd[6]) / total_c if total_c else 0.0

    wd_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    best_wd = wd_names[max(range(7), key=lambda i: wd[i])] if total_c else "Mon"

    active_days = sum(1 for c in rolling_days.values() if c > 0)
    total_days = max(1, len(rolling_days))
    active_pct = round(active_days * 100 / total_days)

    all_time_total = sum(all_days.values()) if all_days else sum(rolling_days.values())
    peak_source = all_days if all_days else rolling_days
    peak_date_str, peak_count = max(peak_source.items(), key=lambda x: x[1]) if peak_source else ("", 0)
    peak_date_fmt = date.fromisoformat(peak_date_str).strftime("%b %-d") if peak_date_str else ""

    if night_pct >= 0.40:
        title = "Night Owl"
        subtitle = f"{round(night_pct * 100)}% commits after 9 PM"
        icon = "owl"
    elif early_pct >= 0.40:
        title = "Early Bird"
        subtitle = f"{round(early_pct * 100)}% morning commits"
        icon = "sun"
    elif weekend_pct >= 0.40:
        title = "Weekend Sprinter"
        subtitle = f"{round(weekend_pct * 100)}% weekend output"
        icon = "bolt"
    elif longest_streak[0] >= 21:
        title = "Streak Runner"
        subtitle = f"{longest_streak[0]}-day best · {best_wd} peak"
        icon = "flame"
    elif peak_count >= 20:
        title = "Surge Shipper"
        subtitle = f"{peak_count}-commit peak · {best_wd} peak"
        icon = "bolt"
    else:
        title = "Steady Builder"
        subtitle = f"{active_pct}% active days · {best_wd} peak"
        icon = "code"

    return {
        "title": title,
        "subtitle": subtitle,
        "icon": icon,
        "all_time": all_time_total,
        "peak_count": peak_count,
        "peak_date": peak_date_fmt,
        "active_days": active_days,
        "active_pct": active_pct,
    }


def archetype_icon(kind: str) -> str:
    if kind == "owl":
        return (
            '<path d="M4 -8 A8.5 8.5 0 1 0 10 4 A6.8 6.8 0 1 1 4 -8 Z" fill="#e2e8f0"/>'
            '<circle cx="-5" cy="-5" r="1.2" fill="#93c5fd"/>'
        )
    if kind == "sun":
        return (
            '<circle r="4.8" fill="#e2e8f0"/>'
            '<path d="M0 -9.5 V-7.2 M0 7.2 V9.5 M-9.5 0 H-7.2 M7.2 0 H9.5 M-6.7 -6.7 L-5.1 -5.1 M5.1 5.1 L6.7 6.7 M-6.7 6.7 L-5.1 5.1 M5.1 -5.1 L6.7 -6.7" stroke="#60a5fa" stroke-width="1.6" stroke-linecap="round"/>'
        )
    if kind == "flame":
        return (
            '<circle class="flame-glow" cy="1" r="12" fill="#3b82f6"/>'
            '<g class="flame-outer">'
            '<path d="M1 -10 C4.5 -5 7 -2 7 2 A7 7 0 0 1 -7 2 C-7 -2 -4.5 -5 -2.5 -7.2 C-2 -4.5 -0.8 -3.5 0.2 -3.5 C-0.5 -6 0 -8.2 1 -10 Z" fill="#60a5fa"/>'
            '<path class="flame-core" d="M0 -1 C2 1 3 2.5 3 4.2 A3 3 0 0 1 -3 4.2 C-3 2.5 -1.8 1 0 -1 Z" fill="#f1f5f9"/>'
            "</g>"
            '<circle class="flame-spark" cx="1.8" cy="-8.5" r="1.2" fill="#f8fafc"/>'
        )
    if kind == "bolt":
        return '<path d="M2 -10 L-7 1 H0 L-2 10 L7 -1 H0 Z" fill="#e2e8f0"/>'
    return (
        '<path d="M-3 -6 L-9 0 L-3 6 M3 -6 L9 0 L3 6 M1 -7 L-1 7" fill="none" stroke="#e2e8f0" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    )


def render_rhythm_svg(
    hours: list[int],
    sample_count: int,
    archetype: dict[str, object],
) -> str:
    x0, x1 = 52.0, 574.0
    base_y, top_y = 152.0, 74.0
    height = base_y - top_y
    step_x = (x1 - x0) / 24.0

    series = hours + [hours[0]]
    max_val = max(series) if any(series) else 1
    pts = [
        (x0 + i * step_x, base_y - (val / max_val) * height if max_val > 0 else base_y)
        for i, val in enumerate(series)
    ]

    # Smooth cubic Bezier path with clamped control points so wave stays within [top_y, base_y]
    line_cmds = [f"M {pts[0][0]:.1f} {pts[0][1]:.1f}"]
    for i in range(len(pts) - 1):
        p0 = pts[i - 1] if i > 0 else pts[i]
        p1 = pts[i]
        p2 = pts[i + 1]
        p3 = pts[i + 2] if i + 2 < len(pts) else pts[i + 1]
        c1x = p1[0] + (p2[0] - p0[0]) / 6.0
        c1y = min(base_y, max(top_y, p1[1] + (p2[1] - p0[1]) / 6.0))
        c2x = p2[0] - (p3[0] - p1[0]) / 6.0
        c2y = min(base_y, max(top_y, p2[1] - (p3[1] - p1[1]) / 6.0))
        line_cmds.append(f"C {c1x:.1f} {c1y:.1f}, {c2x:.1f} {c2y:.1f}, {p2[0]:.1f} {p2[1]:.1f}")

    line_d = " ".join(line_cmds)
    area_d = f"{line_d} L {x1:.1f} {base_y:.1f} L {x0:.1f} {base_y:.1f} Z"

    if any(hours):
        best_start = max(range(24), key=lambda h: hours[h] + hours[(h + 1) % 24] + hours[(h + 2) % 24])
        peak_window = f"Peak {format_hour_12(best_start)} – {format_hour_12(best_start + 3)} IST"
        peak_h = max(range(24), key=lambda h: hours[h])
        px, py = pts[peak_h]
    else:
        peak_window = "IST (UTC+5:30)"
        px, py = x0, base_y

    ticks = [(0, "12a"), (3, "3a"), (6, "6a"), (9, "9a"), (12, "12p"), (15, "3p"), (18, "6p"), (21, "9p"), (24, "12a")]

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 214" font-family="Arial, sans-serif">',
        f"<title>{escape(USERNAME)} · coding rhythm &amp; archetype</title>",
        '<defs><linearGradient id="waveFill" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#3b82f6" stop-opacity="0.36"/>'
        '<stop offset="100%" stop-color="#0b1426" stop-opacity="0.02"/>'
        "</linearGradient></defs>",
        "<style>@keyframes peakPulse{0%,100%{opacity:.25;transform:scale(1)}50%{opacity:.8;transform:scale(1.45)}}"
        "@keyframes flameDance{0%,100%{transform:scale(1,1) skewX(0deg)}25%{transform:scale(.95,1.08) skewX(-3deg)}55%{transform:scale(1.04,.96) skewX(2.5deg)}80%{transform:scale(.98,1.05) skewX(-1.5deg)}}"
        "@keyframes flameCore{0%,100%{transform:scale(1,1)}50%{transform:scale(.88,1.15)}}"
        "@keyframes flameGlow{0%,100%{opacity:.14;transform:scale(.95)}50%{opacity:.32;transform:scale(1.12)}}"
        "@keyframes sparkRise{0%{opacity:0;transform:translate(0,1px) scale(.7)}30%{opacity:.95}100%{opacity:0;transform:translate(-1.5px,-5px) scale(.3)}}"
        ".peak-ring{transform-box:fill-box;transform-origin:center;animation:peakPulse 2.8s ease-in-out infinite}"
        ".flame-outer{transform-box:fill-box;transform-origin:50% 95%;animation:flameDance 1.8s ease-in-out infinite}"
        ".flame-core{transform-box:fill-box;transform-origin:50% 90%;animation:flameCore 1.2s ease-in-out infinite}"
        ".flame-glow{transform-box:fill-box;transform-origin:center;animation:flameGlow 1.8s ease-in-out infinite}"
        ".flame-spark{transform-box:fill-box;transform-origin:center;animation:sparkRise 1.6s ease-out infinite}"
        "@media(prefers-reduced-motion:reduce){.peak-ring,.flame-outer,.flame-core,.flame-glow,.flame-spark{animation:none}.peak-ring{opacity:.4}.flame-glow{opacity:.18}.flame-spark{opacity:0}}</style>",
        '<rect width="960" height="214" fill="#060b16" rx="18"/>',
        # Left panel: Coding Rhythm
        '<rect x="28" y="20" width="570" height="174" rx="14" fill="#0b1426" stroke="#1b3154"/>',
        '<g transform="translate(48 36)">'
        '<circle cx="5.5" cy="5.5" r="4.5" fill="none" stroke="#60a5fa" stroke-width="1.5"/>'
        '<path d="M5.5 3 V5.7 L7.5 6.8" fill="none" stroke="#e2e8f0" stroke-width="1.4" stroke-linecap="round"/>'
        '<text x="16" y="9.5" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#94a3b8">CODING RHYTHM</text>'
        "</g>",
        f'<text x="578" y="45.5" text-anchor="end" font-size="13" font-weight="700" fill="#e2e8f0">{escape(peak_window)}</text>',
        '<line x1="52" y1="74" x2="574" y2="74" stroke="#13233d" stroke-dasharray="3 4"/>',
        '<line x1="52" y1="113" x2="574" y2="113" stroke="#13233d" stroke-dasharray="3 4"/>',
        '<line x1="52" y1="152" x2="574" y2="152" stroke="#182d4f"/>',
        f'<path d="{area_d}" fill="url(#waveFill)"/>',
        f'<path d="{line_d}" fill="none" stroke="#60a5fa" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>',
    ]

    if any(hours):
        parts.append(
            f'<line x1="{px:.1f}" y1="{py:.1f}" x2="{px:.1f}" y2="{base_y:.1f}" stroke="#285499" stroke-dasharray="2 3"/>'
            f'<circle class="peak-ring" cx="{px:.1f}" cy="{py:.1f}" r="6.5" fill="#93c5fd"/>'
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="#f8fafc" stroke="#0b1426" stroke-width="1.4"/>'
        )

    for h_idx, label in ticks:
        tx = x0 + h_idx * step_x
        parts.append(
            f'<text x="{tx:.1f}" y="174" text-anchor="middle" font-size="10.5" fill="#94a3b8">{label}</text>'
        )

    # Right panel: Developer Archetype
    a_title = str(archetype["title"])
    a_sub = str(archetype["subtitle"])
    a_icon = str(archetype["icon"])
    all_time_val = f"{int(archetype['all_time']):,} contributions"
    peak_val = f"{archetype['peak_count']} commits ({archetype['peak_date']})" if archetype["peak_date"] else f"{archetype['peak_count']} commits"
    cons_val = f"{archetype['active_days']} active days ({archetype['active_pct']}%)"

    parts.extend(
        [
            '<rect x="614" y="20" width="318" height="174" rx="14" fill="#0b1426" stroke="#1b3154"/>',
            '<text x="634" y="45.5" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#94a3b8">DEVELOPER ARCHETYPE</text>',
            '<g transform="translate(654 82)">'
            '<rect x="-20" y="-20" width="40" height="40" rx="11" fill="#0f1f3d" stroke="#93c5fd" stroke-width="1.2"/>'
            f"{archetype_icon(a_icon)}"
            "</g>",
            f'<text x="686" y="79" font-size="21" font-weight="700" fill="#f1f5f9">{escape(a_title)}</text>',
            f'<text x="686" y="99" font-size="12.5" fill="#93c5fd">{escape(a_sub)}</text>',
            '<line x1="634" y1="118" x2="912" y2="118" stroke="#13233d"/>',
            '<text x="634" y="138" font-size="12" fill="#94a3b8">All-time</text>',
            f'<text x="912" y="138" text-anchor="end" font-size="12.5" font-weight="700" fill="#e2e8f0">{escape(all_time_val)}</text>',
            '<text x="634" y="158" font-size="12" fill="#94a3b8">Peak day</text>',
            f'<text x="912" y="158" text-anchor="end" font-size="12.5" font-weight="600" fill="#f1f5f9">{escape(peak_val)}</text>',
            '<text x="634" y="178" font-size="12" fill="#94a3b8">Consistency</text>',
            f'<text x="912" y="178" text-anchor="end" font-size="12.5" font-weight="600" fill="#f1f5f9">{escape(cons_val)}</text>',
            "</svg>",
        ]
    )

    return "".join(parts)


def fetch_languages(
    username: str,
    token: str | None,
    profile_token: str | None,
    snapshot_dir: Path | None,
) -> tuple[list[tuple[str, int]], int, bool]:
    totals: dict[str, int] = {}
    repo_count = 0
    includes_private = False

    if snapshot_dir:
        snap_file = snapshot_dir / "gh_langs.json"
        if snap_file.exists():
            payload = json.loads(snap_file.read_text())
            raw_totals = payload.get("totals") or {}
            totals = {str(k): int(v) for k, v in raw_totals.items() if int(v) > 0}
            repo_count = len(payload.get("per_repo") or {})
        sorted_langs = sorted(totals.items(), key=lambda x: (-x[1], x[0]))
        return sorted_langs, repo_count, False

    gql_token = profile_token or token
    if gql_token:
        gql = """
        query($login: String!) {
          user(login: $login) {
            repositories(first: 100, isFork: false, ownerAffiliations: [OWNER]) {
              nodes {
                isPrivate
                languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
                  edges {
                    size
                    node {
                      name
                    }
                  }
                }
              }
            }
          }
        }
        """
        try:
            res = github_graphql(gql, {"login": username}, gql_token)
            nodes = res.get("data", {}).get("user", {}).get("repositories", {}).get("nodes", [])
            for repo in nodes:
                repo_count += 1
                if repo.get("isPrivate"):
                    includes_private = True
                for edge in (repo.get("languages") or {}).get("edges") or []:
                    size = int(edge.get("size") or 0)
                    name = (edge.get("node") or {}).get("name") or ""
                    if size > 0 and name:
                        totals[name] = totals.get(name, 0) + size
            if totals:
                return sorted(totals.items(), key=lambda x: (-x[1], x[0])), repo_count, includes_private
        except Exception:
            totals.clear()
            repo_count = 0

    try:
        repos = github_api_get(f"/users/{username}/repos?per_page=100", token)
        if isinstance(repos, list):
            own_repos = [r for r in repos if not r.get("fork")]
            repo_count = len(own_repos)

            def get_repo_langs(repo: dict) -> dict[str, int]:
                url = repo.get("languages_url")
                if not url:
                    return {}
                try:
                    data = github_api_get(url, token)
                    return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
                except Exception:
                    return {}

            with ThreadPoolExecutor(max_workers=6) as pool:
                for langs in pool.map(get_repo_langs, own_repos):
                    for k, v in langs.items():
                        if v > 0:
                            totals[k] = totals.get(k, 0) + v
    except Exception:
        pass

    if not totals:
        try:
            raw = http_get(f"https://github.com/{username}?tab=repositories", timeout=10)
            lang_matches = re.findall(r'itemprop="programmingLanguage">([^<]+)<', raw)
            for lang in lang_matches:
                name = html.unescape(lang).strip()
                if name:
                    totals[name] = totals.get(name, 0) + 1
            repo_count = max(repo_count, len(fetch_public_repo_names(username, limit=30)))
        except Exception:
            pass

    return sorted(totals.items(), key=lambda x: (-x[1], x[0])), repo_count, includes_private


def render_languages_svg(
    langs: list[tuple[str, int]],
    repo_count: int,
    includes_private: bool,
) -> str:
    palette = ["#e2e8f0", "#60a5fa", "#3b82f6", "#93c5fd", "#cbd5e1", "#1e3a5f"]
    total_bytes = sum(v for _, v in langs)

    display_langs: list[tuple[str, int]] = []
    if len(langs) <= 6:
        display_langs = list(langs)
    else:
        display_langs = list(langs[:5])
        other_bytes = sum(v for _, v in langs[5:])
        if other_bytes > 0:
            display_langs.append(("Other", other_bytes))

    rows = 1 if len(display_langs) <= 3 else 2
    card_h = 148 if rows == 1 else 176
    inner_h = card_h - 40

    if total_bytes > 0:
        lang_word = "language" if len(langs) == 1 else "languages"
        scope = "public &amp; private" if includes_private else (f"{repo_count} repos" if repo_count else "public repos")
        right_label = f"{len(langs)} {lang_word} · {scope}"
    else:
        right_label = "No language data"

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 {card_h}" font-family="Arial, sans-serif">',
        f"<title>{escape(USERNAME)} · top languages</title>",
        '<defs><clipPath id="langBarClip"><rect x="48" y="62" width="864" height="14" rx="7"/></clipPath></defs>',
        f'<rect width="960" height="{card_h}" fill="#060b16" rx="18"/>',
        f'<rect x="28" y="20" width="904" height="{inner_h}" rx="14" fill="#0b1426" stroke="#1b3154"/>',
        '<g transform="translate(48 36)">'
        '<path d="M4.5 2 L1 5.5 L4.5 9 M9.5 2 L13 5.5 L9.5 9 M7.8 1.5 L6.2 9.5" fill="none" stroke="#60a5fa" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>'
        '<text x="19" y="9.5" font-size="11.5" font-weight="700" letter-spacing="0.9" fill="#94a3b8">TOP LANGUAGES</text>'
        "</g>",
        f'<text x="912" y="45.5" text-anchor="end" font-size="13" font-weight="700" fill="#e2e8f0">{right_label}</text>',
        '<rect x="48" y="62" width="864" height="14" rx="7" fill="#13233d"/>',
    ]

    if total_bytes > 0 and display_langs:
        parts.append('<g clip-path="url(#langBarClip)">')
        cur_x = 48.0
        for idx, (name, val) in enumerate(display_langs):
            if idx == len(display_langs) - 1:
                seg_w = max(0.0, 912.0 - cur_x)
            else:
                seg_w = max(4.0, (val / total_bytes) * 864.0)
                if cur_x + seg_w > 912.0:
                    seg_w = max(0.0, 912.0 - cur_x)
            color = palette[idx % len(palette)]
            pct = (val / total_bytes) * 100.0
            parts.append(
                f'<rect x="{cur_x:.2f}" y="62" width="{seg_w:.2f}" height="14" fill="{color}">'
                f"<title>{escape(name)} · {pct:.1f}%</title></rect>"
            )
            if idx > 0 and cur_x < 912.0:
                parts.append(f'<rect x="{cur_x - 1:.2f}" y="62" width="2" height="14" fill="#0b1426"/>')
            cur_x += seg_w
        parts.append('<rect x="48" y="62" width="864" height="3" fill="#ffffff" opacity="0.14"/>')
        parts.append("</g>")

        for idx, (name, val) in enumerate(display_langs):
            col = idx % 3
            row = idx // 3
            col_x = 48 + col * 296
            row_y = 104 + row * 28
            color = palette[idx % len(palette)]
            pct = (val / total_bytes) * 100.0
            pct_fill = "#e2e8f0" if idx == 0 else "#94a3b8"
            parts.append(
                f'<circle cx="{col_x + 5}" cy="{row_y - 4.5}" r="4.5" fill="{color}"/>'
                f'<text x="{col_x + 17}" y="{row_y}" font-size="13.5" font-weight="600" fill="#f1f5f9">{escape(name)}</text>'
                f'<text x="{col_x + 272}" y="{row_y}" text-anchor="end" font-size="13" font-weight="600" fill="{pct_fill}">{pct:.1f}%</text>'
            )

    parts.append("</svg>")
    return "".join(parts)


def generate_cards(snapshot_dir: Path | None = None, include_stack: bool = False) -> dict[str, object]:
    rolling_days, all_days, rolling_total, achievements, now_utc = load_data(snapshot_dir)
    ist_today = now_utc.astimezone(timezone(timedelta(hours=5, minutes=30))).date()
    longest_streak, current_streak = compute_streaks(all_days, ist_today)

    token = os.environ.get("GITHUB_TOKEN") or None
    profile_token = os.environ.get("PROFILE_TOKEN") or None

    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_latest = pool.submit(
            fetch_latest_commit, USERNAME, all_days, now_utc, token, profile_token, snapshot_dir
        )
        fut_hours = pool.submit(fetch_commit_hours, USERNAME, token, profile_token, snapshot_dir)
        fut_langs = pool.submit(fetch_languages, USERNAME, token, profile_token, snapshot_dir)
        last_commit_text, last_commit_context = fut_latest.result()
        hours, sample_count = fut_hours.result()
        langs, repo_count, includes_private = fut_langs.result()

    achievements_svg = render_achievements_svg(achievements)
    ET.fromstring(achievements_svg)

    activity_svg = render_activity_svg(
        rolling_days=rolling_days,
        rolling_total=rolling_total,
        longest_streak=longest_streak,
        current_streak=current_streak,
        last_commit_text=last_commit_text,
        last_commit_context=last_commit_context,
    )
    ET.fromstring(activity_svg)

    archetype = compute_archetype(hours, rolling_days, all_days, longest_streak)
    rhythm_svg = render_rhythm_svg(hours, sample_count, archetype)
    ET.fromstring(rhythm_svg)

    languages_svg = render_languages_svg(langs, repo_count, includes_private)
    ET.fromstring(languages_svg)

    svgs: dict[str, str] = {
        "achievements": achievements_svg,
        "activity": activity_svg,
        "rhythm": rhythm_svg,
        "languages": languages_svg,
    }
    if include_stack:
        stack_svg = render_stack_svg()
        ET.fromstring(stack_svg)
        svgs["stack"] = stack_svg

    return {
        "svgs": svgs,
        "meta": {
            "total": rolling_total,
            "longest_streak": longest_streak,
            "current_streak": current_streak,
            "last_commit": f"{last_commit_text} · {last_commit_context}",
            "achievements": len(achievements),
            "archetype": archetype["title"],
            "samples": sample_count,
            "languages": len(langs),
            "generated_at": now_utc.isoformat(),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Update GitHub profile SVG assets.")
    parser.add_argument("--include-stack", action="store_true", help="Regenerate assets/stack.svg too.")
    parser.add_argument("--snapshot-dir", type=Path, default=None, help="Optional directory with cached gh_* HTML/JSON files.")
    args = parser.parse_args()

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    result = generate_cards(snapshot_dir=args.snapshot_dir, include_stack=args.include_stack)
    svgs: dict[str, str] = result["svgs"]  # type: ignore[assignment]
    meta: dict[str, object] = result["meta"]  # type: ignore[assignment]

    for key, svg_text in svgs.items():
        (ASSETS_DIR / f"{key}.svg").write_text(svg_text, encoding="utf-8")

    stack_svg = svgs.get("stack") or (ASSETS_DIR / "stack.svg").read_text(encoding="utf-8")
    update_readme_cache_bust(
        {
            "stack.svg": stack_svg,
            "languages.svg": svgs["languages"],
            "achievements.svg": svgs["achievements"],
            "activity.svg": svgs["activity"],
            "rhythm.svg": svgs["rhythm"],
        }
    )

    print(
        f"Updated SVGs: total={meta['total']}, longest={meta['longest_streak']}, "
        f"current={meta['current_streak']}, last_commit='{meta['last_commit']}', "
        f"achievements={meta['achievements']}, archetype='{meta['archetype']}', "
        f"samples={meta['samples']}, languages={meta['languages']}"
    )


if __name__ == "__main__":
    main()
