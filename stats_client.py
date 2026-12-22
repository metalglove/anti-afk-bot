"""Shares finished matches and who played in them with the leaderboard server.

Always on:
- The app gets an anonymous identity once: the server hands out a puzzle that takes
  up to a minute of CPU to solve, and returns an id, a secret and a random name.
  They're kept in afk.db (local_db.py), per server.
- Every finished match (victory, defeat, tie) saved by the bot is queued in afk.db with
  the names and teams read from its scoreboard, and sent in the background in batches of
  up to 100, newest first (one batch a minute; the server takes at most 480 matches a day
  per identity, and says when to send the rest; a new match doesn't skip that wait). A
  match it calls implausible is skipped. When it refuses a whole batch, the halves go on
  their own, down to the one match it won't take, which is skipped.
- Every AFK session (Start to Stop, saved in afk.db by the bot) is queued when it ends
  and sent with each batch of matches, up to 50 at once: game, start, end, matches, time
  in matches and kicks. One the app didn't get to stop (a crash, a power cut) is closed
  at the next start with what it had at its last match.
- While the app is open, a heartbeat tells the server every 30 s what the bot is doing
  (state, game, match and session start, matches this session), so the maintainer can
  see who is AFKing right now. The server doesn't store that. It also has the app version
  and an ID of this PC (pc_id.py), which the server does keep.
- Matches played before sharing was on, or while it was off (including those imported
  from an old matches.csv), are queued too and go out in the same batches
  (queue_backlog); CSV ones are marked from_csv and have no scoreboard names.
- Every match the server took stays marked in afk.db, so a later Activision data export
  can be matched to it on this computer (skill_import.py). Only the skill for those
  lobbies is sent (send_pending_skills, also for matches the server gets after the
  import); the export itself never leaves the computer.

Requests are signed with the secret (see sign()); the server side of this protocol is
in the anti-afk-server repository and must stay compatible with it.
"""
import hashlib
import hmac
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import local_db
import net
import pc_id

# The public server. From source ANTIAFK_STATS_URL overrides it (local testing); empty turns sharing off.
DEFAULT_SERVER_URL = 'https://reverseboost.me'
SERVER_URL = (DEFAULT_SERVER_URL if getattr(sys, 'frozen', False)
              else os.environ.get('ANTIAFK_STATS_URL', DEFAULT_SERVER_URL)).rstrip('/')

SHARED_RESULTS = ('victory', 'defeat', 'tie', 'over')
MIN_DURATION = 120          # the server rejects shorter matches
SKILL_BATCH = 1000          # lobby skills per request (the server's limit)
LOBBY_BATCH = 100           # matches per upload request (the server's limit)
SESSION_BATCH = 50          # sessions per upload request (the server's limit)
BATCH_GAP = 60              # seconds between upload requests (the server takes one a minute)
DAILY_LIMIT = 480           # matches the server takes per identity in 24 hours
IDLE = 3600                 # seconds to sleep when nothing waits (a new match wakes the uploader)
REFUSED = (400, 413, 422)   # the server refused a whole request: something in it is bad
MAX_REFUSED_IN_A_ROW = 5    # more single items refused than this, with nothing taken: the server's at fault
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
# What the server said about when to send again, per kind ('lobbies', 'sessions', 'skills'):
# the _clock() time before which nothing of that kind is sent. Waking the uploader doesn't skip it.
_not_before = {}
_clock = time.monotonic      # a change of the computer's clock can't stretch or skip a wait
# Match ids to send next after the server refused a whole batch (halves, the next one last),
# and while those halves go: the single matches it refused, and whether it took any half. Only
# when it took others are the refused ones skipped; if it took none, the server's at fault.
_split = []
_splitting = {'active': False, 'ids': [], 'error': None, 'taken': False}
_skills_lock = threading.Lock()  # the uploader and an import send pending skills one at a time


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
        with net.urlopen(req, timeout=timeout) as response:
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


NAMES_WINDOW_HEIGHT = 900  # names from a lower game window are misread too often to send


def _payload(match):
    """What the server gets for one match (an item of POST /v1/lobbies/batch)."""
    record = {'id': match['id'], 'game': match['game'], 'started_at': round(match['started_at'], 1),
              'duration_s': int(match['duration_s']), 'result': match['result'], 'app_version': app_version(),
              'players': [_player(p) for p in (match['players'] or [])], 'final_read': bool(match['final_read'])}
    team_scores = _team_scores(match['team_scores'])
    if team_scores is not None:
        record['team_scores'] = team_scores
    if match.get('window_h'):
        record['window'] = [match['window_w'], match['window_h']]
        if match['window_h'] < NAMES_WINDOW_HEIGHT:
            record['players'] = []
    if not match['precise']:  # imported from an old matches.csv: minute precision, no scoreboard
        record['from_csv'] = True
        record['players'] = []
    return record


