"""
survivor_main.py — 504 Fantasy Survivor
========================================
A FastAPI application that runs alongside (or independently of) the
existing 504 Fantasy playoff game.

Game rules
----------
• Every NFL regular-season week (1-18) each team submits a lineup of
  exactly 6 players: 1 QB, 1 RB, 1 WR, 1 TE, 1 DST, 1 K.
• Any player in the league pool can be selected, but once a team uses
  a player that player is LOCKED OUT for that team for the rest of the
  season (weeks cannot be re-used).
• Multiple teams may select the same player in the same week — no
  exclusivity.
• Fantasy points are calculated with the same scoring engine used in
  the main game (scoring.py → calculate_fantasy_points).
• There is no traditional draft.

Routes
------
  GET  /survivor/                           → public home / dashboard
  GET  /survivor/login                      → login page
  POST /survivor/login
  GET  /survivor/register
  POST /survivor/register
  GET  /survivor/logout
  GET  /survivor/dashboard
  POST /survivor/league/create
  POST /survivor/league/join
  GET  /survivor/{league_id}                → league home / standings
  POST /survivor/{league_id}/create-team
  GET  /survivor/{league_id}/lineup         → submit / edit this week's lineup
  POST /survivor/{league_id}/lineup/submit
  GET  /survivor/{league_id}/scores         → weekly & season scores
  GET  /survivor/{league_id}/manage         → commissioner panel
  POST /survivor/{league_id}/manage/settings
  POST /survivor/{league_id}/manage/advance-week
  POST /survivor/{league_id}/manage/player/add
  POST /survivor/{league_id}/manage/player/edit
  POST /survivor/{league_id}/manage/player/delete
  POST /survivor/{league_id}/manage/scores/entry
  POST /survivor/{league_id}/manage/sync/roster
  POST /survivor/{league_id}/manage/sync/week
  GET  /survivor/{league_id}/audit
  GET  /api/survivor/{league_id}/used-players   → JSON: players used by team
  GET  /api/survivor/{league_id}/week-scores    → JSON: scores for a week
"""

from dotenv import load_dotenv

load_dotenv()

import json
import os
from datetime import datetime, timedelta, timezone

from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jose import JWTError, jwt
from passlib.context import CryptContext

# Reuse scoring engine and NFL sync from the main game
from scoring import calculate_fantasy_points, resolve_scoring_settings
from survivor_db import (
    get_league_slots,
    NFL_REGULAR_SEASON_WEEKS,
    get_total_weeks,
    REQUIRED_POSITIONS,
    adapt_sql,
    execute_returning,
    get_db,
    init_db,
)

try:
    from nfl_sync import current_nfl_week
    from nfl_sync import seed_players as _seed_players
    from nfl_sync import sync_week as _sync_week
    from nfl_sync import sync_survivor_week
    from nfl_sync import NFLSyncScheduler
    from nfl_sync import TEAM_MAP as _SHARED_TEAM_MAP
    from nfl_sync import fetch_espn_team_rosters
    from nfl_sync import fetch_sleeper_player_directory
    from nfl_sync import _normalize_full_name
except ImportError:

    def _seed_players(*a, **kw):
        return {"added": 0, "skipped": 0}

    def _sync_week(*a, **kw):
        return {"updated": 0}

    def sync_survivor_week(*a, **kw):
        return {"added": 0, "skipped": 0, "errors": 0}

    def current_nfl_week():
        return 1

    def fetch_espn_team_rosters():
        return {}

    def fetch_sleeper_player_directory():
        return {}

    def _normalize_full_name(name):
        return name.strip().lower()

    _SHARED_TEAM_MAP = {"LA": "LAR", "LAS": "LV", "JAC": "JAX"}

    NFLSyncScheduler = None


# ──────────────────────────────────────────────────────────────────────────────
# Shared auth — reuse main app JWT config and users table
# Survivor shares the main app "session" cookie and "users" table.
# One account works for both games — no separate survivor registration.
# ──────────────────────────────────────────────────────────────────────────────

JWT_SECRET = os.environ.get(
    "JWT_SECRET", "CHANGE_ME_in_production_use_a_long_random_string"
)
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.environ.get("JWT_EXPIRE_HOURS", "72"))

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def decode_access_token(token: str) -> str | None:
    try:
        data = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return data.get("sub")
    except JWTError:
        return None


def hash_password(pw: str) -> str:
    # bcrypt limit is 72 bytes — truncate to be safe
    return pwd_context.hash(pw[:72])


def verify_password(pw: str, hashed: str) -> bool:
    return pwd_context.verify(pw[:72], hashed)


# ──────────────────────────────────────────────────────────────────────────────
# DB bootstrap
# ──────────────────────────────────────────────────────────────────────────────

try:
    init_db()
    print("[survivor] survivor_db initialized OK")
except Exception as _e:
    import traceback as _tb

    print(f"[survivor] ERROR: init_db() failed: {_e}")
    _tb.print_exc()

# ──────────────────────────────────────────────────────────────────────────────
# App
# ──────────────────────────────────────────────────────────────────────────────

app = FastAPI()
from fastapi.staticfiles import StaticFiles
app.mount("/static", StaticFiles(directory="static"), name="static")
limiter = Limiter(key_func=get_remote_address, default_limits=[])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, lambda req, exc: __import__('fastapi').responses.JSONResponse(
    status_code=429, content={"detail": "Too many requests. Please wait and try again."}
))

# ── Background schedule auto-sync (once per day) ──────────────────────────
import threading as _threading

def _auto_advance_week(league_id: int, current_week: int) -> bool:
    """Advance league to next week if all games for current week have finished."""
    from datetime import datetime, timezone as _tz
    now_utc = datetime.now(_tz.utc)
    conn = get_db()
    # Get all games scheduled for this week
    games = conn.execute(
        "SELECT kickoff_utc FROM survivor_game_schedule WHERE league_id=? AND week=?",
        (league_id, current_week)
    ).fetchall()
    conn.close()
    if not games:
        return False
    # Check if all games have kicked off plus 4 hours (game should be done)
    from datetime import timedelta
    all_done = all(
        now_utc >= datetime.fromisoformat(g["kickoff_utc"]).replace(tzinfo=_tz.utc) + timedelta(hours=4)
        for g in games
    )
    if all_done and current_week < get_total_weeks(league_id):
        # Post the ending week's high score before advancing, and the new
        # week announcement after — both as system chat messages.
        try:
            teams = get_league_teams(league_id)
            best_team = None
            best_score = None
            for team in teams:
                pts = get_team_week_score(team["id"], current_week)["total"]
                if best_score is None or pts > best_score:
                    best_score = pts
                    best_team = team
            if best_team and best_score is not None:
                post_chat_message(
                    league_id, "504 Fantasy", 
                    f"🏆 Week {current_week} High Score: {best_team['name']} with {best_score:.1f} pts!",
                    is_system=True,
                )
        except Exception as e:
            print(f"[survivor] chat: week high-score post failed league={league_id}: {e}")

        conn = get_db()
        conn.execute(
            "UPDATE survivor_leagues SET current_week=? WHERE id=?",
            (current_week + 1, league_id)
        )
        conn.commit()
        conn.close()
        print(f"[survivor] Auto-advanced league {league_id} to week {current_week + 1}")

        try:
            post_chat_message(
                league_id, "504 Fantasy",
                f"📅 Week {current_week + 1} has started! Get your lineups in.",
                is_system=True,
            )
        except Exception as e:
            print(f"[survivor] chat: week-started post failed league={league_id}: {e}")

        return True
    return False

def _auto_sync_schedules():
    """Refresh game schedules for regular-season leagues, and auto-advance
    weeks for ALL leagues, once per day as a fallback safety net (the
    primary, much more frequent advance check runs every live-scheduler
    cycle instead — see _sync_and_maybe_advance below)."""
    import time as _time
    while True:
        try:
            conn = get_db()
            leagues = conn.execute(
                "SELECT id, season, current_week, "
                "COALESCE(season_type, 'regular') as season_type "
                "FROM survivor_leagues WHERE is_active=1"
            ).fetchall()
            conn.close()
            for league in leagues:
                if league["season_type"] != "preseason":
                    try:
                        seed_game_schedule(league["id"], league["season"])
                        print(f"[survivor] Auto-synced schedule for league {league['id']}")
                    except Exception as e:
                        print(f"[survivor] Auto-sync error league {league['id']}: {e}")
                try:
                    _auto_advance_week(league["id"], league["current_week"])
                except Exception as e:
                    print(f"[survivor] Auto-advance error league {league['id']}: {e}")
        except Exception as e:
            print(f"[survivor] Auto-sync thread error: {e}")
        _time.sleep(86400)  # 24 hours

_sync_thread = _threading.Thread(target=_auto_sync_schedules, daemon=True)
_sync_thread.start()


def _survivor_get_active_league_ids() -> list:
    """All active survivor leagues (regular season and preseason both sync live)."""
    try:
        conn = get_db()
        rows = conn.execute("SELECT id FROM survivor_leagues WHERE is_active=1").fetchall()
        conn.close()
        return [r["id"] for r in rows]
    except Exception as e:
        print(f"[survivor] Could not get active league IDs: {e}")
        return []


def _survivor_get_week(league_id: int) -> list:
    """
    Every week from 1 through this league's current week — unlike the main
    app (one global week for all leagues), and unlike just returning the
    single current week, this keeps PAST weeks refreshing automatically
    too. Without this, once a league advances to Week 2, Week 1 would
    never sync again even if its game data was published late or a stat
    correction comes in — the scheduler would just keep re-syncing Week 2
    forever. Syncing the whole range each cycle is cheap (a preseason or
    regular season is at most 18 weeks, a handful of ESPN calls) and keeps
    every week current, not just the newest one.
    """
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT current_week FROM survivor_leagues WHERE id=?", (league_id,)
        ).fetchone()
        conn.close()
        current = row["current_week"] if row else 1
        current = max(1, current)
        # Only the current and previous week on every cycle: re-syncing
        # every past week each cycle (every 60s during games) meant
        # hundreds of ESPN requests a minute and got the server rate-limited.
        # Older weeks are refreshed in full once a day, for late stat
        # corrections.
        from datetime import datetime, timezone
        if datetime.now(timezone.utc).hour == 9:
            return list(range(1, current + 1))
        return list(range(max(1, current - 1), current + 1))
    except Exception:
        return [1]


def _sync_and_maybe_advance(league_id: int, week: int, season: int) -> dict:
    """
    Wraps sync_survivor_week with an auto-advance check, run by the live
    scheduler every cycle (60s during games, hourly otherwise) instead of
    only once a day. Only checks advancement when syncing the league's
    actual current week — checking on every past week in the range too
    would be redundant.
    """
    result = sync_survivor_week(league_id, week, season)
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT current_week FROM survivor_leagues WHERE id=?", (league_id,)
        ).fetchone()
        conn.close()
        if row and row["current_week"] == week:
            _auto_advance_week(league_id, week)
    except Exception as e:
        print(f"[survivor] auto-advance check error league={league_id} week={week}: {e}")
    return result


