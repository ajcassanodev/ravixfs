"""The Recap writer: facts in, one paragraph out (2026-12-12).

The dashboard recap card shows one paragraph of sports-wire prose per
closed kickoff window, personalized to the signed-in member. This
module is the writer seam: `write_recap(facts)` takes a plain,
JSON-serializable facts dict assembled in app/main.py (window results,
leaderboard as of the window's end, the member's picks and Leg 1
status, what's still to play, season standing for finals) and returns
the paragraph.

There is no LLM API key on the server yet, so v1 is a grounded
composition engine: beats (window story, leaderboard, personal, Leg 1,
what's left / season wrap) assembled from the facts with seeded
phrasing variety, so consecutive windows don't read identically but
the same window always reads the same on refresh. Every number in the
prose comes from the facts dict; the writer invents nothing. When an
LLM key lands, `write_recap` can send the same facts to a model and
fall back to `compose_recap` on any failure — storage and surfaces
don't change.

Voice: confident sports-wire, Ravix brand. No hype clichés, no
exclamation marks. Three to five sentences.
"""
import random


def write_recap(facts: dict) -> str:
    """Facts in, paragraph out. The pluggable writer interface."""
    return compose_recap(facts)


# ---------------------------------------------------------------- helpers

def _pts(x) -> str:
    return f"{float(x or 0):.1f}"


def _join(names) -> str:
    """'A' / 'A and B' / 'A, B and C'."""
    names = [n for n in names if n]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + f" and {names[-1]}"


def _ordinal(n) -> str:
    n = int(n)
    if 10 <= n % 100 <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def _who(entry) -> str:
    """'You' for the signed-in member, first name for everyone else."""
    return "You" if entry and entry.get("is_me") else (
        entry["first"] if entry else "")


def _who_obj(entry) -> str:
    """Object form: 'you' / first name ('clear of you')."""
    return "you" if entry and entry.get("is_me") else (
        entry["first"] if entry else "")


def _owners_phrase(player) -> str:
    """'for you' / 'for you and Chris' / 'for Chris and Chad'."""
    names = (["you"] if player.get("mine") else []) + list(
        player.get("owners_first") or [])
    return f"for {_join(names)}" if names else ""


def _select(beats, fallbacks):
    """Pick the paragraph's sentences from (priority, sentence) beats
    given in narrative order: at most five (lowest priority number
    wins), at least three (fallback beats pad a quiet paragraph)."""
    indexed = [(p, i, s) for i, (p, s) in enumerate(beats) if s]
    if len(indexed) > 5:
        indexed = sorted(indexed, key=lambda t: t[0])[:5]
        indexed.sort(key=lambda t: t[1])  # back to narrative order
    out = [s for _p, _i, s in indexed]
    for fb in fallbacks:
        if len(out) >= 3:
            break
        if fb and fb not in out:
            out.append(fb)
    return out[:5]


# ------------------------------------------------------------------- beats

def _window_story(facts, rng):
    """Sentence 1: the window's top picked player, or a quiet window."""
    top = facts.get("top_player")
    subj = facts["window_subj"]
    adv = facts["window_adv"]
    if not top:
        return rng.choice([
            f"{subj} came and went without a point from any pick.",
            f"No pick scored {adv}.",
        ])
    owners = _owners_phrase(top)
    if top["pts"] >= 2.0:
        return rng.choice([
            f"{top['name']} headlined {facts['window_name']} with "
            f"{top['phrase']} — {_pts(top['pts'])} points {owners}.",
            f"{subj} belonged to {top['name']}: {top['phrase']} and "
            f"{_pts(top['pts'])} points {owners}.",
            f"The window's big line came from {top['name']} — "
            f"{top['phrase']}, {_pts(top['pts'])} points {owners}.",
        ])
    return rng.choice([
        f"{subj} was a quiet one — {top['name']}'s {top['phrase']} "
        f"({_pts(top['pts'])} points) was the best return any pick managed.",
        f"Points were scarce {adv}: {top['name']} led the way with "
        f"{top['phrase']} and {_pts(top['pts'])} points.",
        f"{top['name']} topped a low-scoring window with {top['phrase']} "
        f"({_pts(top['pts'])} points).",
    ])


