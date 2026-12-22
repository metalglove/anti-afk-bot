"""Anti-AFK input bot: the engine behind app.py (AntiAFK.exe).

Hotkeys (work while the game has focus):
    F8  pause / resume (releases all held keys while paused)
    F9  stop (releases all held keys)

Menu safety: input pauses whenever the game looks like it is in a menu (the
mouse cursor is showing), so the bot can't click around the store.

Known screens: while a menu is open, the bot reads the text on screen and
looks it up in rules.json, e.g. "KICKED FOR INACTIVITY" -> click "EXIT".
Unknown menus, and any screen showing STORE, PURCHASE etc., stay paused.
The app's Read screen button prints the text it reads, to help add rules.
"""
import collections
import difflib
import json
import math
import os
import random
import re
import sys
import threading
import time
import traceback

import pydirectinput
from pynput.keyboard import Controller, Key, Listener

import local_db
import stats_client

# Where rules.json and afk.db live: next to this script, or next to AntiAFK.exe in the
# downloaded app (there __file__ points inside its _internal folder).
APP_DIR = os.path.dirname(sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(__file__))

# The mouse-corner failsafe misfires in games that lock the cursor; F9 replaces it.
pydirectinput.FAILSAFE = False

# Use real pixel coordinates, so window rectangles and cursor positions agree on
# scaled displays (e.g. 125% / 150% in Windows display settings).
try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
except (ImportError, AttributeError, OSError):
    pass

# never stand still longer than this many seconds (--max-still).
# Keep it well below the game's AFK-kick timer.
MAX_STILL = 10

# always fire at least once within this many seconds.
MAX_NO_SHOT = 20

# multiplier for how far the view turns (--look-scale). Raise it if
# turning looks sluggish at your in-game sensitivity, lower it if it spins.
LOOK_SCALE = 3.0

# set to True if the camera doesn't turn in-game (sends raw
# relative mouse input instead of moving the cursor position).
MOUSE_RELATIVE = False

PAUSE_KEY = Key.f8
STOP_KEY = Key.f9

stop_event = threading.Event()
running = threading.Event()  # set = active, cleared = paused
running.set()
focused = threading.Event()  # set = the session's game window is in front
focused.set()
game_hwnd = None  # the game's window handle while it is focused
focus_changed_at = 0.0
no_menu = threading.Event()  # set = the state machine says PLAYING (normal input allowed)
no_menu.set()

MENU_RESUME_AFTER = 1.5  # seconds the menu must be gone before input resumes

kb = Controller()


# --------------------------------------------------------------------------- #
# Input helpers
# --------------------------------------------------------------------------- #
def is_active(menu_ok=False):
    """True if input may go out now. menu_ok=True also allows it while a menu is open."""
    return (running.is_set() and focused.is_set() and (menu_ok or no_menu.is_set())
            and not stop_event.is_set())


# --------------------------------------------------------------------------- #
# Game focus detection (Windows)
# --------------------------------------------------------------------------- #
def foreground_window():
    """Return (exe name, window title) of the focused window; exe is '' if unavailable."""
    from ctypes import WinDLL, byref, create_unicode_buffer, wintypes

    # Private handles: don't change the shared windll objects pydirectinput uses.
    user32, kernel32 = WinDLL('user32'), WinDLL('kernel32')
    user32.GetForegroundWindow.restype = wintypes.HWND
    kernel32.OpenProcess.restype = wintypes.HANDLE

    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return '', ''

    title = create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, len(title))

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, byref(pid))
    exe = ''
    handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if handle:
        try:
            path = create_unicode_buffer(1024)
            size = wintypes.DWORD(len(path))
            if kernel32.QueryFullProcessImageNameW(handle, 0, path, byref(size)):
                exe = path.value.rsplit('\\', 1)[-1]
        finally:
            kernel32.CloseHandle(handle)
    # Some games pad their title with zero-width spaces; strip them so it can be matched.
    clean_title = ''.join(c for c in title.value if c not in '​‌‍﻿')
    return exe, clean_title


def is_admin():
    """True if this process runs elevated (as administrator)."""
    try:
        from ctypes import windll
        return bool(windll.shell32.IsUserAnAdmin())
    except (ImportError, AttributeError, OSError):
        return True  # not Windows / can't tell: don't warn


def game_is_focused(game, window=None):
    """True if the focused window belongs to `game`.

    Matches the exe name. Only when Windows won't give the exe (some protected
    games) does it fall back to the window title, because another window's title
    can mention the game's executable.
    """
    exe, title = foreground_window() if window is None else window
    game = game.lower()
    if exe:
        return exe.lower() == game or exe.lower() == game + '.exe'
    return game_from_title(title) == game.removesuffix('.exe') + '.exe'


def game_from_title(title):
    title = title.translate(str.maketrans('', '', '®™')).strip().casefold()
    return GAME_WINDOW_TITLES.get(title)


# The game window must be high enough to read the text in it. Below MIN_WINDOW_HEIGHT a
# session doesn't start; below NAMES_WINDOW_HEIGHT player names are misread too often, so
# they aren't sent. A window made smaller later doesn't stop the bot: that would get the
# player kicked for inactivity.
MIN_WINDOW_HEIGHT = 720
NAMES_WINDOW_HEIGHT = stats_client.NAMES_WINDOW_HEIGHT
WINDOW_SETTLE = 2    # seconds a size must last to count (games resize while they load)
WINDOW_REFUSE = 10   # seconds a too small window gets before the start is refused


class GameWindow:
    """The size of the session's game window."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.hwnd = None
        self.size = None        # (width, height) that lasted WINDOW_SETTLE
        self.accepted = False   # it was high enough to start
        self._seen = None       # (hwnd, size) seen last
        self._since = 0.0

    def update(self, hwnd, size, now):
        """Note the size of the game window in front. Returns 'ok', 'wait' (too small to
        start, may still change) or 'refuse'."""
        if size is None:
            return 'ok'  # never keep anyone from playing because the size can't be read
        if self._seen != (hwnd, size):
            self._seen, self._since = (hwnd, size), now
        lasted = now - self._since
        if lasted >= WINDOW_SETTLE:
            self.hwnd, self.size = hwnd, size
        if size[1] >= MIN_WINDOW_HEIGHT:
            self.accepted = True
        if self.accepted:
            return 'ok'
        return 'refuse' if lasted >= WINDOW_REFUSE else 'wait'

    def check_again(self):
        """After a stop: the window may have been made bigger, or closed."""
        if self.hwnd is None:
            return
        if not _user32().IsWindow(self.hwnd):
            self.hwnd = self.size = None
        else:
            self.size = client_size(self.hwnd) or self.size
            self.accepted = False  # the next start looks at it again

    def notice(self):
        """What to tell the user about the size, or ''."""
        if self.size is None or self.size[1] >= NAMES_WINDOW_HEIGHT:
            return ''
        if self.size[1] < MIN_WINDOW_HEIGHT and not self.accepted:
            return "Your game window is too small. Make it bigger to start (at least 1280 x 720)."
        return "Make your game window bigger for best results (at least 1600 x 900)."


game_window = GameWindow()


def window_notice():
    """The message about the game window's size for the main screen, or ''."""
    if not is_started():
        game_window.check_again()
    return game_window.notice()


def client_size(hwnd):
    """(width, height) of a window's client area; None when it has none (minimized)."""
    from ctypes import byref, wintypes
    rect = wintypes.RECT()
    if hwnd and _user32().GetClientRect(hwnd, byref(rect)) and rect.right > 0 and rect.bottom > 0:
        return rect.right, rect.bottom
    return None


def watch_focus(game):
    """Pick the session's game from the foreground window and then watch its focus."""
    global game_hwnd, focus_changed_at, rules, active_rules_file, active_game
    profiles = game_profiles()
    selected = None
    while not stop_event.is_set():
        user32 = _user32()
        hwnd = user32.GetForegroundWindow()
        window = foreground_window()
        if not selected:
            candidate = game or window[0].lower() or game_from_title(window[1]) or ''
            path = profile_path(candidate, profiles)
            if path and game_is_focused(candidate, window) and hwnd == user32.GetForegroundWindow():
                data = load_rules(path)
                if data['screens']:
                    selected = candidate
                    active_game = candidate.lower().removesuffix('.exe') + '.exe'
                    rules, active_rules_file = data, path
                    print(f"Detected {candidate}: {len(data['screens'])} screens from {os.path.basename(path)}.")
                else:
                    print(f"No screens configured for {candidate}. Input stays paused.")
                    profiles = {exe: file for exe, file in profiles.items() if file != path}
        if selected and hwnd and hwnd == user32.GetForegroundWindow() and game_is_focused(selected, window):
            verdict = game_window.update(hwnd, client_size(hwnd), time.monotonic())
            size = game_window.size
            if size and match['start'] is not None and (match.get('window') is None or size[1] < match['window'][1]):
                match['window'] = size  # the smallest during the match: its names were read that small
            if verdict != 'ok' and not DRY_RUN:  # a test run sends nothing, so any size will do
                if verdict == 'refuse':
                    print(f"Not started: the game window is {size[0]} x {size[1]}. {game_window.notice()}")
                    stop_event.set()
                stop_event.wait(0.25)
                continue
            if game_hwnd != hwnd:
                no_menu.clear()
                focus_changed_at = time.monotonic()
            game_hwnd = hwnd
            focused.set()
        elif focused.is_set():
            focused.clear()
            no_menu.clear()
            game_hwnd = None
            inputs.release_all()
        stop_event.wait(0.25)


# --------------------------------------------------------------------------- #
# Keeping the mouse inside the game window (Windows)
# --------------------------------------------------------------------------- #
EDGE_MARGIN = 8  # pixels kept clear of the window edges

_user32_cache = None


def _user32():
    """A private user32 handle. Setting argtypes on the shared ctypes.windll.user32
    would break pydirectinput, which calls the same functions with its own types."""
    global _user32_cache
    if _user32_cache is None:
        from ctypes import POINTER, WinDLL, wintypes
        u = WinDLL('user32')
        u.GetForegroundWindow.restype = wintypes.HWND
        u.IsWindow.argtypes = [wintypes.HWND]
        u.GetClientRect.argtypes = [wintypes.HWND, POINTER(wintypes.RECT)]
        u.ClientToScreen.argtypes = [wintypes.HWND, POINTER(wintypes.POINT)]
        u.GetCursorPos.argtypes = [POINTER(wintypes.POINT)]
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.WindowFromPoint.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetCursorInfo.argtypes = [POINTER(CURSORINFO)]
        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        _user32_cache = u
    return _user32_cache


def window_client_rect(hwnd=None):
    """(left, top, width, height) on screen of a window's client area (default: the
    game window, else the focused window), or of the primary screen if unknown."""
    from ctypes import byref, wintypes
    u = _user32()
    hwnd = hwnd or game_hwnd or u.GetForegroundWindow()
    rect = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    if hwnd and u.GetClientRect(hwnd, byref(rect)) and u.ClientToScreen(hwnd, byref(origin)) \
            and rect.right > 0 and rect.bottom > 0:
        return origin.x, origin.y, rect.right, rect.bottom
    return 0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1)  # SM_CXSCREEN, SM_CYSCREEN


def game_area():
    """Screen rectangle (left, top, right, bottom) of the game's client area, inset
    by EDGE_MARGIN, or None if unknown."""
    from ctypes import byref, wintypes
    hwnd = game_hwnd
    if not hwnd:
        return None
    u = _user32()
    rect = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    if not u.GetClientRect(hwnd, byref(rect)) or not u.ClientToScreen(hwnd, byref(origin)):
        return None
    left, top = origin.x + EDGE_MARGIN, origin.y + EDGE_MARGIN
    right = origin.x + rect.right - 1 - EDGE_MARGIN
    bottom = origin.y + rect.bottom - 1 - EDGE_MARGIN
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