if NFLSyncScheduler:
    survivor_sync_scheduler = NFLSyncScheduler(
        sync_fn=_sync_and_maybe_advance,
        get_active_league_ids_fn=_survivor_get_active_league_ids,
        get_week_fn=_survivor_get_week,
        thread_name="survivor-nfl-sync",
    )
    survivor_sync_scheduler.start()

templates = Jinja2Templates(directory="survivor_templates")

_ESPN_LOGO_ABBR = {"WAS": "wsh"}  # ESPN's logo CDN uses non-standard slugs for a few teams

def _espn_logo_url(abbr):
    if not abbr:
        return ""
    slug = _ESPN_LOGO_ABBR.get(abbr, abbr).lower()
    return f"https://a.espncdn.com/i/teamlogos/nfl/500/{slug}.png"

templates.env.filters["espn_logo"] = _espn_logo_url
templates.env.filters["fromjson"] = json.loads

# ──────────────────────────────────────────────────────────────────────────────
# Current-user helper
# ──────────────────────────────────────────────────────────────────────────────


def _get_main_db():
    """Open a connection to the main game's database (users table lives here)."""
    import sqlite3 as _sq

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        return get_db()  # Postgres: same DATABASE_URL covers both
    main_db_path = os.environ.get("DB_PATH", "data/fantasy.db")
    conn = _sq.connect(main_db_path)
    conn.row_factory = _sq.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_current_user(request: Request):
    """
    Read the main app 'session' cookie — falls back to 'survivor_session'
    for anyone still holding an old cookie. Looks up in the shared 'users' table.
    """
    token = request.cookies.get("session") or request.cookies.get("survivor_session")
    if not token:
        return None
    username = decode_access_token(token)
    if not username:
        return None
    try:
        conn = _get_main_db()
        row = conn.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        print(f"[survivor] get_current_user error: {e}")
        return None


def require_user(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not logged in")
    return user


# ──────────────────────────────────────────────────────────────────────────────
# Audit log
# ──────────────────────────────────────────────────────────────────────────────


def write_audit(
    actor: str,
    action: str,
    league_id: int = None,
    team: str = None,
    player: str = None,
    details: str = None,
):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute(
        "INSERT INTO survivor_audit_log (league_id, ts, actor, action, team, player, details) "
        "VALUES (?,?,?,?,?,?,?)",
        (league_id, ts, actor, action, team, player, details),
    )
    conn.commit()
    conn.close()


def post_chat_message(league_id: int, username: str, message: str,
                       is_system: bool = False, user_id: int = None):
    """Post a chat message to a league — used for both user-typed messages
    and automated system announcements (week advanced, scoring changed,
    weekly high score)."""
    ts = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO survivor_chat_messages (league_id, user_id, username, message, is_system, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (league_id, user_id, username, message, 1 if is_system else 0, ts),
    )
    conn.commit()
    conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# User helpers
# ──────────────────────────────────────────────────────────────────────────────


def get_user(username: str):
    """Look up user in the main app's shared users table."""
    try:
        conn = _get_main_db()
        row = conn.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        print(f"[survivor] get_user error: {e}")
        return None


def get_user_by_id(uid: int):
    """Look up user by id in the main app's shared users table."""
    try:
        conn = _get_main_db()
        row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        print(f"[survivor] get_user_by_id error: {e}")
        return None


# ──────────────────────────────────────────────────────────────────────────────
# League helpers
# ──────────────────────────────────────────────────────────────────────────────


def _gen_invite() -> str:
    import secrets
    import string

    return "".join(
        secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8)
    )


def create_league(name: str, commissioner_id: int, season: int) -> int:
    invite = _gen_invite()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    lid = execute_returning(
        conn,
        "INSERT INTO survivor_leagues (name, commissioner_id, invite_code, created_at, season) "
        "VALUES (?,?,?,?,?)",
        (name, commissioner_id, invite, ts, season),
    )
    conn.execute(
        adapt_sql(
            "INSERT INTO survivor_league_members (league_id, user_id, joined_at) "
            "VALUES (?,?,?) ON CONFLICT DO NOTHING"
        ),
        (lid, commissioner_id, ts),
    )
    conn.commit()
    conn.close()
    return lid


def get_league(league_id: int):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM survivor_leagues WHERE id=?", (league_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_user_leagues(user_id: int) -> list:
    conn = get_db()
    rows = conn.execute(
        """
        SELECT l.*, lm.joined_at, (l.commissioner_id = ?) as is_commissioner
        FROM survivor_leagues l
        JOIN survivor_league_members lm ON lm.league_id = l.id
        WHERE lm.user_id = ?
        ORDER BY l.created_at DESC
    """,
        (user_id, user_id),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def join_league_by_code(user_id: int, invite_code: str):
    conn = get_db()
    league = conn.execute(
        "SELECT * FROM survivor_leagues WHERE invite_code=?",
        (invite_code.strip().upper(),),
    ).fetchone()
    if not league:
        conn.close()
        return None, "Invalid invite code."
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(
            "INSERT INTO survivor_league_members (league_id, user_id, joined_at) VALUES (?,?,?)",
            (league["id"], user_id, ts),
        )
        conn.commit()
    except Exception:
        pass  # already a member
    conn.close()
    return league["id"], None


def is_league_member(league_id: int, user_id: int) -> bool:
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM survivor_league_members WHERE league_id=? AND user_id=?",
        (league_id, user_id),
    ).fetchone()
    conn.close()
    return row is not None


def is_commissioner(league: dict, user: dict) -> bool:
    return bool(user.get("is_superadmin")) or league["commissioner_id"] == user["id"]


def league_ctx(league_id: int, user: dict) -> dict:
    league = get_league(league_id)
    if not league:
        raise HTTPException(status_code=404, detail="League not found")
    if not is_league_member(league_id, user["id"]) and not user.get("is_superadmin"):
        raise HTTPException(status_code=403, detail="Not a member of this league")
    return league


# ──────────────────────────────────────────────────────────────────────────────
# Team helpers
# ──────────────────────────────────────────────────────────────────────────────


def get_league_teams(league_id: int) -> list:
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM survivor_teams WHERE league_id=? ORDER BY id", (league_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_user_team_in_league(league_id: int, user_id: int):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM survivor_teams WHERE league_id=? AND owner_id=?",
        (league_id, user_id),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# ──────────────────────────────────────────────────────────────────────────────
# Player helpers
# ──────────────────────────────────────────────────────────────────────────────


