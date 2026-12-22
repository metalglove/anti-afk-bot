"""Tests for where the app keeps its settings and the sharing choice, and when the leaderboard
client starts (no windows are created). Run with: python -m unittest discover tests"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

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
class Notice(unittest.TestCase):
    def test_notice_mentions_the_heartbeat(self):
        text = app.WHAT_IS_SHARED
        for words in ('heartbeat', 'every 30 seconds', 'what the bot is doing', 'the game',
                      'when the current match and session started', 'matches this session', 'app version',
                      'ID of this PC'):
            self.assertIn(words, text)

    def test_notice_says_scoreboard_names_including_yours_reach_the_server(self):
        text = app.WHAT_IS_SHARED
        self.assertIn("The names on the scoreboard, yours included, are sent to the leaderboard server", text)
        self.assertIn("only its maintainer can see them", text)
        self.assertIn("On the public leaderboard you show up under a random name", text)
        for claim in ('not your in-game name', 'never your gamertag'):
            self.assertNotIn(claim, text)

    def test_notice_says_it_is_always_on(self):
        self.assertIn("always on", app.WHAT_IS_SHARED)
        self.assertNotIn("turn", app.WHAT_IS_SHARED.replace("turned back", ""))


@unittest.skipIf(app is None, "needs the app's dependencies")
class AlwaysOn(TempFolder):
    def test_there_is_no_way_to_turn_it_off_and_no_popup(self):
        for name in ('share_toggled', 'show_share_notice'):
            self.assertFalse(hasattr(app.App, name))
        self.assertNotIn('share_stats', app.DEFAULTS)

    def test_closing_tells_the_server_the_bot_stopped(self):
        window = app.App.__new__(app.App)
        with (patch.object(window, 'save_settings', create=True), patch.object(app.bot, 'stop'),
              patch.object(window, 'hotkeys', create=True), patch.object(window, 'root', create=True),
              patch.object(app.stats_client, 'shutdown') as shutdown):
            window.on_close()
        shutdown.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
