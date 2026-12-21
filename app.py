"""Anti-AFK bot: the app.

Start it with `python app.py`, or AntiAFK.exe in the downloaded app. The engine is
anti_afk.py; this is the window with the live state, a state diagram, session stats,
the match history, the known screens and settings. Settings are remembered in
settings.json next to the app; whether to share with the leaderboard is kept in afk.db
(local_db.py) too, so turning it off survives a broken settings.json or a new app folder.
"""
import json
import math
import os
import queue
import sys
import tempfile
import threading
import time
import webbrowser
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

if sys.stdout is None:  # AntiAFK.exe has no console: give print() somewhere to go until the log takes over
    sys.stdout = sys.stderr = open(os.devnull, 'w')

import customtkinter as ctk

import anti_afk as bot
import skill_import
import local_db
import stats_client
import updater

HERE = bot.APP_DIR
SETTINGS_FILE = os.path.join(HERE, 'settings.json')
DEFAULTS = {'game': '', 'delay': 5,
            'read_interval': bot.READ_INTERVAL,
            'share_stats': True,            # sharing is opt-out
            'share_notice_shown': False}    # the one-time "what's shared" notice
SHARING_KEYS = ('share_stats', 'share_notice_shown')  # also kept in afk.db's meta table
SHARE_NOTICE = ("Anti-AFK shares your matches with the public AntiAFK leaderboard:\n\n"
                "\u2022 the game, when each match started, how long it took and the result\n"
                "\u2022 the player names and teams on the match scoreboard, yours included (the bot "
                "opens it with TAB for a moment)\n"
                "\u2022 each AFK session: when you pressed Start and Stop, matches and kicks\n"
                "\u2022 matches you played before (and while sharing was off), sent in batches too\n"
                "\u2022 while the app is open, a heartbeat every 30 seconds with what the bot is doing "
                "(its state, the game, when the current match and session started, matches this "
                "session) and the app version\n"
                "\u2022 an ID of this PC: a scrambled form of the number Windows gave it, which can't be "
                "turned back into that number\n"
                "\u2022 if you import your Activision data export: only the skill rating of the "
                "matches the leaderboard already has (the export stays on this computer)\n\n"
                "On the public leaderboard you show up under a random name. The names on the "
                "scoreboard, yours included, are sent to the leaderboard server, where only its "
                "maintainer can see them.\n\n"
                "You can turn this off any time in Settings \u2192 Share with the leaderboard.")

# Colors (dark theme).
BG = '#0f1115'
CARD = '#181b21'
CARD_BORDER = '#262a33'
TEXT = '#e8eaed'
MUTED = '#8b919c'
ACCENT = '#3b82f6'
ACCENT_HOVER = '#2563eb'
DANGER = '#ef4444'
DANGER_HOVER = '#dc2626'
WARN = '#f59e0b'
GOOD = '#22c55e'
NEUTRAL = '#27272a'
NEUTRAL_HOVER = '#3f3f46'

STATE_STYLE = {  # color, short explanation
    bot.PLAYING: (GOOD, "In a match: moving, looking and shooting"),
    bot.RESUMING: ('#16a34a', "Menu closed, about to play"),
    bot.SCREEN: (ACCENT, "Known screen"),
    bot.MENU: (WARN, "Unknown menu: sending nothing"),
    bot.PAUSED: ('#71717a', "Paused. Press F8 or Resume to continue"),
    bot.NOT_FOCUSED: ('#71717a', "Waiting for the game window to be in front"),
    bot.STARTING: ('#eab308', "Starting"),
    bot.STOPPED: ('#52525b', "Press Start, or Test run to try it without sending input"),
}

FONT = 'Segoe UI'
MONO = 'Consolas'


class QueueWriter:
    """Sends print() output from every thread to the activity log."""

    def __init__(self, q):
        self.q = q

    def write(self, text):
        if text:
            self.q.put(text)

    def flush(self):
        pass


PC_NOTICE = 'pc_notice_shown'  # in afk.db's meta table: the notice was shown since it mentions the PC's ID


def share_notice_due(settings, sharing_on):
    """True once per install: the first time the app starts with sharing on."""
    return bool(sharing_on) and not settings.get('share_notice_shown')


def pc_notice_due(sharing_on):
    """True once more for who saw the notice before the PC's ID was shared: nothing new is sent
    before they were told."""
    if not sharing_on:
        return False
    try:
        return not local_db.get_meta(PC_NOTICE)
    except local_db.sqlite3.Error:
        return True


HISTORY_PAGE_SIZE = 50


