"""Tests for sharing matches with the leaderboard. Run with: python -m unittest discover tests"""
import hashlib
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import local_db  # noqa: E402
import stats_client  # noqa: E402

try:
    import anti_afk  # noqa: E402
except ImportError:  # not on Windows: the input libraries aren't installed; they aren't needed here
    sys.modules.setdefault('pydirectinput', types.ModuleType('pydirectinput'))
    keyboard = types.ModuleType('pynput.keyboard')
    keyboard.Controller = keyboard.Listener = object
    keyboard.Key = types.SimpleNamespace(f8='f8', f9='f9')
    sys.modules.setdefault('pynput', types.ModuleType('pynput'))
    sys.modules.setdefault('pynput.keyboard', keyboard)
    import anti_afk  # noqa: E402

try:
    import app  # noqa: E402
except ImportError:  # not on Windows: the window toolkit isn't installed
    app = None


SERVER = 'https://afk.test'


def use_temp_db(test):
    """Give a test its own afk.db (and matches.csv path) in a temporary folder."""
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    for attr, name in (('DB_FILE', 'afk.db'), ('CSV_FILE', 'matches.csv')):
        patcher = patch.object(local_db, attr, os.path.join(directory.name, name))
        patcher.start()
        test.addCleanup(patcher.stop)
    return directory.name