def _leaderboard(facts, rng):
    """Sentence 2: what the window did to the week's lead. Tie rule:
    a tied top never reads as a sole lead."""
    leader = facts.get("leader")
    if not leader:
        return None
    runner = facts.get("runner")
    tied = facts.get("tied") or []
    if len(tied) >= 2:
        names = _join(["You" if t.get("is_me") else t["first"]
                       for t in tied])
        return rng.choice([
            f"{names} are tied on top at {_pts(leader['points'])} points.",
            f"Dead heat at the top — {names} level on "
            f"{_pts(leader['points'])} points.",
        ])
    who = _who(leader)
    verb_lead = "lead" if leader.get("is_me") else "leads"
    before = facts.get("before_leaders") or []
    margin = facts.get("margin") or 0.0
    if not runner:
        return rng.choice([
            f"{who} {verb_lead} the week at {_pts(leader['points'])} points.",
            f"{who} set{'s' if not leader.get('is_me') else ''} the pace "
            f"at {_pts(leader['points'])} points.",
        ])
    clear = (f"{_pts(margin)} clear of {_who_obj(runner)}"
             if margin > 0 else f"level with {_who_obj(runner)}")
    if not before:
        return rng.choice([
            f"{who} {verb_lead} early on {_pts(leader['points'])} points, "
            f"{clear}.",
            f"{who} set{'s' if not leader.get('is_me') else ''} the early "
            f"pace at {_pts(leader['points'])} points.",
        ])
    if len(before) >= 2:
        return rng.choice([
            f"{who} break{'s' if not leader.get('is_me') else ''} the tie "
            f"and {verb_lead} on {_pts(leader['points'])} points.",
            f"The tie at the top is broken — {who} {verb_lead} at "
            f"{_pts(leader['points'])}, {clear}.",
        ])
    if before[0]["name"] != leader["name"]:
        return rng.choice([
            f"{who} take{'s' if not leader.get('is_me') else ''} the lead "
            f"at {_pts(leader['points'])} points, {clear}.",
            f"The lead changes hands — {who} {verb_lead} on "
            f"{_pts(leader['points'])}, {clear}.",
        ])
    if leader.get("window_gain", 0) > 0:
        return rng.choice([
            f"{who} stretch{'es' if not leader.get('is_me') else ''} the "
            f"lead to {_pts(margin)} points ({_pts(leader['points'])}).",
            f"{who} {verb_lead} on {_pts(leader['points'])} points, "
            f"{clear}.",
        ])
    return rng.choice([
        f"{who} still {verb_lead} on {_pts(leader['points'])} points, "
        f"{clear}.",
        f"No change at the top — {who} {verb_lead} at "
        f"{_pts(leader['points'])}, {clear}.",
    ])


def _personal(facts, rng):
    """Sentence 3: the member's own window, when it adds something the
    first two beats didn't already say."""
    me = facts["me"]
    top = facts.get("top_player")
    best = me.get("my_best_window_pick")
    if best and not (top and top.get("mine")
                     and top["name"] == best["name"]):
        return rng.choice([
            f"Your best return came from {best['name']} — "
            f"{best['phrase']}, {_pts(best['pts'])} points.",
            f"{best['name']} carried your window with {best['phrase']} "
            f"({_pts(best['pts'])} points).",
        ])
    if me.get("pick_count", 0) == 0:
        return "You have no picks in this week yet."
    if me.get("window_gain", 0) == 0 and me.get("had_window_pick"):
        return rng.choice([
            f"Nothing came back for you {facts['window_adv']}.",
            f"Your picks got nothing out of {facts['window_adv']}.",
        ])
    if me.get("week_points", 0) > 0 and me.get("week_rank", 1) > 1:
        tied = "tied for " if me.get("tied_rank") else ""
        return rng.choice([
            f"You sit {tied}{_ordinal(me['week_rank'])} on "
            f"{_pts(me['week_points'])} points.",
            f"That leaves you {tied}{_ordinal(me['week_rank'])} at "
            f"{_pts(me['week_points'])} points.",
        ])
    return None


