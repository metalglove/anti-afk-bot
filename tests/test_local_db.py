"""Tests for the local match database (afk.db). Run with: python -m unittest discover tests"""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import local_db  # noqa: E402

SERVER = 'https://afk.test'


def local(text):
    """Unix time of a local 'YYYY-MM-DD HH:MM', as matches.csv wrote it."""
    return time.mktime(time.strptime(text, '%Y-%m-%d %H:%M'))


class TempDb(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = os.path.join(self.dir.name, 'afk.db')
        self.csv = os.path.join(self.dir.name, 'matches.csv')
        for attr, value in (('DB_FILE', self.db), ('CSV_FILE', self.csv)):
            patcher = patch.object(local_db, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_csv(self, text):
        with open(self.csv, 'w', encoding='utf-8', newline='') as f:
            f.write(text)


class DataDir(unittest.TestCase):
    APP = os.path.join('C:\\', 'Users', 'me', 'OneDrive', 'AntiAFK')
    LOCAL = os.path.join('C:\\', 'Users', 'me', 'AppData', 'Local')

    def test_downloaded_app_uses_localappdata(self):
        self.assertEqual(local_db.data_dir({'LOCALAPPDATA': self.LOCAL}, frozen=True, app_dir=self.APP),
                         os.path.join(self.LOCAL, 'AntiAFK'))

    def test_running_from_source_stays_next_to_the_code(self):
        self.assertEqual(local_db.data_dir({'LOCALAPPDATA': self.LOCAL}, frozen=False, app_dir=self.APP), self.APP)

    def test_environment_variable_overrides_both(self):
        for frozen in (True, False):
            self.assertEqual(local_db.data_dir({'LOCALAPPDATA': self.LOCAL, 'ANTIAFK_DATA_DIR': 'D:\\afk'},
                                               frozen=frozen, app_dir=self.APP), 'D:\\afk')

    def test_without_localappdata_the_app_folder_is_used(self):
        self.assertEqual(local_db.data_dir({}, frozen=True, app_dir=self.APP), self.APP)
        self.assertEqual(local_db.data_dir({'LOCALAPPDATA': ''}, frozen=True, app_dir=self.APP), self.APP)

    def test_the_csv_is_still_read_from_the_app_folder(self):
        self.assertEqual(os.path.dirname(local_db.CSV_FILE), local_db.APP_DIR)

    def test_the_data_folder_is_created_on_first_use(self):
        with tempfile.TemporaryDirectory() as directory:
            db = os.path.join(directory, 'AntiAFK', 'afk.db')
            with patch.object(local_db, 'DB_FILE', db):
                local_db.add_match('cod.exe', 1000.0, 600, 'victory')
                self.assertTrue(os.path.isfile(db))
                self.assertEqual(len(local_db.matches()), 1)


class Schema(TempDb):
    def test_created_once_and_versioned(self):
        local_db.add_match('cod.exe', 1000.0, 600, 'victory')
        local_db._ready.discard(self.db)  # as if the app started again
        local_db.add_match('cod.exe', 2000.0, 600, 'defeat')
        with sqlite3.connect(self.db) as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
        self.assertEqual(version, local_db.SCHEMA_VERSION)
        self.assertEqual(tables, {'matches', 'skill_history', 'identity', 'sessions', 'meta'})
        self.assertEqual(len(local_db.matches()), 2)

    def test_a_version_1_database_gets_sessions_and_keeps_its_matches(self):
        conn = sqlite3.connect(self.db, isolation_level=None)  # as the app before sessions left it
        local_db._run(conn, local_db.SCHEMA)
        conn.execute('PRAGMA user_version = 1')
        conn.execute("INSERT INTO matches (id, game, started_at, duration_s, result) "
                     "VALUES ('m1', 'cod.exe', 1000, 600, 'victory')")
        conn.close()
        local_db.start_session(5000.0)
        self.assertEqual([m['id'] for m in local_db.matches()], ['m1'])
        self.assertEqual(len(local_db.sessions()), 1)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], local_db.SCHEMA_VERSION)
        conn.close()

    def test_a_version_3_database_gets_the_window_columns_and_still_works_for_the_older_app(self):
        conn = sqlite3.connect(self.db, isolation_level=None)
        for script in (local_db.SCHEMA, local_db.SESSIONS_SCHEMA, local_db.META_SCHEMA):
            local_db._run(conn, script)
        conn.execute('PRAGMA user_version = 3')
        conn.execute("INSERT INTO matches (id, game, started_at, duration_s, result) VALUES ('m1', 'cod.exe', 1000, 600, 'tie')")
        conn.close()
        local_db.add_match('cod.exe', 5000, 600, 'victory', window=(1280, 720))
        rows = local_db.matches()
        self.assertEqual([(r['window_w'], r['window_h']) for r in rows], [(None, None), (1280, 720)])
        session = local_db.start_session(1000)
        self.assertIsNone(local_db.sessions()[0]['unknown_screens'])
        local_db.update_session(session, unknown_screens=3)
        self.assertEqual(local_db.sessions()[0]['unknown_screens'], 3)
        conn = sqlite3.connect(self.db, isolation_level=None)  # what the older app writes
        conn.execute("INSERT INTO matches (id, game, started_at, duration_s, result) VALUES ('m2', 'cod.exe', 9000, 600, 'tie')")
        conn.close()
        self.assertEqual(len(local_db.matches()), 3)

    def test_a_version_2_database_gets_the_meta_table_and_keeps_its_rows(self):
        conn = sqlite3.connect(self.db, isolation_level=None)  # as the app before import times left it
        local_db._run(conn, local_db.SCHEMA)
        local_db._run(conn, local_db.SESSIONS_SCHEMA)
        conn.execute('PRAGMA user_version = 2')
        conn.execute("INSERT INTO skill_history (game, start, end, skill) VALUES ('cod.exe', 1000, 1600, -120)")
        conn.execute("INSERT INTO sessions (id, started_at, ended_at) VALUES ('s1', 1000, 2000)")
        conn.close()
        self.assertIsNone(local_db.skill_imported_at())  # never recorded, though there are export rows
        self.assertEqual([r['skill'] for r in local_db.skill_rows('cod.exe')], [-120])
        self.assertEqual([s['id'] for s in local_db.sessions()], ['s1'])
        local_db.set_skill_imported(5000.0)
        self.assertEqual(local_db.skill_imported_at(), 5000.0)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], local_db.SCHEMA_VERSION)
        conn.close()

    def test_import_time_is_kept_and_replaced(self):
        self.assertIsNone(local_db.skill_imported_at())
        local_db.set_skill_imported(1700000000.5)
        local_db._ready.discard(self.db)  # as if the app started again
        self.assertEqual(local_db.skill_imported_at(), 1700000000.5)
        local_db.set_skill_imported(1700600000)
        self.assertEqual(local_db.skill_imported_at(), 1700600000.0)

    def test_no_wal_files_next_to_the_database(self):
        for i in range(5):
            local_db.add_match('cod.exe', 1000.0 + i, 600, 'victory')
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['afk.db'])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        conn.close()

    def test_writes_from_several_threads(self):
        errors = []

        def write(n):
            try:
                for i in range(25):
                    local_db.add_match('cod.exe', n * 1000 + i, 600, 'victory')
            except Exception as e:  # noqa: BLE001 - collected for the assertion below
                errors.append(e)
        threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((errors, len(local_db.matches())), ([], 200))

    def test_match_round_trip(self):
        match_id = local_db.add_match('cod24-cod.exe', 1700000000.5, 600.4, 'victory',
                                      players=[{'name': 'A', 'team': 'ally'}], team_scores=(97, 250), final_read=True)
        m = local_db.get_match(match_id)
        self.assertEqual((m['duration_s'], m['players'], m['team_scores'], m['final_read'], m['precise'], m['share_state']),
                         (600, [{'name': 'A', 'team': 'ally'}], [97, 250], True, True, 'local'))
        local_db.update_match(match_id, players=[{'name': 'B', 'team': None}])
        self.assertEqual(local_db.get_match(match_id)['players'], [{'name': 'B', 'team': None}])
        with self.assertRaises(ValueError):
            local_db.update_match(match_id, nonsense=1)


