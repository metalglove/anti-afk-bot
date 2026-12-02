"""Reads an Activision data export (the "request your data" zip) on this computer.

The export has, per game, one row per multiplayer match with the skill rating the player
entered it with. This module keeps only the match columns below, never the rest of the
export (IP addresses, ids, devices and so on), and stores them in afk.db (local_db.py).
It then matches those rows to every match the bot recorded on this computer. While
sharing is on, only the skill of the matches the leaderboard has is sent: right away for
those it already has, by the uploader (stats_client) for those it gets later. The export
file itself never leaves the computer.

summary() turns a game's skill history into a suggestion. Matchmaking goes by about your
last AVERAGE_MATCHES matches, so it looks at their average: play normally while it is low,
stand AFK again once it is high, and otherwise keep doing what you were doing.
"""
import datetime as dt
import io
import math
import os
import threading
import time
import zipfile
from html.parser import HTMLParser
from typing import NamedTuple, Optional

import local_db
import stats_client

# Export section titles -> this app's game ids. Other titles are ignored.
GAME_TITLES = {
    'Call of Duty: Modern Warfare 4': 'cod.exe',
    'Call of Duty: Black Ops 6': 'cod24-cod.exe',
}
MATCH_SECTION = 'Multiplayer Match Data'
# The only export columns that are read; everything else is skipped while parsing.
COLUMNS = {
    'Match Start Timestamp': 'start', 'Match End Timestamp': 'end', 'Skill': 'skill',
    'Game Type': 'mode', 'Map': 'map', 'Match Outcome': 'outcome',
    'Score': 'score', 'Kills': 'kills', 'Deaths': 'deaths',
}
TIME_FORMAT = '%Y-%m-%d %H:%M:%S'  # UTC

# A recorded match's start (the first moment the bot was PLAYING) comes 10-60 s after the
# match really started, so the export row may start up to this much earlier or later.
MATCH_BEFORE, MATCH_AFTER = 180, 60
# Matches imported from matches.csv only know the minute they started (local time), so the
# real start is up to 60 s after it: the same window, 60 s wider at the end. Checked against
# a real export (2026-12-01): export start minus the minute was -20..+38 s for 90% of 191
# matches, and a late bot start (-110 s) only fits with this window.
MINUTE_BEFORE, MINUTE_AFTER = MATCH_BEFORE, MATCH_AFTER + 60
AVERAGE_MATCHES = 50  # matchmaking goes by about this many of your last matches
SERIES_MATCHES = 200
BAND_DAYS = 90
BAND_PERCENTILES = (25, 50)

_lock = threading.Lock()


class Match(NamedTuple):
    start: float            # unix seconds (UTC)
    end: float
    skill: int
    mode: str
    map: str
    outcome: str
    score: Optional[int]
    kills: Optional[int]
    deaths: Optional[int]


# -- reading the export ---------------------------------------------------------

class _ExportParser(HTMLParser):
    """Collects the wanted columns of the match tables under known game titles."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.heading_tag = None
        self.heading = ''
        self.title = self.section = ''
        self.in_table = False
        self.wanted = False      # this table is a match table of a known game
        self.columns = None      # cell index -> our key, once the header row is read
        self.row = None
        self.cell = None
        self.cells = 0
        self.rows = {}           # game id -> list of {key: text}
        self.tables = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('h1', 'h2'):
            self.heading_tag, self.heading = tag, ''
        elif tag == 'table':
            self.in_table = True
            self.wanted = self.title in GAME_TITLES and self.section.startswith(MATCH_SECTION)
            self.columns = None
        elif tag == 'tr' and self.in_table and self.wanted:
            self.row, self.cells = {}, 0
        elif tag in ('td', 'th') and self.row is not None:
            keep = self.columns is None or self.cells in self.columns
            self.cell = '' if keep else None

    def handle_endtag(self, tag):
        if tag == self.heading_tag:
            text = ' '.join(self.heading.split())
            if tag == 'h1':
                self.title, self.section = text, ''
            else:
                self.section = text
            self.heading_tag = None
        elif tag in ('td', 'th') and self.row is not None:
            if self.cell is not None:
                text = ' '.join(self.cell.split())
                if self.columns is None:
                    self.row[self.cells] = text
                elif self.cells in self.columns:
                    self.row[self.columns[self.cells]] = text
            self.cell = None
            self.cells += 1
        elif tag == 'tr' and self.row is not None:
            if self.columns is None:  # the header row
                self.columns = {i: COLUMNS[name] for i, name in self.row.items() if name in COLUMNS}
                if self.wanted:
                    self.tables += 1
            elif self.row:
                self.rows.setdefault(GAME_TITLES[self.title], []).append(self.row)
            self.row = None
        elif tag == 'table':
            self.in_table = self.wanted = False
            self.columns = None

    def handle_data(self, data):
        if self.heading_tag:
            self.heading += data
        if self.cell is not None:
            self.cell += data


def _read_html(path):
    """The export's HTML text, from the zip or from an unpacked .html file."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            pages = [n for n in archive.namelist() if n.lower().endswith(('.html', '.htm'))]
            if not pages:
                raise ValueError("This zip has no report in it. Choose the zip Activision sent you.")
            page = max(pages, key=lambda n: archive.getinfo(n).file_size)
            with archive.open(page) as f:
                return io.TextIOWrapper(f, encoding='utf-8', errors='replace').read()
    with open(path, encoding='utf-8', errors='replace') as f:
        return f.read()


