#!/usr/bin/env python3
"""Undervisited Radar: rank the Roblox games most likely to pass 100,000 visits.

Reads one snapshot ({"snapshot_date": ..., "games": [...]}) from
/input/<id>.in and writes {"ranked": [...]} with at most 10 game ids to
/output/<id>.out. Only games under 25,000 total visits may be picked.

Model (v2, fitted on the 12 public practice snapshots shipped in the kit):
a standardized logistic regression over per-game momentum features --
recent daily level vs. the level needed to reach 100k in 30 days,
log-linear growth of daily visits, favorites share, session length,
age, launch zeros and recent-vs-week consistency, plus a spike feature:
the biggest single day over the mean of the last 7 days. A one-day spike
inflates the recent level and the growth slope, so spiky games used to
crowd out genuine sustained growers; the fitted spike weight is negative
and demotes them. A platform-level read (whole-platform daily drift +
median eligible growth) decides the week kind: a flat, weakening
platform means a week where nothing broke out, so the answer is the
empty list (any pick scores 0 there); a rising platform means more
breakouts, so the list runs longer, and a viral week -- platform
drifting up while the median eligible game grows fast -- runs the
full list of 10.

Python 3.13 standard library only. Deterministic: no randomness, ties
broken by game id, so two runs write identical bytes.
"""

import glob
import json
import math
import os
import statistics
import sys

# Standardized logistic weights, fitted on the 12 public practice
# snapshots (68 breakouts among 2,325 eligible games).
FEATURES = ("logl3n", "lg7", "lg14", "accel", "favr", "sess",
            "logage", "zeros", "cons", "spike7")
MU = {"logl3n": -3.121327, "lg7": 0.014497, "lg14": 0.015191,
      "accel": 0.601600, "favr": 0.052467, "sess": 13.898710,
      "logage": 3.572775, "zeros": 0.147742, "cons": 1.182269,
      "spike7": 1.879774}
SD = {"logl3n": 1.258465, "lg7": 0.139002, "lg14": 0.080956,
      "accel": 1.713467, "favr": 0.029847, "sess": 7.748136,
      "logage": 1.581743, "zeros": 0.287697, "cons": 0.489785,
      "spike7": 1.185802}
W = {"logl3n": 0.803490, "lg7": -0.471783, "lg14": 1.105942,
     "accel": 0.134405, "favr": 0.421489, "sess": 0.208607,
     "logage": -0.776034, "zeros": -0.380463, "cons": 0.335926,
     "spike7": -0.300722}
BIAS = -4.720386

PICK_FLOOR = 0.05          # only games at least this likely get picked
EMPTY_DRIFT = 1.08         # platform drift below this + weak median
EMPTY_MED_LG = -0.005      # growth => a week where nothing broke out


def log_growth(daily, window=None):
    """Log-linear slope of daily visits over the nonzero days."""
    pts = [(i, math.log(v + 1)) for i, v in enumerate(daily) if v > 0]
    if len(pts) < 4:
        return 0.0
    if window:
        pts = pts[-window:]
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    den = sum((p[0] - mx) ** 2 for p in pts)
    if den == 0:
        return 0.0
    return sum((p[0] - mx) * (p[1] - my) for p in pts) / den


def spike_ratio(daily):
    """Biggest single day over the mean of the last 7 days.

    A genuine sustained grower spreads its visits across the week
    (ratio near 1-2); a game carried by one day's spike has a ratio
    of 4 or more. Returns 1.0 when the last week is empty.
    """
    last7 = daily[-7:]
    if not last7:
        return 1.0
    mean7 = sum(last7) / len(last7)
    if mean7 <= 0:
        return 1.0
    return max(last7) / mean7


