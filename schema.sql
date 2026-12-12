-- ravixfs schema (SQLite). Points are NEVER stored: they are computed
-- from weekly_stats x scoring_config by the scoring engine (app/scoring.py).

CREATE TABLE IF NOT EXISTS players (
  player_id         TEXT PRIMARY KEY,   -- GSIS id, e.g. '00-0023459'
  name              TEXT NOT NULL,      -- display name
  team              TEXT,               -- current team abbrev
  position          TEXT,               -- detailed: DE, CB, ILB, ...
  position_group    TEXT,               -- DB, DL, LB, ...
  status            TEXT,               -- ACT, INA, RES, ...
  source_updated_at TEXT                -- ISO ts of last poller touch
);
CREATE INDEX IF NOT EXISTS idx_players_team ON players(team);
CREATE INDEX IF NOT EXISTS idx_players_group ON players(position_group);

CREATE TABLE IF NOT EXISTS weekly_stats (
  player_id       TEXT NOT NULL,
  season          INTEGER NOT NULL,
  week            INTEGER NOT NULL,
  tackles         REAL NOT NULL DEFAULT 0,  -- solo + assists
  sacks           REAL NOT NULL DEFAULT 0,
  interceptions   REAL NOT NULL DEFAULT 0,
  forced_fumbles  REAL NOT NULL DEFAULT 0,
  fumble_recoveries REAL NOT NULL DEFAULT 0,
  safeties        REAL NOT NULL DEFAULT 0,
  def_tds         REAL NOT NULL DEFAULT 0,  -- def_tds + fumble_recovery_tds
  solo_tackles    REAL NOT NULL DEFAULT 0,  -- Leg 1 bonus only; scores 0 pts
  pass_defended   REAL NOT NULL DEFAULT 0,  -- Leg 1 bonus only; scores 0 pts
  PRIMARY KEY (player_id, season, week)
);

CREATE TABLE IF NOT EXISTS games (
  season      INTEGER NOT NULL,
  week        INTEGER NOT NULL,
  away_team   TEXT NOT NULL,
  home_team   TEXT NOT NULL,
  kickoff_utc TEXT NOT NULL,             -- ISO-8601 UTC
  PRIMARY KEY (season, week, away_team, home_team)
);
CREATE INDEX IF NOT EXISTS idx_games_kickoff ON games(kickoff_utc);

CREATE TABLE IF NOT EXISTS members (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  pick_token TEXT NOT NULL UNIQUE,      -- secret per-member submit URL
  is_test    INTEGER NOT NULL DEFAULT 0, -- 1 = test member, hidden from real standings
  phone      TEXT,                      -- E.164 mobile for SMS pick reminders
  sms_opt_in INTEGER NOT NULL DEFAULT 0, -- 1 = text me Thursday mornings
  email      TEXT,                      -- address for email pick reminders
  email_opt_in INTEGER NOT NULL DEFAULT 0, -- 1 = email me Thursday mornings
  auto_picks INTEGER NOT NULL DEFAULT 0  -- 1 = computer fills my open slots
);

-- Thursday-morning pick reminders already sent (one per member per week).
CREATE TABLE IF NOT EXISTS sms_reminders (
  season    INTEGER NOT NULL,
  week      INTEGER NOT NULL,
  member_id INTEGER NOT NULL REFERENCES members(id),
  sent_at   TEXT NOT NULL,              -- ISO-8601 UTC
  PRIMARY KEY (season, week, member_id)
);

-- Thursday-morning pick reminder emails already sent (one per member per week).
CREATE TABLE IF NOT EXISTS email_reminders (
  season    INTEGER NOT NULL,
  week      INTEGER NOT NULL,
  member_id INTEGER NOT NULL REFERENCES members(id),
  sent_at   TEXT NOT NULL,              -- ISO-8601 UTC
  PRIMARY KEY (season, week, member_id)
);

