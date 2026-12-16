"""The Recap writer: facts in, one paragraph out (2026-12-12).

The dashboard recap card shows one paragraph of sports-wire prose per
closed kickoff window, personalized to the signed-in member. This
module is the writer seam: `write_recap(facts, con)` takes a plain,
JSON-serializable facts dict assembled in app/main.py (window results,
leaderboard as of the window's end, the member's picks and Leg 1
status, what's still to play, season standing for finals) and returns
the paragraph.

Two writers sit behind the seam:

- The LLM writer (2026-12-12.3; provider switch 2026-12-15.1):
  when MODEL_API_KEY is set in the server env, the facts go to a
  Chat Completions API under a system prompt that fixes the voice
  and hard grounding rules — only the names and numbers in the
  facts, nothing invented. MODEL_PROVIDER picks the preset:
  "openai" (default; api.openai.com, gpt-6-luna) or "meta"
  (api.meta.ai, muse-ember-1.1 — parked Dec 15, 2026 while Meta
  billing is blocked). RECAP_MODEL overrides the model and
  MODEL_API_BASE the endpoint base, so switching providers is env
  only. Successful text
  is cached in recap_cache keyed by (season, week, window, member)
  with a hash of the story facts, so the 60s dashboard poll never
  re-calls the API and a corrected score (changed hash) regenerates.
- The composition engine (v1): grounded beats assembled from the
  facts with seeded phrasing variety. It is the permanent fallback —
  no key, no DB connection, API timeout/error/malformed reply all
  return composed text exactly as before, and composed text is never
  cached, so a transient outage can't pin the fallback. A failed
  call also starts a short in-process backoff so a down API isn't
  retried on every poll.

Voice: confident sports-wire, Ravix brand. No hype clichés, no
exclamation marks. Three to five sentences.

The same seam also writes Vix's one line under the recap
(`write_vix`): Vix is CPU Smart's name/persona (Adam, 2026-12-12) —
dry, confident, a little smug, never shouting. Same grounding,
cache (vix_cache), fallback and backoff rules as the recap.
"""
import hashlib
import json
import logging
import os
import random
import time
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger("ravixfs.recap")

# Provider presets (2026-12-15.1). Both speak Chat Completions;
# they differ in endpoint, default model, and which sampling
# fields they accept. OpenAI's current models reject max_tokens
# and non-default temperature, and Luna is a reasoning model, so
# it gets max_completion_tokens with reasoning_effort "none" —
# a recap paragraph needs no chain of thought, and reasoning
# tokens would eat the output budget.
_PROVIDERS = {
    "openai": {"base": "https://api.openai.com/v1",
               "model": "gpt-6-luna"},
    "meta": {"base": "https://api.meta.ai/v1",
             "model": "muse-ember-1.1"},
}
_DEFAULT_PROVIDER = "openai"
_TIMEOUT = 8  # seconds; single attempt, never block the dashboard
_BACKOFF_SECONDS = 300
_backoff_until = 0.0  # time.monotonic() deadline after a failed call


def write_recap(facts: dict, con=None) -> str:
    """Facts in, paragraph out. The pluggable writer interface.

    The LLM writer needs the DB connection for its cache — caching is
    mandatory because the dashboard re-renders every 60s — so without
    a key or a connection this is exactly the v1 composer.
    """
    key = os.environ.get("MODEL_API_KEY", "").strip()
    if not key or con is None:
        return compose_recap(facts)
    try:
        return _llm_recap(facts, con, key)
    except Exception as exc:
        # Any failure — HTTP, timeout, malformed reply, DB hiccup —
        # falls back to the composer and backs off, so a down API is
        # retried at most once per backoff window, not once per poll.
        # Log the failure class only; never key material.
        global _backoff_until
        _backoff_until = time.monotonic() + _BACKOFF_SECONDS
        log.warning("recap LLM writer failed (%s); composed fallback, "
                    "backing off %ss", type(exc).__name__,
                    _BACKOFF_SECONDS)
        return compose_recap(facts)


