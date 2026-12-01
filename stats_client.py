"""Shares finished matches and who played in them with the leaderboard server.

On by default; the user can turn off "Share with the leaderboard" in Settings. While it is on:
- The app gets an anonymous identity once: the server hands out a puzzle that takes
  up to a minute of CPU to solve, and returns an id, a secret and a random name.
  They're kept in afk.db (local_db.py), per server.
- Every finished match (victory, defeat, tie) saved by the bot is queued in afk.db with
  the names and teams read from its scoreboard, and sent in the background in batches of
  up to 100 (one batch a minute; the server takes at most 480 matches a day per
  identity, and says when to send the rest). A match it calls implausible is skipped.
- Every AFK session (Start to Stop, saved in afk.db by the bot) is queued when it ends
  and sent after the matches, up to 50 at once: game, start, end, matches, time in
  matches and kicks. One the app didn't get to stop (a crash, a power cut) is closed
  at the next start with what it had at its last match.
- While the app is open, a heartbeat tells the server every 30 s what the bot is doing
  (state, game, match and session start, matches this session), so the maintainer can
  see who is AFKing right now. The server doesn't store it.
- Matches played before sharing was on, or while it was off (including those imported
  from an old matches.csv), are queued too and go out in the same batches
  (queue_backlog); CSV ones are marked from_csv and have no scoreboard names.
- Every match the server took stays marked in afk.db, so a later Activision data export
  can be matched to it on this computer (skill_import.py). Only the skill for those
  lobbies is sent (send_lobby_skills); the export itself never leaves the computer.

Requests are signed with the secret (see sign()); the server side of this protocol is
in the anti-afk-server repository and must stay compatible with it.
"""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request

import local_db

# The public server; ANTIAFK_STATS_URL overrides it (local testing), and an empty value turns sharing off.
DEFAULT_SERVER_URL = 'https://reverseboost.me'
SERVER_URL = os.environ.get('ANTIAFK_STATS_URL', DEFAULT_SERVER_URL).rstrip('/')

SHARED_RESULTS = ('victory', 'defeat', 'tie', 'over')
MIN_DURATION = 120          # the server rejects shorter matches
SKILL_BATCH = 1000          # lobby skills per request (the server's limit)
LOBBY_BATCH = 100           # matches per upload request (the server's limit)
SESSION_BATCH = 50          # sessions per upload request (the server's limit)
BATCH_GAP = 60              # seconds between upload requests (the server takes one a minute)
TIMEOUT = 20
RETRY_MIN, RETRY_MAX = 60, 1800
HEARTBEAT_INTERVAL = 30     # seconds between heartbeats (the server may ask for another interval)
HEARTBEAT_MISSING = 300     # seconds between tries while the server has no heartbeat endpoint
HEARTBEAT_TIMEOUT = 5
FINAL_HEARTBEAT_TIMEOUT = 2  # the last heartbeat on close mustn't hold the window up

enabled = threading.Event()  # set by the app while sharing is turned on
_wake = threading.Event()
_stop = threading.Event()
_presence = None             # callable returning the bot's state for heartbeats (set_presence)
status = {'state': 'off', 'message': '', 'display_name': None, 'queued': 0, 'sent': 0}


def available():
    return bool(SERVER_URL)


def leaderboard_url():
    return SERVER_URL + '/'


def app_version():
    try:
        from version import VERSION  # written by the release build
        return VERSION
    except ImportError:
        return 'dev'


# -- protocol -------------------------------------------------------------------

def leading_zero_bits(digest):
    bits = 0
    for byte in digest:
        if byte:
            return bits + 8 - byte.bit_length()
        bits += 8
    return bits


def solve(challenge, bits, should_stop=lambda: False):
    """Find s so that SHA-256("<challenge>:<s>") starts with `bits` zero bits."""
    prefix = hashlib.sha256(f"{challenge}:".encode())
    n = 0
    while True:
        if n % 65536 == 0 and should_stop():
            return None
        h = prefix.copy()
        h.update(str(n).encode())
        if leading_zero_bits(h.digest()) >= bits:
            return str(n)
        n += 1


def sign(secret, timestamp, method, path, body):
    message = f"{timestamp}\n{method.upper()}\n{path}\n{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class ServerError(Exception):
    def __init__(self, status, error='', message='', retry_after=None):
        super().__init__(message or error or f"HTTP {status}")
        self.status, self.error, self.message, self.retry_after = status, error, message, retry_after