def get_league_players(league_id: int) -> list:
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM survivor_players WHERE league_id=? ORDER BY position, name",
        (league_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_players_by_position(league_id: int, position: str) -> list:
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM survivor_players WHERE league_id=? AND position=? ORDER BY name",
        (league_id, position.upper()),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_used_player_ids_for_team(team_id: int, exclude_week: int = None) -> set:
    """
    Returns the set of player_ids this team has already used in any
    PREVIOUS week (locked lineups). If exclude_week is given, that
    week's picks are excluded so a team can edit their current lineup.
    """
    conn = get_db()
    if exclude_week is not None:
        rows = conn.execute(
            "SELECT DISTINCT player_id FROM survivor_lineups "
            "WHERE team_id=? AND week != ?",
            (team_id, exclude_week),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT DISTINCT player_id FROM survivor_lineups "
            "WHERE team_id=?",
            (team_id,),
        ).fetchall()
    conn.close()
    return {r["player_id"] for r in rows}


def get_available_players_for_team(league_id: int, team_id: int, week: int) -> dict:
    """
    Returns {position: [player, ...]} for players NOT yet used by this
    team in any prior locked week. Each player dict includes:
      - kicked_off: True if their game has started (player locked)
      - bye_week: True if team has no game this week
    """
    from datetime import datetime, timezone
    used = get_used_player_ids_for_team(team_id, exclude_week=week)
    all_players = get_league_players(league_id)

    # Cache kickoff times for this week to avoid repeated DB queries
    conn = get_db()
    sched_rows = conn.execute(
        "SELECT team, kickoff_utc FROM survivor_game_schedule WHERE league_id=? AND week=?",
        (league_id, week)
    ).fetchall()
    conn.close()
    kickoff_map = {r["team"].upper(): r["kickoff_utc"] for r in sched_rows}
    now_utc = datetime.now(timezone.utc)

    by_pos: dict = {}
    for p in all_players:
        if p["id"] in used:
            continue
        team = (p["nfl_team"] or "").upper()
        kickoff_str = kickoff_map.get(team)
        kicked_off = False
        bye_week   = kickoff_str is None
        if kickoff_str:
            try:
                kt = datetime.fromisoformat(kickoff_str).replace(tzinfo=timezone.utc)
                kicked_off = now_utc >= kt
            except Exception:
                pass
        player = dict(p)
        player["kicked_off"] = kicked_off
        player["bye_week"]   = bye_week
        by_pos.setdefault(p["position"], []).append(player)
    return by_pos


# ──────────────────────────────────────────────────────────────────────────────
# Lineup helpers
# ──────────────────────────────────────────────────────────────────────────────


def get_team_lineup(team_id: int, week: int) -> list:
    """Return the lineup rows for a team/week."""
    conn = get_db()
    rows = conn.execute(
        """
        SELECT sl.*, p.name as player_name, p.nfl_team, p.position as player_pos, p.headshot_url
        FROM survivor_lineups sl
        JOIN survivor_players p ON sl.player_id = p.id
        WHERE sl.team_id=? AND sl.week=?
        ORDER BY sl.position
    """,
        (team_id, week),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def lineup_is_complete(lineup: list, slots: dict = None) -> bool:
    if not slots:
        submitted = {row["position"] for row in lineup}
        return set(REQUIRED_POSITIONS) == submitted
    # Check each position has all required slots filled
    from collections import defaultdict
    submitted = defaultdict(set)
    for row in lineup:
        submitted[row["position"]].add(row.get("slot", 1) or 1)
    for pos, count in slots.items():
        if len(submitted[pos]) < count:
            return False
    return True


def lineup_is_locked(lineup: list) -> bool:
    return all(row.get("locked") for row in lineup) if lineup else False


# ──────────────────────────────────────────────────────────────────────────────
# Scoring
# ──────────────────────────────────────────────────────────────────────────────


def _row_to_stats(row: dict) -> dict:
    try:
        fgs = json.loads(row.get("field_goals_json") or "[]")
    except Exception:
        fgs = []
    stats = {
        "receptions": row.get("receptions", 0) or 0,
        "receiving_yards": row.get("receiving_yards", 0) or 0,
        "rushing_yards": row.get("rushing_yards", 0) or 0,
        "return_yards": row.get("return_yards", 0) or 0,
        "passing_yards": row.get("passing_yards", 0) or 0,
        "total_tds": row.get("total_tds", 0) or 0,
        "fumbles_lost": row.get("fumbles_lost", 0) or 0,
        "interceptions": row.get("interceptions", 0) or 0,
        "field_goals_made": fgs,
        "return_fumbles_lost": row.get("return_fumbles_lost", 0) or 0,
    }
    # Only include the split TD columns when actually populated — omitting
    # them lets scoring.py fall back to the legacy total_tds field for rows
    # written before the passing/other split existed.
    if row.get("passing_tds") is not None or row.get("other_tds") is not None:
        stats["passing_tds"] = row.get("passing_tds", 0) or 0
        stats["other_tds"] = row.get("other_tds", 0) or 0
    stats["two_pt_conversions"] = row.get("two_pt_conversions", 0) or 0
    stats["pass_40_completions"] = row.get("pass_40_completions", 0) or 0
    stats["pass_td_40"] = row.get("pass_td_40", 0) or 0
    stats["pass_td_50"] = row.get("pass_td_50", 0) or 0
    stats["rush_td_40"] = row.get("rush_td_40", 0) or 0
    stats["rush_td_50"] = row.get("rush_td_50", 0) or 0
    stats["rec_td_40"] = row.get("rec_td_40", 0) or 0
    stats["rec_td_50"] = row.get("rec_td_50", 0) or 0
    stats["pat_made"] = row.get("pat_made", 0) or 0
    stats["fg_missed"] = row.get("fg_missed", 0) or 0
    stats["sacks"] = row.get("sacks", 0) or 0
    stats["safeties"] = row.get("safeties", 0) or 0
    stats["forced_fumbles"] = row.get("forced_fumbles", 0) or 0
    stats["blocked_kicks"] = row.get("blocked_kicks", 0) or 0
    stats["points_allowed"] = row.get("points_allowed")
    return stats


def get_team_week_score(team_id: int, week: int) -> dict:
    """
    Score a team's lineup for a given week.
    Returns {players: [...], total: float}.
    """
    conn = get_db()
    rows = conn.execute(
        """
        SELECT sl.position, sl.locked,
               p.id as player_id, p.name, p.nfl_team, p.position as player_pos, p.headshot_url,
               ps.receptions, ps.receiving_yards, ps.rushing_yards,
               ps.return_yards, ps.passing_yards, ps.total_tds,
               ps.passing_tds, ps.other_tds,
               ps.two_pt_conversions, ps.pass_40_completions,
               ps.pass_td_40, ps.pass_td_50, ps.rush_td_40, ps.rush_td_50,
               ps.rec_td_40, ps.rec_td_50, ps.pat_made, ps.fg_missed,
               ps.sacks, ps.safeties, ps.forced_fumbles, ps.blocked_kicks,
               ps.points_allowed,
               ps.fumbles_lost, ps.interceptions, ps.field_goals_json,
               ps.return_fumbles_lost, ps.override_points, ps.override_note
        FROM survivor_lineups sl
        JOIN survivor_players p  ON sl.player_id = p.id
        LEFT JOIN survivor_player_scores ps
               ON ps.player_id = p.id AND ps.week = ?
        WHERE sl.team_id=? AND sl.week=?
    """,
        (week, team_id, week),
    ).fetchall()

    scoring_settings = resolve_scoring_settings(None)
    trow = conn.execute("SELECT league_id FROM survivor_teams WHERE id=?", (team_id,)).fetchone()
    if trow:
        lrow = conn.execute(
            "SELECT scoring_settings FROM survivor_leagues WHERE id=?", (trow["league_id"],)
        ).fetchone()
        if lrow and lrow["scoring_settings"]:
            try:
                scoring_settings = resolve_scoring_settings(json.loads(lrow["scoring_settings"]))
            except Exception:
                pass
    conn.close()

    players_out = []
    total = 0.0
    for r in rows:
        r = dict(r)
        pos = r.get("position", "").upper()  # lineup slot position
        if r.get("override_points") is not None:
            pts = float(r["override_points"])
        else:
            stats = _row_to_stats(r)
            pts = calculate_fantasy_points({"pos": pos, "multiplier": None}, stats, scoring_settings)
        total += pts
        players_out.append({**r, "final_points": round(pts, 2)})

    return {"players": players_out, "total": round(total, 2)}


def get_team_season_score(team_id: int, through_week: int) -> float:
    return round(
        sum(
            get_team_week_score(team_id, w)["total"] for w in range(1, through_week + 1)
        ),
        2,
    )


# ──────────────────────────────────────────────────────────────────────────────
# Seed players (adapts nfl_sync.seed_players to survivor_players table)
# ──────────────────────────────────────────────────────────────────────────────



def seed_game_schedule(league_id: int, season: int) -> dict:
    """Pull NFL schedule/kickoff times and store per team per week, including
    each team's real opponent and home/away flag so matchups can be
    reconstructed exactly instead of guessed by kickoff-time grouping."""
    import nfl_data_py as nfl
    from datetime import datetime
    from zoneinfo import ZoneInfo
    added = skipped = 0
    # Must match the same normalization used when seeding player rosters
    # (seed_survivor_players) — nfl.import_schedules() and
    # nfl.import_seasonal_rosters() use different abbreviations for a
    # handful of teams (e.g. Rams: 'LA' here vs 'LAR' for rosters). Without
    # normalizing both to the same value, a game-started lookup keyed on
    # the player's team would silently miss the schedule entry for these
    # teams and never detect that their game had actually started.
    # Uses the single shared map (_SHARED_TEAM_MAP, from nfl_sync.py) so
    # this can't drift out of sync with the roster-seeding copy the way
    # separate local copies could.
    _TEAM_MAP = _SHARED_TEAM_MAP
    try:
        sched = nfl.import_schedules([season])
        conn = get_db()
        for _, row in sched.iterrows():
            week     = int(row.get("week", 0))
            gameday  = str(row.get("gameday", "") or "")
            gametime = str(row.get("gametime", "") or "")
            away     = str(row.get("away_team", "") or "").upper().strip()
            home     = str(row.get("home_team", "") or "").upper().strip()
            away     = _TEAM_MAP.get(away, away)
            home     = _TEAM_MAP.get(home, home)
            if not gameday or not gametime or not week or not away or not home:
                continue
            # gametime is Eastern local time; convert to UTC with real DST rules
            # instead of a fixed offset (fixed offsets are wrong for roughly
            # half the season depending on whether ET is in EDT or EST).
            try:
                naive = datetime.strptime(f"{gameday} {gametime}", "%Y-%m-%d %H:%M")
                et_dt = naive.replace(tzinfo=ZoneInfo("America/New_York"))
                kickoff_utc = et_dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None).isoformat()
            except Exception:
                continue
            for team, opponent, is_home in [(away, home, 0), (home, away, 1)]:
                try:
                    conn.execute(
                        "INSERT INTO survivor_game_schedule (league_id, season, week, team, kickoff_utc, opponent, is_home) "
                        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(league_id, week, team) "
                        "DO UPDATE SET kickoff_utc=excluded.kickoff_utc, opponent=excluded.opponent, is_home=excluded.is_home",
                        (league_id, season, week, team, kickoff_utc, opponent, is_home)
                    )
                    added += 1
                except Exception:
                    skipped += 1
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[survivor] seed_game_schedule error: {e}")
    return {"added": added, "skipped": skipped}


def get_team_kickoff_utc(league_id: int, week: int, team: str) -> str | None:
    """Return kickoff UTC ISO string for a team in a given week, or None if bye/not found."""
    conn = get_db()
    row = conn.execute(
        "SELECT kickoff_utc FROM survivor_game_schedule WHERE league_id=? AND week=? AND team=?",
        (league_id, week, team.upper())
    ).fetchone()
    conn.close()
    return row["kickoff_utc"] if row else None


def get_week_schedule(league_id: int, week: int) -> list:
    """
    Return this week's games, one row per real matchup (not per team —
    survivor_game_schedule stores each game twice, once from each team's
    perspective, so this dedupes to the away-team row, which naturally
    reads as "away @ home"). Sorted by kickoff time, for display on the
    lineup page.
    """
    conn = get_db()
    rows = conn.execute(
        "SELECT team as away, opponent as home, kickoff_utc "
        "FROM survivor_game_schedule "
        "WHERE league_id=? AND week=? AND is_home=0 "
        "ORDER BY kickoff_utc ASC",
        (league_id, week)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def team_has_kicked_off(league_id: int, week: int, team: str) -> bool:
    """Return True if the team's game has already started."""
    from datetime import datetime, timezone
    kickoff = get_team_kickoff_utc(league_id, week, team)
    if not kickoff:
        return False
    try:
        kt = datetime.fromisoformat(kickoff).replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= kt
    except Exception:
        return False


def team_has_bye(league_id: int, week: int, team: str) -> bool:
    """Return True if team has no game this week (bye)."""
    return get_team_kickoff_utc(league_id, week, team) is None

def seed_survivor_players(league_id: int, overwrite: bool = False) -> dict:
    """
    Seed survivor_players directly from nfl-data-py (same source as playoff challenge).
    Also adds all 32 NFL team DSTs.
    """
    added = skipped = 0
    try:
        import nfl_data_py as nfl
        import os as _os
        season = int(_os.environ.get("NFL_SEASON", "2024"))
        roster = nfl.import_seasonal_rosters([season])
        VALID_POS = {"QB", "RB", "WR", "TE", "K"}
        TEAM_MAP  = _SHARED_TEAM_MAP
        conn = get_db()
        for _, row in roster.iterrows():
            pos = str(row.get("position", "") or "").upper().strip()
            if pos not in VALID_POS:
                continue
            name     = str(row.get("player_name") or row.get("full_name") or "").strip()
            team     = str(row.get("team") or "").upper().strip()
            team     = TEAM_MAP.get(team, team)
            headshot = row.get("headshot_url")
            headshot = str(headshot).strip() if headshot is not None and str(headshot) != "nan" else None
            if headshot and "/upload/f_auto,q_auto/" in headshot:
                headshot = headshot.replace("/upload/f_auto,q_auto/", "/upload/f_auto,q_auto,c_thumb,g_face,w_150,h_150/")
            if not name or not team:
                continue
            try:
                conn.execute(
                    "INSERT INTO survivor_players (league_id, name, position, nfl_team, headshot_url) VALUES (?,?,?,?,?)",
                    (league_id, name, pos, team, headshot)
                )
                added += 1
            except Exception:
                skipped += 1
        # Add all 32 DSTs
        dst_teams = [
            ("Arizona Cardinals DST","ARI"),("Atlanta Falcons DST","ATL"),
            ("Baltimore Ravens DST","BAL"),("Buffalo Bills DST","BUF"),
            ("Carolina Panthers DST","CAR"),("Chicago Bears DST","CHI"),
            ("Cincinnati Bengals DST","CIN"),("Cleveland Browns DST","CLE"),
            ("Dallas Cowboys DST","DAL"),("Denver Broncos DST","DEN"),
            ("Detroit Lions DST","DET"),("Green Bay Packers DST","GB"),
            ("Houston Texans DST","HOU"),("Indianapolis Colts DST","IND"),
            ("Jacksonville Jaguars DST","JAX"),("Kansas City Chiefs DST","KC"),
            ("Las Vegas Raiders DST","LV"),("Los Angeles Chargers DST","LAC"),
            ("Los Angeles Rams DST","LAR"),("Miami Dolphins DST","MIA"),
            ("Minnesota Vikings DST","MIN"),("New England Patriots DST","NE"),
            ("New Orleans Saints DST","NO"),("New York Giants DST","NYG"),
            ("New York Jets DST","NYJ"),("Philadelphia Eagles DST","PHI"),
            ("Pittsburgh Steelers DST","PIT"),("San Francisco 49ers DST","SF"),
            ("Seattle Seahawks DST","SEA"),("Tampa Bay Buccaneers DST","TB"),
            ("Tennessee Titans DST","TEN"),("Washington Commanders DST","WAS"),
        ]
        for name, team in dst_teams:
            try:
                conn.execute(
                    "INSERT INTO survivor_players (league_id, name, position, nfl_team) VALUES (?,?,?,?)",
                    (league_id, name, "DST", team)
                )
                added += 1
            except Exception:
                skipped += 1
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[survivor] seed_survivor_players error: {e}")
    return {"added": added, "skipped": skipped}



# ──────────────────────────────────────────────────────────────────────────────
# AUTH ROUTES
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/survivor/", response_class=HTMLResponse)
def survivor_root(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login?next=/survivor/", status_code=303)
    leagues = get_user_leagues(user["id"])
    if len(leagues) == 1:
        return RedirectResponse(f"/survivor/{leagues[0]['id']}", status_code=303)
    return RedirectResponse("/survivor/dashboard", status_code=303)


@app.get("/survivor/login", response_class=HTMLResponse)
def login_page(request: Request):
    # Redirect to main app login — one account works for both games
    return RedirectResponse("/login", status_code=303)


@app.post("/survivor/login")
def login_post():
    return RedirectResponse("/login", status_code=303)


@app.get("/survivor/register", response_class=HTMLResponse)
def register_page(request: Request):
    # Redirect to main app register — one account works for both games
    return RedirectResponse("/register", status_code=303)


@app.post("/survivor/register")
def register_post():
    return RedirectResponse("/register", status_code=303)


@app.get("/survivor/logout")
def logout():
    resp = RedirectResponse("/logout", status_code=303)
    return resp


# ──────────────────────────────────────────────────────────────────────────────
# DASHBOARD
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/survivor/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    leagues = get_user_leagues(user["id"])
    # If user is already a member of the active league, redirect them there
    active_league_id = os.environ.get("SURVIVOR_LEAGUE_ID", "")
    if active_league_id and not request.query_params.get("msg") and not request.query_params.get("error"):
        try:
            active_lid = int(active_league_id)
            if is_league_member(active_lid, user["id"]):
                return RedirectResponse(f"/survivor/{active_lid}", status_code=303)
        except Exception:
            pass
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "user": user,
            "leagues": leagues,
            "msg": request.query_params.get("msg", ""),
            "error": request.query_params.get("error", ""),
        },
    )


@app.post("/survivor/league/create")
def league_create(
    request: Request, league_name: str = Form(...), season: int = Form(2025)
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not league_name.strip():
        return RedirectResponse("/survivor/dashboard?error=empty_name", status_code=303)
    lid = create_league(league_name.strip(), user["id"], season)
    write_audit(
        actor=user["username"],
        action="LEAGUE_CREATE",
        league_id=lid,
        details=f"name={league_name.strip()} season={season}",
    )
    # Auto-seed players and schedule from NFL data on league creation
    try:
        result = seed_survivor_players(lid, overwrite=False)
        print(f"[survivor] Auto-seeded league {lid}: {result}")
    except Exception as e:
        print(f"[survivor] Auto-seed failed for league {lid}: {e}")
    try:
        sched_result = seed_game_schedule(lid, season)
        print(f"[survivor] Schedule seeded league {lid}: {sched_result}")
    except Exception as e:
        print(f"[survivor] Schedule seed failed for league {lid}: {e}")
    return RedirectResponse(f"/survivor/{lid}?msg=league_created", status_code=303)



@app.get("/survivor/join")
@app.post("/survivor/join")
def survivor_auto_join(request: Request, user=Depends(get_current_user)):
    """Auto-join the main survivor league using the master invite code."""
    if not user:
        return RedirectResponse("/survivor/login?next=/survivor/join", status_code=303)
    invite_code = os.environ.get("SURVIVOR_INVITE_CODE", "")
    if not invite_code:
        return RedirectResponse("/survivor/dashboard?error=no_league", status_code=303)
    lid, err = join_league_by_code(user["id"], invite_code)
    if err == "already_member":
        return RedirectResponse(f"/survivor/{os.environ.get('SURVIVOR_LEAGUE_ID', '')}/lineup", status_code=303)
    if err:
        return RedirectResponse(f"/survivor/dashboard?error={err}", status_code=303)
    return RedirectResponse(f"/survivor/{lid}/lineup", status_code=303)

@app.post("/survivor/league/join")
def league_join(request: Request, invite_code: str = Form(...)):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    lid, err = join_league_by_code(user["id"], invite_code)
    if err:
        return RedirectResponse(f"/survivor/dashboard?error={err}", status_code=303)
    write_audit(actor=user["username"], action="LEAGUE_JOIN", league_id=lid)
    return RedirectResponse(f"/survivor/{lid}", status_code=303)


# ──────────────────────────────────────────────────────────────────────────────
# LEAGUE HOME
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/survivor/{league_id}", response_class=HTMLResponse)
def league_home(league_id: int, request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)

    teams = get_league_teams(league_id)
    current_wk = league["current_week"]
    my_team = get_user_team_in_league(league_id, user["id"])

    standings = []
    for team in teams:
        season_pts = get_team_season_score(team["id"], current_wk)
        week_pts = get_team_week_score(team["id"], current_wk)["total"]
        lineup = get_team_lineup(team["id"], current_wk)
        standings.append(
            {
                "team": team,
                "owner": get_user_by_id(team["owner_id"]),
                "season_pts": season_pts,
                "week_pts": week_pts,
                "lineup_complete": lineup_is_complete(lineup),
                "lineup_locked": lineup_is_locked(lineup),
            }
        )
    standings.sort(key=lambda x: x["season_pts"], reverse=True)

    try:
        _overrides = json.loads(league["scoring_settings"]) if league["scoring_settings"] else None
    except Exception:
        _overrides = None
    scoring_settings = resolve_scoring_settings(_overrides)
    slots = get_league_slots(league_id)

    conn = get_db()
    chat_rows = conn.execute(
        """
        SELECT id, username, message, is_system, created_at
        FROM survivor_chat_messages
        WHERE league_id=?
        ORDER BY id DESC
        LIMIT 50
    """,
        (league_id,),
    ).fetchall()
    conn.close()
    chat_messages = [dict(r) for r in reversed(chat_rows)]

    return templates.TemplateResponse(
        "league_home.html",
        {
            "request": request,
            "user": user,
            "league": league,
            "standings": standings,
            "current_week": current_wk,
            "total_weeks": get_total_weeks(league_id),
            "my_team": my_team,
            "is_commissioner": is_commissioner(league, user),
            "msg": request.query_params.get("msg", ""),
            "required_positions": REQUIRED_POSITIONS,
            "chat_messages": chat_messages,
            "scoring_settings": scoring_settings,
            "slots": slots,
        },
    )


@app.post("/survivor/{league_id}/create-team")
def create_team(league_id: int, request: Request, team_name: str = Form(...)):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league_ctx(league_id, user)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO survivor_teams (league_id, name, owner_id) VALUES (?,?,?)",
            (league_id, team_name.strip(), user["id"]),
        )
        conn.commit()
    except Exception:
        conn.close()
        return RedirectResponse(
            f"/survivor/{league_id}?error=team_name_taken", status_code=303
        )
    conn.close()
    write_audit(
        actor=user["username"],
        action="TEAM_CREATE",
        league_id=league_id,
        team=team_name.strip(),
    )
    return RedirectResponse(f"/survivor/{league_id}?msg=team_created", status_code=303)


# ──────────────────────────────────────────────────────────────────────────────
# LEAGUE CHAT
# ──────────────────────────────────────────────────────────────────────────────


@app.post("/survivor/{league_id}/chat/send")
def chat_send(league_id: int, request: Request, message: str = Form(...)):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league_ctx(league_id, user)  # confirms membership, raises 403/404 otherwise

    text = message.strip()
    if not text:
        return RedirectResponse(f"/survivor/{league_id}", status_code=303)
    if len(text) > 1000:
        text = text[:1000]

    post_chat_message(league_id, user["username"], text, is_system=False, user_id=user["id"])
    return RedirectResponse(f"/survivor/{league_id}#chat-box", status_code=303)


@app.get("/survivor/{league_id}/chat/poll")
def chat_fetch(league_id: int, request: Request, after_id: int = 0):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    league_ctx(league_id, user)

    conn = get_db()
    rows = conn.execute(
        """
        SELECT id, username, message, is_system, created_at
        FROM survivor_chat_messages
        WHERE league_id=? AND id > ?
        ORDER BY id ASC
        LIMIT 100
    """,
        (league_id, after_id),
    ).fetchall()
    conn.close()
    return JSONResponse(
        content={"messages": [dict(r) for r in rows]},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/survivor/{league_id}/lineup/projections")
def lineup_projections(league_id: int, request: Request, week: int, season: int = 2026):
    """
    Projected points for this league's players, computed using the league's
    actual scoring settings (see compute_survivor_lineup_projections) rather
    than a third-party site's generic PPR formula.
    """
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    league_ctx(league_id, user)

    try:
        from nfl_sync import compute_survivor_lineup_projections
        results = compute_survivor_lineup_projections(league_id, week, season)
    except Exception as e:
        print(f"[survivor] projections error league={league_id} week={week}: {e}")
        results = {}

    return JSONResponse(
        content={"projections": {str(k): v for k, v in results.items()}},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )



# ──────────────────────────────────────────────────────────────────────────────
# LINEUP PAGE  (submit / edit weekly picks)
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/survivor/{league_id}/lineup", response_class=HTMLResponse)
def lineup_page(league_id: int, request: Request, week: int = None):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)

    my_team = get_user_team_in_league(league_id, user["id"])
    if not my_team:
        return RedirectResponse(f"/survivor/{league_id}?error=no_team", status_code=303)

    current_wk = league["current_week"]
    if week is None:
        week = current_wk

    # Only allow editing the current week (commissioners can edit any week)
    is_comm = is_commissioner(league, user)
    editable = (week >= current_wk) or is_comm  # allow future weeks for advance lineup submission

    current_lineup = get_team_lineup(my_team["id"], week)
    locked = lineup_is_locked(current_lineup)
    available_by_pos = get_available_players_for_team(league_id, my_team["id"], week)
    used_ids = get_used_player_ids_for_team(my_team["id"], exclude_week=week)

    # Map current picks for the template
    # Get per-position slot counts for this league
    slots = get_league_slots(league_id)
    # Build current_picks as {position: {slot: row}}
    current_picks = {}
    for row in current_lineup:
        pos = row["position"]
        slot = row.get("slot", 1) or 1
        current_picks.setdefault(pos, {})[slot] = row

    # Build full pool by position (for pool-usage bars)
    all_players = get_league_players(league_id)
    all_players_by_pos: dict = {}
    for p in all_players:
        all_players_by_pos.setdefault(p["position"], []).append(p)

    # Build used-players list with the week they were used. Matches
    # get_used_player_ids_for_team's logic (any prior week, regardless of
    # the locked flag) — a lineup submitted normally before kickoff never
    # gets locked=1 set retroactively once the game starts, so filtering
    # on that flag here was silently hiding real used players from this
    # display list even though they correctly counted toward the total
    # and were correctly blocked from re-selection.
    conn = get_db()
    used_rows = conn.execute(
        """
        SELECT DISTINCT sl.player_id, sl.week as used_week,
               p.name, p.position, p.nfl_team, p.headshot_url
        FROM survivor_lineups sl
        JOIN survivor_players p ON sl.player_id = p.id
        WHERE sl.team_id=? AND sl.week != ?
        ORDER BY sl.week
    """,
        (my_team["id"], week),
    ).fetchall()
    conn.close()
    used_players = [dict(r) for r in used_rows]
    week_schedule = get_week_schedule(league_id, week)

    return templates.TemplateResponse(
        "lineup.html",
        {
            "request": request,
            "user": user,
            "league": league,
            "my_team": my_team,
            "week": week,
            "current_week": current_wk,
            "total_weeks": get_total_weeks(league_id),
            "current_lineup": current_lineup,
            "current_picks": current_picks,
            "locked": locked,
            "editable": editable and not locked,
            "available_by_pos": available_by_pos,
            "all_players_by_pos": all_players_by_pos,
            "used_ids": used_ids,
            "used_players": used_players,
            "required_positions": REQUIRED_POSITIONS,
            "slots": slots,
            "lineup_complete": lineup_is_complete(current_lineup),
            "is_commissioner": is_comm,
            "msg": request.query_params.get("msg", ""),
            "error": request.query_params.get("error", ""),
            "nfl_season": int(os.environ.get("NFL_SEASON", "2026")),
            "week_schedule": week_schedule,
        },
    )


@app.post("/survivor/{league_id}/lineup/submit")
async def lineup_submit(
    league_id: int,
    request: Request,
):
    from survivor_db import get_league_slots
    form = await request.form()
    week = int(form.get("week", 1))
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    my_team = get_user_team_in_league(league_id, user["id"])
    if not my_team:
        return RedirectResponse(f"/survivor/{league_id}?error=no_team", status_code=303)
    is_comm = is_commissioner(league, user)
    current_wk = league["current_week"]
    slots = get_league_slots(league_id)

    # Block unpaid teams after payment deadline
    if not is_comm and league.get("entry_fee") and league["entry_fee"] > 0:
        if not my_team.get("paid"):
            deadline = league.get("payment_deadline")
            if deadline:
                from datetime import date
                try:
                    if date.today() > date.fromisoformat(deadline):
                        return RedirectResponse(
                            f"/survivor/{league_id}?error=payment_required",
                            status_code=303
                        )
                except Exception:
                    pass

    # Build picks from form: {(position, slot): player_id}
    picks = {}
    for pos in ("QB", "RB", "WR", "TE", "DST", "K"):
        n = slots.get(pos, 1)
        for slot in range(1, n + 1):
            key = f"{pos.lower()}_{slot}" if n > 1 else pos.lower()
            val = form.get(key)
            if val and str(val) != "0":
                picks[(pos, slot)] = int(val)
    base = f"/survivor/{league_id}/lineup?week={week}"
    from datetime import datetime, timezone as _tz
    now_utc = datetime.now(_tz.utc)
    # Load kickoff times for this week
    _sconn = get_db()
    sched_rows = _sconn.execute(
        "SELECT team, kickoff_utc FROM survivor_game_schedule WHERE league_id=? AND week=?",
        (league_id, week)
    ).fetchall()
    _sconn.close()
    kickoff_map = {r["team"].upper(): r["kickoff_utc"] for r in sched_rows}
    def _has_kicked_off(nfl_team: str) -> bool:
        k = kickoff_map.get(nfl_team.upper())
        if not k:
            return False
        try:
            return now_utc >= datetime.fromisoformat(k).replace(tzinfo=_tz.utc)
        except Exception:
            return False
    conn = get_db()
    used = get_used_player_ids_for_team(my_team["id"], exclude_week=week)
    # Load existing lineup so we can tell if a slot's CURRENT player has
    # already kicked off — that slot must stay frozen even if the
    # replacement player's own game hasn't started yet.
    existing_lineup = {
        (row["position"], row.get("slot", 1) or 1): row
        for row in get_team_lineup(my_team["id"], week)
    }

    # Duplicate-picks is a whole-form input error the user has to fix
    # themselves — there's no sensible way to "partially save around" it,
    # so this alone still aborts the entire submission.
    all_pids = list(picks.values())
    if len(set(all_pids)) != len(all_pids):
        conn.close()
        return RedirectResponse(f"{base}&error=duplicate_players", status_code=303)

    # Every other check is now evaluated PER SLOT, independently. Before
    # this, a single locked/invalid slot (e.g. WR, correctly blocked
    # because that game already started) aborted the ENTIRE submission —
    # silently discarding otherwise-valid changes to other positions
    # (e.g. a kicker swap) bundled in the same form post. Now each slot
    # either saves or is skipped on its own, and the user gets a clear
    # summary of exactly which picks didn't go through and why.
    reason_text = {
        "slot_locked": "that slot is locked (game already started)",
        "invalid_player": "invalid selection",
        "wrong_position": "wrong position for that slot",
        "player_already_used": "already used this season",
        "game_started": "that player's game has already started",
    }
    ts = datetime.now(_tz.utc).isoformat()
    skipped = []  # list of (pos, reason_code)

    for (pos, slot), pid in picks.items():
        existing = existing_lineup.get((pos, slot))

        # No actual change attempted for this slot — nothing to validate
        # and nothing to re-save. Without this, resubmitting a form where
        # most slots are already locked-and-unchanged (e.g. from an
        # accidental Enter-key submission while using the search box)
        # flagged every one of them as a false "couldn't be updated"
        # failure, even though the user never touched them.
        if existing and existing["player_id"] == pid:
            continue

        if existing and existing["player_id"] != pid:
            if existing.get("locked") or _has_kicked_off(existing.get("nfl_team") or ""):
                skipped.append((pos, "slot_locked"))
                continue

        row = conn.execute(
            "SELECT * FROM survivor_players WHERE id=? AND league_id=?",
            (pid, league_id),
        ).fetchone()
        if not row:
            skipped.append((pos, "invalid_player"))
            continue
        if row["position"].upper() != pos:
            skipped.append((pos, "wrong_position"))
            continue
        if pid in used:
            skipped.append((pos, "player_already_used"))
            continue
        if _has_kicked_off(row["nfl_team"] or ""):
            skipped.append((pos, "game_started"))
            continue

        auto_locked = 1 if _has_kicked_off(row["nfl_team"] or "") else 0
        conn.execute(
            adapt_sql("""
            INSERT INTO survivor_lineups
                (league_id, team_id, week, position, slot, player_id, locked, submitted_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(team_id, week, position, slot)
            DO UPDATE SET player_id=excluded.player_id,
                          submitted_at=excluded.submitted_at,
                          locked=excluded.locked
            """),
            (league_id, my_team["id"], week, pos, slot, pid, auto_locked, ts),
        )

    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"],
        action="LINEUP_SUBMIT",
        league_id=league_id,
        team=my_team["name"],
        details=f"week={week} picks={len(picks)} skipped={len(skipped)}",
    )

    if skipped:
        from urllib.parse import quote
        detail = "; ".join(f"{pos} ({reason_text.get(r, r)})" for pos, r in skipped)
        return RedirectResponse(f"{base}&msg=partial_save&skipped_detail={quote(detail)}", status_code=303)
    return RedirectResponse(f"{base}&msg=lineup_saved", status_code=303)