class FakeClock:
    """Stands in for stats_client._clock: time only moves when a test says so."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds or 0


def use_fake_clock(test):
    """Start a test with no waits held from another test, on a clock it controls."""
    clock = FakeClock()
    patcher = patch.object(stats_client, '_clock', clock)
    patcher.start()
    test.addCleanup(patcher.stop)
    stats_client.reset_holds()
    test.addCleanup(stats_client.reset_holds)
    return clock


class TempFiles(unittest.TestCase):
    def setUp(self):
        self.dir_name = use_temp_db(self)
        self.clock = use_fake_clock(self)
        server = patch.object(stats_client, 'SERVER_URL', SERVER)
        server.start()
        self.addCleanup(server.stop)
        stats_client.enabled.set()
        self.addCleanup(stats_client.enabled.clear)


class Protocol(unittest.TestCase):
    def test_signature_matches_the_server(self):
        # Same vector as anti-afk-server's security.signature().
        self.assertEqual(stats_client.sign('s3cret', '1700000000', 'post', '/v1/lobbies', b'{"a":1}'),
                         '24b56256ea9ffba2c0830c86e53c82cd26d5e0fa25682ad5f9e85739a99f332e')

    def test_proof_of_work(self):
        solution = stats_client.solve('abc.def', 12)
        digest = hashlib.sha256(f"abc.def:{solution}".encode()).digest()
        self.assertGreaterEqual(stats_client.leading_zero_bits(digest), 12)
        self.assertIsNone(stats_client.solve('abc.def', 64, should_stop=lambda: True))


class Outbox(TempFiles):
    def test_only_finished_matches_are_queued_while_sharing_is_on(self):
        self.assertTrue(stats_client.enqueue('cod24-cod.exe', time.time() - 700, 600, 'victory',
                                             [{'name': 'Alpha', 'team': 'ally'}]))
        self.assertFalse(stats_client.enqueue('cod24-cod.exe', time.time(), 600, 'left', []))
        self.assertFalse(stats_client.enqueue('cod24-cod.exe', time.time(), 30, 'defeat', []))
        stats_client.enabled.clear()
        self.assertFalse(stats_client.enqueue('cod24-cod.exe', time.time(), 600, 'defeat', []))
        self.assertEqual(stats_client.queued(), 1)

    def test_queue_has_no_limit(self):
        for i in range(250):
            stats_client.enqueue('cod.exe', 1000.0 + i * 700, 600, 'victory', [])
        self.assertEqual(stats_client.queued(), 250)
        self.assertEqual(local_db.queued_matches(SERVER)[0]['started_at'], 1000.0)  # nothing dropped
        self.assertFalse(any(m['share_state'] == 'skipped' for m in local_db.matches()))

    def test_final_scoreboard_payload(self):
        # Numbers in a match saved by an older version aren't sent: names and teams only.
        players = [{'name': 'Alpha', 'team': 'ally', 'stats': {'score': 3895, 'time': 7}},
                   {'name': 'Bravo', 'team': 'enemy'}, {'name': 'Early', 'team': None}]
        stats_client.enqueue('cod24-cod.exe', time.time() - 1400, 600, 'victory', players,
                             team_scores=(97, 250), final_read=True)
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'defeat', [{'name': 'Alpha', 'team': 'ally'}])
        final, plain = [stats_client._payload(m) for m in local_db.queued_matches(SERVER)]
        self.assertEqual(final['players'], [{'name': 'Alpha', 'team': 'ally'},
                                            {'name': 'Bravo', 'team': 'enemy'}, {'name': 'Early', 'team': None}])
        self.assertEqual((final['team_scores'], final['final_read']), ([97, 250], True))
        self.assertEqual(plain['players'], [{'name': 'Alpha', 'team': 'ally'}])
        self.assertNotIn('team_scores', plain)
        self.assertIs(plain['final_read'], False)

    def test_csv_matches_are_sent_without_scoreboard_and_marked(self):
        csv = local_db.add_match('cod.exe', 1000.0, 600, 'victory', precise=False,
                                 players=[{'name': 'Alpha', 'team': 'ally'}])
        live = local_db.add_match('cod.exe', 3000.0, 600, 'defeat', players=[{'name': 'Alpha', 'team': 'ally'}])
        old, new = stats_client._payload(local_db.get_match(csv)), stats_client._payload(local_db.get_match(live))
        self.assertEqual((old['from_csv'], old['players']), (True, []))
        self.assertNotIn('from_csv', new)
        self.assertEqual(new['players'], [{'name': 'Alpha', 'team': 'ally'}])


class Backlog(TempFiles):
    """Matches never shared (from before sharing, while it was off, or from matches.csv) go
    out through the normal batches."""

    def identity(self):
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'Idle-Otter-1234'})

    def add_old_matches(self):
        self.csv = local_db.add_match('cod.exe', time.time() - 90000, 600, 'victory', precise=False)
        self.off = local_db.add_match('cod24-cod.exe', time.time() - 50000, 600, 'defeat')
        self.left = local_db.add_match('cod.exe', time.time() - 40000, 600, 'left')
        self.kicked = local_db.add_match('cod.exe', time.time() - 30000, 300, 'kicked')
        self.stopped = local_db.add_match('cod.exe', time.time() - 20000, 600, 'stopped')
        self.short = local_db.add_match('cod.exe', time.time() - 10000, 90, 'victory')

    def test_old_matches_are_queued_when_sharing_is_on(self):
        self.identity()
        self.add_old_matches()
        with patch('builtins.print'):
            self.assertEqual(stats_client.queue_backlog(), 2)
        self.assertEqual([m['id'] for m in local_db.queued_matches(SERVER)], [self.csv, self.off])
        states = {m['id']: m['share_state'] for m in local_db.matches()}
        self.assertEqual([states[i] for i in (self.left, self.kicked, self.stopped, self.short)], ['local'] * 4)

    def test_nothing_is_queued_while_sharing_is_off_or_without_identity(self):
        self.add_old_matches()
        self.assertEqual(stats_client.queue_backlog(), 0)  # no identity yet
        self.identity()
        stats_client.enabled.clear()
        self.assertEqual(stats_client.queue_backlog(), 0)
        self.assertEqual(local_db.queued_count(SERVER), 0)

    def test_turning_sharing_on_queues_what_was_played_while_it_was_off(self):
        self.identity()
        stats_client.enabled.clear()
        self.add_old_matches()
        with patch('builtins.print'):
            stats_client.set_enabled(True)
        self.assertEqual(local_db.queued_count(SERVER), 2)

    def test_matches_queued_for_another_server_are_untouched(self):
        self.identity()
        other = local_db.add_match('cod.exe', time.time() - 5000, 600, 'victory')
        local_db.queue_match(other, 'http://localhost:8080')
        stats_client.queue_backlog()
        self.assertEqual(local_db.get_match(other)['server'], 'http://localhost:8080')
        self.assertEqual(local_db.queued_count(SERVER), 0)

    def test_registration_then_everything_goes_out_in_batches(self):
        calls, sent = [], []

        def fake(method, path, body=None, identity=None, timeout=None):
            calls.append(path)
            if path == '/v1/challenge':
                return {'challenge': 'abc.def', 'bits': 4}
            if path == '/v1/register':
                return {'client_id': 'id', 'secret': 's', 'display_name': 'Idle-Otter-1234'}
            sent.extend(body['lobbies'])
            return batch_reply(body)

        self.add_old_matches()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [{'name': 'Alpha', 'team': 'ally'}])
        with patch.object(stats_client, 'request', side_effect=fake), patch('builtins.print'):
            for _ in range(4):
                stats_client.step()
        self.assertNotIn('/v1/history-import', calls)
        self.assertEqual(calls, ['/v1/challenge', '/v1/register', '/v1/lobbies/batch'])
        self.assertEqual([item['id'] for item in sent][1:], [self.off, self.csv])  # newest first, same batch
        self.assertEqual((sent[2]['from_csv'], sent[2]['players']), (True, []))
        self.assertEqual(stats_client.queued(), 0)
        self.assertEqual(len(local_db.shared_matches(SERVER)), 3)


def batch_reply(body, status='accepted', **overrides):
    """A /v1/lobbies/batch reply giving every lobby `status`, or overrides[id] for some."""
    results = [{'id': item['id'], 'status': overrides.get(item['id'], status)} for item in body['lobbies']]
    return {'results': results, 'accepted': sum(r['status'] == 'accepted' for r in results)}


class Uploader(TempFiles):
    def identity(self, **extra):
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'Idle-Otter-1234',
                                    'enabled_at': time.time(), 'history_imported': True, **extra})

    def test_second_registration_uses_the_identity_stored_first(self):
        # Two copies of the app register at the same time: the one stored first wins.
        def fake(method, path, body=None, identity=None, timeout=None):
            if path == '/v1/challenge':
                return {'challenge': 'abc.def', 'bits': 1}
            if path == '/v1/register':
                stats_client.save_identity({'client_id': 'first', 'secret': 's1', 'display_name': 'Clever-Lemur-6042'})
                return {'client_id': 'second', 'secret': 's2', 'display_name': 'Sneaky-Bison-3177'}
            return {'results': [], 'accepted': 0}

        with patch.object(stats_client, 'request', side_effect=fake), patch('builtins.print') as printed:
            identity = stats_client.register()
        self.assertEqual(identity['client_id'], 'first')
        self.assertEqual(stats_client.load_identity()['display_name'], 'Clever-Lemur-6042')
        self.assertIn('Already on the leaderboard as Clever-Lemur-6042.', [c.args[0] for c in printed.call_args_list])

    def test_rate_limit_keeps_the_matches_and_waits(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        with patch.object(stats_client, 'request', side_effect=stats_client.ServerError(429, retry_after=250)):
            self.assertEqual(stats_client.step(), 250)
        self.assertEqual(stats_client.queued(), 1)

    def test_a_new_match_doesnt_skip_the_wait_the_server_asked_for(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 1400, 600, 'victory', [])
        with patch.object(stats_client, 'request', side_effect=stats_client.ServerError(429, retry_after=250)) as req:
            self.assertEqual(stats_client.step(), 250)
            self.clock.advance(100)
            self.assertTrue(stats_client.enqueue('cod.exe', time.time() - 700, 600, 'defeat', []))
            self.assertTrue(stats_client._wake.is_set())  # the new match wakes the uploader...
            self.assertEqual(stats_client.step(), 150)    # ...which still waits out the rest
        self.assertEqual(req.call_count, 1)
        with patch.object(stats_client, 'request', side_effect=lambda m, p, body, i: batch_reply(body)) as req:
            self.clock.advance(150)
            stats_client.step()
        self.assertEqual(req.call_count, 1)
        self.assertEqual(stats_client.queued(), 0)

    def test_a_daily_limit_holds_the_matches_until_the_server_takes_more(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        later = lambda m, p, body, i: {'results': [{'id': item['id'], 'status': 'later', 'retry_after': 7200}
                                                   for item in body['lobbies']], 'accepted': 0}
        with patch.object(stats_client, 'request', side_effect=later) as req:
            self.assertEqual(stats_client.step(), 7200)
            stats_client.enqueue('cod.exe', time.time() - 1400, 600, 'defeat', [])
            self.clock.advance(60)
            self.assertEqual(stats_client.step(), 7140)
        self.assertEqual(req.call_count, 1)

    def test_waking_sends_right_away_when_nothing_is_held(self):
        self.identity()
        with patch.object(stats_client, 'request', side_effect=lambda m, p, body, i: batch_reply(body)) as req:
            self.assertEqual(stats_client.step(), stats_client.IDLE)  # nothing to send: sleep until woken
            stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
            stats_client.step()
            self.assertEqual(req.call_count, 1)
            self.clock.advance(stats_client.BATCH_GAP)  # a minute later the next match goes at once
            stats_client.enqueue('cod.exe', time.time() - 100, 600, 'defeat', [])
            stats_client.step()
        self.assertEqual(req.call_count, 2)
        self.assertEqual(stats_client.queued(), 0)

    def test_the_run_loop_doesnt_miss_a_wake_during_a_step(self):
        self.identity()
        waits = []

        def step():
            stats_client._wake.set()  # a match is queued while this step sends
            return stats_client.IDLE

        def wait(seconds):
            waits.append(stats_client._wake.is_set())
            return len(waits) < 2

        with patch.object(stats_client, 'step', side_effect=step), patch.object(stats_client, '_wait', side_effect=wait):
            stats_client.run()
        self.assertEqual(waits, [True, True])  # the wait ends at once and the next step runs

    def test_an_unexpected_error_doesnt_stop_the_uploader(self):
        self.identity()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            return len(waits) < 2

        with (patch.object(stats_client, 'step', side_effect=[AttributeError("'list' object has no attribute 'get'"),
                                                              stats_client.IDLE]),
              patch.object(stats_client, '_wait', side_effect=wait), patch('builtins.print') as printed):
            stats_client.run()
        self.assertEqual(waits, [stats_client.RETRY_MIN, stats_client.IDLE])  # backed off, then carried on
        self.assertIn('AttributeError', printed.call_args.args[0])

    def test_a_reply_of_the_wrong_shape_keeps_the_matches(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        waits = []

        def wait(seconds):
            waits.append(seconds)
            return False

        with patch.object(stats_client, 'request', return_value=[]), patch.object(stats_client, '_wait', side_effect=wait):
            stats_client.run()
        self.assertEqual(waits, [stats_client.RETRY_MIN])
        self.assertEqual(stats_client.status['message'], "Leaderboard error: The leaderboard sent an unexpected reply.")
        self.assertEqual(stats_client.queued(), 1)

    def test_server_down_keeps_the_matches_and_says_it_cant_be_reached(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        for status, friendly in ((0, True), (502, True), (521, True), (530, True), (500, False), (418, False)):
            waits = []

            def wait(seconds):
                waits.append(seconds)
                return False  # stop after one try

            with (patch.object(stats_client, 'request', side_effect=stats_client.ServerError(status)),
                  patch.object(stats_client, '_wait', side_effect=wait)):
                stats_client.run()
            message = stats_client.status['message']
            self.assertEqual(message == "Can't reach the leaderboard; trying again later.", friendly, (status, message))
            self.assertEqual(waits, [stats_client.RETRY_MIN], status)  # tries again later
            self.assertEqual(stats_client.queued(), 1, status)  # the match waits on this PC

    def finished_session(self, start, length=3600, game='cod.exe'):
        sid = local_db.start_session(start)
        local_db.update_session(sid, close=True, game=game, ended_at=start + length, matches=5,
                                match_time_s=3000, kicks=1)
        return sid

    def test_sessions_go_out_while_matches_are_still_queued(self):
        self.identity()
        for i in range(150):
            local_db.queue_match(local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory'), SERVER)
        a, b, c = (self.finished_session(time.time() - k * 7200) for k in (5, 4, 3))
        self.assertEqual(stats_client.queue_sessions(), 3)
        sent = []

        def fake(method, path, body=None, identity=None, timeout=None):
            sent.append(path)
            if path == '/v1/lobbies/batch':
                return batch_reply(body)
            self.assertEqual(set(body['sessions'][0]), {'id', 'game', 'started_at', 'ended_at', 'matches',
                                                        'match_time_s', 'kicks', 'app_version'})
            return {'results': [{'id': a, 'status': 'accepted'}, {'id': b, 'status': 'rejected'},
                                {'id': c, 'status': 'later', 'retry_after': 500}], 'accepted': 1}

        with patch.object(stats_client, 'request', side_effect=fake):
            self.assertEqual(stats_client.step(), stats_client.BATCH_GAP)  # the next batch of matches is due first
            self.assertEqual(sent, ['/v1/lobbies/batch', '/v1/sessions'])  # sessions didn't wait for the matches
            self.assertEqual(stats_client.queued(), 50)
            self.clock.advance(stats_client.BATCH_GAP)
            self.assertEqual(stats_client.step(), 440)  # the session the server holds back waits its turn
        self.assertEqual(sent, ['/v1/lobbies/batch', '/v1/sessions', '/v1/lobbies/batch'])
        states = {s['id']: s['share_state'] for s in local_db.sessions()}
        self.assertEqual(states, {a: 'sent', b: 'skipped', c: 'queued'})

    def test_a_server_without_sessions_keeps_them_for_later(self):
        self.identity()
        sid = self.finished_session(time.time() - 7200)
        stats_client.queue_sessions()
        with patch.object(stats_client, 'request', side_effect=stats_client.ServerError(404, 'not_found')):
            self.assertEqual(stats_client.step(), 3600)
        self.assertEqual([s['id'] for s in local_db.queued_sessions(SERVER)], [sid])

    def test_sessions_are_only_queued_while_sharing_with_an_identity(self):
        self.finished_session(time.time() - 7200)
        self.assertEqual(stats_client.queue_sessions(), 0)  # no identity yet
        self.identity()
        stats_client.enabled.clear()
        self.assertEqual(stats_client.queue_sessions(), 0)  # sharing off
        stats_client.enabled.set()
        self.assertEqual(stats_client.queue_backlog(), 0)  # no matches; the session is queued with it
        self.assertEqual(len(local_db.queued_sessions(SERVER)), 1)

    def test_the_bot_saves_its_session_and_queues_it_on_stop(self):
        self.identity()
        with (patch.dict(anti_afk.stats, {'matches': 0, 'match_time': 0.0, 'kicks': 0}),
              patch.dict(anti_afk.session, {'id': local_db.start_session(time.time() - 3600)}),
              patch.object(anti_afk, 'active_game', 'cod.exe')):
            anti_afk.stats.update(matches=3, match_time=1800.4, kicks=1)
            anti_afk.save_session()
            [row] = local_db.sessions()
            self.assertEqual((row['game'], row['matches'], row['match_time_s'], row['kicks'], row['open']),
                             ('cod.exe', 3, 1800, 1, 1))
            anti_afk.save_session(close=True)
            self.assertIsNone(anti_afk.session['id'])
        [row] = local_db.sessions()
        self.assertEqual((row['open'], row['share_state']), (0, 'queued'))

    def test_unfinished_sessions_are_closed_at_app_start_not_when_sharing_starts(self):
        local_db.start_session(time.time() - 7200)  # left open by a crash
        with patch('builtins.print'):
            self.assertEqual(stats_client.close_unfinished_sessions(), 1)
        current = local_db.start_session(time.time())  # the user pressed Start before sharing started
        with patch.object(stats_client.threading, 'Thread'), patch.object(stats_client, 'queue_backlog'):
            stats_client.start()  # e.g. after the first-start notice was closed
        self.assertEqual({s['id']: s['open'] for s in local_db.sessions()}[current], 1)  # still running

    def test_batch_results_map_to_share_states(self):
        self.identity()
        ids = [local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory') for i in range(4)]
        for match_id in ids:
            local_db.queue_match(match_id, SERVER)
        outcome = {ids[1]: 'duplicate', ids[2]: 'rejected', ids[3]: 'later'}

        def fake(method, path, body=None, identity=None, timeout=None):
            reply = batch_reply(body, **outcome)
            for result in reply['results']:
                if result['status'] == 'rejected':
                    result['message'] = 'Overlaps a match you already sent.'
                if result['status'] == 'later':
                    result['retry_after'] = 4000
            return reply

        with patch.object(stats_client, 'request', side_effect=fake), patch('builtins.print') as printed:
            self.assertEqual(stats_client.step(), 4000)  # wait as long as the server asks
        states = {m['id']: m['share_state'] for m in local_db.matches()}
        self.assertEqual([states[i] for i in ids], ['sent', 'sent', 'skipped', 'queued'])
        self.assertEqual(printed.call_count, 1)  # one line per batch, not per match
        self.assertIn('Overlaps', printed.call_args.args[0])

    def test_a_backlog_goes_out_in_batches_of_100(self):
        self.identity()
        for i in range(250):
            local_db.queue_match(local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory'), SERVER)
        sizes = []

        starts = []

        def fake(method, path, body=None, identity=None, timeout=None):
            sizes.append(len(body['lobbies']))
            starts.extend(item['started_at'] for item in body['lobbies'])
            return batch_reply(body)

        waits = []
        with patch.object(stats_client, 'request', side_effect=fake):
            for _ in range(3):
                waits.append(stats_client.step())
                self.assertEqual(stats_client.step(), waits[-1])
                self.clock.advance(waits[-1])  # a second step before the minute is up sends nothing
        self.assertEqual(sizes, [100, 100, 50])
        self.assertEqual(starts, sorted(starts, reverse=True))  # newest first
        self.assertEqual(waits, [stats_client.BATCH_GAP, stats_client.BATCH_GAP, stats_client.IDLE])
        self.assertEqual(stats_client.queued(), 0)

    def test_a_live_match_goes_before_the_backlog(self):
        self.identity()
        for i in range(150):
            local_db.queue_match(local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory'), SERVER)
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        live = local_db.queued_matches(SERVER, newest_first=True)[0]['id']
        batches = []
        with patch.object(stats_client, 'request', side_effect=lambda m, p, body, i: batches.append(body) or batch_reply(body)):
            stats_client.step()
        self.assertEqual(batches[0]['lobbies'][0]['id'], live)
        self.assertEqual(local_db.get_match(live)['share_state'], 'sent')

    def test_a_refused_batch_is_split_down_to_the_bad_match(self):
        self.identity()
        ids = [local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory') for i in range(10)]
        for match_id in ids:
            local_db.queue_match(match_id, SERVER)
        bad, sizes = ids[6], []

        def fake(method, path, body=None, identity=None, timeout=None):
            sizes.append(len(body['lobbies']))
            if any(item['id'] == bad for item in body['lobbies']):
                raise stats_client.ServerError(422, 'invalid', 'lobbies.3: bad value')
            return batch_reply(body)

        with patch.object(stats_client, 'request', side_effect=fake), patch('builtins.print') as printed:
            for _ in range(20):
                if not stats_client.queued():
                    break
                self.clock.advance(stats_client.step())
        states = {m['id']: m['share_state'] for m in local_db.matches()}
        self.assertEqual(states.pop(bad), 'skipped')
        self.assertEqual(set(states.values()), {'sent'})  # the rest carried on
        self.assertEqual(sizes[0], 10)
        self.assertIn(1, sizes)
        printed.assert_called_once()
        self.assertIn('lobbies.3: bad value', printed.call_args.args[0])

    def test_a_server_refusing_everything_doesnt_skip_everything(self):
        self.identity()
        for i in range(20):
            local_db.queue_match(local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory'), SERVER)
        with (patch.object(stats_client, 'request', side_effect=stats_client.ServerError(413, 'too_large')),
              patch('builtins.print')):
            with self.assertRaises(stats_client.ServerError):
                for _ in range(100):
                    self.clock.advance(stats_client.step())
        # It took nothing, so it's at fault, not the matches: none is skipped, all wait.
        self.assertEqual(sum(m['share_state'] == 'skipped' for m in local_db.matches()), 0)
        self.assertEqual(stats_client.queued(), 20)

    def test_refused_matches_are_only_skipped_once_the_server_took_others(self):
        self.identity()
        ids = [local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'victory') for i in range(8)]
        for match_id in ids:
            local_db.queue_match(match_id, SERVER)
        bad = {ids[0], ids[7]}  # the newest and the oldest: the first and last halves to go

        def fake(method, path, body=None, identity=None, timeout=None):
            if any(item['id'] in bad for item in body['lobbies']):
                raise stats_client.ServerError(422, 'invalid', 'bad value')
            return batch_reply(body)

        with patch.object(stats_client, 'request', side_effect=fake), patch('builtins.print'):
            for _ in range(30):
                if not stats_client.queued():
                    break
                self.clock.advance(stats_client.step())
        states = {m['id']: m['share_state'] for m in local_db.matches()}
        self.assertEqual({i for i, state in states.items() if state == 'skipped'}, bad)
        self.assertEqual({i for i, state in states.items() if state == 'sent'}, set(ids) - bad)

    def test_a_match_without_a_result_stays_queued(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        with patch.object(stats_client, 'request', return_value={'results': [], 'accepted': 0}):
            stats_client.step()
        self.assertEqual(stats_client.queued(), 1)

    def test_a_failed_request_keeps_the_matches(self):
        self.identity()
        stats_client.enqueue('cod.exe', time.time() - 700, 600, 'victory', [])
        for error in (stats_client.ServerError(500, 'internal'), stats_client.ServerError(401, 'clock_skew')):
            with patch.object(stats_client, 'request', side_effect=error):
                with self.assertRaises(stats_client.ServerError):
                    stats_client.step()  # the uploader backs off; nothing is lost
        self.assertEqual(stats_client.queued(), 1)

    def test_payload_is_the_saved_match(self):
        self.identity()
        match_id = local_db.add_match('cod.exe', 1700000000.04, 600.4, 'victory', players=[{'name': 'A', 'team': None}])
        stats_client.enqueue('cod.exe', 1700000000.04, 600.4, 'victory', [{'name': 'Alpha', 'team': 'ally'}],
                             team_scores=(1, 2), final_read=True, match_id=match_id)
        sent = []

        def fake(method, path, body=None, identity=None, timeout=None):
            sent.append(body)
            return batch_reply(body)

        with patch.object(stats_client, 'request', side_effect=fake):
            stats_client.step()
        lobby = sent[0]['lobbies'][0]
        self.assertEqual(lobby['id'], match_id)
        self.assertEqual({k: lobby[k] for k in ('started_at', 'duration_s', 'players', 'team_scores', 'final_read')},
                         {'started_at': 1700000000.0, 'duration_s': 600, 'players': [{'name': 'Alpha', 'team': 'ally'}],
                          'team_scores': [1, 2], 'final_read': True})
        self.assertEqual(len(local_db.matches()), 1)

    def test_identities_are_kept_per_server(self):
        self.identity()
        with patch.object(stats_client, 'SERVER_URL', 'http://localhost:8080'):
            self.assertEqual(stats_client.load_identity(), {})
        self.assertEqual(stats_client.load_identity()['client_id'], 'id')


class WaitEstimate(TempFiles):
    def test_only_when_more_than_one_batch_waits(self):
        self.assertEqual(stats_client.wait_estimate(0), '')
        self.assertEqual(stats_client.wait_estimate(100), '')
        self.assertEqual(stats_client.wait_estimate(250), 'about 2 minutes')  # a batch a minute

    def test_the_daily_limit(self):
        self.assertEqual(stats_client.wait_estimate(1840), 'about 4 days (the leaderboard takes 480 a day)')
        self.assertEqual(stats_client.wait_estimate(600), 'about 30 hours (the leaderboard takes 480 a day)')
        stats_client._hold('lobbies', 5 * 3600)  # the server said the daily limit is reached
        self.assertEqual(stats_client.wait_estimate(300), 'about 5 hours (the leaderboard takes 480 a day)')

    @unittest.skipIf(app is None, "needs the app's dependencies")
    def test_the_name_is_on_the_dashboard(self):
        window = types.SimpleNamespace(name_label=MagicMock())
        window.name_label.cget.return_value = ''
        for name, text in ((None, "Getting your name…"), ('Idle-Otter-1234', 'Idle-Otter-1234')):
            with patch.dict(stats_client.status, {'display_name': name}):
                app.App.show_name(window)
            self.assertEqual(window.name_label.configure.call_args.kwargs['text'], text)

    @unittest.skipIf(app is None, "needs the app's dependencies")
    def test_settings_line(self):
        settings = types.SimpleNamespace()
        with patch.dict(stats_client.status, {'state': 'ready', 'message': '', 'display_name': 'Idle-Otter-1234',
                                              'queued': 1840}):
            self.assertEqual(app.App.share_status_text(settings),
                             "You're Idle-Otter-1234 · 1,840 matches waiting to send · "
                             "about 4 days (the leaderboard takes 480 a day)")
            stats_client.status['queued'] = 40
            self.assertEqual(app.App.share_status_text(settings), "You're Idle-Otter-1234 · 40 matches waiting to send")


class Heartbeat(TempFiles):
    PLAYING = {'state': 'playing', 'game': 'cod.exe', 'match_started_at': 1700000300.0,
               'session_started_at': 1700000000.0, 'matches_this_session': 2}

    def setUp(self):
        super().setUp()
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'Idle-Otter-1234',
                                    'enabled_at': time.time(), 'history_imported': True})
        self.presence = dict(self.PLAYING)
        stats_client.set_presence(lambda: dict(self.presence))
        self.addCleanup(stats_client.set_presence, None)
        stats_client._heartbeat.update(next_at=0.0, kind=None, strict=False)
        self.addCleanup(stats_client._heartbeat.update, next_at=0.0, kind=None, strict=False)
        self.sent = []
        self.reply = {'ok': True, 'interval': 30}
        p = patch.object(stats_client.pc_id, 'pc_id', return_value=None)  # not this PC's own
        self.pc_id = p.start()
        self.addCleanup(p.stop)

    def fake(self, method, path, body=None, identity=None, timeout=None):
        self.sent.append((path, body, timeout))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def tick(self, now):
        with patch.object(stats_client, 'request', side_effect=self.fake):
            return stats_client.heartbeat_tick(now)

    def test_payload_has_the_pc(self):
        self.pc_id.return_value = 'a' * 64
        self.tick(1000)
        self.assertEqual(self.sent[0][1]['device'], 'a' * 64)

    def test_payload_is_the_bot_state(self):
        self.assertTrue(self.tick(1000))
        path, body, _ = self.sent[0]
        self.assertEqual(path, '/v1/heartbeat')
        self.assertEqual(body, {**self.PLAYING, 'app_version': stats_client.app_version()})

    def test_bot_presence_reports_its_state(self):
        with (patch.object(anti_afk, 'current_state', return_value=(anti_afk.NOT_FOCUSED, '', 0.0)),
              patch.object(anti_afk, 'DRY_RUN', False), patch.object(anti_afk, 'active_game', 'cod24-cod.exe'),
              patch.dict(anti_afk.stats, {'started': time.monotonic() - 100, 'matches': 3}),
              patch.dict(anti_afk.match, {'start': 1700000300.0})):
            presence = anti_afk.presence()
        self.assertEqual((presence['state'], presence['game'], presence['match_started_at'],
                          presence['matches_this_session']), ('not_focused', 'cod24-cod.exe', 1700000300.0, 3))
        self.assertAlmostEqual(presence['session_started_at'], time.time() - 100, delta=2)
        with patch.object(anti_afk, 'current_state', return_value=(anti_afk.PLAYING, '', 0.0)), \
                patch.object(anti_afk, 'DRY_RUN', True):
            self.assertEqual(anti_afk.presence()['state'], 'test_run')
        with patch.object(anti_afk, 'current_state', return_value=(anti_afk.STOPPED, '', 0.0)):
            self.assertEqual(anti_afk.presence(), stats_client.STOPPED_PRESENCE)

    def test_sends_every_interval_the_server_asks_for(self):
        self.reply = {'ok': True, 'interval': 45}
        self.assertTrue(self.tick(1000))
        self.assertFalse(self.tick(1044))
        self.assertTrue(self.tick(1045))
        self.reply = {'ok': True}  # no interval: the default
        self.assertTrue(self.tick(1090))
        self.assertFalse(self.tick(1090 + stats_client.HEARTBEAT_INTERVAL - 1))

    def test_starting_stopping_or_pausing_is_sent_right_away(self):
        self.tick(1000)
        self.presence['state'] = 'menu'  # still running: waits for the interval
        self.assertFalse(self.tick(1005))
        self.presence['state'] = 'paused'
        self.assertTrue(self.tick(1006))
        self.presence = dict(stats_client.STOPPED_PRESENCE)
        self.assertTrue(self.tick(1007))
        self.assertEqual([body['state'] for _, body, _ in self.sent], ['playing', 'paused', 'stopped'])

    def test_older_server_without_heartbeats_is_left_alone_quietly(self):
        self.reply = stats_client.ServerError(404, 'not_found')
        with patch('builtins.print') as printed:
            self.assertTrue(self.tick(1000))
            self.presence['state'] = 'paused'  # even a state change waits
            self.assertFalse(self.tick(1010))
            self.assertFalse(self.tick(1000 + stats_client.HEARTBEAT_MISSING - 1))
            self.assertTrue(self.tick(1000 + stats_client.HEARTBEAT_MISSING))
        printed.assert_not_called()

    def test_rate_limit_and_errors(self):
        self.reply = stats_client.ServerError(429, retry_after=120)
        self.tick(1000)
        self.presence['state'] = 'paused'
        self.assertFalse(self.tick(1119))
        self.assertTrue(self.tick(1120))  # still 429: the next try is at 1240
        self.reply = stats_client.ServerError(0, 'offline')
        with patch('builtins.print') as printed:
            self.assertFalse(self.tick(1239))
            self.assertTrue(self.tick(1240))
            self.assertTrue(self.tick(1240 + stats_client.HEARTBEAT_INTERVAL))  # offline: just the next tick
        printed.assert_not_called()

    def test_nothing_is_sent_while_sharing_is_off_or_unregistered(self):
        stats_client.enabled.clear()
        self.assertFalse(self.tick(1000))
        stats_client.enabled.set()
        stats_client.save_identity({'enabled_at': time.time()})
        self.assertFalse(self.tick(1000))
        self.assertEqual(self.sent, [])

    def test_turning_sharing_off_sends_stopped_and_stops(self):
        self.tick(1000)
        with patch.object(stats_client, 'request', side_effect=self.fake), \
                patch.object(stats_client.threading, 'Thread') as thread:
            stats_client.set_enabled(False)
            thread.call_args.kwargs['target']()  # the final heartbeat runs off the window's thread
        self.assertEqual(self.sent[-1][1]['state'], 'stopped')
        self.assertFalse(self.tick(1001))
        self.assertEqual(len(self.sent), 2)
        stats_client.enabled.set()

    def test_closing_the_app_sends_stopped_quickly(self):
        with patch.object(stats_client, 'request', side_effect=self.fake), \
                patch.object(stats_client, '_stop') as stop:
            stats_client.shutdown()
        path, body, timeout = self.sent[0]
        self.assertEqual((path, body['state']), ('/v1/heartbeat', 'stopped'))
        self.assertLessEqual(timeout, 2)
        stop.set.assert_called_once()


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES = {'cod.exe': os.path.join(REPO, 'rules.json'),
            'cod24-cod.exe': os.path.join(REPO, 'profiles', 'cod24-cod.exe.json')}
with open(os.path.join(FIXTURES, 'scoreboards.json'), encoding='utf-8') as f:
    BOARDS = {board['name']: board for board in json.load(f)['boards']}


def board_rules(board):
    rules = anti_afk.load_rules(PROFILES[board['game']])
    return rules, anti_afk.scoreboard_config(rules)


def full_items(board):
    """The board's full-screen OCR as ocr_boxes() returns it, in pixels."""
    w, h = board['size']
    return [(text, (x0 * w, y0 * h, x1 * w, y1 * h), 0.9) for text, x0, y0, x1, y1 in board['full']]