try:
    from ctypes import Structure, wintypes as _wt

    class CURSORINFO(Structure):
        _fields_ = [('cbSize', _wt.DWORD), ('flags', _wt.DWORD),
                    ('hCursor', _wt.HANDLE), ('ptScreenPos', _wt.POINT)]
except (ImportError, ValueError):  # wintypes is Windows-only on some Pythons
    CURSORINFO = None


def cursor_pos():
    from ctypes import byref, wintypes
    point = wintypes.POINT()
    _user32().GetCursorPos(byref(point))
    return point


def move_menu_cursor(user32, x, y):
    """Move to an OCR target using physical coordinates across all monitors."""
    from ctypes import byref, sizeof

    left, top, width, height = (user32.GetSystemMetrics(index) for index in (76, 77, 78, 79))
    if not (left <= x < left + width and top <= y < top + height):
        return False
    # SendInput maps 16-bit coordinates onto the virtual desktop. Aim at the middle of the pixel.
    absolute_x = (2 * (x - left) + 1) * 32768 // width
    absolute_y = (2 * (y - top) + 1) * 32768 // height
    move, virtual_desktop, absolute = 0x0001, 0x4000, 0x8000
    event = pydirectinput.Input_I()
    event.mi = pydirectinput.MouseInput(absolute_x, absolute_y, 0, move | virtual_desktop | absolute, 0, None)
    value = pydirectinput.Input(0, event)
    return user32.SendInput(1, byref(value), sizeof(value)) == 1


def cursor_in_game():
    """True if a click now would land on the game window."""
    if not game_hwnd:
        return False
    area = game_area()
    if area is None:
        return False
    point = cursor_pos()
    left, top, right, bottom = area
    if not (left <= point.x <= right and top <= point.y <= bottom):
        return False
    # Also make sure no other window (overlay, always-on-top app) covers that spot.
    u = _user32()
    under = u.WindowFromPoint(point)
    return bool(under) and u.GetAncestor(under, 2) == game_hwnd  # 2 = GA_ROOT


def clamp_to_game(dx, dy):
    """Shrink a cursor move so it ends inside the game window."""
    if MOUSE_RELATIVE or not game_hwnd:
        return dx, dy  # raw relative input doesn't move the cursor
    area = game_area()
    if area is None:
        return dx, dy
    left, top, right, bottom = area
    point = cursor_pos()
    x = min(max(point.x + dx, left), right)
    y = min(max(point.y + dy, top), bottom)
    return x - point.x, y - point.y


# --------------------------------------------------------------------------- #
# Menu detection (Windows)
# --------------------------------------------------------------------------- #
# In first-person games the mouse cursor is hidden while you play and shown in
# menus, the lobby and the store. So "cursor showing" is a good sign we must not
# click or press anything. Games that draw their own menu cursor (and keep the
# Windows one hidden) aren't caught by this; their rules can use OCR instead
# ("ocr_menus" in the profile).
def cursor_showing():
    """True if Windows is showing the mouse cursor."""
    from ctypes import byref, sizeof
    info = CURSORINFO()
    info.cbSize = sizeof(CURSORINFO)
    if not _user32().GetCursorInfo(byref(info)):
        return False
    return bool(info.flags & 1) and bool(info.hCursor)  # 1 = CURSOR_SHOWING


def menu_reason():
    """Why the game looks like it's in a menu, or '' if it looks like gameplay."""
    if cursor_showing():
        return "mouse cursor is showing"
    return ''


# --------------------------------------------------------------------------- #
# Reading the screen (which menu is open?)
# --------------------------------------------------------------------------- #
# While a menu is open, a background thread screenshots the game window and reads
# the text on it (OCR): right when the menu opens, right after each click, and
# every READ_INTERVAL seconds in between. Nothing is read during a match. rules.json then says what each
# screen is and what to click, by the words on it, e.g.
#   {"name": "kicked", "if_seen": ["KICKED FOR INACTIVITY"], "click": "EXIT"}
# Nothing is clicked while any "never_click_if_seen" word (STORE, PURCHASE...)
# is on screen, except on a "modal": true dialog (the kick notice), whose button is in
# front of whatever store tiles the menu behind it shows. Rules with "in_match": true
# are also checked during a match (every MATCH_READ_INTERVAL s, no cursor needed) and
# pause input while they match,
# e.g. the VICTORY / DEFEAT banner at the end of a match. No per-resolution setup: the words are found wherever they are.
RULES_FILE = os.path.join(APP_DIR, 'rules.json')
PROFILES_DIR = os.path.join(APP_DIR, 'profiles')
DEFAULT_GAME = 'cod.exe'
active_rules_file = None
active_game = None
GAME_NAMES = {'cod.exe': 'MW4', 'cod24-cod.exe': 'Black Ops 6'}
GAME_WINDOW_TITLES = {'call of duty: black ops 6': 'cod24-cod.exe', 'black ops 6': 'cod24-cod.exe'}
READ_INTERVAL = 3.0               # seconds between screen reads while a menu stays open
READ_AFTER_CLICK = 0.8            # seconds after a click before reading the new screen
MATCH_READ_INTERVAL = 5.0         # seconds between reads during a match, only if a rule has
                                  # "in_match": true (e.g. VICTORY / DEFEAT banners)
SCREEN_CLICK_DELAY = (1.0, 2.5)   # seconds to "read" a screen before clicking it
SCREEN_CLICK_COOLDOWN = 4.0       # seconds before clicking the same screen again
OCR_MIN_CONFIDENCE = 0.5

rules = {'screens': [], 'never_click_if_seen': []}


def grab(box):
    """Screenshot of a screen rectangle (left, top, right, bottom), or None."""
    try:
        from PIL import ImageGrab
        return ImageGrab.grab(bbox=tuple(box), all_screens=True).convert('RGB')
    except Exception:  # Pillow missing, or the screen can't be read (exclusive fullscreen)
        return None


def game_profiles():
    """Map executable names to their rules files."""
    profiles = {}
    try:
        with os.scandir(PROFILES_DIR) as files:
            profiles = {entry.name[:-5].lower(): entry.path for entry in files
                        if entry.name.lower().endswith('.exe.json') and entry.is_file()}
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"Warning: can't read game profiles ({e}).")
    profiles[DEFAULT_GAME] = RULES_FILE
    return profiles


def profile_path(game, profiles=None):
    profiles = game_profiles() if profiles is None else profiles
    game = game.strip().lower()
    return profiles.get(game) or profiles.get(game + '.exe')


def load_rules(path=None):
    """Load a game's rules or return empty rules if the file can't be read."""
    if path is None:
        path = RULES_FILE
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        data.setdefault('screens', [])
        data.setdefault('never_click_if_seen', [])
        for screen in data['screens']:
            name = screen['name']
            if path == RULES_FILE:
                screen.setdefault('match_result', MATCH_END_SCREENS.get(name))
                screen.setdefault('pre_match', name in PRE_MATCH_SCREENS)
            screen.setdefault('click', None)
            screen.setdefault('press', None)  # a key to press instead, e.g. "ESC"
            if screen['press']:
                screen['press'] = str(screen['press']).lower()
            screen['in_match'] = bool(screen.get('in_match', False))
            if screen['in_match']:
                screen['click'] = screen['press'] = None  # in-match rules only pause input
            screen['if_seen'] = list(screen.get('if_seen', []))
        return data
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as e:
        print(f"Warning: can't read {os.path.basename(path)} ({e}); no screens will be clicked.")
        return {'screens': [], 'never_click_if_seen': []}


def phrase_pattern(phrase):
    """Regex for a phrase that also matches when OCR drops the spaces ('QUICKPLAY')."""
    words = [re.escape(w) for w in phrase.split()]
    return re.compile(r'(?<![A-Z0-9])' + r'\s*'.join(words) + r'(?![A-Z0-9])', re.IGNORECASE)


def _letters(text):
    return re.sub(r'[^A-Z0-9]', '', text.upper())


def seen(read, phrase):
    """True if `phrase` is on screen. Also accepts an item that is a near miss of the
    whole phrase, since OCR sometimes drops or swaps a letter ('VICTORY' -> '/CTORY')."""
    if phrase_pattern(phrase).search(read['text']):
        return True
    want = _letters(phrase)
    if len(want) < 5:
        return False
    return any(difflib.SequenceMatcher(None, want, _letters(text)).ratio() >= 0.82
               for text, *_ in read['items'])


SUPPORTED_PYTHON = ((3, 11), (3, 14))  # what onnxruntime (used for text recognition) has builds for


def text_recognition_problem():
    """Why text recognition can't run here, or '' if it can."""
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return ''
    except ImportError:
        low, high = SUPPORTED_PYTHON
        have = "%d.%d" % tuple(sys.version_info[:2])
        hint = (f" Python {have} isn't supported yet: install Python {low[0]}.{low[1]} to "
                f"{high[0]}.{high[1]} and run pip install -r requirements.txt with it."
                if not low <= sys.version_info[:2] <= high else
                " Run pip install -r requirements.txt.")
        return "Text recognition isn't installed, so no screens will be recognized." + hint


_ocr_engine = None
_ocr_lock = threading.Lock()


def ocr_boxes(image):
    """Text on an image: [(text, (left, top, right, bottom) in pixels, confidence)]."""
    global _ocr_engine
    import numpy
    with _ocr_lock:
        if _ocr_engine is None:
            print("Loading text recognition (first time takes a few seconds)...")
            from rapidocr_onnxruntime import RapidOCR
            _ocr_engine = RapidOCR()
        result, _ = _ocr_engine(numpy.asarray(image))
    items = []
    for box, text, confidence in result or []:
        if float(confidence) < OCR_MIN_CONFIDENCE:
            continue
        xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
        items.append((text.strip(), (min(xs), min(ys), max(xs), max(ys)), float(confidence)))
    return items


def ocr(image):
    """Text on an image: [(text, (x, y) center, confidence, height in pixels)]."""
    return [(text, ((x0 + x1) / 2, (y0 + y1) / 2), confidence, y1 - y0)
            for text, (x0, y0, x1, y1), confidence in ocr_boxes(image)]


def read_screen():
    """Screenshot the game window and read it. Returns a 'read' dict or None."""
    hwnd = game_hwnd
    if hwnd and _user32().GetForegroundWindow() != hwnd:
        return None
    rect = window_client_rect(hwnd)
    left, top, width, height = rect
    captured_at = time.monotonic()
    image = grab((left, top, left + width, top + height))
    if image is None or (hwnd and (_user32().GetForegroundWindow() != hwnd or game_hwnd != hwnd)):
        return None
    return read_image(image, rect, captured_at)


def read_image(image, rect, captured_at):
    left, top, width, height = rect
    items = [(text, (round(left + x), round(top + y)), c, h) for text, (x, y), c, h in ocr(image)]
    read = {'time': captured_at, 'items': items, 'bounds': rect,
            'text': ' | '.join(text for text, *_ in items)}
    reread_click_target(read, image)
    if rules.get('gameplay_hud') and not has_gameplay_hud(read) and classify(read) == (None, None):
        # The full-frame OCR resize can erase small compass labels. Re-read the upper-left HUD.
        crop = image.crop((0, 0, round(width * 0.19), round(height * 0.14)))
        hud_items = [(text, (left + x, top + y), confidence, size)
                     for text, (x, y), confidence, size in ocr(crop)]
        read['gameplay_hud'] = has_gameplay_hud({'items': hud_items, 'bounds': rect})
    return read