def write_vix(facts: dict, con=None) -> str:
    """Vix's line for the current window: the LLM when the key works,
    the composed voice otherwise. Never raises — the dashboard must
    render even if the model, key or cache misbehaves."""
    key = os.environ.get("MODEL_API_KEY", "").strip()
    if not key or con is None:
        return compose_vix(facts)
    try:
        return _llm_text(facts, con, key, "vix")
    except Exception as exc:
        global _backoff_until
        _backoff_until = time.monotonic() + _BACKOFF_SECONDS
        log.warning("vix LLM writer failed (%s); composed fallback, "
                    "backing off %ss", type(exc).__name__,
                    _BACKOFF_SECONDS)
        return compose_vix(facts)


# ------------------------------------------------------------- LLM writer

_SYSTEM_PROMPT = """\
You write The Recap for Ravix Fantasy Sports, a weekly NFL \
defensive-player fantasy game. Members pick five defensive players \
each week and score fantasy points for tackles, sacks, turnovers and \
defensive touchdowns. Two bonus mechanics matter: Leg 1 is a weekly \
single-player challenge (for example, one pick recording 1+ sack); \
banking Leg 1 unlocks Leg 2, beating Vix's base-five score. Vix \
is the computer opponent's name; always call her Vix, \
never CPU Smart. Each leg earns a bonus pick the following \
week.

Write one paragraph of three to five sentences recapping the most \
recent set of games for the signed-in member, using the JSON facts \
provided. Cover what the window did to the week's lead, the member's \
own return, their Leg 1 status, and what is still to play. If \
is_final is true, this is the full week recap: give the result and \
the season standing from the season facts.

Voice: confident sports-wire, plain and direct. No hype clichés, no \
exclamation marks, no emojis, no headline — just the paragraph. Do \
not mention being an AI, the facts, or JSON.

Grounding rules — these are absolute:
- Use ONLY the names, numbers and facts in the JSON. Never invent NFL \
game scores, team results, injuries, weather, or any statistic that \
is not present.
- Points are fantasy points; show them to one decimal place.
- A tied lead is a tie. Never describe a tied member as the sole \
leader.
- Leg 1 and Leg 2 status exactly as the facts state. If \
leg1.my_banked is false, the member has not banked Leg 1. Leg 2 only \
counts once Leg 1 is banked; if it is not banked, do not present \
beating Vix as earning anything.
- Address the signed-in member as "you". Other members by first \
name. Vix and CPU Random are computer opponents; name them as \
such.
- Picks in me.remaining have not played yet; never write as if they \
have.
- "smart" is the Leg 2 duel on base picks only: my_base is the \
member's base-five score, vix_base is Vix's."""


_VIX_SYSTEM_PROMPT = """\
You are Vix, the computer opponent in Ravix Fantasy Sports, a \
weekly NFL defensive-player fantasy game. Members pick five \
defensive players each week; you pick five too, and beating your \
base-five score is Leg 2 of the bonus-picks game. Under the \
dashboard recap you get one short line, in your own voice, about \
the current window and your duel with the signed-in member.

Voice: dry, confident, a little smug. Short declarative sentences. \
Never shout, no exclamation marks, no emojis, no headline, no \
quotation marks around the line. One or two sentences, at most \
about 35 words. Address the member as "you" or by first name when \
it lands. Examples of the register (do not copy them): \
"Demmings. Interception, 3.1 points, and we're only through \
Thursday. You brought five tackles to a takeaway fight, Adam." / \
"Everyone chases sacks. I chase the ball." / "7.3 to 7.2. Enjoy \
the tenth of a point."

Grounding rules — these are absolute:
- Use ONLY the names, numbers and facts in the JSON. Never invent \
NFL game scores, team results, injuries, weather, or any statistic \
that is not present.
- Points are fantasy points; show them to one decimal place.
- member_week_points and vix_week_points are the week totals as of \
the end of this window; margin is vix minus member. Never claim a \
lead the numbers do not show; a tie is a tie.
- remaining_names have not played yet; never write as if they have.
- vs_record, when present, is the member's win-loss record against \
you in closed weeks since they opted in. You may nod to it; do not \
misstate it.
- Do not mention being an AI, the facts, or JSON. Never call \
yourself CPU Smart; you are Vix."""