def shared_lobbies():
    """Lobbies this server took from this app: [{id, game, started_at, duration_s, result}]."""
    return [{key: m[key] for key in ('id', 'game', 'started_at', 'duration_s', 'result')}
            for m in local_db.shared_matches(SERVER_URL)]


def pending_skill_count():
    """How many skill ratings wait to be sent: matched to a match this server already has."""
    try:
        return local_db.pending_skill_count(SERVER_URL)
    except local_db.sqlite3.Error:
        return 0


def send_pending_skills(identity=None, max_batches=None):
    """Send the skill ratings of matches this server already has and that weren't sent yet,
    up to SKILL_BATCH a request (at most `max_batches` requests). Each request the server
    takes is marked sent right away. Returns (how many were sent, the ServerError that
    stopped it or None); a 429 holds skills back for as long as the server asks."""
    identity = identity or load_identity()
    if not (available() and identity.get('client_id')):
        return 0, ServerError(0, 'not_registered', "Sharing isn't set up yet.")
    tally = {'sent': 0}
    with _skills_lock:
        batches = 0
        while max_batches is None or batches < max_batches:
            held = _held('skills')
            if held:
                return tally['sent'], ServerError(429, 'rate_limited', 'Too many skill submissions.', math.ceil(held))
            items = local_db.pending_skills(SERVER_URL, limit=SKILL_BATCH)
            if not items:
                break
            refused = {'ids': [], 'error': None, 'taken': False}
            try:
                _post_skills(identity, items, tally, refused)
            except ServerError as e:
                if e.status == 429:
                    _hold('skills', max(30, e.retry_after or 600))
                return tally['sent'], e
            if refused['ids']:
                if not refused['taken']:  # it took none of them: the server's at fault, keep them
                    return tally['sent'], refused['error']
                # It took the others, so these ratings are what it won't take: don't send them again.
                local_db.mark_skill_sent(refused['ids'])
                print(f"   The leaderboard refused {len(refused['ids'])} skill rating"
                      f"{'s' if len(refused['ids']) != 1 else ''}, so they won't be sent: {_reason(refused['error'])}")
            batches += 1
    return tally['sent'], None


def _reason(error):
    return error.message or error.error or error.status


def _post_skills(identity, items, tally, refused):
    """Send one request of skill ratings and mark them sent. When the server refuses the
    whole request, send each half on its own, down to the single ratings it won't take,
    which are collected in refused['ids'] (the caller drops them only if the server took
    others: refused['taken']). Raises once more than MAX_REFUSED_IN_A_ROW single ratings were
    refused with none taken: the server refuses everything, so nothing is dropped."""
    body = {'lobbies': [{'lobby_id': item['lobby_id'], 'skill': item['skill'],
                         'mode': item.get('mode') or None, 'map': item.get('map') or None} for item in items]}
    try:
        reply = request('POST', '/v1/lobby-skills', body, identity)
    except ServerError as e:
        if e.status not in REFUSED or e.error == 'clock_skew':
            raise
        if len(items) > 1:
            half = len(items) // 2
            _post_skills(identity, items[:half], tally, refused)
            _post_skills(identity, items[half:], tally, refused)
            return
        refused['ids'].append(items[0]['lobby_id'])
        refused['error'] = e
        if not refused['taken'] and len(refused['ids']) > MAX_REFUSED_IN_A_ROW:
            raise  # it refuses everything: keep them until it takes something again
        return
    if not isinstance(reply, dict):
        raise ServerError(200, 'bad_reply', "The leaderboard sent an unexpected reply.")
    local_db.mark_skill_sent([item['lobby_id'] for item in items])
    tally['sent'] += len(items)
    refused['taken'] = True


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


def wake():
    """Have the uploader look for work now (it still keeps to what the server asked)."""
    _wake.set()


def _wait(seconds):
    """Sleep, waking early when a match is queued or sharing is switched. False on stop."""
    _wake.wait(seconds)
    return not _stop.is_set()


def _hold(kind, seconds):
    """Send nothing of `kind` for `seconds`, as the server asked."""
    _not_before[kind] = _clock() + seconds


def _held(kind):
    """Seconds before `kind` may be sent again (0: right away)."""
    return max(0.0, _not_before.get(kind, 0.0) - _clock())


def reset_holds():
    """Forget what the server asked (a new identity starts afresh)."""
    _not_before.clear()
    _split.clear()
    _splitting.update(active=False, ids=[], error=None, taken=False)