def reread_click_target(read, image):
    """A screen was recognized but its button wasn't read (MW4's kick notice draws EXIT on a
    striped highlight that whole-frame OCR misses in a small window): read the area around
    the screen's text again, enlarged, and add what it finds to the read."""
    screen, _ = classify(read)
    if not screen or not screen['click'] or screen_click_target(read, screen) is not None:
        return
    anchors = [(pos, height) for text, pos, _, height in read['items']
               if any(phrase_pattern(p).search(text) for p in screen['if_seen'])]
    if not anchors:
        return
    left, top, width, height = read['bounds']
    (x, y), text_height = max(anchors, key=lambda a: a[0][1])  # the lowest: buttons come last
    x, y = x - left, y - top
    box = (max(0, x - 0.25 * width), max(0, y - text_height),
           min(width, x + 0.25 * width), min(height, y + 0.25 * height))
    found = [(text, (round(left + px), round(top + py)), 1.0, text_height)
             for text, (px, py) in ocr_region(image, box, text_height / 2)]  # at least 2x
    read['items'] = read['items'] + found
    read['text'] = ' | '.join(text for text, *_ in read['items'])


BIG_TEXT = 0.8  # text at least this fraction of the biggest match's height counts as "big"


def find_text(read, phrase, *, leftmost=False, exact=False):
    """Screen position of the OCR item that best matches `phrase`, or None.
    Prefers the biggest text (the big play button, not a small tag on a mode tile that
    says the same), then an item that is just that phrase over one that contains it.
    exact: only an item that is the phrase alone (punctuation aside), e.g. the UPDATE
    button and not the bigger UPDATE AVAILABLE title above it."""
    pattern = phrase_pattern(phrase)
    matches = []
    for text, pos, _, height in read['items']:
        if exact and _letters(text) != _letters(phrase):
            continue
        m = pattern.search(text)
        if m:
            extra = len(text) - (m.end() - m.start())  # how much else is in this item
            matches.append((height, extra, pos))
    if not matches:
        return None
    if leftmost:
        return min(matches, key=lambda item: item[2][0])[2]
    biggest = max(height for height, _, _ in matches)
    big = [(extra, pos) for height, extra, pos in matches if height >= BIG_TEXT * biggest]
    return min(big, key=lambda m: m[0])[1]


def screen_click_target(read, screen):
    anchor = screen.get('click_right_of')
    if not anchor:
        return find_text(read, screen['click'], leftmost=screen.get('click_leftmost', False),
                         exact=screen.get('click_exact', False))
    anchor_pattern = phrase_pattern(anchor)
    target_pattern = phrase_pattern(screen['click'])
    items = read['items']
    anchors = [(pos, height) for text, pos, _, height in items if anchor_pattern.fullmatch(text.strip())]
    targets = [(pos, height) for text, pos, _, height in items if target_pattern.fullmatch(text.strip())]
    neighbors = [(x - ax, (x, y)) for (ax, ay), anchor_height in anchors for (x, y), height in targets
                 if 0 < x - ax <= 10 * max(anchor_height, height)
                 and abs(y - ay) <= max(anchor_height, height)]
    return min(neighbors)[1] if neighbors else None


def screen_action(screen):
    """What the bot does on a screen: "click X", "press ESC", or None (wait)."""
    if screen is None:
        return None
    if screen['click']:
        return f"click {screen['click']}"
    if screen['press']:
        return f"press {screen['press'].upper()}"
    return None


def text_in_region(read, x_min, y_min, x_max, y_max):
    """OCR labels and coordinates relative to the game window."""
    if not read or not read.get('bounds'):
        return []
    left, top, width, height = read['bounds']
    return [(text.strip().upper(), (x - left) / width, (y - top) / height)
            for text, (x, y), _, _ in read['items']
            if left + x_min * width <= x <= left + x_max * width
            and top + y_min * height <= y <= top + y_max * height]


def has_gameplay_hud(read):
    """Match the BO6 compass, falling back to the score status and timer."""
    if read and read.get('gameplay_hud'):
        return True
    hud = text_in_region(read, 0.01, 0.02, 0.19, 0.42)
    compass = [(text, x, y) for text, x, y in hud if y <= 0.14]
    bearings = [(x, y) for text, x, y in compass if text.isdecimal() and len(text) <= 3 and int(text) <= 360]
    headings = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')
    directions = [(headings.index(text), x, y) for text, x, y in compass if text in headings]
    if any(abs(x - bx) <= 0.075 and abs(y - by) <= 0.065
           for bx, by in bearings for _, x, y in directions):
        return True
    status = [(x, y) for text, x, y in hud if text in {'WINNING', 'LOSING', 'TIE'}]
    # At an exact heading, the center of the compass shows a direction instead of a number.
    for heading, x, y in directions:
        if not (0.055 <= x <= 0.11 and y <= 0.085):
            continue
        if any(0.01 <= abs(nx - x) <= 0.075 and abs(ny - y) <= 0.065
               and neighbor == (heading + (1 if nx > x else -1)) % len(headings)
               for neighbor, nx, ny in directions):
            return True
        if any(abs(sx - x) <= 0.025 and 0.15 <= sy - y <= 0.33 for sx, sy in status):
            return True
    timers = [(x, y) for text, x, y in hud if re.fullmatch(r'\d{1,2}\s*:\s*[0-5]\d', text)]
    return any(abs(x - sx) <= 0.03 and 0 < y - sy <= 0.055 for sx, sy in status for x, y in timers)


def classify(read, in_match=False, *, screen_rules=None):
    """Which rule matches a read: (screen rule or None, danger word or None).
    in_match: only consider rules marked "in_match" (no cursor is showing).
    A "modal" rule is a dialog in front of everything else (the kick notice): store words
    on the menu behind it don't stop its button from being clicked."""
    if read is None:
        return None, None
    screen_rules = rules if screen_rules is None else screen_rules
    danger = next((w for w in screen_rules['never_click_if_seen'] if seen(read, w)), None)
    for screen in screen_rules['screens']:
        if in_match and not screen['in_match']:
            continue
        if screen.get('banner') and not any(text == screen['banner'] for text, _, _ in
                                             text_in_region(read, 0.3, 0.02, 0.7, 0.4)):
            continue
        if screen['if_seen'] and all(seen(read, p) for p in screen['if_seen']):
            if screen.get('require_click_target') and screen_click_target(read, screen) is None:
                continue
            return screen, None if screen.get('modal') else danger
    return None, danger


class ScreenReader:
    """Reads the screen in the background while a menu is open."""

    def __init__(self):
        self.latest = None
        self.lock = threading.Lock()
        self.wanted = threading.Event()  # set while the state machine wants reads
        self.soon = threading.Event()    # set to read now instead of after the interval
        self.interval = READ_INTERVAL    # set by the state machine (menu or match pace)
        self.last_scan_duration = None

    def read_soon(self):
        self.soon.set()

    def max_age(self):
        """A read older than this is not trusted."""
        return self.interval + 2.0

    def run(self):
        warned = False
        while not stop_event.is_set():
            if not self.wanted.wait(0.2):  # a menu just opened: the next pass reads at once
                with self.lock:
                    self.latest = None
                continue
            scan_started = time.monotonic()
            try:
                read = read_screen()
            except Exception as e:  # OCR missing or failed: stay safe, just don't click
                if not warned:
                    print(f"Can't read the screen ({e}). Menus stay paused; nothing is clicked.")
                    warned = True
                read = None
            if read is None and not warned:
                print("Can't capture the game window. Use borderless or windowed mode.")
                warned = True
            with self.lock:
                self.latest = read
                self.last_scan_duration = time.monotonic() - scan_started
            # Wait for the interval, or less if someone asks for a read (e.g. after a click).
            deadline = time.monotonic() + self.interval
            while not stop_event.is_set() and self.wanted.is_set() and time.monotonic() < deadline:
                if self.soon.wait(0.1):
                    self.soon.clear()
                    break

    def fresh(self, newer_than=0.0):
        with self.lock:
            read = self.latest
        if read and read['time'] > max(newer_than, focus_changed_at) and time.monotonic() - read['time'] <= self.max_age():
            return read
        return None


reader = ScreenReader()


click_skipped = {}  # screen name -> why its last click was skipped (printed once)


def click_screen(screen, seen_at):
    """Confirm the screen and return whether an action was sent or simulated."""
    delay = screen.get('click_delay')
    if not wait(random.uniform(*SCREEN_CLICK_DELAY) if delay is None else delay):
        return False
    if not (running.is_set() and focused.is_set()):
        return False
    # An already-running scan can confirm immediate actions if it captured a newer frame.
    confirm_after = seen_at if delay == 0 else max(seen_at, time.monotonic())
    reader.read_soon()  # confirm with a new read that the screen is still there
    read = None
    # A request can arrive while the OCR worker is already occupied. This is a wait
    # budget, separate from the freshness limit checked for every frame.
    timeout = 2 * reader.max_age()
    deadline = time.monotonic() + timeout
    while read is None and time.monotonic() < deadline:  # wait for a read taken after the pause
        read = reader.fresh(newer_than=confirm_after)
        if read is None and not wait(0.1):
            return False
    if read is None:
        duration = reader.last_scan_duration
        latest = f" Last capture and OCR took {duration:.1f}s." if duration is not None else ""
        print(f"Couldn't confirm '{screen['name']}': no fresh scan within {timeout:g}s.{latest}")
        return False
    current, danger = classify(read)
    if current is not screen or danger or not (rules.get('ocr_menus') or menu_reason()):
        # The screen changed while we waited. Say so once, so a screen that never gets
        # clicked shows why in the log.
        why = (f"'{danger}' is on screen" if danger and current is screen else
               'the mouse cursor is hidden' if current is screen else
               f"the next read showed {current['name'] if current else 'something else'}")
        if click_skipped.get(screen['name']) != why:
            click_skipped[screen['name']] = why
            print(f"   Didn't click on '{screen['name']}': {why}.")
        return False
    if screen['press']:
        key = screen['press'].upper()
        if DRY_RUN:
            stats['clicks'] += 1
            print(f"Test: would press {key} on screen '{screen['name']}'.")
            return True
        if not inputs.press_key(screen['press']):
            print(f"Couldn't send {key} on screen '{screen['name']}'.")
            return False
        stats['clicks'] += 1
        print(f"Pressed {key} on screen '{screen['name']}'.")
        click_skipped.pop(screen['name'], None)
        if wait(READ_AFTER_CLICK):
            reader.read_soon()
        return True
    pos = screen_click_target(read, screen)
    if pos is None:
        why = f"couldn't find '{screen['click']}' to click"
        if click_skipped.get(screen['name']) != why:
            click_skipped[screen['name']] = why
            print(f"Screen '{screen['name']}': {why}.")
        return False
    x, y = pos
    if DRY_RUN:
        stats['clicks'] += 1
        print(f"Test: would click '{screen['click']}' at {x},{y} on screen '{screen['name']}'.")
        return True
    if not inputs.click_at(x, y):
        print(f"Couldn't send click for '{screen['click']}' at {x},{y}: check game focus, cursor position, and administrator settings.")
        return False
    stats['clicks'] += 1
    print(f"Clicked '{screen['click']}' at {x},{y} on screen '{screen['name']}'.")
    click_skipped.pop(screen['name'], None)
    if wait(READ_AFTER_CLICK):
        reader.read_soon()  # see what the click led to without waiting the full interval
    return True


# --------------------------------------------------------------------------- #
# State machine
# --------------------------------------------------------------------------- #
# One thread decides which state the bot is in, ten times a second, and only the
# PLAYING state lets normal input out. Every change is printed with the time and
# how long the previous state lasted, and the terminal title shows the state.
#
#   STARTING      countdown before the bot begins
#   PAUSED        you pressed F8
#   NOT FOCUSED   the game isn't the window in front
#   PLAYING       in a match: all actions run
#   RESUMING      a menu just closed; waits MENU_RESUME_AFTER before PLAYING
#   SCREEN name   a screen from rules.json (e.g. class_select): clicks its button or presses its key
#   MENU          a menu it doesn't know, or a store/purchase screen: nothing is sent
STARTING, PAUSED, NOT_FOCUSED, PLAYING, RESUMING, SCREEN, MENU, STOPPED = (
    'STARTING', 'PAUSED', 'NOT FOCUSED', 'PLAYING', 'RESUMING', 'SCREEN', 'MENU', 'STOPPED')