-- One active row per member (partial unique index enforces it).
CREATE TABLE IF NOT EXISTS locked_players (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  member_id    INTEGER NOT NULL REFERENCES members(id),
  player_id    TEXT NOT NULL REFERENCES players(player_id),
  acquired_via TEXT NOT NULL,           -- draft | redraft | trade
  since_week   INTEGER NOT NULL,        -- season week it became locked
  season       INTEGER NOT NULL,
  active       INTEGER NOT NULL DEFAULT 1,
  created_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_locked_active
  ON locked_players(member_id, season) WHERE active = 1;

CREATE TABLE IF NOT EXISTS weekly_picks (
  member_id    INTEGER NOT NULL REFERENCES members(id),
  player_id    TEXT NOT NULL REFERENCES players(player_id),
  season       INTEGER NOT NULL,
  week         INTEGER NOT NULL,
  submitted_at TEXT NOT NULL,           -- ISO-8601 UTC, enforces lock rule
  source       TEXT NOT NULL DEFAULT 'manual', -- manual | auto (computer-filled)
  is_bonus     INTEGER NOT NULL DEFAULT 0, -- 1 = spent a bonus-pick grant
  PRIMARY KEY (member_id, season, week, player_id)
);

-- Bonus picks (Week 10): weekly 2-leg challenge + gamble.
-- One challenge per week (same for all, drawn at the Tuesday window
-- open, seeded by week so it is stable); grants are bonus picks earned
-- in a week, usable the following week only; gambles record the
-- cash-out / ride choice for a week. Audit events (bonus_earned /
-- bonus_used) live in audit_events -- no separate bonus ledger.
CREATE TABLE IF NOT EXISTS bonus_challenges (
  season     INTEGER NOT NULL,
  week       INTEGER NOT NULL,
  kind       TEXT NOT NULL,   -- stat key: tackles | sacks | ...
  threshold  REAL NOT NULL,
  label      TEXT NOT NULL,
  drawn_at   TEXT NOT NULL,
  PRIMARY KEY (season, week)
);
CREATE TABLE IF NOT EXISTS bonus_grants (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  member_id   INTEGER NOT NULL REFERENCES members(id),
  season      INTEGER NOT NULL,
  earned_week INTEGER NOT NULL,
  usable_week INTEGER NOT NULL,
  leg         TEXT NOT NULL,  -- leg1 | leg2
  status      TEXT NOT NULL DEFAULT 'available', -- available | used | expired
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bonus_gambles (
  season     INTEGER NOT NULL,
  week       INTEGER NOT NULL,
  member_id  INTEGER NOT NULL,
  choice     TEXT NOT NULL,   -- cash | ride
  locked     INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (season, week, member_id)
);

CREATE TABLE IF NOT EXISTS trades (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  season             INTEGER NOT NULL,
  week               INTEGER NOT NULL,
  giver_member_id    INTEGER NOT NULL REFERENCES members(id),
  receiver_member_id INTEGER NOT NULL REFERENCES members(id),
  player_id          TEXT NOT NULL REFERENCES players(player_id),
  recorded_at        TEXT NOT NULL
);

-- stat_key matches weekly_stats column names. Change points here and every
-- past week recalculates -- no data migration needed (test-year friendly).
CREATE TABLE IF NOT EXISTS scoring_config (
  stat_key TEXT PRIMARY KEY,
  points   REAL NOT NULL
);
INSERT OR IGNORE INTO scoring_config (stat_key, points) VALUES
  ('tackles', 0.1),
  ('sacks', 2),
  ('forced_fumbles', 3),
  ('fumble_recoveries', 3),
  ('interceptions', 3),
  ('safeties', 4),
  ('def_tds', 6);

-- Team offensive stats (for matchup intelligence): per-team per-week
-- aggregates from nflverse stats_player_week. Refreshed by the poller.
-- ints_thrown/sacks_allowed/fumbles_lost are opponent-tendency inputs;
-- plays approximates offensive snaps (tackle opportunity).
CREATE TABLE IF NOT EXISTS offense_stats (
  season        INTEGER NOT NULL,
  week          INTEGER NOT NULL,
  team          TEXT NOT NULL,
  ints_thrown   REAL NOT NULL DEFAULT 0,
  sacks_allowed REAL NOT NULL DEFAULT 0,
  fumbles_lost  REAL NOT NULL DEFAULT 0,
  plays         REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (season, week, team)
);

-- Live in-game defensive stats (Tank01). Per-player rows for the current
-- week while games are in progress. app/scoring.py prefers nflverse
-- weekly_stats whenever a final row exists; live_stats only fills the gap.
CREATE TABLE IF NOT EXISTS live_stats (
  player_id       TEXT NOT NULL,
  season          INTEGER NOT NULL,
  week            INTEGER NOT NULL,
  tackles         REAL NOT NULL DEFAULT 0,
  sacks           REAL NOT NULL DEFAULT 0,
  interceptions   REAL NOT NULL DEFAULT 0,
  forced_fumbles  REAL NOT NULL DEFAULT 0,
  fumble_recoveries REAL NOT NULL DEFAULT 0,
  safeties        REAL NOT NULL DEFAULT 0,
  def_tds         REAL NOT NULL DEFAULT 0,
  solo_tackles    REAL NOT NULL DEFAULT 0,  -- Tank01 cannot supply; stays 0 live
  pass_defended   REAL NOT NULL DEFAULT 0,  -- Tank01 cannot supply; stays 0 live
  game_id         TEXT NOT NULL DEFAULT '',
  fetched_at      TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (player_id, season, week)
);

-- Tank01 API call budget guard (free tier: 1,000 req/month).
CREATE TABLE IF NOT EXISTS tank01_usage (
  month TEXT NOT NULL PRIMARY KEY,
  calls INTEGER NOT NULL DEFAULT 0
);

-- Scoring events (Tank01 live scoring): one row per per-stat increase seen
-- by the poller, powering the "what just happened" notification popups.
-- The 1-min and 15-min pollers share live_stats as their high-water mark;
-- UNIQUE(player_id, season, week, stat_key, new_total) makes the rare
-- same-second race between them a harmless no-op instead of a duplicate.
CREATE TABLE IF NOT EXISTS scoring_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  player_id     TEXT NOT NULL,
  season        INTEGER NOT NULL,
  week          INTEGER NOT NULL,
  stat_key      TEXT NOT NULL,
  old_total     REAL NOT NULL DEFAULT 0,
  new_total     REAL NOT NULL DEFAULT 0,
  points_delta  REAL NOT NULL DEFAULT 0,
  game_id       TEXT NOT NULL DEFAULT '',
  created_at    TEXT NOT NULL,
  UNIQUE (player_id, season, week, stat_key, new_total)
);
CREATE INDEX IF NOT EXISTS idx_scoring_events_recent
  ON scoring_events (season, week, created_at);

-- Live substitutions (Week 7 rule): a member may swap a player mid-game
-- for another player in the same kickoff window, up to 2 per week.
-- Points are never stored for picks, but a sub needs stat snapshots:
-- out_stats / in_stats are the players' cumulative weekly stats (JSON,
-- scoring.STAT_KEYS) captured at sub time. Scoring (app/scoring.py) turns
-- picks + subs into "stints": a stint scores (end - start) x config, so
-- the subbed-out player keeps what he banked and the replacement scores
-- only from the moment he enters.
CREATE TABLE IF NOT EXISTS weekly_subs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  member_id     INTEGER NOT NULL REFERENCES members(id),
  season        INTEGER NOT NULL,
  week          INTEGER NOT NULL,
  out_player_id TEXT NOT NULL REFERENCES players(player_id),
  in_player_id  TEXT NOT NULL REFERENCES players(player_id),
  subbed_at     TEXT NOT NULL,   -- ISO-8601 UTC
  game_label    TEXT,            -- game clock at sub time, e.g. 'Q3 · 4:12'
  out_stats     TEXT NOT NULL,   -- JSON cumulative stats of OUT player at sub time
  in_stats      TEXT NOT NULL    -- JSON cumulative stats of IN player at sub time
);
CREATE INDEX IF NOT EXISTS idx_subs_member_week
  ON weekly_subs(member_id, season, week);