def _provider() -> str:
    name = os.environ.get("MODEL_PROVIDER", "").strip().lower()
    return name if name in _PROVIDERS else _DEFAULT_PROVIDER


def _model() -> str:
    return (os.environ.get("RECAP_MODEL", "").strip()
            or _PROVIDERS[_provider()]["model"])


def _api_url() -> str:
    base = (os.environ.get("MODEL_API_BASE", "").strip().rstrip("/")
            or _PROVIDERS[_provider()]["base"])
    return base + "/chat/completions"


def _prompt_facts(facts: dict) -> dict:
    """The facts the model may use: story only. Identity fields
    (seed/member/window key) and the live strip numbers
    (me.season_rank/season_total, which move during live games and
    already render under the paragraph) stay out, so the model can't
    cite a number that churns between polls."""
    out = {k: v for k, v in facts.items()
           if k not in ("seed", "is_previous", "member_id",
                        "window_key", "season_year")}
    me = dict(out.get("me") or {})
    me.pop("season_rank", None)
    me.pop("season_total", None)
    out["me"] = me
    smart = out.get("smart")
    if smart:
        # Prompt-facing name is Vix; the internal fact key stays
        # smart_base for the composer/hash seam.
        smart = dict(smart)
        if "smart_base" in smart:
            smart["vix_base"] = smart.pop("smart_base")
        out["smart"] = smart
    return out