DRY_RUN = False  # test mode: detect states and report clicks, but send nothing
UNKNOWN_MENU_REMINDER = 300  # seconds in an unknown menu before suggesting a rule

stats = {'started': None, 'clicks': 0, 'matches': 0, 'kicks': 0, 'unknown': 0, 'playing': 0.0,
         'match_time': 0.0, 'last_match': None}
# The AFK session (Start to Stop) as saved in afk.db; not in test runs.
session = {'id': None}


def save_session(close=False):
    """Save how the session is going (after every match), or close it (on stop) and queue
    it for the leaderboard."""
    session_id = session['id']
    if session_id is None:
        return
    fields = {'ended_at': time.time(), 'matches': stats['matches'], 'match_time_s': stats['match_time'],
              'kicks': stats['kicks'], 'unknown_screens': stats['unknown']}
    if active_game:
        fields['game'] = active_game
    try:
        local_db.update_session(session_id, close=close, **fields)
    except local_db.sqlite3.Error as e:
        print(f"   Couldn't save the session: {e}")
    if close:
        session['id'] = None
        stats_client.queue_sessions()

# Match timing: a match starts at the first PLAYING after the previous one ended
# and ends at VICTORY / DEFEAT, a kick, or the main menu. Finished matches are saved
# in afk.db (local_db.py; not in test runs), so the total time adds up across runs.
# Older versions wrote matches.csv; migrate_history() moves it into afk.db once.
# A playlist update throws the game out of a match to the "UPDATE AVAILABLE" screen.
MATCH_END_SCREENS = {'victory': 'victory', 'defeat': 'defeat', 'kicked': 'kicked',
                     'update_available': 'left',
                     'report_victory': 'victory', 'report_defeat': 'defeat', 'report': 'over',
                     'main_menu': 'left', 'main_menu_hardcore': 'left',
                     'searching': 'left'}
match = {'start': None,    # wall-clock start of the current match
         'over_at': None,  # monotonic time the last match ended (VICTORY / DEFEAT)
         'players': None,  # who else is in the current match (read from the scoreboard)
         'scoreboard': None,  # None: not read yet, 'reading', 'done'
         'scoreboard_at': 0.0,  # wall-clock time to read it at
         'tries': 0,
         'window': None}  # (width, height) of the game window, the smallest during the match
# After VICTORY / DEFEAT the game shows a few screens without a cursor (best play,
# scoreboard). Those aren't a new match: input stays paused until a pre-match screen
# shows up (or POST_MATCH_TIMEOUT passes, in case those screens were missed).
PRE_MATCH_SCREENS = {'searching', 'lobby', 'lobby_found', 'class_select', 'main_menu',
                     'main_menu_hardcore', 'kicked'}
POST_MATCH_TIMEOUT = 300.0


def migrate_history():
    """Move matches.csv from older versions into afk.db (once; the CSV is removed only
    after every row is verifiably in the database). Returns local_db's report."""
    report = local_db.import_matches_csv()
    if report['error']:
        print(f"Couldn't move matches.csv into the match database yet: {report['error']}. "
              "It's kept and tried again next start.")
    elif report['removed']:
        print(f"Moved {report['imported']} matches from matches.csv into the match database.")
        if report['unreadable']:
            print(f"   {report['unreadable']} rows couldn't be read; the file is kept as matches.csv.bak.")
    return report


def load_history():
    """Recorded matches, oldest first: [{'date' (local, to the minute), 'duration', 'result', 'game'}]."""
    try:
        rows = local_db.matches()
    except local_db.sqlite3.Error as e:
        print(f"Couldn't read the match history: {e}")
        return []
    return [{'date': time.strftime('%Y-%m-%d %H:%M', time.localtime(r['started_at'])),
             'duration': float(r['duration_s']), 'result': r['result'], 'game': r['game'] or DEFAULT_GAME}
            for r in rows]


def _track_match(name, screen):
    """Start or end the current match on state changes (called from enter_state)."""
    if screen and screen.get('pre_match'):
        match['over_at'] = None  # the next match is on its way
    if name == PLAYING and match['start'] is None:
        flush_pending()  # the previous match never got its final read: send it as it is
        match['start'] = time.time()
        config = scoreboard_config()
        match.update(players=None, scoreboard=None, tries=0,
                     scoreboard_at=match['start'] + (config['after'] if config else 0))
        print(f"   Match started at {time.strftime('%H:%M')}.")
        return
    if not screen or match['start'] is None:
        return
    result = screen.get('match_result')
    if result is not None:
        end_match(result, screen)


def end_match(result, screen=None):
    """Record the current match as finished with `result`. `screen` is the screen it
    ended on: on one of the profile's scoreboard "end_screens" the final scoreboard is read
    before the match is queued for the leaderboard."""
    if match['start'] is None:
        return
    duration = time.time() - match['start']
    started_at = match['start']
    players = match.get('players') or []
    window = match.get('window') or game_window.size
    match.update(start=None, players=None, scoreboard=None, window=None)
    if result in ('victory', 'defeat', 'tie', 'over'):  # counted once, even if the banner and report both show
        stats['matches'] += 1
        match['over_at'] = time.monotonic()
    stats['match_time'] += duration
    print(f"   Match over ({result}) after {format_duration(duration)}. "
          f"Match time this session: {format_duration(stats['match_time'])}.")
    if not DRY_RUN and active_game:
        match_id = None
        try:
            match_id = local_db.add_match(active_game, started_at, duration, result, players=players,
                                          window=window)
        except local_db.sqlite3.Error as e:
            print(f"   Couldn't save the match: {e}")
        record = {'id': match_id, 'game': active_game, 'started_at': started_at, 'duration': duration,
                  'result': result, 'players': players, 'team_scores': None, 'final_read': False}
        if final_read_wanted(screen, result):
            flush_pending()  # an older match still waiting goes out first
            config = scoreboard_config()
            with pending_lock:
                pending.update(record=record, reading=False, read_on=end_read_screens(config),
                               end_screens=tuple(config['end_screens']),
                               deadline=time.monotonic() + float(config['end_read_wait']))
            if screen.get('name') in pending['read_on']:
                start_final_read(record)  # BO6: read right here, in the Winner's Circle
            # Otherwise (MW4) final_read_tick() starts the read once Best Play shows up.
        else:
            queue_match(record)
    elif DRY_RUN and final_read_wanted(screen, result):
        config = scoreboard_config()
        read_on = end_read_screens(config)
        when = 'now' if screen.get('name') in read_on else 'on ' + ' or '.join(read_on)
        print(f"   Test: would press {str(config['key']).upper()} {when} to read the final scoreboard.")
    stats['last_match'] = (result, duration)
    save_session()


# Scoreboard: who is in the match, for the leaderboard (stats_client) when the user
# turned sharing on. A while into each match the bot shows the scoreboard, takes a few
# screenshots and closes it again. A profile turns this on with, e.g.:
#   "scoreboard": {"key": "tab", "after": 30, "header": "PLAYER"}
# On the first screenshot that shows it, a full read finds the "PLAYER" column headers:
# two headers are the two teams (side by side, or stacked), the left (or top) one is your
# team. Each name column is then read on its own, cut out from the header's left edge
# (so the level and speaker icon left of the names aren't in it) and enlarged, which reads
# small text far better than the full screen. Names must be read in min_reads of the
# screenshots, since OCR misreads. Your own name is among them; the server leaves it out
# of player stats.
# Games without a scoreboard after the match list the screens a match ends on in
# "end_screens". When a match ends on one, it isn't queued yet: the bot opens the scoreboard
# on one of the "end_read_on" screens (default: the end screens themselves) and reads the
# final line-up, each player's numbers (the columns right of PLAYER: SCORE, KILLS,
# OBJ. SCORE, ...) and the two team scores, then queues the match. BO6 reads in the
# Winner's Circle it ends on; MW4 ends on the VICTORY / DEFEAT banner and reads during the
# Best Play that follows. If no read screen shows up within "end_read_wait" seconds, or
# another screen does (the After Action Report, the lobby), the match is queued as it is.
SCOREBOARD_DEFAULTS = {
    'key': 'tab',            # shows the scoreboard (held, or pressed again to close when it toggles)
    'after': 30,             # seconds into the match before reading it (players are still joining)
    'open_delay': 0.5,       # seconds between pressing the key and the first screenshot
    'captures': 3,           # screenshots per read
    'capture_gap': 0.35,     # seconds between screenshots
    'header': 'PLAYER',      # column header above the names
    'column_width': 0.16,    # name column width (fraction of the window) when nothing is right of the header
    'table_height': 0.5,     # how far below the header (fraction of the window) a table can reach
    'row_gap': 0.06,         # a bigger vertical gap than this ends a table
    'first_team': 'ally',    # team of the left (or top) table
    'min_reads': 2,          # screenshots a name must be read in
    'retry_after': 20,       # seconds before trying again when the scoreboard didn't show
    'tries': 3,
    'end_screens': [],       # screens a match ends on where the final scoreboard is wanted
    'end_read_on': None,     # screens to open it on (default: end_screens)
    'end_read_wait': 30,     # seconds to wait for one of those after the match ended
}
ROSTER_MAX_PLAYERS = 40
ROSTER_UI_WORDS = (
    'LOBBY', 'PARTY', 'READY', 'MAP', 'MODE', 'VOTE', 'LOADING', 'WAITING', 'PLAYERS', 'PLAYER', 'TEAM',
    'ENEMY', 'FRIENDLY', 'SCORE', 'SCOREBOARD', 'TAC MAP', 'KILLS', 'DEATHS', 'ASSISTS', 'ELIMINATIONS',
    'ELIM/D RATIO', 'ELIM/O RATIO', 'OBJ TIME', 'OBI TIME', 'PING', 'LEVEL', 'LVL', 'PRESTIGE', 'VIEW PROFILE',
    'REPORT PLAYER', 'ENABLE CURSOR', 'VOICE', 'VOICE ALL LOBBY', 'MUTE', 'TIME REMAINING', 'BACK',
    'ESC', 'TAB', 'VICTORY', 'DEFEAT', 'TIE', 'YOU',
)
ROSTER_CLAN_TAG = re.compile(r'^\s*[\[{(][^\]})]{0,8}[\]})]\s*')
# OCR sometimes reads a clan tag's brackets as letters: '[CLANJSIyFoxer', 'TCLANjShapour'.
ROSTER_MISREAD_CLAN_TAG = re.compile(r'^\s*\[[^\s\]]{1,8}?[Jj|lI1]\s*')
ROSTER_MISREAD_OPEN_TAG = re.compile(r'^\s*[T|lI1(][A-Z0-9$#&*!@._-]{2,8}[j\]|)]\s*(?=[A-Z0-9])')
ROSTER_LOOKALIKES = str.maketrans('il1|0', 'llllo')  # OCR mixes these up ('SlyFoxer' -> 'SIyFoxer')


def scoreboard_config(screen_rules=None):
    """The profile's scoreboard settings with defaults, or None if it has none."""
    config = (rules if screen_rules is None else screen_rules).get('scoreboard')
    return {**SCOREBOARD_DEFAULTS, **config} if config else None