def _leg1_beat(facts, rng):
    """Leg 1: who banked it in this window, and where yours stands.
    Returns (sentence, my_open) — my_open tells the closing beat the
    challenge is still live for the member."""
    leg1 = facts.get("leg1")
    if not leg1:
        return None, False
    window_bankers = leg1.get("window_bankers") or []
    mine_here = [b for b in window_bankers if b.get("is_me")]
    others_here = [b for b in window_bankers if not b.get("is_me")]
    if mine_here:
        b = mine_here[0]
        base = rng.choice([
            f"Your Leg 1 is banked — {b['hit_phrase']}.",
            f"Leg 1 is in the bank for you: {b['hit_phrase']}.",
        ])
        if others_here:
            # Clause, not a second sentence — the paragraph caps at five.
            base = (base[:-1] + f", and "
                    f"{_join([o['first'] for o in others_here])} "
                    f"banked it too.")
        return base, False
    if leg1.get("my_banked"):
        hit = leg1.get("my_hit_player")
        tail = f" ({hit})" if hit else ""
        if others_here:
            return (f"{_join([o['first'] for o in others_here])} banked "
                    f"Leg 1 {facts['window_adv']}; yours was already "
                    f"in{tail}."), False
        return f"Your Leg 1 is already banked{tail}.", False
    if others_here:
        return (f"{_join([o['first'] for o in others_here])} banked "
                f"Leg 1 {facts['window_adv']}; yours is still open."), True
    if not leg1.get("week_bankers"):
        return rng.choice([
            f"Nobody has banked Leg 1 yet — {leg1['short']} is still "
            f"out there.",
            f"Leg 1 is still unclaimed: {leg1['short']} has not landed "
            f"for anyone.",
        ]), True
    return "Leg 1 is still open for you.", True


def _smart_beat(facts, rng):
    """Leg 2 vs CPU Smart, only once the member's Leg 1 is banked
    (the gate: no Leg 1, beating Smart pays nothing)."""
    leg1 = facts.get("leg1")
    smart = facts.get("smart")
    if not leg1 or not leg1.get("my_banked") or not smart:
        return None
    mine, theirs = smart["my_base"], smart["smart_base"]
    if facts.get("is_final"):
        if mine > theirs:
            return rng.choice([
                f"Leg 2 goes your way — your base five {_pts(mine)} to "
                f"CPU Smart's {_pts(theirs)}.",
                f"You beat CPU Smart on base picks, {_pts(mine)} to "
                f"{_pts(theirs)}, so Leg 2 pays.",
            ])
        if mine == theirs:
            return (f"Leg 2 ends level with CPU Smart at {_pts(mine)} — "
                    f"a tie pays nothing.")
        return rng.choice([
            f"Leg 2 slips away: CPU Smart's base five {_pts(theirs)} to "
            f"your {_pts(mine)}.",
            f"CPU Smart takes Leg 2, {_pts(theirs)} to {_pts(mine)} on "
            f"base picks.",
        ])
    if mine > theirs:
        return (f"Leg 2 is live — your base five lead CPU Smart "
                f"{_pts(mine)} to {_pts(theirs)}.")
    if mine == theirs:
        return (f"Leg 2 is level with CPU Smart at {_pts(mine)} on "
                f"base picks.")
    return (f"Leg 2 needs a comeback — CPU Smart leads your base five "
            f"{_pts(theirs)} to {_pts(mine)}.")


