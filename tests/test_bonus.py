"""Unit tests for the Week 10 bonus picks package (app/bonus.py).

Covers: challenge draw determinism/idempotency, Leg 1 single-pick
judging incl. stint-awareness, Leg 2 strict-beats + tie, gated on
Leg 1 (2026-11-21), the gamble
(default / lock / cash-out-means-out / ride win+lose), cap 6/7,
expiry, grant consume/free, live % bounds, member popup stats,
audit formatting, and the poller rollover entry. Run with:
    python3 tests/test_bonus.py
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import audit  # noqa: E402
import bonus  # noqa: E402
import db  # noqa: E402
import scoring  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026
WEEK = 10
FUTURE_KO = "2030-11-12T20:15:00+00:00"  # far future: games never started
PAST_KO = "2020-11-12T20:15:00+00:00"    # long final: nothing left


def _con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    with open(ROOT / "schema.sql") as f:
        con.executescript(f.read())
    db._migrate(con)
    audit.ensure_table(con)
    bonus.ensure_tables(con)
    con.commit()
    return con


def _stats(**kw):
    d = {k: 0 for k in
         ("tackles", "sacks", "interceptions", "forced_fumbles",
          "fumble_recoveries", "safeties", "def_tds",
          "solo_tackles", "pass_defended")}
    d.update(kw)
    return d


def _hit_stats(kind, value):
    """A stats dict with `value` counted toward the given challenge kind.
    turnover_play is a composite -- an interception banks it; the
    solo/pass-defended kinds read their own bonus-only columns."""
    if kind == "turnover_play":
        return _stats(interceptions=value)
    if kind == "solo_tackles":
        return _stats(solo_tackles=value)
    if kind == "pass_defended":
        return _stats(pass_defended=value)
    return _stats(**{kind: value})


def _seed_base(con):
    """Members, players, Week 9-11 games (future kickoffs), and
    Weeks 1-9 game logs for hit-rate math."""
    con.execute("INSERT INTO members (id, name, pick_token, is_test) VALUES "
                "(1, 'Adam', 't-adam', 0), (2, 'Chris', 't-chris', 0), "
                "(3, 'CPU Smart', 't-smart', 1), (4, 'CPU Random', 't-rand', 1)")
    players = [
        ("A1", "Alpha One", "JAX", "LB", "LB"), ("A2", "Alpha Two", "BAL", "DB", "DB"),
        ("A3", "Alpha Three", "KC", "DL", "DL"), ("A4", "Alpha Four", "DEN", "LB", "LB"),
        ("A5", "Alpha Five", "JAX", "DB", "DB"), ("A6", "Alpha Six", "BAL", "LB", "LB"),
        ("S1", "Smart One", "JAX", "LB", "LB"), ("S2", "Smart Two", "BAL", "DB", "DB"),
        ("S3", "Smart Three", "KC", "DL", "DL"), ("S4", "Smart Four", "DEN", "LB", "LB"),
        ("S5", "Smart Five", "JAX", "DB", "DB"),
        ("C1", "Chris One", "JAX", "LB", "LB"), ("C2", "Chris Two", "BAL", "DB", "DB"),
        ("C3", "Chris Three", "KC", "DL", "DL"), ("C4", "Chris Four", "DEN", "LB", "LB"),
        ("C5", "Chris Five", "JAX", "DB", "DB"),
        ("R1", "Repl One", "KC", "LB", "LB"), ("R2", "Repl Two", "DEN", "DB", "DB"),
        ("M1", "Mate One", "JAX", "LB", "LB"), ("M2", "Mate Two", "BAL", "LB", "LB"),
    ]
    for pid, name, team, pos, grp in players:
        con.execute(
            "INSERT INTO players (player_id, name, team, position, position_group, status) "
            "VALUES (?,?,?,?,?,'ACT')", (pid, name, team, pos, grp))
    con.execute(
        "INSERT INTO games (season, week, away_team, home_team, kickoff_utc) VALUES "
        "(2026, 9, 'JAX', 'BAL', '2026-10-29T20:15:00+00:00'), "
        "(2026, 10, 'JAX', 'BAL', ?), (2026, 10, 'KC', 'DEN', ?), "
        "(2026, 11, 'KC', 'DEN', ?)",
        (FUTURE_KO, FUTURE_KO, FUTURE_KO))
    # Weeks 1-5 logs: A1 tackles 12,8,11,9,13; M1 gives every challenge
    # stat a nonzero group rate (incl. the bonus-only solo tackles +
    # passes defended, which no other seed player logs).
    for w, tkl in enumerate([12, 8, 11, 9, 13], start=1):
        _set_stats(con, "A1", w, _stats(tackles=tkl))
        _set_stats(con, "M1", w, _stats(tackles=16, sacks=3, forced_fumbles=1,
                                         interceptions=1, fumble_recoveries=1,
                                         def_tds=1, solo_tackles=8,
                                         pass_defended=1))
        _set_stats(con, "M2", w, _stats(tackles=4))
        _set_stats(con, "A2", w, _stats(tackles=6))
        _set_stats(con, "A3", w, _stats(tackles=5))
        _set_stats(con, "A4", w, _stats(tackles=7))
        _set_stats(con, "A5", w, _stats(tackles=6))
    con.commit()


def _set_stats(con, pid, week, stats):
    con.execute(
        "INSERT OR REPLACE INTO weekly_stats (player_id, season, week, tackles, "
        "sacks, interceptions, forced_fumbles, fumble_recoveries, safeties, def_tds, "
        "solo_tackles, pass_defended) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, SEASON, week, stats["tackles"], stats["sacks"],
         stats["interceptions"], stats["forced_fumbles"],
         stats["fumble_recoveries"], stats["safeties"], stats["def_tds"],
         stats["solo_tackles"], stats["pass_defended"]))


def _pick(con, mid, pid, week=WEEK, is_bonus=0):
    con.execute(
        "INSERT INTO weekly_picks (member_id, player_id, season, week, "
        "submitted_at, source, is_bonus) VALUES (?,?,?,?,'2026-11-10T12:00:00+00:00','manual',?)",
        (mid, pid, SEASON, week, is_bonus))


def _sub(con, mid, out_pid, in_pid, out_stats, in_stats, week=WEEK):
    con.execute(
        "INSERT INTO weekly_subs (member_id, season, week, out_player_id, "
        "in_player_id, subbed_at, game_label, out_stats, in_stats) "
        "VALUES (?,?,?, ?,?, '2026-11-15T18:00:00+00:00', 'Q3', ?, ?)",
        (mid, SEASON, week, out_pid, in_pid,
         json.dumps(out_stats), json.dumps(in_stats)))


def _five(con, mid, pids):
    for pid in pids:
        _pick(con, mid, pid)


def _challenge(con, week=WEEK):
    return bonus.draw_challenge(con, SEASON, week)


def _set_challenge(con, kind, threshold, label, week=WEEK):
    """Force this week's challenge row (bypasses the seeded draw) so a
    test can target one kind deterministically."""
    bonus.ensure_tables(con)
    con.execute(
        "INSERT OR REPLACE INTO bonus_challenges "
        "(season, week, kind, threshold, label, drawn_at) VALUES (?,?,?,?,?,?)",
        (SEASON, week, kind, threshold, label, "2026-11-16T00:00:00+00:00"))
    con.commit()
    return bonus.challenge_for(con, SEASON, week)


def _miss_leg1_five_tie(con, mid, pids, total_tackles=10):
    """Five picks totalling exactly 5.0 pts (10 tackles + 1 safety) that
    miss Leg 1 for EVERY challenge in the pool: max 3 tackles on any
    pick, 0 sacks, 0 solo tackles, 0 passes defended, zero FF/INT/FR/TD.
    A safety is the only scoring stat no Leg 1 challenge touches.
    total_tackles=11 -> 5.1 pts (11 tackles + 1 safety)."""
    base, rem = divmod(total_tackles, 5)
    assert base + (1 if rem else 0) <= 3, "fixture needs max 3 tackles/pick"
    dist = [base + (1 if i < rem else 0) for i in range(5)]
    for i, (pid, tkl) in enumerate(zip(pids, dist)):
        _pick(con, mid, pid)
        st = _stats(tackles=tkl)
        if i == 0:
            st["safeties"] = 1
        _set_stats(con, pid, WEEK, st)


class TestDraw(unittest.TestCase):
    def test_deterministic_across_dbs(self):
        c1, c2 = _con(), _con()
        _seed_base(c1)
        _seed_base(c2)
        a = bonus.draw_challenge(c1, SEASON, WEEK)
        b = bonus.draw_challenge(c2, SEASON, WEEK)
        self.assertEqual((a["kind"], a["threshold"]),
                         (b["kind"], b["threshold"]))

    def test_idempotent(self):
        con = _con()
        _seed_base(con)
        a = bonus.draw_challenge(con, SEASON, WEEK)
        b = bonus.draw_challenge(con, SEASON, WEEK)
        n = con.execute("SELECT COUNT(*) AS n FROM bonus_challenges").fetchone()["n"]
        self.assertEqual(n, 1)
        self.assertEqual(a["label"], b["label"])

    def test_before_week10_none(self):
        con = _con()
        _seed_base(con)
        self.assertIsNone(bonus.draw_challenge(con, SEASON, 9))
        self.assertIsNone(bonus.challenge_for(con, SEASON, 9))


class TestLeg1(unittest.TestCase):
    def test_single_pick_hit(self):
        con = _con()
        _seed_base(con)
        ch = _challenge(con)
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _set_stats(con, "A1", WEEK, _hit_stats(ch["kind"], ch["threshold"]))
        banked, name, val = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertTrue(banked)
        self.assertEqual(name, "Alpha One")
        self.assertEqual(val, ch["threshold"])

    def test_single_pick_miss(self):
        con = _con()
        _seed_base(con)
        ch = _challenge(con)
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _set_stats(con, "A1", WEEK,
                   _hit_stats(ch["kind"], max(0, ch["threshold"] - 1)))
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertFalse(banked)

    def test_stint_aware_banked_counts(self):
        """Subbed-out pick keeps its banked stint (hit); the benched
        player's later plays do not count (Chris's banked miss)."""
        con = _con()
        _seed_base(con)
        ch = _challenge(con)
        kind, thr = ch["kind"], ch["threshold"]
        # Adam: A1 banks exactly the threshold, then scores more on the
        # bench; replacement R1 scores little.
        _pick(con, 1, "A1")
        _set_stats(con, "A1", WEEK, _hit_stats(kind, thr + 3))
        _sub(con, 1, "A1", "R1", _hit_stats(kind, thr), _stats())
        _set_stats(con, "R1", WEEK, _stats(tackles=2))
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertTrue(banked)
        # Chris: C1 banks one short, finishes far over on the bench.
        _pick(con, 2, "C1")
        _set_stats(con, "C1", WEEK, _hit_stats(kind, thr + 5))
        _sub(con, 2, "C1", "R2", _hit_stats(kind, max(0, thr - 1)), _stats())
        _set_stats(con, "R2", WEEK, _stats())
        banked, _, _ = bonus.leg1_banked(con, 2, SEASON, WEEK)
        self.assertFalse(banked)


class TestLeg1Hit(unittest.TestCase):
    """leg1_hit (2026-11-21.5): the hit stint's details for the headlines
    — player id, name, counted value and stats — or None on a miss.
    leg1_banked delegates to it, so the existing TestLeg1 cases cover
    the boolean behavior."""

    def test_hit_returns_stint_details(self):
        con = _con()
        _seed_base(con)
        _set_challenge(con, "tackles", 5, "5+ tackles by one player")
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _set_stats(con, "A1", WEEK, _stats(tackles=6, sacks=1))
        hit = bonus.leg1_hit(con, 1, SEASON, WEEK)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["player_id"], "A1")
        self.assertEqual(hit["name"], "Alpha One")
        self.assertEqual(hit["value"], 6)
        self.assertEqual(hit["stats"]["tackles"], 6)

    def test_hit_none_on_miss(self):
        con = _con()
        _seed_base(con)
        _set_challenge(con, "tackles", 5, "5+ tackles by one player")
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _set_stats(con, "A1", WEEK, _stats(tackles=4))
        self.assertIsNone(bonus.leg1_hit(con, 1, SEASON, WEEK))

    def test_hit_names_turnover_stat(self):
        con = _con()
        _seed_base(con)
        _set_challenge(con, "turnover_play", 1,
                       "1+ turnover play by one player")
        _pick(con, 1, "A1")
        _set_stats(con, "A1", WEEK, _stats(interceptions=1, tackles=3))
        hit = bonus.leg1_hit(con, 1, SEASON, WEEK)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["stats"]["interceptions"], 1)


class TestJudging(unittest.TestCase):
    def _tie_fixture(self):
        con = _con()
        _seed_base(con)
        _challenge(con)
        _miss_leg1_five_tie(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _miss_leg1_five_tie(con, 3, ["S1", "S2", "S3", "S4", "S5"])
        con.commit()
        return con

    def test_leg2_tie_no_earn(self):
        con = self._tie_fixture()
        self.assertEqual(bonus.member_base_points(con, 1, SEASON, WEEK), 5.0)
        self.assertEqual(bonus.member_base_points(con, 3, SEASON, WEEK), 5.0)
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertTrue(res["judged"])
        self.assertEqual(res["grants"], 0)
        self.assertEqual(bonus.season_bonus_earned(con, 1, SEASON), 0)

    def test_leg2_locked_without_leg1(self):
        # Gate decided 2026-11-21: beating Smart pays nothing unless
        # Leg 1 was banked in the same week. Adam beats Smart 5.1-5.0
        # with no pick over any challenge threshold -- earns 0.
        con = self._tie_fixture()
        # Rebuild Adam at 5.1 (31 tackles + 1 sack) with no pick over
        # any challenge threshold; Smart stays 5.0.
        con.execute("DELETE FROM weekly_picks WHERE member_id = 1")
        con.execute("DELETE FROM weekly_stats WHERE season = ? AND week = ? "
                    "AND player_id LIKE 'A%'", (SEASON, WEEK))
        _miss_leg1_five_tie(con, 1, ["A1", "A2", "A3", "A4", "A5"], total_tackles=11)
        con.commit()
        self.assertEqual(bonus.member_base_points(con, 1, SEASON, WEEK), 5.1)
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertFalse(banked)
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(res["grants"], 0)
        grants = con.execute(
            "SELECT leg FROM bonus_grants WHERE member_id = 1").fetchall()
        self.assertEqual([g["leg"] for g in grants], [])

    def test_judge_idempotent(self):
        con = self._tie_fixture()
        bonus.judge_week(con, SEASON, WEEK)
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertFalse(res["judged"])
        self.assertEqual(res["reason"], "already judged")
        n = con.execute("SELECT COUNT(*) AS n FROM bonus_grants").fetchone()["n"]
        self.assertEqual(n, 0)

    def test_cpu_never_earns(self):
        con = self._tie_fixture()
        # Smart beats everyone and banks Leg 1 -- still earns nothing.
        ch = bonus.challenge_for(con, SEASON, WEEK)
        _set_stats(con, "S1", WEEK, _hit_stats(ch["kind"], ch["threshold"]))
        bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(bonus.season_bonus_earned(con, 3, SEASON), 0)
        self.assertEqual(bonus.season_bonus_earned(con, 4, SEASON), 0)

    def test_bonus_picks_excluded_from_legs(self):
        con = self._tie_fixture()
        # A6 is a bonus pick with 20 tackles: would bank Leg 1 and win
        # Leg 2 if it counted. It must not.
        _pick(con, 1, "A6", is_bonus=1)
        _set_stats(con, "A6", WEEK, _stats(tackles=20))
        self.assertEqual(bonus.member_base_points(con, 1, SEASON, WEEK), 5.0)
        self.assertEqual(bonus.member_bonus_points(con, 1, SEASON, WEEK), 2.0)
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertFalse(banked)
        bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(bonus.season_bonus_earned(con, 1, SEASON), 0)


def _gamble_fixture(win: bool, smart_total: float = 5.0):
    """Adam banks Leg 1 on A1 alone. win=True: Smart totals 0, so Adam is
    always ahead -- his hit scores 0-3.0 pts plus 0.4 from his other
    picks, and the solo-tackle / pass-defended hits score nothing at
    all. win=False: Smart totals 7.0, so Adam is always behind (his hit
    tops out at 3.0 + 0.4)."""
    con = _con()
    _seed_base(con)
    ch = _challenge(con)
    kind, thr = ch["kind"], ch["threshold"]
    _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
    _five(con, 3, ["S1", "S2", "S3", "S4", "S5"])
    _set_stats(con, "A1", WEEK, _hit_stats(kind, thr))
    # A2-A5: 1 tackle each (0.4 pts) -- below every challenge threshold.
    for pid in ["A2", "A3", "A4", "A5"]:
        _set_stats(con, pid, WEEK, _stats(tackles=1))
    if not win:
        for pid in ["S1", "S2", "S3", "S4", "S5"]:
            _set_stats(con, pid, WEEK, _stats(tackles=10))
        _set_stats(con, "S3", WEEK, _stats(tackles=10, sacks=1))
    con.commit()
    banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
    assert banked, f"fixture must bank Leg 1 (challenge {ch})"
    return con


class TestGamble(unittest.TestCase):
    def test_ride_win_two(self):
        con = _gamble_fixture(win=True)
        bonus.set_gamble(con, 1, SEASON, WEEK, "ride")
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(res["grants"], 2)
        legs = sorted(g["leg"] for g in con.execute(
            "SELECT leg FROM bonus_grants WHERE member_id = 1").fetchall())
        self.assertEqual(legs, ["leg1", "leg2"])

    def test_ride_lose_zero(self):
        con = _gamble_fixture(win=False, smart_total=7.0)
        bonus.set_gamble(con, 1, SEASON, WEEK, "ride")
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(res["grants"], 0)
        self.assertEqual(res["rode_lost"], 1)
        self.assertEqual(bonus.season_bonus_earned(con, 1, SEASON), 0)

    def test_cash_out_means_out(self):
        con = _gamble_fixture(win=True)
        bonus.set_gamble(con, 1, SEASON, WEEK, "cash")
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(res["grants"], 1)
        legs = [g["leg"] for g in con.execute(
            "SELECT leg FROM bonus_grants WHERE member_id = 1").fetchall()]
        self.assertEqual(legs, ["leg1"])  # no Leg 2 payout either way

    def test_default_is_cash_out(self):
        con = _gamble_fixture(win=True)
        res = bonus.judge_week(con, SEASON, WEEK)  # no gamble row at all
        self.assertEqual(res["grants"], 1)

    def test_no_leg1_beating_smart_pays_nothing(self):
        # Gate decided 2026-11-21 (supersedes the Nov 6 standalone Leg 2
        # earn): no Leg 1 banked -> beating Smart pays 0.
        con = _con()
        _seed_base(con)
        _challenge(con)
        _miss_leg1_five_tie(con, 1, ["A1", "A2", "A3", "A4", "A5"], total_tackles=11)
        _miss_leg1_five_tie(con, 3, ["S1", "S2", "S3", "S4", "S5"])
        # Adam 5.1 (11 tackles + 1 safety), Smart 5.0, no Leg 1 anywhere.
        self.assertEqual(bonus.member_base_points(con, 1, SEASON, WEEK), 5.1)
        res = bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(res["grants"], 0)
        legs = [g["leg"] for g in con.execute(
            "SELECT leg FROM bonus_grants WHERE member_id = 1").fetchall()]
        self.assertEqual(legs, [])

    def test_gamble_lock(self):
        con = _con()
        _seed_base(con)
        _challenge(con)
        from datetime import datetime, timezone
        # Last Week 10 kickoff is the far-future 2030 date.
        self.assertFalse(bonus.gamble_locked(
            con, SEASON, WEEK, now=datetime(2026, 11, 6, tzinfo=timezone.utc)))
        self.assertTrue(bonus.gamble_locked(
            con, SEASON, WEEK, now=datetime(2031, 1, 1, tzinfo=timezone.utc)))
        ok, _ = bonus.set_gamble(con, 1, SEASON, WEEK, "cash",
                                 now=datetime(2026, 11, 6, tzinfo=timezone.utc))
        self.assertTrue(ok)
        ok, reason = bonus.set_gamble(con, 1, SEASON, WEEK, "ride",
                                      now=datetime(2031, 1, 1, tzinfo=timezone.utc))
        self.assertFalse(ok)
        self.assertIn("locked", reason)


class TestProjectedNextGrants(unittest.TestCase):
    """The live dashboard preview must follow the same gate as judging:
    Leg 2 locked until Leg 1 is banked (decided 2026-11-21)."""

    def _no_leg1_beating_smart(self):
        con = _con()
        _seed_base(con)
        _challenge(con)
        _miss_leg1_five_tie(con, 1, ["A1", "A2", "A3", "A4", "A5"], total_tackles=11)
        _miss_leg1_five_tie(con, 3, ["S1", "S2", "S3", "S4", "S5"])
        con.commit()
        return con

    def test_no_leg1_beating_smart_projects_zero(self):
        con = self._no_leg1_beating_smart()
        self.assertEqual(bonus.member_base_points(con, 1, SEASON, WEEK), 5.1)
        self.assertEqual(bonus.projected_next_grants(con, 1, SEASON, WEEK), 0)

    def test_leg1_cash_default_projects_one(self):
        con = _gamble_fixture(win=True)
        self.assertEqual(bonus.projected_next_grants(con, 1, SEASON, WEEK), 1)

    def test_leg1_ride_win_projects_two(self):
        con = _gamble_fixture(win=True)
        bonus.set_gamble(con, 1, SEASON, WEEK, "ride")
        self.assertEqual(bonus.projected_next_grants(con, 1, SEASON, WEEK), 2)

    def test_leg1_ride_lose_projects_zero(self):
        con = _gamble_fixture(win=False, smart_total=7.0)
        bonus.set_gamble(con, 1, SEASON, WEEK, "ride")
        self.assertEqual(bonus.projected_next_grants(con, 1, SEASON, WEEK), 0)

    def test_bonus_status_leg2_locked_flag(self):
        con = self._no_leg1_beating_smart()
        st = bonus.bonus_status(con, 1, SEASON, WEEK)
        self.assertTrue(st["leg2"]["locked"])
        self.assertEqual(st["projected_next"], 0)
        con2 = _gamble_fixture(win=True)
        st2 = bonus.bonus_status(con2, 1, SEASON, WEEK)
        self.assertFalse(st2["leg2"]["locked"])
        self.assertEqual(st2["projected_next"], 1)


class TestCapExpiryGrants(unittest.TestCase):
    def test_cap_6_after_one_grant(self):
        con = _gamble_fixture(win=True)
        bonus.judge_week(con, SEASON, WEEK)  # default cash -> 1 grant
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 6)
        self.assertEqual(len(bonus.available_grants(con, 1, SEASON, WEEK + 1)), 1)

    def test_cap_7_after_two_grants(self):
        con = _gamble_fixture(win=True)
        bonus.set_gamble(con, 1, SEASON, WEEK, "ride")
        bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 7)

    def test_cap_5_with_none(self):
        con = _con()
        _seed_base(con)
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK), 5)

    def test_expiry_after_unused_week(self):
        con = _gamble_fixture(win=True)
        bonus.judge_week(con, SEASON, WEEK)
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 6)
        # Week 11 closes with the grant unspent -> expired.
        bonus.judge_week(con, SEASON, WEEK + 1)
        row = con.execute(
            "SELECT status FROM bonus_grants WHERE member_id = 1").fetchone()
        self.assertEqual(row["status"], "expired")
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 5)

    def test_cap_stays_7_after_spending_one_of_two(self):
        # Week 13 regression: spending one grant must not shrink the cap
        # and strand the second (2 earned, 1 spent, cap was falling 7 -> 6).
        con = _gamble_fixture(win=True)
        bonus.set_gamble(con, 1, SEASON, WEEK, "ride")
        bonus.judge_week(con, SEASON, WEEK)  # 2 grants
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 7)
        self.assertIsNotNone(bonus.consume_grant(con, 1, SEASON, WEEK + 1))
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 7)
        self.assertEqual(len(bonus.available_grants(con, 1, SEASON, WEEK + 1)), 1)
        self.assertIsNotNone(bonus.consume_grant(con, 1, SEASON, WEEK + 1))
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 7)
        # No third grant to spend, even though the cap still reads 7.
        self.assertIsNone(bonus.consume_grant(con, 1, SEASON, WEEK + 1))

    def test_consume_and_free_grant(self):
        con = _gamble_fixture(win=True)
        bonus.judge_week(con, SEASON, WEEK)
        g = bonus.consume_grant(con, 1, SEASON, WEEK + 1)
        self.assertIsNotNone(g)
        # The spent grant still holds its slot: cap stays 6, not 5.
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 6)
        rows = con.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE kind = 'bonus_used' "
            "AND member_id = 1").fetchone()["n"]
        self.assertEqual(rows, 1)
        freed = bonus.free_grant(con, 1, SEASON, WEEK + 1)
        self.assertIsNotNone(freed)
        self.assertEqual(bonus.cap_for(con, 1, SEASON, WEEK + 1), 6)
        # Spend it again, then nothing is left to spend.
        self.assertIsNotNone(bonus.consume_grant(con, 1, SEASON, WEEK + 1))
        self.assertIsNone(bonus.consume_grant(con, 1, SEASON, WEEK + 1))


class TestPercentages(unittest.TestCase):
    def test_leg1_pct_banked_is_100(self):
        con = _gamble_fixture(win=True)
        self.assertEqual(bonus.leg1_pct(con, 1, SEASON, WEEK), 100)

    def test_leg1_pct_no_remaining_is_0(self):
        con = _con()
        _seed_base(con)
        # All Week 10 games in the past -> nothing left to score.
        con.execute("UPDATE games SET kickoff_utc = ? WHERE season = ? AND week = ?",
                    (PAST_KO, SEASON, WEEK))
        _challenge(con)
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        self.assertEqual(bonus.leg1_pct(con, 1, SEASON, WEEK), 0)

    def test_leg1_pct_mixed_between_0_and_100(self):
        con = _con()
        _seed_base(con)
        # Fixed challenge (not the seeded draw): A1's sack rate is 0 but
        # the LB group rate is nonzero, so the blended % lands inside.
        _set_challenge(con, "sacks", 1, "1+ sack by one player")
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        pct = bonus.leg1_pct(con, 1, SEASON, WEEK)
        self.assertGreater(pct, 0)
        self.assertLess(pct, 100)

    def test_leg1_pct_sure_thing_is_100(self):
        con = _con()
        _seed_base(con)
        # Z1 hits every challenge threshold in every logged game, and is
        # the only LB in this DB, so player + group rates are both 1.0.
        con.execute(
            "INSERT INTO players (player_id, name, team, position, position_group, status) "
            "VALUES ('Z1', 'Sure Thing', 'JAX', 'LB', 'LB', 'ACT')")
        for w in range(1, 6):
            _set_stats(con, "Z1", w, _stats(tackles=16, sacks=3, forced_fumbles=1,
                                             interceptions=1, fumble_recoveries=1,
                                             def_tds=1, solo_tackles=8,
                                             pass_defended=2))
        con.commit()
        # Remove other LBs' logs so the group rate is Z1-only.
        con.execute("DELETE FROM weekly_stats WHERE player_id IN "
                    "('A1','M1','M2','A4','S1','S4','C1','C4')")
        _challenge(con)
        _pick(con, 1, "Z1")
        self.assertEqual(bonus.leg1_pct(con, 1, SEASON, WEEK), 100)

    def test_leg2_pct_direction(self):
        ahead = _gamble_fixture(win=True)
        self.assertGreater(bonus.leg2_pct(ahead, 1, SEASON, WEEK), 50)
        behind = _gamble_fixture(win=False, smart_total=7.0)
        self.assertLess(bonus.leg2_pct(behind, 1, SEASON, WEEK), 50)


class TestMemberStatsAndAudit(unittest.TestCase):
    def test_member_bonus_stats(self):
        con = _gamble_fixture(win=True)
        # A successful sub: A5 (0 pts) out, R1 in with a sack (+2.0).
        _sub(con, 1, "A5", "R1", _stats(), _stats())
        _set_stats(con, "R1", WEEK, _stats(sacks=1))
        bonus.judge_week(con, SEASON, WEEK)
        st = bonus.member_bonus_stats(con, 1, SEASON, WEEK)
        self.assertEqual(st["bonus_earned"], 1)
        self.assertEqual(st["subs_used"], 1)
        self.assertEqual(st["sub_success"], 1)
        self.assertEqual(st["sub_success_rate"], 100)
        self.assertEqual(st["best_week"], WEEK)
        w10 = st["weeks"][WEEK - 1]
        self.assertEqual(w10["bonus_earned"], 1)
        self.assertGreater(w10["points"], 0)

    def test_audit_format_bonus(self):
        ev = {"kind": "bonus_earned", "cause": "week_close", "player_id": None,
              "member_id": 1, "stat_key": None, "old_value": None,
              "new_value": None, "points_delta": 2.0, "source_feed": "system",
              "actor": "poller",
              "detail": {"leg1": True, "leg2": True, "gamble": "ride",
                         "grants": 2, "usable_week": 11},
              "created_at": "2026-11-10T12:00:00+00:00"}
        f = audit.format_event(ev)
        self.assertEqual(f["tag"], "BONUS")
        self.assertIn("Leg 1 + Leg 2", f["text"])
        self.assertIn("2 bonus picks", f["text"])
        ev2 = dict(ev, kind="bonus_used",
                   detail={"grant_id": 1, "leg": "leg1", "earned_week": 10})
        self.assertEqual(audit.format_event(ev2)["text"], "Bonus pick used")
        ev3 = dict(ev, kind="bonus_used", detail={"freed": True})
        self.assertIn("freed", audit.format_event(ev3)["text"])

    def test_audit_format_bonus_leg2_locked(self):
        # Beat Smart without Leg 1: the audit line must say why 0 was
        # earned, not read as "Bonus earned: Leg 2".
        ev = {"kind": "bonus_earned", "cause": "week_close", "player_id": None,
              "member_id": 1, "stat_key": None, "old_value": None,
              "new_value": None, "points_delta": 0.0, "source_feed": "system",
              "actor": "poller",
              "detail": {"leg1": False, "leg2": True, "gamble": "cash",
                         "grants": 0, "usable_week": 11},
              "created_at": "2026-11-10T12:00:00+00:00"}
        f = audit.format_event(ev)
        self.assertEqual(f["tag"], "BONUS")
        self.assertIn("Leg 1 not banked", f["text"])
        self.assertIn("0 bonus picks", f["text"])

    def test_judging_writes_bonus_earned_audit_rows(self):
        con = _gamble_fixture(win=True)
        bonus.judge_week(con, SEASON, WEEK)
        n = con.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE kind = 'bonus_earned'"
            ).fetchone()["n"]
        self.assertEqual(n, 1)

    def test_maybe_rollover_draws_challenge(self):
        con = _con()
        _seed_base(con)
        out = bonus.maybe_rollover(con, SEASON)
        self.assertIn("challenge W10", out)
        self.assertIsNotNone(bonus.challenge_for(con, SEASON, WEEK))


class TestNewPool(unittest.TestCase):
    """Week 11 Leg 1 pool (2026-11-16): six challenges, all clearing
    ~60% for a 5-pick lineup from the top of the board."""

    EXPECTED_POOL = [
        ("tackles", 5, "5+ tackles by one player"),
        ("turnover_play", 1, "1+ turnover play by one player"),
        ("sacks", 1, "1+ sack by one player"),
        ("solo_tackles", 4, "4+ solo tackles by one player"),
        ("pass_defended", 1, "1+ pass defended by one player"),
        ("tackles", 4, "4+ tackles by one player"),
    ]

    def test_pool_is_exactly_the_new_six(self):
        self.assertEqual(bonus.CHALLENGES, self.EXPECTED_POOL)

    def test_each_new_kind_banks(self):
        for kind, thr, label in self.EXPECTED_POOL:
            con = _con()
            _seed_base(con)
            _set_challenge(con, kind, thr, label)
            _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
            _set_stats(con, "A1", WEEK, _hit_stats(kind, thr))
            banked, name, val = bonus.leg1_banked(con, 1, SEASON, WEEK)
            self.assertTrue(banked, f"{label} should bank")
            self.assertEqual(name, "Alpha One")
            self.assertEqual(val, thr)

    def test_turnover_play_each_route(self):
        for route in ("interceptions", "forced_fumbles", "fumble_recoveries"):
            con = _con()
            _seed_base(con)
            _set_challenge(con, "turnover_play", 1,
                           "1+ turnover play by one player")
            _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
            _set_stats(con, "A1", WEEK, _stats(**{route: 1}))
            banked, _, val = bonus.leg1_banked(con, 1, SEASON, WEEK)
            self.assertTrue(banked, f"turnover via {route} should bank")
            self.assertEqual(val, 1)
        # Zero across all three routes: no bank.
        con = _con()
        _seed_base(con)
        _set_challenge(con, "turnover_play", 1,
                       "1+ turnover play by one player")
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _set_stats(con, "A1", WEEK, _stats(tackles=9))
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertFalse(banked)

    def test_bonus_only_columns_bank_and_score_zero(self):
        # solo_tackles and pass_defended bank from the new weekly_stats
        # columns while scoring no points (2 tackles = 0.2, nothing else).
        for kind, thr, label, kw in [
                ("solo_tackles", 4, "4+ solo tackles by one player",
                 {"solo_tackles": 4}),
                ("pass_defended", 1, "1+ pass defended by one player",
                 {"pass_defended": 1})]:
            con = _con()
            _seed_base(con)
            _set_challenge(con, kind, thr, label)
            _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
            _set_stats(con, "A1", WEEK, _stats(tackles=2, **kw))
            banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
            self.assertTrue(banked, f"{label} should bank")
            self.assertEqual(bonus.member_base_points(con, 1, SEASON, WEEK), 0.2)

    def test_points_unchanged_by_bonus_stats(self):
        """Solo tackles + passes defended score nothing: a 5-tackle,
        1-sack line is 2.5 pts with or without them, while the stint
        stats dict still carries them for Leg 1 judging."""
        con = _con()
        _seed_base(con)
        _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
        _set_stats(con, "A1", WEEK,
                   _stats(tackles=5, sacks=1, solo_tackles=10, pass_defended=5))
        total, _ = scoring.member_week_points(con, 1, SEASON, WEEK)
        self.assertEqual(total, 2.5)
        st = [s for s in scoring.member_week_stints(con, 1, SEASON, WEEK)
              if s["player_id"] == "A1"][0]
        self.assertEqual(st["stats"]["solo_tackles"], 10)
        self.assertEqual(st["stats"]["pass_defended"], 5)
        self.assertEqual(st["points"], 2.5)

    def test_stint_aware_new_kind(self):
        # A1 banks 4 solo tackles, is subbed out, then piles on 6 more on
        # the bench: the banked stint still counts.
        con = _con()
        _seed_base(con)
        _set_challenge(con, "solo_tackles", 4, "4+ solo tackles by one player")
        _pick(con, 1, "A1")
        _set_stats(con, "A1", WEEK, _stats(solo_tackles=10, tackles=3))
        _sub(con, 1, "A1", "R1", _stats(solo_tackles=4), _stats())
        _set_stats(con, "R1", WEEK, _stats(tackles=1))
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertTrue(banked)
        # A1 banks only 2, is subbed out; R1 entered with 6 solo tackles
        # already and finishes at 7: only 1 counts from entry -- no bank.
        con = _con()
        _seed_base(con)
        _set_challenge(con, "solo_tackles", 4, "4+ solo tackles by one player")
        _pick(con, 1, "A1")
        _set_stats(con, "A1", WEEK, _stats(solo_tackles=2))
        _sub(con, 1, "A1", "R1", _stats(solo_tackles=2), _stats(solo_tackles=6))
        _set_stats(con, "R1", WEEK, _stats(solo_tackles=7))
        banked, _, _ = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertFalse(banked)
        # Same setup, but R1 enters clean and finishes at 5: the
        # replacement's own stint banks it.
        con = _con()
        _seed_base(con)
        _set_challenge(con, "solo_tackles", 4, "4+ solo tackles by one player")
        _pick(con, 1, "A1")
        _set_stats(con, "A1", WEEK, _stats(solo_tackles=2))
        _sub(con, 1, "A1", "R1", _stats(solo_tackles=2), _stats())
        _set_stats(con, "R1", WEEK, _stats(solo_tackles=5))
        banked, name, val = bonus.leg1_banked(con, 1, SEASON, WEEK)
        self.assertTrue(banked)
        self.assertEqual(name, "Repl One")
        self.assertEqual(val, 5)

    def test_leg1_pct_nonzero_for_each_new_kind(self):
        # The old STAT_KEYS guard would have returned 0 for the new
        # kinds; each must now come back a real estimate.
        for kind, thr, label in self.EXPECTED_POOL:
            con = _con()
            _seed_base(con)
            _set_challenge(con, kind, thr, label)
            _five(con, 1, ["A1", "A2", "A3", "A4", "A5"])
            pct = bonus.leg1_pct(con, 1, SEASON, WEEK)
            self.assertGreater(pct, 0, f"{label} pct should be non-zero")

    def test_migrate_adds_bonus_columns(self):
        """A DB built from the pre-Week-11 schema gains solo_tackles /
        pass_defended on both stats tables via _migrate."""
        old = (ROOT / "schema.sql").read_text()
        stripped = old.replace(
            "  solo_tackles    REAL NOT NULL DEFAULT 0,  -- Leg 1 bonus only; scores 0 pts\n", "")
        stripped = stripped.replace(
            "  pass_defended   REAL NOT NULL DEFAULT 0,  -- Leg 1 bonus only; scores 0 pts\n", "")
        stripped = stripped.replace(
            "  solo_tackles    REAL NOT NULL DEFAULT 0,  -- Tank01 cannot supply; stays 0 live\n", "")
        stripped = stripped.replace(
            "  pass_defended   REAL NOT NULL DEFAULT 0,  -- Tank01 cannot supply; stays 0 live\n", "")
        self.assertNotEqual(stripped, old)  # the strip removed lines
        self.assertNotIn("solo_tackles", stripped)
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript(stripped)
        db._migrate(con)
        for table in ("weekly_stats", "live_stats"):
            cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            self.assertIn("solo_tackles", cols)
            self.assertIn("pass_defended", cols)
        con.close()


if __name__ == "__main__":
    unittest.main()
