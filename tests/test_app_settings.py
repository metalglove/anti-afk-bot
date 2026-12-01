"""Tests for the app's settings and release self-test logic (no windows are created).
Run with: python -m unittest discover tests"""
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
import stats_client  # noqa: E402


@unittest.skipIf(app is None, "needs the app's dependencies")
class Sharing(unittest.TestCase):
    def settings_from(self, content):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'settings.json')
            if content is not None:
                with open(path, 'w') as f:
                    json.dump(content, f)
            with patch.object(app, 'SETTINGS_FILE', path):
                return app.load_settings()

    def test_sharing_is_on_by_default(self):
        self.assertTrue(app.DEFAULTS['share_stats'])
        self.assertTrue(self.settings_from(None)['share_stats'])
        # Settings saved by an older version have no sharing key: they get the new default too.
        self.assertTrue(self.settings_from({'game': '', 'delay': 5, 'read_interval': 3.0})['share_stats'])
        self.assertFalse(self.settings_from({'share_stats': False})['share_stats'])

    def test_notice_shows_once_while_sharing_is_on(self):
        self.assertTrue(app.share_notice_due(self.settings_from(None), sharing_on=True))
        self.assertFalse(app.share_notice_due(self.settings_from({'share_notice_shown': True}), sharing_on=True))
        self.assertFalse(app.share_notice_due(self.settings_from(None), sharing_on=False))

    def test_notice_says_what_is_shared_and_how_to_turn_it_off(self):
        for words in ('random name', 'scoreboard', 'Settings', 'turn this off'):
            self.assertIn(words, app.SHARE_NOTICE)

    def test_delete_my_data_is_gone(self):
        self.assertFalse(hasattr(stats_client, 'forget'))
        self.assertFalse(hasattr(app.App, 'forget_stats'))
        self.assertFalse(hasattr(local_db, 'reset_sharing'))


@unittest.skipIf(app is None, "needs the app's dependencies")
class SelfTest(unittest.TestCase):
    def test_local_data_check_uses_a_temporary_database(self):
        with tempfile.TemporaryDirectory() as folder:
            real = os.path.join(folder, 'real', 'afk.db')
            with patch.object(local_db, 'DB_FILE', real):
                app.check_local_data()
                self.assertEqual(local_db.DB_FILE, real)  # put back afterwards
            self.assertFalse(os.path.exists(real))       # the user's database was never opened

    def test_local_data_check_needs_a_server(self):
        with patch.object(stats_client, 'SERVER_URL', ''):
            with self.assertRaises(SystemExit):
                app.check_local_data()


@unittest.skipIf(app is None or sys.platform != 'win32', "needs Windows")
class SingleInstance(unittest.TestCase):
    NAME = f'Local\\AntiAFK-test-{os.getpid()}'  # not the real app's mutex

    def test_a_second_copy_is_refused_until_the_first_closes(self):
        first = app.single_instance(self.NAME)
        self.assertTrue(first)
        try:
            self.assertIsNone(app.single_instance(self.NAME))
        finally:
            app.release_single_instance(first)
        again = app.single_instance(self.NAME)
        self.assertTrue(again)
        app.release_single_instance(again)


@unittest.skipIf(app is None, "needs the app's dependencies")
class HistoryPages(unittest.TestCase):
    ROWS = [{'n': i} for i in range(1, 121)]  # oldest first, as load_history() returns them

    def test_first_page_is_the_newest_fifty(self):
        shown, page, pages, first, last = app.history_page(self.ROWS, 0)
        self.assertEqual((page, pages, first, last), (0, 3, 1, 50))
        self.assertEqual([r['n'] for r in shown[:2]], [120, 119])
        self.assertEqual(shown[-1]['n'], 71)

    def test_last_page_is_partial(self):
        shown, page, pages, first, last = app.history_page(self.ROWS, 2)
        self.assertEqual((page, first, last, len(shown)), (2, 101, 120, 20))
        self.assertEqual(shown[-1]['n'], 1)

    def test_page_is_clamped(self):
        self.assertEqual(app.history_page(self.ROWS, 9)[1], 2)
        self.assertEqual(app.history_page(self.ROWS, -3)[1], 0)
        self.assertEqual(app.history_page(self.ROWS[:50], 1)[1:], (0, 1, 1, 50))

    def test_no_matches(self):
        self.assertEqual(app.history_page([], 0), ([], 0, 1, 0, 0))