class Sharing(TempDb):
    def test_queue_has_no_limit(self):
        ids = [local_db.add_match('cod.exe', 1000.0 + i, 600, 'victory') for i in range(260)]
        for match_id in ids:
            local_db.queue_match(match_id, SERVER)
        self.assertEqual([m['id'] for m in local_db.queued_matches(SERVER)], ids)
        self.assertEqual(local_db.next_queued(SERVER)['id'], ids[0])  # oldest first
        self.assertEqual(local_db.queued_count(SERVER), 260)
        self.assertEqual({m['share_state'] for m in local_db.matches()}, {'queued'})
        self.assertEqual(local_db.queued_count('https://other.test'), 0)

    def test_queued_newest_first(self):
        ids = [local_db.add_match('cod.exe', 1000.0 + i * 700, 600, 'victory') for i in range(5)]
        for match_id in (ids[2], ids[0], ids[4], ids[1], ids[3]):
            local_db.queue_match(match_id, SERVER)
        self.assertEqual([m['id'] for m in local_db.queued_matches(SERVER, limit=3, newest_first=True)],
                         [ids[4], ids[3], ids[2]])

    def test_pending_skills_are_those_of_matches_the_server_has(self):
        def match(start, state, server=SERVER, skill=None):
            match_id = local_db.add_match('cod.exe', start, 600, 'defeat')
            if state != 'local':
                local_db.queue_match(match_id, server)
            if state in ('sent', 'skipped'):
                local_db.mark_shared(match_id, state, server)
            return match_id

        old, new, queued = match(1000.0, 'sent'), match(3000.0, 'sent'), match(5000.0, 'queued')
        skipped, elsewhere, local, no_skill = (match(7000.0, 'skipped'), match(9000.0, 'sent', 'https://other.test'),
                                               match(11000.0, 'local'), match(13000.0, 'sent'))
        local_db.add_skill_rows('cod.exe', [{'start': 1000.0 + i * 2000, 'end': 1600.0 + i * 2000, 'skill': -100 - i,
                                             'mode': 'Hardpoint', 'map': 'Sentry', 'outcome': 'loss', 'score': 0,
                                             'kills': 0, 'deaths': 0} for i in range(6)])
        rows = local_db.skill_rows('cod.exe')
        local_db.link_skills('cod.exe', dict(zip((old, new, queued, skipped, elsewhere, local),
                                                 (r['row_id'] for r in rows))))
        self.assertEqual(local_db.pending_skills(SERVER), [
            {'lobby_id': new, 'skill': -101, 'mode': 'Hardpoint', 'map': 'Sentry'},
            {'lobby_id': old, 'skill': -100, 'mode': 'Hardpoint', 'map': 'Sentry'}])  # newest first
        self.assertEqual(local_db.pending_skill_count(SERVER), 2)
        local_db.mark_skill_sent([old])
        self.assertEqual([s['lobby_id'] for s in local_db.pending_skills(SERVER)], [new])
        local_db.mark_shared(queued, 'sent', SERVER)  # uploaded after the import: its skill waits too
        self.assertEqual([s['lobby_id'] for s in local_db.pending_skills(SERVER, limit=1)], [queued])
        self.assertEqual(local_db.pending_skill_count(SERVER), 2)
        self.assertNotIn(no_skill, [s['lobby_id'] for s in local_db.pending_skills(SERVER)])

    def test_a_skill_linked_again_is_only_sent_again_when_it_changed(self):
        match_id = local_db.add_match('cod.exe', 1000.0, 600, 'defeat')
        local_db.queue_match(match_id, SERVER)
        local_db.mark_shared(match_id, 'sent', SERVER)
        local_db.add_skill_rows('cod.exe', [{'start': s, 'end': s + 600, 'skill': k, 'mode': None, 'map': None,
                                             'outcome': None, 'score': None, 'kills': None, 'deaths': None}
                                            for s, k in ((990.0, -100), (1010.0, -90))])
        first, second = (r['row_id'] for r in local_db.skill_rows('cod.exe'))
        local_db.link_skills('cod.exe', {match_id: first})
        local_db.mark_skill_sent([match_id])
        local_db.link_skills('cod.exe', {match_id: first})  # the same skill: nothing to send
        self.assertEqual(local_db.pending_skill_count(SERVER), 0)
        local_db.link_skills('cod.exe', {match_id: second})  # matched to another row: send the new skill
        self.assertEqual(local_db.pending_skills(SERVER), [{'lobby_id': match_id, 'skill': -90, 'mode': None, 'map': None}])

    def test_queue_unshared_takes_every_local_match_once(self):
        csv = local_db.add_match('cod.exe', 1000.0, 600, 'victory', precise=False)
        local = local_db.add_match('cod24-cod.exe', 3000.0, 600, 'defeat')
        left = local_db.add_match('cod.exe', 5000.0, 600, 'left')
        stopped = local_db.add_match('cod.exe', 7000.0, 600, 'stopped')
        short = local_db.add_match('cod.exe', 9000.0, 100, 'victory')
        elsewhere = local_db.add_match('cod.exe', 11000.0, 600, 'victory')
        local_db.queue_match(elsewhere, 'https://other.test')
        sent = local_db.add_match('cod.exe', 13000.0, 600, 'victory')
        local_db.queue_match(sent, SERVER)
        local_db.mark_shared(sent, 'sent', SERVER)
        self.assertEqual(local_db.queue_unshared(SERVER, ('victory', 'defeat', 'tie', 'over'), 120), 2)
        self.assertEqual([m['id'] for m in local_db.queued_matches(SERVER)], [csv, local])  # oldest first
        states = {m['id']: (m['share_state'], m['server']) for m in local_db.matches()}
        self.assertEqual(states[left][0], 'local')
        self.assertEqual(states[stopped][0], 'local')
        self.assertEqual(states[short][0], 'local')
        self.assertEqual(states[elsewhere], ('queued', 'https://other.test'))  # local testing: untouched
        self.assertEqual(states[sent], ('sent', SERVER))
        self.assertEqual(local_db.queue_unshared(SERVER, ('victory', 'defeat', 'tie', 'over'), 120), 0)

    def test_identity_per_server(self):
        self.assertEqual(local_db.load_identity(SERVER), {})
        local_db.save_identity(SERVER, {'client_id': 'id', 'secret': 's', 'display_name': 'Idle-Otter-1234',
                                        'enabled_at': 5.0})
        local_db.save_identity(SERVER, {**local_db.load_identity(SERVER), 'history_imported': True})  # ignored
        self.assertEqual(local_db.load_identity(SERVER), {'client_id': 'id', 'secret': 's',
                                                          'display_name': 'Idle-Otter-1234', 'enabled_at': 5.0})
        self.assertEqual(local_db.load_identity('https://other.test'), {})
        local_db.save_identity(SERVER, {})
        self.assertEqual(local_db.load_identity(SERVER), {})

    def test_claim_identity_keeps_the_first_one(self):
        first = {'client_id': 'a', 'secret': 's1', 'display_name': 'Clever-Lemur-6042'}
        second = {'client_id': 'b', 'secret': 's2', 'display_name': 'Sneaky-Bison-3177'}
        self.assertEqual(local_db.claim_identity(SERVER, first)['client_id'], 'a')
        self.assertEqual(local_db.claim_identity(SERVER, second)['display_name'], 'Clever-Lemur-6042')
        self.assertEqual(local_db.load_identity(SERVER)['client_id'], 'a')
        local_db.save_identity(SERVER, {'enabled_at': 5.0})  # an identity row without a client id yet
        self.assertEqual(local_db.claim_identity(SERVER, second)['client_id'], 'b')

    def test_identity_saved_with_the_old_history_flag_still_loads(self):
        with local_db.transaction() as conn:
            conn.execute("""INSERT INTO identity (server, client_id, secret, display_name, enabled_at, history_imported)
                            VALUES (?, 'id', 's', 'Idle-Otter-1234', 5.0, 1)""", (SERVER,))
        self.assertEqual(local_db.load_identity(SERVER), {'client_id': 'id', 'secret': 's',
                                                          'display_name': 'Idle-Otter-1234', 'enabled_at': 5.0})


