"""
Restore exact per-kick field goal distances from a database backup taken
before the Sleeper re-sync (which stored estimated per-kick distances).
Only copies a kicker's distances when the backup has the same number of
kicks and the same total yardage as the current row -- so scoring is never
changed. DRY RUN by default; pass --apply to write.

Usage: ./venv/bin/python3 restore_fg_distances.py data/survivor.db.bak-XXXX [--apply]
"""
import json
import os
import sqlite3
import sys

if len(sys.argv) < 2:
    sys.exit(__doc__)
backup_path = sys.argv[1]
apply = "--apply" in sys.argv

cur = sqlite3.connect(os.environ.get("SURVIVOR_DB_PATH", "data/survivor.db"))
cur.row_factory = sqlite3.Row
bak = sqlite3.connect(backup_path)
bak.row_factory = sqlite3.Row

rows = cur.execute(
    "SELECT ps.player_id, ps.week, ps.field_goals_json, p.name "
    "FROM survivor_player_scores ps JOIN survivor_players p ON p.id=ps.player_id "
    "WHERE p.position='K' AND ps.field_goals_json IS NOT NULL AND ps.field_goals_json NOT IN ('', '[]')"
).fetchall()

restored = same = skipped = 0
for r in rows:
    old = bak.execute(
        "SELECT field_goals_json FROM survivor_player_scores WHERE player_id=? AND week=?",
        (r["player_id"], r["week"]),
    ).fetchone()
    try:
        new_list = json.loads(r["field_goals_json"])
        old_list = json.loads(old["field_goals_json"]) if old and old["field_goals_json"] else []
    except Exception:
        skipped += 1
        continue
    new_d = [float(x.get("distance", 0)) for x in new_list]
    old_d = [float(x.get("distance", 0)) for x in old_list]
    if not old_d or len(old_d) != len(new_d) or abs(sum(old_d) - sum(new_d)) > 0.51:
        skipped += 1          # backup disagrees with Sleeper's total: keep current
        continue
    if sorted(old_d) == sorted(new_d):
        same += 1
        continue
    if len(old_d) >= 3 and len(set(sorted(old_d)[:-1])) == 1 and len(set(old_d)) > 1:
        skipped += 1          # backup itself holds the old placeholder pattern
        continue
    print(f"  week {r['week']:>2} {r['name']:24s} {[int(x) for x in sorted(new_d)]} -> {[int(x) for x in sorted(old_d)]}")
    restored += 1
    if apply:
        cur.execute(
            "UPDATE survivor_player_scores SET field_goals_json=? WHERE player_id=? AND week=?",
            (old["field_goals_json"], r["player_id"], r["week"]),
        )
if apply:
    cur.commit()
print(f"\n{'RESTORED' if apply else 'WOULD RESTORE'}: {restored} | already identical: {same} | left as-is: {skipped}")
if not apply:
    print("Dry run -- nothing written. Re-run with --apply to write.")
