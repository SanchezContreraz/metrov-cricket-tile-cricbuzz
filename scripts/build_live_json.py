#!/usr/bin/env python3
"""Fetch Cricbuzz live/recent matches, pick a preferred match, write flat live.json."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from cricbuzz_fetch import fetch_all_matches

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "preferences.json"
OUT_PATH = ROOT / "docs" / "live.json"
STATE_PATH = ROOT / "docs" / "state.json"
ENV_PATH = ROOT / ".env"

# Cricbuzz canary: no hit budget. Every Actions wake refreshes.
# Selection: LIVE by preference first; if none, COMPLETED by preference (skip upcoming).
INTL_TEST_FLIP_RECENCY_DAYS = 3
IST = ZoneInfo("Asia/Kolkata")

STATUS_SHORT_MAX = 30
FLIP_LIVE_PREFIX = "(•)"
FLIP_SHORT_MAX = 33
FLIP_LINE_TEAM_SHORTEN_OVER = 31

_TEST_BREAK_RE = (
    r"Stumps?|Lunch|Tea|Dinner|Drinks|Bad\s*lights?|Rain|Break"
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_dotenv() -> None:
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def load_config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def load_previous_live() -> dict:
    if not OUT_PATH.exists():
        return {}
    try:
        return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def match_start_dt(match: dict) -> datetime | None:
    return parse_iso(str(match.get("dateTimeGMT") or match.get("date") or ""))


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_stumps_status(status: str) -> bool:
    """True when status text is end-of-day stumps (not lunch/tea)."""
    return bool(re.search(r"\bstumps?\b", status or "", flags=re.I))


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def team_blob(match: dict) -> str:
    parts: list[str] = []
    for t in match.get("teams") or []:
        parts.append(str(t))
    for t in match.get("teamInfo") or []:
        if isinstance(t, dict):
            parts.append(str(t.get("name") or ""))
            parts.append(str(t.get("shortname") or ""))
    parts.append(str(match.get("name") or ""))
    return norm(" | ".join(parts))


def series_blob(match: dict) -> str:
    return norm(f"{match.get('name') or ''} {match.get('series') or ''} {match.get('cricbuzzCategory') or ''}")


def contains_any(haystack: str, needles: list[str]) -> bool:
    return any(norm(n) in haystack for n in needles if n)


def is_nation(blob: str, nation: str) -> bool:
    n = norm(nation)
    if n == "uae":
        return "uae" in blob or "united arab emirates" in blob
    if n in {"usa", "united states"}:
        return bool(re.search(r"\b(usa|united states|united states of america)\b", blob))
    if n == "west indies":
        return "west indies" in blob or re.search(r"\bwi\b", blob) is not None
    if n == "new zealand":
        return "new zealand" in blob or re.search(r"\bnz\b", blob) is not None
    if n == "south africa":
        return "south africa" in blob or re.search(r"\bsa\b", blob) is not None
    if n == "sri lanka":
        return "sri lanka" in blob or re.search(r"\bsl\b", blob) is not None
    return bool(re.search(rf"\b{re.escape(n)}\b", blob))


def has_any_nation(blob: str, nations: list[str]) -> bool:
    return any(is_nation(blob, n) for n in nations)


def is_wpl(blob: str, cfg: dict) -> bool:
    return contains_any(blob, cfg.get("wpl_markers") or [])


def is_ipl(blob: str, cfg: dict) -> bool:
    if contains_any(blob, cfg.get("ipl_markers") or []):
        return True
    if is_wpl(blob, cfg):
        return False
    # Team-name hit only with IPL context, or explicit IPL team + premier league.
    if contains_any(blob, cfg.get("ipl_teams") or []) and (
        "ipl" in blob or "indian premier league" in blob or "premier league" in blob
    ):
        return True
    return False


def is_indian_domestic(blob: str, cfg: dict) -> bool:
    return contains_any(blob, cfg.get("indian_domestic_markers") or [])


def _domestic_team_hit(blob: str, names: list[str]) -> bool:
    for name in names:
        n = norm(name)
        if not n:
            continue
        if re.search(rf"\b{re.escape(n)}\b", blob):
            return True
    return False


def preferred_domestic_tier(blob: str, cfg: dict) -> str | None:
    """Within Indian domestic: Mumbai first, then Maharashtra; else None."""
    if not is_indian_domestic(blob, cfg):
        return None
    if is_ipl(blob, cfg) or is_wpl(blob, cfg):
        return None
    pref = cfg.get("preferred_domestic_teams") or {}
    mumbai = list(pref.get("mumbai") or ["Mumbai"])
    maha = list(pref.get("maharashtra") or ["Maharashtra"])
    # Avoid treating IPL "Mumbai Indians" as the Ranji Mumbai side.
    if _domestic_team_hit(blob, mumbai) and "mumbai indians" not in blob:
        return "mumbai_domestic"
    if _domestic_team_hit(blob, maha):
        return "maharashtra_domestic"
    return None


def is_blocked_local(blob: str, cfg: dict) -> bool:
    if contains_any(blob, cfg.get("blocklist_markers") or []):
        # Don't block if it's clearly IPL/WPL/allowed domestic/international.
        if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
            return False
        return True
    return False


def looks_international(blob: str, match: dict) -> bool:
    if norm(str(match.get("cricbuzzCategory") or "")) == "international":
        return True
    mt = norm(str(match.get("matchType") or ""))
    if mt in {"test", "odi", "t20", "t20i"}:
        # Franchise leagues also use t20 — require national/tour cues or nation names.
        pass
    cues = [
        "tour of",
        "world cup",
        "world cup qualifier",
        "champions trophy",
        "asia cup",
        "tri-series",
        "tri series",
        "bilateral",
        "t20i",
        "odi series",
        "test series",
        "test match",
        "women's odi",
        "womens odi",
        "women's t20",
        "womens t20",
        "international",
    ]
    if contains_any(blob, cues):
        return True
    # Nation vs nation in the title.
    return " tour " in blob or " vs " in blob or " v " in blob


def is_india_others(blob: str, cfg: dict) -> bool:
    if contains_any(blob, cfg.get("india_others_markers") or []):
        return True
    if "india" in blob and any(
        x in blob for x in ("women", "u19", "under-19", "under 19", " rising", "india a", "ind-a", "ind a")
    ):
        return True
    return False


def is_womens_match(blob: str) -> bool:
    return "women" in blob or "womens" in blob or "women's" in blob


def is_intl_womens(blob: str, match: dict, cfg: dict) -> bool:
    """Non-India women's internationals (India Women stays rank 3)."""
    if is_wpl(blob, cfg) or is_ipl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    if not is_womens_match(blob):
        return False
    if is_india_others(blob, cfg):
        return False
    return has_any_nation(blob, allowed_nations(cfg)) and looks_international(blob, match)


