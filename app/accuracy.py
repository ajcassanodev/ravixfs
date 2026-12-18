"""Projection accuracy backtest (Adam, Dec 18, 2026).

For each completed week, recompute the projection as it would have
read before that week (per-game averages through the prior week, with
the matchup adjustment) and compare to actual points scored.
"""
try:
    from . import matchup, scoring
except ImportError:  # pragma: no cover
    import matchup, scoring


def _actual_points(con, season, week, cfg):
    rows = con.execute(
        "SELECT player_id, tackles, sacks, interceptions, forced_fumbles, "
        "fumble_recoveries, safeties, def_tds FROM weekly_stats "
        "WHERE season = ? AND week = ?", (season, week)).fetchall()
    out = {}
    for r in rows:
        out[r["player_id"]] = (
            (r["tackles"] or 0) * cfg.get("tackles", 0)
            + (r["sacks"] or 0) * cfg.get("sacks", 0)
            + (r["interceptions"] or 0) * cfg.get("interceptions", 0)
            + (r["forced_fumbles"] or 0) * cfg.get("forced_fumbles", 0)
            + (r["fumble_recoveries"] or 0) * cfg.get("fumble_recoveries", 0)
            + (r["safeties"] or 0) * cfg.get("safeties", 0)
            + (r["def_tds"] or 0) * cfg.get("def_tds", 0))
    return out


def _spearman(pairs):
    """Rank correlation between Adj projection and actual points."""
    n = len(pairs)
    if n < 10:
        return None
    def ranks(values):
        order = sorted(range(n), key=lambda i: values[i])
        out = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and values[order[j + 1]] == values[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1
            for k in range(i, j + 1):
                out[order[k]] = avg
            i = j + 1
        return out
    rx = ranks([(r["adj_pts"] if r.get("adj_pts") is not None else r["proj_pts"]) for r, _ in pairs])
    ry = ranks([a for _, a in pairs])
    mx = sum(rx) / n; my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) *
           sum((b - my) ** 2 for b in ry)) ** 0.5
    return num / den if den else None


def backtest(con, season, through_week):
    """Accuracy summary over completed weeks 2..through_week, or None."""
    if through_week < 2:
        return None
    cfg = scoring.scoring_map(con)
    weeks = []
    for w in range(2, through_week + 1):
        rows = scoring.projections(con, season, w - 1)
        if not rows:
            continue
        matchup.annotate_rows(con, season, w, w - 1, rows, cfg)
        actual = _actual_points(con, season, w, cfg)
        pairs = [(r, actual[r["player_id"]]) for r in rows
                 if r["player_id"] in actual]
        if len(pairs) < 25:
            continue
        mae_proj = sum(abs(r["proj_pts"] - a) for r, a in pairs) / len(pairs)
        mae_adj = sum(abs((r["adj_pts"] if r.get("adj_pts") is not None else r["proj_pts"]) - a)
                      for r, a in pairs) / len(pairs)
        proj_top = {p[0]["player_id"] for p in sorted(
            pairs, key=lambda p: -(p[0]["adj_pts"] if p[0].get("adj_pts") is not None else p[0]["proj_pts"]))[:25]}
        actual_top = {p[0]["player_id"] for p in sorted(
            pairs, key=lambda p: -p[1])[:25]}
        within1 = sum(1 for r, a in pairs
                      if abs((r["adj_pts"] if r.get("adj_pts") is not None else r["proj_pts"]) - a) <= 1.0)
        weeks.append({"week": w, "mae_proj": mae_proj, "mae_adj": mae_adj,
                      "within1_rate": within1 / len(pairs),
                      "rank_corr": _spearman(pairs),
                      "hit_rate": len(proj_top & actual_top) / 25.0,
                      "n": len(pairs)})
    if not weeks:
        return None
    recent = weeks[-4:]
    avg_miss = sum(x["mae_adj"] for x in recent) / len(recent)
    mae_proj_all = sum(x["mae_proj"] for x in weeks) / len(weeks)
    mae_adj_all = sum(x["mae_adj"] for x in weeks) / len(weeks)
    adj_gain = (100.0 * (mae_proj_all - mae_adj_all) / mae_proj_all
                if mae_proj_all else 0.0)
    hit_rate = sum(x["hit_rate"] for x in weeks) / len(weeks)
    sharpest = min(weeks, key=lambda x: x["mae_adj"])
    max_mae = max(x["mae_adj"] for x in weeks) or 1.0
    for x in weeks:
        x["bar_pct"] = round(100.0 * x["mae_adj"] / max_mae)
        x["mae_adj_r"] = round(x["mae_adj"], 1)
    accuracy_pct = round(
        100.0 * sum(x["within1_rate"] for x in recent) / len(recent))
    return {
        "weeks": weeks, "avg_miss": round(avg_miss, 1),
        "accuracy_pct": accuracy_pct,
        "rank_corr": (round(sum(x["rank_corr"] for x in recent
                                if x["rank_corr"] is not None) /
                            max(1, sum(1 for x in recent
                                       if x["rank_corr"] is not None)), 2)
                      if any(x["rank_corr"] is not None for x in recent)
                      else None),
        "adj_gain": round(adj_gain), "hit_rate": round(100 * hit_rate),
        "hit_count": round(25 * hit_rate),
        "sharpest_week": sharpest["week"],
        "sharpest_miss": round(sharpest["mae_adj"], 1),
        "range_lo": round(3.0 - avg_miss, 1),
        "range_hi": round(3.0 + avg_miss, 1),
    }