def _timestamp(text):
    return dt.datetime.strptime(text, TIME_FORMAT).replace(tzinfo=dt.timezone.utc).timestamp()


def _number(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _match(row):
    """A parsed row, or None if it lacks a start, an end or a skill."""
    try:
        start, end = _timestamp(row['start']), _timestamp(row['end'])
        skill = float(row['skill'])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(skill):
        return None
    return Match(start, end, int(round(skill)), row.get('mode', ''), row.get('map', ''),
                 row.get('outcome', ''), _number(row.get('score')), _number(row.get('kills')),
                 _number(row.get('deaths')))


def load_export(path):
    """Match rows per game id from an Activision export (.zip or .html), oldest first,
    without duplicates. Raises ValueError if it has no match tables of a supported game."""
    try:
        html = _read_html(path)
    except (OSError, zipfile.BadZipFile) as e:
        raise ValueError(f"Couldn't open {os.path.basename(path)}: {e}")
    parser = _ExportParser()
    parser.feed(html)
    parser.close()
    if not parser.tables:
        games = ', '.join(GAME_TITLES)
        raise ValueError(f"No multiplayer match data for {games} in {os.path.basename(path)}. "
                         "Choose the zip from your Activision data request.")
    result = {}
    for game, rows in parser.rows.items():
        seen, matches = set(), []
        for row in rows:
            match = _match(row)
            if match is None or (match.start, match.end, match.skill) in seen:
                continue  # the export repeats some matches
            seen.add((match.start, match.end, match.skill))
            matches.append(match)
        matches.sort(key=lambda m: m.start)
        result[game] = matches
    return result


# -- local history ---------------------------------------------------------------

def match_lobbies(rows, lobbies):
    """Pair local matches ("lobbies": {'id', 'started_at', 'precise'?}) with export rows of
    their game: {match id: row index}. A row counts when it starts between MATCH_BEFORE s
    before and MATCH_AFTER s after the match (MINUTE_BEFORE / MINUTE_AFTER around the minute
    for matches imported from matches.csv); the closest pairs win and every row is used once."""
    pairs = []
    for lobby in lobbies:
        try:
            started = float(lobby['started_at'])
        except (KeyError, TypeError, ValueError):
            continue
        if lobby.get('precise', True):
            low, high = started - MATCH_BEFORE, started + MATCH_AFTER
        else:
            low, high = started - MINUTE_BEFORE, started + MINUTE_AFTER
        for i, row in enumerate(rows):
            if low <= row['start'] <= high:
                pairs.append((abs(row['start'] - started), lobby['id'], i))
    pairs.sort()
    matched, used = {}, set()
    for _, lobby_id, i in pairs:
        if lobby_id not in matched and i not in used:
            matched[lobby_id] = i
            used.add(i)
    return matched


def _sharing_on():
    return (stats_client.available() and stats_client.enabled.is_set()
            and bool(stats_client.load_identity().get('client_id')))


def import_export(path):
    """Read an export, add it to afk.db and match it to the matches the bot recorded. The
    skill of the matches the leaderboard has (now or once it gets them) waits in afk.db for
    the uploader; when sharing is on, a first request (up to stats_client.SKILL_BATCH) goes
    right away. Blocking.
    report['sent']: how many were sent now; report['pending']: how many still wait."""
    export = load_export(path)
    report = {'games': {}, 'sent': 0, 'send_error': None, 'pending': 0}
    with _lock:
        for game, matches in export.items():
            new = local_db.add_skill_rows(game, matches)
            rows = local_db.skill_rows(game)
            matched = match_lobbies(rows, local_db.matches(game))
            local_db.link_skills(game, {match_id: rows[i]['row_id'] for match_id, i in matched.items()})
            report['games'][game] = {'matches': len(matches), 'new': new,
                                     'latest_skill': rows[-1]['skill'] if rows else None,
                                     'matched_lobbies': len(matched)}
        local_db.set_skill_imported(time.time())

    if _sharing_on() and stats_client.pending_skill_count():
        # One request right away; the uploader sends the rest, so this doesn't hold it up.
        sent, error = stats_client.send_pending_skills(max_batches=1)
        report['sent'] = sent
        if error is not None and error.status == 429:
            minutes = max(1, round((error.retry_after or 600) / 60))
            report['send_error'] = (f"The leaderboard is busy; the rest of the skill ratings go out by themselves "
                                    f"in about {minutes} minute{'s' if minutes != 1 else ''}.")
        elif error is not None and stats_client.unreachable(error.status):
            report['send_error'] = "Couldn't reach the leaderboard; the skill ratings go out by themselves later."
        elif error is not None:
            report['send_error'] = (f"The leaderboard didn't take the skill ratings: "
                                    f"{error.message or error.error or error.status}")
        stats_client.wake()  # the uploader sends what's left as soon as the server allows
    report['pending'] = stats_client.pending_skill_count()
    return report


# -- summary --------------------------------------------------------------------

def games():
    """Game ids that have a skill history."""
    return local_db.skill_games()


def last_import():
    """When an export was last imported (unix seconds), or None if there's none. Exports
    imported before this was recorded count from their newest match: the export was made
    after it, so it's at least that old."""
    recorded = local_db.skill_imported_at()
    if recorded is not None:
        return recorded
    newest = [rows[-1]['start'] for rows in (local_db.skill_rows(game) for game in local_db.skill_games()) if rows]
    return max(newest) if newest else None


def _percentile(values, p):
    values = sorted(values)
    position = (len(values) - 1) * p / 100
    low = math.floor(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def _slope(values):
    n = len(values)
    if n < 2:
        return None
    mean_x, mean_y = (n - 1) / 2, sum(values) / n
    var = sum((x - mean_x) ** 2 for x in range(n))
    return sum((x - mean_x) * (y - mean_y) for x, y in enumerate(values)) / var


def rolling_averages(values, window=AVERAGE_MATCHES):
    """For each value, the average of it and the ones before it, `window` at most."""
    averages, total = [], 0.0
    for i, value in enumerate(values):
        total += value
        if i >= window:
            total -= values[i - window]
        averages.append(total / min(i + 1, window))
    return averages


def summary(game_id, low=None, high=None):
    """The game's skill history and what to do next, judged by the average rating of the
    last AVERAGE_MATCHES matches: 'play' (it's low: play normally), 'afk' (it's high: stand
    AFK again) or 'keep' (carry on). The band defaults to the 25th and 50th percentile of
    that average over the last 90 days. 'series' is the last SERIES_MATCHES matches as
    (start, rating, the bot stood AFK in it), with each one's running average in 'averages'."""
    rows = local_db.skill_rows(game_id)
    if not rows:
        return {'latest': None, 'latest_at': None, 'average': None, 'trend': None, 'band': None,
                'recommendation': None, 'series': [], 'averages': [], 'matches': 0, 'afk_matches': 0}
    latest = rows[-1]
    skills = [r['skill'] for r in rows]
    averages = rolling_averages(skills)
    since = latest['start'] - BAND_DAYS * 86400
    recent = [a for a, r in zip(averages, rows) if r['start'] >= since]
    band_low = low if low is not None else _percentile(recent, BAND_PERCENTILES[0])
    band_high = high if high is not None else _percentile(recent, BAND_PERCENTILES[1])
    average = averages[-1]
    if average <= band_low:
        recommendation = 'play'
    elif average >= band_high:
        recommendation = 'afk'
    else:
        recommendation = 'keep'
    return {'latest': latest['skill'], 'latest_at': latest['start'], 'average': average,
            'trend': _slope(skills[-AVERAGE_MATCHES:]),
            'band': (band_low, band_high), 'recommendation': recommendation,
            'series': [(r['start'], r['skill'], r['match_id'] is not None) for r in rows[-SERIES_MATCHES:]],
            'averages': averages[-SERIES_MATCHES:],
            'matches': len(rows), 'afk_matches': sum(r['match_id'] is not None for r in rows)}