def strip_clan_tag(name):
    """The name without a leading clan tag ('[ABC]Name' -> 'Name')."""
    if ROSTER_CLAN_TAG.match(name):
        return ROSTER_CLAN_TAG.sub('', name, count=1)
    if name.lstrip().startswith('['):
        if ']' not in name.lstrip()[:10]:
            return ROSTER_MISREAD_CLAN_TAG.sub('', name, count=1)
        return name
    return ROSTER_MISREAD_OPEN_TAG.sub('', name, count=1)


def roster_key(name):
    """A name without clan tag, spaces, case or look-alike letters, so the misread variants
    of one row on several screenshots of a match group together. Only used within a match:
    the name that's kept and sent is the one read most often, exactly as the game shows it."""
    return ''.join(strip_clan_tag(name).split()).casefold().translate(ROSTER_LOOKALIKES)


def roster_ignore(config, screen_rules=None):
    """Letters of every phrase that is UI text rather than a player name."""
    screen_rules = rules if screen_rules is None else screen_rules
    phrases = [*ROSTER_UI_WORDS, *(config.get('ignore') or []), *screen_rules.get('never_click_if_seen', [])]
    for screen in screen_rules.get('screens', []):
        phrases += [*screen.get('if_seen', []), screen.get('click') or '', screen.get('banner') or '']
    return {_letters(p) for p in phrases if p}


def looks_like_name(name, ignore):
    key = roster_key(name)
    if not 3 <= len(key) <= 24 or len(name) > 32 or not any(ch.isalpha() for ch in name):
        return False
    words = strip_clan_tag(name).split()
    if len(words) > 2 and sum(len(word) > 1 for word in words) >= 2:  # a sentence is UI text,
        return False                                                  # 'D O O M' is a name
    bare = strip_clan_tag(name)
    return _letters(name) not in ignore and _letters(bare) not in ignore


def scoreboard_tables(items, size, config):
    """Where the name columns are, from a full read (ocr_boxes) of a screenshot:
    [{'box': (left, top, right, bottom), 'header_height': pixels}], your team first.
    [] if the scoreboard isn't on screen."""
    width, height = size
    header = _letters(config['header'])
    headers = sorted((box for text, box, _ in items if _letters(text) == header), key=lambda b: (b[1], b[0]))
    if not headers:
        return []
    # Headers on one line left to right, otherwise top to bottom.
    lines = []
    for box in headers:
        if lines and abs(box[1] - lines[-1][0][1]) <= 0.03 * height:
            lines[-1].append(box)
        else:
            lines.append([box])
    headers = [box for line in lines for box in sorted(line)][:2]
    tables = []
    for hx0, hy0, hx1, hy1 in headers:
        hh = hy1 - hy0
        center = (hy0 + hy1) / 2
        # The column ends where the next column's header (SCORE) starts.
        right = [box[0] for _, box, _ in items if box[0] > hx1 and abs((box[1] + box[3]) / 2 - center) < hh]
        x1 = min(right) - 0.3 * hh if right else hx0 + config['column_width'] * width
        below = [box[1] for box in headers if box[1] > hy1 and box[0] < x1 and box[2] > hx0]
        y1 = min(below) - hh if below else min(height, hy1 + config['table_height'] * height)
        tables.append({'box': (max(0.0, hx0 - 0.3 * hh), hy1 + 0.3 * hh, min(float(width), x1), y1),
                       'header_height': hh, 'header': (hx0, hy0, hx1, hy1)})
    return tables



def ocr_region(image, box, header_height):
    """Read one part of an image, enlarged so small text reads well: [(text, (x, y) center)]
    in the full image's pixels."""
    from PIL import Image
    left, top, right, bottom = (round(v) for v in box)
    if right <= left or bottom <= top:
        return []
    crop = image.crop((left, top, right, bottom))
    scale = min(3.0, max(1.0, 40 / header_height)) if header_height > 0 else 1.0
    if scale > 1:
        crop = crop.resize((round(crop.width * scale), round(crop.height * scale)), Image.LANCZOS)
    return [(text, (left + (x0 + x1) / 2 / scale, top + (y0 + y1) / 2 / scale))
            for text, (x0, y0, x1, y1), _ in ocr_boxes(crop)]


STROKES = set('lI|1!')  # what a column divider or a speck is read as


def name_part(piece):
    """Whether a piece at either end of a line can be part of the name: it has a letter, and
    isn't just a stroke or two ('l', 'I', '|1'), which is how a divider or a speck reads."""
    return any(ch.isalpha() for ch in piece) and not (len(piece) <= 2 and set(piece) <= STROKES)


def column_rows(items, table, size, config, screen_rules=None):
    """The names in one name column with their rows' y, top to bottom: [(name, y)].
    items: [(text, (x, y))] read from the column; the table ends at the first bigger gap
    between rows. The column holds only names, so a line is one name, but OCR can split a
    widely spaced name ('[ABC]D O O M') into pieces: they're put together left to right,
    without the pieces at either end that have no letter (an icon read as '4)') or are just a
    stroke or two (a divider read as 'l'). Only when that isn't a name are the pieces tried
    one by one."""
    height = size[1]
    ignore = roster_ignore(config, screen_rules)
    same_line = 0.5 * table['header_height']
    lines = []  # [[(text, x, y)]], top to bottom
    for text, (x, y) in sorted(items, key=lambda item: item[1][1]):
        if lines and abs(y - lines[-1][0][2]) <= same_line:
            lines[-1].append((text, x, y))
        else:
            lines.append([(text, x, y)])
    rows, last = [], table['box'][1] - 0.02 * height
    for line in lines:
        y = sum(item[2] for item in line) / len(line)
        if y - last > config['row_gap'] * height:
            break  # the table ended (the player card and stats are further down)
        last = y
        pieces = [' '.join(text.split()) for text, _, _ in sorted(line, key=lambda item: item[1])]
        start, end = 0, len(pieces)
        while start < end and not name_part(pieces[start]):
            start += 1
        while end > start and not name_part(pieces[end - 1]):
            end -= 1
        joined, previous = '', ''
        for piece in (piece for piece in pieces[start:end] if piece):
            # No space after a clan tag read on its own: the game shows '[ABC]Name'.
            tag = len(previous) >= 2 and previous[-1] == {'[': ']', '{': '}', '(': ')'}.get(previous[0])
            joined += piece if not joined or tag else ' ' + piece
            previous = piece
        if joined and looks_like_name(joined, ignore):
            names = [joined]
        else:
            names = [piece for piece in pieces if looks_like_name(piece, ignore)]
        rows += [(name, y) for name in names]
    return rows


def column_names(items, table, size, config, screen_rules=None):
    """The names in one name column, top to bottom."""
    return [name for name, _ in column_rows(items, table, size, config, screen_rules)]


def team_scores(image, items, tables, size, first_team='ally'):
    """The two team scores shown big between side-by-side tables, as (your team, the
    other team), or None when they can't be read with confidence."""
    if len(tables) != 2 or not all(table.get('header') for table in tables):
        return None
    (_, top0, _, _), (_, top1, _, _) = tables[0]['header'], tables[1]['header']
    width, height = size
    if abs(top0 - top1) > 0.03 * height:
        return None  # stacked tables: no idea where the scores are
    header_top, hh = min(top0, top1), tables[0]['header_height']
    big = sorted(((text.strip(), box) for text, box, _ in items
                  if re.fullmatch(r'\d+(\s+\d+)?', text.strip()) and box[3] - box[1] >= 2 * hh
                  and header_top - 0.3 * height <= box[1] and box[3] <= header_top),
                 key=lambda item: item[1][0])
    values = None
    if len(big) == 2 and all(' ' not in text for text, _ in big):
        values = [int(text) for text, _ in big]
    elif len(big) == 1:
        text, (x0, y0, x1, y1) = big[0]
        parts = text.split()
        if len(parts) == 2:
            values = [int(part) for part in parts]
        elif x0 < width / 2 < x1:
            # Read as one number ('7123'): the scores sit either side of the middle. Read each
            # half on its own (with some margin, or the big digits aren't found) and only
            # trust a split whose halves put together give the number read whole.
            size_ = y1 - y0
            for pad in (1.0, 0.5, 1.5):
                p = pad * size_
                halves = [[t.strip() for t, _ in ocr_region(image, box, size_) if t.strip().isdigit()]
                          for box in ((x0 - p, y0 - 0.2 * p, width / 2, y1 + 0.2 * p),
                                      (width / 2, y0 - 0.2 * p, x1 + p, y1 + 0.2 * p))]
                if all(len(half) == 1 for half in halves) and halves[0][0] + halves[1][0] == text:
                    values = [int(halves[0][0]), int(halves[1][0])]
                    break
    if not values:
        return None
    return tuple(values) if first_team == 'ally' else tuple(reversed(values))


def scoreboard_from_image(image, config, tables=None, screen_rules=None):
    """The players on a screenshot of the scoreboard and where its tables are:
    ([{'name', 'team'}], tables), or (None, []) if it isn't on screen. Pass the tables
    found on an earlier screenshot to skip the full read."""
    size = image.size
    if tables is None:
        tables = scoreboard_tables(ocr_boxes(image), size, config)
    if not tables:
        return None, []
    first = config['first_team']
    teams = [first, 'enemy' if first == 'ally' else 'ally'] if len(tables) == 2 else [None]
    players = []
    for table, team in zip(tables, teams):
        items = ocr_region(image, table['box'], table['header_height'])
        players += [{'name': name, 'team': team} for name in column_names(items, table, size, config, screen_rules)]
    return players, tables


def final_scoreboard_from_image(image, config, tables=None, screen_rules=None):
    """Like scoreboard_from_image, with the team scores: ([{'name', 'team'}],
    (your team, other team) or None, tables), or
    (None, None, []) if the scoreboard isn't on screen. With tables given, the full read
    (and so the team scores) is skipped."""
    size = image.size
    scores = None
    if tables is None:
        items = ocr_boxes(image)
        tables = scoreboard_tables(items, size, config)
        if tables:
            scores = team_scores(image, items, tables, size, config['first_team'])
    if not tables:
        return None, None, []
    first = config['first_team']
    teams = [first, 'enemy' if first == 'ally' else 'ally'] if len(tables) == 2 else [None]
    players = []
    for table, team in zip(tables, teams):
        items = ocr_region(image, table['box'], table['header_height'])
        players += [{'name': name, 'team': team} for name in column_names(items, table, size, config, screen_rules)]
    return players, scores, tables


def scoreboard_open(image, config):
    """True if the scoreboard is on this screenshot."""
    return bool(scoreboard_tables(ocr_boxes(image), image.size, config))


class Roster:
    """Combines the players read on several screenshots of the scoreboard. Spellings of a
    name that only differ in what OCR gets wrong (clan tag brackets, spaces, case, l/1/I/0)
    are one player, unless they're on the same screenshot: then they're different players
    ('Boss' and 'B0ss' in one lobby)."""

    def __init__(self):
        self.names = {}  # key -> [{'spellings': Counter, 'seen': n, 'teams': Counter, 'last': read}], one per player
        self.reads = 0

    def add(self, players):
        self.reads += 1
        unique, read = [], set()
        for player in players:
            if player['name'] not in read:  # the same name twice on one screenshot counts once
                read.add(player['name'])
                unique.append(player)
        # Names to the player already read with that exact spelling first; the rest then to a
        # player they're probably a misread of, or to a new player.
        later = []
        for player in unique:
            entry = next((e for e in self.names.get(roster_key(player['name']), [])
                          if e['last'] < self.reads and player['name'] in e['spellings']), None)
            if entry:
                self._count(entry, player)
            else:
                later.append(player)
        for player in later:
            entries = self.names.setdefault(roster_key(player['name']), [])
            entry = next((e for e in entries if e['last'] < self.reads), None)
            if entry is None:
                entry = {'spellings': collections.Counter(), 'seen': 0, 'teams': collections.Counter(), 'last': 0}
                entries.append(entry)
            self._count(entry, player)

    def _count(self, entry, player):
        entry['spellings'][player['name']] += 1
        entry['seen'] += 1
        entry['teams'][player['team']] += 1
        entry['last'] = self.reads  # taken on this screenshot

    def players(self, min_reads=2):
        """Everyone read often enough: [{'name', 'team'}], most often read first."""
        min_reads = min(min_reads, self.reads)
        found = []
        for e in sorted((e for entries in self.names.values() for e in entries), key=lambda e: -e['seen']):
            if e['seen'] < min_reads:
                continue
            found.append({'name': e['spellings'].most_common(1)[0][0], 'team': e['teams'].most_common(1)[0][0]})
        return found[:ROSTER_MAX_PLAYERS]