def column_items(board, i):
    """What reading name column i returns (ocr_region), in pixels."""
    w, h = board['size']
    return [(text, (x * w, y * h)) for text, x, y in board['columns'][i]]


def fake_region(board):
    """ocr_region stand-in: the column whose names fall inside the box it's asked to read."""
    w, _ = board['size']

    def region(image, box, header_height):
        for i, column in enumerate(board['columns']):
            if column and all(box[0] <= x * w <= box[2] for _, x, _ in column[:3]):
                return column_items(board, i)
        return []
    return region


def screenshot(board):
    return types.SimpleNamespace(size=tuple(board['size']))


class Scoreboard(unittest.TestCase):
    def test_every_board_finds_both_tables_and_reads_every_name(self):
        for name, board in BOARDS.items():
            with self.subTest(board=name):
                rules, config = board_rules(board)
                size = tuple(board['size'])
                tables = anti_afk.scoreboard_tables(full_items(board), size, config)
                self.assertEqual(len(tables), 2)
                (left, top, _, _), (other_left, other_top, _, _) = tables[0]['box'], tables[1]['box']
                self.assertTrue(left < other_left or top < other_top, "your team's table comes first")
                for i, truth in enumerate(board['truth']):
                    names = anti_afk.column_names(column_items(board, i), tables[i], size, config, rules)
                    self.assertEqual([anti_afk.roster_key(n) for n in names],
                                     [anti_afk.roster_key(n) for n in truth], f"table {i}: {names}")

    def test_the_player_card_is_not_a_player(self):
        for name, board in BOARDS.items():
            with self.subTest(board=name):
                rules, config = board_rules(board)
                with (patch.object(anti_afk, 'ocr_boxes', return_value=full_items(board)),
                      patch.object(anti_afk, 'ocr_region', side_effect=fake_region(board))):
                    players, tables = anti_afk.scoreboard_from_image(screenshot(board), config, screen_rules=rules)
                self.assertEqual(len(tables), 2)
                self.assertFalse([p for p in players if '#' in p['name']])
                self.assertEqual({p['team'] for p in players}, {'ally', 'enemy'})
                self.assertEqual(len(players), len(board['truth'][0]) + len(board['truth'][1]))

    def test_no_scoreboard_on_screen(self):
        board = BOARDS['bo6_a']
        _, config = board_rules(board)
        items = [(t, b, c) for t, b, c in full_items(board) if anti_afk._letters(t) != 'PLAYER']
        self.assertEqual(anti_afk.scoreboard_tables(items, tuple(board['size']), config), [])
        with patch.object(anti_afk, 'ocr_boxes', return_value=items):
            self.assertEqual(anti_afk.scoreboard_from_image(screenshot(board), config), (None, []))
            self.assertFalse(anti_afk.scoreboard_open(screenshot(board), config))

    def test_clan_tags(self):
        for text, bare in (('[CLANA]MyOwnName', 'MyOwnName'), ('[ABC] Player One', 'Player One'),
                           ('[DOG$]ThornyCactus', 'ThornyCactus'), ('[DOGs]ThornyCactus', 'ThornyCactus'),
                           ('[CLANBJSIyFoxer', 'SIyFoxer'), ('TCLANCjShapour', 'Shapour'),
                           ('mo_frog', 'mo_frog'), ('Tango', 'Tango'), ('[CLANC]Parvast', 'Parvast')):
            self.assertEqual(anti_afk.strip_clan_tag(text), bare, text)

    def test_look_alike_letters_group_together(self):
        key = anti_afk.roster_key
        self.assertEqual(key('[CLANB]SlyFoxer'), key('[CLANBJSIyFoxer'))
        self.assertEqual(key('[CLANC]Sharvin2004'), key('[CLANC]SharVin2004'))
        self.assertEqual(key('Admiral Kronos'), key('AdmiralKronos'))
        self.assertEqual(key('B0ss'), key('Boss'))
        self.assertNotEqual(key('Botter'), key('Botter#1234567'))

    def test_ui_text_is_not_a_name(self):
        rules, config = board_rules(BOARDS['bo6_a'])
        ignore = anti_afk.roster_ignore(config, rules)
        for text in ('ELIM/D RATIO', 'ENABLE CURSOR', '12:30', '0.00', 'ab', 'LVL', 'OBI. TIME'):
            self.assertFalse(anti_afk.looks_like_name(text, ignore), text)
        for text in ('xX_Sniper_Xx', '[ABC] Player One', 'mo_frog', '[DOG$]ThornyCactus', '[ABCDE]D O O M',
                     'D O O M', '[ABC]X Y Z'):
            self.assertTrue(anti_afk.looks_like_name(text, ignore), text)
        self.assertFalse(anti_afk.looks_like_name('Press TAB to view', ignore))  # a sentence
        self.assertEqual(anti_afk.roster_key('[ABCDE]D O O M'), anti_afk.roster_key('DOOM'))

    def test_a_spaced_out_name_split_into_pieces_is_put_back_together(self):
        rules, config = board_rules(BOARDS['mw4'])
        table = {'box': (100.0, 100.0, 400.0, 600.0), 'header_height': 20.0}
        items = [('Alpha', (150, 120)),
                 ('O', (250, 151)), ('[ABCDE]D', (170, 150)), ('M', (290, 149)), ('O', (230, 150)),
                 ('Bravo', (150, 180)), ('4)', (300, 181)),  # a name and an icon: just the name
                 ('Charlie', (150, 210))]
        self.assertEqual(anti_afk.column_names(items, table, (1342, 844), config, rules),
                         ['Alpha', '[ABCDE]D O O M', 'Bravo', 'Charlie'])

    def test_roster_keeps_names_read_twice(self):
        roster = anti_afk.Roster()
        roster.add([{'name': 'Alpha', 'team': 'ally'}, {'name': 'Bravo', 'team': 'enemy'}])
        roster.add([{'name': 'Alpha', 'team': 'ally'}, {'name': 'Brovo', 'team': 'enemy'}])
        roster.add([{'name': 'AIpha', 'team': 'ally'}, {'name': 'Bravo', 'team': 'enemy'}])
        self.assertEqual(roster.players(2), [{'name': 'Alpha', 'team': 'ally'}, {'name': 'Bravo', 'team': 'enemy'}])
        self.assertEqual(len(roster.players(1)), 3)

    def test_look_alike_names_on_one_screenshot_are_different_players(self):
        roster = anti_afk.Roster()
        boss, b0ss, tagged = ({'name': n, 'team': 'enemy'} for n in ('Boss', 'B0ss', '[ABC]Boss'))
        roster.add([boss])
        roster.add([b0ss, boss, tagged])  # the look-alike first: it mustn't take Boss's place
        roster.add([boss, b0ss, tagged, dict(boss)])  # a name read twice on one screenshot counts once
        self.assertEqual(sorted(p['name'] for p in roster.players(2)), ['B0ss', 'Boss', '[ABC]Boss'])
        self.assertEqual([p['name'] for p in roster.players(2)][0], 'Boss')  # read on all three

    def test_names_are_kept_exactly_as_read_most_often(self):
        roster = anti_afk.Roster()
        for name in ('[ABCDE]X Y Z W', '[ABCDEJX Y Z W', '[ABCDE]X Y Z W'):  # one misread bracket
            roster.add([{'name': name, 'team': 'enemy'}])
        self.assertEqual(roster.players(2), [{'name': '[ABCDE]X Y Z W', 'team': 'enemy'}])

    def test_merge_keeps_look_alike_players_apart(self):
        early = [{'name': 'Boss', 'team': 'enemy'}, {'name': 'B0ss', 'team': 'enemy'}]
        final = [{'name': 'B0ss', 'team': 'enemy'}]  # Boss left before the end
        self.assertEqual(anti_afk.merge_players(early, final), early)
        final = [{'name': 'Bo5s', 'team': 'ally'}, {'name': 'Boss', 'team': 'enemy'}]
        self.assertEqual([p['name'] for p in anti_afk.merge_players([{'name': 'Boss', 'team': 'enemy'}], final)],
                         ['Boss', 'Bo5s'])