# ──────────────────────────────────────────────────────────────────────────────
# SCORES PAGE
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/survivor/{league_id}/scores", response_class=HTMLResponse)
def scores_page(league_id: int, request: Request, week: int = None):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)

    current_wk = league["current_week"]
    if week is None:
        week = current_wk

    teams = get_league_teams(league_id)

    # Per-week scores for display
    week_scores = []
    for team in teams:
        result = get_team_week_score(team["id"], week)
        owner = get_user_by_id(team["owner_id"])
        lineup = get_team_lineup(team["id"], week)
        is_own_team = team["owner_id"] == user["id"]

        if is_own_team:
            visible_players = result["players"]
        else:
            # Reveal each player individually once THEIR OWN game has
            # started, instead of gating the whole lineup on the week's
            # very first kickoff — someone in a Sunday afternoon slot no
            # longer stays hidden just because Thursday's game hasn't
            # happened, and vice versa: a Thursday pick still shows even
            # though the rest of the week's games haven't been played.
            visible_players = []
            for p in result["players"]:
                p_visible = dict(p)
                if not team_has_kicked_off(league_id, week, p.get("nfl_team") or ""):
                    p_visible["hidden_pick"] = True
                    # final_points stays intact (needed for correct sort
                    # order in the template) — only strip what would
                    # reveal WHO the pick is.
                    for field in ("name", "player_id", "headshot_url"):
                        p_visible.pop(field, None)
                visible_players.append(p_visible)

        week_scores.append(
            {
                "team": team,
                "owner": owner,
                "players": visible_players,
                "total": result["total"],
                "complete": lineup_is_complete(lineup),
                "hidden": False,
                "is_own_team": is_own_team,
            }
        )
    # Own team always first, everyone else sorted by score descending
    week_scores.sort(key=lambda x: (not x["is_own_team"], -(x["total"] or 0)))
    # Mark the actual leading score (among visible totals) so the UI can
    # highlight it correctly even though the own-team pin changes list order
    visible_totals = [x["total"] for x in week_scores if x["total"] is not None]
    top_total = max(visible_totals) if visible_totals else None
    for x in week_scores:
        x["is_top_score"] = x["total"] is not None and x["total"] == top_total

    # Season standings
    standings = []
    for team in teams:
        season_pts = get_team_season_score(team["id"], current_wk)
        standings.append(
            {
                "team": team,
                "owner": get_user_by_id(team["owner_id"]),
                "season_pts": season_pts,
            }
        )
    standings.sort(key=lambda x: x["season_pts"], reverse=True)

    try:
        _overrides = json.loads(league["scoring_settings"]) if league["scoring_settings"] else None
    except Exception:
        _overrides = None
    scoring_settings = resolve_scoring_settings(_overrides)

    return templates.TemplateResponse(
        "scores.html",
        {
            "request": request,
            "user": user,
            "league": league,
            "week": week,
            "current_week": current_wk,
            "total_weeks": get_total_weeks(league_id),
            "week_scores": week_scores,
            "standings": standings,
            "is_commissioner": is_commissioner(league, user),
            "my_team": get_user_team_in_league(league_id, user["id"]),
            "scoring_settings": scoring_settings,
        },
    )