def merge_players(early, final):
    """The players of both scoreboard reads of a match: the final read wins for the spelling
    and the team. An early name is matched to a final one with the same spelling, otherwise
    to one it's probably a misread of (see Roster); one final name stands in for one early
    name at most, so different players with look-alike names stay apart."""
    final = [dict(p) for p in final]
    early = [dict(p) for p in early or []]
    match = [None] * len(early)  # index into final, per early player
    taken = set()
    for exact in (True, False):
        for i, player in enumerate(early):
            if match[i] is not None:
                continue
            for j, other in enumerate(final):
                same = (other['name'] == player['name'] if exact
                        else roster_key(other['name']) == roster_key(player['name']))
                if j not in taken and same:
                    match[i] = j
                    taken.add(j)
                    break
    merged = [final[j] if j is not None else player for player, j in zip(early, match)]
    merged += [player for j, player in enumerate(final) if j not in taken]
    return merged[:ROSTER_MAX_PLAYERS]


def scoreboard_due(name, current, lasted):
    """True when it's time to read the scoreboard of the current match. Only while sharing
    with the leaderboard is on: the names are only used there. In a small game window the
    names can't be read well enough."""
    config = scoreboard_config()
    if game_window.size and game_window.size[1] < NAMES_WINDOW_HEIGHT:
        return False
    return bool(config and stats_client.enabled.is_set() and name == PLAYING and current == PLAYING and lasted >= 2
                and match['start'] is not None and match['scoreboard'] is None
                and time.time() >= match['scoreboard_at'])


def _window_image(hwnd):
    left, top, width, height = window_client_rect(hwnd)
    return grab((left, top, left + width, top + height))


def _show_scoreboard(config, hwnd, key, keep_going, menu_ok=False):
    """Hold the scoreboard key, take the screenshots, let go, and close the scoreboard
    again if the game toggles it. Returns the screenshots.
    keep_going(closing=True) must allow closing it even in a menu: the scoreboard can show
    the mouse cursor, which pauses input (and lets go of the key) partway through. Left
    open, it would sit there as an unknown menu until the game kicks for inactivity."""
    shots = []
    pressed = inputs.press(key, menu_ok=True) if menu_ok else inputs.press(key)
    try:
        if wait(config['open_delay']):
            for i in range(config['captures']):
                if not keep_going():
                    break
                image = _window_image(hwnd)
                if image is not None:
                    shots.append(image)
                if i + 1 < config['captures'] and not wait(config['capture_gap']):
                    break
    finally:
        inputs.release(key)
    # Games set to toggle the scoreboard keep it open after the key is let go: check, and
    # press the key once more to close it.
    for _ in range(2):
        if not (pressed and wait(config['open_delay']) and keep_going(closing=True)):
            break
        image = _window_image(hwnd)
        if image is None or not scoreboard_open(image, config):
            break
        print(f"   The scoreboard stayed open; pressing {str(config['key']).upper()} again to close it.")
        hold([key], 0.08, menu_ok=True)
    return shots


def read_scoreboard(match_start):
    """Show the scoreboard for a moment, screenshot it, close it again, and read who is playing."""
    config = scoreboard_config()
    key_name = str(config['key']).lower()
    if DRY_RUN:
        print(f"   Test: would press {key_name.upper()} now to read the scoreboard.")
        match['scoreboard'] = 'done'
        return
    key = getattr(Key, key_name, key_name)
    hwnd = game_hwnd

    def in_game(closing=False):
        return (is_active(menu_ok=closing) and hwnd and game_hwnd == hwnd
                and _user32().GetForegroundWindow() == hwnd
                and (closing or match['start'] == match_start))

    shots = _show_scoreboard(config, hwnd, key, in_game)

    # Find the tables on the first screenshot that shows them; the layout doesn't move
    # between screenshots, so the others only need their name columns read.
    roster, tables = Roster(), None
    for image in shots:
        players, found = scoreboard_from_image(image, config, tables)
        if players is not None:
            roster.add(players)
            tables = found
    if match['start'] != match_start:
        return  # that match is over
    if not roster.reads:
        match['tries'] += 1
        if match['tries'] >= config['tries']:
            match['scoreboard'] = 'done'
            print(f"   Couldn't read the scoreboard ({key_name.upper()}).")
        else:
            match['scoreboard'] = None
            match['scoreboard_at'] = time.time() + config['retry_after']
        return
    match['players'] = roster.players(config['min_reads'])
    match['scoreboard'] = 'done'
    names = ', '.join(p['name'] + {'ally': ' (team)', 'enemy': ' (enemy)'}.get(p['team'], '')
                      for p in match['players'])
    print(f"   Scoreboard: {len(match['players'])} players: {names}")


# A finished match waiting for its final scoreboard read before it's queued.
pending_lock = threading.Lock()
pending = {'record': None,      # the match record, or None
           'reading': False,    # a read thread is busy with it
           'read_on': (),       # screens the read happens on
           'end_screens': (),   # screens the game can still show while waiting
           'deadline': 0.0}     # monotonic time to stop waiting


def end_read_screens(config):
    """Screens the final scoreboard is opened on."""
    return tuple(config.get('end_read_on') or config.get('end_screens') or ())


def start_final_read(record):
    """Start reading the final scoreboard for the waiting `record` (once)."""
    with pending_lock:
        if pending['record'] is not record or pending['reading']:
            return False
        pending['reading'] = True
    threading.Thread(target=read_final_scoreboard, args=(record,), daemon=True).start()
    return True


def final_read_tick(screen):
    """Called by the state machine with the current screen: start the final read when a
    read screen shows up; queue the waiting match as it is when another screen shows up
    (the After Action Report, the lobby) or it waited too long."""
    with pending_lock:
        record = pending['record']
        if record is None or pending['reading']:
            return
        read_on, end_screens, deadline = pending['read_on'], pending['end_screens'], pending['deadline']
    name = screen.get('name') if screen else None
    if name in read_on:
        start_final_read(record)
    elif name is not None and name not in end_screens:
        flush_pending(record)
    elif time.monotonic() >= deadline:
        print("   No screen to read the final scoreboard on; queuing the match as it is.")
        flush_pending(record)


def final_read_wanted(screen, result):
    """True if the match ended on a screen where the final scoreboard is read (and sharing
    with the leaderboard is on: nothing else uses it)."""
    config = scoreboard_config()
    return bool(config and stats_client.enabled.is_set() and screen and screen.get('name') in (config.get('end_screens') or ())
                and result in stats_client.SHARED_RESULTS)


def queue_match(record):
    """Store the match's final scoreboard data and queue it for the leaderboard (if sharing is on)."""
    if stats_client.enqueue(record['game'], record['started_at'], record['duration'], record['result'],
                            record['players'], team_scores=record.get('team_scores'),
                            final_read=record.get('final_read', False), match_id=record.get('id')):
        print("   Queued for the leaderboard.")


def flush_pending(record=None):
    """Queue the match waiting for its final read (only if it's `record`, when given)."""
    with pending_lock:
        waiting = pending['record']
        if waiting is None or (record is not None and waiting is not record):
            return False
        pending.update(record=None, reading=False)
    queue_match(waiting)
    return True


def read_final_scoreboard(record):
    """Open the scoreboard on an end-of-match screen (a menu-like screen, so input that's
    normally paused there is allowed), read the final line-up, everyone's numbers and the
    team scores into `record`, and queue it. Whatever goes wrong, the match is queued with
    what it has."""
    try:
        _read_final_scoreboard(record)
    except Exception as e:  # never lose the match over a failed read
        print(f"   Couldn't read the final scoreboard: {e}")
    finally:
        flush_pending(record)


def _read_final_scoreboard(record):
    config = scoreboard_config()
    if not config:
        return
    key_name = str(config['key']).lower()
    key = getattr(Key, key_name, key_name)
    hwnd = game_hwnd

    def in_game(closing=False):
        return (is_active(menu_ok=True) and hwnd and game_hwnd == hwnd
                and _user32().GetForegroundWindow() == hwnd)

    if not in_game():
        print("   Couldn't read the final scoreboard: the game isn't in front.")
        return
    shots = _show_scoreboard(config, hwnd, key, in_game, menu_ok=True)
    roster, tables, scores = Roster(), None, collections.Counter()
    for image in shots:
        players, found_scores, found = final_scoreboard_from_image(image, config, tables)
        if players is not None:
            roster.add(players)
            tables = found
            if found_scores:
                scores[found_scores] += 1
    if not roster.reads:
        print(f"   Couldn't read the final scoreboard ({key_name.upper()}).")
        return
    record['players'] = merge_players(record['players'], roster.players(config['min_reads']))
    record['team_scores'] = scores.most_common(1)[0][0] if scores else None
    record['final_read'] = True
    final = f", final score {record['team_scores'][0]}-{record['team_scores'][1]}" if record['team_scores'] else ''
    print(f"   Final scoreboard: {len(record['players'])} players{final}.")


state_lock = threading.Lock()
state = {'name': STOPPED, 'detail': '', 'since': time.monotonic()}
started = threading.Event()  # set once the countdown is over


UNKNOWN_MENU = "unknown, nothing sent"
in_unknown = threading.Event()  # set = this unknown menu has been counted


def detect(read=None):
    """Raw state: (state, detail, screen rule or None). `read` is the latest screen
    read (or None if there isn't a fresh one). No delays; the state machine adds those."""
    if not started.is_set():
        return STARTING, '', None
    if stop_event.is_set():
        return STOPPED, '', None
    if not running.is_set():
        return PAUSED, 'F8 to resume', None
    if not focused.is_set():
        return NOT_FOCUSED, 'waiting for the game window', None
    reason = menu_reason()
    ocr_menus = rules.get('ocr_menus', False)
    if read is None and (reason or ocr_menus):
        return MENU, 'reading the screen...', None
    screen, danger = classify(read, in_match=not (reason or ocr_menus))
    if danger and (reason or ocr_menus):
        return MENU, f"'{danger}' on screen: never clicking here", None
    if screen:
        action = screen_action(screen)
        if not action:
            action = 'match over, input paused' if screen.get('match_result') and not screen.get('pre_match') else 'waiting'
        action = action.replace('click ', 'clicking ', 1).replace('press ', 'pressing ', 1)
        return SCREEN, f"{screen['name']} ({action})", screen
    if not reason:
        if match['over_at'] is not None:
            if time.monotonic() - match['over_at'] < POST_MATCH_TIMEOUT:
                return SCREEN, "post_match (match over, waiting for the next one)", None
            match['over_at'] = None
        if rules.get('gameplay_hud') and not has_gameplay_hud(read) and current_state()[0] != PLAYING:
            return MENU, 'waiting for the gameplay HUD', None
        return PLAYING, '', None
    return MENU, UNKNOWN_MENU, None


def set_console_title(text):
    try:
        from ctypes import WinDLL
        WinDLL('kernel32').SetConsoleTitleW(text)
    except (ImportError, AttributeError, OSError):
        pass