def _duration(seconds):
    if seconds < 90 * 60:
        minutes = max(1, round(seconds / 60))
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    if seconds < 36 * 3600:
        hours = round(seconds / 3600)
        return f"{hours} hour{'s' if hours != 1 else ''}"
    days = round(seconds / 86400)
    return f"{days} day{'s' if days != 1 else ''}"


def wait_estimate(queued=None):
    """About how long the queued matches take to reach the leaderboard, e.g. "about 4 days
    (the leaderboard takes 480 a day)", or '' when they fit in one batch."""
    queued = status['queued'] if queued is None else queued
    if queued <= LOBBY_BATCH:
        return ''
    held = _held('lobbies')
    if queued > DAILY_LIMIT:
        seconds, daily = max(held, queued / DAILY_LIMIT * 86400), True
    else:  # one batch a minute, unless the server is holding them for the daily limit
        seconds, daily = max(held, (math.ceil(queued / LOBBY_BATCH) - 1) * BATCH_GAP), held > BATCH_GAP
    text = f"about {_duration(seconds)}"
    return text + f" (the leaderboard takes {DAILY_LIMIT} a day)" if daily else text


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
    reset_holds()
    queue_backlog()
    return identity


def step():
    """Do the next piece of work: a batch of matches, then a batch of sessions and of skill
    ratings, each when it's due. Returns seconds to wait before the next step."""
    identity = load_identity()
    if not identity.get('client_id'):
        if register() is None:
            return 1
        return 0
    status['display_name'] = identity['display_name']
    waits = [send_batch(identity), send_sessions(identity), send_skills(identity)]
    _set('ready', f"{status['queued']} waiting to send" if status['queued'] else '')
    waits = [wait for wait in waits if wait is not None]
    return min(waits) if waits else IDLE


def _reply(reply):
    if not isinstance(reply, dict):
        raise ServerError(200, 'bad_reply', "The leaderboard sent an unexpected reply.")
    results = reply.get('results') or []
    if not isinstance(results, list):
        raise ServerError(200, 'bad_reply', "The leaderboard sent an unexpected reply.")
    return results


def _next_matches():
    """The next matches to send: what's left of a batch the server refused, else the newest
    queued ones (live matches show up right away while older ones trickle in)."""
    while _split:
        ids = _split.pop()
        matches = [m for m in map(local_db.get_match, ids)
                   if m and m['share_state'] == 'queued' and m['server'] == SERVER_URL]
        if matches:
            return matches
    if _splitting['active']:
        _settle_refused()
    return local_db.queued_matches(SERVER_URL, limit=LOBBY_BATCH, newest_first=True)


def _settle_refused():
    """All halves of a refused batch went. Skip the single matches the server refused, but
    only if it took others: then they're what it won't take. If it took none, it's the
    server's fault: keep them all queued and back off (raises the server's error)."""
    ids, error, taken = _splitting['ids'], _splitting['error'], _splitting['taken']
    _splitting.update(active=False, ids=[], error=None, taken=False)
    if not ids:
        return
    if not taken:
        raise error
    for match_id in ids:
        local_db.mark_shared(match_id, 'skipped', SERVER_URL)
    print(f"   The leaderboard refused {len(ids)} match{'es' if len(ids) != 1 else ''}, so "
          f"{'they were' if len(ids) != 1 else 'it was'} skipped: {_reason(error)}")


def _refuse(matches, error):
    """The server refused a whole batch: send each half on its own next, down to the single
    matches it won't take (skipped once the halves are done, if it took others)."""
    if not _splitting['active']:
        _splitting.update(active=True, ids=[], error=None, taken=False)
    if len(matches) > 1:
        half = len(matches) // 2
        _split.append([m['id'] for m in matches[half:]])
        _split.append([m['id'] for m in matches[:half]])
        return
    _splitting['ids'].append(matches[0]['id'])
    _splitting['error'] = error
    if not _splitting['taken'] and len(_splitting['ids']) > MAX_REFUSED_IN_A_ROW:
        # It refuses everything: skip nothing, keep them queued until it takes a batch again.
        _split.clear()
        _splitting.update(active=False, ids=[], error=None, taken=False)
        raise error