class Sessions(TempDb):
    def test_a_session_is_saved_as_it_goes_and_closed_once(self):
        sid = local_db.start_session(1000.0)
        [row] = local_db.sessions()
        self.assertEqual((row['game'], row['started_at'], row['ended_at'], row['open']), (None, 1000.0, 1000.0, 1))
        local_db.update_session(sid, game='cod.exe', ended_at=1700.0, matches=1, match_time_s=599.6, kicks=0)
        local_db.update_session(sid, close=True, ended_at=4000.0, matches=4, match_time_s=2400.2, kicks=1)
        local_db.update_session(sid, ended_at=9999.0, matches=99)  # closed: no change any more
        [row] = local_db.sessions()
        self.assertEqual((row['game'], row['ended_at'], row['matches'], row['match_time_s'], row['kicks'], row['open']),
                         ('cod.exe', 4000.0, 4, 2400, 1, 0))
        with self.assertRaises(ValueError):
            local_db.update_session(sid, started_at=1.0)

    def test_sessions_left_open_are_closed_at_the_next_start(self):
        sid = local_db.start_session(1000.0)
        local_db.update_session(sid, game='cod.exe', ended_at=2000.0, matches=2)  # then the power went out
        self.assertEqual(local_db.queue_sessions(SERVER, 120), 0)  # an open one isn't sent
        self.assertEqual(local_db.close_open_sessions(), 1)
        self.assertEqual(local_db.close_open_sessions(), 0)
        [row] = local_db.sessions()
        self.assertEqual((row['ended_at'], row['matches'], row['open']), (2000.0, 2, 0))

    def test_only_finished_sessions_with_a_game_that_lasted_are_queued(self):
        ok = local_db.start_session(1000.0)
        local_db.update_session(ok, close=True, game='cod.exe', ended_at=2000.0)
        short = local_db.start_session(3000.0)
        local_db.update_session(short, close=True, game='cod.exe', ended_at=3060.0)
        no_game = local_db.start_session(4000.0)
        local_db.update_session(no_game, close=True, ended_at=9000.0)
        local_db.start_session(10000.0)  # still running
        self.assertEqual(local_db.queue_sessions(SERVER, 120), 1)
        self.assertEqual([s['id'] for s in local_db.queued_sessions(SERVER)], [ok])
        local_db.mark_session_shared(ok, 'sent')
        self.assertEqual(local_db.queued_sessions(SERVER), [])
        self.assertEqual(local_db.queue_sessions(SERVER, 120), 0)  # sent once