-- Sub-flow engagement events (Week 7 feature tracking): one row per step
-- a member reaches in the substitution flow, powering the funnel on the
-- admin participation report (opened the sub screen / reached confirm /
-- completed / blocked). Completed subs live in weekly_subs; the funnel
-- counts only start at the deploy that adds this table.
CREATE TABLE IF NOT EXISTS sub_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  member_id     INTEGER NOT NULL REFERENCES members(id),
  season        INTEGER NOT NULL,
  week          INTEGER NOT NULL,
  event         TEXT NOT NULL,   -- choose | review | applied | rejected
  out_player_id TEXT,
  in_player_id  TEXT,
  detail        TEXT,            -- rejection reason for 'rejected'
  created_at    TEXT NOT NULL    -- ISO-8601 UTC
);
CREATE INDEX IF NOT EXISTS idx_sub_events_week
  ON sub_events(season, week, event);

-- League News (2026-10-23): blog-style posts. Auto posts are generated
-- once per completed ticker window (headline + recap) and are unique on
-- (season, week, window_key); admin posts (rule changes, announcements)
-- have a NULL window_key. Members reply via news_comments. Deleting an
-- auto post leaves a tombstone in news_deleted_windows so the generator
-- does not resurrect it.
CREATE TABLE IF NOT EXISTS news_posts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  season     INTEGER NOT NULL,
  week       INTEGER,
  window_key TEXT,               -- 'YYYY-MM-DD:early|late|night' for auto posts
  kind       TEXT NOT NULL DEFAULT 'auto',  -- auto | admin
  headline   TEXT NOT NULL,
  body       TEXT NOT NULL DEFAULT '',
  author     TEXT NOT NULL DEFAULT 'Prime5 Wire',
  created_at TEXT NOT NULL       -- ISO-8601 UTC (auto: the window close time)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_news_posts_window
  ON news_posts(season, week, window_key) WHERE window_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS news_comments (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  post_id    INTEGER NOT NULL REFERENCES news_posts(id),
  member_id  INTEGER NOT NULL REFERENCES members(id),
  body       TEXT NOT NULL,
  created_at TEXT NOT NULL       -- ISO-8601 UTC
);
CREATE INDEX IF NOT EXISTS idx_news_comments_post
  ON news_comments(post_id, id);
