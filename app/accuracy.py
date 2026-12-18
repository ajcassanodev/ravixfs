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



def _snap_factors(con, season, week, strength=0.5, min_move=0.0):
    """player_id -> snap-share scale factor as of before `week`.

    Recent-3-weeks defensive snap share vs season share, half-weight,
    capped 0.5-1.5. Empty when no snap data stored yet.
    """
    try:
        rows = con.execute(
            "SELECT player_id, week, defense_pct FROM player_snaps "
            "WHERE season = ? AND week < ?", (season, week)).fetchall()
    except Exception:
        return {}
    by = {}
    for pid, wk, pct in rows:
        by.setdefault(pid, []).append((wk, pct or 0.0))
    out = {}
    for pid, vals in by.items():
        vals.sort()
        season_avg = sum(v for _, v in vals) / len(vals)
        recent = [v for wk, v in vals if wk >= week - 3]
        if not recent or season_avg <= 0.05:
            continue
        ratio = (sum(recent) / len(recent)) / season_avg
        if abs(ratio - 1.0) < min_move:
            continue
        out[pid] = max(0.4, min(1.8, 1.0 + strength * (ratio - 1.0)))
    return out



def _recency_proj(con, season, week, cfg):
    """player_id -> recency-weighted avg points before `week`.

    Last 3 weeks count double. Same scoring table as projections.
    """
    rows = con.execute(
        "SELECT player_id, week, tackles, sacks, interceptions, "
        "forced_fumbles, fumble_recoveries, safeties, def_tds "
        "FROM weekly_stats WHERE season = ? AND week < ?",
        (season, week)).fetchall()
    acc = {}
    for r in rows:
        pts = ((r[2] or 0) * cfg.get("tackles", 0)
               + (r[3] or 0) * cfg.get("sacks", 0)
               + (r[4] or 0) * cfg.get("interceptions", 0)
               + (r[5] or 0) * cfg.get("forced_fumbles", 0)
               + (r[6] or 0) * cfg.get("fumble_recoveries", 0)
               + (r[7] or 0) * cfg.get("safeties", 0)
               + (r[8] or 0) * cfg.get("def_tds", 0))
        wgt = 2.0 if r[1] >= week - 3 else 1.0
        a = acc.setdefault(r[0], [0.0, 0.0])
        a[0] += pts * wgt; a[1] += wgt
    return {pid: v[0] / v[1] for pid, v in acc.items() if v[1]}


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
        factors = _snap_factors(con, season, w)
        snap_pairs = [({"adj_pts": (r["adj_pts"] if r.get("adj_pts") is not None
                                    else r["proj_pts"]) *
                        factors.get(r["player_id"], 1.0)}, a)
                      for r, a in pairs] if factors else []
        mae_snap = (sum(abs(r["adj_pts"] - a) for r, a in snap_pairs)
                    / len(snap_pairs)) if snap_pairs else None
        variants = {}
        def _variant(name, proj_map):
            vp = [({"adj_pts": proj_map(r)}, a) for r, a in pairs]
            variants[name] = {
                "mae": sum(abs(r["adj_pts"] - a) for r, a in vp) / len(vp),
                "rank_corr": _spearman(vp)}
        base = lambda r: (r["adj_pts"] if r.get("adj_pts") is not None
                          else r["proj_pts"])
        for name, kw in (("snap_full", dict(strength=1.0)),
                         ("snap_big", dict(strength=1.0, min_move=0.35))):
            f = _snap_factors(con, season, w, **kw)
            if f:
                _variant(name, lambda r, f=f: base(r) * f.get(r["player_id"], 1.0))
        rec = _recency_proj(con, season, w, cfg)
        if rec:
            _variant("recency",
                     lambda r: rec.get(r["player_id"], base(r)))
        weeks.append({"week": w, "mae_proj": mae_proj, "mae_adj": mae_adj,
                      "mae_snap": mae_snap,
                      "rank_corr_snap": _spearman(snap_pairs)
                      if snap_pairs else None,
                      "variants": variants,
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
    snap_weeks = [x for x in weeks if x.get("mae_snap") is not None]
    snap_gain = None
    rank_corr_snap = None
    if snap_weeks:
        m_adj = sum(x["mae_adj"] for x in snap_weeks) / len(snap_weeks)
        m_snap = sum(x["mae_snap"] for x in snap_weeks) / len(snap_weeks)
        snap_gain = round(100.0 * (m_adj - m_snap) / m_adj, 1) if m_adj else 0.0
        rc = [x["rank_corr_snap"] for x in snap_weeks[-4:]
              if x["rank_corr_snap"] is not None]
        rank_corr_snap = round(sum(rc) / len(rc), 2) if rc else None
    variant_summary = []
    labels = {"snap_full": "Snap full strength",
              "snap_big": "Snap big moves only",
              "recency": "Recency (last 3 count double)"}
    for name, label in labels.items():
        vw = [x for x in weeks if name in x.get("variants", {})]
        if not vw:
            continue
        m_adj = sum(x["mae_adj"] for x in vw) / len(vw)
        m_var = sum(x["variants"][name]["mae"] for x in vw) / len(vw)
        rc = [x["variants"][name]["rank_corr"] for x in vw[-4:]
              if x["variants"][name]["rank_corr"] is not None]
        variant_summary.append({
            "name": name, "label": label,
            "gain": round(100.0 * (m_adj - m_var) / m_adj, 1) if m_adj else 0.0,
            "rank_corr": round(sum(rc) / len(rc), 2) if rc else None})
    return {
        "weeks": weeks, "avg_miss": round(avg_miss, 1),
        "variants": variant_summary,
        "snap_gain": snap_gain, "rank_corr_snap": rank_corr_snap,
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