def pooled_region(board):
    """ocr_region stand-in that answers every crop from the board's recorded crop reads: the
    items whose center lies in the box."""
    w, h = board['size']
    pool = [(text, (x * w, y * h)) for column in board['columns'] for text, x, y in column]

    def region(image, box, header_height):
        return [(t, (x, y)) for t, (x, y) in pool if box[0] <= x <= box[2] and box[1] <= y <= box[3]]
    return region


class FinalScoreboard(unittest.TestCase):
    BOARD = BOARDS['bo6_final']

    def read(self, board=None):
        board = board or self.BOARD
        rules, config = board_rules(board)
        with (patch.object(anti_afk, 'ocr_boxes', return_value=full_items(board)),
              patch.object(anti_afk, 'ocr_region', side_effect=pooled_region(board))):
            return anti_afk.final_scoreboard_from_image(screenshot(board), config, screen_rules=rules)

    def test_name_columns_stop_before_the_numbers(self):
        for name in ('bo6_final', 'mw4'):
            board = BOARDS[name]
            _, config = board_rules(board)
            w, h = board['size']
            tables = anti_afk.scoreboard_tables(full_items(board), (w, h), config)
            scores = sorted(x0 * w for text, x0, _, _, _ in board['full'] if text == 'SCORE')
            for table, score in zip(tables, scores):
                self.assertLessEqual(table['box'][2], score, name)

    def test_reads_names_teams_and_the_team_scores_but_no_player_numbers(self):
        players, scores, tables = self.read()
        self.assertEqual(scores, (97, 250))
        self.assertEqual(len(tables), 2)
        key = anti_afk.roster_key
        self.assertTrue(all(set(p) == {'name', 'team'} for p in players))
        self.assertEqual({key(p['name']) for p in players if p['team'] == 'ally'},
                         {key(n) for n in self.BOARD['truth'][0]})
        self.assertEqual({key(p['name']) for p in players if p['team'] == 'enemy'},
                         {key(n) for n in self.BOARD['truth'][1]})

    def tables(self):
        size = (2000, 1000)
        items = [('PLAYER', (300, 300, 360, 320), 0.9), ('SCORE', (500, 300, 560, 320), 0.9),
                 ('PLAYER', (1100, 300, 1160, 320), 0.9), ('SCORE', (1300, 300, 1360, 320), 0.9)]
        _, config = board_rules(self.BOARD)
        return items, anti_afk.scoreboard_tables(items, size, config), size

    def test_team_scores_read_as_one_number_are_split_in_the_middle(self):
        items, tables, size = self.tables()
        merged = items + [('7123', (950, 200, 1110, 270), 0.9)]
        halves = {True: [('7', (970, 235))], False: [('123', (1050, 235))]}
        with patch.object(anti_afk, 'ocr_region', side_effect=lambda image, box, hh: halves[box[2] <= 1000]):
            self.assertEqual(anti_afk.team_scores(None, merged, tables, size), (7, 123))
            self.assertEqual(anti_afk.team_scores(None, merged, tables, size, 'enemy'), (123, 7))
        halves[False] = [('3', (1050, 235))]  # 7 + 3 isn't 7123: don't guess
        with patch.object(anti_afk, 'ocr_region', side_effect=lambda image, box, hh: halves[box[2] <= 1000]):
            self.assertIsNone(anti_afk.team_scores(None, merged, tables, size))
        spaced = items + [('97 250', (920, 200, 1130, 270), 0.9)]
        self.assertEqual(anti_afk.team_scores(None, spaced, tables, size), (97, 250))
        self.assertIsNone(anti_afk.team_scores(None, items + [('97', (900, 280, 950, 299), 0.9)], tables, size))

    def test_merge_keeps_early_names_and_takes_the_final_read(self):
        early = [{'name': 'Alpha', 'team': 'ally'}, {'name': 'Left Early', 'team': 'enemy'}]
        final = [{'name': 'AIpha', 'team': 'enemy'}, {'name': 'Late', 'team': 'ally'}]
        self.assertEqual(anti_afk.merge_players(early, final), [
            {'name': 'AIpha', 'team': 'enemy'}, {'name': 'Left Early', 'team': 'enemy'},
            {'name': 'Late', 'team': 'ally'}])


