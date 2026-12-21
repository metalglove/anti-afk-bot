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
class SharingChoice(TempFolder):
    def sharing(self):
        return app.load_sharing(app.read_settings_file())

    def test_sharing_off_survives_a_broken_settings_file(self):
        self.assertTrue(app.save_sharing('share_stats', False))  # the user turns it off
        app.write_settings({'game': '', 'share_stats': False})
        self.write_raw('{"game": "", "share_st')
        self.assertFalse(self.sharing()['share_stats'])

    def test_sharing_off_survives_a_new_app_folder(self):
        app.save_sharing('share_stats', False)
        app.save_sharing('share_notice_shown', True)
        self.assertFalse(os.path.exists(self.settings))  # unzipped fresh: no settings.json
        self.assertEqual(self.sharing(), {'share_stats': False, 'share_notice_shown': True})
        self.assertFalse(app.share_notice_due(self.sharing(), sharing_on=False))

    def test_the_database_wins_over_settings_json(self):
        app.save_sharing('share_stats', False)
        app.write_settings({'share_stats': True, 'share_notice_shown': True})
        self.assertFalse(self.sharing()['share_stats'])

    def test_a_choice_in_settings_json_is_moved_into_the_database_once(self):
        app.write_settings({'game': '', 'share_stats': False, 'share_notice_shown': True})
        put = MagicMock(side_effect=local_db.set_meta)
        self.assertEqual(app.load_sharing(app.read_settings_file(), put=put),
                         {'share_stats': False, 'share_notice_shown': True})
        self.assertEqual(sorted(put.call_args_list), sorted([(('share_notice_shown', 1),),
                                                             (('share_stats', 0),)]))
        self.assertEqual(local_db.get_meta('share_stats'), 0)
        self.assertEqual(local_db.get_meta('share_notice_shown'), 1)
        put.reset_mock()
        self.assertEqual(app.load_sharing(app.read_settings_file(), put=put)['share_stats'], False)
        put.assert_not_called()  # already there
        os.remove(self.settings)
        self.assertFalse(self.sharing()['share_stats'])

    def test_no_choice_anywhere_uses_the_defaults_and_stores_nothing(self):
        self.assertEqual(self.sharing(), {'share_stats': True, 'share_notice_shown': False})
        self.assertIsNone(local_db.get_meta('share_stats'))
        self.assertIsNone(local_db.get_meta('share_notice_shown'))

    def test_an_unreadable_database_falls_back_to_settings_json(self):
        broken = MagicMock(side_effect=local_db.sqlite3.OperationalError("disk I/O error"))
        with patch('sys.stdout'):
            self.assertEqual(app.load_sharing({'share_stats': False}, get=broken, put=broken),
                             {'share_stats': False, 'share_notice_shown': False})
            self.assertFalse(app.save_sharing('share_stats', True, put=broken))


@unittest.skipIf(app is None, "needs the app's dependencies")
class Notice(unittest.TestCase):
    def test_notice_mentions_the_heartbeat(self):
        text = app.SHARE_NOTICE
        for words in ('heartbeat', 'every 30 seconds', 'what the bot is doing', 'the game',
                      'when the current match and session started', 'matches this session', 'app version'):
            self.assertIn(words, text)

    def test_notice_says_scoreboard_names_including_yours_reach_the_server(self):
        text = app.SHARE_NOTICE
        self.assertIn("The names on the scoreboard, yours included, are sent to the leaderboard server", text)
        self.assertIn("only its maintainer can see them", text)
        self.assertIn("On the public leaderboard you show up under a random name", text)
        for claim in ('not your in-game name', 'never your gamertag'):
            self.assertNotIn(claim, text)

    def test_notice_keeps_how_to_turn_it_off(self):
        self.assertIn("turn this off any time in Settings → Share with the leaderboard", app.SHARE_NOTICE)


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

    def test_sharing_turned_off_before_the_notice_skips_it(self):
        self.start_sharing()
        self.due = False
        self.loop.run()
        self.assertEqual(self.events, ['stats_client started'])


@unittest.skipIf(app is None, "needs the app's dependencies")
class AppNotice(TempFolder):
    """The App's notice and start methods, with no window."""

    def setUp(self):
        super().setUp()
        self.app = app.App.__new__(app.App)
        self.app.share_notice_shown = False
        self.app.sharing_started = False
        self.app.save_settings = MagicMock()
        self.events = []
        self.dialogs = MagicMock()
        self.dialogs.showinfo.side_effect = lambda *a: self.events.append(
            ('dialog', self.app.share_notice_shown, local_db.get_meta('share_notice_shown')))
        for p in (patch.object(app, 'messagebox', self.dialogs),
                  patch.object(app.stats_client, 'start', lambda: self.events.append('start'))):
            p.start()
            self.addCleanup(p.stop)

    def test_notice_counts_as_shown_only_once_closed(self):
        self.app.show_share_notice()
        self.assertEqual(self.events, [('dialog', False, None)])  # not marked while it's open
        self.assertTrue(self.app.share_notice_shown)
        self.assertEqual(local_db.get_meta('share_notice_shown'), 1)
        self.app.save_settings.assert_called_once()

    def test_full_startup_with_the_notice_due(self):
        loop = FakeLoop()
        app.start_sharing(lambda: app.share_notice_due({'share_notice_shown': self.app.share_notice_shown}, True),
                          self.app.show_share_notice, self.app.start_sharing_client, loop.after)
        self.assertEqual(self.events, [])
        loop.run()
        self.assertEqual(self.events, [('dialog', False, None), 'start'])
        self.app.start_sharing_client()  # only ever once
        self.assertEqual(self.events.count('start'), 1)

    def test_who_saw_the_old_notice_sees_it_once_more(self):
        local_db.set_meta('share_notice_shown', 1)  # by a version that didn't send the PC's ID
        self.app.share_notice_shown = True
        self.assertFalse(app.pc_notice_due(sharing_on=False))
        loop = FakeLoop()
        due = lambda: app.pc_notice_due(sharing_on=True)  # noqa: E731
        app.start_sharing(due, self.app.show_share_notice, self.app.start_sharing_client, loop.after)
        self.assertEqual(self.events, [])  # nothing is sent before it's closed
        loop.run()
        self.assertEqual(self.events, [('dialog', True, 1), 'start'])
        self.assertFalse(due())
        self.assertIn('ID of this PC', self.dialogs.showinfo.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
