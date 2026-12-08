"""
READ-ONLY impact report. For each week, compares every fantasy team's weekly
total as currently stored (ESPN-sourced) against the total they would have if
the week were re-synced from Sleeper (adds missed players and return yards).
Writes nothing. Usage:  ./venv/bin/python3 rescore_impact_report.py [first_week] [last_week]
"""
import json
import os
import sqlite3
import sys

import nfl_sync
from scoring import calculate_fantasy_points, resolve_scoring_settings

first = int(sys.argv[1]) if len(sys.argv) > 1 else 1
last = int(sys.argv[2]) if len(sys.argv) > 2 else 12
league_id, season = 11, 2026

conn = sqlite3.connect(os.environ.get("SURVIVOR_DB_PATH", "data/survivor.db"))
conn.row_factory = sqlite3.Row
settings = resolve_scoring_settings(None)
lg = conn.execute("SELECT scoring_settings FROM survivor_leagues WHERE id=?", (league_id,)).fetchone()
if lg and lg["scoring_settings"]:
    settings = resolve_scoring_settings(json.loads(lg["scoring_settings"]))

COLS = ["receptions", "receiving_yards", "rushing_yards", "return_yards", "passing_yards",
        "total_tds", "passing_tds", "other_tds", "fumbles_lost", "interceptions",
        "two_pt_conversions", "pass_40_completions", "pass_td_40", "pass_td_50",
        "rush_td_40", "rush_td_50", "rec_td_40", "rec_td_50", "pat_made", "fg_missed",
        "sacks", "safeties", "forced_fumbles", "blocked_kicks", "return_fumbles_lost"]


def pts(pos, d):
    s = {c: (d.get(c) or 0) for c in COLS}
    s["points_allowed"] = d.get("points_allowed")
    try:
        s["field_goals_made"] = json.loads(d.get("field_goals_json") or "[]")
    except Exception:
        s["field_goals_made"] = []
    return calculate_fantasy_points({"pos": pos, "multiplier": None}, s, settings)


teams = {t["id"]: t["name"] for t in conn.execute("SELECT id, name FROM survivor_teams WHERE league_id=?", (league_id,))}
changed_weeks = 0
for week in range(first, last + 1):
    data = nfl_sync.fetch_sleeper_week_stats(season, week)
    rows = conn.execute(
        "SELECT sl.team_id, sl.position AS slot_pos, p.position, p.nfl_team, p.sleeper_id, ps.* "
        "FROM survivor_lineups sl JOIN survivor_players p ON p.id=sl.player_id "
        "LEFT JOIN survivor_player_scores ps ON ps.player_id=p.id AND ps.week=sl.week "
        "WHERE sl.league_id=? AND sl.week=?", (league_id, week)).fetchall()
    now, new = {}, {}
    for r in rows:
        r = dict(r)
        pos = (r["slot_pos"] or r["position"]).upper()
        cur = pts(pos, r) if r.get("override_points") is None else float(r["override_points"])
        alt = cur
        if r.get("override_points") is None:
            if r["position"] == "DST":
                st = data.get((r["nfl_team"] or "").upper())
                if st:
                    alt = pts(pos, nfl_sync.sleeper_dst_stats_to_row(st))
            elif r["sleeper_id"] and data.get(str(r["sleeper_id"])):
                alt = pts(pos, nfl_sync.sleeper_player_stats_to_row(data[str(r["sleeper_id"])]))
        now[r["team_id"]] = now.get(r["team_id"], 0) + cur
        new[r["team_id"]] = new.get(r["team_id"], 0) + alt
    if not now:
        continue
    rank_now = sorted(now, key=lambda t: now[t])      # lowest first
    rank_new = sorted(new, key=lambda t: new[t])
    moved = [t for t in now if abs(now[t] - new[t]) >= 0.05]
    order_changes = rank_now != rank_new
    if order_changes:
        changed_weeks += 1
    print(f"\n=== Week {week}: {len(moved)} of {len(now)} teams change; ranking order {'CHANGES' if order_changes else 'unchanged'} ===")
    print("  Highest 3 now:     ", ", ".join(f"{teams.get(t, t)} {now[t]:.1f}" for t in reversed(rank_now[-3:])))
    print("  Highest 3 re-scored:", ", ".join(f"{teams.get(t, t)} {new[t]:.1f}" for t in reversed(rank_new[-3:])))
    if rank_now[-1] != rank_new[-1]:
        print("  *** WEEK'S HIGH SCORER WOULD CHANGE ***")
    print("  Lowest 3 now:      ", ", ".join(f"{teams.get(t, t)} {now[t]:.1f}" for t in rank_now[:3]))
    print("  Lowest 3 re-scored:", ", ".join(f"{teams.get(t, t)} {new[t]:.1f}" for t in rank_new[:3]))
    if order_changes:
        for t in sorted(moved, key=lambda t: abs(new[t] - now[t]), reverse=True)[:8]:
            print(f"    {teams.get(t, t):22s} {now[t]:7.1f} -> {new[t]:7.1f}  ({new[t]-now[t]:+.1f})")
print(f"\nWeeks whose team ranking would change: {changed_weeks} of {last-first+1}")
