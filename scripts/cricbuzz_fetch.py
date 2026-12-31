#!/usr/bin/env python3
"""Fetch live + recent matches from Cricbuzz and normalize to CricketData-like dicts.

Uses curl_cffi (Chrome TLS impersonation) against www.cricbuzz.com pages and
optional /api/mcenter JSON handlers. No API key.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

SITE = "https://www.cricbuzz.com"
LIST_PATHS = {
    "live": "/cricket-match/live-scores",
    "recent": "/cricket-match/live-scores/recent-matches",
}

JSON_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "referer": SITE + "/",
}
PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
}

_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_ENDED_STATES = {
    "complete",
    "completed",
    "abandon",
    "abandoned",
    "cancel",
    "cancelled",
    "result",
}
_UPCOMING_STATES = {"preview", "upcoming"}


def _session():
    from curl_cffi import requests as curl_requests

    return curl_requests.Session(impersonate="chrome")


def _get_text(sess, path: str, *, headers: dict, timeout: int = 45) -> str:
    url = SITE + path
    resp = sess.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code} on {path}")
    return resp.text or ""


def _flight_text(html: str) -> str:
    parts: list[str] = []
    for chunk in _CHUNK_RE.findall(html or ""):
        try:
            parts.append(json.loads('"' + chunk + '"'))
        except Exception:
            parts.append(
                chunk.encode("utf-8", "surrogatepass").decode(
                    "unicode_escape", errors="ignore"
                )
            )
    return "".join(parts)


def _parse_flight(text: str) -> dict[str, Any]:
    rows: dict[str, Any] = {}
    data = (text or "").encode("utf-8")
    pos, n = 0, len(data)
    while pos < n:
        colon = data.find(b":", pos)
        if colon < 0:
            break
        rid = data[pos:colon].decode("ascii", "ignore")
        if not re.fullmatch(r"[0-9a-f]+", rid):
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            pos = nl + 1
            continue
        pos = colon + 1
        if data[pos : pos + 1] == b"T":
            comma = data.find(b",", pos)
            try:
                length = int(data[pos + 1 : comma], 16)
            except ValueError:
                length = 0
            rows[rid] = data[comma + 1 : comma + 1 + length].decode("utf-8", "replace")
            pos = comma + 1 + length
            if data[pos : pos + 1] == b"\n":
                pos += 1
            continue
        nl = data.find(b"\n", pos)
        if nl < 0:
            nl = n
        body = data[pos:nl].decode("utf-8", "replace")
        pos = nl + 1
        if body[:1] in "[{":
            try:
                rows[rid] = json.loads(body)
                continue
            except ValueError:
                pass
        rows[rid] = body
    return rows


def _walk(obj: Any, key: str, hits: list[dict]) -> None:
    if isinstance(obj, dict):
        if key in obj:
            hits.append(obj)
        for value in obj.values():
            _walk(value, key, hits)
    elif isinstance(obj, list):
        for value in obj:
            _walk(value, key, hits)


def _groups_from_page(html: str) -> list[dict]:
    rows = _parse_flight(_flight_text(html))
    hits: list[dict] = []
    for row in rows.values():
        _walk(row, "typeMatches", hits)
        _walk(row, "matches", hits)

    for hit in hits:
        groups = hit.get("typeMatches")
        if groups is None:
            matches = hit.get("matches")
            if (
                isinstance(matches, list)
                and matches
                and isinstance(matches[0], dict)
                and "matchType" in matches[0]
            ):
                groups = matches
        if isinstance(groups, list) and groups:
            return groups
    return []


def _ms_to_iso(ms: Any) -> str:
    try:
        value = int(ms)
    except (TypeError, ValueError):
        return ""
    if value > 10**12:
        value //= 1000
    if value <= 0:
        return ""
    return (
        datetime.fromtimestamp(value, tz=timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%S")
    )


def _score_rows(team_name: str, team_score: dict | None) -> list[dict]:
    if not isinstance(team_score, dict):
        return []
    rows: list[tuple[int, dict]] = []
    for key, inn in team_score.items():
        if not isinstance(inn, dict):
            continue
        try:
            innings_id = int(inn.get("inningsId") or 0)
        except (TypeError, ValueError):
            innings_id = 0
        if innings_id <= 0:
            # Fallback: inngs1 / inngs2
            m = re.search(r"(\d+)$", str(key))
            innings_id = int(m.group(1)) if m else len(rows) + 1
        declared = bool(
            inn.get("isDeclared")
            or inn.get("declared")
            or inn.get("isDecl")
        )
        label = f"{team_name} Inning {innings_id}"
        if declared:
            label += " decl"
        rows.append(
            (
                innings_id,
                {
                    "r": inn.get("runs"),
                    "w": inn.get("wickets"),
                    "o": inn.get("overs"),
                    "inning": label,
                    "declared": declared,
                },
            )
        )
    rows.sort(key=lambda x: x[0])
    return [r for _, r in rows]


def _normalize(
    category: str,
    series_name: str,
    info: dict,
    match_score: dict,
) -> dict | None:
    mid = info.get("matchId")
    if mid is None:
        return None

    t1 = info.get("team1") or {}
    t2 = info.get("team2") or {}
    t1_name = str(t1.get("teamName") or t1.get("name") or "Team 1")
    t2_name = str(t2.get("teamName") or t2.get("name") or "Team 2")
    t1_short = str(t1.get("teamSName") or t1.get("shortName") or "")
    t2_short = str(t2.get("teamSName") or t2.get("shortName") or "")

    state = str(info.get("state") or "").strip()
    state_l = state.lower()
    ended = state_l in _ENDED_STATES
    upcoming = state_l in _UPCOMING_STATES
    started = (not upcoming) and (ended or bool(match_score) or state_l not in {""})

    venue_info = info.get("venueInfo") or {}
    ground = str(venue_info.get("ground") or "").strip()
    city = str(venue_info.get("city") or "").strip()
    venue = ", ".join(p for p in (ground, city) if p)

    desc = str(info.get("matchDesc") or "").strip()
    series = str(series_name or info.get("seriesName") or "").strip()
    fmt = str(info.get("matchFormat") or "").strip()
    category = str(category or "").strip()

    name_parts = [f"{t1_name} vs {t2_name}"]
    if desc:
        name_parts.append(desc)
    if series:
        name_parts.append(series)
    if category:
        name_parts.append(category)
    name = ", ".join(name_parts)

    scores = _score_rows(t1_name, (match_score or {}).get("team1Score"))
    scores += _score_rows(t2_name, (match_score or {}).get("team2Score"))
    # Keep batting order by inningsId encoded in labels when possible.
    def _inn_key(row: dict) -> int:
        m = re.search(r"Inning\s+(\d+)", str(row.get("inning") or ""), re.I)
        return int(m.group(1)) if m else 0

    scores.sort(key=_inn_key)

    return {
        "id": str(mid),
        "name": name,
        "matchType": fmt,
        "status": str(info.get("status") or state or ""),
        "venue": venue,
        "date": _ms_to_iso(info.get("startDate"))[:10],
        "dateTimeGMT": _ms_to_iso(info.get("startDate")),
        "matchStarted": bool(started and not upcoming),
        "matchEnded": bool(ended),
        "teams": [t1_name, t2_name],
        "teamInfo": [
            {"name": t1_name, "shortname": t1_short},
            {"name": t2_name, "shortname": t2_short},
        ],
        "score": scores,
        "series": series,
        "cricbuzzCategory": category,
        "cricbuzzState": state,
    }


def _extract_matches(html: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for group in _groups_from_page(html):
        category = str(group.get("matchType") or "")
        for sm in group.get("seriesMatches") or []:
            series = sm.get("seriesAdWrapper") or sm
            if not isinstance(series, dict):
                continue
            series_name = str(series.get("seriesName") or "")
            for raw in series.get("matches") or []:
                if not isinstance(raw, dict):
                    continue
                info = raw.get("matchInfo") or {}
                if not isinstance(info, dict):
                    continue
                normed = _normalize(
                    category, series_name, info, raw.get("matchScore") or {}
                )
                if not normed:
                    continue
                mid = normed["id"]
                if mid in seen:
                    continue
                seen.add(mid)
                out.append(normed)
    return out


def fetch_match_lists(sess=None) -> list[dict]:
    """Merge live + recent Cricbuzz lists into CricketData-shaped matches."""
    own = sess is None
    if own:
        sess = _session()
    try:
        by_id: dict[str, dict] = {}
        for kind, path in LIST_PATHS.items():
            html = _get_text(sess, path, headers=PAGE_HEADERS, timeout=45)
            # Real empty pages embed this marker in the rendered 404 body.
            if ">Nothing to show " in html and "typeMatches" not in html:
                continue
            for match in _extract_matches(html):
                mid = match["id"]
                # Prefer live-page copy when both exist (fresher status/score).
                if mid not in by_id or kind == "live":
                    by_id[mid] = match
        return list(by_id.values())
    finally:
        if own:
            try:
                sess.close()
            except Exception:
                pass


def fetch_all_matches() -> tuple[list[dict], dict]:
    matches = fetch_match_lists()
    info = {
        "hitsToday": None,
        "hitsLimit": None,
        "totalRows": len(matches),
        "source": "cricbuzz",
    }
    return matches, info