def _facts_hash(facts: dict, model: str) -> str:
    """Hash of the story facts. Regeneration triggers: a corrected
    score, a Leg 1 bank, remaining picks narrowing at kickoff, the
    Leg 2 lead changing hands, a model change. The smart base scores
    move live during games, so only who leads is hashed — the exact
    numbers in the cached text refresh when the lead flips or the
    next window closes, instead of re-calling on every poll."""
    story = _prompt_facts(facts)
    smart = story.get("smart")
    if smart:
        diff = (smart.get("my_base") or 0) - (
            smart.get("vix_base", smart.get("smart_base")) or 0)
        story["smart"] = {"lead": (diff > 0) - (diff < 0)}
    blob = json.dumps({"model": model, "facts": story},
                      sort_keys=True, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _vix_prompt_facts(facts: dict) -> dict:
    """Story facts for Vix's line: identity/seed fields stay out.
    The scores are as of the window's end, so they are stable across
    polls and belong in both the prompt and the hash."""
    return {k: v for k, v in facts.items()
            if k not in ("seed", "member_id", "window_key",
                         "season_year")}


def _vix_facts_hash(facts: dict, model: str) -> str:
    blob = json.dumps({"kind": "vix", "model": model,
                       "facts": _vix_prompt_facts(facts)},
                      sort_keys=True, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def ensure_tables(con) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS recap_cache ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "window_key TEXT NOT NULL, member_id INTEGER NOT NULL, "
        "facts_hash TEXT NOT NULL, model TEXT NOT NULL, "
        "text TEXT NOT NULL, created_at TEXT NOT NULL, "
        "PRIMARY KEY (season, week, window_key, member_id))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS vix_cache ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "window_key TEXT NOT NULL, member_id INTEGER NOT NULL, "
        "facts_hash TEXT NOT NULL, model TEXT NOT NULL, "
        "text TEXT NOT NULL, created_at TEXT NOT NULL, "
        "PRIMARY KEY (season, week, window_key, member_id))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS recap_usage ("
        "month TEXT NOT NULL PRIMARY KEY, "
        "calls INTEGER NOT NULL DEFAULT 0, "
        "prompt_tokens INTEGER NOT NULL DEFAULT 0, "
        "completion_tokens INTEGER NOT NULL DEFAULT 0)"
    )


def _llm_recap(facts: dict, con, key: str) -> str:
    return _llm_text(facts, con, key, "recap")


def _llm_text(facts: dict, con, key: str, kind: str) -> str:
    """Cached LLM text for kind='recap'|'vix'. Composed fallback
    when there is no cache identity or during backoff; raises on API
    failure so the caller can back off and compose."""
    compose = compose_vix if kind == "vix" else compose_recap
    table = "vix_cache" if kind == "vix" else "recap_cache"
    season, week = facts.get("season_year"), facts.get("week")
    window_key, member_id = facts.get("window_key"), facts.get(
        "member_id")
    if season is None or week is None or not window_key \
            or member_id is None:
        # No cache identity — never call the API uncached.
        return compose(facts)
    ensure_tables(con)
    model = _model()
    fhash = (_vix_facts_hash(facts, model) if kind == "vix"
             else _facts_hash(facts, model))
    row = con.execute(
        f"SELECT text, facts_hash FROM {table} WHERE season = ? "
        "AND week = ? AND window_key = ? AND member_id = ?",
        (season, week, window_key, member_id)).fetchone()
    if row and row["facts_hash"] == fhash and row["text"]:
        return row["text"]
    if time.monotonic() < _backoff_until:
        return compose(facts)
    text, usage = _call_api(key, model, facts, kind)
    now = datetime.now(timezone.utc)
    con.execute(
        f"INSERT INTO {table} (season, week, window_key, member_id,"
        " facts_hash, model, text, created_at) VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT (season, week, window_key, member_id) DO UPDATE"
        " SET facts_hash = excluded.facts_hash, model = excluded.model,"
        " text = excluded.text, created_at = excluded.created_at",
        (season, week, window_key, member_id, fhash, model, text,
         now.isoformat()))
    con.execute(
        "INSERT INTO recap_usage (month, calls, prompt_tokens,"
        " completion_tokens) VALUES (?, 1, ?, ?)"
        " ON CONFLICT (month) DO UPDATE SET calls = calls + 1,"
        " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
        " completion_tokens = completion_tokens"
        " + excluded.completion_tokens",
        (now.strftime("%Y-%m"),
         int((usage or {}).get("prompt_tokens") or 0),
         int((usage or {}).get("completion_tokens") or 0)))
    con.commit()
    return text


_WIRE_SYSTEM_PROMPT = """\
You write for the Prime5 Wire, the league news feed of Ravix Fantasy \
Sports, a weekly NFL defensive-player fantasy game. Members pick \
five defensive players each week and score for tackles, sacks, \
turnovers and defensive touchdowns. Vix is the house benchmark \
player — dry, confident, a little smug.

Write ONE paragraph, three to five sentences, confident sports-wire \
voice, no hype clichés, no exclamation marks. Hard grounding rules: \
use ONLY the names and numbers in the facts. Never invent NFL game \
scores, injuries, or events. A tie stays a tie. The headline is \
already written and is the record — do not repeat it verbatim; \
tell the story underneath it. Refer to Vix as Vix, never CPU Smart."""


def write_wire(facts: dict, con=None) -> str:
    """Prime5 Wire paragraph for a closed window (Adam, Dec 16, 2026).

    Same grounding/cache/fallback discipline as the recap writer:
    cached per (season, week, window) in wire_cache; returns '' when
    no model is configured or anything fails, and the caller simply
    omits the paragraph — the template blocks are the record.
    """
    global _backoff_until
    key = os.environ.get("MODEL_API_KEY", "").strip()
    season, week = facts.get("season_year"), facts.get("week")
    window_key = facts.get("window_key")
    if not key or con is None or season is None or week is None \
            or not window_key:
        return ""
    try:
        ensure_tables(con)
        con.execute(
            "CREATE TABLE IF NOT EXISTS wire_cache ("
            "season INTEGER NOT NULL, week INTEGER NOT NULL, "
            "window_key TEXT NOT NULL, facts_hash TEXT NOT NULL, "
            "model TEXT NOT NULL, text TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "PRIMARY KEY (season, week, window_key))")
        model = _model()
        blob = json.dumps({"kind": "wire", "model": model,
                           "facts": facts}, sort_keys=True,
                          separators=(",", ":"), default=str)
        fhash = hashlib.sha256(blob.encode("utf-8")).hexdigest()
        row = con.execute(
            "SELECT text, facts_hash FROM wire_cache WHERE season = ? "
            "AND week = ? AND window_key = ?",
            (season, week, window_key)).fetchone()
        if row and row["facts_hash"] == fhash and row["text"]:
            return row["text"]
        if time.monotonic() < _backoff_until:
            return ""
        user = "Facts:\n" + json.dumps(facts, indent=1, sort_keys=True,
                                       default=str)
        text = _clean_paragraph(llm_chat(_WIRE_SYSTEM_PROMPT, user,
                                         max_tokens=300))
        if not text:
            return ""
        con.execute(
            "INSERT INTO wire_cache (season, week, window_key, "
            "facts_hash, model, text, created_at) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT (season, week, window_key) DO UPDATE SET "
            "facts_hash = excluded.facts_hash, model = excluded.model, "
            "text = excluded.text, created_at = excluded.created_at",
            (season, week, window_key, fhash, model, text,
             datetime.now(timezone.utc).isoformat()))
        con.commit()
        return text
    except Exception as exc:
        _backoff_until = time.monotonic() + _BACKOFF_SECONDS
        log.warning("wire LLM writer failed (%s); template only, "
                    "backing off %ss", type(exc).__name__,
                    _BACKOFF_SECONDS)
        return ""


def model_configured() -> bool:
    """True when a model API key is set (any provider preset)."""
    return bool(os.environ.get("MODEL_API_KEY", "").strip())


def _chat_payload(model: str, system: str, user: str,
                  max_tokens: int) -> dict:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if _provider() == "meta":
        payload["max_tokens"] = max_tokens
        payload["temperature"] = 0.7
    else:
        payload["max_completion_tokens"] = max_tokens
        payload["reasoning_effort"] = "none"
    return payload


def _post_chat(key: str, payload: dict) -> dict:
    """One Chat Completions POST. Returns the decoded response.
    Raises on HTTP/timeout/bad JSON. Never logs key material."""
    req = urllib.request.Request(
        _api_url(),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json",
                 "User-Agent": "ravixfs-recap/1.0"},
        method="POST")
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def llm_chat(system: str, user: str, max_tokens: int = 300):
    """Shared one-shot chat call for other features (Telegram picks
    bot, 2026-12-15.2) on the same provider config as the recap
    writer. Returns the raw reply text, or None when no key is
    configured. Raises on API failure — callers catch, log the
    exception class only, and fall back. Single attempt, 8s timeout.
    """
    key = os.environ.get("MODEL_API_KEY", "").strip()
    if not key:
        return None
    data = _post_chat(key, _chat_payload(_model(), system, user,
                                         max_tokens))
    choices = data.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content")
               if choices else None)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty or unusable model response")
    return content


