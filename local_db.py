"""The app's local data in one SQLite file, afk.db (see data_dir() for where it lives).

- matches:       every match the bot played (what matches.csv used to hold), with the
                 players read from the scoreboard and whether it was shared with the
                 leaderboard (share_state). The match id is also the lobby id on the server.
- skill_history: the match columns read from an Activision data export (skill_import.py).
- identity:      the leaderboard identity per server (stats_client.py).
- sessions:      every AFK session: Start to Stop in the app. Saved when it starts and
                 after every match, so one that ends with the app closing unexpectedly
                 is closed at the next start (close_open_sessions) with what it had.

To be safe in a synced or shared folder anyway, the database uses SQLite's default
rollback journal (no -wal/-shm files next to it), every write is one short transaction,
and a locked database is retried. matches.csv from older versions (next to the app) is
imported once on start (import_matches_csv) and removed only after every row is
verifiably in the database.
"""
import collections
import contextlib
import csv
import json
import os
import sqlite3
import sys
import threading
import time
import uuid

APP_DIR = os.path.dirname(sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(__file__))


def data_dir(environ=None, frozen=None, app_dir=APP_DIR):
    """Where afk.db lives. The downloaded app keeps it in %LOCALAPPDATA%\\AntiAFK, outside
    the app folder (which may be synced by OneDrive and is replaced by updates); running
    from source keeps it next to the code so development data stays apart. ANTIAFK_DATA_DIR
    overrides both; without LOCALAPPDATA the app folder is used."""
    environ = os.environ if environ is None else environ
    frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
    if environ.get('ANTIAFK_DATA_DIR'):
        return environ['ANTIAFK_DATA_DIR']
    if frozen and environ.get('LOCALAPPDATA'):
        return os.path.join(environ['LOCALAPPDATA'], 'AntiAFK')
    return app_dir


DATA_DIR = data_dir()
DB_FILE = os.path.join(DATA_DIR, 'afk.db')
CSV_FILE = os.path.join(APP_DIR, 'matches.csv')  # where older versions wrote it, next to the app
DEFAULT_GAME = 'cod.exe'      # matches.csv rows from before games were recorded were MW4
CSV_TIME_FORMAT = '%Y-%m-%d %H:%M'  # local time, as matches.csv wrote it

SCHEMA_VERSION = 4
SCHEMA = """
CREATE TABLE IF NOT EXISTS matches (
    id          TEXT PRIMARY KEY,           -- uuid4; also the lobby id on the server
    game        TEXT NOT NULL,
    started_at  REAL NOT NULL,              -- unix seconds, UTC
    duration_s  INTEGER NOT NULL,
    result      TEXT NOT NULL,
    precise     INTEGER NOT NULL DEFAULT 1, -- 0: imported from matches.csv (local time, to the minute)
    players     TEXT,                       -- JSON [{name, team}] from the scoreboard
    team_scores TEXT,                       -- JSON [your team, other team]
    final_read  INTEGER NOT NULL DEFAULT 0,
    share_state TEXT NOT NULL DEFAULT 'local',  -- local | queued | sent | skipped
    server      TEXT,                       -- the leaderboard it was queued for / sent to
    shared_at   REAL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    skill       INTEGER,                    -- from a data export, once matched
    skill_sent  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS matches_game_start ON matches (game, started_at);
CREATE INDEX IF NOT EXISTS matches_share ON matches (share_state, server, started_at);

CREATE TABLE IF NOT EXISTS skill_history (
    game     TEXT NOT NULL,
    start    REAL NOT NULL,                 -- unix seconds, UTC
    end      REAL NOT NULL,
    skill    INTEGER NOT NULL,
    mode     TEXT,
    map      TEXT,
    outcome  TEXT,
    score    INTEGER,
    kills    INTEGER,
    deaths   INTEGER,
    match_id TEXT,                          -- the local match it belongs to
    UNIQUE (game, start, end, skill)
);
CREATE INDEX IF NOT EXISTS skill_history_game_start ON skill_history (game, start);

CREATE TABLE IF NOT EXISTS identity (
    server           TEXT PRIMARY KEY,
    client_id        TEXT,
    secret           TEXT,
    display_name     TEXT,
    enabled_at       REAL,
    history_imported INTEGER NOT NULL DEFAULT 0  -- unused: the one-time history import is gone
);
"""
# Version 2: AFK sessions.
SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id           TEXT PRIMARY KEY,          -- uuid4; also the session id on the server
    game         TEXT,                      -- None until the game window was found
    started_at   REAL NOT NULL,             -- unix seconds, UTC
    ended_at     REAL NOT NULL,             -- Stop, or the last match while it's still open
    matches      INTEGER NOT NULL DEFAULT 0,
    match_time_s INTEGER NOT NULL DEFAULT 0,
    kicks        INTEGER NOT NULL DEFAULT 0,
    open         INTEGER NOT NULL DEFAULT 1, -- 1 while the bot runs
    share_state  TEXT NOT NULL DEFAULT 'local',  -- local | queued | sent | skipped
    server       TEXT,
    shared_at    REAL
);
CREATE INDEX IF NOT EXISTS sessions_share ON sessions (share_state, server, started_at);
"""
# Version 4: the game window's size in a match, and how many screens of a session the app
# didn't know. Older app versions don't look at these columns.
WINDOW_SCHEMA = """
ALTER TABLE matches ADD COLUMN window_w INTEGER;
ALTER TABLE matches ADD COLUMN window_h INTEGER;
ALTER TABLE sessions ADD COLUMN unknown_screens INTEGER;
"""
# Version 3: single values, such as when the data export was last imported.
META_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value                                   -- no type: keeps what was stored
);
"""
SKILL_IMPORTED_AT = 'skill_imported_at'     # unix seconds of the last successful export import
MATCH_COLUMNS = ('id', 'game', 'started_at', 'duration_s', 'result', 'precise', 'players', 'team_scores',
                 'final_read', 'share_state', 'server', 'shared_at', 'attempts', 'skill', 'skill_sent')