def send_batch(identity):
    """Send the newest queued matches (up to LOBBY_BATCH) in one request. Returns seconds
    before the next batch may go, or None when no match waits."""
    held = _held('lobbies')
    if held:
        status['queued'] = local_db.queued_count(SERVER_URL)
        return held if status['queued'] else None
    matches = _next_matches()
    if not matches:
        status['queued'] = 0
        return None
    try:
        reply = request('POST', '/v1/lobbies/batch', {'lobbies': [_payload(m) for m in matches]}, identity)
    except ServerError as e:
        if e.status == 429:
            wait = max(30, e.retry_after or BATCH_GAP)
            _hold('lobbies', wait)
            status['queued'] = local_db.queued_count(SERVER_URL)
            return wait
        if e.status in REFUSED and e.error != 'clock_skew':
            _refuse(matches, e)  # a refused request doesn't count as the minute's batch
            status['queued'] = local_db.queued_count(SERVER_URL)
            return 0 if status['queued'] else None
        raise  # anything else is about the whole request: back off and try again later
    _hold('lobbies', BATCH_GAP)  # the server takes one batch a minute
    if _splitting['active']:
        _splitting['taken'] = True
    results = _reply(reply)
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
        wait = max(BATCH_GAP, max(later))
        _hold('lobbies', wait)
        return wait
    return BATCH_GAP if status['queued'] else None


def unreachable(status):
    """Whether an HTTP status means the server can't be reached right now: no connection, a
    gateway error, or Cloudflare's own errors (520-530, e.g. 530 while the server is off)."""
    return status == 0 or status in (502, 503, 504) or 520 <= status <= 530


def _session_payload(session):
    unknown = session.get('unknown_screens')
    extra = {} if unknown is None else {'unknown_screens': int(unknown)}
    return {**extra, 'id': session['id'], 'game': session['game'], 'started_at': round(session['started_at'], 1),
            'ended_at': round(session['ended_at'], 1), 'matches': int(session['matches']),
            'match_time_s': int(session['match_time_s']), 'kicks': int(session['kicks']),
            'app_version': app_version()}


def send_sessions(identity):
    """Send the oldest queued sessions (up to SESSION_BATCH; they don't wait for the matches).
    Returns seconds before the next ones may go, or None when none wait."""
    sessions = local_db.queued_sessions(SERVER_URL, limit=SESSION_BATCH)
    if not sessions:
        return None
    held = _held('sessions')
    if held:
        return held
    try:
        reply = request('POST', '/v1/sessions', {'sessions': [_session_payload(s) for s in sessions]}, identity)
    except ServerError as e:
        if e.status in (404, 405):  # an older server without sessions: keep them for later
            _hold('sessions', IDLE)
            return IDLE
        if e.status == 429:
            wait = max(30, e.retry_after or BATCH_GAP)
            _hold('sessions', wait)
            return wait
        raise
    by_id = {r.get('id'): r for r in _reply(reply) if isinstance(r, dict)}
    later, marked = [], 0
    for session in sessions:
        result = by_id.get(session['id']) or {}
        if result.get('status') in ('accepted', 'duplicate'):
            local_db.mark_session_shared(session['id'], 'sent')
            marked += 1
        elif result.get('status') == 'rejected':
            local_db.mark_session_shared(session['id'], 'skipped')
            marked += 1
        elif result.get('status') == 'later':
            later.append(int(result.get('retry_after') or BATCH_GAP))
    if later:
        wait = max(BATCH_GAP, max(later))
        _hold('sessions', wait)
        return wait
    return 0 if marked and len(sessions) == SESSION_BATCH else None


def send_skills(identity):
    """Send one request of pending skill ratings (matches the server got after an export was
    imported, too). Returns seconds before the next may go, or None when none wait."""
    if not local_db.pending_skill_count(SERVER_URL):
        return None
    held = _held('skills')
    if held:
        return held
    _, error = send_pending_skills(identity, max_batches=1)
    if error is not None:
        if error.status == 429:
            return _held('skills') or BATCH_GAP
        if error.status in (404, 405):  # an older server without skill ratings
            _hold('skills', IDLE)
            return IDLE
        raise error
    return 0 if local_db.pending_skill_count(SERVER_URL) else None


def run():
    """Uploader thread: idles while sharing is off. Never ends before shutdown()."""
    retry = RETRY_MIN
    while not _stop.is_set():
        _wake.clear()  # a wake while this step runs starts the next one right away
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
        except Exception as e:  # anything else: say so and try again later, but never stop
            print(f"   Leaderboard upload error: {type(e).__name__}: {e}")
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
    if pc_id.pc_id():  # a hash, never the GUID itself
        payload['device'] = pc_id.pc_id()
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


def close_unfinished_sessions():
    """Close sessions a run that didn't stop normally left open (a crash, a power cut), so
    they can be sent. Call when the app starts, before the bot can start a new session (not
    from start(), which may run later, after the sharing notice). Returns how many."""
    try:
        closed = local_db.close_open_sessions()
    except local_db.sqlite3.Error as e:
        print(f"   Couldn't check for unfinished sessions: {e}")
        return 0
    if closed:
        print(f"Closed {closed} session{'s' if closed != 1 else ''} the app didn't get to stop.")
    return closed


def start():
    _stop.clear()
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
