"""Tests for reading the names in one scoreboard name column. Run with: python -m unittest tests.test_scoreboard_names"""
import os
import sys
import types
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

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


TABLE = {'box': (100.0, 100.0, 400.0, 600.0), 'header_height': 20.0}
SIZE = (1342, 844)


class ColumnNames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = anti_afk.load_rules(os.path.join(REPO, 'rules.json'))
        cls.config = anti_afk.scoreboard_config(cls.rules)

    def names(self, items):
        return anti_afk.column_names(items, TABLE, SIZE, self.config, self.rules)

    def test_a_clan_tag_piece_and_a_spaced_out_piece_are_one_name(self):
        # 'O O M' is a name on its own, but it's only the end of this one.
        self.assertEqual(self.names([('[ABC]D', (170, 120)), ('O O M', (260, 120))]), ['[ABC]D O O M'])

    def test_a_spaced_out_name_split_mid_way(self):
        self.assertEqual(self.names([('[ABC]D O', (190, 120)), ('O M', (280, 120))]), ['[ABC]D O O M'])

    def test_a_spaced_out_name_split_into_letters(self):
        self.assertEqual(self.names([('[ABC]D', (170, 120)), ('O', (230, 120)), ('O', (250, 120)),
                                     ('M', (290, 120))]), ['[ABC]D O O M'])

    def test_pieces_are_put_together_left_to_right(self):
        self.assertEqual(self.names([('M', (290, 121)), ('O', (250, 119)), ('[ABC]D', (170, 120)),
                                     ('O', (230, 120))]), ['[ABC]D O O M'])

    def test_an_icon_next_to_a_name_is_left_out(self):
        self.assertEqual(self.names([('Bravo', (150, 120)), ('4)', (300, 121))]), ['Bravo'])
        self.assertEqual(self.names([('(4', (110, 120)), ('Bravo', (150, 120))]), ['Bravo'])

    def test_an_icon_next_to_a_split_name_is_left_out(self):
        self.assertEqual(self.names([('[ABC]D', (170, 120)), ('O O M', (260, 120)), ('4)', (350, 120))]),
                         ['[ABC]D O O M'])

    def test_a_clan_tag_split_from_the_name(self):
        names = self.names([('[ABC]', (130, 120)), ('Foxtrot', (200, 120))])
        self.assertEqual(names, ['[ABC]Foxtrot'])  # as the game shows it: no space after the tag
        self.assertEqual(self.names([('{XY}', (130, 120)), ('Name', (200, 120))]), ['{XY}Name'])
        self.assertEqual(self.names([('[ABC]', (130, 120)), ('D', (170, 120)), ('O O M', (260, 120))]),
                         ['[ABC]D O O M'])

    def test_a_two_word_name_split_in_two(self):
        self.assertEqual(self.names([('Night', (150, 120)), ('Owl', (220, 120))]), ['Night Owl'])

    def test_every_row_keeps_its_own_name(self):
        items = [('Alpha', (150, 120)),
                 ('[ABC]D', (170, 150)), ('O O M', (260, 151)),
                 ('Night', (150, 180)), ('Owl', (220, 179)), ('4)', (300, 180)),
                 ('Charlie', (150, 210))]
        self.assertEqual(anti_afk.column_rows(items, TABLE, SIZE, self.config, self.rules),
                         [('Alpha', 120), ('[ABC]D O O M', 150.5), ('Night Owl', 179.66666666666666),
                          ('Charlie', 210)])

    def test_the_table_ends_at_a_bigger_gap(self):
        items = [('Alpha', (150, 120)), ('Night', (150, 150)), ('Owl', (220, 150)),
                 ('Kilo', (150, 500)), ('Lima', (220, 500))]  # the player card, far below
        self.assertEqual(self.names(items), ['Alpha', 'Night Owl'])

    def test_a_line_that_is_no_name_put_together_falls_back_to_its_pieces(self):
        # Put together it's a sentence (UI text), but one piece is still a name.
        self.assertEqual(self.names([('Press TAB to', (150, 120)), ('Bravo', (300, 120))]), ['Bravo'])

    def test_a_line_without_a_name_gives_nothing(self):
        self.assertEqual(self.names([('4)', (150, 120)), ('12', (220, 120))]), [])


    def test_a_stroke_at_either_end_isnt_part_of_the_name(self):
        # A column divider or a speck read as 'l', 'I' or '|1' must not make 'Bravo l' a new name.
        for stroke in ('l', 'I', 'Il', '|1', '!'):
            self.assertEqual(self.names([('Bravo', (170, 120)), (stroke, (300, 120))]), ['Bravo'], stroke)
            self.assertEqual(self.names([(stroke, (110, 120)), ('Bravo', (170, 120))]), ['Bravo'], stroke)
        # Longer pieces of those letters can be part of a name.
        self.assertEqual(self.names([('Sam', (170, 120)), ('Ill', (230, 120))]), ['Sam Ill'])


if __name__ == '__main__':
    unittest.main()