def format_duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def current_state():
    with state_lock:
        return state['name'], state['detail'], time.monotonic() - state['since']


def presence():
    """What the bot is doing right now, for the leaderboard server's live view of who is
    AFKing (stats_client's heartbeat). Nothing of it is stored on the server."""
    name = current_state()[0]
    if name == STOPPED:
        return {'state': 'stopped', 'game': None, 'match_started_at': None, 'session_started_at': None,
                'matches_this_session': 0}
    started = stats['started']
    return {'state': 'test_run' if DRY_RUN else name.lower().replace(' ', '_'),
            'game': active_game,
            'match_started_at': match['start'],
            'session_started_at': time.time() - (time.monotonic() - started) if started is not None else None,
            'matches_this_session': int(stats['matches'])}


def enter_state(name, detail='', screen=None):
    """Switch state, gate input, and print the change."""
    with state_lock:
        if state['name'] == name and state['detail'] == detail:
            return
        previous, lasted = state['name'], time.monotonic() - state['since']
        same_name = previous == name
        state.update(name=name, detail=detail)
        if not same_name:
            state['since'] = time.monotonic()
            if previous == PLAYING:
                stats['playing'] += lasted
        if screen and screen.get('match_result') == 'kicked':
            stats['kicks'] += 1
        if name == MENU and detail == UNKNOWN_MENU:
            if not in_unknown.is_set():  # once, though each new read of it changes the detail
                in_unknown.set()
                stats['unknown'] += 1
        elif name in (PLAYING, SCREEN):
            in_unknown.clear()
    if name == PLAYING:
        no_menu.set()
    elif no_menu.is_set():
        no_menu.clear()
        inputs.release_all()
    label = f"{name}: {detail}" if detail else name
    was = '' if same_name else f"   (after {format_duration(lasted)} {previous})"
    print(f"[{time.strftime('%H:%M:%S')}] {label}{was}")
    set_console_title(f"anti-afk: {label}")
    _track_match(name, screen)


def run_state_machine():
    """Track the state and act on it: release input outside PLAYING, wait a moment
    before resuming after a menu, and click known screens."""
    resume_since = None
    last_clicked = {}            # screen name -> time
    last_attempted_read = None
    last_reminder = time.monotonic()
    while not stop_event.is_set():
        now = time.monotonic()
        active = started.is_set() and running.is_set() and focused.is_set()
        in_menu = active and bool(menu_reason())
        watch_match = active and not in_menu and any(r['in_match'] for r in rules['screens'])
        read_menus = active and (in_menu or rules.get('ocr_menus'))
        reader.interval = READ_INTERVAL if read_menus else MATCH_READ_INTERVAL
        if read_menus or watch_match:
            reader.wanted.set()
        else:
            reader.wanted.clear()
        read = reader.fresh() if (read_menus or watch_match) else None
        name, detail, screen = detect(read)
        current, _, lasted = current_state()
        if scoreboard_due(name, current, lasted):
            match['scoreboard'] = 'reading'
            _spawn(read_scoreboard, match['start'])
        final_read_tick(screen)

        if name == PLAYING and current not in (PLAYING, STARTING) and MENU_RESUME_AFTER > 0:
            # Back from a menu: give it a moment in case the menu flickers back.
            resume_since = resume_since or now
            if now - resume_since < MENU_RESUME_AFTER:
                name, detail = RESUMING, f"playing in {MENU_RESUME_AFTER:g}s"
            else:
                resume_since = None
        else:
            resume_since = None
        if name != STARTING:  # the countdown reports STARTING itself
            enter_state(name, detail, screen)

        if name == SCREEN and screen_action(screen) and read['time'] != last_attempted_read and \
                now - last_clicked.get(screen['name'], 0) >= SCREEN_CLICK_COOLDOWN:
            last_attempted_read = read['time']
            if click_screen(screen, last_attempted_read):
                last_clicked[screen['name']] = time.monotonic()
        elif name == MENU and read and lasted > UNKNOWN_MENU_REMINDER and \
                now - last_reminder > UNKNOWN_MENU_REMINDER:
            last_reminder = now
            print(f"   Still in an unknown menu after {format_duration(lasted)}. Text on screen:\n"
                  f"   {read['text'][:300]}\n"
                  f"   If this screen needs a click, add it to {os.path.basename(active_rules_file or RULES_FILE)}.")
        stop_event.wait(0.1)


def foreground_profile_path(game=''):
    """Find the configured profile for the window in front."""
    window = foreground_window()
    candidate = game or window[0] or game_from_title(window[1])
    if candidate and game_is_focused(candidate, window):
        return profile_path(candidate)
    return None


class InputState:
    """Reference-counted key and mouse-button holds.

    Several threads press the same keys (space, w, c, right mouse). Counting
    holds means one thread releasing a key doesn't cut off another thread that
    is still holding it, and release_all() can always clear everything.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._keys = {}
        self._buttons = {}

    def press(self, key, menu_ok=False):
        """Hold `key`; returns False if input isn't allowed right now (nothing was sent)."""
        with self._lock:
            if not is_active(menu_ok):
                return False
            if self._keys.get(key, 0) == 0:
                kb.press(key)
            self._keys[key] = self._keys.get(key, 0) + 1
            return True

    def release(self, key):
        with self._lock:
            count = self._keys.get(key, 0)
            if count == 0:
                return  # already released (e.g. by pause/stop)
            if count == 1:
                kb.release(key)
                del self._keys[key]
            else:
                self._keys[key] = count - 1

    def mouse_down(self, button):
        with self._lock:
            if not is_active() or not cursor_in_game() or menu_reason():
                return  # never click outside the game window or in a menu
            if self._buttons.get(button, 0) == 0:
                pydirectinput.mouseDown(button=button)
            self._buttons[button] = self._buttons.get(button, 0) + 1

    def mouse_up(self, button):
        with self._lock:
            count = self._buttons.get(button, 0)
            if count == 0:
                return
            if count == 1:
                pydirectinput.mouseUp(button=button)
                del self._buttons[button]
            else:
                self._buttons[button] = count - 1

    def click_at(self, x, y):
        """Move to a screen spot and click it. Only for known screens, which are menus,
        so it skips the menu check but still needs the bot running and the game in front."""
        from ctypes import byref, sizeof

        with self._lock:
            u = _user32()
            if not is_active(menu_ok=True) or u.GetForegroundWindow() != game_hwnd:
                return False
            if not move_menu_cursor(u, x, y):
                return False
            time.sleep(random.uniform(0.08, 0.2))
            if not is_active(menu_ok=True) or u.GetForegroundWindow() != game_hwnd or not cursor_in_game():
                return False
            point = cursor_pos()
            if (point.x, point.y) != (x, y):
                return False
            event = pydirectinput.Input_I()
            event.mi = pydirectinput.MouseInput(0, 0, 0, pydirectinput.MOUSEEVENTF_LEFTDOWN, 0, None)
            down = pydirectinput.Input(0, event)
            if u.SendInput(1, byref(down), sizeof(down)) != 1:
                return False
            time.sleep(random.uniform(0.05, 0.1))
            event.mi.dwFlags = pydirectinput.MOUSEEVENTF_LEFTUP
            up = pydirectinput.Input(0, event)
            return u.SendInput(1, byref(up), sizeof(up)) == 1

    def keep_menu_cursor_visible(self):
        """Nudge the pointer around its current position while a known click menu is open."""
        anchor = last_target = None
        while not stop_event.is_set():
            with self._lock:
                if rules.get('keep_menu_cursor_visible') and is_active(menu_ok=True) and not no_menu.is_set():
                    user32 = _user32()
                    if game_hwnd and user32.GetForegroundWindow() == game_hwnd:
                        screen, danger = classify(reader.fresh())
                        area = game_area()
                        if screen and screen['click'] and not danger and area and cursor_in_game():
                            point = cursor_pos()
                            position = (point.x, point.y)
                            if position != last_target:
                                anchor = position
                            left, _, right, _ = area
                            if position == anchor:
                                offset = 3 if point.x + 3 <= right else -3
                                target = (point.x + offset, point.y)
                            else:
                                target = anchor
                            if left <= target[0] <= right and move_menu_cursor(user32, *target):
                                last_target = target
            stop_event.wait(0.65)

    def press_key(self, key):
        """Tap a key on a known screen (e.g. ESC to dismiss a report). Like click_at,
        it skips the menu check but needs the bot running and the game in front."""
        with self._lock:
            if not is_active(menu_ok=True) or _user32().GetForegroundWindow() != game_hwnd:
                return False
            if not pydirectinput.keyDown(key):
                return False
            time.sleep(random.uniform(0.05, 0.12))
            return bool(pydirectinput.keyUp(key))

    def release_all(self):
        with self._lock:
            for key in self._keys:
                kb.release(key)
            for button in self._buttons:
                pydirectinput.mouseUp(button=button)
            self._keys.clear()
            self._buttons.clear()


inputs = InputState()


def wait(seconds):
    """Sleep, waking early on stop. Returns False once stopped."""
    return not stop_event.wait(seconds)


def wait_until_active(menu_ok=False):
    """Block while paused, the game isn't focused, or (unless menu_ok) a menu is open.
    Returns False once stopped."""
    while not is_active(menu_ok) and not stop_event.is_set():
        stop_event.wait(0.2)
    return not stop_event.is_set()


def hold(keys, duration, menu_ok=False):
    for key in keys:
        inputs.press(key, menu_ok)
    try:
        wait(duration)
    finally:
        for key in keys:
            inputs.release(key)


def tap(key, menu_ok=False):
    hold([key], 0.05, menu_ok)


def hold_mouse(button, duration):
    inputs.mouse_down(button)
    try:
        wait(duration)
    finally:
        inputs.mouse_up(button)


# Directions the human player walks in.
DIRECTIONS = [
    ('w',), ('s',), ('a',), ('d',),
    ('w', 'a'), ('w', 'd'), ('s', 'a'), ('s', 'd'),
]


# --------------------------------------------------------------------------- #
# Human mode
# --------------------------------------------------------------------------- #
def human_time(median, spread=0.5, low=0.0, high=float('inf')):
    """Right-skewed (log-normal) duration: usually near the median, sometimes much longer."""
    return min(high, max(low, random.lognormvariate(math.log(median), spread)))


def mouse_move(dx, dy):
    """Move the mouse by (dx, dy), kept inside the game window."""
    if not is_active():
        return  # don't drag the cursor across menu buttons
    dx, dy = clamp_to_game(dx, dy)
    if not (dx or dy):
        return
    try:
        pydirectinput.moveRel(dx, dy, relative=MOUSE_RELATIVE, _pause=False)
    except TypeError:  # older pydirectinput without these options
        pydirectinput.moveRel(dx, dy)


def smooth_look(dx, dy, duration):
    """Move the view along an eased, slightly curved, slightly shaky path."""
    distance = math.hypot(dx, dy)
    if distance < 1:
        return
    steps = max(8, int(duration / 0.012))
    bow = random.uniform(-0.12, 0.12) * distance       # sideways curve of the path
    perp_x, perp_y = -dy / distance, dx / distance
    sent_x = sent_y = 0

    for i in range(1, steps + 1):
        if not is_active():
            return
        t = i / steps
        ease = t * t * (3 - 2 * t)                     # speed up, then slow down
        curve = math.sin(math.pi * t) * bow
        shake = 0.7 if i < steps else 0                # land exactly on target
        target_x = dx * ease + perp_x * curve + random.gauss(0, shake)
        target_y = dy * ease + perp_y * curve + random.gauss(0, shake)

        step_x, step_y = round(target_x) - sent_x, round(target_y) - sent_y
        if step_x or step_y:
            mouse_move(step_x, step_y)
            sent_x += step_x
            sent_y += step_y
        wait(duration / steps)