# ──────────────────────────────────────────────────────────────────────────────
# COMMISSIONER PANEL
# ──────────────────────────────────────────────────────────────────────────────


def _survivor_season_locked(league_id: int) -> bool:
    """True once the first game of Week 1 has kicked off — scoring settings
    can no longer be changed after this point."""
    from datetime import datetime, timezone
    conn = get_db()
    sched = conn.execute(
        "SELECT kickoff_utc FROM survivor_game_schedule "
        "WHERE league_id=? AND week=1 ORDER BY kickoff_utc ASC LIMIT 1",
        (league_id,)
    ).fetchone()
    conn.close()
    if not sched:
        return False
    first_ko = datetime.fromisoformat(sched["kickoff_utc"]).replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= first_ko


@app.get("/survivor/{league_id}/manage", response_class=HTMLResponse)
def manage_page(league_id: int, request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403, detail="Commissioner only")

    conn = get_db()
    # members query needs main DB for users table
    _mconn = _get_main_db()
    member_ids = conn.execute(
        "SELECT user_id, joined_at FROM survivor_league_members WHERE league_id=?",
        (league_id,)
    ).fetchall()
    members = []
    for m in member_ids:
        u = _mconn.execute("SELECT id, username FROM users WHERE id=?", (m["user_id"],)).fetchone()
        if u:
            members.append({"id": u["id"], "username": u["username"], "joined_at": m["joined_at"]})
    _mconn.close()
    current_wk = league["current_week"]
    week_scores = {
        r["player_id"]: dict(r)
        for r in conn.execute(
            """
            SELECT ps.* FROM survivor_player_scores ps
            JOIN survivor_players p ON ps.player_id = p.id
            WHERE p.league_id=? AND ps.week=?
        """,
            (league_id, current_wk),
        ).fetchall()
    }
    conn.close()

    teams = get_league_teams(league_id)
    players = get_league_players(league_id)
    teams_with_owners = [
        {**t, "owner_name": (get_user_by_id(t["owner_id"]) or {}).get("username", "?")}
        for t in teams
    ]

    # Lineup status for each team this week
    lineup_status: dict = {}
    team_lineups: dict = {}
    for t in teams:
        lu = get_team_lineup(t["id"], current_wk)
        lineup_status[t["id"]] = {
            "complete": lineup_is_complete(lu),
            "locked": lineup_is_locked(lu),
        }
        team_lineups[t["id"]] = {row["position"]: row for row in lu}

    # Season points per team (through current week)
    team_season_pts: dict = {}
    for t in teams:
        team_season_pts[t["id"]] = get_team_season_score(t["id"], current_wk)

    # Enrich week_scores with player names
    enriched_week_scores: dict = {}
    conn2 = get_db()
    for pid, ps in week_scores.items():
        row = conn2.execute(
            "SELECT name, position FROM survivor_players WHERE id=?", (pid,)
        ).fetchone()
        enriched_week_scores[pid] = {
            **ps,
            "player_name": row["name"] if row else str(pid),
            "position": row["position"] if row else "",
        }
    conn2.close()

    try:
        _overrides = json.loads(league["scoring_settings"]) if league["scoring_settings"] else None
    except Exception:
        _overrides = None
    scoring_settings = resolve_scoring_settings(_overrides)
    scoring_locked = _survivor_season_locked(league_id)

    return templates.TemplateResponse(
        "manage.html",
        {
            "request": request,
            "user": user,
            "league": league,
            "members": [dict(m) for m in members],
            "teams": teams_with_owners,
            "players": players,
            "current_week": current_wk,
            "total_weeks": get_total_weeks(league_id),
            "week_scores": enriched_week_scores,
            "lineup_status": lineup_status,
            "team_lineups": team_lineups,
            "team_season_pts": team_season_pts,
            "msg": request.query_params.get("msg", ""),
            "error": request.query_params.get("error", ""),
            "is_commissioner": True,
            "required_positions": REQUIRED_POSITIONS,
            "current_nfl_week": current_nfl_week(),
            "my_team": get_user_team_in_league(league_id, user["id"]),
            "scoring_settings": scoring_settings,
            "scoring_locked": scoring_locked,
        },
    )