def history_page(rows, page, size=HISTORY_PAGE_SIZE):
    """One page of matches, newest first. Returns (rows on the page, page clamped to
    the pages there are, number of pages, first and last position shown, 1-based)."""
    pages = max(1, -(-len(rows) // size))
    page = min(max(page, 0), pages - 1)
    newest_first = rows[::-1]
    shown = newest_first[page * size:(page + 1) * size]
    first = page * size + 1 if shown else 0
    return shown, page, pages, first, first + len(shown) - 1 if shown else 0


def read_settings_file(path=None):
    """What settings.json holds, as saved: {} when it's missing or broken."""
    try:
        with open(path or SETTINGS_FILE) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def load_settings(saved=None):
    """The settings from settings.json (or `saved`, what read_settings_file() returned),
    with DEFAULTS for what's missing. The sharing choice comes from load_sharing()."""
    saved = read_settings_file() if saved is None else saved
    try:
        settings = {**DEFAULTS, **saved}
        game = (settings['game'] or '').strip()
        if 'game_mode' not in settings and game.lower() == bot.DEFAULT_GAME:
            game = ''
        settings['game'] = bot.game_from_title(game) or game
        return settings
    except (AttributeError, TypeError, ValueError):
        return dict(DEFAULTS)


def write_settings(data, path=None):
    """Save settings.json atomically: a temporary file in the same folder, then os.replace, so a
    crash or a full disk mid-save leaves the old file rather than half a new one. Raises OSError
    (or TypeError for data JSON can't hold) with the old file untouched."""
    path = path or SETTINGS_FILE
    folder = os.path.dirname(os.path.abspath(path))
    handle, temp = tempfile.mkstemp(prefix='.settings-', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(handle, 'w') as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise


def load_sharing(saved, get=None, put=None):
    """Whether sharing is on and whether the sharing notice was shown, as {key: bool}.

    Kept in afk.db's meta table (%LOCALAPPDATA%\\AntiAFK in the downloaded app), which outlives
    the app folder: a user who turned sharing off stays off after a broken settings.json or a
    fresh unzip. A choice only settings.json has (saved by an older version) is copied into
    the meta table once; with neither, DEFAULTS apply (sharing is opt-out). `saved` is what
    read_settings_file() returned; get/put default to local_db's meta functions."""
    get = get or local_db.get_meta
    sharing = {}
    for key in SHARING_KEYS:
        try:
            stored = get(key)
        except (local_db.sqlite3.Error, OSError) as e:
            print(f"Couldn't read the sharing choice from the local database: {e}")
            stored = None
        if stored is not None:
            sharing[key] = bool(stored)
        elif key in saved:
            sharing[key] = bool(saved[key])
            save_sharing(key, sharing[key], put)  # once: from now on the meta table has it
        else:
            sharing[key] = bool(DEFAULTS[key])
    return sharing


def save_sharing(key, value, put=None):
    """Remember a sharing choice in afk.db's meta table. Returns whether that worked."""
    try:
        (put or local_db.set_meta)(key, int(bool(value)))
        return True
    except (local_db.sqlite3.Error, OSError) as e:
        print(f"Couldn't save the sharing choice in the local database: {e}")
        return False


def start_sharing(notice_due, show_notice, start, after, delay=800):
    """Start the leaderboard client (registration, uploads, heartbeat): right away, or, when the
    sharing notice is due, only after the user closed it. notice_due() says whether it is due
    (asked again when it's time to show it), show_notice() shows it and returns once it's
    closed, after(ms, callback) schedules on the window's loop. If showing the notice fails,
    nothing starts this time and the notice stays due."""
    if not notice_due():
        start()
        return

    def notice_then_start():
        if notice_due():  # sharing may have been turned off meanwhile
            show_notice()
        start()
    after(delay, notice_then_start)


def card(parent, **kw):
    return ctk.CTkFrame(parent, fg_color=CARD, border_color=CARD_BORDER, border_width=1,
                        corner_radius=14, **kw)


def heading(parent, text):
    return ctk.CTkLabel(parent, text=text.upper(), text_color=MUTED,
                        font=ctk.CTkFont(FONT, 11, 'bold'))


def chip(parent, text, color, text_color=TEXT):
    return ctk.CTkLabel(parent, text=f"  {text}  ", fg_color=color, corner_radius=8,
                        text_color=text_color, font=ctk.CTkFont(FONT, 11, 'bold'), height=24)


# -- skill rating -------------------------------------------------------------

SKILL_ADVICE = {  # summary()['recommendation'] -> chip text, color, explanation
    'play': ("Play normally", GOOD, "Your average over the last 50 matches is in the low part of your usual "
                                    "range, so lobbies should be easier. Play these matches yourself."),
    'afk': ("Stand AFK", ACCENT, "Your average over the last 50 matches is in the high part of your usual "
                                 "range. Let the bot stand AFK to bring it down."),
    'keep': ("Keep going", NEUTRAL_HOVER, "Your average over the last 50 matches is between the low and high "
                                          "part of your usual range. Carry on with what you're doing."),
}
SKILL_LINE = ACCENT        # the 50-match average (validated with the AFK dots on CARD: dataviz check, dark mode)
SKILL_MATCH = '#4b5563'    # each match's own rating: quiet, behind the average
SKILL_AFK = '#d95926'      # matches the bot stood AFK in
SKILL_BAND = '#1d2635'     # the usual range, a quiet blue-gray on CARD


def nice_ticks(low, high, count=5):
    """Round, evenly spaced gridline values inside low..high (about `count` of them, at
    least 2). The chart's range is the data's, so the lines never stretch it."""
    if high <= low:
        low, high = low - 1, high + 1
    raw = (high - low) / count
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    ticks, value = [], math.ceil(low / step) * step
    while value <= high + step * 1e-9:
        ticks.append(round(value, 9))
        value += step
    return ticks


def skill_import_message(report):
    """What an import did, in a few lines for the Skill rating page."""
    lines = []
    for game, info in report['games'].items():
        name = bot.GAME_NAMES.get(game, game)
        new = f"{info['new']} new" if info['new'] else "nothing new"
        lines.append(f"{name}: {info['matches']} matches in the export ({new}); "
                     f"{info['matched_lobbies']} are matches the bot stood AFK in.")
    if report['sent']:
        lines.append(f"Sent the skill rating of {report['sent']} match{'es' if report['sent'] != 1 else ''} "
                     "to the leaderboard.")
    if report['send_error']:
        lines.append(report['send_error'])
    return "\n".join(lines) or "The export has no multiplayer matches."


SKILL_REIMPORT_DAYS = 7  # an export stops at the day it was made, so ask for a new one after a week
SKILL_REIMPORT = "Request your data from Activision again and import the new zip to keep your rating up to date."


def skill_export_reminder(last_import, now, has_history=False):
    """The line about the last import on the Skill rating page, as (text, is_reminder).
    A reminder once SKILL_REIMPORT_DAYS have passed, a quiet note before that, and no line
    when nothing was imported (the page already asks for an export). has_history: there
    are export rows from before the app recorded when it imported them."""
    if last_import is None:
        return (SKILL_REIMPORT, True) if has_history else (None, False)
    days = max(0, int((now - last_import) // 86400))
    if days >= SKILL_REIMPORT_DAYS:
        return f"You last imported an export {days} days ago. {SKILL_REIMPORT}", True
    if days == 0:
        return "Last imported less than a day ago.", False
    return f"Last imported {days} day{'s' if days != 1 else ''} ago.", False


def skill_trend_text(trend):
    """The slope over the last matches, as words."""
    if trend is None:
        return "–"
    if abs(trend) < 0.5:
        return "Steady"
    return f"{'Rising' if trend > 0 else 'Falling'} {abs(trend):.0f} a match"


class SkillChart:
    """A game's last matches: each match's rating as a quiet line, the average of the last
    50 as the main line, the usual range as a band and the matches the bot stood AFK in as
    dots. Hover shows a match."""

    PAD_L, PAD_R, PAD_T, PAD_B = 52, 16, 34, 30

    def __init__(self, parent):
        self.canvas = tk.Canvas(parent, bg=CARD, highlightthickness=0, height=280)
        self.canvas.bind('<Configure>', lambda e: self.draw())
        self.canvas.bind('<Motion>', self.hover)
        self.canvas.bind('<Leave>', lambda e: self.canvas.delete('hover'))
        self.series, self.averages, self.band = [], [], None
        self.points = []

    def show(self, series, averages, band):
        self.series, self.averages, self.band = list(series), list(averages), band
        self.draw()

    def draw(self):
        c = self.canvas
        c.delete('all')
        width, height = max(c.winfo_width(), 300), max(c.winfo_height(), 160)
        font = tkfont.Font(family=FONT, size=-12)
        if not self.series:
            c.create_text(width / 2, height / 2, fill=MUTED, font=tkfont.Font(family=FONT, size=-14),
                          text="Import your Activision data export to see your skill rating here.")
            self.points = []
            return
        values = [skill for _, skill, _ in self.series] + self.averages
        low, high = min(values), max(values)
        if self.band:
            low, high = min(low, self.band[0]), max(high, self.band[1])
        pad = max((high - low) * 0.06, 1)  # a little room above and below the data
        low, high = low - pad, high + pad
        ticks = nice_ticks(low, high)
        left, right, top, bottom = self.PAD_L, width - self.PAD_R, self.PAD_T, height - self.PAD_B
        span = len(self.series) - 1 or 1

        def x(i):
            return left + (right - left) * i / span

        def y(value):
            return bottom - (bottom - top) * (value - low) / ((high - low) or 1)

        if self.band:
            c.create_rectangle(left, y(self.band[1]), right, y(self.band[0]), fill=SKILL_BAND, width=0)
        for tick in ticks:  # recessive gridlines with their values
            c.create_line(left, y(tick), right, y(tick), fill=CARD_BORDER)
            c.create_text(left - 8, y(tick), text=f"{tick:g}", anchor='e', fill=MUTED, font=font)
        for i in sorted({0, span // 2, span}):
            c.create_text(x(i), bottom + 15, fill=MUTED, font=font,
                          text=time.strftime('%d %b', time.localtime(self.series[i][0])),
                          anchor='w' if i == 0 else 'e' if i == span else 'center')
        self.points = [(x(i), y(skill)) for i, (_, skill, _) in enumerate(self.series)]
        if len(self.points) > 1:
            c.create_line(*[v for p in self.points for v in p], fill=SKILL_MATCH, width=1.5, joinstyle='round')
            average = [v for i, a in enumerate(self.averages) for v in (x(i), y(a))]
            if len(average) >= 4:
                c.create_line(*average, fill=SKILL_LINE, width=2, joinstyle='round')
        for (px, py), (_, _, afk) in zip(self.points, self.series):
            if afk:  # 8 px dot with a ring of the card color, so close dots stay apart
                c.create_oval(px - 4, py - 4, px + 4, py + 4, fill=SKILL_AFK, outline=CARD, width=2)

        # Legend, top left.
        lx, ly = left, 12
        for color, width, label in ((SKILL_LINE, 2, "Average of the last 50"), (SKILL_MATCH, 1.5, "Each match")):
            c.create_line(lx, ly, lx + 18, ly, fill=color, width=width)
            c.create_text(lx + 24, ly, text=label, anchor='w', fill=TEXT, font=font)
            lx += 30 + font.measure(label) + 14
        c.create_oval(lx, ly - 4, lx + 8, ly + 4, fill=SKILL_AFK, outline=CARD, width=2)
        c.create_text(lx + 14, ly, text="Match the bot stood AFK in", anchor='w', fill=TEXT, font=font)
        lx += 20 + font.measure("Match the bot stood AFK in") + 14
        if self.band:
            c.create_rectangle(lx, ly - 6, lx + 18, ly + 6, fill=SKILL_BAND, outline=CARD_BORDER)
            c.create_text(lx + 24, ly, text="Usual range (last 90 days)", anchor='w', fill=TEXT, font=font)

    def hover(self, event):
        c = self.canvas
        c.delete('hover')
        if not self.points:
            return
        i = min(range(len(self.points)), key=lambda k: abs(self.points[k][0] - event.x))
        px, py = self.points[i]
        started, skill, afk = self.series[i]
        c.create_line(px, self.PAD_T, px, c.winfo_height() - self.PAD_B, fill=MUTED, dash=(2, 3), tags='hover')
        c.create_oval(px - 5, py - 5, px + 5, py + 5, outline=TEXT, width=2, tags='hover')
        average = f"\nAverage of the last 50: {self.averages[i]:.0f}" if i < len(self.averages) else ""
        text = (f"{time.strftime('%d %b %H:%M', time.localtime(started))}\nRating {skill:g}{average}"
                + ("\nThe bot stood AFK" if afk else ""))
        font = tkfont.Font(family=FONT, size=-12)
        lines = text.split('\n')
        w = max(font.measure(line) for line in lines) + 16
        h = len(lines) * 16 + 10
        bx = px + 12 if px + 12 + w < c.winfo_width() else px - 12 - w
        by = min(max(py - h / 2, 4), c.winfo_height() - h - 4)
        c.create_rectangle(bx, by, bx + w, by + h, fill=BG, outline=CARD_BORDER, tags='hover')
        c.create_text(bx + 8, by + 5, text=text, anchor='nw', fill=TEXT, font=font, tags='hover')


class FlowDiagram:
    """The bot's state machine drawn as a diagram; the current state lights up."""

    # Logical layout; the drawing scales to fit the canvas. Columns 90/270/450/630,
    # rows: getting into a match, in the match, special screens.
    W, H = 720, 380
    NODES = {  # key: (x, y, title, action)
        'main_menu': (90, 50, "Main menu", "click QUICK PLAY"),
        'searching': (270, 50, "Searching", "wait"),
        'lobby': (450, 50, "Lobby", "wait"),
        'class_select': (630, 50, "Class select", "press SPACE"),
        'report': (270, 165, "Match report", "press ESC"),
        'play': (450, 165, "PLAYING", "move, look, shoot"),
        'resume': (630, 165, "Resuming", "wait 1.5s"),
        'kicked': (90, 280, "Kicked / update", "click EXIT / UPDATE"),
        'over': (270, 280, "Match over", "input paused"),
        'pause_menu': (450, 280, "In-game menu", "press ESC"),
        'menu': (630, 280, "Unknown / store", "send nothing"),
    }
    EDGES = [('main_menu', 'searching'), ('searching', 'lobby'), ('lobby', 'class_select'),
             ('class_select', 'resume'), ('resume', 'play'), ('play', 'over'),
             ('over', 'report'), ('report', 'searching'), ('play', 'kicked'),
             ('kicked', 'main_menu'), ('play', 'pause_menu'), ('pause_menu', 'resume'),
             ('menu', 'resume')]  # unknown menus can come from anywhere
    SIDE = [(bot.STARTING, "Starting"), (bot.PAUSED, "Paused (F8)"),
            (bot.NOT_FOCUSED, "Not focused"), (bot.STOPPED, "Stopped (F9)")]
    SCREEN_NODE = {'lobby_found': 'lobby', 'victory': 'over', 'defeat': 'over', 'tie': 'over',
                   'best_play': 'over', 'post_match': 'over', 'main_menu_hardcore': 'main_menu',
                   'report_victory': 'report', 'report_defeat': 'report',
                   'update_available': 'kicked'}
    BO6_NODES = {
        'multiplayer_lobby': (90, 50, "Multiplayer lobby", "Find a Match"),
        'quick_play': (270, 50, "Quick Play", "prefer Face Off Moshpit"),
        'searching': (450, 50, "Searching", "wait for a match"),
        'match_lobby': (630, 50, "Match lobby", "wait for countdown"),
        'killcam': (90, 165, "Killcam", "wait"),
        'play': (270, 165, "Playing", "gameplay input"),
        'loadouts': (450, 165, "Optional loadouts", "Default → Enforcer"),
        'loading_map': (630, 165, "Loading map", "wait"),
        'kicked': (90, 280, "Kicked", "click Exit"),
        'over': (270, 280, "Match over", "Best Play / Winner’s Circle"),
        'progression': (450, 280, "Progression", "press Esc"),
        'after_action_report': (630, 280, "After Action Report", "wait for lobby"),
    }
    BO6_EDGES = [
        ('multiplayer_lobby', 'quick_play'), ('quick_play', 'searching'),
        ('searching', 'match_lobby'), ('match_lobby', 'loading_map'),
        ('loading_map', 'loadouts'), ('loadouts', 'play'),
        ('play', 'killcam'), ('play', 'over'), ('play', 'kicked'),
        ('over', 'progression'), ('progression', 'after_action_report'),
    ]
    BO6_SCREEN_NODE = {
        'quick_play_face_off': 'quick_play',
        'loadouts_custom': 'loadouts', 'loadouts_default': 'loadouts',
        'victory': 'over', 'defeat': 'over', 'tie': 'over',
        'best_play': 'over', 'post_match': 'over',
        'winners_circle': 'over', 'winners_circle_defeat': 'over',
        'winners_circle_victory': 'over', 'winners_circle_tie': 'over',
    }
    NODE_W, NODE_H = 150, 56

    def __init__(self, parent):
        self.canvas = tk.Canvas(parent, bg=CARD, highlightthickness=0, height=200)
        self.canvas.bind('<Configure>', lambda e: self.draw())
        self.active, self.color, self.other = None, ACCENT, ''
        self.game = None

    def show(self, state_name, detail, color, game=None):
        bo6 = game == 'cod24-cod.exe'
        nodes = self.BO6_NODES if bo6 else self.NODES
        if state_name == bot.PLAYING:
            active = 'play'
        elif state_name == bot.RESUMING:
            active = 'play' if bo6 else 'resume'
        elif state_name == bot.MENU:
            active = 'menu'
        elif state_name == bot.SCREEN:
            screen = detail.split(' (')[0]
            screen_nodes = self.BO6_SCREEN_NODE if bo6 else self.SCREEN_NODE
            active = screen_nodes.get(screen, screen)
        else:
            active = state_name
        other = detail.split(' (')[0] if state_name == bot.SCREEN and active not in nodes else ''
        if bo6 and state_name == bot.MENU:
            other = 'Menu'
        if (active, color, other, game) != (self.active, self.color, self.other, self.game):
            self.active, self.color, self.other, self.game = active, color, other, game
            self.draw()

    @staticmethod
    def rounded(c, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return c.create_polygon(pts, smooth=True, **kw)

    def draw(self):
        c = self.canvas
        c.delete('all')
        width, height = max(c.winfo_width(), 200), max(c.winfo_height(), 120)
        k = min(width / self.W, height / self.H)  # fit both ways
        ox, oy = (width - self.W * k) / 2, min(12, (height - self.H * k) / 2)  # top-aligned
        w, h = self.NODE_W * k / 2, self.NODE_H * k / 2
        # Negative sizes are pixels, so the text scales with the boxes whatever the
        # Windows display scaling is.
        title_font = tkfont.Font(family=FONT, size=-max(9, round(15 * k)), weight='bold')
        sub_font = tkfont.Font(family=FONT, size=-max(8, round(12 * k)))
        dim = '#3a4150'
        bo6 = self.game == 'cod24-cod.exe'
        nodes = self.BO6_NODES if bo6 else self.NODES
        edges = self.BO6_EDGES if bo6 else self.EDGES

        def center(key):
            x, y = nodes[key][:2]
            return ox + x * k, oy + y * k

        def border_point(key, toward, gap=4):
            # Where the line from this node's center toward `toward` leaves the box.
            (x, y), (tx, ty) = center(key), toward
            dx, dy = tx - x, ty - y
            if dx == 0 and dy == 0:
                return x, y
            scale = min((w + gap) / abs(dx) if dx else float('inf'),
                        (h + gap) / abs(dy) if dy else float('inf'))
            return x + dx * scale, y + dy * scale

        for a, b in edges:
            start, end = border_point(a, center(b)), border_point(b, center(a))
            lit = a == self.active
            c.create_line(*start, *end, arrow='last', arrowshape=(8 * k, 10 * k, 4 * k),
                          width=max(1.5, (2.5 if lit else 1.5) * k),
                          fill=self.color if lit else dim)

        for key, (x, y, title, action) in nodes.items():
            x, y = ox + x * k, oy + y * k
            lit = key == self.active
            self.rounded(c, x - w, y - h, x + w, y + h, 10 * k,
                         fill=self.color if lit else BG, outline=self.color if lit else CARD_BORDER,
                         width=2 if lit else 1)
            c.create_text(x, y - 9 * k, text=title, fill='white' if lit else TEXT, font=title_font)
            c.create_text(x, y + 11 * k, text=action, fill='white' if lit else MUTED, font=sub_font)

        # States that can happen at any time.
        y = oy + 352 * k
        x = ox + (nodes['kicked'][0] - self.NODE_W / 2) * k
        c.create_text(x, y, text="Any time", anchor='w', fill=MUTED, font=sub_font)
        x += sub_font.measure("Any time") + 12 * k
        side = list(self.SIDE)
        if self.other:
            side.append(('__other__', f"Screen: {self.other}"))
        for key, label in side:
            lit = key == self.active or key == '__other__'
            tw = sub_font.measure(label) + 22 * k
            self.rounded(c, x, y - 13 * k, x + tw, y + 13 * k, 10 * k,
                         fill=self.color if lit else BG, outline=self.color if lit else CARD_BORDER, width=1)
            c.create_text(x + tw / 2, y, text=label, fill='white' if lit else MUTED, font=sub_font)
            x += tw + 8 * k

class Pages:
    """Navigation pills in the header and the pages they switch between
    (same set / get / tab calls as a CTkTabview)."""

    def __init__(self, nav, container, names):
        container.grid_columnconfigure(0, weight=1)
        container.grid_rowconfigure(0, weight=1)
        self.frames, self.buttons, self.current = {}, {}, None
        self.on_show = None  # called with a page's name whenever it's shown
        for i, name in enumerate(names):
            frame = ctk.CTkFrame(container, fg_color='transparent')
            frame.grid(row=0, column=0, sticky='nswe')
            self.frames[name] = frame
            button = ctk.CTkButton(nav, text=name, width=104, height=34, corner_radius=9,
                                   font=ctk.CTkFont(FONT, 14, 'bold'), border_width=0,
                                   command=lambda n=name: self.set(n))
            button.grid(row=0, column=i, padx=(4 if i == 0 else 2, 4 if i == len(names) - 1 else 2),
                        pady=4)
            self.buttons[name] = button
        self.set(names[0])

    def set(self, name):
        self.current = name
        self.frames[name].tkraise()
        for n, button in self.buttons.items():
            if n == name:
                button.configure(fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color='white')
            else:
                button.configure(fg_color='transparent', hover_color=NEUTRAL, text_color=MUTED)
        if self.on_show:
            self.on_show(name)

    def get(self):
        return self.current

    def tab(self, name):
        return self.frames[name]


class App:
    def __init__(self, root):
        self.root = root
        self.log_queue = queue.Queue()
        self.busy_reading = False
        self.stopping = False
        self.run_seconds = 0.0
        self.history_totals = {}
        self.history_games = {}
        self.seen_last_match = None
        sys.stdout = sys.stderr = QueueWriter(self.log_queue)
        if updater.is_app_build():
            try:
                if updater.restore_bo6_profile(bot.PROFILES_DIR):
                    print("Restored the missing Black Ops 6 rules profile.")
            except (OSError, ValueError) as e:
                print(f"Couldn't restore the Black Ops 6 rules profile: {e}")
        try:
            bot.migrate_history()
        except OSError as e:
            print(f"Couldn't update match history: {e}")
        # Before the bot can start a session of this run (sharing may start later, after the notice).
        stats_client.close_unfinished_sessions()

        saved = read_settings_file()
        settings = {**load_settings(saved), **load_sharing(saved)}
        self.game = tk.StringVar(value=settings['game'])
        self.delay = tk.StringVar(value=str(settings['delay']))
        self.read_interval = tk.StringVar(value=f"{settings['read_interval']:g}")
        for var in (self.game, self.delay, self.read_interval):
            var.trace_add('write', lambda *_: self.save_settings())  # settings save themselves
        self.share_stats = tk.BooleanVar(value=bool(settings['share_stats']) and stats_client.available())
        self.share_stats.trace_add('write', lambda *_: self.share_toggled())
        self.share_notice_shown = bool(settings['share_notice_shown'])
        stats_client.set_enabled(self.share_stats.get())
        stats_client.set_presence(bot.presence)  # heartbeats: who is AFKing right now
        self.sharing_started = False  # stats_client.start() runs in start_sharing(), below

        root.title("Anti-AFK")
        root.geometry('1180x780')
        root.minsize(1000, 680)
        root.configure(fg_color=BG)
        root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.build()

        self.hotkeys = bot.Listener(on_press=bot.on_hotkey)
        self.hotkeys.start()
        self.refresh_screens()
        # A newer release: downloads by itself in the app, installs after a click.
        self.updates = updater.UpdateFlow(auto_download=updater.is_app_build())
        if updater.is_app_build():
            self.root.after(2000, self.check_for_update)
        # Nothing goes to the leaderboard before the user has closed the notice, if it's due.
        start_sharing(lambda: (share_notice_due({'share_notice_shown': self.share_notice_shown}, self.share_stats.get())
                               or pc_notice_due(self.share_stats.get())),
                      self.show_share_notice, self.start_sharing_client, self.root.after)
        self.poll()

    # -- layout ----------------------------------------------------------------
    def build(self):
        root = self.root
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(1, weight=1)

        # Header: name, navigation, and warnings that need attention.
        header = ctk.CTkFrame(root, fg_color='transparent')
        header.grid(row=0, column=0, sticky='we', padx=20, pady=(14, 10))
        header.grid_columnconfigure(2, weight=1)
        ctk.CTkLabel(header, text="Anti-AFK", text_color=TEXT,
                     font=ctk.CTkFont(FONT, 20, 'bold')).grid(row=0, column=0, sticky='w', padx=(0, 28))
        nav = ctk.CTkFrame(header, fg_color=CARD, corner_radius=12, border_width=1,
                           border_color=CARD_BORDER)
        nav.grid(row=0, column=1, sticky='w')
        # Plain tk frame: an empty CTkFrame falls back to 200x200 when no warning shows.
        self.warnings = tk.Frame(header, bg=BG)
        self.warnings.grid(row=0, column=2, sticky='e')
        self.game_chip = chip(self.warnings, "Automatic game detection", NEUTRAL, TEXT)
        self.game_chip.bind('<Button-1>', lambda e: self.tabs.set("Settings"))
        self.update_chip = chip(self.warnings, "", '#1e3a8a', '#bfdbfe')
        self.update_chip.configure(cursor='hand2')
        self.update_chip.bind('<Button-1>', lambda e: self.offer_update())
        tk.Frame(root, bg=CARD_BORDER, height=1).grid(row=0, column=0, sticky='swe')

        pages = ctk.CTkFrame(root, fg_color='transparent')
        pages.grid(row=1, column=0, sticky='nswe', padx=12, pady=(10, 12))
        self.tabs = Pages(nav, pages, ("Dashboard", "History", "Skill rating", "Screens", "Settings"))
        self.build_dashboard(self.tabs.tab("Dashboard"))
        self.build_history(self.tabs.tab("History"))
        self.build_skill(self.tabs.tab("Skill rating"))
        self.build_screens(self.tabs.tab("Screens"))
        self.build_settings(self.tabs.tab("Settings"))
        self.tabs.on_show = self.page_shown

    def page_shown(self, name):
        if name == "Skill rating":
            self.refresh_skill_reminder()  # the app may have been open for days

    def build_dashboard(self, tab):
        tab.grid_columnconfigure(0, weight=3, uniform='dash')
        tab.grid_columnconfigure(1, weight=2, uniform='dash')
        tab.grid_rowconfigure(2, weight=1)

        # Status.
        status = card(tab)
        status.grid(row=0, column=0, sticky='nswe', padx=(0, 6), pady=(0, 8))
        status.grid_columnconfigure(1, weight=1)
        self.dot = ctk.CTkLabel(status, text='●', font=ctk.CTkFont(FONT, 34), width=40)
        self.dot.grid(row=0, column=0, rowspan=2, padx=(18, 6), pady=(16, 0))
        self.state_label = ctk.CTkLabel(status, text="Stopped", text_color=TEXT, anchor='w',
                                        font=ctk.CTkFont(FONT, 26, 'bold'))
        self.state_label.grid(row=0, column=1, sticky='w', pady=(16, 0))
        self.timer_label = ctk.CTkLabel(status, text="", text_color=MUTED, font=ctk.CTkFont(MONO, 15))
        self.timer_label.grid(row=0, column=2, padx=18, sticky='e', pady=(16, 0))
        self.detail_label = ctk.CTkLabel(status, text="", text_color=MUTED, anchor='w', justify='left',
                                         font=ctk.CTkFont(FONT, 13), wraplength=520)
        self.detail_label.grid(row=1, column=1, columnspan=2, sticky='w', pady=(0, 6))
        self.test_badge = chip(status, "TEST RUN · nothing is sent", NEUTRAL_HOVER)

        controls = ctk.CTkFrame(status, fg_color='transparent')
        controls.grid(row=3, column=0, columnspan=3, sticky='we', padx=14, pady=(6, 16))
        controls.grid_columnconfigure(0, weight=2)
        controls.grid_columnconfigure((1, 2), weight=1)
        big = ctk.CTkFont(FONT, 15, 'bold')
        self.main_btn = ctk.CTkButton(controls, text="▶  Start", height=46, font=big, corner_radius=10,
                                      fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self.start_or_stop)
        self.main_btn.grid(row=0, column=0, sticky='we', padx=4)
        self.pause_btn = ctk.CTkButton(controls, text="❚❚  Pause", height=46, font=big, corner_radius=10,
                                       fg_color=NEUTRAL, hover_color=NEUTRAL_HOVER, command=self.toggle_pause)
        self.pause_btn.grid(row=0, column=1, sticky='we', padx=4)
        self.test_btn = ctk.CTkButton(controls, text="Test run", height=46, font=big, corner_radius=10,
                                      fg_color='transparent', border_width=1, border_color=CARD_BORDER,
                                      hover_color=NEUTRAL, command=lambda: self.start(dry_run=True))
        self.test_btn.grid(row=0, column=2, sticky='we', padx=4)
        ctk.CTkLabel(status, text="Hotkeys in game:  F8 pause / resume   ·   F9 stop", text_color=MUTED,
                     font=ctk.CTkFont(FONT, 11)).grid(row=4, column=0, columnspan=3, pady=(0, 12))

        # Session stats.
        stats = card(tab)
        stats.grid(row=0, column=1, sticky='nswe', padx=(6, 0), pady=(0, 8))
        stats.grid_columnconfigure((0, 1, 2), weight=1, uniform='stats')
        heading(stats, "Stats").grid(row=0, column=0, columnspan=3, sticky='w', padx=16, pady=(14, 4))
        self.stat_values = {}
        for i, (key, label) in enumerate([('match_time', "Match time, session"),
                                          ('total', "Match time, all time"),
                                          ('running', "Running for"),
                                          ('matches', "Matches, session"),
                                          ('last', "Last match"), ('kicks', "AFK kicks")]):
            box = ctk.CTkFrame(stats, fg_color=BG, corner_radius=10)
            box.grid(row=1 + i // 3, column=i % 3, sticky='we',
                     padx=(16 if i % 3 == 0 else 4, 16 if i % 3 == 2 else 4), pady=5)
            value = ctk.CTkLabel(box, text="–", text_color=TEXT, font=ctk.CTkFont(FONT, 18, 'bold'), anchor='w')
            value.pack(anchor='w', padx=12, pady=(8, 0))
            ctk.CTkLabel(box, text=label, text_color=MUTED, font=ctk.CTkFont(FONT, 11), anchor='w').pack(
                anchor='w', padx=12, pady=(0, 8))
            self.stat_values[key] = value

        # Diagram + activity.
        flow_card = card(tab)
        flow_card.grid(row=2, column=0, sticky='nswe', padx=(0, 6))
        flow_card.grid_columnconfigure(0, weight=1)
        heading(flow_card, "What the bot is doing").grid(row=0, column=0, sticky='w', padx=16, pady=(14, 0))
        self.flow = FlowDiagram(flow_card)
        self.flow.canvas.grid(row=1, column=0, sticky='nswe', padx=12, pady=(4, 12))
        flow_card.grid_rowconfigure(1, weight=1)

        log_card = card(tab)
        log_card.grid(row=2, column=1, sticky='nswe', padx=(6, 0))
        log_card.grid_columnconfigure(0, weight=1)
        log_card.grid_rowconfigure(1, weight=1)
        top = ctk.CTkFrame(log_card, fg_color='transparent')
        top.grid(row=0, column=0, sticky='we', padx=16, pady=(10, 2))
        top.grid_columnconfigure(0, weight=1)
        heading(top, "Activity").grid(row=0, column=0, sticky='w')
        ctk.CTkButton(top, text="Clear", width=56, height=24, corner_radius=6, fg_color=NEUTRAL,
                      hover_color=NEUTRAL_HOVER, command=self.clear_log).grid(row=0, column=1)
        self.log = ctk.CTkTextbox(log_card, fg_color=BG, text_color='#c9ccd1', corner_radius=10,
                                  font=ctk.CTkFont(MONO, 12), wrap='word')
        self.log.grid(row=1, column=0, sticky='nswe', padx=12, pady=(0, 12))
        for tag, color in (('state', TEXT), ('click', '#93c5fd'), ('warn', '#fcd34d'),
                           ('playing', '#86efac'), ('muted', MUTED)):
            self.log.tag_config(tag, foreground=color)
        self.log.configure(state='disabled')

    def build_history(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        summary = card(tab)
        summary.grid(row=0, column=0, sticky='we', pady=(0, 8))
        summary.grid_columnconfigure(tuple(range(6)), weight=1, uniform='hist')
        self.hist_values = {}
        for i, (key, label) in enumerate([('total', "Total match time"), ('count', "Matches recorded"),
                                          ('average', "Average match"), ('victory', "Wins"),
                                          ('defeat', "Losses"), ('tie', "Ties")]):
            box = ctk.CTkFrame(summary, fg_color=BG, corner_radius=10)
            box.grid(row=0, column=i, sticky='we', padx=(16 if i == 0 else 4, 16 if i == 5 else 4), pady=14)
            value = ctk.CTkLabel(box, text="–", text_color=TEXT, font=ctk.CTkFont(FONT, 24, 'bold'))
            value.pack(anchor='w', padx=14, pady=(10, 0))
            ctk.CTkLabel(box, text=label, text_color=MUTED, font=ctk.CTkFont(FONT, 12)).pack(
                anchor='w', padx=14, pady=(0, 10))
            self.hist_values[key] = value

        table = card(tab)
        table.grid(row=1, column=0, sticky='nswe')
        table.grid_columnconfigure(0, weight=1)
        table.grid_rowconfigure(2, weight=1)
        top = ctk.CTkFrame(table, fg_color='transparent')
        top.grid(row=0, column=0, sticky='we', padx=16, pady=(14, 4))
        top.grid_columnconfigure(0, weight=1)
        heading(top, "Matches").grid(row=0, column=0, sticky='w')
        ctk.CTkButton(top, text="Open folder", width=130, height=28, corner_radius=8, fg_color=NEUTRAL,
                      hover_color=NEUTRAL_HOVER, command=self.open_history).grid(row=0, column=2)
        self.history_page = 0
        self.history_filter = ctk.CTkOptionMenu(top, values=["All games"], width=170,
                                               command=lambda _: self.show_history_page(0))
        self.history_filter.grid(row=0, column=1, padx=(0, 8))
        cols = ctk.CTkFrame(table, fg_color='transparent')
        cols.grid(row=1, column=0, sticky='we', padx=24)
        for i, (text, weight) in enumerate((("Started", 3), ("Duration", 2), ("Result", 2), ("Game", 3))):
            cols.grid_columnconfigure(i, weight=weight, uniform='cols')
            ctk.CTkLabel(cols, text=text, text_color=MUTED, anchor='w',
                         font=ctk.CTkFont(FONT, 12, 'bold')).grid(row=0, column=i, sticky='w')
        self.history_list = ctk.CTkScrollableFrame(table, fg_color='transparent')
        self.history_list.grid(row=2, column=0, sticky='nswe', padx=8, pady=(0, 4))
        self.history_list.grid_columnconfigure(0, weight=1)
        pager = ctk.CTkFrame(table, fg_color='transparent')
        pager.grid(row=3, column=0, sticky='we', padx=16, pady=(0, 12))
        pager.grid_columnconfigure(1, weight=1)
        self.history_prev = ctk.CTkButton(pager, text="Newer", width=90, height=28, corner_radius=8, fg_color=NEUTRAL,
                                          hover_color=NEUTRAL_HOVER,
                                          command=lambda: self.show_history_page(self.history_page - 1))
        self.history_prev.grid(row=0, column=0)
        self.history_position = ctk.CTkLabel(pager, text="", text_color=MUTED, font=ctk.CTkFont(FONT, 12))
        self.history_position.grid(row=0, column=1)
        self.history_next = ctk.CTkButton(pager, text="Older", width=90, height=28, corner_radius=8, fg_color=NEUTRAL,
                                          hover_color=NEUTRAL_HOVER,
                                          command=lambda: self.show_history_page(self.history_page + 1))
        self.history_next.grid(row=0, column=2)
        self.refresh_history()

    def show_history_page(self, page):
        self.history_page = page
        self.refresh_history()
        try:
            self.history_list._parent_canvas.yview_moveto(0)  # start each page at the top
        except (AttributeError, tk.TclError):
            pass

    def build_skill(self, tab):
        """Import an Activision data export, then the rating per game, what to do next and a chart."""
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)

        # Import.
        box = card(tab)
        box.grid(row=0, column=0, sticky='we', pady=(0, 8))
        box.grid_columnconfigure(0, weight=1)
        heading(box, "Activision data export").grid(row=0, column=0, sticky='w', padx=20, pady=(14, 2))
        ctk.CTkLabel(box, text="Request a copy of your data from Activision; they email you a zip. Choose that zip "
                               "here. It's read on this computer: the app keeps only each match's time, skill "
                               "rating, mode, map and result. With sharing on, it sends only the skill rating of "
                               "matches the leaderboard already has. An export only has matches up to the day it "
                               "was made, so request a new one every week or so.",
                     text_color=MUTED, anchor='w', justify='left', wraplength=760,
                     font=ctk.CTkFont(FONT, 13)).grid(row=1, column=0, sticky='w', padx=20)
        self.skill_btn = ctk.CTkButton(box, text="Choose export…", width=150, height=36, corner_radius=9,
                                       fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                       font=ctk.CTkFont(FONT, 14, 'bold'), command=self.choose_export)
        self.skill_btn.grid(row=0, column=1, rowspan=2, padx=20, pady=14)
        self.skill_reminder = ctk.CTkLabel(box, text="", text_color=MUTED, anchor='w', justify='left',
                                           wraplength=900, font=ctk.CTkFont(FONT, 13))
        self.skill_reminder.grid(row=2, column=0, columnspan=2, sticky='w', padx=20, pady=(4, 0))
        self.skill_status = ctk.CTkLabel(box, text="", text_color=TEXT, anchor='w', justify='left',
                                         wraplength=900, font=ctk.CTkFont(FONT, 13))
        self.skill_status.grid(row=3, column=0, columnspan=2, sticky='w', padx=20, pady=(4, 14))

        # Rating and advice for one game.
        overview = card(tab)
        overview.grid(row=1, column=0, sticky='we', pady=(0, 8))
        overview.grid_columnconfigure(tuple(range(4)), weight=1, uniform='skill')
        top = ctk.CTkFrame(overview, fg_color='transparent')
        top.grid(row=0, column=0, columnspan=4, sticky='we', padx=16, pady=(14, 4))
        top.grid_columnconfigure(1, weight=1)
        heading(top, "Your skill rating").grid(row=0, column=0, sticky='w')
        self.skill_game = ctk.CTkOptionMenu(top, values=["No export yet"], width=170,
                                            command=lambda _: self.refresh_skill())
        self.skill_game.grid(row=0, column=2)
        self.skill_values = {}
        for i, (key, label) in enumerate([('average', "Average of the last 50 matches"),
                                          ('trend', "Trend over the last 50 matches"),
                                          ('band', "Usual range of that average"),
                                          ('matches', "Matches in the export")]):
            stat = ctk.CTkFrame(overview, fg_color=BG, corner_radius=10)
            stat.grid(row=1, column=i, sticky='we', padx=(16 if i == 0 else 4, 16 if i == 3 else 4), pady=(4, 8))
            value = ctk.CTkLabel(stat, text="–", text_color=TEXT, font=ctk.CTkFont(FONT, 20, 'bold'), anchor='w')
            value.pack(anchor='w', padx=12, pady=(8, 0))
            caption = ctk.CTkLabel(stat, text=label, text_color=MUTED, font=ctk.CTkFont(FONT, 11), anchor='w')
            caption.pack(anchor='w', padx=12, pady=(0, 8))
            self.skill_values[key] = (value, caption)
        advice = ctk.CTkFrame(overview, fg_color='transparent')
        advice.grid(row=2, column=0, columnspan=4, sticky='we', padx=16, pady=(0, 14))
        self.skill_chip = chip(advice, "–", NEUTRAL, MUTED)
        self.skill_chip.pack(side='left')
        self.skill_advice = ctk.CTkLabel(advice, text="", text_color=MUTED, anchor='w', justify='left',
                                         wraplength=760, font=ctk.CTkFont(FONT, 13))
        self.skill_advice.pack(side='left', padx=(12, 0))

        # Chart.
        chart_card = card(tab)
        chart_card.grid(row=2, column=0, sticky='nswe')
        chart_card.grid_columnconfigure(0, weight=1)
        chart_card.grid_rowconfigure(1, weight=1)
        heading(chart_card, f"Last {skill_import.SERIES_MATCHES} matches").grid(
            row=0, column=0, sticky='w', padx=16, pady=(14, 0))
        self.skill_chart = SkillChart(chart_card)
        self.skill_chart.canvas.grid(row=1, column=0, sticky='nswe', padx=12, pady=(4, 12))
        self.skill_importing = False
        self.refresh_skill()

    def choose_export(self):
        if self.skill_importing:
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="Choose your Activision data export",
            initialdir=os.path.join(os.path.expanduser('~'), 'Downloads'),
            filetypes=[("Activision data export", "*.zip *.html *.htm"), ("All files", "*.*")])
        if not path:
            return
        self.skill_importing = True
        self.skill_btn.configure(state='disabled', text="Reading…")
        self.skill_status.configure(text=f"Reading {os.path.basename(path)}…", text_color=MUTED)

        def run():
            try:
                message, ok = skill_import_message(skill_import.import_export(path)), True
            except ValueError as e:
                message, ok = str(e), False
            except Exception as e:  # never let a strange file take the app down
                message, ok = f"Couldn't read the export: {e}", False
            self.root.after(0, self.export_imported, message, ok)
        threading.Thread(target=run, daemon=True).start()

    def export_imported(self, message, ok):
        self.skill_importing = False
        self.skill_btn.configure(state='normal', text="Choose export…")
        self.skill_status.configure(text=message, text_color=TEXT if ok else DANGER)
        print(f"Skill rating import: {message}")
        if ok:
            self.refresh_skill()

    def refresh_skill_reminder(self):
        text, reminder = skill_export_reminder(skill_import.last_import(), time.time(),
                                               has_history=bool(skill_import.games()))
        if text is None:
            self.skill_reminder.grid_remove()
        else:
            self.skill_reminder.configure(text=text, text_color=WARN if reminder else MUTED)
            self.skill_reminder.grid()

    def refresh_skill(self):
        self.refresh_skill_reminder()
        games = {bot.GAME_NAMES.get(g, g): g for g in skill_import.games()}
        if not games:
            self.skill_game.configure(values=["No export yet"], state='disabled')
            self.skill_game.set("No export yet")
            self.skill_chart.show([], [], None)
            return
        self.skill_game.configure(values=list(games), state='normal')
        if self.skill_game.get() not in games:
            self.skill_game.set(next(iter(games)))
        info = skill_import.summary(games[self.skill_game.get()])
        values = self.skill_values
        values['average'][0].configure(text=f"{info['average']:.0f}")
        values['average'][1].configure(
            text=f"Average of the last 50 (last match {info['latest']:g} on "
                 f"{time.strftime('%d %b', time.localtime(info['latest_at']))})")
        values['trend'][0].configure(text=skill_trend_text(info['trend']))
        low, high = info['band']
        values['band'][0].configure(text=f"{low:.0f} to {high:.0f}")
        values['matches'][0].configure(text=str(info['matches']))
        values['matches'][1].configure(text=f"Matches in the export, {info['afk_matches']} with the bot")
        label, color, explanation = SKILL_ADVICE[info['recommendation']]
        self.skill_chip.configure(text=f"  {label}  ", fg_color=color, text_color='white')
        self.skill_advice.configure(text=explanation)
        self.skill_chart.show(info['series'], info['averages'], info['band'])

    def refresh_history(self):
        rows = bot.load_history()
        self.history_totals = {}
        for row in rows:
            exe = row['game']
            self.history_totals[exe] = self.history_totals.get(exe, 0.0) + row['duration']
        self.history_games = {bot.GAME_NAMES.get(exe, exe): exe
                              for exe in sorted(set(bot.game_profiles()) | self.history_totals.keys())}
        self.history_filter.configure(values=["All games", *self.history_games])
        selected = self.history_games.get(self.history_filter.get())
        if selected:
            rows = [row for row in rows if row['game'] == selected]
        history_total = sum(row['duration'] for row in rows)
        self.hist_values['total'].configure(text=bot.format_duration(history_total))
        self.hist_values['count'].configure(text=str(len(rows)))
        self.hist_values['average'].configure(
            text=bot.format_duration(history_total / len(rows)) if rows else '–')
        for result in ('victory', 'defeat', 'tie'):
            self.hist_values[result].configure(text=str(sum(row['result'] == result for row in rows)))
        for child in self.history_list.winfo_children():
            child.destroy()
        if not rows:
            ctk.CTkLabel(self.history_list, text="No matches recorded yet. Finished matches show up here "
                                                 "(test runs aren't recorded).",
                         text_color=MUTED).grid(row=0, column=0, sticky='w', padx=16, pady=8)
        colors = {'victory': GOOD, 'defeat': DANGER, 'kicked': WARN}
        shown, self.history_page, pages, first, last = history_page(rows, self.history_page)
        self.history_prev.configure(state='normal' if self.history_page > 0 else 'disabled')
        self.history_next.configure(state='normal' if self.history_page < pages - 1 else 'disabled')
        self.history_position.configure(
            text=f"{first}–{last} of {len(rows)} (page {self.history_page + 1} of {pages})" if rows else "")
        for i, r in enumerate(shown):
            row = ctk.CTkFrame(self.history_list, fg_color=BG if i % 2 == 0 else 'transparent', corner_radius=8)
            row.grid(row=i, column=0, sticky='we', padx=4, pady=1)
            for c, weight in enumerate((3, 2, 2, 3)):
                row.grid_columnconfigure(c, weight=weight, uniform='cols')
            ctk.CTkLabel(row, text=r['date'], text_color=TEXT, anchor='w').grid(row=0, column=0, sticky='w', padx=12, pady=4)
            ctk.CTkLabel(row, text=bot.format_duration(r['duration']), text_color=TEXT, anchor='w',
                         font=ctk.CTkFont(MONO, 13)).grid(row=0, column=1, sticky='w', padx=12)
            ctk.CTkLabel(row, text=r['result'], text_color=colors.get(r['result'], MUTED), anchor='w',
                         font=ctk.CTkFont(FONT, 13, 'bold')).grid(row=0, column=2, sticky='w', padx=12)
            ctk.CTkLabel(row, text=bot.GAME_NAMES.get(r['game'], r['game']),
                         text_color=TEXT, anchor='w').grid(row=0, column=3, sticky='w', padx=12)

    def open_history(self):
        """Open the folder with afk.db, where the match history is kept."""
        folder = os.path.dirname(bot.local_db.DB_FILE)
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)
        except (AttributeError, OSError):
            print(f"Match history is in {bot.local_db.DB_FILE}.")

    def build_screens(self, tab):
        tab.grid_columnconfigure(0, weight=3, uniform='screens')
        tab.grid_columnconfigure(1, weight=2, uniform='screens')
        tab.grid_rowconfigure(0, weight=1)

        rules_card = card(tab)
        rules_card.grid(row=0, column=0, sticky='nswe', padx=(0, 6))
        rules_card.grid_columnconfigure(0, weight=1)
        rules_card.grid_rowconfigure(2, weight=1)
        top = ctk.CTkFrame(rules_card, fg_color='transparent')
        top.grid(row=0, column=0, sticky='we', padx=16, pady=(14, 0))
        top.grid_columnconfigure(0, weight=1)
        heading(top, "Known screens").grid(row=0, column=0, sticky='w')
        ctk.CTkButton(top, text="Reload", width=70, height=28, corner_radius=8, fg_color=NEUTRAL,
                      hover_color=NEUTRAL_HOVER, command=self.refresh_screens).grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(top, text="Edit rules", width=120, height=28, corner_radius=8, fg_color=ACCENT,
                      hover_color=ACCENT_HOVER, command=self.edit_rules).grid(row=0, column=2)
        ctk.CTkLabel(rules_card, text="When a menu is open, the bot reads the text on screen. A screen "
                                      "matches when all of its words are visible; the bot then clicks "
                                      "its button, or waits.", text_color=MUTED, justify='left',
                     anchor='w', wraplength=600, font=ctk.CTkFont(FONT, 12)).grid(
            row=1, column=0, sticky='we', padx=16, pady=(4, 8))
        self.screen_list = ctk.CTkScrollableFrame(rules_card, fg_color='transparent')
        self.screen_list.grid(row=2, column=0, sticky='nswe', padx=8, pady=(0, 8))
        self.screen_list.grid_columnconfigure(0, weight=1)
        self.never_label = ctk.CTkLabel(rules_card, text="", text_color='#fca5a5', justify='left', anchor='w',
                                        wraplength=600, font=ctk.CTkFont(FONT, 12))
        self.never_label.grid(row=3, column=0, sticky='we', padx=16, pady=(0, 14))

        read_card = card(tab)
        read_card.grid(row=0, column=1, sticky='nswe', padx=(6, 0))
        read_card.grid_columnconfigure(0, weight=1)
        read_card.grid_rowconfigure(3, weight=1)
        heading(read_card, "Check a screen").grid(row=0, column=0, sticky='w', padx=16, pady=(14, 0))
        ctk.CTkLabel(read_card, text="Open a screen in the game and press Read. After 3 seconds the bot "
                                     "reads the game window and shows what it sees and which rule matches.",
                     text_color=MUTED, justify='left', anchor='w', wraplength=380,
                     font=ctk.CTkFont(FONT, 12)).grid(row=1, column=0, sticky='we', padx=16, pady=(4, 8))
        self.read_btn = ctk.CTkButton(read_card, text="Read screen in 3s", height=36, corner_radius=8,
                                      fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self.read_screen)
        self.read_btn.grid(row=2, column=0, sticky='w', padx=16, pady=(0, 8))
        self.read_result = ctk.CTkTextbox(read_card, fg_color=BG, text_color='#c9ccd1', corner_radius=10,
                                          font=ctk.CTkFont(MONO, 12), wrap='word')
        self.read_result.grid(row=3, column=0, sticky='nswe', padx=12, pady=(0, 12))
        self.set_read_result("Nothing read yet.")

    def build_settings(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        box = card(tab)
        box.grid(row=0, column=0, sticky='nwe')
        box.grid_columnconfigure(0, weight=1)
        heading(box, "Settings").grid(row=0, column=0, columnspan=2, sticky='w', padx=20, pady=(16, 4))
        ctk.CTkLabel(box, text="Changes are saved right away and used the next time you press Start.",
                     text_color=MUTED, font=ctk.CTkFont(FONT, 12)).grid(
            row=1, column=0, columnspan=2, sticky='w', padx=20, pady=(0, 8))

        row = 2

        def setting(label, help_text, widget_factory):
            nonlocal row
            ctk.CTkLabel(box, text=label, text_color=TEXT, anchor='w',
                         font=ctk.CTkFont(FONT, 14, 'bold')).grid(row=row, column=0, sticky='w', padx=20, pady=(12, 0))
            ctk.CTkLabel(box, text=help_text, text_color=MUTED, anchor='w', justify='left', wraplength=640,
                         font=ctk.CTkFont(FONT, 12)).grid(row=row + 1, column=0, sticky='w', padx=20, pady=(0, 12))
            widget = widget_factory(box)
            widget.grid(row=row, column=1, rowspan=2, sticky='e', padx=20)
            ctk.CTkFrame(box, fg_color=CARD_BORDER, height=1).grid(row=row + 2, column=0, columnspan=2,
                                                                    sticky='we', padx=20)
            row += 3
            return widget

        def game_widget(parent):
            frame = ctk.CTkFrame(parent, fg_color='transparent')
            ctk.CTkEntry(frame, textvariable=self.game, width=220, height=34,
                         placeholder_text="Automatic").pack(side='left')
            self.detect_btn = ctk.CTkButton(frame, text="Detect", width=80, height=34, fg_color=NEUTRAL,
                                            hover_color=NEUTRAL_HOVER, command=self.detect_game)
            self.detect_btn.pack(side='left', padx=(8, 0))
            return frame

        def number(var):
            return lambda parent: ctk.CTkEntry(parent, textvariable=var, width=80, height=34, justify='center')

        def switch(var):
            return lambda parent: ctk.CTkSwitch(parent, text="", variable=var, progress_color=ACCENT)

        setting("Game", "Leave blank to detect a supported game when starting. Enter an executable "
                        "name to select it explicitly, or use Detect.", game_widget)
        setting("Start delay (seconds)", "Time to switch to the game after pressing Start.", number(self.delay))
        setting("Menu read interval (seconds)", "How often the screen is read while a menu stays open. "
                                                "It also reads right when a menu opens and after each click.",
                number(self.read_interval))
        admin = bot.is_admin()
        how = ("right-click AntiAFK.exe and choose Run as administrator" if updater.is_app_build() else
               "start the terminal as administrator and run python app.py from there")
        setting("Administrator", "Only needed if the game itself runs as administrator: Windows doesn't "
                                 f"let a normal program send input to it. Then {how}.",
                lambda parent: chip(parent, "Running as admin" if admin else "Not running as admin",
                                    '#14361f' if admin else NEUTRAL, GOOD if admin else MUTED))

        def version_widget(parent):
            frame = ctk.CTkFrame(parent, fg_color='transparent')
            self.version_label = ctk.CTkLabel(frame, text="", text_color=MUTED, font=ctk.CTkFont(FONT, 12))
            self.version_label.pack(side='left')
            if updater.is_app_build():
                self.check_btn = ctk.CTkButton(frame, text="Check for updates", width=140, height=34,
                                               fg_color=NEUTRAL, hover_color=NEUTRAL_HOVER,
                                               command=lambda: self.check_for_update(manual=True))
                self.check_btn.pack(side='left', padx=(10, 0))
            return frame

        if stats_client.available():
            setting("Share with the leaderboard",
                    "On by default. After each match, the result and the player names from its scoreboard "
                    "go to the public AntiAFK leaderboard, where you show up under a random name, not your "
                    "in-game name. Matches you played before, or while sharing was off, are sent too, in "
                    "batches. A scrambled ID of this PC is sent along. Turn it off to stop sharing.", self.share_widget)

        if updater.is_app_build():
            setting(f"Version {updater.VERSION}", "The app looks for a new version each time it starts and "
                                                  "downloads it in the background. Click \"Restart to update\" "
                                                  "at the top to install it. Updating keeps your settings "
                                                  "and match history.",
                    version_widget)
        else:
            setting("Version", "Running from source, so it doesn't update itself. Download the app from "
                               "the Releases page to get automatic updates.", version_widget)

    def share_widget(self, parent):
        frame = ctk.CTkFrame(parent, fg_color='transparent')
        top = ctk.CTkFrame(frame, fg_color='transparent')
        top.pack(anchor='e')
        ctk.CTkButton(top, text="Open leaderboard", width=130, height=30, fg_color=NEUTRAL,
                      hover_color=NEUTRAL_HOVER,
                      command=lambda: webbrowser.open(stats_client.leaderboard_url())).pack(side='left')
        ctk.CTkSwitch(top, text="", variable=self.share_stats, progress_color=ACCENT, width=46).pack(
            side='left', padx=(12, 0))
        self.share_status = ctk.CTkLabel(frame, text="", text_color=MUTED, font=ctk.CTkFont(FONT, 11))
        self.share_status.pack(anchor='e', pady=(4, 0))
        return frame

    def share_status_text(self):
        status = stats_client.status
        if not self.share_stats.get():
            return "Off"
        parts = []
        if status['display_name']:
            parts.append(f"You're {status['display_name']}")
        if status['queued']:
            parts.append(f"{status['queued']:,} match{'es' if status['queued'] != 1 else ''} waiting to send")
            estimate = stats_client.wait_estimate(status['queued'])  # only when it's more than one batch
            if estimate:
                parts.append(estimate)
        if status['state'] in ('registering', 'error') and status['message']:
            parts.append(status['message'])
        return ' · '.join(parts) or "Starting…"

    def share_toggled(self):
        on = self.share_stats.get()
        stats_client.set_enabled(on)  # off stops queuing and uploading right away
        save_sharing('share_stats', on)  # in afk.db: survives a new app folder
        self.save_settings()
        print("Sharing with the leaderboard is on." if on else "Sharing with the leaderboard is off.")

    def show_share_notice(self):
        """Tell the user once what is shared, since sharing is on by default. Returns once
        they closed it; only then does it count as shown."""
        messagebox.showinfo("Share with the leaderboard", SHARE_NOTICE)
        self.share_notice_shown = True
        save_sharing('share_notice_shown', True)
        save_sharing(PC_NOTICE, True)
        self.save_settings()

    def start_sharing_client(self):
        if not self.sharing_started:
            self.sharing_started = True
            stats_client.start()

    # -- actions -----------------------------------------------------------------
    @staticmethod
    def number(var, default, kind=float):
        try:
            return kind(var.get())
        except (tk.TclError, ValueError):
            return default

    def save_settings(self):
        game = self.game.get().strip()
        data = {'game': game, 'game_mode': 'manual' if game else 'automatic',
                'delay': max(0, self.number(self.delay, 5, int)),
                'read_interval': max(0.5, self.number(self.read_interval, 3.0)),
                # A copy of the choice in afk.db (load_sharing), which wins when both have it.
                'share_stats': bool(self.share_stats.get()),
                'share_notice_shown': bool(getattr(self, 'share_notice_shown', False))}
        try:
            write_settings(data)
        except OSError:
            pass
        return data

    def start_or_stop(self):
        if bot.is_started():
            self.stop()
        else:
            self.start()

    def start(self, dry_run=False):
        data = self.save_settings()
        bot.READ_INTERVAL = data['read_interval']
        self.tabs.set("Dashboard")
        threading.Thread(target=bot.start, daemon=True, kwargs=dict(
            game=data['game'], delay=data['delay'], dry_run=dry_run)).start()

    def stop(self):
        threading.Thread(target=bot.stop, daemon=True).start()

    def toggle_pause(self):
        if bot.started.is_set():
            bot.toggle_pause()

    def detect_game(self):
        print("Click on the game window within 3 seconds...")
        self.detect_btn.configure(text="Click game…", state='disabled')

        def later():
            exe, title = bot.foreground_window()
            value = exe or bot.game_from_title(title)
            if value and 'python' not in value.lower():
                self.root.after(0, self.game.set, value)
                print(f"Game set to {value}.")
            else:
                print("Couldn't tell which game that was; type its exe name instead.")
            self.root.after(0, lambda: self.detect_btn.configure(text="Detect", state='normal'))
        self.root.after(3000, lambda: threading.Thread(target=later, daemon=True).start())

    def screens_path(self):
        if bot.is_started() and bot.active_rules_file:
            return bot.active_rules_file
        game = self.game.get().strip()
        return bot.profile_path(game) if game else bot.RULES_FILE

    def refresh_screens(self):
        path = self.screens_path()
        self.displayed_rules_selection = self.rules_selection()
        rules = bot.load_rules(path) if path else {'screens': [], 'never_click_if_seen': []}
        for child in self.screen_list.winfo_children():
            child.destroy()
        if not rules['screens']:
            message = f"No screens in {os.path.basename(path)}." if path else "No profile for this game."
            ctk.CTkLabel(self.screen_list, text=message,
                         text_color=MUTED).grid(row=0, column=0, sticky='w', padx=8, pady=8)
        for i, screen in enumerate(rules['screens']):
            row = ctk.CTkFrame(self.screen_list, fg_color=BG, corner_radius=10)
            row.grid(row=i, column=0, sticky='we', pady=4, padx=4)
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(row, text=screen['name'], text_color=TEXT, anchor='w',
                         font=ctk.CTkFont(FONT, 14, 'bold')).grid(row=0, column=0, sticky='w', padx=14, pady=(10, 0))
            when = "during a match, " if screen['in_match'] else ""
            ctk.CTkLabel(row, text=f"{when}when it sees: " + "  +  ".join(screen['if_seen']), text_color=MUTED,
                         anchor='w', font=ctk.CTkFont(FONT, 12)).grid(row=1, column=0, sticky='w', padx=14, pady=(0, 10))
            if bot.screen_action(screen):
                c = chip(row, bot.screen_action(screen), '#1e3a5f')
            elif screen['in_match']:
                c = chip(row, "pause input", '#3b2f0b')
            else:
                c = chip(row, "wait", NEUTRAL_HOVER)
            c.grid(row=0, column=1, rowspan=2, padx=14)
        never = rules['never_click_if_seen']
        self.never_label.configure(text=("⛔ Never clicks while any of these is on screen: " + ", ".join(never))
                                   if never else "")

    def edit_rules(self):
        path = self.screens_path()
        if not path:
            print("No rules profile for the selected game.")
            return
        try:
            os.startfile(path)  # Windows: opens in the default editor
            print(f"Opened {os.path.basename(path)}. Restart the bot to apply rule changes.")
        except AttributeError:
            print(f"Edit {path} in a text editor, then restart the bot.")
        except OSError as e:
            print(f"Couldn't open {path}: {e}")

    def set_read_result(self, text):
        self.read_result.configure(state='normal')
        self.read_result.delete('1.0', 'end')
        self.read_result.insert('end', text)
        self.read_result.configure(state='disabled')

    def read_screen(self):
        if bot.is_started():
            self.set_read_result("Stop the bot first. During a test run the state shows what it sees.")
            return
        self.busy_reading = True
        self.read_btn.configure(text="Switch to the game…")
        self.set_read_result("Reading in 3 seconds. Switch to the game now.")
        game = self.game.get().strip()

        def run():
            try:
                time.sleep(3)
                path = bot.foreground_profile_path(game)
                read = bot.read_screen()
                if read is None:
                    result = "Couldn't capture the screen. Use borderless or windowed mode."
                else:
                    screen, danger = bot.classify(read, screen_rules=bot.load_rules(path)) if path else (None, None)
                    if not path:
                        verdict = "No rules profile for the foreground window."
                    elif danger:
                        verdict = f"⛔ '{danger}' is on screen: the bot never clicks here."
                    elif screen and screen['click']:
                        verdict = f"✔ Screen '{screen['name']}': clicks '{screen['click']}' at " \
                                  f"{bot.screen_click_target(read, screen)}."
                    elif screen and screen['press']:
                        verdict = f"✔ Screen '{screen['name']}': presses {screen['press'].upper()}."
                    elif screen:
                        verdict = f"✔ Screen '{screen['name']}': waits."
                    else:
                        verdict = "No rule matches. The bot sends nothing on this screen.\n" \
                                  "To add one, pick a few words below that are only on this screen."
                    words = "\n".join(f"  {text}" for text, *_ in read['items'])
                    profile = f"Profile: {os.path.basename(path)}\n" if path else ""
                    result = f"{profile}{verdict}\n\nText on screen:\n{words}"
            except Exception as e:
                result = f"Couldn't read the screen: {e}"
            self.root.after(0, self.set_read_result, result)
            self.root.after(0, lambda: self.read_btn.configure(text="Read screen in 3s"))
            self.busy_reading = False
        threading.Thread(target=run, daemon=True).start()

    def clear_log(self):
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')

    # -- updates -----------------------------------------------------------------
    def check_for_update(self, manual=False):
        if self.updates.state == updater.INSTALLING:
            return
        self.version_label.configure(text="Checking…")

        def run():
            try:
                found, problem = updater.check(), None
            except Exception as e:  # anything: "Checking…" must never stay
                found, problem = None, e
            self.root.after(0, self.update_checked, found, problem, manual)
        threading.Thread(target=run, daemon=True).start()

    def update_checked(self, found, problem, manual):
        if problem:
            self.version_label.configure(text="Couldn't check")
            print(f"Couldn't check for updates: {updater.problem_text(problem)}")
            if manual:
                messagebox.showwarning("Anti-AFK", f"Couldn't check for updates. Is the internet working?\n\n"
                                                   f"({updater.problem_text(problem)})")
        elif found:
            if self.updates.found(found):
                print(f"A new version ({found['version']}) is available."
                      + ("" if self.updates.should_download() else " Click \"Update\" at the top to install it."))
            if self.updates.should_download():
                self.download_update()
            self.show_update()
            if manual:
                self.offer_update_after_check()
        else:
            self.version_label.configure(text="Up to date")
            if manual:
                messagebox.showinfo("Anti-AFK", f"You have the newest version ({updater.VERSION}).")

    def show_update(self):
        """Show the update chip and the Settings line for where the update is."""
        text = self.updates.chip_text()
        if not text:
            self.update_chip.pack_forget()
            return
        if self.update_chip.cget('text') != f"  {text}  ":
            self.update_chip.configure(text=f"  {text}  ")
        if not self.update_chip.winfo_manager():
            self.update_chip.pack(side='left', padx=4)
        self.version_label.configure(text=self.updates.status_text())

    def offer_update_after_check(self):
        """After "Check for updates" found a version: ask whether to update now."""
        version, running = self.updates.update['version'], bot.is_started()
        if self.updates.state == updater.READY:
            question = f"Version {version} is downloaded (you have {updater.VERSION}).\n\nRestart now to update?"
        elif self.updates.state in (updater.AVAILABLE, updater.DOWNLOADING):
            question = (f"Version {version} is available (you have {updater.VERSION}).\n\nUpdate now? It "
                        "downloads first; the app then closes and opens again by itself.")
        else:
            return
        question += (" The bot stops when it installs." if running else "") + " Your settings and match history are kept."
        if messagebox.askyesno("Update Anti-AFK", question):
            self.start_install(may_stop_bot=running)

    def offer_update(self):
        """A click on the update chip: update now (or as soon as it's downloaded). Asks first
        only when the bot is running, since installing stops it."""
        if not self.updates.can_update():
            return
        running = bot.is_started()
        if self.updates.needs_confirmation(running):
            if not messagebox.askyesno("Update Anti-AFK",
                                       f"The bot is running. Stop it and update to {self.updates.update['version']}?"
                                       "\n\nIt keeps running until the update is downloaded. The app then closes "
                                       "and opens again by itself in a few seconds. Your settings and match "
                                       "history are kept."):
                return
        self.start_install(may_stop_bot=running)

    def start_install(self, may_stop_bot=False):
        """Update now, or as soon as the download is done. may_stop_bot: the user agreed to stop
        the running bot for it. The bot keeps running until the update actually installs, so a
        download that fails doesn't leave it stopped."""
        if not self.updates.can_update():
            return
        self.update_may_stop_bot = may_stop_bot
        action = self.updates.request_install()
        if action == 'install':
            self.install_update()
        elif action == 'download':
            self.download_update()
        elif self.updates.state == updater.DOWNLOADING:
            print(f"Version {self.updates.update['version']} installs as soon as it's downloaded.")
        self.show_update()

    def download_update(self):
        """Download the update in the background (one download at a time)."""
        if not self.updates.start_download():
            return
        update = self.updates.update
        print(f"Downloading version {update['version']} in the background...")

        def progress(fraction):
            self.root.after(0, self.update_progress, fraction)

        def run():
            try:
                work, problem = updater.download(update, progress), None
            except Exception as e:  # anything: the chip must never stay on "Downloading…"
                work, problem = None, e
            self.root.after(0, self.update_downloaded, work, problem)
        threading.Thread(target=run, daemon=True).start()
        self.show_update()

    def update_progress(self, fraction):
        self.updates.progress(fraction)
        self.show_update()

    def update_downloaded(self, work, problem):
        version = self.updates.update['version']
        if problem:
            asked = self.updates.download_failed()
            self.show_update()
            problem = updater.problem_text(problem)
            print(f"Couldn't download the update: {problem}")
            if asked:  # a download the app started by itself fails quietly: the chip retries
                messagebox.showerror("Anti-AFK", f"The update didn't work:\n{problem}\n\nTry again "
                                                 f"later. If it keeps happening, {updater.HELP}.")
            return
        # Install now only if the user asked, and the bot isn't running or they agreed to stop it.
        running = bot.is_started() and not getattr(self, 'update_may_stop_bot', False)
        if self.updates.download_done(work, bot_running=running):
            self.install_update()
        else:
            print(f"Version {version} is downloaded. Click \"Restart to update\" at the top to install it.")
        self.show_update()

    def install_update(self):
        """Start the swap script and close; the new version opens by itself. Only reached after
        the user asked to update (and agreed to stop the bot if it runs)."""
        if bot.is_started():
            bot.stop()
        try:
            updater.apply(self.updates.work)
        except Exception as e:  # anything: the chip must never stay on "Updating…"
            # Back to "Restart to update", or to "Update to" when the download is gone.
            self.updates.install_failed(download_kept=updater.downloaded(self.updates.update) is not None)
            self.show_update()
            problem = updater.problem_text(e)
            print(f"Couldn't update: {problem}")
            messagebox.showerror("Anti-AFK", f"The update didn't work:\n{problem}\n\nTry again later. "
                                             f"If it keeps happening, {updater.HELP}.")
            return
        print("Installing the update. The app reopens in a few seconds.")
        self.show_update()
        self.root.after(800, self.on_close)

    def on_close(self):
        self.save_settings()
        bot.stop()
        if getattr(self, 'sharing_started', False):
            stats_client.shutdown()  # a last 'stopped' heartbeat, at most ~2 s
        self.hotkeys.stop()
        self.root.destroy()

    # -- refresh -----------------------------------------------------------------
    @staticmethod
    def log_tag(line):
        if 'PLAYING' in line and line.startswith('['):
            return 'playing'
        if line.startswith('['):
            return 'state'
        if 'click' in line.lower():
            return 'click'
        if any(w in line for w in ('Warning', "Can't", "Couldn't", 'Not running', 'crashed', 'Tip')):
            return 'warn'
        return 'muted'

    def flush_log(self):
        chunks = []
        while not self.log_queue.empty():
            chunks.append(self.log_queue.get_nowait())
        if not chunks:
            return
        self.log.configure(state='normal')
        for line in ''.join(chunks).splitlines(keepends=True):
            self.log.insert('end', line, self.log_tag(line))
        self.log.see('end')
        self.log.configure(state='disabled')

    def update_stats(self, running):
        s = bot.stats
        if s['last_match'] is not self.seen_last_match:  # a match just ended: reload history
            self.seen_last_match = s['last_match']
            self.refresh_history()
        current = time.time() - bot.match['start'] if bot.match['start'] else 0.0
        if running and s['started'] is not None:
            self.run_seconds = time.monotonic() - s['started']
        last = s['last_match']
        game = bot.active_game or self.configured_game()
        values = {'running': bot.format_duration(self.run_seconds) if s['started'] else '–',
                  'match_time': bot.format_duration(s['match_time'] + current),
                  'total': bot.format_duration(self.history_totals.get(game, 0) + current) if game else '–',
                  'matches': str(s['matches']),
                  'last': f"{bot.format_duration(last[1])} · {last[0]}" if last else '–',
                  'kicks': str(s['kicks'])}
        for key, value in values.items():
            self.stat_values[key].configure(text=value)

    def rules_selection(self):
        return self.game.get(), bot.active_rules_file if bot.is_started() else None

    def configured_game(self):
        game = self.game.get().strip().lower()
        return game.removesuffix('.exe') + '.exe' if game else None

    def poll(self):
        if self.rules_selection() != self.displayed_rules_selection:
            self.refresh_screens()
        self.flush_log()

        # A crash or F9 sets stop_event; finish stopping cleanly.
        running = bot.is_started()
        if bot.stop_event.is_set() and running and not self.stopping:
            self.stopping = True
            self.stop()
        elif not running:
            self.stopping = False

        name, detail, lasted = bot.current_state()
        color, explanation = STATE_STYLE.get(name, ('#52525b', ''))
        if bot.DRY_RUN and running and name == bot.PLAYING:
            explanation = "In a match (test run: sending nothing)"
        self.dot.configure(text_color=color)
        self.state_label.configure(text=name.title(), text_color=color if name != bot.STOPPED else TEXT)
        self.detail_label.configure(text=detail or explanation)
        self.timer_label.configure(text=bot.format_duration(lasted) if name != bot.STOPPED else '')
        if bot.DRY_RUN and running:
            self.test_badge.grid(row=2, column=1, columnspan=2, sticky='w', pady=(2, 0))
        else:
            self.test_badge.grid_remove()
        self.root.title(f"Anti-AFK · {name.title()}")
        game = bot.active_game or self.configured_game()
        self.flow.show(name, detail, color, game)
        self.update_stats(running)

        if running and bot.active_game:
            game_status = f"{bot.GAME_NAMES.get(game, game)} · Detected"
        elif game and not running:
            game_status = bot.GAME_NAMES.get(game, game)
        else:
            game_status = "Waiting for game" if running else "Automatic game detection"
        self.game_chip.configure(text=game_status)
        if not self.game_chip.winfo_manager():
            self.game_chip.pack(side='left', padx=4)

        # Buttons.
        if running:
            self.main_btn.configure(text="■  Stop", fg_color=DANGER, hover_color=DANGER_HOVER,
                                    state='normal' if not self.stopping else 'disabled')
        else:
            self.main_btn.configure(text="▶  Start", fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                    state='disabled' if self.busy_reading else 'normal')
        self.test_btn.configure(state='normal' if not running and not self.busy_reading else 'disabled')
        paused = not bot.running.is_set()
        self.pause_btn.configure(state='normal' if running and bot.started.is_set() else 'disabled',
                                 text="▶  Resume" if paused else "❚❚  Pause")
        self.read_btn.configure(state='disabled' if running or self.busy_reading else 'normal')
        if hasattr(self, 'share_status'):
            text = self.share_status_text()
            if self.share_status.cget('text') != text:
                self.share_status.configure(text=text)
        self.root.after(200, self.poll)


def check_local_data():
    """Part of the self-test: the leaderboard and skill modules load, a SQLite database works
    (in a temporary folder, never the user's data) and the leaderboard server is set. No network."""
    import tempfile
    import local_db
    import skill_import  # noqa: F401  (the Skill rating page)
    if not stats_client.available():
        raise SystemExit("No leaderboard server is configured (stats_client.DEFAULT_SERVER_URL).")
    previous = local_db.DB_FILE
    with tempfile.TemporaryDirectory() as folder:
        local_db.DB_FILE = os.path.join(folder, 'afk.db')
        try:
            match_id = local_db.add_match('cod.exe', 1700000000.0, 600, 'victory')
            row = local_db.get_match(match_id)
            if not row or (row['game'], row['duration_s'], row['result']) != ('cod.exe', 600, 'victory'):
                raise SystemExit(f"The local database didn't return the match it stored: {row}")
        finally:
            local_db.DB_FILE = previous


def self_test():
    """Checks the built app can load everything it needs (used by the release build)."""
    from PIL import Image, ImageDraw
    if updater.is_app_build():
        updater.restore_bo6_profile(bot.PROFILES_DIR)
    problem = bot.text_recognition_problem()
    if problem:
        raise SystemExit(problem)
    image = Image.new('RGB', (320, 80), 'white')
    ImageDraw.Draw(image).text((20, 30), "QUICK PLAY", fill='black')
    bot.ocr(image)  # loads the text recognition models; the result itself doesn't matter
    rules = bot.load_rules()
    if not rules['screens']:
        raise SystemExit(f"No screens loaded from {bot.RULES_FILE}")
    bo6_profile = bot.profile_path('cod24-cod.exe')
    if not bo6_profile or not bot.load_rules(bo6_profile)['screens']:
        raise SystemExit("Black Ops 6 rules profile is missing or empty.")
    check_local_data()
    updater.check_signing()
    import net
    if net.bundled_certificates() < 50:  # Mozilla's list has over 100: the file must be in the build
        raise SystemExit("The bundled root certificates (certifi) are missing from the build.")
    root = ctk.CTk()  # the window toolkit and its theme files load
    icon = os.path.join(getattr(sys, '_MEIPASS', HERE), 'assets', 'icon.ico')
    root.iconbitmap(icon)
    root.destroy()
    print(f"Self-test OK: version {updater.VERSION}, {len(rules['screens'])} screens")


SINGLE_INSTANCE = 'Local\\AntiAFK-single-instance'
_instance = None  # the mutex handle, held while the app runs


def single_instance(name=SINGLE_INSTANCE):
    """Claim the Windows named mutex that marks a running Anti-AFK. Returns its handle, or
    None if another Anti-AFK already has it. Two copies would both send input to the game
    and could each register their own leaderboard identity. Off Windows there's no guard."""
    try:
        import ctypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    except (ImportError, AttributeError, OSError):
        return True
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, name)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: another copy holds it
        if handle:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
        return None
    return handle or True


def release_single_instance(handle):
    if handle and handle is not True:
        import ctypes
        ctypes.WinDLL('kernel32').CloseHandle(ctypes.c_void_p(handle))


def main():
    global _instance
    if '--self-test' in sys.argv:  # writes self-test.log next to the app, since the exe has no console
        with open(os.path.join(HERE, 'self-test.log'), 'w') as log:
            sys.stdout = sys.stderr = log
            try:
                self_test()
            except BaseException:
                import traceback
                traceback.print_exc()
                raise SystemExit(1)
        return
    _instance = single_instance()
    if _instance is None:
        notice = tk.Tk()
        notice.withdraw()
        messagebox.showinfo("Anti-AFK", "Anti-AFK is already running. Use the window that's open "
                                        "(it may be minimized or behind other windows).")
        notice.destroy()
        return
    ctk.set_appearance_mode('dark')
    ctk.set_default_color_theme('blue')
    root = ctk.CTk()
    # The window icon; in AntiAFK.exe it's bundled inside the app (sys._MEIPASS).
    icon = os.path.join(getattr(sys, '_MEIPASS', HERE), 'assets', 'icon.ico')
    if os.path.exists(icon):
        try:
            root.iconbitmap(icon)
        except tk.TclError:
            pass
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