CREATE TABLE IF NOT EXISTS news_deleted_windows (
  season     INTEGER NOT NULL,
  week       INTEGER NOT NULL,
  window_key TEXT NOT NULL,
  PRIMARY KEY (season, week, window_key)
);

-- Member auto-picks (Week 8 upgrade): the commissioner's method choice
-- for computer-filled member picks. 'random' is the default (Oct 21
-- decision); the two CPU test members keep their fixed methods regardless.
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Stat corrections: the live poller records a row whenever a big-play
-- total DROPS (overturned fumble, corrected sack, ...). Tackle-only drops
-- are not recorded: they move totals by 0.1 and need no announcement.
-- The app renders these as Correction blocks on the already-published
-- window report (read-time, so the original post is never rewritten).
CREATE TABLE IF NOT EXISTS stat_corrections (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  player_id    TEXT NOT NULL,
  season       INTEGER NOT NULL,
  week         INTEGER NOT NULL,
  stat_key     TEXT NOT NULL,
  old_total    REAL NOT NULL,
  new_total    REAL NOT NULL,
  points_delta REAL NOT NULL,
  game_id      TEXT NOT NULL DEFAULT '',
  detected_at  TEXT NOT NULL
);

-- Unified audit log (2026-10-30): every point change carries a cause.
-- Append-only: rows are never updated or deleted. See app/audit.py.
CREATE TABLE IF NOT EXISTS audit_events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  season       INTEGER NOT NULL,
  week         INTEGER NOT NULL,
  member_id    INTEGER,
  player_id    TEXT,
  kind         TEXT NOT NULL,
  cause        TEXT NOT NULL DEFAULT '',
  stat_key     TEXT,
  old_value    REAL,
  new_value    REAL,
  points_delta REAL NOT NULL DEFAULT 0,
  source_feed  TEXT,
  actor        TEXT,
  detail       TEXT NOT NULL DEFAULT '{}',
  created_at   TEXT NOT NULL
);

-- The Recap LLM writer (2026-12-12.3): cached Muse paragraphs, one
-- row per season+week+window+member. facts_hash covers the story
-- facts; a corrected score changes it and the text regenerates.
-- Composed fallback text is never stored here. See app/recap.py.
CREATE TABLE IF NOT EXISTS recap_cache (
  season       INTEGER NOT NULL,
  week         INTEGER NOT NULL,
  window_key   TEXT NOT NULL,
  member_id    INTEGER NOT NULL,
  facts_hash   TEXT NOT NULL,
  model        TEXT NOT NULL,
  text         TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  PRIMARY KEY (season, week, window_key, member_id)
);

-- Vix's line (2026-12-12.4): same cache shape as recap_cache, one
-- row per season+week+window+member. See app/recap.py write_vix.
CREATE TABLE IF NOT EXISTS vix_cache (
  season       INTEGER NOT NULL,
  week         INTEGER NOT NULL,
  window_key   TEXT NOT NULL,
  member_id    INTEGER NOT NULL,
  facts_hash   TEXT NOT NULL,
  model        TEXT NOT NULL,
  text         TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  PRIMARY KEY (season, week, window_key, member_id)
);

-- Recap API usage by month (calls + tokens), mirroring tank01_usage.
CREATE TABLE IF NOT EXISTS recap_usage (
  month             TEXT NOT NULL PRIMARY KEY,
  calls             INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0
);