def is_india_men_intl(blob: str, match: dict, cfg: dict) -> bool:
    if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    if is_india_others(blob, cfg):
        return False
    if not (re.search(r"\bindia\b", blob) or re.search(r"\bind\b", blob)):
        return False
    if "women" in blob or "u19" in blob or "under-19" in blob or "india a" in blob:
        return False
    return looks_international(blob, match)


def is_mumbai_indians_ipl(blob: str, cfg: dict) -> bool:
    if is_wpl(blob, cfg):
        return False
    if not ("mumbai indians" in blob or re.search(r"\bmi\b", blob)):
        return False
    return is_ipl(blob, cfg) or "mumbai indians" in blob


def is_mumbai_indians_wpl(blob: str, cfg: dict) -> bool:
    if not is_wpl(blob, cfg):
        return False
    return "mumbai indians" in blob or re.search(r"\bmi\b", blob) is not None


def allowed_nations(cfg: dict) -> list[str]:
    return (
        ["India"]
        + list(cfg.get("intl_major_nations") or [])
        + list(cfg.get("intl_other_nations") or [])
    )


def is_allowed_match(match: dict, cfg: dict) -> bool:
    blob = team_blob(match) + " " + series_blob(match)
    if is_blocked_local(blob, cfg):
        return False
    if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return True
    # International involving an allowed nation.
    if has_any_nation(blob, allowed_nations(cfg)) and looks_international(blob, match):
        return True
    return False


def classify_rank(match: dict, cfg: dict) -> tuple[int, str]:
    """LIVE preference rank. Rank 999 = excluded (local / out of scope)."""
    blob = team_blob(match) + " " + series_blob(match)
    if not is_allowed_match(match, cfg):
        return 999, "excluded"

    # 1 India men international
    if is_india_men_intl(blob, match, cfg):
        return 1, "india_men_intl"
    # 2 Mumbai Indians (IPL)
    if is_mumbai_indians_ipl(blob, cfg):
        return 2, "mumbai_indians"
    # 3 India U19 / A / Women / Rising (international, not WPL franchise)
    if is_india_others(blob, cfg) and not is_wpl(blob, cfg) and not is_ipl(blob, cfg):
        return 3, "india_intl_others"
    # 4 Other IPL
    if is_ipl(blob, cfg):
        return 4, "ipl"
    # 5 Mumbai Indians WPL
    if is_mumbai_indians_wpl(blob, cfg):
        return 5, "mi_wpl"
    # 6 Major internationals (men)
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_major_nations") or [])
        and looks_international(blob, match)
    ):
        return 6, "intl_major"
    # 7 Other WPL
    if is_wpl(blob, cfg):
        return 7, "wpl"
    # 8 Other internationals (men)
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_other_nations") or [])
        and looks_international(blob, match)
    ):
        return 8, "intl_other"
    # 9–11 Indian domestic: Mumbai → Maharashtra → others
    if is_indian_domestic(blob, cfg):
        tier = preferred_domestic_tier(blob, cfg)
        if tier == "mumbai_domestic":
            return 9, "mumbai_domestic"
        if tier == "maharashtra_domestic":
            return 10, "maharashtra_domestic"
        return 11, "indian_domestic"
    # 12 International women's (non-India; India Women is rank 3)
    if is_intl_womens(blob, match, cfg):
        return 12, "intl_womens"

    return 999, "excluded"


