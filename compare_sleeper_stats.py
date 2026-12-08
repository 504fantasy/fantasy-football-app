"""
Compare the points the database currently holds for a week (ESPN-sourced)
against points computed from Sleeper's actual stats, player by player.
Read-only: writes nothing. Usage:  ./venv/bin/python3 compare_sleeper_stats.py 12
"""
import json
import os
import sqlite3
import sys

import nfl_sync
from scoring import calculate_fantasy_points, resolve_scoring_settings

week = int(sys.argv[1]) if len(sys.argv) > 1 else 12
league_id = int(sys.argv[2]) if len(sys.argv) > 2 else 11
season = 2026

conn = sqlite3.connect(os.environ.get("SURVIVOR_DB_PATH", "data/survivor.db"))
conn.row_factory = sqlite3.Row
settings = resolve_scoring_settings(None)
lg = conn.execute("SELECT scoring_settings FROM survivor_leagues WHERE id=?", (league_id,)).fetchone()
if lg and lg["scoring_settings"]:
    settings = resolve_scoring_settings(json.loads(lg["scoring_settings"]))

data = nfl_sync.fetch_sleeper_week_stats(season, week)

STAT_COLS = ["receptions", "receiving_yards", "rushing_yards", "return_yards", "passing_yards",
             "total_tds", "passing_tds", "other_tds", "fumbles_lost", "interceptions",
             "two_pt_conversions", "pass_40_completions", "pass_td_40", "pass_td_50",
             "rush_td_40", "rush_td_50", "rec_td_40", "rec_td_50", "pat_made", "fg_missed",
             "sacks", "safeties", "forced_fumbles", "blocked_kicks", "points_allowed",
             "return_fumbles_lost"]


def pts(pos, d):
    stats = {c: (d.get(c) or 0) for c in STAT_COLS}
    stats["points_allowed"] = d.get("points_allowed")
    try:
        stats["field_goals_made"] = json.loads(d.get("field_goals_json") or "[]")
    except Exception:
        stats["field_goals_made"] = []
    return calculate_fantasy_points({"pos": pos, "multiplier": None}, stats, settings)


rows = conn.execute(
    "SELECT p.id, p.name, p.position, p.nfl_team, p.sleeper_id, ps.* "
    "FROM survivor_players p JOIN survivor_player_scores ps ON ps.player_id=p.id AND ps.week=? "
    "WHERE p.league_id=?", (week, league_id)).fetchall()

compared = same = 0
diffs = []
for r in rows:
    r = dict(r)
    if r["position"] == "DST":
        team = (r["nfl_team"] or "").upper()
        st = data.get(team)
        sl = nfl_sync.sleeper_dst_stats_to_row(st) if st else None
    else:
        st = data.get(str(r["sleeper_id"])) if r["sleeper_id"] else None
        sl = nfl_sync.sleeper_player_stats_to_row(st) if st else None
    if not sl:
        continue
    db_pts = pts(r["position"], r)
    sl_pts = pts(r["position"], sl)
    compared += 1
    if abs(db_pts - sl_pts) < 0.05:
        same += 1
    else:
        diffs.append((abs(db_pts - sl_pts), r["name"], r["position"], db_pts, sl_pts))

print(f"Week {week}: compared {compared} players, {same} match within 0.05 pts, {len(diffs)} differ")
for d in sorted(diffs, reverse=True)[:40]:
    print(f"  {d[1]:28s} {d[2]:3s} database={d[3]:7.2f}  sleeper={d[4]:7.2f}  diff={d[0]:.2f}")