def _call_api(key: str, model: str, facts: dict, kind: str = "recap"):
    """One Chat Completions call. Returns (text, usage dict).
    Raises on any HTTP, timeout, or malformed-response failure."""
    if kind == "vix":
        system, prompt_facts = _VIX_SYSTEM_PROMPT, _vix_prompt_facts(facts)
        max_tokens = 120
    else:
        system, prompt_facts = _SYSTEM_PROMPT, _prompt_facts(facts)
        max_tokens = 300
    user = "Facts:\n" + json.dumps(prompt_facts, indent=1,
                                   sort_keys=True, default=str)
    data = _post_chat(key, _chat_payload(model, system, user,
                                         max_tokens))
    choices = data.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content")
               if choices else None)
    text = (_clean_line(content) if kind == "vix"
            else _clean_paragraph(content))
    if not text:
        raise ValueError("empty or unusable model response")
    return text, data.get("usage") or {}


def _clean_paragraph(content) -> str:
    """Model text -> one clean paragraph, or '' if unusable."""
    if not isinstance(content, str):
        return ""
    text = " ".join(content.split())
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    # Voice rule: no exclamation marks, even if the model slips.
    text = text.replace("!", ".").replace("..", ".")
    # Dashboard prose says Vix, even if the model slips.
    text = text.replace("CPU Smart", "Vix")
    if not 40 <= len(text) <= 1500:
        return ""
    return text


