"""Tests for where the app keeps its settings and the sharing choice, and when the leaderboard
client starts (no windows are created). Run with: python -m unittest discover tests"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    import app  # noqa: E402
except ImportError:  # not on Windows: the window toolkit and input libraries aren't installed
    app = None

import local_db  # noqa: E402


class TempFolder(unittest.TestCase):
    """A temporary app folder (settings.json) and data folder (afk.db): never the user's."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.db = os.path.join(self.folder, 'data', 'afk.db')
        self.settings = os.path.join(self.folder, 'settings.json')
        patches = [patch.object(local_db, 'DB_FILE', self.db)]
        if app is not None:
            patches.append(patch.object(app, 'SETTINGS_FILE', self.settings))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def write_raw(self, text):
        with open(self.settings, 'w') as f:
            f.write(text)

    def files(self):
        return sorted(os.listdir(self.folder))


class Meta(TempFolder):
    def test_values_round_trip(self):
        self.assertIsNone(local_db.get_meta('share_stats'))
        self.assertEqual(local_db.get_meta('share_stats', 'none'), 'none')
        local_db.set_meta('share_stats', 0)
        self.assertEqual(local_db.get_meta('share_stats', 1), 0)  # a stored 0 isn't "missing"
        local_db.set_meta('share_stats', 1)
        self.assertEqual(local_db.get_meta('share_stats'), 1)
        local_db.set_meta('note', 'text')
        self.assertEqual(local_db.get_meta('note'), 'text')

    def test_skill_import_time_is_unaffected(self):
        local_db.set_skill_imported(1800000000.0)
        local_db.set_meta('share_stats', 0)
        self.assertEqual(local_db.skill_imported_at(), 1800000000.0)


@unittest.skipIf(app is None, "needs the app's dependencies")
class AtomicSave(TempFolder):
    OLD = {'game': 'cod.exe', 'game_mode': 'manual', 'delay': 7, 'read_interval': 2.0}

    def setUp(self):
        super().setUp()
        app.write_settings(self.OLD)

    def test_save_replaces_the_file(self):
        new = dict(self.OLD, delay=9)
        app.write_settings(new)
        with open(self.settings) as f:
            self.assertEqual(json.load(f), new)
        self.assertEqual(self.files(), ['settings.json'])  # no temporary file left behind

    def test_failed_save_keeps_the_old_file_whole(self):
        # json.dump fails halfway through writing.
        with self.assertRaises(TypeError):
            app.write_settings({'game': 'x', 'delay': object()})
        self.assertEqual(app.read_settings_file(), self.OLD)
        self.assertEqual(self.files(), ['settings.json'])

    def test_failed_replace_keeps_the_old_file(self):
        with patch.object(app.os, 'replace', side_effect=PermissionError("in use")):
            with self.assertRaises(OSError):
                app.write_settings(dict(self.OLD, delay=1))
        self.assertEqual(app.read_settings_file(), self.OLD)
        self.assertEqual(self.files(), ['settings.json'])

    def test_broken_or_missing_file_reads_as_empty(self):
        self.write_raw('{"game": "cod.exe", "del')  # cut off, as an in-place save could leave it
        self.assertEqual(app.read_settings_file(), {})
        self.write_raw('[1, 2]')
        self.assertEqual(app.read_settings_file(), {})
        os.remove(self.settings)
        self.assertEqual(app.read_settings_file(), {})
        self.assertEqual(app.load_settings(), app.DEFAULTS)


@unittest.skipIf(app is None, "needs the app's dependencies")
class OptOut(TempFolder):
    """Older versions could turn sharing off."""

    def states(self):
        with local_db.transaction(write=False) as conn:
            return [r[0] for r in conn.execute('SELECT share_state FROM matches ORDER BY started_at')]

    def play(self, started_at):
        return local_db.add_match('cod.exe', float(started_at), 600, 'victory')

    def test_earlier_matches_stay_private_and_new_ones_do_not(self):
        for where in ('database', 'settings.json'):
            with self.subTest(where):
                if where == 'database':
                    local_db.set_meta('share_stats', 0)
                self.play(1)
                local_db.queue_match(self.play(2), 'https://x')
                self.assertTrue(app.end_opt_out({} if where == 'database' else {'share_stats': False}))
                self.assertEqual(set(self.states()), {'skipped'})
                self.play(3)
                self.assertTrue(app.end_opt_out({'share_stats': False}))  # only once
                self.assertEqual(self.states()[-1], 'local')
                with local_db.transaction() as conn:
                    conn.execute('DELETE FROM matches')
                    conn.execute('DELETE FROM meta')

    def test_who_shared_already_keeps_the_queue(self):
        local_db.queue_match(self.play(1), 'https://x')
        self.assertTrue(app.end_opt_out({}))
        self.assertEqual(self.states(), ['queued'])

    def test_a_broken_database_does_not_start_sharing(self):
        with patch.object(local_db, 'get_meta', side_effect=local_db.sqlite3.OperationalError("disk I/O error")), \
                patch('sys.stdout'):
            self.assertFalse(app.end_opt_out({}))