def _remaining_beat(facts, rng, leg1_open):
    """Closing beat for a live week: the member's picks still to play,
    merged with the Leg 1 chase when the challenge is still open."""
    me = facts["me"]
    groups = me.get("remaining") or []
    if not groups:
        return None
    base_names = me.get("remaining_base_names") or []
    bonus_names = me.get("remaining_bonus_names") or []
    if leg1_open and base_names:
        when = groups[0]["when"] if len(groups) == 1 else None
        names = _join(base_names)
        if when:
            s = rng.choice([
                f"Leg 1 rides on {names} {when}.",
                f"Your chase runs through {names} {when}.",
                f"It now rides on {names} {when}.",
            ])
        else:
            s = rng.choice([
                f"Leg 1 rides on {names}, still to play.",
                f"Your chase runs through {names}.",
                f"It now rides on {names}.",
            ])
        if bonus_names:
            s = s[:-1] + f", with {_join(bonus_names)} as bonus picks."
        return s
    if len(groups) == 1:
        g = groups[0]
        names = _join(g["names"])
        verb = "goes" if len(g["names"]) == 1 else "go"
        return rng.choice([
            f"Still to come for you: {names} {g['when']}.",
            f"{names} {verb} {g['when']}.",
        ])
    parts = [f"{_join(g['names'])} {g['when']}" for g in groups]
    return rng.choice([
        f"Still to come for you: {'; '.join(parts)}.",
        f"Your week runs through {groups[-1]['when']} — "
        f"{'; '.join(parts)}.",
    ])


def _fallbacks(facts, rng):
    """Beats that only fire to reach three sentences."""
    out = []
    second = facts.get("second_player")
    if second and second["pts"] > 0:
        out.append(
            f"{second['name']} was next best with {second['phrase']} "
            f"({_pts(second['pts'])} points) {_owners_phrase(second)}.")
    scorers, members = facts.get("scorers"), facts.get("members")
    if scorers and members and scorers < members:
        out.append(f"{scorers} of {members} members scored "
                   f"{facts['window_adv']}.")
    me = facts["me"]
    if me.get("season_rank"):
        out.append(
            f"You hold {_ordinal(me['season_rank'])} in the season "
            f"standings on {_pts(me['season_total'])} points.")
    return out


# -------------------------------------------------------------- paragraphs

def _window_sentences(facts, rng):
    leg1_sentence, leg1_open = _leg1_beat(facts, rng)
    # Narrative order; priority decides what survives the 5-sentence
    # cap (the personal beat goes first — the strip and MY PICKS card
    # already carry those numbers).
    beats = [
        (1, _window_story(facts, rng)),
        (2, _leaderboard(facts, rng)),
        (6, _personal(facts, rng)),
        (3, leg1_sentence),
        (5, _smart_beat(facts, rng)),
        (4, _remaining_beat(facts, rng, leg1_open)),
    ]
    return _select(beats, _fallbacks(facts, rng))