def request(method, path, body=None, identity=None, timeout=TIMEOUT):
    """Send a request; returns the JSON reply or raises ServerError (status 0: no connection)."""
    data = b'' if body is None else json.dumps(body, separators=(',', ':')).encode()
    headers = {'User-Agent': f'AntiAFK/{app_version()}', 'Accept': 'application/json'}
    if body is not None:
        headers['Content-Type'] = 'application/json'
    if identity:
        timestamp = str(int(time.time()))
        headers.update({'X-Client-Id': identity['client_id'], 'X-Timestamp': timestamp,
                        'X-Signature': sign(identity['secret'], timestamp, method, path, data)})
    req = urllib.request.Request(SERVER_URL + path, data=data if body is not None else None,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as e:
        try:
            reply = json.loads(e.read() or b'{}')
        except ValueError:
            reply = {}
        retry = e.headers.get('Retry-After')
        raise ServerError(e.code, reply.get('error', ''), reply.get('message', ''),
                          int(retry) if retry and retry.isdigit() else None)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ServerError(0, 'offline', str(getattr(e, 'reason', e)))


# -- local data (afk.db, see local_db.py) ----------------------------------------

def load_identity():
    """This server's identity (client_id, secret, display_name, enabled_at, ...) or {}."""
    try:
        return local_db.load_identity(SERVER_URL)
    except local_db.sqlite3.Error:
        return {}


def save_identity(identity):
    local_db.save_identity(SERVER_URL, identity)


def queued():
    try:
        return local_db.queued_count(SERVER_URL)
    except local_db.sqlite3.Error:
        return 0


def _player(player):
    # Only the name and team: player numbers aren't read from the scoreboard (the user's own
    # come from their Activision data export). Matches saved by older versions may have them.
    return {'name': player['name'], 'team': player.get('team')}


def _team_scores(team_scores):
    if team_scores is not None and len(team_scores) == 2 and all(
            isinstance(s, int) and not isinstance(s, bool) for s in team_scores):
        return [int(team_scores[0]), int(team_scores[1])]
    return None


def enqueue(game, started_at, duration, result, players, team_scores=None, final_read=False, match_id=None):
    """Queue a finished match for the leaderboard. Does nothing unless sharing is on.
    match_id: the match as saved in afk.db by the bot (its scoreboard data is updated
    there); without it the match is saved first. players: [{'name', 'team'}];
    team_scores: (your team, the other team) from the final scoreboard; final_read:
    whether the final scoreboard was read."""
    players = [_player(p) for p in players]
    team_scores = _team_scores(team_scores)
    try:
        if match_id is None:
            match_id = local_db.add_match(game, started_at, duration, result, players=players,
                                          team_scores=team_scores, final_read=final_read)
        else:
            local_db.update_match(match_id, players=players, team_scores=team_scores,
                                  final_read=bool(final_read))
        if not (available() and enabled.is_set()) or result not in SHARED_RESULTS or duration < MIN_DURATION:
            return False
        local_db.queue_match(match_id, SERVER_URL)
        status['queued'] = local_db.queued_count(SERVER_URL)
    except local_db.sqlite3.Error as e:
        print(f"   Couldn't queue the match for the leaderboard: {e}")
        return False
    _wake.set()
    return True


def _payload(match):
    """What the server gets for one match (an item of POST /v1/lobbies/batch)."""
    record = {'id': match['id'], 'game': match['game'], 'started_at': round(match['started_at'], 1),
              'duration_s': int(match['duration_s']), 'result': match['result'], 'app_version': app_version(),
              'players': [_player(p) for p in (match['players'] or [])], 'final_read': bool(match['final_read'])}
    team_scores = _team_scores(match['team_scores'])
    if team_scores is not None:
        record['team_scores'] = team_scores
    if not match['precise']:  # imported from an old matches.csv: minute precision, no scoreboard
        record['from_csv'] = True
        record['players'] = []
    return record


def shared_lobbies():
    """Lobbies this server took from this app: [{id, game, started_at, duration_s, result}]."""
    return [{key: m[key] for key in ('id', 'game', 'started_at', 'duration_s', 'result')}
            for m in local_db.shared_matches(SERVER_URL)]


def send_lobby_skills(items):
    """Send [{'lobby_id', 'skill', 'mode', 'map'}] for lobbies already shared. Returns how
    many the server accepted. Raises ServerError (e.g. 429 with retry_after)."""
    identity = load_identity()
    if not (available() and identity.get('client_id')):
        raise ServerError(0, 'not_registered', "Sharing isn't set up yet.")
    accepted = 0
    for i in range(0, len(items), SKILL_BATCH):
        batch = [{'lobby_id': item['lobby_id'], 'skill': item['skill'],
                  'mode': item.get('mode'), 'map': item.get('map')} for item in items[i:i + SKILL_BATCH]]
        reply = request('POST', '/v1/lobby-skills', {'lobbies': batch}, identity)
        accepted += int(reply.get('accepted', 0))
    return accepted


def queue_backlog():
    """Queue every shareable match this app recorded but never shared: matches played
    before sharing was on, while it was off, and those imported from an old matches.csv.
    They go out through the same batches as new matches. Needs sharing on and an identity.
    Returns how many were queued."""
    if not (available() and enabled.is_set() and load_identity().get('client_id')):
        return 0
    try:
        count = local_db.queue_unshared(SERVER_URL, SHARED_RESULTS, MIN_DURATION)
        status['queued'] = local_db.queued_count(SERVER_URL)
    except local_db.sqlite3.Error as e:
        print(f"   Couldn't queue earlier matches for the leaderboard: {e}")
        return 0
    if count:
        print(f"Sending {count} earlier match{'es' if count != 1 else ''} to the leaderboard.")
        _wake.set()
    queue_sessions()
    return count


def queue_sessions():
    """Queue every finished session not shared yet (it goes out after the matches).
    Needs sharing on and an identity. Returns how many were queued."""
    if not (available() and enabled.is_set() and load_identity().get('client_id')):
        return 0
    try:
        count = local_db.queue_sessions(SERVER_URL, MIN_DURATION)
    except local_db.sqlite3.Error as e:
        print(f"   Couldn't queue sessions for the leaderboard: {e}")
        return 0
    if count:
        _wake.set()
    return count


# -- background uploader --------------------------------------------------------

def _set(state, message=''):
    status['state'], status['message'] = state, message


def _wait(seconds):
    """Sleep, waking early when a match is queued or sharing is switched. False on stop."""
    _wake.clear()
    _wake.wait(seconds)
    return not _stop.is_set()


def register():
    """Get an identity from the server (solves the proof-of-work puzzle)."""
    _set('registering', "Getting a leaderboard name (can take up to a minute)…")
    challenge = request('GET', '/v1/challenge')
    solution = solve(challenge['challenge'], int(challenge['bits']),
                     should_stop=lambda: _stop.is_set() or not enabled.is_set())
    if solution is None:
        return None
    reply = request('POST', '/v1/register', {'challenge': challenge['challenge'], 'solution': solution,
                                             'app_version': app_version()})
    mine = {**load_identity(), 'client_id': reply['client_id'], 'secret': reply['secret'],
            'display_name': reply['display_name']}
    identity = local_db.claim_identity(SERVER_URL, mine)
    if identity.get('client_id') != mine['client_id']:  # another copy registered first: use that one
        print(f"Already on the leaderboard as {identity['display_name']}.")
    else:
        print(f"Joined the leaderboard as {identity['display_name']}.")
    queue_backlog()
    return identity


def step():
    """Do the next piece of work. Returns seconds to wait before the next step."""
    identity = load_identity()
    if not identity.get('client_id'):
        if register() is None:
            return 1
        return 0
    status['display_name'] = identity['display_name']
    return send_batch(identity)


def send_batch(identity):
    """Send the oldest queued matches (up to LOBBY_BATCH) in one request. Returns seconds to
    wait before the next step."""
    matches = local_db.queued_matches(SERVER_URL, limit=LOBBY_BATCH)
    if not matches:
        status['queued'] = 0
        return send_sessions(identity)
    try:
        reply = request('POST', '/v1/lobbies/batch', {'lobbies': [_payload(m) for m in matches]}, identity)
    except ServerError as e:
        if e.status == 429:
            status['queued'] = local_db.queued_count(SERVER_URL)
            _set('ready', f"{status['queued']} waiting to send")
            return max(30, e.retry_after or BATCH_GAP)
        raise  # anything else is about the whole request: back off and try again later
    results = reply.get('results') or []
    by_id = {r.get('id'): r for r in results if isinstance(r, dict)}
    later, skipped = [], []
    for i, match in enumerate(matches):
        result = by_id.get(match['id'])
        if result is None and i < len(results) and isinstance(results[i], dict) and not results[i].get('id'):
            result = results[i]  # results come in the request's order
        outcome = (result or {}).get('status')
        if outcome in ('accepted', 'duplicate'):  # a duplicate is one the server already has
            local_db.mark_shared(match['id'], 'sent', SERVER_URL)
            status['sent'] += 1
        elif outcome == 'rejected':  # the server will never take this one
            local_db.mark_shared(match['id'], 'skipped', SERVER_URL)
            skipped.append(result.get('message') or result.get('error') or 'rejected')
        elif outcome == 'later':  # over the daily limit: stays queued
            later.append(int(result.get('retry_after') or BATCH_GAP))
        # no (known) result: stays queued and goes out with a later batch
    if skipped:
        print(f"   The leaderboard skipped {len(skipped)} match{'es' if len(skipped) != 1 else ''}: {skipped[0]}")
    status['queued'] = local_db.queued_count(SERVER_URL)
    if later:
        _set('ready', f"{status['queued']} waiting to send")
        return max(BATCH_GAP, max(later))
    if status['queued']:
        _set('ready', f"{status['queued']} waiting to send")
        return BATCH_GAP
    _set('ready', '')
    return 0


def unreachable(status):
    """Whether an HTTP status means the server can't be reached right now: no connection, a
    gateway error, or Cloudflare's own errors (520-530, e.g. 530 while the server is off)."""
    return status == 0 or status in (502, 503, 504) or 520 <= status <= 530


def _session_payload(session):
    return {'id': session['id'], 'game': session['game'], 'started_at': round(session['started_at'], 1),
            'ended_at': round(session['ended_at'], 1), 'matches': int(session['matches']),
            'match_time_s': int(session['match_time_s']), 'kicks': int(session['kicks']),
            'app_version': app_version()}


def send_sessions(identity):
    """Send the oldest queued sessions (once no match is waiting). Returns seconds to wait
    before the next step."""
    sessions = local_db.queued_sessions(SERVER_URL, limit=SESSION_BATCH)
    if not sessions:
        _set('ready', '')
        return 3600
    try:
        reply = request('POST', '/v1/sessions', {'sessions': [_session_payload(s) for s in sessions]}, identity)
    except ServerError as e:
        if e.status in (404, 405):  # an older server without sessions: keep them for later
            _set('ready', '')
            return 3600
        if e.status == 429:
            return max(30, e.retry_after or BATCH_GAP)
        raise
    by_id = {r.get('id'): r for r in reply.get('results') or [] if isinstance(r, dict)}
    later = []
    for session in sessions:
        result = by_id.get(session['id']) or {}
        if result.get('status') in ('accepted', 'duplicate'):
            local_db.mark_session_shared(session['id'], 'sent')
        elif result.get('status') == 'rejected':
            local_db.mark_session_shared(session['id'], 'skipped')
        elif result.get('status') == 'later':
            later.append(int(result.get('retry_after') or BATCH_GAP))
    _set('ready', '')
    if later:
        return max(BATCH_GAP, max(later))
    return 0 if len(sessions) == SESSION_BATCH else 3600


def run():
    """Uploader thread: idles while sharing is off."""
    retry = RETRY_MIN
    while not _stop.is_set():
        if not (available() and enabled.is_set()):
            _set('off')
            _wait(5)
            continue
        try:
            delay = step()
            retry = RETRY_MIN
        except ServerError as e:
            if e.status == 401 and e.error == 'unknown_client':
                save_identity({})
                delay = 0  # the server forgot us (reset or deleted): register again
            elif e.error == 'clock_skew':
                _set('error', "Your computer's clock is wrong, so the leaderboard rejects matches.")
                delay = 600
            else:
                _set('error', "Can't reach the leaderboard; trying again later." if unreachable(e.status)
                     else f"Leaderboard error: {e.message or e.error or e.status}")
                delay, retry = retry, min(retry * 2, RETRY_MAX)
        except (KeyError, TypeError, ValueError, OSError, local_db.sqlite3.Error) as e:
            _set('error', f"Leaderboard error: {e}")
            delay, retry = retry, min(retry * 2, RETRY_MAX)
        if delay and not _wait(delay):
            return


# -- presence heartbeat ------------------------------------------------------------

STOPPED_PRESENCE = {'state': 'stopped', 'game': None, 'match_started_at': None, 'session_started_at': None,
                    'matches_this_session': 0}
_heartbeat = {'next_at': 0.0, 'kind': None, 'strict': False}  # strict: wait even if the state changes


def set_presence(source):
    """`source()` returns what the bot is doing: anti_afk.presence."""
    global _presence
    _presence = source


def _kind(state):
    """Coarse state: a change between these is sent right away."""
    return state if state in ('stopped', 'paused') else 'running'


def heartbeat_payload():
    data = {**STOPPED_PRESENCE, **(_presence() if _presence else {})}
    payload = {key: data[key] for key in STOPPED_PRESENCE}
    payload['app_version'] = app_version()
    return payload


def send_heartbeat(payload, timeout=HEARTBEAT_TIMEOUT):
    """Send one heartbeat. Returns (seconds until the next one, whether a state change may
    come sooner). Quiet: a server without the endpoint, no connection or any error just
    means trying again later."""
    identity = load_identity()
    if not identity.get('client_id'):
        return HEARTBEAT_INTERVAL, False
    try:
        reply = request('POST', '/v1/heartbeat', payload, identity, timeout=timeout)
    except ServerError as e:
        if e.status in (404, 405):  # an older server without heartbeats
            return HEARTBEAT_MISSING, True
        if e.status == 429:
            return max(HEARTBEAT_INTERVAL, e.retry_after or HEARTBEAT_INTERVAL), True
        return HEARTBEAT_INTERVAL, False
    try:
        interval = int(reply.get('interval') or HEARTBEAT_INTERVAL)
    except (TypeError, ValueError, AttributeError):
        interval = HEARTBEAT_INTERVAL
    return min(max(interval, 5), 3600), False


def heartbeat_tick(now=None):
    """One pass of the heartbeat thread: send when due, or right away when the bot starts,
    stops or pauses. Returns whether it sent one."""
    now = time.time() if now is None else now
    beat = _heartbeat
    if not (available() and enabled.is_set() and _presence is not None and load_identity().get('client_id')):
        beat.update(next_at=0.0, kind=None, strict=False)
        return False
    payload = heartbeat_payload()
    kind = _kind(payload['state'])
    changed = beat['kind'] is not None and kind != beat['kind']
    if now < beat['next_at'] and not (changed and not beat['strict']):
        return False
    interval, strict = send_heartbeat(payload)
    beat.update(next_at=now + interval, kind=kind, strict=strict)
    return True


def final_heartbeat(timeout=FINAL_HEARTBEAT_TIMEOUT):
    """Tell the server the bot stopped (sharing turned off, or the app closing)."""
    if available() and load_identity().get('client_id'):
        send_heartbeat({**STOPPED_PRESENCE, 'app_version': app_version()}, timeout=timeout)
    _heartbeat.update(next_at=0.0, kind=None, strict=False)


def run_heartbeat():
    """Heartbeat thread: checks the bot's state every second, sends when due or changed."""
    while not _stop.is_set():
        try:
            heartbeat_tick()
        except (ServerError, OSError, KeyError, TypeError, ValueError, local_db.sqlite3.Error):
            pass  # never let the heartbeat stop the app; try again next second
        _stop.wait(1)


def start():
    _stop.clear()
    try:
        closed = local_db.close_open_sessions()  # left open by a run that didn't stop normally
        if closed:
            print(f"Closed {closed} session{'s' if closed != 1 else ''} the app didn't get to stop.")
    except local_db.sqlite3.Error as e:
        print(f"   Couldn't check for unfinished sessions: {e}")
    status['queued'] = queued()
    identity = load_identity()
    status['display_name'] = identity.get('display_name')
    queue_backlog()
    threading.Thread(target=run, daemon=True, name='stats-upload').start()
    threading.Thread(target=run_heartbeat, daemon=True, name='stats-heartbeat').start()


def shutdown():
    """The app is closing: send a last 'stopped' heartbeat (at most ~2 s) and stop."""
    try:
        if enabled.is_set():
            final_heartbeat()
    except (ServerError, OSError, local_db.sqlite3.Error):
        pass
    _stop.set()
    _wake.set()


def set_enabled(on):
    was_on = enabled.is_set()
    if on:
        enabled.set()
        if not was_on:
            queue_backlog()  # what was played while sharing was off goes out too
    else:
        enabled.clear()
        if was_on:  # sharing turned off: say so once, without holding up the window
            threading.Thread(target=lambda: _quietly(final_heartbeat), daemon=True,
                             name='stats-final-heartbeat').start()
    _wake.set()


def _quietly(task):
    try:
        task()
    except (ServerError, OSError, local_db.sqlite3.Error):
        pass
