"""The game window's size: when a session may start, what the user is told, and what is sent."""
import unittest
from unittest import mock

import anti_afk as bot
import stats_client


class GameWindowTests(unittest.TestCase):
    def setUp(self):
        self.window = bot.GameWindow()

    def feed(self, size, seconds, start=0.0):
        verdict = None
        for i in range(int(seconds * 4) + 1):
            verdict = self.window.update(1, size, start + i / 4)
        return verdict

    def test_a_big_enough_window_starts_at_once_without_a_message(self):
        self.assertEqual(self.window.update(1, (1920, 1080), 0.0), 'ok')
        self.feed((1920, 1080), 5)
        self.assertEqual(self.window.notice(), '')

    def test_between_720_and_900_runs_with_advice(self):
        for size in ((1280, 720), (1600, 899)):
            self.window.reset()
            self.assertEqual(self.feed(size, 5), 'ok')
            self.assertIn('1600 x 900', self.window.notice())
        self.window.reset()
        self.feed((1600, 900), 5)
        self.assertEqual(self.window.notice(), '')

    def test_a_too_small_window_is_refused_after_a_while(self):
        self.assertEqual(self.feed((1024, 719), 5), 'wait')
        self.assertIn('too small', self.window.notice())
        self.assertEqual(self.feed((1024, 719), bot.WINDOW_REFUSE), 'refuse')

    def test_a_small_loading_window_does_not_refuse(self):
        self.assertEqual(self.feed((600, 300), 6), 'wait')
        self.assertEqual(self.window.update(2, (1920, 1080), 7.0), 'ok')

    def test_made_smaller_while_running_keeps_going(self):
        self.feed((1920, 1080), 5)
        self.assertEqual(self.feed((800, 600), 60, start=10), 'ok')
        self.assertIn('1600 x 900', self.window.notice())
        self.feed((1920, 1080), 5, start=100)
        self.assertEqual(self.window.notice(), '')

    def test_minimized_changes_nothing(self):
        self.feed((1280, 720), 5)
        self.assertEqual(self.window.update(1, None, 10.0), 'ok')
        self.assertEqual(self.window.size, (1280, 720))

    def test_after_a_stop_the_message_goes_away_once_it_is_bigger_or_closed(self):
        self.feed((800, 600), 12)
        user32 = mock.Mock()
        with mock.patch.object(bot, '_user32', return_value=user32), mock.patch.object(bot, 'client_size') as size, \
                mock.patch.object(bot, 'game_window', self.window), mock.patch.object(bot, 'is_started', return_value=False):
            size.return_value = (800, 600)
            self.assertIn('too small', bot.window_notice())
            size.return_value = (1920, 1080)
            self.assertEqual(bot.window_notice(), '')
            size.return_value = (800, 600)
            self.assertIn('too small', bot.window_notice())
            user32.IsWindow.return_value = 0
            self.assertEqual(bot.window_notice(), '')


class WatchFocusTests(unittest.TestCase):
    """watch_focus with a fake Windows, a quarter second a step."""

    def run_watch(self, size, steps, dry_run=False):
        clock = [0.0]
        user32 = mock.Mock()
        user32.GetForegroundWindow.return_value = 7

        def step(_seconds):
            clock[0] += 0.25
            if clock[0] >= steps / 4:
                bot.stop_event.set()
        self.focused_ever = False
        real_set = bot.focused.set

        def focused():
            self.focused_ever = True
            real_set()
        bot.stop_event.clear()
        bot.focused.clear()
        bot.game_window.reset()
        with mock.patch.object(bot, '_user32', return_value=user32), \
                mock.patch.object(bot, 'foreground_window', return_value=('cod.exe', 'Call of Duty')), \
                mock.patch.object(bot, 'client_size', return_value=size), \
                mock.patch.object(bot, 'DRY_RUN', dry_run), \
                mock.patch.object(bot.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(bot.focused, 'set', focused), \
                mock.patch.object(bot.stop_event, 'wait', step):
            bot.watch_focus('')
        return clock[0]

    def tearDown(self):
        bot.stop_event.clear()
        bot.focused.clear()
        bot.game_window.reset()
        bot.game_hwnd = bot.active_game = bot.active_rules_file = None

    def test_too_small_stops_itself_and_never_sends_input(self):
        ended = self.run_watch((800, 600), 400)
        self.assertLess(ended, 15)
        self.assertFalse(self.focused_ever)

    def test_big_enough_runs(self):
        self.assertEqual(self.run_watch((1280, 720), 100), 25)
        self.assertTrue(self.focused_ever)

    def test_an_unknown_size_never_blocks(self):
        self.assertEqual(self.run_watch(None, 100), 25)
        self.assertTrue(self.focused_ever)

    def test_a_test_run_works_at_any_size(self):
        self.assertEqual(self.run_watch((800, 600), 100, dry_run=True), 25)
        self.assertTrue(self.focused_ever)


class SentTests(unittest.TestCase):
    MATCH = {'id': 'x', 'game': 'cod.exe', 'started_at': 1.0, 'duration_s': 600, 'result': 'victory', 'precise': True,
             'players': [{'name': 'Someone', 'team': 'ally'}], 'team_scores': [1, 2], 'final_read': True}

    def test_names_only_go_out_from_a_window_that_is_high_enough(self):
        small = stats_client._payload({**self.MATCH, 'window_w': 1600, 'window_h': 899})
        self.assertEqual((small['players'], small['window'], small['team_scores']), ([], [1600, 899], [1, 2]))
        big = stats_client._payload({**self.MATCH, 'window_w': 1600, 'window_h': 900})
        self.assertEqual(len(big['players']), 1)
        old = stats_client._payload({**self.MATCH, 'window_w': None, 'window_h': None})
        self.assertEqual(len(old['players']), 1)
        self.assertNotIn('window', old)

    def test_unknown_screens_are_counted_once_each(self):
        stats, state = dict(bot.stats, unknown=0), {'name': bot.PLAYING, 'detail': '', 'since': 0.0}
        with mock.patch.object(bot, 'stats', stats), mock.patch.object(bot, 'state', state), \
                mock.patch.object(bot, '_track_match'), mock.patch.object(bot.inputs, 'release_all'):
            bot.in_unknown.clear()
            for detail in ('reading the screen...', bot.UNKNOWN_MENU, 'reading the screen...', bot.UNKNOWN_MENU):
                bot.enter_state(bot.MENU, detail)
            self.assertEqual(stats['unknown'], 1)
            bot.enter_state(bot.PLAYING)
            bot.enter_state(bot.MENU, bot.UNKNOWN_MENU)
            self.assertEqual(stats['unknown'], 2)


if __name__ == '__main__':
    unittest.main()