class CsvImport(TempDb):
    LEGACY = 'date,duration_s,result\n2026-11-08 20:00,600,victory\n2026-11-08 20:15,612,defeat\n'
    CURRENT = ('date,duration_s,result,game\n2026-11-10 09:00,600,victory,cod.exe\n'
               '2026-11-10 09:12,590,defeat,cod24-cod.exe\n2026-11-10 09:12,590,defeat,cod24-cod.exe\n\n')

    def rows(self):
        return [(m['game'], m['started_at'], m['duration_s'], m['result'], m['precise']) for m in local_db.matches()]

    def test_legacy_rows_are_mw4_in_local_time(self):
        self.write_csv(self.LEGACY)
        report = local_db.import_matches_csv()
        self.assertEqual((report['imported'], report['removed'], report['error']), (2, True, None))
        self.assertEqual(self.rows(), [('cod.exe', local('2026-11-08 20:00'), 600, 'victory', False),
                                       ('cod.exe', local('2026-11-08 20:15'), 612, 'defeat', False)])
        self.assertFalse(os.path.exists(self.csv))

    def test_repeated_rows_are_all_kept(self):
        self.write_csv(self.CURRENT)
        self.assertEqual(local_db.import_matches_csv()['imported'], 3)
        self.assertEqual([r[0] for r in self.rows()], ['cod.exe', 'cod24-cod.exe', 'cod24-cod.exe'])

    def test_no_csv_does_nothing(self):
        self.assertEqual(local_db.import_matches_csv(), {'imported': 0, 'already': 0, 'unreadable': 0,
                                                          'removed': False, 'error': None})

    def test_a_failed_import_changes_nothing_and_keeps_the_csv(self):
        self.write_csv(self.CURRENT)
        ids = iter(['a', 'b'])

        def next_id():
            try:
                return next(ids)
            except StopIteration:
                raise sqlite3.OperationalError('disk I/O error')
        with patch.object(local_db.uuid, 'uuid4', side_effect=next_id):
            report = local_db.import_matches_csv()
        self.assertIn('disk I/O error', report['error'])
        self.assertFalse(report['removed'])
        self.assertTrue(os.path.exists(self.csv))
        self.assertEqual(local_db.matches(), [])  # rolled back as a whole
        self.assertEqual(local_db.import_matches_csv()['imported'], 3)  # the next start tries again
        self.assertFalse(os.path.exists(self.csv))

    def test_csv_that_cant_be_removed_is_not_imported_twice(self):
        self.write_csv(self.CURRENT)
        with patch.object(local_db.os, 'remove', side_effect=PermissionError('in use by OneDrive')):
            report = local_db.import_matches_csv()
        self.assertEqual((report['imported'], report['removed']), (3, False))
        self.assertIn('OneDrive', report['error'])
        self.assertTrue(os.path.exists(self.csv))
        again = local_db.import_matches_csv()  # an interrupted import runs again safely
        self.assertEqual((again['imported'], again['already'], again['removed']), (0, 3, True))
        self.assertEqual(len(local_db.matches()), 3)

    def test_verified_before_the_csv_is_removed(self):
        self.write_csv(self.CURRENT)
        real_transaction = local_db.transaction
        calls = []

        def losing_transaction():
            calls.append(1)
            if len(calls) == 2:  # the verification pass: pretend the rows vanished
                raise RuntimeError('3 rows of matches.csv are missing after the import')
            return real_transaction()
        with patch.object(local_db, 'transaction', side_effect=losing_transaction):
            report = local_db.import_matches_csv()
        self.assertIn('missing', report['error'])
        self.assertTrue(os.path.exists(self.csv))

    def test_unreadable_rows_keep_a_backup(self):
        self.write_csv('date,duration_s,result,game\n2026-11-10 09:00,600,victory,cod.exe\nyesterday,600,victory,cod.exe\n')
        report = local_db.import_matches_csv()
        self.assertEqual((report['imported'], report['unreadable'], report['removed']), (1, 1, True))
        self.assertFalse(os.path.exists(self.csv))
        self.assertTrue(os.path.exists(self.csv + '.bak'))

    def test_new_matches_are_not_confused_with_imported_ones(self):
        local_db.add_match('cod.exe', local('2026-11-10 09:00'), 600, 'victory')  # recorded precisely
        self.write_csv(self.CURRENT)
        self.assertEqual(local_db.import_matches_csv()['imported'], 3)
        self.assertEqual(len(local_db.matches()), 4)


if __name__ == '__main__':
    unittest.main()
