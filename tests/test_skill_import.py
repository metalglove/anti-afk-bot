"""Tests for reading an Activision data export. All data here is made up.
Run with: python -m unittest discover tests"""
import datetime as dt
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import local_db  # noqa: E402
import skill_import  # noqa: E402
import stats_client  # noqa: E402

HEADER = ['UTC Timestamp', 'Account Type', 'Device Type', 'Game Type', 'Match ID', 'Match Start Timestamp',
          'Match End Timestamp', 'Map', 'Team', 'Match Outcome', 'Operator', 'Skill', 'Score', 'Kills', 'Deaths',
          'IP Address', 'Lifetime Wins']


def ts(text):
    return dt.datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=dt.timezone.utc).timestamp()


def row(start, end, skill, mode='Hardpoint', map_='Sentry', outcome='loss', score='0', kills='0', deaths='1'):
    return ['2026-11-06 00:00:00', 'acct', 'pc', mode, 'match-123', start, end, map_, 'axis', outcome, 'op',
            str(skill), score, kills, deaths, '203.0.113.7', '99']


def table(header, rows):
    cells = ''.join(f'<th>{h}</th>' for h in header)
    body = ''.join('<tr>' + ''.join(f'<td>{c}</td>' for c in r) + '</tr>' for r in rows)
    return f'<table>\n<tr>{cells}</tr>{body}</table>'


MW4 = [row('2026-11-05 21:30:11', '2026-11-05 21:40:31', -136, score='7155', kills='49', deaths='25'),
       row('2026-11-05 22:26:52', '2026-11-05 22:28:23', -103),
       row('2026-11-05 22:26:52', '2026-11-05 22:28:23', -103),  # the export repeats matches
       row('2026-11-06 00:38:14', '2026-11-06 00:44:32', -249, outcome='win')]
BO6 = [row('2025-01-29 21:10:16', '2025-01-29 21:10:35', -219, map_='Extraction')]
EXPORT = f"""<!DOCTYPE html><html><head><meta charset="utf-8"/><title>Activision SAR Report</title></head><body>
<h1>Activision SAR Report</h1>
<h1>Activision Account</h1><h2>General</h2>{table(['Name', 'Value'], [['Email', 'someone@example.com']])}
<h1>Call of Duty: Black Ops 6</h1>
<h2>marketplace balances</h2>{table(['Currency', 'Balance', 'Other'], [['COD Points', '100', 'x']])}
<h2>Multiplayer Match Data (reverse chronological)</h2>{table(HEADER, BO6)}
<h2>Zombies Match Data (reverse chronological)</h2>{table(HEADER, [row('2025-01-01 10:00:00', '2025-01-01 10:30:00', 5)])}
<h1>Call of Duty: Modern Warfare 4</h1>
<h2>Multiplayer Match Data (reverse chronological)</h2>{table(HEADER, list(reversed(MW4)))}
<h1>Call of Duty: Vanguard</h1>
<h2>Multiplayer Match Data (reverse chronological)</h2>{table(HEADER, [row('2023-01-01 10:00:00', '2023-01-01 10:10:00', 1)])}
</body></html>"""


class Clock:
    """Stands in for stats_client._clock: time only moves when a test says so."""
    now = 1000.0

    def __call__(self):
        return self.now


class TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.clock = Clock()
        clock = patch.object(stats_client, '_clock', self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        stats_client.reset_holds()  # no wait held from another test
        self.addCleanup(stats_client.reset_holds)
        patcher = patch.object(local_db, 'DB_FILE', os.path.join(self.dir.name, 'afk.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        server = patch.object(stats_client, 'SERVER_URL', 'https://afk.test')
        server.start()
        self.addCleanup(server.stop)
        self.addCleanup(stats_client.enabled.clear)

    def write(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        return path

    def zip(self, text):
        path = os.path.join(self.dir.name, '123-ACTIVISION_ACCOUNT.zip')
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('SAR/123-ACTIVISION_ACCOUNT.html', text)
        return path

    def share(self, *lobbies):
        """Matches the bot recorded and the server took."""
        for lobby_id, game, started in lobbies:
            local_db.add_match(game, started, 600, 'defeat', match_id=lobby_id)
            local_db.mark_shared(lobby_id, 'sent', 'https://afk.test')


class LoadExport(TempDir):
    def test_reads_zip_and_html_alike(self):
        from_zip = skill_import.load_export(self.zip(EXPORT))
        from_html = skill_import.load_export(self.write('report.html', EXPORT))
        self.assertEqual(from_zip, from_html)
        self.assertEqual(set(from_zip), {'cod.exe', 'cod24-cod.exe'})  # Vanguard and zombies are ignored

    def test_match_rows_oldest_first_without_duplicates(self):
        mw4 = skill_import.load_export(self.write('report.html', EXPORT))['cod.exe']
        self.assertEqual([m.skill for m in mw4], [-136, -103, -249])
        first = mw4[0]
        self.assertEqual(first, skill_import.Match(ts('2026-11-05 21:30:11'), ts('2026-11-05 21:40:31'), -136,
                                                   'Hardpoint', 'Sentry', 'loss', 7155, 49, 25))

    def test_no_match_data_is_a_readable_error(self):
        with self.assertRaises(ValueError) as e:
            skill_import.load_export(self.write('other.html', '<h1>Something else</h1><table><tr><th>x</th></tr></table>'))
        self.assertIn('No multiplayer match data', str(e.exception))
        with self.assertRaises(ValueError):
            skill_import.load_export(self.write('broken.zip', 'not a zip'))

    def test_only_match_columns_are_stored(self):
        skill_import.import_export(self.write('report.html', EXPORT))
        with sqlite3.connect(local_db.DB_FILE) as conn:
            columns = [r[1] for r in conn.execute('PRAGMA table_info(skill_history)')]
            values = [str(v) for row in conn.execute('SELECT * FROM skill_history') for v in row]
        conn.close()
        self.assertEqual(columns, [*local_db.SKILL_COLUMNS, 'match_id'])
        self.assertEqual(len(values), 4 * len(columns))  # 3 MW4 + 1 BO6 rows
        with open(local_db.DB_FILE, 'rb') as f:
            raw = f.read()
        for secret in ('203.0.113.7', 'match-123', 'someone@example.com', 'acct'):
            self.assertNotIn(secret, values)
            self.assertNotIn(secret.encode(), raw)


class Matching(unittest.TestCase):
    ROWS = [{'start': 1000.0}, {'start': 2000.0}, {'start': 3000.0}]

    def test_window_edges(self):
        lobbies = [{'id': 'early', 'started_at': 1000 + 180}, {'id': 'late', 'started_at': 2000 - 60},
                   {'id': 'outside', 'started_at': 3000 + 181}]
        self.assertEqual(skill_import.match_lobbies(self.ROWS, lobbies), {'early': 0, 'late': 1})

    def test_closest_pair_wins_and_rows_are_used_once(self):
        lobbies = [{'id': 'a', 'started_at': 1030}, {'id': 'b', 'started_at': 1010}]
        self.assertEqual(skill_import.match_lobbies(self.ROWS, lobbies), {'b': 0})

    def test_matches_from_matches_csv_use_a_window_around_their_minute(self):
        # The minute is up to 60 s before the bot's real start: the window ends 60 s later.
        lobbies = [{'id': 'late_start', 'started_at': 1000 + 180, 'precise': False},
                   {'id': 'early_row', 'started_at': 2000 - 120, 'precise': False},
                   {'id': 'outside', 'started_at': 3000 + 181, 'precise': False}]
        self.assertEqual(skill_import.match_lobbies(self.ROWS, lobbies), {'late_start': 0, 'early_row': 1})
        self.assertEqual(skill_import.match_lobbies(self.ROWS, [{'id': 'x', 'started_at': 1000 - 121, 'precise': False}]),
                         {})


class Import(TempDir):
    def lobby_skills(self):
        return [call for call in self.calls if call[1] == '/v1/lobby-skills']

    def fake(self, method, path, body=None, identity=None):
        self.calls.append((method, path, body))
        return {'accepted': len(body['lobbies'])} if path == '/v1/lobby-skills' else {'status': 'accepted'}

    def setUp(self):
        super().setUp()
        self.calls = []
        patcher = patch.object(stats_client, 'request', side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The bot was PLAYING 40 s after the second MW4 match started; another lobby has no row.
        self.share(('lobby-1', 'cod.exe', ts('2026-11-05 22:27:32')), ('lobby-2', 'cod.exe', ts('2026-11-04 10:00:00')))

    def sharing(self):
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'Idle-Otter-1234'})
        stats_client.enabled.set()

    def test_sends_only_matched_lobbies_when_sharing(self):
        self.sharing()
        report = skill_import.import_export(self.write('report.html', EXPORT))
        self.assertEqual(report['games']['cod.exe'], {'matches': 3, 'new': 3, 'latest_skill': -249, 'matched_lobbies': 1})
        self.assertEqual(report['sent'], 1)
        self.assertIsNone(report['send_error'])
        [(_, _, body)] = self.lobby_skills()
        self.assertEqual(body, {'lobbies': [{'lobby_id': 'lobby-1', 'skill': -103, 'mode': 'Hardpoint', 'map': 'Sentry'}]})
        series = skill_import.summary('cod.exe')['series']
        self.assertEqual([afk for _, _, afk in series], [False, True, False])
        self.assertEqual(local_db.get_match('lobby-1')['skill'], -103)
        self.assertTrue(local_db.get_match('lobby-1')['skill_sent'])

    def test_every_recorded_match_gets_its_skill_but_only_shared_ones_are_sent(self):
        self.sharing()
        local_id = local_db.add_match('cod.exe', ts('2026-11-05 21:30:41'), 600, 'defeat')   # never shared
        old_csv = local_db.add_match('cod.exe', ts('2026-11-06 00:38:00'), 360, 'victory', precise=False)
        report = skill_import.import_export(self.write('report.html', EXPORT))
        self.assertEqual(report['games']['cod.exe']['matched_lobbies'], 3)
        self.assertEqual((local_db.get_match(local_id)['skill'], local_db.get_match(old_csv)['skill']), (-136, -249))
        [(_, _, body)] = self.lobby_skills()
        self.assertEqual([item['lobby_id'] for item in body['lobbies']], ['lobby-1'])
        self.assertEqual([afk for _, _, afk in skill_import.summary('cod.exe')['series']], [True, True, True])

    def test_nothing_is_sent_while_sharing_is_off(self):
        report = skill_import.import_export(self.write('report.html', EXPORT))
        self.assertEqual((report['sent'], self.lobby_skills()), (0, []))
        self.assertEqual(report['games']['cod.exe']['matched_lobbies'], 1)

    def test_an_import_records_when_it_happened(self):
        self.assertIsNone(skill_import.last_import())
        with patch.object(skill_import.time, 'time', return_value=1800000000.0):
            skill_import.import_export(self.write('report.html', EXPORT))
        self.assertEqual(skill_import.last_import(), 1800000000.0)
        with patch.object(skill_import.time, 'time', return_value=1800700000.0):
            skill_import.import_export(self.write('report.html', EXPORT))  # nothing new is still an import
        self.assertEqual(skill_import.last_import(), 1800700000.0)

    def test_an_export_imported_before_times_were_recorded_counts_from_its_newest_match(self):
        local_db.add_skill_rows('cod.exe', skill_import.load_export(self.write('report.html', EXPORT))['cod.exe'])
        newest = local_db.skill_rows('cod.exe')[-1]['start']
        self.assertIsNone(local_db.skill_imported_at())  # as an older version left it
        self.assertEqual(skill_import.last_import(), newest)

    def test_an_unreadable_export_records_nothing(self):
        with self.assertRaises(ValueError):
            skill_import.import_export(self.write('other.html', '<html><body><p>Nothing here</p></body></html>'))
        self.assertIsNone(skill_import.last_import())

    def test_a_second_import_adds_nothing_and_resends_nothing(self):
        self.sharing()
        path = self.write('report.html', EXPORT)
        skill_import.import_export(path)
        report = skill_import.import_export(path)
        self.assertEqual((report['games']['cod.exe']['new'], report['sent'], len(self.lobby_skills())), (0, 0, 1))

    def test_an_import_sends_one_request_and_leaves_the_rest_to_the_uploader(self):
        # So a big import doesn't hold the uploader (matches, sessions) up while it sends.
        self.sharing()
        with patch.object(stats_client, 'send_pending_skills', return_value=(1, None)) as send:
            report = skill_import.import_export(self.write('report.html', EXPORT))
        send.assert_called_once_with(max_batches=1)
        self.assertEqual(report['sent'], 1)
        self.assertTrue(stats_client._wake.is_set())

    def test_busy_server_leaves_skills_to_the_uploader(self):
        self.sharing()
        path = self.write('report.html', EXPORT)
        with patch.object(stats_client, 'request', side_effect=stats_client.ServerError(429, retry_after=900)):
            report = skill_import.import_export(path)
        self.assertEqual((report['sent'], report['pending']), (0, 1))
        self.assertIn('15 minutes', report['send_error'])
        self.assertIn('by themselves', report['send_error'])
        self.assertTrue(stats_client._wake.is_set())  # the uploader was told
        report = skill_import.import_export(path)  # importing again doesn't skip the wait
        self.assertEqual((report['sent'], self.lobby_skills()), (0, []))
        self.clock.now += 899
        self.assertEqual(stats_client.step(), 1)
        self.assertEqual(self.lobby_skills(), [])
        self.clock.now += 1
        stats_client.step()
        [(_, _, body)] = self.lobby_skills()
        self.assertEqual(body['lobbies'][0]['lobby_id'], 'lobby-1')
        self.assertEqual(stats_client.pending_skill_count(), 0)

    def test_skills_of_a_match_uploaded_after_the_import_go_out_with_the_uploader(self):
        self.sharing()
        # The bot was PLAYING 30 s after the first MW4 match started, and it's still queued.
        queued = local_db.add_match('cod.exe', ts('2026-11-05 21:30:41'), 600, 'defeat', match_id='lobby-3')
        local_db.queue_match(queued, 'https://afk.test')
        report = skill_import.import_export(self.write('report.html', EXPORT))
        self.assertEqual((report['sent'], report['pending']), (1, 0))  # lobby-1 only: the server has it
        self.assertEqual(local_db.get_match(queued)['skill'], -136)

        def fake(method, path, body=None, identity=None, timeout=None):
            self.calls.append((method, path, body))
            if path == '/v1/lobbies/batch':
                return {'results': [{'id': item['id'], 'status': 'accepted'} for item in body['lobbies']]}
            return {'accepted': len(body['lobbies'])}

        with patch.object(stats_client, 'request', side_effect=fake):
            stats_client.step()  # the match goes out, then its skill
        self.assertEqual([path for _, path, _ in self.calls[-2:]], ['/v1/lobbies/batch', '/v1/lobby-skills'])
        self.assertEqual(self.calls[-1][2], {'lobbies': [{'lobby_id': 'lobby-3', 'skill': -136, 'mode': 'Hardpoint',
                                                          'map': 'Sentry'}]})
        self.assertTrue(local_db.get_match(queued)['skill_sent'])


class SharedLog(TempDir):
    def test_accepted_and_duplicate_lobbies_are_marked_shared(self):
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'x', 'enabled_at': 1,
                                    'history_imported': True})
        stats_client.enabled.set()
        stats_client.enqueue('cod.exe', time.time() - 900, 600, 'victory', [])
        stats_client.enqueue('cod.exe', time.time() - 1800, 600, 'defeat', [])
        def batch(method, path, body=None, identity=None, timeout=None):
            statuses = iter(['accepted', 'duplicate'])
            return {'results': [{'id': item['id'], 'status': next(statuses)} for item in body['lobbies']]}

        with patch.object(stats_client, 'request', side_effect=batch):
            stats_client.step()
        logged = stats_client.shared_lobbies()
        self.assertEqual([lobby['result'] for lobby in logged], ['defeat', 'victory'])  # oldest first
        self.assertEqual(set(logged[0]), {'id', 'game', 'started_at', 'duration_s', 'result'})

    def test_rejected_lobbies_are_not_shared(self):
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'x', 'enabled_at': 1,
                                    'history_imported': True})
        stats_client.enabled.set()
        stats_client.enqueue('cod.exe', time.time() - 900, 600, 'victory', [])
        rejected = lambda method, path, body=None, identity=None, timeout=None: {'results': [
            {'id': item['id'], 'status': 'rejected', 'error': 'implausible'} for item in body['lobbies']]}
        with patch.object(stats_client, 'request', side_effect=rejected), patch('builtins.print'):
            stats_client.step()
        self.assertEqual(stats_client.shared_lobbies(), [])

    def shared_with_skills(self, count):
        stats_client.save_identity({'client_id': 'id', 'secret': 's', 'display_name': 'x'})
        stats_client.enabled.set()
        for i in range(count):
            local_db.add_match('cod.exe', 1700000000.0 + i * 700, 600, 'defeat', match_id=f'l{i}')
            local_db.mark_shared(f'l{i}', 'sent', 'https://afk.test')
            local_db.update_match(f'l{i}', skill=i)

    def test_skills_go_out_in_batches_and_each_is_marked_as_it_is_taken(self):
        self.shared_with_skills(2500)
        replies = [{'accepted': 1000}, {'accepted': 1000}, stats_client.ServerError(429, retry_after=1200)]
        with patch.object(stats_client, 'request', side_effect=replies) as req:
            sent, error = stats_client.send_pending_skills()
        self.assertEqual((sent, error.status), (2000, 429))
        self.assertEqual([len(call.args[2]['lobbies']) for call in req.call_args_list], [1000, 1000, 500])
        self.assertEqual(stats_client.pending_skill_count(), 500)  # the two the server took stay marked
        self.assertEqual(req.call_args_list[0].args[2]['lobbies'][0]['lobby_id'], 'l2499')  # newest first
        with patch.object(stats_client, 'request', side_effect=lambda m, p, b, i: {'accepted': len(b['lobbies'])}) as req:
            self.assertEqual(stats_client.step(), 1200)  # the uploader keeps to the wait
            self.clock.now += 1200
            self.assertEqual(stats_client.step(), stats_client.IDLE)
        self.assertEqual([len(call.args[2]['lobbies']) for call in req.call_args_list], [500])
        self.assertEqual(stats_client.pending_skill_count(), 0)

    def test_a_refused_skill_request_is_split_down_to_the_bad_rating(self):
        self.shared_with_skills(8)

        def fake(method, path, body, identity):
            if any(item['lobby_id'] == 'l5' for item in body['lobbies']):
                raise stats_client.ServerError(422, 'invalid', 'lobbies.0.map: too long')
            return {'accepted': len(body['lobbies'])}

        with patch.object(stats_client, 'request', side_effect=fake), patch('builtins.print') as printed:
            self.assertEqual(stats_client.send_pending_skills(), (7, None))
        self.assertEqual(stats_client.pending_skill_count(), 0)
        self.assertIn('too long', printed.call_args.args[0])

    def test_a_server_refusing_every_skill_request_drops_none(self):
        self.shared_with_skills(8)
        refusal = stats_client.ServerError(413, 'too_large')
        with patch.object(stats_client, 'request', side_effect=refusal), patch('builtins.print'):
            sent, error = stats_client.send_pending_skills()
        self.assertEqual((sent, error.status), (0, 413))
        self.assertEqual(stats_client.pending_skill_count(), 8)  # all still wait for a working server