@unittest.skipIf(app is None, "needs the app's dependencies")
class SkillPage(unittest.TestCase):
    def test_gridlines_stay_inside_the_data(self):
        # The chart's range is the data's (plus a little padding); round lines sit inside it.
        for low, high in ((-136, 412), (0, 1), (5, 5), (1200, 1290), (-40, -3), (-647, -153), (0.2, 0.9)):
            ticks = app.nice_ticks(low, high)
            span = (low - 1, high + 1) if high <= low else (low, high)
            self.assertTrue(all(span[0] <= t <= span[1] for t in ticks), (low, high, ticks))
            self.assertTrue(2 <= len(ticks) <= 7, (low, high, ticks))
            steps = {round(b - a, 9) for a, b in zip(ticks, ticks[1:])}
            self.assertEqual(len(steps), 1, ticks)  # evenly spaced

    def test_gridlines_for_a_real_mw4_history(self):
        # Ratings from -620 to -180 (padded): lines every 100, not 0 to -800 every 200.
        self.assertEqual(app.nice_ticks(-647, -153), [-600, -500, -400, -300, -200])

    def test_trend_in_words(self):
        self.assertEqual(app.skill_trend_text(None), "–")
        self.assertEqual(app.skill_trend_text(0.3), "Steady")
        self.assertEqual(app.skill_trend_text(4.6), "Rising 5 a match")
        self.assertEqual(app.skill_trend_text(-2), "Falling 2 a match")

    def test_import_message(self):
        report = {'games': {'cod.exe': {'matches': 858, 'new': 12, 'matched_lobbies': 189},
                            'cod24-cod.exe': {'matches': 124, 'new': 0, 'matched_lobbies': 0}},
                  'sent': 1, 'send_error': "Couldn't reach the leaderboard. Import the export again later."}
        self.assertEqual(app.skill_import_message(report).splitlines(), [
            "MW4: 858 matches in the export (12 new); 189 are matches the bot stood AFK in.",
            "Black Ops 6: 124 matches in the export (nothing new); 0 are matches the bot stood AFK in.",
            "Sent the skill rating of 1 match to the leaderboard.",
            "Couldn't reach the leaderboard. Import the export again later."])
        self.assertEqual(app.skill_import_message({'games': {}, 'sent': 0, 'send_error': None}),
                         "The export has no multiplayer matches.")

    def test_reimport_reminder(self):
        day, now = 86400, 1800000000.0
        advice = ("Request your data from Activision again and import the new zip to keep your rating "
                  "up to date.")
        self.assertEqual(app.skill_export_reminder(None, now), (None, False))  # the page asks for one already
        self.assertEqual(app.skill_export_reminder(None, now, has_history=True), (advice, True))
        self.assertEqual(app.skill_export_reminder(now - 3600, now), ("Last imported less than a day ago.", False))
        self.assertEqual(app.skill_export_reminder(now + 3600, now), ("Last imported less than a day ago.", False))
        self.assertEqual(app.skill_export_reminder(now - day, now), ("Last imported 1 day ago.", False))
        self.assertEqual(app.skill_export_reminder(now - 7 * day + 1, now), ("Last imported 6 days ago.", False))
        self.assertEqual(app.skill_export_reminder(now - 7 * day, now),
                         (f"You last imported an export 7 days ago. {advice}", True))
        self.assertEqual(app.skill_export_reminder(now - 30.5 * day, now, has_history=True),
                         (f"You last imported an export 30 days ago. {advice}", True))

    def test_every_recommendation_has_advice(self):
        self.assertEqual(set(app.SKILL_ADVICE), {'play', 'afk', 'keep'})