class FinalRead(unittest.TestCase):
    BOARD = BOARDS['bo6_final']
    SCREEN = {'name': 'winners_circle_victory', 'match_result': 'victory'}
    EARLY = [{'name': 'Quetzal', 'team': 'ally'}, {'name': 'Gone Early', 'team': 'enemy'}]

    def setUp(self):
        stats_client.enabled.set()  # the scoreboard is only read while sharing is on
        self.addCleanup(stats_client.enabled.clear)
        self.rules, _ = board_rules(self.BOARD)
        use_temp_db(self)
        for name, value in (('rules', self.rules), ('game_hwnd', 7), ('DRY_RUN', False),
                            ('active_game', 'cod24-cod.exe')):
            patcher = patch.object(anti_afk, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, values in ((anti_afk.match, {'start': time.time() - 600, 'players': list(self.EARLY),
                                                 'scoreboard': 'done', 'scoreboard_at': 0.0, 'tries': 0,
                                                 'over_at': None}),
                               (anti_afk.pending, {'record': None})):
            patcher = patch.dict(target, values)
            patcher.start()
            self.addCleanup(patcher.stop)
        enqueue = patch.object(anti_afk.stats_client, 'enqueue', return_value=True)
        self.enqueue = enqueue.start()
        self.addCleanup(enqueue.stop)

    def end_match(self):
        with patch.object(anti_afk.threading, 'Thread') as thread:
            anti_afk.end_match('victory', self.SCREEN)
        return thread

    def read(self, full_reads, foreground=7):
        record = anti_afk.pending['record']
        user32 = types.SimpleNamespace(GetForegroundWindow=lambda: foreground)
        with (patch.object(anti_afk, 'inputs') as inputs, patch.object(anti_afk, 'is_active', return_value=True),
              patch.object(anti_afk, 'wait', return_value=True), patch.object(anti_afk, '_user32', return_value=user32),
              patch.object(anti_afk, 'window_client_rect', return_value=(0, 0, *self.BOARD['size'])),
              patch.object(anti_afk, 'grab', return_value=screenshot(self.BOARD)),
              patch.object(anti_afk, 'ocr_boxes', side_effect=full_reads),
              patch.object(anti_afk, 'ocr_region', side_effect=pooled_region(self.BOARD))):
            anti_afk.read_final_scoreboard(record)
        return inputs

    FULL = full_items(BOARD)
    CLOSED = [('TIME REMAINING', (1650.0, 90.0, 1790.0, 110.0), 0.9)]

    def test_match_ending_in_the_winners_circle_waits_for_the_final_read(self):
        thread = self.end_match()
        self.enqueue.assert_not_called()
        record = anti_afk.pending['record']
        saved = local_db.matches()  # saved right away; the final read only adds to it
        self.assertEqual([(m['id'], m['result'], m['share_state']) for m in saved], [(record['id'], 'victory', 'local')])
        self.assertEqual((record['result'], record['players'], record['final_read']), ('victory', self.EARLY, False))
        self.assertIs(thread.call_args.kwargs['target'], anti_afk.read_final_scoreboard)

    def test_final_read_merges_and_queues_once(self):
        self.end_match()
        inputs = self.read([self.CLOSED, self.FULL])  # closed after letting go; the first screenshot is read whole
        inputs.press.assert_called_once_with(anti_afk.Key.tab, menu_ok=True)
        self.enqueue.assert_called_once()
        game, _, _, result, players = self.enqueue.call_args.args
        self.assertEqual((game, result), ('cod24-cod.exe', 'victory'))
        saved = local_db.matches()
        self.assertEqual(self.enqueue.call_args.kwargs,
                         {'team_scores': (97, 250), 'final_read': True, 'match_id': saved[0]['id']})
        names = [anti_afk.roster_key(p['name']) for p in players]
        self.assertIn(anti_afk.roster_key('Gone Early'), names)  # only in the 30-second read
        self.assertEqual(len(players), 13)
        quetzal = next(p for p in players if p['name'] == 'Quetzal')
        self.assertEqual(quetzal, {'name': 'Quetzal', 'team': 'ally'})  # no numbers
        self.assertIsNone(anti_afk.pending['record'])
        self.assertFalse(anti_afk.flush_pending())  # nothing left to send twice

    def test_failed_final_read_still_queues_the_match(self):
        self.end_match()
        self.read([self.CLOSED] * 6)
        self.enqueue.assert_called_once()
        self.assertEqual(self.enqueue.call_args.args[4], self.EARLY)
        self.assertEqual({k: v for k, v in self.enqueue.call_args.kwargs.items() if k != 'match_id'},
                         {'team_scores': None, 'final_read': False})

    def test_game_not_in_front_presses_nothing(self):
        self.end_match()
        inputs = self.read([self.FULL], foreground=99)
        inputs.press.assert_not_called()
        self.enqueue.assert_called_once()

    def test_stop_sends_the_waiting_match(self):
        self.end_match()
        record = anti_afk.pending['record']
        self.assertTrue(anti_afk.flush_pending())
        self.enqueue.assert_called_once()
        self.assertFalse(anti_afk.flush_pending(record))  # the read finishing later sends nothing more
        self.enqueue.assert_called_once()

    def test_other_end_screens_queue_right_away(self):
        anti_afk.end_match('victory', {'name': 'after_action_report', 'match_result': 'victory'})
        self.enqueue.assert_called_once()
        self.assertIsNone(anti_afk.pending['record'])

    def test_test_run_presses_nothing(self):
        with (patch.object(anti_afk, 'DRY_RUN', True), patch.object(anti_afk, 'inputs') as inputs,
              patch.object(anti_afk.threading, 'Thread') as thread):
            anti_afk.end_match('victory', self.SCREEN)
        thread.assert_not_called()
        inputs.press.assert_not_called()
        self.enqueue.assert_not_called()
        self.assertEqual(local_db.matches(), [])  # test runs aren't recorded


class FinalReadMW4(unittest.TestCase):
    """MW4 ends on the VICTORY / DEFEAT banner and reads the scoreboard during Best Play."""
    BANNER = {'name': 'victory', 'match_result': 'victory'}
    EARLY = [{'name': 'Alpha', 'team': 'ally'}]

    def setUp(self):
        stats_client.enabled.set()  # the scoreboard is only read while sharing is on
        self.addCleanup(stats_client.enabled.clear)
        self.rules = anti_afk.load_rules(anti_afk.RULES_FILE)
        use_temp_db(self)
        for name, value in (('rules', self.rules), ('game_hwnd', 7), ('DRY_RUN', False), ('active_game', 'cod.exe')):
            patcher = patch.object(anti_afk, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, values in ((anti_afk.match, {'start': time.time() - 600, 'players': list(self.EARLY),
                                                 'scoreboard': 'done', 'scoreboard_at': 0.0, 'tries': 0,
                                                 'over_at': None}),
                               (anti_afk.pending, {'record': None, 'reading': False})):
            patcher = patch.dict(target, values)
            patcher.start()
            self.addCleanup(patcher.stop)
        enqueue = patch.object(anti_afk.stats_client, 'enqueue', return_value=True)
        self.enqueue = enqueue.start()
        self.addCleanup(enqueue.stop)

    def tick(self, screen, now=None):
        with patch.object(anti_afk.threading, 'Thread') as thread:
            if now is None:
                anti_afk.final_read_tick(screen)
            else:
                with patch.object(anti_afk.time, 'monotonic', return_value=now):
                    anti_afk.final_read_tick(screen)
        return thread

    def end_on_banner(self):
        with patch.object(anti_afk.threading, 'Thread') as thread:
            anti_afk.end_match('victory', self.BANNER)
        thread.assert_not_called()  # nothing to read on the banner itself
        return anti_afk.pending['record']

    def test_profile_reads_during_best_play(self):
        config = anti_afk.scoreboard_config(self.rules)
        self.assertEqual((config['end_screens'], anti_afk.end_read_screens(config), config['end_read_wait']),
                         (['victory', 'defeat'], ('best_play',), 30))
        self.assertTrue(anti_afk.final_read_wanted(self.BANNER, 'victory'))

    def test_banner_then_best_play_reads_and_queues_once(self):
        record = self.end_on_banner()
        self.enqueue.assert_not_called()
        self.assertEqual(self.tick(self.BANNER).call_count, 0)  # still on the banner: keep waiting
        self.assertEqual(self.tick(None).call_count, 0)         # between screens: keep waiting
        thread = self.tick({'name': 'best_play'})
        self.assertIs(thread.call_args.kwargs['target'], anti_afk.read_final_scoreboard)
        self.assertEqual(self.tick({'name': 'best_play'}).call_count, 0)  # one read only

        def final_read(rec):
            rec['players'] = anti_afk.merge_players(rec['players'], [{'name': 'Bravo', 'team': 'enemy'}])
            rec['final_read'] = True
        with patch.object(anti_afk, '_read_final_scoreboard', side_effect=final_read):
            anti_afk.read_final_scoreboard(record)
        self.enqueue.assert_called_once()
        self.assertTrue(self.enqueue.call_args.kwargs['final_read'])
        self.assertEqual([p['name'] for p in self.enqueue.call_args.args[4]], ['Alpha', 'Bravo'])
        self.assertIsNone(anti_afk.pending['record'])
        self.tick({'name': 'report_victory'})
        self.enqueue.assert_called_once()  # nothing sent twice

    def test_no_best_play_in_time_queues_as_is(self):
        self.end_on_banner()
        deadline = anti_afk.pending['deadline']
        self.tick(None, now=deadline - 1)
        self.enqueue.assert_not_called()
        self.tick(None, now=deadline + 1)
        self.enqueue.assert_called_once()
        self.assertFalse(self.enqueue.call_args.kwargs['final_read'])
        self.assertEqual(self.enqueue.call_args.args[4], self.EARLY)

    def test_after_action_report_queues_right_away(self):
        self.end_on_banner()
        self.tick({'name': 'report_victory'})  # Best Play was missed: the moment passed
        self.enqueue.assert_called_once()
        self.assertIsNone(anti_afk.pending['record'])

    def test_match_ending_on_the_report_queues_right_away(self):
        anti_afk.end_match('victory', {'name': 'report_victory', 'match_result': 'victory'})  # banner missed
        self.enqueue.assert_called_once()
        self.assertIsNone(anti_afk.pending['record'])

    def test_next_match_and_stop_send_the_waiting_match(self):
        self.end_on_banner()
        anti_afk._track_match(anti_afk.PLAYING, None)  # the next match started
        self.enqueue.assert_called_once()
        anti_afk.match.update(players=list(self.EARLY))
        self.end_on_banner()
        self.assertTrue(anti_afk.flush_pending())  # what stop() does
        self.assertEqual(self.enqueue.call_count, 2)

    def test_test_run_presses_nothing(self):
        with (patch.object(anti_afk, 'DRY_RUN', True), patch.object(anti_afk, 'inputs') as inputs,
              patch.object(anti_afk.threading, 'Thread') as thread, patch('builtins.print') as log):
            anti_afk.end_match('victory', self.BANNER)
        thread.assert_not_called()
        inputs.press.assert_not_called()
        self.enqueue.assert_not_called()
        self.assertIsNone(anti_afk.pending['record'])
        self.assertTrue(any('on best_play' in str(call.args[0]) for call in log.call_args_list))


class ScoreboardOnlyWhileSharing(unittest.TestCase):
    """Turning sharing off means no Tab presses: the names are only used by the leaderboard."""

    def setUp(self):
        stats_client.enabled.clear()
        patchers = [patch.object(anti_afk, 'rules', anti_afk.load_rules(anti_afk.RULES_FILE)),
                    patch.dict(anti_afk.match, {'start': 1000.0, 'players': None, 'scoreboard': None,
                                                'scoreboard_at': 0.0, 'tries': 0, 'over_at': None})]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def test_no_scoreboard_read_while_sharing_is_off(self):
        with patch.object(anti_afk.time, 'time', return_value=2000.0):
            self.assertFalse(anti_afk.scoreboard_due(anti_afk.PLAYING, anti_afk.PLAYING, 10))
            stats_client.enabled.set()
            self.addCleanup(stats_client.enabled.clear)
            self.assertTrue(anti_afk.scoreboard_due(anti_afk.PLAYING, anti_afk.PLAYING, 10))

    def test_no_final_read_while_sharing_is_off(self):
        bo6 = anti_afk.load_rules(os.path.join(os.path.dirname(FIXTURES), '..', 'profiles', 'cod24-cod.exe.json'))
        screen = {'name': bo6['scoreboard']['end_screens'][0]}
        with patch.object(anti_afk, 'rules', bo6):
            self.assertFalse(anti_afk.final_read_wanted(screen, 'victory'))
            stats_client.enabled.set()
            self.addCleanup(stats_client.enabled.clear)
            self.assertTrue(anti_afk.final_read_wanted(screen, 'victory'))


class ScoreboardTiming(unittest.TestCase):
    BOARD = BOARDS['bo6_b']

    def setUp(self):
        stats_client.enabled.set()  # the scoreboard is only read while sharing is on
        self.addCleanup(stats_client.enabled.clear)
        self.rules, _ = board_rules(self.BOARD)
        for name, value in (('rules', self.rules), ('game_hwnd', 7), ('DRY_RUN', False)):
            patcher = patch.object(anti_afk, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(anti_afk.match, {'start': None, 'players': None, 'scoreboard': None,
                                              'scoreboard_at': 0.0, 'tries': 0, 'over_at': None})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_read_30_seconds_into_the_match_while_playing(self):
        with patch.object(anti_afk.time, 'time', return_value=1000.0):
            anti_afk._track_match(anti_afk.PLAYING, None)
        self.assertEqual(anti_afk.match['scoreboard_at'], 1030.0)
        with patch.object(anti_afk.time, 'time', return_value=1029.0):
            self.assertFalse(anti_afk.scoreboard_due(anti_afk.PLAYING, anti_afk.PLAYING, 10))
        with patch.object(anti_afk.time, 'time', return_value=1031.0):
            self.assertTrue(anti_afk.scoreboard_due(anti_afk.PLAYING, anti_afk.PLAYING, 10))
            self.assertFalse(anti_afk.scoreboard_due(anti_afk.SCREEN, anti_afk.PLAYING, 10))  # killcam, menu...
            self.assertFalse(anti_afk.scoreboard_due(anti_afk.PLAYING, anti_afk.RESUMING, 10))
            self.assertFalse(anti_afk.scoreboard_due(anti_afk.PLAYING, anti_afk.PLAYING, 1))

    def read_with(self, full_reads, region=None, is_active=lambda menu_ok=False: True):
        """Run read_scoreboard; the full-screen reads (ocr_boxes) answer full_reads in turn."""
        anti_afk.match.update(start=1000.0, scoreboard='reading')
        user32 = types.SimpleNamespace(GetForegroundWindow=lambda: 7)
        with (patch.object(anti_afk, 'inputs') as inputs, patch.object(anti_afk, 'is_active', side_effect=is_active),
              patch.object(anti_afk, 'wait', return_value=True), patch.object(anti_afk, '_user32', return_value=user32),
              patch.object(anti_afk, 'window_client_rect', return_value=(0, 0, *self.BOARD['size'])),
              patch.object(anti_afk, 'grab', return_value=screenshot(self.BOARD)),
              patch.object(anti_afk, 'ocr_boxes', side_effect=full_reads) as ocr_boxes,
              patch.object(anti_afk, 'ocr_region', side_effect=region or fake_region(self.BOARD)) as ocr_region,
              patch.object(anti_afk.time, 'time', return_value=1100.0)):
            anti_afk.read_scoreboard(1000.0)
        return inputs, ocr_boxes, ocr_region

    FULL = full_items(BOARD)
    CLOSED = [('TIME REMAINING', (1650.0, 90.0, 1790.0, 110.0), 0.9)]

    def test_hold_mode_closes_when_tab_is_let_go(self):
        # The check after letting go sees no scoreboard; the first screenshot finds the tables.
        inputs, ocr_boxes, ocr_region = self.read_with([self.CLOSED, self.FULL])
        inputs.press.assert_called_once_with(anti_afk.Key.tab)
        inputs.release.assert_called_once_with(anti_afk.Key.tab)
        self.assertEqual(ocr_boxes.call_count, 2)  # the other screenshots reuse the tables
        self.assertEqual(ocr_region.call_count, 6)  # two name columns on each of three screenshots
        self.assertEqual(anti_afk.match['scoreboard'], 'done')
        self.assertEqual([anti_afk.roster_key(p['name']) for p in anti_afk.match['players'] if p['team'] == 'ally'],
                         [anti_afk.roster_key(n) for n in self.BOARD['truth'][0]])
        self.assertEqual(len(anti_afk.match['players']), 12)

    def test_toggle_mode_presses_tab_again_to_close(self):
        inputs, _, _ = self.read_with([self.FULL, self.CLOSED, self.FULL])
        self.assertEqual(inputs.press.call_count, 2)
        self.assertEqual(inputs.release.call_count, 2)
        self.assertEqual(len(anti_afk.match['players']), 12)

    def test_closes_a_scoreboard_that_showed_the_mouse_cursor(self):
        # The cursor came up with the scoreboard: the bot is in a menu now (input paused, the
        # key let go) and takes no screenshots, but still closes the scoreboard it opened.
        inputs, _, _ = self.read_with([self.FULL, self.CLOSED], is_active=lambda menu_ok=False: menu_ok)
        self.assertEqual([c.args for c in inputs.press.call_args_list],
                         [(anti_afk.Key.tab,), (anti_afk.Key.tab, True)])
        self.assertEqual((anti_afk.match['scoreboard'], anti_afk.match['tries']), (None, 1))  # tried again later

    def test_does_not_close_what_it_never_opened(self):
        anti_afk.match.update(start=1000.0, scoreboard='reading')
        with (patch.object(anti_afk, 'inputs') as inputs, patch.object(anti_afk, 'wait', return_value=True),
              patch.object(anti_afk, '_window_image') as image):
            inputs.press.return_value = False  # input was paused before the key went out
            self.assertEqual(anti_afk._show_scoreboard(anti_afk.scoreboard_config(), 7, anti_afk.Key.tab,
                                                       lambda closing=False: closing), [])
        image.assert_not_called()
        inputs.press.assert_called_once()

    def test_tries_again_when_the_scoreboard_did_not_open(self):
        self.read_with([self.CLOSED] * 4)
        self.assertEqual((anti_afk.match['scoreboard'], anti_afk.match['scoreboard_at'], anti_afk.match['tries']),
                         (None, 1120.0, 1))

    def test_gives_up_after_the_last_try(self):
        anti_afk.match['tries'] = 2
        self.read_with([self.CLOSED] * 4)
        self.assertEqual(anti_afk.match['scoreboard'], 'done')
        self.assertIsNone(anti_afk.match['players'])

    def test_test_run_sends_nothing(self):
        anti_afk.match.update(start=1000.0, scoreboard='reading')
        with patch.object(anti_afk, 'DRY_RUN', True), patch.object(anti_afk, 'inputs') as inputs:
            anti_afk.read_scoreboard(1000.0)
        inputs.press.assert_not_called()
        self.assertEqual(anti_afk.match['scoreboard'], 'done')

    def test_match_end_queues_the_players(self):
        players = [{'name': 'Alpha', 'team': 'ally'}]
        use_temp_db(self)
        anti_afk.match.update(start=time.time() - 600, players=players)
        with (patch.object(anti_afk, 'active_game', 'cod24-cod.exe'),
              patch.object(anti_afk.stats_client, 'enqueue', return_value=True) as enqueue):
            anti_afk.end_match('victory')
        game, _, duration, result, sent = enqueue.call_args.args
        self.assertEqual((game, round(duration), result, sent), ('cod24-cod.exe', 600, 'victory', players))
        self.assertIsNone(anti_afk.match['players'])
        saved, = local_db.matches()
        self.assertEqual((saved['id'], saved['game'], saved['duration_s'], saved['players'], saved['precise']),
                         (enqueue.call_args.kwargs['match_id'], 'cod24-cod.exe', 600, players, True))


if __name__ == '__main__':
    unittest.main()
