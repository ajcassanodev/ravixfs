"""Recap analytics: Monte Carlo win chances (Adam, Dec 16, 2026).

Simulates the rest of the pick week thousands of times. Banked points
are fixed; each not-yet-started pick draws a score around its Adj
projection with defensive-player variance (tackle floor, sack/turnover
spikes — a normal draw with sd growing in the projection, clamped at
zero, is a serviceable approximation at this scale). A player picked
by several members draws once per simulation, so shared picks move
together. Outputs per member: chance to win the week, chance to beat
Vix, projected total, projected finish. A model estimate, labeled as
such wherever it renders.
"""
import random

SIMS = 4000


def _draw(rng, proj):
    sd = 0.85 + 0.55 * max(proj, 0.0)
    return max(0.0, rng.gauss(proj, sd))


def simulate(members, vix_name="Vix", sims=SIMS, seed=20261216):
    """members: [{name, banked, remaining: [(player_id, adj_proj)]}].

    Returns {name: {win_pct, beat_vix_pct, proj_total, proj_rank,
    field}} with percentages as whole numbers. Deterministic for a
    given input (fixed seed), so the 60s dashboard poll is stable.
    """
    if not members:
        return {}
    rng = random.Random(seed)
    wins = {m["name"]: 0.0 for m in members}
    beat_vix = {m["name"]: 0.0 for m in members}
    proj_total = {}
    for m in members:
        proj_total[m["name"]] = round(
            m["banked"] + sum(p for _pid, p in m["remaining"]), 1)
    ranked = sorted(members, key=lambda m: -proj_total[m["name"]])
    proj_rank = {m["name"]: i + 1 for i, m in enumerate(ranked)}
    for _ in range(sims):
        drawn = {}
        totals = {}
        for m in members:
            total = m["banked"]
            for pid, proj in m["remaining"]:
                if pid not in drawn:
                    drawn[pid] = _draw(rng, proj)
                total += drawn[pid]
            totals[m["name"]] = total
        best = max(totals.values())
        leaders = [n for n, t in totals.items() if t == best]
        for n in leaders:
            wins[n] += 1.0 / len(leaders)
        vix_total = totals.get(vix_name)
        if vix_total is not None:
            for n, t in totals.items():
                if t > vix_total:
                    beat_vix[n] += 1.0
                elif t == vix_total and n != vix_name:
                    beat_vix[n] += 0.5
    return {
        m["name"]: {
            "win_pct": round(100 * wins[m["name"]] / sims),
            "beat_vix_pct": (None if m["name"] == vix_name else
                             round(100 * beat_vix[m["name"]] / sims)),
            "proj_total": proj_total[m["name"]],
            "proj_rank": proj_rank[m["name"]],
            "field": len(members),
        }
        for m in members
    }