class FakeRoot:
    def after(self, ms, callback, *args):
        callback(*args)  # right away, as if the window's loop ran it


class InlineThread:
    def __init__(self, target, daemon=None):
        self.start = target


@unittest.skipIf(app is None, "needs the app's dependencies")
class UpdateChip(unittest.TestCase):
    """The app's update methods, with stand-ins for the window, threads and the swap script."""
    UPDATE = {'version': '1.3.2', 'url': 'https://example.com/AntiAFK-v1.3.2-windows.zip', 'size': 1}

    def setUp(self):
        self.app = app.App.__new__(app.App)  # no window
        self.app.root = FakeRoot()
        self.app.updates = app.updater.UpdateFlow(auto_download=True)
        self.app.update_chip = MagicMock()
        self.app.update_chip.winfo_manager.return_value = ''
        self.app.version_label = MagicMock()
        self.app.on_close = MagicMock()
        self.running = False
        self.download = MagicMock(return_value='work')
        self.apply = MagicMock()
        self.stop = MagicMock()
        self.dialogs = MagicMock()
        for p in (patch.object(app.threading, 'Thread', InlineThread),
                  patch.object(app.bot, 'is_started', lambda: self.running),
                  patch.object(app.bot, 'stop', self.stop),
                  patch.object(app.updater, 'download', self.download),
                  patch.object(app.updater, 'apply', self.apply),
                  patch.object(app, 'messagebox', self.dialogs)):
            p.start()
            self.addCleanup(p.stop)

    def chip(self):
        return self.app.update_chip.configure.call_args.kwargs['text'].strip()

    def test_startup_check_downloads_and_waits_for_a_click(self):
        self.app.update_checked(dict(self.UPDATE), None, manual=False)
        self.download.assert_called_once()
        self.assertEqual(self.chip(), "⬆ Restart to update to 1.3.2")
        self.apply.assert_not_called()
        self.app.on_close.assert_not_called()
        self.assertEqual(self.dialogs.mock_calls, [])  # no questions
        self.app.offer_update()  # the click
        self.assertFalse(self.dialogs.askyesno.called)  # the bot isn't running: no question
        self.apply.assert_called_once_with('work')
        self.app.on_close.assert_called_once()

    def test_running_bot_is_asked_about_and_stopped_first(self):
        self.running = True
        self.app.update_checked(dict(self.UPDATE), None, manual=False)
        self.apply.assert_not_called()
        self.dialogs.askyesno.return_value = False
        self.app.offer_update()
        self.stop.assert_not_called()
        self.apply.assert_not_called()
        self.dialogs.askyesno.return_value = True
        self.app.offer_update()
        self.stop.assert_called_once()
        self.apply.assert_called_once_with('work')

    def test_the_bot_keeps_running_while_the_update_downloads(self):
        # The automatic download failed; the bot runs; the user clicks "Update to" and says yes.
        self.running = True
        self.download.side_effect = OSError("offline")
        self.app.update_checked(dict(self.UPDATE), None, manual=False)
        self.dialogs.askyesno.return_value = True
        self.app.offer_update()  # the download fails again
        self.stop.assert_not_called()  # so the bot wasn't stopped for nothing
        self.apply.assert_not_called()
        self.download.side_effect = None
        self.app.offer_update()  # this time it downloads: stop the bot (they agreed), then install
        self.stop.assert_called_once()
        self.apply.assert_called_once_with('work')

    def test_a_bot_started_after_the_click_isnt_stopped(self):
        # The click came while the bot was stopped (no question); the user started it meanwhile.
        self.download.side_effect = OSError("offline")
        self.app.update_checked(dict(self.UPDATE), None, manual=False)

        def download_while_the_bot_starts(update, progress=None):
            self.running = True
            return 'work'
        self.download.side_effect = download_while_the_bot_starts
        self.app.offer_update()
        self.assertFalse(self.dialogs.askyesno.called)  # no question: the bot wasn't running then
        self.stop.assert_not_called()  # they never agreed to stop it
        self.apply.assert_not_called()
        self.assertEqual(self.chip(), "⬆ Restart to update to 1.3.2")

    def test_failed_download_shows_the_update_chip_without_a_dialog(self):
        self.download.side_effect = OSError("offline")
        self.app.update_checked(dict(self.UPDATE), None, manual=False)
        self.assertEqual(self.chip(), "⬆ Update to 1.3.2")
        self.assertFalse(self.dialogs.showerror.called)
        self.app.offer_update()  # the click retries, and now says what went wrong
        self.assertEqual(self.download.call_count, 2)
        self.dialogs.showerror.assert_called_once()
        self.apply.assert_not_called()

    def test_unexpected_download_error_ends_retryable(self):
        self.download.side_effect = KeyError('url')  # not one of the expected OSError/ValueError
        with patch('builtins.print') as log:
            self.app.update_checked(dict(self.UPDATE), None, manual=False)
        self.assertEqual(self.app.updates.state, app.updater.AVAILABLE)  # not stuck on "Downloading…"
        self.assertEqual(self.chip(), "⬆ Update to 1.3.2")
        self.assertIn("Couldn't download the update: Unexpected error (KeyError: 'url')",
                      [c.args[0] for c in log.call_args_list])
        self.assertFalse(self.dialogs.showerror.called)  # the app started it: quiet
        self.app.offer_update()  # a click retries, and says what went wrong
        self.assertEqual(self.download.call_count, 2)
        self.dialogs.showerror.assert_called_once()
        self.assertIn("KeyError", self.dialogs.showerror.call_args.args[1])
        self.assertEqual(self.app.updates.state, app.updater.AVAILABLE)
        self.download.side_effect = None
        self.app.offer_update()  # and the next click works
        self.apply.assert_called_once_with('work')

    def test_unexpected_install_error_ends_retryable(self):
        self.apply.side_effect = RuntimeError("boom")
        self.app.update_checked(dict(self.UPDATE), None, manual=False)
        with patch.object(app.updater, 'downloaded', return_value='work'):
            self.app.offer_update()
        self.assertEqual(self.app.updates.state, app.updater.READY)
        self.assertEqual(self.chip(), "⬆ Restart to update to 1.3.2")
        self.dialogs.showerror.assert_called_once()  # a click: loud
        self.app.on_close.assert_not_called()  # the app stays open
        with patch.object(app.updater, 'downloaded', return_value=None):  # the download is gone meanwhile
            self.app.offer_update()
        self.assertEqual(self.app.updates.state, app.updater.AVAILABLE)
        self.apply.side_effect = None
        self.app.offer_update()  # downloads again, then installs
        self.assertEqual(self.download.call_count, 2)
        self.apply.assert_called_with('work')
        self.app.on_close.assert_called_once()

    def test_unexpected_check_error_is_logged(self):
        with (patch.object(app.updater, 'check', side_effect=TypeError("bad reply")),
              patch('builtins.print') as log):
            self.app.check_for_update(manual=True)
        self.app.version_label.configure.assert_called_with(text="Couldn't check")
        self.dialogs.showwarning.assert_called_once()
        self.assertIn("Couldn't check for updates: Unexpected error (TypeError: bad reply)",
                      [c.args[0] for c in log.call_args_list])

    def test_source_runs_never_download(self):
        self.app.updates = app.updater.UpdateFlow(auto_download=False)
        self.app.update_checked(dict(self.UPDATE), None, manual=False)
        self.download.assert_not_called()
        self.assertEqual(self.chip(), "⬆ Update to 1.3.2")


if __name__ == '__main__':
    unittest.main()