# ── League settings ──────────────────────────────────────────────────────────


@app.post("/survivor/{league_id}/manage/scoring")
async def manage_scoring_settings(
    league_id: int,
    request: Request,
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)

    from scoring import DEFAULT_SCORING
    form = await request.form()

    if _survivor_season_locked(league_id) and not form.get("confirm_override"):
        return RedirectResponse(
            f"/survivor/{league_id}/manage?error=scoring_needs_confirm", status_code=303
        )

    settings = {}
    for key in DEFAULT_SCORING:
        raw = form.get(key)
        try:
            settings[key] = float(raw)
        except (TypeError, ValueError):
            settings[key] = DEFAULT_SCORING[key]
    conn = get_db()
    conn.execute(
        "UPDATE survivor_leagues SET scoring_settings=? WHERE id=?",
        (json.dumps(settings), league_id),
    )
    conn.commit()
    conn.close()
    is_override = _survivor_season_locked(league_id)
    write_audit(
        actor=user["username"],
        action="SCORING_SETTINGS_UPDATE",
        league_id=league_id,
        details=("[POST-LOCK OVERRIDE] " if is_override else "") + json.dumps(settings),
    )
    try:
        post_chat_message(
            league_id, "504 Fantasy",
            f"🔧 {user['username']} updated the league's scoring settings.",
            is_system=True,
        )
    except Exception as e:
        print(f"[survivor] chat: scoring-change post failed league={league_id}: {e}")
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=scoring_saved", status_code=303
    )