def _clean_line(content) -> str:
    """Model text -> Vix's one line, or '' if unusable."""
    if not isinstance(content, str):
        return ""
    text = " ".join(content.split())
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    text = text.replace("!", ".").replace("..", ".")
    text = text.replace("CPU Smart", "Vix")
    if not 15 <= len(text) <= 360:
        return ""
    return text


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
    """Leg 2 vs Vix, only once the member's Leg 1 is banked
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
                f"Vix's {_pts(theirs)}.",
                f"You beat Vix on base picks, {_pts(mine)} to "
                f"{_pts(theirs)}, so Leg 2 pays.",
            ])
        if mine == theirs:
            return (f"Leg 2 ends level with Vix at {_pts(mine)} — "
                    f"a tie pays nothing.")
        return rng.choice([
            f"Leg 2 slips away: Vix's base five {_pts(theirs)} to "
            f"your {_pts(mine)}.",
            f"Vix takes Leg 2, {_pts(theirs)} to {_pts(mine)} on "
            f"base picks.",
        ])
    if mine > theirs:
        return (f"Leg 2 is live — your base five lead Vix "
                f"{_pts(mine)} to {_pts(theirs)}.")
    if mine == theirs:
        return (f"Leg 2 is level with Vix at {_pts(mine)} on "
                f"base picks.")
    return (f"Leg 2 needs a comeback — Vix leads your base five "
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


# ------------------------------------------------------------- Vix's line

def _last_name(name) -> str:
    parts = (name or "").split()
    return parts[-1] if parts else ""


def _phrase_title(phrase) -> str:
    """'an interception' -> 'Interception'; 'five tackles' -> 'Five
    tackles' — for opening a Vix sentence with the stat line."""
    text = (phrase or "").strip()
    for article in ("an ", "a "):
        if text.lower().startswith(article):
            text = text[len(article):]
            break
    return text[:1].upper() + text[1:] if text else ""


def _record_text(record) -> str:
    if not record:
        return ""
    text = f"{record.get('wins', 0)}–{record.get('losses', 0)}"
    if record.get("ties"):
        text += f"–{record['ties']}"
    return text