def classify_rank_completed_front(match: dict, cfg: dict) -> tuple[int, str]:
    """Front tile when no LIVE: International (men+women) → IPL; never domestic/WPL."""
    blob = team_blob(match) + " " + series_blob(match)
    if not is_allowed_match(match, cfg):
        return 999, "excluded"
    # Never show domestic (or WPL) on completed front.
    if is_indian_domestic(blob, cfg) or is_wpl(blob, cfg):
        return 999, "excluded"

    # --- Internationals first ---
    if is_india_men_intl(blob, match, cfg):
        return 1, "india_men_intl"
    if is_india_others(blob, cfg) and not is_ipl(blob, cfg):
        return 2, "india_intl_others"
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_major_nations") or [])
        and looks_international(blob, match)
    ):
        return 3, "intl_major"
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_other_nations") or [])
        and looks_international(blob, match)
    ):
        return 4, "intl_other"
    if is_intl_womens(blob, match, cfg):
        return 5, "intl_womens"

    # --- Then IPL ---
    if is_mumbai_indians_ipl(blob, cfg):
        return 6, "mumbai_indians"
    if is_ipl(blob, cfg):
        return 7, "ipl"

    return 999, "excluded"


def has_innings_score(match: dict) -> bool:
    """True if provider already posted innings runs (even when matchStarted lags)."""
    scores = match.get("score") or []
    if not isinstance(scores, list):
        return False
    for s in scores:
        if not isinstance(s, dict):
            continue
        if s.get("r") is not None or s.get("w") is not None:
            return True
    return False


def match_phase(match: dict) -> str:
    started = bool(match.get("matchStarted"))
    ended = bool(match.get("matchEnded"))
    # CricketData sometimes posts scores while matchStarted is still false.
    if not ended and (started or has_innings_score(match)):
        return "LIVE"
    if not started and not ended:
        return "UPCOMING"
    if ended:
        return "COMPLETED"
    return "UNKNOWN"