SKILL_COLUMNS = ('game', 'start', 'end', 'skill', 'mode', 'map', 'outcome', 'score', 'kills', 'deaths')
IDENTITY_KEYS = ('client_id', 'secret', 'display_name', 'enabled_at')
LOCK_RETRIES = 5

_lock = threading.RLock()   # one writer at a time within this process
_ready = set()              # database files whose schema is up to date


def _open():
    os.makedirs(os.path.dirname(DB_FILE) or '.', exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=DELETE')  # no -wal/-shm files for OneDrive to trip over
    conn.execute('PRAGMA foreign_keys=ON')
    return conn


def _run(conn, script):
    # One statement at a time: executescript() would commit the open transaction.
    statement = ''
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ''


def _migrate(conn):
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version < 1:
        _run(conn, SCHEMA)
    if version < 2:
        _run(conn, SESSIONS_SCHEMA)
    if version < 3:
        _run(conn, META_SCHEMA)
    if version < 4:
        _run(conn, WINDOW_SCHEMA)
    if version < SCHEMA_VERSION:
        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')


def _locked(error):
    return isinstance(error, sqlite3.OperationalError) and 'locked' in str(error).lower()


@contextlib.contextmanager
def transaction(write=True):
    """A connection inside one short transaction: BEGIN IMMEDIATE for writes (it takes the
    write lock up front), a plain BEGIN for reads (no write lock). Retries opening and
    committing when another process holds the database."""
    with _lock:
        for attempt in range(LOCK_RETRIES):
            conn = None
            try:
                conn = _open()
                if DB_FILE not in _ready:
                    conn.execute('BEGIN IMMEDIATE')
                    _migrate(conn)
                    conn.execute('COMMIT')
                    _ready.add(DB_FILE)
                conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            except sqlite3.OperationalError as e:
                if conn is not None:
                    conn.close()
                if _locked(e) and attempt + 1 < LOCK_RETRIES:
                    time.sleep(0.2 * (attempt + 1))
                    continue
                raise
            break
        try:
            yield conn
            for attempt in range(LOCK_RETRIES):
                try:
                    conn.execute('COMMIT')
                    break
                except sqlite3.OperationalError as e:
                    if not (_locked(e) and attempt + 1 < LOCK_RETRIES):
                        raise
                    time.sleep(0.2 * (attempt + 1))
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()


def _row(row):
    item = dict(row)
    for key in ('players', 'team_scores'):
        if item.get(key) is not None:
            try:
                item[key] = json.loads(item[key])
            except ValueError:
                item[key] = None
    for key in ('precise', 'final_read', 'skill_sent'):
        if key in item:
            item[key] = bool(item[key])
    return item


# -- matches --------------------------------------------------------------------

def add_match(game, started_at, duration_s, result, players=None, team_scores=None, final_read=False,
              precise=True, match_id=None, window=None):
    """Save a finished match; returns its id. window: (width, height) of the game window."""
    window_w, window_h = window or (None, None)
    match_id = match_id or str(uuid.uuid4())
    with transaction() as conn:
        conn.execute("""INSERT INTO matches (id, game, started_at, duration_s, result, precise, players,
                                             team_scores, final_read, window_w, window_h)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (match_id, game, float(started_at), int(round(duration_s)), result, int(bool(precise)),
                      None if players is None else json.dumps(players),
                      None if team_scores is None else json.dumps(list(team_scores)), int(bool(final_read)),
                      window_w, window_h))
    return match_id


def update_match(match_id, **fields):
    """Change some columns of a match (players/team_scores are stored as JSON)."""
    unknown = set(fields) - set(MATCH_COLUMNS[1:])
    if unknown:
        raise ValueError(f"unknown match columns: {sorted(unknown)}")
    if not fields:
        return
    values = []
    for key, value in fields.items():
        if key in ('players', 'team_scores') and value is not None:
            value = json.dumps(list(value) if key == 'team_scores' else value)
        elif key in ('precise', 'final_read', 'skill_sent'):
            value = int(bool(value))
        values.append(value)
    with transaction() as conn:
        conn.execute(f"UPDATE matches SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     (*values, match_id))


def get_match(match_id):
    with transaction(write=False) as conn:
        row = conn.execute('SELECT * FROM matches WHERE id = ?', (match_id,)).fetchone()
    return _row(row) if row else None


def matches(game=None):
    """Every match, oldest first (one game when given)."""
    with transaction(write=False) as conn:
        if game is None:
            rows = conn.execute('SELECT * FROM matches ORDER BY started_at, rowid').fetchall()
        else:
            rows = conn.execute('SELECT * FROM matches WHERE game = ? ORDER BY started_at, rowid', (game,)).fetchall()
    return [_row(r) for r in rows]


# -- sharing with a leaderboard (stats_client) ------------------------------------

def queue_match(match_id, server):
    """Mark a match as waiting to be sent to `server`. There's no limit: every queued match
    waits until the server accepts or rejects it."""
    with transaction() as conn:
        conn.execute("""UPDATE matches SET share_state = 'queued', server = ?, attempts = 0
                         WHERE id = ?""", (server, match_id))


def next_queued(server):
    """The oldest match waiting to be sent to `server`, or None."""
    with transaction(write=False) as conn:
        row = conn.execute("""SELECT * FROM matches WHERE share_state = 'queued' AND server = ?
                               ORDER BY started_at, rowid LIMIT 1""", (server,)).fetchone()
    return _row(row) if row else None


def queued_matches(server, limit=None, newest_first=False):
    """Matches waiting to be sent to `server`, oldest first or newest first (at most `limit`)."""
    order = 'started_at DESC, rowid DESC' if newest_first else 'started_at, rowid'
    query = f"""SELECT * FROM matches WHERE share_state = 'queued' AND server = ?
                ORDER BY {order}"""
    params = (server,)
    if limit is not None:
        query += ' LIMIT ?'
        params += (int(limit),)
    with transaction(write=False) as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row(r) for r in rows]


def queued_count(server):
    with transaction(write=False) as conn:
        return conn.execute("SELECT count(*) FROM matches WHERE share_state = 'queued' AND server = ?",
                            (server,)).fetchone()[0]


def mark_shared(match_id, state, server=None):
    """After an upload: state 'sent' (the server has it) or 'skipped' (it never will)."""
    with transaction() as conn:
        conn.execute("""UPDATE matches SET share_state = ?, shared_at = ?, attempts = attempts + 1,
                               server = coalesce(?, server)
                         WHERE id = ?""", (state, time.time(), server, match_id))


def queue_unshared(server, results, min_duration):
    """Queue every match never shared with any server (played before sharing was on, while
    it was off, or imported from matches.csv) for `server`, in one statement. Only results
    in `results` that lasted at least `min_duration` seconds. Returns how many were queued."""
    marks = ','.join('?' * len(results))
    with transaction() as conn:
        return conn.execute(f"""UPDATE matches SET share_state = 'queued', server = ?, attempts = 0
                                 WHERE share_state = 'local' AND result IN ({marks}) AND duration_s >= ?""",
                            (server, *results, int(min_duration))).rowcount


def shared_matches(server, game=None):
    """Matches `server` has as lobbies, oldest first."""
    with transaction(write=False) as conn:
        if game is None:
            rows = conn.execute("""SELECT * FROM matches WHERE share_state = 'sent' AND server = ?
                                    ORDER BY started_at, rowid""", (server,)).fetchall()
        else:
            rows = conn.execute("""SELECT * FROM matches WHERE share_state = 'sent' AND server = ? AND game = ?
                                    ORDER BY started_at, rowid""", (server, game)).fetchall()
    return [_row(r) for r in rows]


# -- sessions -------------------------------------------------------------------

SESSION_FIELDS = ('game', 'ended_at', 'matches', 'match_time_s', 'kicks', 'unknown_screens')


def start_session(started_at, game=None):
    """Save a session that just started; returns its id."""
    session_id = str(uuid.uuid4())
    with transaction() as conn:
        conn.execute('INSERT INTO sessions (id, game, started_at, ended_at) VALUES (?, ?, ?, ?)',
                     (session_id, game, float(started_at), float(started_at)))
    return session_id


def update_session(session_id, close=False, **fields):
    """Save how a session is going (SESSION_FIELDS); close=True when it's over. A closed
    session doesn't change any more."""
    unknown = set(fields) - set(SESSION_FIELDS)
    if unknown:
        raise ValueError(f"unknown session fields: {sorted(unknown)}")
    sets = [f'{key} = ?' for key in fields] + (['open = 0'] if close else [])
    if not sets:
        return
    values = [int(round(v)) if k in ('matches', 'match_time_s', 'kicks', 'unknown_screens') else v for k, v in fields.items()]
    with transaction() as conn:
        conn.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE id = ? AND open = 1", (*values, session_id))


def close_open_sessions():
    """Close sessions left open by an app that didn't stop normally (they end at their
    last saved match). Call before any session of this run starts. Returns how many."""
    with transaction() as conn:
        return conn.execute('UPDATE sessions SET open = 0 WHERE open = 1').rowcount


def sessions():
    """Every session, oldest first."""
    with transaction(write=False) as conn:
        rows = conn.execute('SELECT * FROM sessions ORDER BY started_at, rowid').fetchall()
    return [dict(r) for r in rows]


def queue_sessions(server, min_duration):
    """Queue every closed session never shared, with a game and lasting at least
    `min_duration` seconds, for `server`. Returns how many."""
    with transaction() as conn:
        return conn.execute("""UPDATE sessions SET share_state = 'queued', server = ?
                                WHERE share_state = 'local' AND open = 0 AND game IS NOT NULL
                                  AND ended_at - started_at >= ?""", (server, float(min_duration))).rowcount


def queued_sessions(server, limit=None):
    """Sessions waiting to be sent to `server`, oldest first (at most `limit`)."""
    query = "SELECT * FROM sessions WHERE share_state = 'queued' AND server = ? ORDER BY started_at, rowid"
    params = (server,)
    if limit is not None:
        query += ' LIMIT ?'
        params += (int(limit),)
    with transaction(write=False) as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def mark_session_shared(session_id, state):
    """After an upload: 'sent' (the server has it) or 'skipped' (it never will)."""
    with transaction() as conn:
        conn.execute('UPDATE sessions SET share_state = ?, shared_at = ? WHERE id = ?',
                     (state, time.time(), session_id))


# -- identity -------------------------------------------------------------------

def load_identity(server):
    """{client_id, secret, display_name, enabled_at} (only the set ones) or {}."""
    with transaction(write=False) as conn:
        row = conn.execute('SELECT * FROM identity WHERE server = ?', (server,)).fetchone()
    if row is None:
        return {}
    return {key: row[key] for key in IDENTITY_KEYS if row[key] is not None}


def claim_identity(server, identity):
    """Store `identity` for `server` only if no identity with a client id is stored yet, and
    return the stored one. If another copy of the app registered first, that one wins and
    `identity` is dropped, so matches never get split over two names."""
    with transaction() as conn:
        row = conn.execute('SELECT client_id FROM identity WHERE server = ?', (server,)).fetchone()
        if row is None or not row['client_id']:
            values = [identity.get(key) for key in IDENTITY_KEYS]
            conn.execute(f"""INSERT INTO identity (server, {', '.join(IDENTITY_KEYS)}) VALUES (?, ?, ?, ?, ?)
                             ON CONFLICT (server) DO UPDATE SET
                             {', '.join(f'{k} = excluded.{k}' for k in IDENTITY_KEYS)}""", (server, *values))
    return load_identity(server)


def save_identity(server, identity):
    """Store the identity for `server`; an empty one removes it."""
    with transaction() as conn:
        if not identity:
            conn.execute('DELETE FROM identity WHERE server = ?', (server,))
            return
        values = [identity.get(key) for key in IDENTITY_KEYS]
        conn.execute(f"""INSERT INTO identity (server, {', '.join(IDENTITY_KEYS)}) VALUES (?, ?, ?, ?, ?)
                         ON CONFLICT (server) DO UPDATE SET
                         {', '.join(f'{k} = excluded.{k}' for k in IDENTITY_KEYS)}""", (server, *values))


# -- skill history (skill_import) -------------------------------------------------

def add_skill_rows(game, rows):
    """Add export rows (objects with SKILL_COLUMNS[1:] attributes or keys); returns how many were new."""
    def value(row, key):
        return row[key] if isinstance(row, dict) else getattr(row, key)
    with transaction() as conn:
        before = conn.execute('SELECT count(*) FROM skill_history WHERE game = ?', (game,)).fetchone()[0]
        conn.executemany(f"""INSERT OR IGNORE INTO skill_history ({', '.join(SKILL_COLUMNS)})
                             VALUES ({', '.join('?' * len(SKILL_COLUMNS))})""",
                         [(game, *(value(r, key) for key in SKILL_COLUMNS[1:])) for r in rows])
        after = conn.execute('SELECT count(*) FROM skill_history WHERE game = ?', (game,)).fetchone()[0]
    return after - before


def set_skill_imported(at):
    """Remember when an export was imported (unix seconds)."""
    with transaction() as conn:
        conn.execute("""INSERT INTO meta (key, value) VALUES (?, ?)
                         ON CONFLICT (key) DO UPDATE SET value = excluded.value""", (SKILL_IMPORTED_AT, float(at)))


def skill_imported_at():
    """When an export was last imported (unix seconds), or None if never since this was recorded."""
    with transaction(write=False) as conn:
        row = conn.execute('SELECT value FROM meta WHERE key = ?', (SKILL_IMPORTED_AT,)).fetchone()
    return None if row is None or row[0] is None else float(row[0])


def set_meta(key, value):
    """Remember a single value (a number or text) under `key`. Kept here rather than in the
    app's settings.json, it survives a new app folder (an update by hand, a fresh unzip)."""
    with transaction() as conn:
        conn.execute("""INSERT INTO meta (key, value) VALUES (?, ?)
                         ON CONFLICT (key) DO UPDATE SET value = excluded.value""", (key, value))


def get_meta(key, default=None):
    """The value stored under `key`, or `default` if there is none."""
    with transaction(write=False) as conn:
        row = conn.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
    return default if row is None or row[0] is None else row[0]


def skill_rows(game):
    """A game's export rows, oldest first, with their rowid as 'row_id'."""
    with transaction(write=False) as conn:
        rows = conn.execute(f"""SELECT rowid AS row_id, {', '.join(SKILL_COLUMNS)}, match_id FROM skill_history
                                 WHERE game = ? ORDER BY start, rowid""", (game,)).fetchall()
    return [dict(r) for r in rows]


def skill_games():
    with transaction(write=False) as conn:
        return [r[0] for r in conn.execute('SELECT DISTINCT game FROM skill_history ORDER BY game')]


def link_skills(game, links):
    """Store which export row belongs to which local match: {match_id: row_id}. Replaces
    the game's earlier links and copies the skill onto the match."""
    with transaction() as conn:
        conn.execute('UPDATE skill_history SET match_id = NULL WHERE game = ?', (game,))
        for match_id, row_id in links.items():
            conn.execute('UPDATE skill_history SET match_id = ? WHERE rowid = ?', (match_id, row_id))
            # A skill that changed has to be sent again.
            conn.execute("""UPDATE matches SET skill = (SELECT skill FROM skill_history WHERE rowid = ?1),
                                   skill_sent = CASE WHEN skill IS (SELECT skill FROM skill_history WHERE rowid = ?1)
                                                     THEN skill_sent ELSE 0 END
                             WHERE id = ?2""", (row_id, match_id))


PENDING_SKILLS = """FROM matches WHERE share_state = 'sent' AND server = ? AND skill IS NOT NULL
                     AND skill_sent = 0"""


def pending_skills(server, limit=None):
    """Skills to send to `server`: matches it has, with a skill from an export not sent yet,
    newest first, as [{'lobby_id', 'skill', 'mode', 'map'}] (at most `limit`)."""
    query = f"""SELECT id AS lobby_id, skill,
                       (SELECT mode FROM skill_history WHERE match_id = matches.id LIMIT 1) AS mode,
                       (SELECT map FROM skill_history WHERE match_id = matches.id LIMIT 1) AS map
                {PENDING_SKILLS} ORDER BY started_at DESC, rowid DESC"""
    params = (server,)
    if limit is not None:
        query += ' LIMIT ?'
        params += (int(limit),)
    with transaction(write=False) as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def pending_skill_count(server):
    with transaction(write=False) as conn:
        return conn.execute(f'SELECT count(*) {PENDING_SKILLS}', (server,)).fetchone()[0]


def mark_skill_sent(match_ids):
    with transaction() as conn:
        conn.executemany('UPDATE matches SET skill_sent = 1 WHERE id = ?', [(i,) for i in match_ids])


# -- one-time import of matches.csv ----------------------------------------------

def _csv_rows(path):
    """(game, started_at, duration_s, result) per data row of matches.csv, and the number
    of non-empty rows that couldn't be read."""
    rows, unreadable = [], 0
    with open(path, newline='', encoding='utf-8') as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header is None:
            return rows, 0
        header = [h.strip() for h in header]
        try:
            i_date, i_duration, i_result = (header.index(k) for k in ('date', 'duration_s', 'result'))
        except ValueError:
            raise ValueError(f"{os.path.basename(path)} doesn't have the date, duration_s and result columns")
        i_game = header.index('game') if 'game' in header else None
        for record in reader:
            if not any(cell.strip() for cell in record):
                continue
            try:
                started = time.mktime(time.strptime(record[i_date].strip(), CSV_TIME_FORMAT))  # this PC's time zone
                duration = int(round(float(record[i_duration])))
                result = record[i_result].strip()
                game = (record[i_game].strip() if i_game is not None and i_game < len(record) else '') or DEFAULT_GAME
                if not result:
                    raise ValueError('no result')
            except (IndexError, ValueError, OverflowError):
                unreadable += 1
                continue
            rows.append((game, float(started), duration, result))
    return rows, unreadable


def import_matches_csv(path=None):
    """Move matches.csv into the database: insert its rows (in one transaction, skipping
    rows already there, so an interrupted import can run again), check that every row is
    in the database, and only then remove the CSV. If some rows can't be read, the CSV is
    kept as matches.csv.bak instead. Returns {'imported', 'already', 'unreadable',
    'removed', 'error'}; on an error nothing changes and the next start tries again."""
    path = path or CSV_FILE
    report = {'imported': 0, 'already': 0, 'unreadable': 0, 'removed': False, 'error': None}
    if not os.path.exists(path):
        return report
    try:
        rows, unreadable = _csv_rows(path)
        report['unreadable'] = unreadable
        wanted = collections.Counter(rows)
        with transaction() as conn:
            for key, count in wanted.items():
                have = conn.execute("""SELECT count(*) FROM matches WHERE precise = 0 AND game = ?
                                         AND started_at = ? AND duration_s = ? AND result = ?""", key).fetchone()[0]
                missing = max(0, count - have)
                report['already'] += count - missing
                for _ in range(missing):
                    conn.execute("""INSERT INTO matches (id, game, started_at, duration_s, result, precise)
                                    VALUES (?, ?, ?, ?, ?, 0)""", (str(uuid.uuid4()), *key))
                report['imported'] += missing
        # Verify in a fresh transaction before touching the CSV.
        with transaction() as conn:
            for key, count in wanted.items():
                have = conn.execute("""SELECT count(*) FROM matches WHERE precise = 0 AND game = ?
                                         AND started_at = ? AND duration_s = ? AND result = ?""", key).fetchone()[0]
                if have < count:
                    raise RuntimeError(f"{count - have} rows of {os.path.basename(path)} are missing after the import")
        if unreadable:
            os.replace(path, path + '.bak')  # keep what couldn't be read for the user to look at
        else:
            os.remove(path)
        report['removed'] = True
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as e:
        report['error'] = str(e)
    return report