def human_look(dx, dy):
    """Turn by (dx, dy) * LOOK_SCALE; on bigger turns, sometimes overshoot and correct.

    The duration is based on the unscaled distance, so a higher LOOK_SCALE turns
    further in the same time instead of turning slower.
    """
    distance = math.hypot(dx, dy)
    duration = human_time(0.15 + distance / 1500, 0.3, 0.12, 1.5)
    dx, dy = dx * LOOK_SCALE, dy * LOOK_SCALE
    if distance > 150 and random.random() < 0.35:
        over = random.uniform(1.05, 1.15)
        smooth_look(dx * over, dy * over, duration)
        wait(human_time(0.08, 0.3, 0.03, 0.3))
        smooth_look(dx * (1 - over), dy * (1 - over), human_time(0.12, 0.3, 0.06, 0.3))
    else:
        smooth_look(dx, dy, duration)


def fire_once():
    hold_mouse('left', human_time(0.09, 0.3, 0.04, 0.2))


class HumanPlayer:
    """One loop that does one thing at a time, like a person idling in-game."""

    def __init__(self):
        self.pitch = 0.0          # vertical offset from the start view (unscaled units)
        self.energy = 1.0         # drifts slowly: >1 busier, <1 lazier
        self.last_move = time.monotonic()
        self.last_shot = time.monotonic()

    # -- helpers ------------------------------------------------------------
    def still_budget(self):
        """Seconds we can still stand still before we must move."""
        return max(0.0, MAX_STILL - 1 - (time.monotonic() - self.last_move))

    def reserve(self):
        """Budget at which we stop starting non-moving actions and walk instead."""
        return min(7.0, MAX_STILL * 0.7)

    def look(self, dx, dy):
        dy -= self.pitch * random.uniform(0.2, 0.5)   # drift back toward the horizon
        self.pitch += dy
        human_look(dx, dy)

    # -- behaviours ---------------------------------------------------------
    def idle(self):
        wait(min(human_time(1.5, 0.7, 0.25, 10), self.still_budget()))

    def zone_out(self):
        wait(min(human_time(7.5, 0.5, 3, MAX_STILL), self.still_budget()))

    def glance(self):
        dx = random.choice([-1, 1]) * human_time(250, 0.6, 40, 900)
        self.look(dx, random.gauss(0, 60))
        if random.random() < 0.6:                     # look back roughly where we were
            wait(min(human_time(0.6, 0.5, 0.2, 3), self.still_budget()))
            self.look(-dx * random.uniform(0.6, 1.0), random.gauss(0, 30))

    def look_around(self):
        for _ in range(random.randint(2, 4)):
            if self.still_budget() < 2:
                return
            self.look(random.uniform(-500, 500), random.gauss(0, 50))
            wait(min(human_time(0.5, 0.5, 0.15, 2), self.still_budget()))

    def walk(self):
        held = random.choice(DIRECTIONS)
        for key in held:
            inputs.press(key)
        try:
            if random.random() < 0.4:                 # look while walking
                self.look(random.uniform(-300, 300), random.gauss(0, 30))
            shot_due = time.monotonic() - self.last_shot > MAX_NO_SHOT - 12
            if shot_due or random.random() < 0.25:    # hip-fire while walking
                wait(human_time(0.3, 0.5, 0.1, 1.0))
                fire_once()
                self.last_shot = time.monotonic()
            wait(human_time(1.0, 0.5, 0.3, 3.0))

            if random.random() < 0.3:                 # jump while walking
                hold([Key.space], random.uniform(0.08, 0.18))
                wait(human_time(0.5, 0.4, 0.2, 1.2))

            if random.random() < 0.35:               # change direction with a short overlap
                nxt = random.choice([d for d in DIRECTIONS if d != held])
                for key in nxt:
                    inputs.press(key)
                wait(random.uniform(0.03, 0.08))
                for key in held:
                    inputs.release(key)
                held = nxt
                wait(human_time(0.7, 0.5, 0.2, 2.0))
        finally:
            for key in held:
                inputs.release(key)
        self.last_move = time.monotonic()

    def strafe(self):
        side = random.choice(['a', 'd'])
        for _ in range(random.randint(2, 4)):
            hold([side], human_time(0.35, 0.4, 0.12, 0.9))
            wait(human_time(0.08, 0.4, 0.03, 0.3))
            side = 'd' if side == 'a' else 'a'
        self.last_move = time.monotonic()

    def jump(self):
        """One jump, or a quick double hop, sometimes moving forward with it."""
        forward = random.random() < 0.5
        if forward:
            inputs.press('w')
        try:
            for i in range(random.choice([1, 1, 2])):
                if i:
                    wait(human_time(0.6, 0.3, 0.4, 1.0))  # land before jumping again
                hold([Key.space], random.uniform(0.08, 0.18))
            wait(human_time(0.4, 0.4, 0.2, 0.9))
        finally:
            if forward:
                inputs.release('w')
        if forward:
            self.last_move = time.monotonic()

    def shoot(self):
        """Fire 1-3 shots, usually aimed, sometimes nudging the aim between them."""
        aimed = random.random() < 0.7
        if aimed:
            inputs.mouse_down('right')
        try:
            if aimed:
                wait(human_time(0.3, 0.4, 0.12, 0.8))
            for i in range(random.choice([1, 1, 2, 3])):
                if i and self.still_budget() < 2:
                    break
                if i:
                    if random.random() < 0.5:
                        human_look(random.gauss(0, 25), random.gauss(0, 10))
                    wait(human_time(0.25, 0.4, 0.1, 0.6))
                fire_once()
                self.last_shot = time.monotonic()
            wait(human_time(0.3, 0.5, 0.05, 1.0))
        finally:
            if aimed:
                inputs.mouse_up('right')
        self.last_shot = time.monotonic()

    def fidget(self):
        action = random.choice(['switch', 'switch_back', 'inspect', 'aim', 'click',
                                'crouch', 'jump'])
        if action == 'click':                         # single click (never in menus)
            fire_once()
        elif action == 'switch':
            hold([random.choice(['1', '2'])], human_time(0.1, 0.25, 0.05, 0.25))
        elif action == 'switch_back':
            hold(['2'], human_time(0.1, 0.25, 0.05, 0.25))
            wait(min(human_time(1.2, 0.5, 0.4, 4), self.still_budget()))
            hold(['1'], human_time(0.1, 0.25, 0.05, 0.25))
        elif action == 'inspect':
            hold(['i'], human_time(0.4, 0.3, 0.2, 0.8))
        elif action == 'aim':
            hold_mouse('right', min(human_time(0.8, 0.5, 0.3, 3), self.still_budget()))
        elif action == 'crouch':
            hold(['c'], human_time(0.25, 0.3, 0.12, 0.5))
        elif action == 'jump':
            hold([Key.space], random.uniform(0.08, 0.15))

    # -- main loop ----------------------------------------------------------
    def run(self):
        rest = [(self.idle, 15), (self.zone_out, 2)]
        active = [(self.walk, 30), (self.glance, 18), (self.shoot, 12), (self.look_around, 8),
                  (self.strafe, 8), (self.jump, 8), (self.fidget, 7)]

        while wait_until_active():
            self.energy = min(1.6, max(0.5, self.energy + random.gauss(0, 0.05)))

            # Hard limits first so the game never sees us idle for too long.
            if self.still_budget() < self.reserve():
                action = self.walk
            elif time.monotonic() - self.last_shot > MAX_NO_SHOT - 10:
                action = self.shoot
            else:
                options = ([(f, w / self.energy) for f, w in rest] +
                           [(f, w * self.energy) for f, w in active])
                action = random.choices([f for f, _ in options], [w for _, w in options])[0]

            action()
            wait(min(human_time(0.4 / self.energy, 0.6, 0.05, 3), self.still_budget()))


def human_player():
    HumanPlayer().run()


HUMAN_MODE = [human_player]


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def run_task(task):
    """Run one action loop; if it crashes, stop everything instead of idling silently."""
    try:
        task()
    except Exception:
        traceback.print_exc()
        print(f"{task.__name__} crashed - stopping so you notice (you'd get kicked otherwise).")
        stop_event.set()


def toggle_pause():
    if running.is_set():
        running.clear()
        inputs.release_all()
    else:
        running.set()


def on_hotkey(key):
    if key == STOP_KEY:
        stop_event.set()
    elif key == PAUSE_KEY and started.is_set():
        toggle_pause()


# --------------------------------------------------------------------------- #
# Starting and stopping (used by app.py)
# --------------------------------------------------------------------------- #
_threads = []


def _spawn(target, *args):
    t = threading.Thread(target=target, args=args, daemon=True)
    t.start()
    _threads.append(t)


def is_started():
    """True while a session's threads are still running."""
    return any(t.is_alive() for t in _threads)


def start(game='', delay=5, dry_run=False):
    """Start a session in background threads and return right away.
    dry_run: only detect and report states and clicks; send no input at all."""
    global DRY_RUN, rules, game_hwnd, active_rules_file, active_game
    stop()
    if is_started():
        print("Waiting for the previous screen scan to finish. Start again once it stops.")
        return
    reader.latest = None
    reader.wanted.clear()
    reader.soon.clear()
    reader.last_scan_duration = None
    stop_event.clear()
    running.set()
    started.clear()
    no_menu.clear()  # nothing goes out until the state machine says PLAYING
    focused.clear()
    game_hwnd = None
    active_rules_file = None
    active_game = None
    DRY_RUN = dry_run
    problem = text_recognition_problem()
    if problem:
        print(f"Warning: {problem}")

    rules = {'screens': [], 'never_click_if_seen': []}
    game_window.reset()
    stats.update(started=time.monotonic(), clicks=0, matches=0, kicks=0, unknown=0, playing=0.0,
                 match_time=0.0, last_match=None)
    match['start'] = None
    match['over_at'] = None
    match.update(players=None, scoreboard=None, scoreboard_at=0.0, tries=0, window=None)
    in_unknown.clear()
    session['id'] = None
    if not dry_run:
        try:
            session['id'] = local_db.start_session(time.time())
        except local_db.sqlite3.Error as e:
            print(f"   Couldn't save the session: {e}")
    tasks = [] if dry_run else list(HUMAN_MODE)

    game = game.strip()
    if game and not profile_path(game):
        print(f"Warning: no rules profile for {game}. Add one or clear the game setting for automatic detection.")
    if dry_run:
        print("Test mode: nothing is sent. Go through the menus and watch the state.")

    enter_state(STARTING)
    _spawn(watch_focus, game)
    _spawn(reader.run)
    _spawn(run_state_machine)
    if not dry_run:
        _spawn(inputs.keep_menu_cursor_visible)
    _spawn(_countdown, delay, tasks)


def _countdown(delay, tasks):
    for remaining in range(delay, 0, -1):
        enter_state(STARTING, f"{remaining}s, switch to the game")
        if not wait(1):
            return
    started.set()
    for task in tasks:
        _spawn(run_task, task)
    if tasks:
        print("Running. F8 = pause/resume, F9 = stop.")


def stop():
    """Stop the session, wait for its threads and release everything."""
    global game_hwnd
    stop_event.set()
    deadline = time.monotonic() + 3
    for t in list(_threads):
        if t is not threading.current_thread():
            t.join(max(0.0, deadline - time.monotonic()))
    _threads[:] = [t for t in _threads if t.is_alive()]
    focused.clear()
    game_hwnd = None
    inputs.release_all()
    end_match('stopped')  # count the time of a match that was still going
    flush_pending()  # a finished match still waiting for its final scoreboard goes out as is
    save_session(close=True)
    if current_state()[0] != STOPPED:
        enter_state(STOPPED)
        print("Stopped; all keys released.")