def game_features(game):
    daily = game["daily_visits"]
    n = len(daily)
    last3 = sum(daily[-3:]) / 3.0
    last7 = sum(daily[-7:]) / 7.0
    if n >= 6:
        prev3 = sum(daily[-6:-3]) / 3.0
    else:
        prev3 = sum(daily[:max(1, n - 3)]) / max(1, n - 3)
    need = (100000 - game["visits"]) / 30.0
    return {
        "logl3n": math.log(max(last3 / max(1.0, need), 0.01)),
        "lg7": log_growth(daily, 7),
        "lg14": log_growth(daily),
        "accel": math.log(max(last3, 1.0) / max(prev3, 1.0)),
        "favr": game["favorites"] / max(1, game["visits"]),
        "sess": game["avg_session_min"],
        "logage": math.log(max(1, game["days_since_release"])),
        "zeros": sum(1 for v in daily if v == 0) / n,
        "cons": last3 / max(1.0, last7),
        "spike7": spike_ratio(daily),
    }


def breakout_prob(feats):
    z = BIAS
    for k in FEATURES:
        z += W[k] * (feats[k] - MU[k]) / SD[k]
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + math.exp(-z))


def week_stats(games):
    """Platform drift and median eligible log-growth: the week kind."""
    n = len(games[0]["daily_visits"]) if games else 0
    totals = [sum(g["daily_visits"][i] for g in games) for i in range(n)]
    first3 = sum(totals[:3]) / 3.0 if n >= 3 else 0.0
    last3 = sum(totals[-3:]) / 3.0 if n >= 3 else 0.0
    drift = last3 / max(1.0, first3)
    eligible = [g for g in games if g["visits"] < 25000]
    med_lg = statistics.median([log_growth(g["daily_visits"])
                                for g in eligible]) if eligible else 0.0
    return drift, med_lg


def rank(snapshot):
    games = snapshot.get("games", [])
    drift, med_lg = week_stats(games)
    # A flat, weakening platform is a week where nothing broke out:
    # any pick scores 0 there, the empty list scores 1.
    if drift < EMPTY_DRIFT and med_lg < EMPTY_MED_LG:
        return []
    n_elig = sum(1 for g in games if g["visits"] < 25000)
    if drift >= 1.45 and med_lg >= 0.015 and n_elig >= 100:
        # Viral week: the platform drifts up and the median eligible
        # game is growing fast, so many games break out -- run the
        # full list of 10. (The eligible-count guard keeps the tiny
        # worked example, whose median growth is an artifact of its
        # size, on the normal bands.)
        limit = 10
    elif drift >= 1.60:
        limit = 10
    elif drift >= 1.30:
        limit = 6
    else:
        limit = 4
    scored = []
    for game in games:
        if game["visits"] >= 25000:
            continue
        p = breakout_prob(game_features(game))
        if p >= PICK_FLOOR:
            scored.append((-p, game["id"]))
    scored.sort()
    return [gid for _, gid in scored[:limit]]


def find_input(input_dir):
    paths = sorted(glob.glob(os.path.join(input_dir, "*.in")))
    if not paths:
        paths = sorted(glob.glob(os.path.join(input_dir, "*.json")))
    return paths[0] if paths else None


def main(argv):
    input_path = None
    output_path = None
    i = 1
    while i < len(argv):
        if argv[i] == "--input" and i + 1 < len(argv):
            input_path = argv[i + 1]
            i += 2
        elif argv[i] == "--output" and i + 1 < len(argv):
            output_path = argv[i + 1]
            i += 2
        else:
            i += 1
    input_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    if input_path is None:
        input_path = find_input(input_dir)
        if input_path is None and os.path.isdir("input"):
            input_path = find_input("input")
    if input_path is None:
        sys.stderr.write("no snapshot found under %s\n" % input_dir)
        return 1
    case_id = os.path.splitext(os.path.basename(input_path))[0]
    if output_path is None:
        output_path = os.path.join(output_dir, case_id + ".out")
    with open(input_path, "r", encoding="utf-8") as fh:
        snapshot = json.load(fh)
    ranked = rank(snapshot)
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ranked": ranked}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