@app.post("/survivor/{league_id}/manage/team/payment")
def manage_team_payment(
    league_id: int, request: Request,
    team_id: int = Form(...),
    paid: int = Form(...),
    payment_note: str = Form(""),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    # Use local (Central/New Orleans) date, not UTC — a payment marked in
    # the evening was landing on the next calendar day, since UTC is
    # already 5-6 hours ahead of Central time.
    payment_date = datetime.now(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d") if paid else None
    conn = get_db()
    conn.execute(
        adapt_sql("UPDATE survivor_teams SET paid=?, payment_date=?, payment_note=? WHERE id=? AND league_id=?"),
        (paid, payment_date, payment_note.strip() or None, team_id, league_id)
    )
    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"],
        action="PAYMENT_UPDATE",
        league_id=league_id,
        details=f"team_id={team_id} paid={'yes' if paid else 'no'}",
    )
    return RedirectResponse(f"/survivor/{league_id}/manage?msg=payment_updated#teams", status_code=303)


@app.post("/survivor/{league_id}/manage/settings")
def manage_settings(
    league_id: int,
    request: Request,
    league_name: str = Form(...),
    season: int = Form(2025),

    slots_qb: int = Form(1),
    slots_rb: int = Form(1),
    slots_wr: int = Form(1),
    slots_te: int = Form(1),
    slots_dst: int = Form(1),
    slots_k: int = Form(1),
    entry_fee: float = Form(0),
    payment_deadline: str = Form(""),
    venmo_handle: str = Form(""),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    # Enforce maximums
    slots_qb  = max(1, min(2, slots_qb))
    slots_rb  = max(1, min(3, slots_rb))
    slots_wr  = max(1, min(3, slots_wr))
    slots_te  = max(1, min(2, slots_te))
    slots_dst = max(1, min(1, slots_dst))
    slots_k   = max(1, min(1, slots_k))
    conn = get_db()
    conn.execute(
        adapt_sql("""
        UPDATE survivor_leagues
        SET name=?, season=?, submission_deadline_day=?, submission_deadline_hour=?,
            slots_qb=?, slots_rb=?, slots_wr=?, slots_te=?, slots_dst=?, slots_k=?,
            entry_fee=?, payment_deadline=?, venmo_handle=?
        WHERE id=?
        """),
        (
            league_name.strip(), season,
            0,
            13,
            slots_qb, slots_rb, slots_wr, slots_te, slots_dst, slots_k,
            entry_fee,
            payment_deadline.strip() or None,
            venmo_handle.strip() or None,
            league_id,
        ),
    )
    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"],
        action="SETTINGS_UPDATE",
        league_id=league_id,
        details=f"name={league_name} season={season} slots=QB{slots_qb}/RB{slots_rb}/WR{slots_wr}/TE{slots_te}/DST{slots_dst}/K{slots_k}",
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=settings_saved", status_code=303
    )


# ── Advance week (locks current lineups and moves to next week) ──────────────


@app.post("/survivor/{league_id}/manage/advance-week")
def advance_week(league_id: int, request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)

    current_wk = league["current_week"]
    if current_wk >= get_total_weeks(league_id):
        return RedirectResponse(
            f"/survivor/{league_id}/manage?error=season_over", status_code=303
        )

    conn = get_db()
    # Lock all lineups for the current week
    conn.execute(
        adapt_sql(
            """
        UPDATE survivor_lineups SET locked=1
        WHERE league_id=? AND week=?
    """
        ),
        (league_id, current_wk),
    )
    # Advance the week counter
    conn.execute(
        adapt_sql("UPDATE survivor_leagues SET current_week=? WHERE id=?"),
        (current_wk + 1, league_id),
    )
    conn.commit()
    conn.close()

    write_audit(
        actor=user["username"],
        action="ADVANCE_WEEK",
        league_id=league_id,
        details=f"week {current_wk} → {current_wk + 1}",
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=week_advanced", status_code=303
    )


# ── Lock current week's lineups without advancing ───────────────────────────


@app.post("/survivor/{league_id}/manage/lock-week")
def lock_week(league_id: int, request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)

    conn = get_db()
    conn.execute(
        adapt_sql("UPDATE survivor_lineups SET locked=1 WHERE league_id=? AND week=?"),
        (league_id, league["current_week"]),
    )
    conn.commit()
    conn.close()

    write_audit(
        actor=user["username"],
        action="LOCK_WEEK",
        league_id=league_id,
        details=f"week={league['current_week']}",
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=week_locked", status_code=303
    )


# ── Player management ────────────────────────────────────────────────────────


@app.post("/survivor/{league_id}/manage/player/add")
def manage_add_player(
    league_id: int,
    request: Request,
    name: str = Form(...),
    position: str = Form(...),
    nfl_team: str = Form(...),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    pos = position.strip().upper()
    if pos not in REQUIRED_POSITIONS:
        return RedirectResponse(
            f"/survivor/{league_id}/manage?error=bad_position", status_code=303
        )
    conn = get_db()
    # Explicit case-insensitive check -- the table's UNIQUE(league_id, name)
    # constraint is case-sensitive, so "DeVonta Smith" and "devonta smith"
    # register as two different values and the constraint alone never
    # catches this, letting the same real player get added twice under
    # different capitalization.
    existing = conn.execute(
        "SELECT id FROM survivor_players WHERE league_id=? AND LOWER(name)=LOWER(?)",
        (league_id, name.strip()),
    ).fetchone()
    if existing:
        conn.close()
        return RedirectResponse(
            f"/survivor/{league_id}/manage?error=player_exists", status_code=303
        )

    # Look up this player's stable espn_id/sleeper_id now, at add-time,
    # the same way the one-time backfill (backfill_player_ids.py) does --
    # team+name first, falling back to a name-only match only when it's
    # globally unique. Matching by name at every sync going forward is
    # exactly the failure mode this whole ID system exists to avoid, so
    # a brand new player should never be left to rely on it.
    team_norm_new = _SHARED_TEAM_MAP.get(nfl_team.strip().upper(), nfl_team.strip().upper())
    name_norm_new = _normalize_full_name(name.strip())
    espn_id = None
    sleeper_id = None
    try:
        espn_rosters = fetch_espn_team_rosters()
        team_players = espn_rosters.get(team_norm_new, {})
        team_matches = [eid for pname, eid in team_players.items() if _normalize_full_name(pname) == name_norm_new]
        if len(team_matches) == 1:
            espn_id = team_matches[0]
        else:
            global_matches = [
                eid for players in espn_rosters.values()
                for pname, eid in players.items()
                if _normalize_full_name(pname) == name_norm_new
            ]
            if len(global_matches) == 1:
                espn_id = global_matches[0]
    except Exception as e:
        print(f"[survivor] espn_id lookup failed for new player {name!r}: {e}")

    try:
        sleeper_directory = fetch_sleeper_player_directory()
        team_sids = [
            sid for sid, info in sleeper_directory.items()
            if _SHARED_TEAM_MAP.get((info.get("team") or "").upper(), (info.get("team") or "").upper()) == team_norm_new
            and _normalize_full_name(info.get("name", "")) == name_norm_new
        ]
        if len(team_sids) == 1:
            sleeper_id = team_sids[0]
        else:
            global_sids = [
                sid for sid, info in sleeper_directory.items()
                if _normalize_full_name(info.get("name", "")) == name_norm_new
            ]
            if len(global_sids) == 1:
                sleeper_id = global_sids[0]
    except Exception as e:
        print(f"[survivor] sleeper_id lookup failed for new player {name!r}: {e}")

    try:
        conn.execute(
            "INSERT INTO survivor_players (league_id, name, position, nfl_team, espn_id, sleeper_id) VALUES (?,?,?,?,?,?)",
            (league_id, name.strip(), pos, nfl_team.strip().upper(), espn_id, sleeper_id),
        )
        conn.commit()
    except Exception:
        conn.close()
        return RedirectResponse(
            f"/survivor/{league_id}/manage?error=player_exists", status_code=303
        )
    conn.close()
    write_audit(
        actor=user["username"],
        action="PLAYER_ADD",
        league_id=league_id,
        player=name.strip(),
        details=f"pos={pos} team={nfl_team.upper()}",
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=player_added", status_code=303
    )


@app.post("/survivor/{league_id}/manage/player/edit")
def manage_edit_player(
    league_id: int,
    request: Request,
    player_id: int = Form(...),
    name: str = Form(...),
    position: str = Form(...),
    nfl_team: str = Form(...),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    conn = get_db()
    conn.execute(
        adapt_sql(
            "UPDATE survivor_players SET name=?, position=?, nfl_team=? WHERE id=? AND league_id=?"
        ),
        (
            name.strip(),
            position.strip().upper(),
            nfl_team.strip().upper(),
            player_id,
            league_id,
        ),
    )
    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"],
        action="PLAYER_EDIT",
        league_id=league_id,
        player=name.strip(),
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=player_updated", status_code=303
    )


@app.post("/survivor/{league_id}/manage/player/delete")
def manage_delete_player(
    league_id: int,
    request: Request,
    player_id: int = Form(...),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    conn = get_db()
    row = conn.execute(
        "SELECT name FROM survivor_players WHERE id=? AND league_id=?",
        (player_id, league_id),
    ).fetchone()
    pname = row["name"] if row else str(player_id)
    conn.execute(
        adapt_sql("DELETE FROM survivor_lineups WHERE player_id=? AND league_id=?"),
        (player_id, league_id),
    )
    conn.execute(
        adapt_sql("DELETE FROM survivor_player_scores WHERE player_id=?"), (player_id,)
    )
    conn.execute(
        adapt_sql("DELETE FROM survivor_players WHERE id=? AND league_id=?"),
        (player_id, league_id),
    )
    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"],
        action="PLAYER_DELETE",
        league_id=league_id,
        player=pname,
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=player_deleted", status_code=303
    )


@app.post("/survivor/{league_id}/manage/team/delete")
def manage_delete_team(
    league_id: int,
    request: Request,
    team_id: int = Form(...),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    conn = get_db()
    row = conn.execute(
        "SELECT name FROM survivor_teams WHERE id=? AND league_id=?",
        (team_id, league_id),
    ).fetchone()
    tname = row["name"] if row else str(team_id)
    # Delete all lineups for the team then the team itself
    conn.execute(adapt_sql("DELETE FROM survivor_lineups WHERE team_id=?"), (team_id,))
    conn.execute(
        adapt_sql("DELETE FROM survivor_teams WHERE id=? AND league_id=?"),
        (team_id, league_id),
    )
    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"], action="TEAM_DELETE", league_id=league_id, team=tname
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=team_deleted#teams", status_code=303
    )


# ── Score entry ──────────────────────────────────────────────────────────────


@app.post("/survivor/{league_id}/manage/lineup/override")
def manage_lineup_override(
    league_id: int,
    request: Request,
    team_id: int = Form(...),
    week: int = Form(...),
    player_id: int = Form(...),
    slot: int = Form(1),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    from survivor_db import get_league_slots

    base = f"/survivor/{league_id}/manage"
    conn = get_db()
    team = conn.execute(
        "SELECT * FROM survivor_teams WHERE id=? AND league_id=?", (team_id, league_id)
    ).fetchone()
    player = conn.execute(
        "SELECT * FROM survivor_players WHERE id=? AND league_id=?", (player_id, league_id)
    ).fetchone()
    if not team or not player:
        conn.close()
        return RedirectResponse(f"{base}?error=bad_team_or_player", status_code=303)
    pos = player["position"].upper()
    max_slots = get_league_slots(league_id).get(pos, 1)
    if slot < 1 or slot > max_slots:
        conn.close()
        return RedirectResponse(f"{base}?error=bad_slot_for_{pos}", status_code=303)
    # Same player can't fill two slots in the same week
    dup = conn.execute(
        "SELECT 1 FROM survivor_lineups WHERE team_id=? AND week=? AND player_id=? "
        "AND NOT (position=? AND slot=?)",
        (team_id, week, player_id, pos, slot),
    ).fetchone()
    if dup:
        conn.close()
        return RedirectResponse(f"{base}?error=player_already_in_that_lineup", status_code=303)
    ts = datetime.now(timezone.utc).isoformat()
    conn.execute(
        adapt_sql("""
        INSERT INTO survivor_lineups
            (league_id, team_id, week, position, slot, player_id, locked, submitted_at)
        VALUES (?,?,?,?,?,?,1,?)
        ON CONFLICT(team_id, week, position, slot)
        DO UPDATE SET player_id=excluded.player_id,
                      submitted_at=excluded.submitted_at,
                      locked=1
        """),
        (league_id, team_id, week, pos, slot, player_id, ts),
    )
    conn.commit()
    conn.close()
    write_audit(
        actor=user["username"],
        action="COMMISSIONER_LINEUP_OVERRIDE",
        league_id=league_id,
        team=team["name"],
        player=player["name"],
        details=f"week={week} pos={pos} slot={slot}",
    )
    return RedirectResponse(f"{base}?msg=lineup_override_saved", status_code=303)


@app.post("/survivor/{league_id}/manage/scores/entry")
def manage_score_entry(
    league_id: int,
    request: Request,
    player_id: int = Form(...),
    week: int = Form(...),
    receptions: float = Form(0),
    receiving_yards: float = Form(0),
    rushing_yards: float = Form(0),
    return_yards: float = Form(0),
    passing_yards: float = Form(0),
    passing_tds: int = Form(0),
    other_tds: int = Form(0),
    two_pt_conversions: int = Form(0),
    pass_40_completions: int = Form(0),
    pass_td_40: int = Form(0),
    pass_td_50: int = Form(0),
    rush_td_40: int = Form(0),
    rush_td_50: int = Form(0),
    rec_td_40: int = Form(0),
    rec_td_50: int = Form(0),
    pat_made: int = Form(0),
    fg_missed: int = Form(0),
    sacks: float = Form(0),
    safeties: int = Form(0),
    forced_fumbles: int = Form(0),
    blocked_kicks: int = Form(0),
    points_allowed: str = Form(""),
    fumbles_lost: int = Form(0),
    interceptions: int = Form(0),
    return_fumbles_lost: int = Form(0),
    override_points: str = Form(""),
    override_note: str = Form(""),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)

    total_tds = passing_tds + other_tds
    points_allowed_val = int(points_allowed) if points_allowed.strip() else None
    override = float(override_points) if override_points.strip() else None
    conn = get_db()
    p_row = conn.execute(
        "SELECT name FROM survivor_players WHERE id=? AND league_id=?",
        (player_id, league_id),
    ).fetchone()
    if not p_row:
        conn.close()
        return RedirectResponse(
            f"/survivor/{league_id}/manage?error=bad_player", status_code=303
        )
    p_name = p_row["name"]

    conn.execute(
        adapt_sql(
            """
        INSERT INTO survivor_player_scores (
            player_id, week, receptions, receiving_yards, rushing_yards,
            return_yards, passing_yards, total_tds, passing_tds, other_tds,
            two_pt_conversions, pass_40_completions,
            pass_td_40, pass_td_50, rush_td_40, rush_td_50,
            rec_td_40, rec_td_50, pat_made, fg_missed,
            sacks, safeties, forced_fumbles, blocked_kicks, points_allowed,
            fumbles_lost, interceptions,
            return_fumbles_lost, override_points, override_note
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(player_id, week) DO UPDATE SET
            receptions=excluded.receptions,
            receiving_yards=excluded.receiving_yards,
            rushing_yards=excluded.rushing_yards,
            return_yards=excluded.return_yards,
            passing_yards=excluded.passing_yards,
            total_tds=excluded.total_tds,
            passing_tds=excluded.passing_tds,
            other_tds=excluded.other_tds,
            two_pt_conversions=excluded.two_pt_conversions,
            pass_40_completions=excluded.pass_40_completions,
            pass_td_40=excluded.pass_td_40, pass_td_50=excluded.pass_td_50,
            rush_td_40=excluded.rush_td_40, rush_td_50=excluded.rush_td_50,
            rec_td_40=excluded.rec_td_40, rec_td_50=excluded.rec_td_50,
            pat_made=excluded.pat_made, fg_missed=excluded.fg_missed,
            sacks=excluded.sacks, safeties=excluded.safeties,
            forced_fumbles=excluded.forced_fumbles, blocked_kicks=excluded.blocked_kicks,
            points_allowed=excluded.points_allowed,
            fumbles_lost=excluded.fumbles_lost,
            interceptions=excluded.interceptions,
            return_fumbles_lost=excluded.return_fumbles_lost,
            override_points=excluded.override_points,
            override_note=excluded.override_note
    """
        ),
        (
            player_id,
            week,
            receptions,
            receiving_yards,
            rushing_yards,
            return_yards,
            passing_yards,
            total_tds,
            passing_tds,
            other_tds,
            two_pt_conversions,
            pass_40_completions,
            pass_td_40,
            pass_td_50,
            rush_td_40,
            rush_td_50,
            rec_td_40,
            rec_td_50,
            pat_made,
            fg_missed,
            sacks,
            safeties,
            forced_fumbles,
            blocked_kicks,
            points_allowed_val,
            fumbles_lost,
            interceptions,
            return_fumbles_lost,
            override,
            override_note.strip() or None,
        ),
    )
    conn.commit()
    conn.close()

    if override is not None:
        write_audit(
            actor=user["username"],
            action="SCORE_OVERRIDE",
            league_id=league_id,
            player=p_name,
            details=f"week={week} override={override}",
        )
    else:
        write_audit(
            actor=user["username"],
            action="SCORE_ENTRY",
            league_id=league_id,
            player=p_name,
            details=f"week={week}",
        )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=score_saved", status_code=303
    )


# ── NFL Sync ─────────────────────────────────────────────────────────────────


@app.post("/survivor/{league_id}/manage/sync/roster")
def sync_roster(league_id: int, request: Request, overwrite: bool = Form(False)):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    try:
        result = seed_survivor_players(league_id, overwrite=overwrite)
        msg = f"sync_ok_{result.get('added', 0)}"
        write_audit(
            actor=user["username"],
            action="ROSTER_SYNC",
            league_id=league_id,
            details=f"added={result.get('added',0)}",
        )
    except Exception as e:
        msg = "sync_error"
        write_audit(
            actor=user["username"],
            action="ROSTER_SYNC_ERROR",
            league_id=league_id,
            details=str(e),
        )
    return RedirectResponse(f"/survivor/{league_id}/manage?msg={msg}", status_code=303)


@app.post("/survivor/{league_id}/manage/sync/schedule")
def sync_schedule_now(league_id: int, request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)
    try:
        if league.get("season_type") == "preseason":
            # The regular-season seeder pulls from nfl.import_schedules(),
            # which only has regular/postseason games — calling it for a
            # preseason league would silently overwrite correct preseason
            # kickoff times with real-season dates for any team sharing a
            # (week, team) key, exactly as happened here (a Saints Week 2
            # game got overwritten with a September date, making the
            # system think that game hadn't happened yet weeks after it
            # actually had).
            from seed_preseason import seed_preseason_schedule
            result = seed_preseason_schedule(league_id, overwrite=True)
        else:
            result = seed_game_schedule(league_id, league["season"])
        msg = f"schedule_sync_ok_{result.get('added', 0)}"
        write_audit(
            actor=user["username"],
            action="SCHEDULE_SYNC",
            league_id=league_id,
            details=f"added={result.get('added',0)} skipped={result.get('skipped',0)}",
        )
    except Exception as e:
        msg = "schedule_sync_error"
        write_audit(
            actor=user["username"],
            action="SCHEDULE_SYNC_ERROR",
            league_id=league_id,
            details=str(e),
        )
    return RedirectResponse(f"/survivor/{league_id}/manage?msg={msg}", status_code=303)


@app.post("/survivor/{league_id}/manage/sync/week")
def sync_scores_now(league_id: int, request: Request, week: int = Form(...)):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)

    conn = get_db()
    players = conn.execute(
        "SELECT id FROM survivor_players WHERE league_id=?", (league_id,)
    ).fetchall()
    conn.close()
    player_ids = [p["id"] for p in players]

    # Pull scores from main game's player_scores table if it's available
    updated = 0
    main_db_path = os.environ.get("DB_PATH", "data/fantasy.db")
    if os.path.exists(main_db_path):
        import sqlite3 as _s

        mconn = _s.connect(main_db_path)
        mconn.row_factory = _s.Row

        conn = get_db()
        for spid in player_ids:
            # Find matching player by name in the main DB
            srow = conn.execute(
                "SELECT name FROM survivor_players WHERE id=?", (spid,)
            ).fetchone()
            if not srow:
                continue
            mrow = mconn.execute(
                "SELECT ps.* FROM player_scores ps "
                "JOIN players p ON ps.player_id=p.id "
                "WHERE p.name=? AND ps.week=?",
                (srow["name"], week),
            ).fetchone()
            if not mrow:
                continue
            conn.execute(
                adapt_sql(
                    """
                INSERT INTO survivor_player_scores (
                    player_id, week, receptions, receiving_yards, rushing_yards,
                    return_yards, passing_yards, total_tds, passing_tds, other_tds,
                    two_pt_conversions, pass_40_completions,
                    pass_td_40, pass_td_50, rush_td_40, rush_td_50,
                    rec_td_40, rec_td_50, pat_made, fg_missed,
                    sacks, safeties, forced_fumbles, blocked_kicks, points_allowed,
                    fumbles_lost, interceptions, field_goals_json, return_fumbles_lost,
                    override_points, override_note
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(player_id, week) DO UPDATE SET
                    receptions=excluded.receptions,
                    receiving_yards=excluded.receiving_yards,
                    rushing_yards=excluded.rushing_yards,
                    return_yards=excluded.return_yards,
                    passing_yards=excluded.passing_yards,
                    total_tds=excluded.total_tds,
                    passing_tds=excluded.passing_tds,
                    other_tds=excluded.other_tds,
                    two_pt_conversions=excluded.two_pt_conversions,
                    pass_40_completions=excluded.pass_40_completions,
                    pass_td_40=excluded.pass_td_40, pass_td_50=excluded.pass_td_50,
                    rush_td_40=excluded.rush_td_40, rush_td_50=excluded.rush_td_50,
                    rec_td_40=excluded.rec_td_40, rec_td_50=excluded.rec_td_50,
                    pat_made=excluded.pat_made, fg_missed=excluded.fg_missed,
                    sacks=excluded.sacks, safeties=excluded.safeties,
                    forced_fumbles=excluded.forced_fumbles, blocked_kicks=excluded.blocked_kicks,
                    points_allowed=excluded.points_allowed,
                    fumbles_lost=excluded.fumbles_lost,
                    interceptions=excluded.interceptions,
                    field_goals_json=excluded.field_goals_json,
                    return_fumbles_lost=excluded.return_fumbles_lost
            """
                ),
                (
                    spid,
                    week,
                    mrow["receptions"],
                    mrow["receiving_yards"],
                    mrow["rushing_yards"],
                    mrow["return_yards"],
                    mrow["passing_yards"],
                    mrow["total_tds"],
                    mrow["passing_tds"] if "passing_tds" in mrow.keys() else None,
                    mrow["other_tds"] if "other_tds" in mrow.keys() else None,
                    mrow["two_pt_conversions"] if "two_pt_conversions" in mrow.keys() else 0,
                    mrow["pass_40_completions"] if "pass_40_completions" in mrow.keys() else 0,
                    mrow["pass_td_40"] if "pass_td_40" in mrow.keys() else 0,
                    mrow["pass_td_50"] if "pass_td_50" in mrow.keys() else 0,
                    mrow["rush_td_40"] if "rush_td_40" in mrow.keys() else 0,
                    mrow["rush_td_50"] if "rush_td_50" in mrow.keys() else 0,
                    mrow["rec_td_40"] if "rec_td_40" in mrow.keys() else 0,
                    mrow["rec_td_50"] if "rec_td_50" in mrow.keys() else 0,
                    mrow["pat_made"] if "pat_made" in mrow.keys() else 0,
                    mrow["fg_missed"] if "fg_missed" in mrow.keys() else 0,
                    mrow["sacks"] if "sacks" in mrow.keys() else 0,
                    mrow["safeties"] if "safeties" in mrow.keys() else 0,
                    mrow["forced_fumbles"] if "forced_fumbles" in mrow.keys() else 0,
                    mrow["blocked_kicks"] if "blocked_kicks" in mrow.keys() else 0,
                    mrow["points_allowed"] if "points_allowed" in mrow.keys() else None,
                    mrow["fumbles_lost"],
                    mrow["interceptions"],
                    mrow["field_goals_json"] or "[]",
                    mrow["return_fumbles_lost"] or 0,
                    None,
                    None,
                ),
            )
            updated += 1
        conn.commit()
        conn.close()
        mconn.close()

    write_audit(
        actor=user["username"],
        action="SCORES_SYNC",
        league_id=league_id,
        details=f"week={week} updated={updated}",
    )
    return RedirectResponse(
        f"/survivor/{league_id}/manage?msg=scores_synced_{updated}", status_code=303
    )


# ──────────────────────────────────────────────────────────────────────────────
# AUDIT LOG
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/survivor/{league_id}/audit", response_class=HTMLResponse)
def audit_page(
    league_id: int,
    request: Request,
    action: str = None,
    search: str = None,
    limit: int = 200,
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    league = league_ctx(league_id, user)
    if not is_commissioner(league, user):
        raise HTTPException(status_code=403)

    conn = get_db()
    conditions = ["league_id=?"]
    params: list = [league_id]
    if action and action != "ALL":
        conditions.append("action=?")
        params.append(action)
    if search:
        conditions.append(
            "(actor LIKE ? OR team LIKE ? OR player LIKE ? OR details LIKE ?)"
        )
        s = f"%{search}%"
        params.extend([s, s, s, s])

    where = "WHERE " + " AND ".join(conditions)
    rows = conn.execute(
        f"SELECT * FROM survivor_audit_log {where} ORDER BY id DESC LIMIT ?",
        params + [limit],
    ).fetchall()
    action_types = [
        r["action"]
        for r in conn.execute(
            "SELECT DISTINCT action FROM survivor_audit_log WHERE league_id=? ORDER BY action",
            (league_id,),
        ).fetchall()
    ]
    conn.close()

    return templates.TemplateResponse(
        "audit_log.html",
        {
            "request": request,
            "user": user,
            "league": league,
            "logs": [dict(r) for r in rows],
            "action_types": action_types,
            "filter_action": action or "ALL",
            "filter_search": search or "",
            "limit": limit,
            "total": len(rows),
            "is_commissioner": True,
        },
    )


# ──────────────────────────────────────────────────────────────────────────────
# JSON API
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/api/survivor/{league_id}/used-players")
def api_used_players(league_id: int, request: Request, team_id: int = None):
    """Return list of player IDs already used by a team (across all locked weeks)."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    league_ctx(league_id, user)

    my_team = (
        get_user_team_in_league(league_id, user["id"]) if team_id is None else None
    )
    tid = team_id or (my_team["id"] if my_team else None)
    if not tid:
        raise HTTPException(status_code=400, detail="No team found")

    used_ids = get_used_player_ids_for_team(tid)
    conn = get_db()
    rows = (
        conn.execute(
            (
                "SELECT id, name, position, nfl_team FROM survivor_players "
                "WHERE id IN ({})".format(",".join("?" * len(used_ids)))
                if used_ids
                else "SELECT id, name, position, nfl_team FROM survivor_players WHERE 1=0"
            ),
            tuple(used_ids),
        ).fetchall()
        if used_ids
        else []
    )
    conn.close()
    return {"team_id": tid, "used_players": [dict(r) for r in rows]}


@app.get("/api/survivor/{league_id}/week-scores")
def api_week_scores(league_id: int, week: int, request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    league_ctx(league_id, user)
    teams = get_league_teams(league_id)
    return [{"team": t, **get_team_week_score(t["id"], week)} for t in teams]


@app.get("/api/survivor/{league_id}/lineup/{team_id}/{week}")
def api_team_lineup(league_id: int, team_id: int, week: int, request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    league_ctx(league_id, user)
    lineup = get_team_lineup(team_id, week)
    return {
        "team_id": team_id,
        "week": week,
        "lineup": lineup,
        "complete": lineup_is_complete(lineup),
        "locked": lineup_is_locked(lineup),
    }


@app.get("/api/survivor/{league_id}/available-players")
def api_available_players(league_id: int, week: int, request: Request):
    """Returns all players available (not yet used) for the requesting user's team."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    league_ctx(league_id, user)
    my_team = get_user_team_in_league(league_id, user["id"])
    if not my_team:
        raise HTTPException(status_code=404, detail="No team found")
    return get_available_players_for_team(league_id, my_team["id"], week)