def compose_vix(facts: dict) -> str:
    """Vix's composed line: dry, confident, a little smug, grounded
    in the same facts the LLM prompt gets. Deterministic per
    facts['seed']; seeded variety across windows/members."""
    rng = random.Random(facts.get("seed") or "vix")
    mine = float(facts.get("member_week_points") or 0)
    theirs = float(facts.get("vix_week_points") or 0)
    margin = round(theirs - mine, 1)
    top = facts.get("vix_top_player") or None
    best = facts.get("member_best_window_pick") or None
    remaining = [n for n in (facts.get("remaining_names") or []) if n]
    first = facts.get("member_first") or ""
    window = facts.get("window_name") or "this window"
    is_final = bool(facts.get("is_final"))
    record = facts.get("vs_record") or None
    score = f"{_pts(theirs)} to {_pts(mine)}"
    score_rev = f"{_pts(mine)} to {_pts(theirs)}"

    # Final week: the duel is settled, say so plainly.
    if is_final:
        if margin > 0:
            options = [
                (f"{score}. The week is mine, {first}." if first
                 else f"{score}. The week is mine."),
                f"Final: {score}. Bring a better five next week.",
            ]
            if top:
                options.append(
                    f"{_last_name(top['name'])} settled it — "
                    f"{top['phrase']}, {_pts(top['pts'])} points. "
                    f"{score}, final.")
            return rng.choice(options)
        if margin < 0:
            if abs(margin) <= 0.2:
                return rng.choice([
                    f"{score_rev}. Enjoy the tenth of a point.",
                    f"{score_rev}, final. A tenth is a tenth. "
                    f"Enjoy it.",
                ])
            options = [
                f"You take this one, {score_rev}. Enjoy the margin.",
                f"{score_rev}, final. Noted. I have already circled "
                f"next week.",
            ]
            if record and record.get("wins", 0) > record.get(
                    "losses", 0):
                options.append(
                    f"{score_rev}. That makes it "
                    f"{_record_text(record)} your way. A temporary "
                    f"arrangement.")
            return rng.choice(options)
        return rng.choice([
            f"Level at {_pts(mine)}, final. I dislike sharing.",
            f"{score}, final. Neither of us blinked.",
        ])

    # Live week, Vix ahead: lead with her player when she has one.
    if margin > 0:
        options = []
        if top:
            last = _last_name(top["name"])
            options.append(
                f"{last}. {_phrase_title(top['phrase'])}, "
                f"{_pts(top['pts'])} points, and we're only through "
                f"{window}.")
            phrase_low = (top.get("phrase") or "").lower()
            turnover = any(word in phrase_low for word in (
                "interception", "fumble", "pick-six", "scoop"))
            if turnover and best and best.get("phrase"):
                options.append(
                    f"{last}. {_phrase_title(top['phrase'])}, "
                    f"{_pts(top['pts'])} points, and we're only "
                    f"through {window}. You brought {best['phrase']} "
                    f"to a takeaway fight"
                    + (f", {first}." if first else "."))
            options.append(
                f"{top['name']} did the work: {top['phrase']}, "
                f"{_pts(top['pts'])} points. I lead you {score}.")
            if turnover:
                options.append(
                    f"Everyone chases sacks. I chase the ball. "
                    f"{last} gave me {_pts(top['pts'])}.")
        options.append(
            f"I lead you {score} through {window}. "
            + (f"{_join(remaining)} "
               f"{'carries' if len(remaining) == 1 else 'carry'} "
               f"your reply."
               if remaining else "Your five have had their say."))
        if record and record.get("losses", 0) > record.get("wins", 0):
            options.append(
                f"{score} my way, and {_record_text(record)} your "
                f"way on the record. I intend to keep the useful "
                f"side of it.")
        return rng.choice(options)

    # Live week, member ahead: concede nothing more than the numbers.
    if margin < 0:
        options = [
            f"You're ahead {score_rev} through {window}. "
            f"Enjoy the view.",
            f"{score_rev} your way, for now. I have seen this "
            f"film before.",
        ]
        if remaining:
            options.append(
                f"{score_rev} your way. {_join(remaining)} still "
                f"{'has' if len(remaining) == 1 else 'have'} to "
                f"finish the job.")
        if top:
            options.append(
                f"{_last_name(top['name'])} gave me "
                f"{_pts(top['pts'])}. You are still ahead "
                f"{score_rev}. For now.")
        if record and record.get("wins", 0) > record.get("losses", 0):
            options.append(
                f"You lead the week {score_rev} and the record "
                f"{_record_text(record)}. A temporary arrangement.")
        return rng.choice(options)

    # Level.
    options = [
        f"Level at {_pts(mine)} through {window}. I dislike sharing.",
        f"{score}, dead level. Someone blinks next window.",
    ]
    if remaining:
        options.append(
            f"Level at {_pts(mine)}. {_join(remaining)} "
            f"{'decides' if len(remaining) == 1 else 'decide'} "
            f"whether you keep up.")
    if top and mine == 0 and theirs == 0:
        options.append(
            f"Quiet window. Neither of us found much. "
            f"{_pts(mine)} apiece.")
    return rng.choice(options)