def abbreviate(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return "-"
    # Prefer provider shortname-like tokens; otherwise initials of words.
    words = [w for w in re.split(r"[\s/]+", name) if w]
    if len(words) == 1:
        return words[0][:4].upper()
    ignore = {"of", "the", "and", "a", "an"}
    initials = "".join(w[0] for w in words if w.lower() not in ignore)
    return (initials or name[:4]).upper()[:5]


def short_name_for(match: dict, team_name: str) -> str:
    for info in match.get("teamInfo") or []:
        if not isinstance(info, dict):
            continue
        if norm(str(info.get("name") or "")) == norm(team_name):
            sn = info.get("shortname")
            if sn:
                return str(sn)
            break
    return abbreviate(team_name)


def full_name(match: dict, index: int) -> str:
    # Prefer teams[] order — teamInfo order is not always aligned.
    teams = match.get("teams") or []
    if index < len(teams) and teams[index]:
        return str(teams[index])
    info = match.get("teamInfo") or []
    if index < len(info) and isinstance(info[index], dict) and info[index].get("name"):
        return str(info[index]["name"])
    return f"Team {index + 1}"


def display_team_name(name: str) -> str:
    """Shorten 'Women' / 'Women's' to 'W' for tile space (API names stay full)."""
    s = (name or "").strip()
    if not s:
        return s
    s = re.sub(r"\bWomen'?s?\b", "W", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def shorten_women_in_text(text: str) -> str:
    """Same Women→W shortening for status / summary lines on the tile."""
    return display_team_name(text) if text else text




def format_innings(score_obj: dict | None) -> tuple[str, str]:
    """Legacy single-innings formatter (kept for debug fields)."""
    if not score_obj:
        return "", ""
    r = score_obj.get("r")
    w = score_obj.get("w")
    o = score_obj.get("o")
    if r is None:
        return "", ""
    if w is not None:
        score = f"{r}/{w}"
    else:
        score = str(r)
    overs = str(o) if o is not None else ""
    return score, overs


def inning_match_quality(team_name: str, inning: str) -> int:
    """How well an inning label belongs to team_name (higher = better).

    CricketData sometimes labels the batting side as 'South Africa,England Inning 1'
    which substring-matches both teams. Prefer a solo '{team} Inning' row; for
    comma lists, assign to the last team before 'Inning'.
    """
    t = norm(team_name)
    inn = norm(inning or "")
    if not t or t not in inn:
        return 0
    # Text before the word "inning" (team list / name).
    before = re.split(r"\binning\b", inn, maxsplit=1)[0].strip(" ,-")
    if not before:
        return 1
    if "," in before:
        parts = [p.strip() for p in before.split(",") if p.strip()]
        if not parts:
            return 1
        if parts[-1] == t:
            return 3  # batting side in 'A,B Inning' quirk
        if t in parts:
            return 1  # mentioned but not batting side
        return 1
    if before == t or before.startswith(t + " "):
        return 4  # clear single-team innings
    return 2  # substring fallback


def latest_score_for_team(match: dict, team_name: str) -> dict | None:
    scores = match.get("score") or []
    if not scores:
        return None
    best: dict | None = None
    best_q = 0
    for s in scores:
        if not isinstance(s, dict):
            continue
        q = inning_match_quality(team_name, str(s.get("inning") or ""))
        # Prefer higher quality; among equals, later innings win.
        if q > best_q or (q == best_q and q > 0):
            best_q = q
            best = s
    return best if best_q > 0 else None


def team_for_inning(match: dict, score_obj: dict, teams: list[str]) -> str | None:
    """Best-matching team for a score row among known sides."""
    inn = str(score_obj.get("inning") or "")
    best_t: str | None = None
    best_q = 0
    for t in teams:
        q = inning_match_quality(t, inn)
        if q > best_q:
            best_q = q
            best_t = t
    return best_t if best_q > 0 else None


def teams_in_batting_order(match: dict) -> tuple[str, str]:
    """Fixture teams reordered by first appearance in the score/innings list."""
    t0 = full_name(match, 0)
    t1 = full_name(match, 1)
    teams = [t0, t1]
    ordered: list[str] = []
    seen: set[str] = set()
    for s in match.get("score") or []:
        if not isinstance(s, dict):
            continue
        owner = team_for_inning(match, s, teams)
        if owner and owner not in seen:
            ordered.append(owner)
            seen.add(owner)
    for t in teams:
        if t not in seen:
            ordered.append(t)
    if len(ordered) >= 2:
        return ordered[0], ordered[1]
    if len(ordered) == 1:
        other = t1 if ordered[0] == t0 else t0
        return ordered[0], other
    return t0, t1


def innings_for_team(match: dict, team_name: str) -> list[dict]:
    """Score rows for team_name in batting order (API score list order)."""
    t0 = full_name(match, 0)
    t1 = full_name(match, 1)
    teams = [t0, t1]
    rows: list[dict] = []
    for s in match.get("score") or []:
        if not isinstance(s, dict):
            continue
        if team_for_inning(match, s, teams) == team_name:
            rows.append(s)
    return rows


def is_declared_innings(score_obj: dict, match: dict | None = None) -> bool:
    del match  # reserved; declare is detected on the score row itself
    inn = norm(str(score_obj.get("inning") or ""))
    if re.search(r"\bdecl(?:ared)?\b", inn):
        return True
    for key in ("declared", "isDeclared", "decl"):
        if score_obj.get(key) in (True, "true", "yes", 1, "1"):
            return True
    return False


def _innings_index(match: dict, score_obj: dict) -> int:
    scores = match.get("score") or []
    for i, s in enumerate(scores):
        if s is score_obj:
            return i
        if isinstance(s, dict) and isinstance(score_obj, dict):
            if (
                s.get("inning") == score_obj.get("inning")
                and s.get("r") == score_obj.get("r")
                and s.get("w") == score_obj.get("w")
                and s.get("o") == score_obj.get("o")
            ):
                return i
    return -1


def is_closed_innings(
    match: dict, team_name: str, score_obj: dict, team_rows: list[dict]
) -> bool:
    """True when this innings is finished (all out, declared, or superseded)."""
    if is_declared_innings(score_obj, match):
        return True
    try:
        if score_obj.get("w") is not None and int(score_obj.get("w")) >= 10:
            return True
    except (TypeError, ValueError):
        pass
    # A later score row exists (any team) → this innings is done.
    idx = _innings_index(match, score_obj)
    scores = match.get("score") or []
    if idx >= 0 and idx < len(scores) - 1:
        return True
    # Later innings for the same team.
    if score_obj in team_rows:
        pos = team_rows.index(score_obj)
        if pos < len(team_rows) - 1:
            return True
    if bool(match.get("matchEnded")) and team_rows and team_rows[-1] is score_obj:
        # Final innings of a completed match is closed.
        return True
    return False


def is_limited_overs(match: dict) -> bool:
    """True for ODI / T20 / T20I (and similar), where completed innings keep overs."""
    fmt = infer_match_format(match).upper().replace(" ", "")
    if fmt in {"ODI", "T20", "T20I", "IT20", "LISTA"}:
        return True
    mt = str(match.get("matchType") or "").strip().lower().replace(" ", "")
    return mt in {"odi", "t20", "t20i", "it20", "lista"}


def format_one_innings(
    match: dict,
    team_name: str,
    score_obj: dict,
    team_rows: list[dict],
    *,
    flip: bool,
) -> str:
    """Format a single innings: '247', '247/8 dec', '80/2 (22)', flip dec→D."""
    r = score_obj.get("r")
    if r is None:
        return ""
    w = score_obj.get("w")
    o = score_obj.get("o")
    declared = is_declared_innings(score_obj, match)
    closed = is_closed_innings(match, team_name, score_obj, team_rows)

    if declared:
        ww = w if w is not None else "?"
        return f"{r}/{ww} D" if flip else f"{r}/{ww} dec"
    if closed:
        try:
            all_out = w is not None and int(w) >= 10
        except (TypeError, ValueError):
            all_out = False
        if all_out:
            base = str(r)
        elif w is not None:
            base = f"{r}/{w}"
        else:
            base = str(r)
        # Front: overs for all-out always; for limited overs, both completed innings.
        if (
            not flip
            and o is not None
            and o != ""
            and (all_out or is_limited_overs(match))
        ):
            return f"{base} ({o})"
        return base
    # Open innings (currently batting).
    if w is not None:
        base = f"{r}/{w}"
    else:
        base = str(r)
    if not flip and o is not None and o != "":
        return f"{base} ({o})"
    return base


def format_team_score_stack(
    match: dict, team_name: str, *, flip: bool = False, latest_only: bool = False
) -> str:
    """Multi-innings stack e.g. '247 & 80/2 (22)' or '' if yet to bat."""
    all_rows = innings_for_team(match, team_name)
    if not all_rows:
        return ""
    use_rows = all_rows[-1:] if latest_only else all_rows
    parts = [
        format_one_innings(match, team_name, s, all_rows, flip=flip) for s in use_rows
    ]
    parts = [p for p in parts if p]
    return " & ".join(parts)


def front_team_score_line(
    match: dict, team_name: str, name_width: int | None = None
) -> str:
    """Pad short name to name_width, then one space, then score (or blank if yet to bat)."""
    short = short_name_for(match, team_name)
    width = name_width if name_width is not None else len(short)
    label = short.ljust(width)
    stack = format_team_score_stack(match, team_name, flip=False)
    if stack:
        return f"{label} {stack}"
    return f"{label} "


def front_score_lines(match: dict, t1: str, t2: str) -> tuple[str, str]:
    """Both front score lines with short names padded so scores line up."""
    w = max(len(short_name_for(match, t1)), len(short_name_for(match, t2)))
    return (
        front_team_score_line(match, t1, name_width=w),
        front_team_score_line(match, t2, name_width=w),
    )


def match_title(match: dict, t1: str, t2: str, cfg: dict) -> str:
    """IPL/WPL titles use short names; others use display names (Women→W)."""
    blob = team_blob(match) + " " + series_blob(match)
    if is_ipl(blob, cfg) or is_wpl(blob, cfg):
        return f"{short_name_for(match, t1)} vs {short_name_for(match, t2)}"
    return f"{display_team_name(t1)} vs {display_team_name(t2)}"


def shorten_status_line(status: str, match: dict, t1: str, t2: str) -> str:
    """If status > 30 chars, replace full team names with shortnames."""
    s = shorten_women_in_text(status or "")
    if len(s) <= STATUS_SHORT_MAX:
        return s
    replacements: list[tuple[str, str]] = []
    for full in (t1, t2):
        if not full:
            continue
        short = short_name_for(match, full)
        replacements.append((full, short))
        disp = display_team_name(full)
        if disp != full:
            replacements.append((disp, short))
    replacements.sort(key=lambda x: len(x[0]), reverse=True)
    out = s
    for full, short in replacements:
        out = re.sub(re.escape(full), short, out, flags=re.I)
    return out


def infer_match_format(match: dict) -> str:
    """Prefer API matchType; infer TEST from title when provider leaves it null."""
    mt = str(match.get("matchType") or "").strip()
    if mt:
        return mt.upper()
    blob = norm(f"{match.get('name') or ''} {match.get('status') or ''}")
    if re.search(r"\b\d+(st|nd|rd|th)\s+test\b", blob) or re.search(r"\btest\b", blob):
        return "TEST"
    return "-"


def is_live_break_status(status: str) -> bool:
    """True when status text indicates play is paused (stumps/lunch/tea/rain/…)."""
    return bool(re.search(rf"\b(?:{_TEST_BREAK_RE})\b", status or "", flags=re.I))


def live_pause_rank(match: dict) -> int:
    """Lower = better for front within the same preference tier.

    0 = ball in play
    1 = session pause (lunch / tea / drinks / rain / innings break / …)
    2 = stumps (end of day) — worst LIVE pause so peer in-play or lunch wins
    """
    status = str(match.get("status") or "")
    if is_stumps_status(status):
        return 2
    if is_live_break_status(status):
        return 1
    return 0


def parse_test_session_number(status: str) -> str | None:
    """Return 'Session N' from 'Session 3' or '3rd Session' style status text."""
    s = status or ""
    m = re.search(r"\bSession\s*(\d+)\b", s, re.I)
    if m:
        return f"Session {m.group(1)}"
    m = re.search(r"\b(\d+)(?:st|nd|rd|th)\s+Session\b", s, re.I)
    if m:
        return f"Session {m.group(1)}"
    return None


def test_header_bracket(status: str) -> str:
    """Build '(Day 2 - Session 3)' / '(Day 1 - Stumps)' from API status text."""
    s = status or ""
    day_m = re.search(r"\bDay\s*(\d+)\b", s, re.I)
    day = f"Day {day_m.group(1)}" if day_m else None
    session = parse_test_session_number(s)

    break_label = None
    for pat, label in (
        (r"\bstumps?\b", "Stumps"),
        (r"\blunch\b", "Lunch"),
        (r"\btea\b", "Tea"),
        (r"\bdinner\b", "Dinner"),
        (r"\bdrinks\b", "Drinks"),
        (r"\bbad\s*lights?\b", "Bad light"),
        (r"\brain\b", "Rain"),
    ):
        if re.search(pat, s, re.I):
            break_label = label
            break

    if day and session and break_label:
        return f"({day} - {session} - {break_label})"
    if day and break_label:
        return f"({day} - {break_label})"
    if day and session:
        return f"({day} - {session})"
    if day:
        return f"({day})"
    if session and break_label:
        return f"({session} - {break_label})"
    if session:
        return f"({session})"
    if break_label:
        return f"({break_label})"
    return ""


def strip_test_phase_prefix(status: str) -> str:
    """Drop Day/Session/break already shown in the TEST header from the last line."""
    original = (status or "").strip()
    s = original
    if not s:
        return s
    token = re.compile(
        rf"^(?:Day\s*\d+|"
        rf"Session\s*\d+|"
        rf"\d+(?:st|nd|rd|th)\s+Session|"
        rf"{_TEST_BREAK_RE})\b\s*[-–—:,]?\s*",
        re.I,
    )
    stripped_any = False
    while True:
        m = token.match(s)
        if not m:
            break
        s = s[m.end() :].lstrip()
        stripped_any = True
    s = re.sub(r"^[-–—:,]\s*", "", s).strip()
    if stripped_any and s:
        return s
    return original


def flatten(
    match: dict,
    preference_id: str,
    api_info: dict,
    others: list[str] | None = None,
    cfg: dict | None = None,
) -> dict:
    cfg = cfg or {}
    phase = match_phase(match)
    t1, t2 = teams_in_batting_order(match)
    s1_obj = latest_score_for_team(match, t1)
    s2_obj = latest_score_for_team(match, t2)
    score1, overs1 = format_innings(s1_obj)
    score2, overs2 = format_innings(s2_obj)
    others = list(others or [])
    while len(others) < 2:
        others.append("-")
    others = others[:2]

    title = match_title(match, t1, t2, cfg)
    name = str(match.get("name") or title)
    team1 = short_name_for(match, t1)
    team2 = short_name_for(match, t2)
    line1, line2 = front_score_lines(match, t1, t2)
    fmt = infer_match_format(match)
    summary = str(match.get("status") or "")
    front_summary = summary

    # Avoid Metrov-reserved names as data ids (e.g. flip conflicts with tile flip=).
    cstatus = f"{phase} {fmt}"
    if fmt == "TEST":
        bracket = test_header_bracket(summary)
        if bracket:
            cstatus = f"{cstatus} {bracket}"
            # Header already has Day/Session/Stumps — last line is lead/trail only.
            front_summary = strip_test_phase_prefix(summary)
    front_summary = shorten_status_line(front_summary, match, t1, t2)
    # Bold block on front: match + both score lines + result (≤3 data sources).
    cscores = "\n".join(
        [
            title,
            line1,
            line2,
            front_summary,
        ]
    )
    # One string so both other-match lines share one marquee (stays aligned).
    cothers = "\n".join([others[0] or "-", others[1] or "-"])
    front = "\n".join([cstatus, cscores])
    back = cothers

    return {
        "cstatus": cstatus,
        "cscores": cscores,
        "cothers": cothers,
        # Aliases kept for debugging / old tiles
        "head": cstatus,
        "scores": cscores,
        "flip": cothers,
        "front": front,
        "back": back,
        "status": phase,
        "match": title,
        "detail": name,
        "format": fmt,
        "team1": team1,
        "team1_name": display_team_name(t1),
        "score1": score1,
        "overs1": overs1,
        "team2": team2,
        "team2_name": display_team_name(t2),
        "score2": score2,
        "overs2": overs2,
        "summary": summary,
        "other1": others[0] or "-",
        "other2": others[1] or "-",
        "venue": str(match.get("venue") or ""),
        "preference": preference_id,
        "match_id": str(match.get("id") or ""),
        "updated": utc_now(),
        "matchEnded": bool(match.get("matchEnded")),
        "mode": api_info.get("_mode") or "unknown",
        "source": "cricbuzz",
        "hitsToday": api_info.get("hitsToday"),
        "hitsLimit": api_info.get("hitsLimit"),
        "totalRows": api_info.get("totalRows"),
    }


def empty_payload(reason: str, api_info: dict | None = None) -> dict:
    api_info = api_info or {}
    cstatus = "NONE"
    cscores = "\n".join(["No match", "-/-", "-/-", reason])
    cothers = "\n".join(["-", "-"])
    front = "\n".join([cstatus, cscores])
    return {
        "cstatus": cstatus,
        "cscores": cscores,
        "cothers": cothers,
        "head": cstatus,
        "scores": cscores,
        "flip": cothers,
        "front": front,
        "back": cothers,
        "status": "NONE",
        "match": "No match",
        "detail": reason,
        "format": "-",
        "team1": "-",
        "team1_name": "-",
        "score1": "-/-",
        "overs1": "-",
        "team2": "-",
        "team2_name": "-",
        "score2": "-/-",
        "overs2": "-",
        "summary": reason,
        "other1": "-",
        "other2": "-",
        "venue": "",
        "preference": "none",
        "match_id": "",
        "updated": utc_now(),
        "matchEnded": False,
        "mode": api_info.get("_mode") or "empty",
        "source": "cricbuzz",
        "hitsToday": api_info.get("hitsToday"),
        "hitsLimit": api_info.get("hitsLimit"),
        "totalRows": api_info.get("totalRows"),
    }


def rank_displayable(matches: list[dict], cfg: dict) -> list[tuple[dict, str]]:
    """LIVE: preference first; within a tier, in-play → session break → stumps; then start.

    If no LIVE, COMPLETED front = intl → IPL (no domestic). Upcoming/excluded skipped.
    """
    live: list[tuple[int, int, str, dict, str]] = []
    completed: list[tuple[int, str, dict, str]] = []
    for match in matches:
        phase = match_phase(match)
        dt = str(match.get("dateTimeGMT") or match.get("date") or "")
        if phase == "LIVE":
            pref_rank, pref_id = classify_rank(match, cfg)
            if pref_rank >= 999:
                continue
            live.append((pref_rank, live_pause_rank(match), dt, match, pref_id))
        elif phase == "COMPLETED":
            pref_rank, pref_id = classify_rank_completed_front(match, cfg)
            if pref_rank >= 999:
                continue
            completed.append((pref_rank, dt, match, pref_id))

    if live:
        # preference, then pause 0→1→2 (in play → session break → stumps), then earlier start.
        live.sort(key=lambda x: (x[0], x[1], x[2]))
        return [(m, pid) for _, _, _, m, pid in live]

    # Preference ascending; within the same tier, newest completed first.
    completed.sort(key=lambda x: x[1], reverse=True)
    completed.sort(key=lambda x: x[0])
    return [(m, pid) for _, _, m, pid in completed]


def pick_match(matches: list[dict], cfg: dict) -> tuple[dict | None, str]:
    ranked = rank_displayable(matches, cfg)
    if not ranked:
        return None, "none"
    return ranked[0]


# Flip short-line budget (fits wide tile without scroll). Sample:
# "IND VS SL . India won by 300 runs" → 33 chars.
# If the full flip line is longer than this, force full team names → shortnames.


def _flip_team_piece(match: dict, team_name: str, *, latest_only: bool) -> str:
    short = short_name_for(match, team_name)
    stack = format_team_score_stack(
        match, team_name, flip=True, latest_only=latest_only
    )
    if stack:
        return f"{short} {stack}"
    return short


def shorten_flip_line_teams(line: str, match: dict, t1: str, t2: str) -> str:
    """If full flip line > 31 chars, replace full team names with shortnames."""
    s = line or ""
    if len(s) <= FLIP_LINE_TEAM_SHORTEN_OVER:
        return s
    replacements: list[tuple[str, str]] = []
    for full in (t1, t2):
        if not full:
            continue
        short = short_name_for(match, full)
        if not short or norm(short) == norm(full):
            continue
        replacements.append((full, short))
        disp = display_team_name(full)
        if disp != full and norm(disp) != norm(short):
            replacements.append((disp, short))
    replacements.sort(key=lambda x: len(x[0]), reverse=True)
    out = s
    for full, short in replacements:
        out = re.sub(re.escape(full), short, out, flags=re.I)
    return out


def compact_score_line(match: dict, cfg: dict | None = None) -> str:
    """One-line score for secondary matches on the flip face."""
    del cfg  # title short-names are already used via short_name_for
    phase = match_phase(match)
    t1, t2 = teams_in_batting_order(match)
    if phase == "LIVE":
        # Dot only while ball-in-play; lunch/tea/stumps keep score style without (•).
        on_pause = live_pause_rank(match) > 0
        prefix = "" if on_pause else f"{FLIP_LIVE_PREFIX} "
        full = (
            f"{prefix}{_flip_team_piece(match, t1, latest_only=False)}"
            f" · {_flip_team_piece(match, t2, latest_only=False)}"
        )
        if len(full) > FLIP_SHORT_MAX:
            full = (
                f"{prefix}{_flip_team_piece(match, t1, latest_only=True)}"
                f" · {_flip_team_piece(match, t2, latest_only=True)}"
            )
        return shorten_flip_line_teams(full, match, t1, t2)
    s1 = short_name_for(match, t1)
    s2 = short_name_for(match, t2)
    status = str(match.get("status") or "Done")
    status = shorten_status_line(status, match, t1, t2)
    line = f"{s1} vs {s2} · {status}"
    return shorten_flip_line_teams(line, match, t1, t2)


def _fit_other1_single(line: str) -> str:
    """other1 has lines=3 scroll=false — a lone long line must be clipped."""
    if "\n" in line or len(line) <= FLIP_SHORT_MAX:
        return line
    if FLIP_SHORT_MAX <= 1:
        return line[:FLIP_SHORT_MAX]
    return line[: FLIP_SHORT_MAX - 1] + "…"


def pack_flip_others(entries: list[tuple[str, str]]) -> tuple[str, str]:
    """Pack up to 4 flip lines into other1/other2 (still 2 MetroV fetches).

    entries: (line, dateTimeGMT) in LIVE-preference then COMPLETED-recency order.
    Window = top 4.

    - If ≤1 short in the window: fallback — only 2 total, one per fetch.
    - Else: other1 = up to 3 shorts (newline); other2 = most recent long in
      the window, else the 4th short, else "-".
    """
    entries = [(ln, dt) for ln, dt in entries if ln and ln != "-"]
    if not entries:
        return "-", "-"

    window = entries[:4]
    shorts = [(ln, dt) for ln, dt in window if len(ln) <= FLIP_SHORT_MAX]
    longs = [(ln, dt) for ln, dt in window if len(ln) > FLIP_SHORT_MAX]

    if len(shorts) <= 1:
        a = window[0][0]
        b = window[1][0] if len(window) > 1 else "-"
        return _fit_other1_single(a), b

    other1 = "\n".join(ln for ln, _ in shorts[:3])
    if longs:
        # Prefer scrolling a long line; if several, keep the most recent.
        other2 = max(longs, key=lambda x: x[1] or "")[0]
    elif len(shorts) > 3:
        other2 = shorts[3][0]
    else:
        other2 = "-"
    return other1, other2


def is_international_test(match: dict, cfg: dict) -> bool:
    """True for international Tests only (excludes Ranji / domestic / franchise)."""
    if infer_match_format(match) != "TEST":
        return False
    blob = team_blob(match) + " " + series_blob(match)
    if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    if not looks_international(blob, match):
        return False
    return has_any_nation(blob, allowed_nations(cfg))


def flip_completed_recency_key(match: dict, cfg: dict) -> str:
    """Completed-flip sort key: intl Tests use start+3d; others use raw start time."""
    raw = str(match.get("dateTimeGMT") or match.get("date") or "")
    if not is_international_test(match, cfg):
        return raw
    start = match_start_dt(match)
    if start is None:
        return raw
    adjusted = _as_utc(start) + timedelta(days=INTL_TEST_FLIP_RECENCY_DAYS)
    # Same shape as API dateTimeGMT so string sort stays comparable.
    return adjusted.strftime("%Y-%m-%dT%H:%M:%S")


def pick_other_matches(matches: list[dict], primary_id: str, cfg: dict) -> list[str]:
    """Other LIVE by preference; other COMPLETED by recency first, then preference.

    International Tests use start+3d as completed recency so multi-day finishes
    are not buried under same-day limited-overs results.

    Returns [other1, other2] for the two flip <data> fetches. other1 may hold
    up to three short lines joined by newline; other2 is a single line.
    """
    live: list[tuple[int, int, str, dict]] = []
    completed: list[tuple[int, str, dict]] = []
    for match in matches:
        mid = str(match.get("id") or "")
        if mid and mid == primary_id:
            continue
        phase = match_phase(match)
        pref_rank, _ = classify_rank(match, cfg)
        if pref_rank >= 999:
            continue
        dt = str(match.get("dateTimeGMT") or match.get("date") or "")
        if phase == "LIVE":
            live.append((pref_rank, live_pause_rank(match), dt, match))
        elif phase == "COMPLETED":
            completed.append((pref_rank, flip_completed_recency_key(match, cfg), match))

    # LIVE others: preference, then in-play before break, then earlier start.
    live.sort(key=lambda x: (x[0], x[1], x[2]))
    # COMPLETED others: newest first (intl Test key = start+3d), then preference.
    completed.sort(key=lambda x: (x[1], -x[0]), reverse=True)

    candidates: list[tuple[str, str]] = []
    for row in live + completed:
        match = row[-1]
        dt = row[-2]
        candidates.append((compact_score_line(match, cfg), dt))
        if len(candidates) >= 4:
            break

    other1, other2 = pack_flip_others(candidates)
    return [other1, other2]


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")



def main() -> int:
    load_dotenv()
    cfg = load_config()
    previous = load_previous_live()
    state = load_state()
    mode = "discovery"
    info: dict = {}

    try:
        matches, info = fetch_all_matches()
        chosen, pref_id = pick_match(matches, cfg)
        if chosen:
            state["pinned_match_id"] = str(chosen.get("id") or "")
        state["last_refresh_at"] = utc_now()
        state["match_count"] = len(matches)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, RuntimeError, OSError) as exc:
        print(f"Fetch failed: {exc}", file=sys.stderr)
        if OUT_PATH.exists():
            print(f"Leaving existing {OUT_PATH} unchanged", file=sys.stderr)
        else:
            write_json(OUT_PATH, empty_payload(f"Fetch failed: {exc}"))
        return 1

    if not chosen:
        payload = empty_payload("No preferred LIVE/COMPLETED match", {**info, "_mode": mode})
        write_json(OUT_PATH, payload)
        save_state(state)
        print(f"Wrote {OUT_PATH} | no match | scanned={len(matches)}")
        return 0

    match_id = str(chosen.get("id") or "")
    others = pick_other_matches(matches, match_id, cfg)
    payload = flatten(chosen, pref_id, {**info, "_mode": mode}, others=others, cfg=cfg)
    write_json(OUT_PATH, payload)
    save_state(state)
    print(
        f"Wrote {OUT_PATH} | status={payload.get('status')} | "
        f"match={payload.get('match')} | preference={payload.get('preference')} | "
        f"scanned={len(matches)} | other1={payload.get('other1')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