@unittest.skipIf(app is None, "needs the app's dependencies")
class Notice(unittest.TestCase):
    def test_notice_mentions_the_heartbeat(self):
        text = app.SHARE_NOTICE
        for words in ('heartbeat', 'every 30 seconds', 'what the bot is doing', 'the game',
                      'when the current match and session started', 'matches this session', 'app version',
                      'ID of this PC'):
            self.assertIn(words, text)

    def test_notice_says_scoreboard_names_including_yours_reach_the_server(self):
        text = app.SHARE_NOTICE
        self.assertIn("The names on the scoreboard, yours included, are sent to the leaderboard server", text)
        self.assertIn("only its maintainer can see them", text)
        self.assertIn("On the public leaderboard you show up under a random name", text)
        for claim in ('not your in-game name', 'never your gamertag'):
            self.assertNotIn(claim, text)

    def test_notice_says_it_is_always_on(self):
        self.assertIn("always on", app.SHARE_NOTICE)
        self.assertNotIn("turn", app.SHARE_NOTICE.replace("turned back", ""))


class FakeLoop:
    """Stands in for root.after: keeps callbacks until run() is called."""

    def __init__(self):
        self.pending = []

    def after(self, ms, callback):
        self.pending.append(callback)

    def run(self):
        pending, self.pending = self.pending, []
        for callback in pending:
            callback()


@unittest.skipIf(app is None, "needs the app's dependencies")
class StartupOrder(unittest.TestCase):
    def setUp(self):
        self.loop = FakeLoop()
        self.events = []
        self.due = True

    def start_sharing(self, show=None):
        app.start_sharing(lambda: self.due, show or (lambda: self.events.append('notice closed')),
                          lambda: self.events.append('stats_client started'), self.loop.after)

    def test_no_notice_due_starts_right_away(self):
        self.due = False
        self.start_sharing()
        self.assertEqual(self.events, ['stats_client started'])
        self.assertEqual(self.loop.pending, [])

    def test_due_notice_comes_first(self):
        self.start_sharing()
        self.assertEqual(self.events, [])  # nothing starts while the window is still opening
        self.loop.run()
        self.assertEqual(self.events, ['notice closed', 'stats_client started'])

    def test_a_notice_that_fails_to_show_starts_nothing(self):
        def broken():
            raise app.tk.TclError("application has been destroyed")
        self.start_sharing(broken)
        with self.assertRaises(app.tk.TclError):
            self.loop.run()
        self.assertEqual(self.events, [])


@unittest.skipIf(app is None, "needs the app's dependencies")
class AppNotice(TempFolder):
    """The App's notice and start methods, with no window."""

    def setUp(self):
        super().setUp()
        self.app = app.App.__new__(app.App)
        self.app.sharing_started = False
        self.events = []
        self.dialogs = MagicMock()
        self.dialogs.showinfo.side_effect = lambda *a: self.events.append(
            ('dialog', local_db.get_meta(app.NOTICE_SHOWN)))
        for p in (patch.object(app, 'messagebox', self.dialogs),
                  patch.object(app.stats_client, 'start', lambda: self.events.append('start'))):
            p.start()
            self.addCleanup(p.stop)

    def test_notice_counts_as_shown_only_once_closed(self):
        self.assertTrue(app.share_notice_due())
        self.app.show_share_notice()
        self.assertEqual(self.events, [('dialog', None)])  # not marked while it's open
        self.assertFalse(app.share_notice_due())

    def test_everyone_sees_it_once_also_who_saw_the_old_one(self):
        local_db.set_meta('share_notice_shown', 1)  # by a version where sharing could be turned off
        loop = FakeLoop()
        app.start_sharing(app.share_notice_due, self.app.show_share_notice, self.app.start_sharing_client, loop.after)
        self.assertEqual(self.events, [])  # nothing is sent before it's closed
        loop.run()
        self.assertEqual(self.events, [('dialog', None), 'start'])
        self.app.start_sharing_client()  # only ever once
        self.assertEqual(self.events.count('start'), 1)

    def test_there_is_no_way_to_turn_it_off(self):
        self.assertFalse(hasattr(app.App, 'share_toggled'))
        self.assertNotIn('share_stats', app.DEFAULTS)


if __name__ == '__main__':
    unittest.main()