def _final_sentences(facts, rng):
    week = facts["week"]
    leader = facts.get("leader")
    runner = facts.get("runner")
    tied = facts.get("tied") or []
    me = facts["me"]
    beats = []

    # The result.
    if leader and leader["points"] == 0:
        beats.append((1, rng.choice([
            f"Week {week} ends scoreless — no pick returned a point.",
            f"Nobody scored in Week {week}; the week closes at zero "
            f"across the board.",
        ])))
    elif len(tied) >= 2:
        names = _join(["You" if t.get("is_me") else t["first"]
                       for t in tied])
        beats.append((1, rng.choice([
            f"Week {week} ends in a dead heat — {names} level at "
            f"{_pts(leader['points'])} points.",
            f"{names} finish Week {week} tied on top at "
            f"{_pts(leader['points'])} points.",
        ])))
    elif leader:
        who = _who(leader)
        margin = facts.get("margin") or 0.0
        tail = (f", {_pts(margin)} clear of {_who_obj(runner)}"
                if runner and margin > 0 else "")
        if leader.get("is_me"):
            beats.append((1, rng.choice([
                f"You take Week {week} with {_pts(leader['points'])} "
                f"points{tail}.",
                f"Week {week} is yours — {_pts(leader['points'])} "
                f"points{tail}.",
            ])))
        else:
            beats.append((1, rng.choice([
                f"{who} takes Week {week} at {_pts(leader['points'])} "
                f"points{tail}.",
                f"Week {week} goes to {who} on "
                f"{_pts(leader['points'])} points{tail}.",
            ])))

    # The finale's big line, or the member's best pick of the week.
    top = facts.get("top_player")
    best_week = me.get("my_best_week_pick")
    if top and top["pts"] >= 1.0:
        beats.append((5, rng.choice([
            f"{top['name']}'s {top['phrase']} ({_pts(top['pts'])} "
            f"points) headlined the finale {_owners_phrase(top)}.",
            f"The finale's big line came from {top['name']} — "
            f"{top['phrase']}, {_pts(top['pts'])} points "
            f"{_owners_phrase(top)}.",
        ])))
    elif best_week:
        beats.append((5,
            f"Your best pick was {best_week['name']} — "
            f"{best_week['phrase']}, {_pts(best_week['pts'])} points."))

    # The member's week, when the result beat didn't cover it.
    if leader and not leader.get("is_me") and me.get("pick_count", 0) > 0:
        tied_rank = "tied for " if me.get("tied_rank") else ""
        beats.append((4, rng.choice([
            f"You finish {tied_rank}{_ordinal(me['week_rank'])} on "
            f"{_pts(me['week_points'])} points.",
            f"Your week lands at {_pts(me['week_points'])} points, "
            f"{tied_rank}{_ordinal(me['week_rank'])}.",
        ])))
    elif me.get("pick_count", 0) == 0:
        beats.append((4, "You had no picks in this week."))

    # Leg 1 / Leg 2.
    leg1 = facts.get("leg1")
    if leg1:
        bankers = leg1.get("week_bankers") or []
        others = [b for b in bankers if not b.get("is_me")]
        if leg1.get("my_banked"):
            smart = _smart_beat(facts, rng)
            if smart:
                beats.append((3, smart))
            else:
                beats.append((3, "Your Leg 1 was banked."))
            if others:
                beats.append((6,
                    f"{_join([b['first'] for b in others])} banked "
                    f"Leg 1 too."))
        elif others:
            beats.append((3,
                f"{_join([b['first'] for b in others])} banked "
                f"Leg 1; yours went unbanked."))
        else:
            beats.append((3, rng.choice([
                f"Leg 1 went unbanked across the league — "
                f"{leg1['short']} never landed.",
                "Nobody banked Leg 1 this week.",
            ])))

    # Season wrap.
    season = facts.get("season")
    if season:
        if season.get("is_leader"):
            if season.get("chaser_first") and season.get("lead_margin"):
                beats.append((2, rng.choice([
                    f"You hold the season lead at "
                    f"{_pts(season['my_total'])} points, "
                    f"{_pts(season['lead_margin'])} clear of "
                    f"{season['chaser_first']}.",
                    f"The season standings still run through you: "
                    f"{_pts(season['my_total'])} points, "
                    f"{_pts(season['lead_margin'])} ahead of "
                    f"{season['chaser_first']}.",
                ])))
            else:
                beats.append((2,
                    f"You hold the season lead at "
                    f"{_pts(season['my_total'])} points."))
        else:
            beats.append((2, rng.choice([
                f"You sit {_ordinal(season['my_rank'])} in the season "
                f"standings on {_pts(season['my_total'])}, "
                f"{_pts(season['gap'])} behind "
                f"{season['leader_first']}.",
                f"The season table has you "
                f"{_ordinal(season['my_rank'])} at "
                f"{_pts(season['my_total'])} points, "
                f"{_pts(season['gap'])} off {season['leader_first']}'s "
                f"lead.",
            ])))

    return _select(beats, _fallbacks(facts, rng))


def compose_recap(facts: dict) -> str:
    """The v1 composition engine. Deterministic per facts['seed']."""
    rng = random.Random(facts.get("seed") or "recap")
    if facts.get("is_final"):
        sentences = _final_sentences(facts, rng)
    else:
        sentences = _window_sentences(facts, rng)
    return " ".join(sentences)