class Summary(TempDir):
    def history(self, skills, afk=False, older=0):
        """Export rows for MW4, 15 minutes apart; the first `older` ones 100 days earlier."""
        rows = [skill_import.Match(1_000_000 + i * 900 - (100 * 86400 if i < older else 0),
                                   1_000_000 + i * 900 + 600 - (100 * 86400 if i < older else 0),
                                   s, 'Hardpoint', 'Sentry', 'loss', 0, 0, 0) for i, s in enumerate(skills)]
        local_db.add_skill_rows('cod.exe', rows)
        if afk:
            links = {}
            for r in local_db.skill_rows('cod.exe'):
                links[local_db.add_match('cod.exe', r['start'] + 30, 600, 'loss')] = r['row_id']
            local_db.link_skills('cod.exe', links)

    def test_no_data(self):
        self.assertEqual(skill_import.summary('cod.exe'), {'latest': None, 'latest_at': None, 'average': None,
                                                           'trend': None, 'band': None, 'recommendation': None,
                                                           'series': [], 'averages': [], 'matches': 0,
                                                           'afk_matches': 0})
        self.assertEqual(skill_import.games(), [])

    def test_rolling_average_of_the_last_50(self):
        self.assertEqual(skill_import.rolling_averages([100, 200, 300, 400, 500]), [100, 150, 200, 250, 300])
        averages = skill_import.rolling_averages(list(range(120)))
        self.assertEqual(averages[49], 24.5)    # 0..49
        self.assertEqual(averages[119], 94.5)   # 70..119: older matches no longer count

    def test_default_band_is_the_25th_and_50th_percentile_of_the_average(self):
        self.history([100, 200, 300, 400, 500])  # running averages 100, 150, 200, 250, 300
        summary = skill_import.summary('cod.exe')
        self.assertEqual(summary['band'], (150, 200))
        self.assertEqual((summary['average'], summary['latest']), (300, 500))
        self.assertEqual(summary['recommendation'], 'afk')  # the average is high: stand AFK again
        self.assertAlmostEqual(summary['trend'], 100)
        self.assertEqual(skill_import.games(), ['cod.exe'])

    def test_counts_matches_and_those_with_the_bot(self):
        self.history([100, 200, 300], afk=True)
        later = [skill_import.Match(2_000_000 + i * 900, 2_000_000 + i * 900 + 600, s, 'Hardpoint', 'Sentry',
                                    'win', 0, 0, 0) for i, s in enumerate([400, 500])]  # played without the bot
        local_db.add_skill_rows('cod.exe', later)
        summary = skill_import.summary('cod.exe')
        self.assertEqual((summary['matches'], summary['afk_matches']), (5, 3))
        self.assertEqual([afk for _, _, afk in summary['series']], [True, True, True, False, False])

    def test_play_keep_and_afk(self):
        self.history([400] * 4 + [100] * 6)  # the average falls to 220, the lowest it's been
        summary = skill_import.summary('cod.exe')
        self.assertAlmostEqual(summary['average'], 220)
        self.assertEqual(summary['recommendation'], 'play')
        self.assertEqual(skill_import.summary('cod.exe', low=100, high=300)['recommendation'], 'keep')
        self.assertEqual(skill_import.summary('cod.exe', low=0, high=150)['recommendation'], 'afk')

    def test_one_low_match_doesnt_change_the_advice(self):
        # The rating climbed to 600; then one match at 100, the lowest ever. Matchmaking goes
        # by the last 50, so the average is still high: stand AFK, not "play normally".
        self.history([200] * 50 + [600] * 49 + [100])
        summary = skill_import.summary('cod.exe')
        self.assertEqual(summary['latest'], 100)
        self.assertAlmostEqual(summary['average'], 590)
        self.assertEqual(summary['recommendation'], 'afk')

    def test_band_uses_the_last_90_days(self):
        # Only the averages of the last 90 days make the band, though older matches are in them.
        self.history([1000] * 10 + [100, 110, 120], older=10)
        low, high = skill_import.summary('cod.exe')['band']
        averages = [(10000 + 100) / 11, (10000 + 210) / 12, (10000 + 330) / 13]
        self.assertAlmostEqual(low, (averages[2] + averages[1]) / 2)
        self.assertAlmostEqual(high, averages[1])

    def test_series_and_trend_are_limited(self):
        self.history(list(range(300)), afk=True)
        summary = skill_import.summary('cod.exe')
        self.assertEqual(len(summary['series']), 200)
        self.assertEqual(summary['series'][-1][1:], (299, True))
        self.assertEqual(len(summary['averages']), 200)
        self.assertAlmostEqual(summary['averages'][-1], 274.5)  # 250..299
        self.assertAlmostEqual(summary['trend'], 1)


if __name__ == '__main__':
    unittest.main()
