<img src="assets/icon.png" width="96" alt="">

# anti-afk-bot

Keeps you from getting kicked for inactivity while you're away from the game.

> Using automation in online games may break the game's terms of service and can get your
> account banned. Use it at your own risk.

## Getting started (step by step)

You don't need to install anything else. Steps 1 and 2 are only needed once.

### 1. Download the app

1. Go to the [latest release](https://github.com/metalglove/anti-afk-bot/releases/latest).
2. Under **Assets**, click the file whose name ends in **-windows.zip** (for example
   `AntiAFK-v1.0.0-windows.zip`). It downloads to your Downloads folder.

### 2. Unzip it

1. Open your Downloads folder, right-click the ZIP and choose **Extract All...**.
2. Choose where to put it. Your **Desktop** or **Documents** is best (not "Program Files",
   because then the app can't update itself). Click **Extract**.
3. You now have a folder called `AntiAFK`. Keep everything in it together.

Tip: right-click `AntiAFK.exe` and choose **Send to → Desktop (create shortcut)** so you can
start it from your desktop.

### 3. Start the app

Double-click **AntiAFK.exe** in the `AntiAFK` folder. The Anti-AFK window opens.

The first time, Windows may show a blue box saying **"Windows protected your PC"**. That's
because the app is new and not from a big company. Click **More info**, then **Run anyway**.
You only have to do this once (and once more after an update, sometimes).

### 4. Use it

1. Start the game and set its display mode to **Borderless** or **Windowed** (not
   Fullscreen), so the bot can read the screen.
2. In the app, click **Test run** and switch to the game. The bot reads the screens and
   shows in the Activity log what it *would* do, without touching anything. Check that the
   menus are recognized.
3. Happy with it? Click **Stop**, then **Start**, and switch to the game within 5 seconds.

| Key (in the game) | What it does |
| --- | --- |
| F8 | Pause / resume the bot |
| F9 | Stop the bot |

With **Settings → Game** blank, the bot selects the first supported game you bring to
the foreground after starting. It pauses when that game loses focus. Stop and start
again to switch games. You can enter an executable to restrict detection to that game.
Older settings that saved `cod.exe` as the default switch to automatic detection on upgrade.

### Updates

The app checks for a new version every time it starts. When there is one, a blue
**Update to ...** button shows at the top of the window:

1. Click it, then click **Yes**.
2. Wait a few seconds. The app closes, updates, and opens again by itself.

Your settings and match history are kept. You can also check yourself under
**Settings → Check for updates**.

### Something went wrong?

| Problem | Fix |
| --- | --- |
| "Windows protected your PC" | Click **More info**, then **Run anyway**. |
| Windows says the file is a virus or deletes it | Some antivirus programs don't trust new apps. Download it again from the release page; if it keeps happening, ask whoever maintains the bot. |
| The bot does nothing in the game | Use Borderless or Windowed mode. If the game runs as administrator, close the app, right-click `AntiAFK.exe` and choose **Run as administrator**. |
| The update says it can't write to the folder | Move the whole `AntiAFK` folder to your Desktop or Documents and start it from there. |
| The update didn't work | Download the newest ZIP from the [release page](https://github.com/metalglove/anti-afk-bot/releases/latest) and unzip it over your old `AntiAFK` folder (choose to replace the files). |
| A screen isn't recognized | Open the **Screens** page, press **Read screen**, switch to the game, and send the text it shows to whoever maintains the bot. |
| "Anti-AFK is already running" | Only one Anti-AFK can run at a time. Use the window that's already open; it may be minimized or behind other windows. |

## The app

The app has five pages: **Dashboard** (what the bot is doing right now, a live state
diagram, stats and the activity log), **History** (recorded matches and totals by game),
**Skill rating** (coming soon), **Screens** (the known screens from `rules.json`, and
**Read screen** to check one) and **Settings** (game, start delay, menu read interval,
sharing with the leaderboard, and whether it runs as administrator). Settings are
remembered between runs.

Matches are saved in `afk.db`, a small database in `%LOCALAPPDATA%\AntiAFK\afk.db`
(paste that path into File Explorer's address bar to open it), with the detected game's
executable. It lives there, outside the `AntiAFK` app folder, so OneDrive doesn't sync it
and updates never touch it. That also means deleting the `AntiAFK` app folder no longer
deletes your match history: to remove the app completely, also delete the
`%LOCALAPPDATA%\AntiAFK` folder. **History → Open folder** opens it too.

Older versions wrote `matches.csv` next to `AntiAFK.exe` instead: on the first start
after updating, the app moves every row into `afk.db` (rows without a game are **MW4**,
`cod.exe`) and deletes `matches.csv` only after checking that every row is in the
database. If that can't finish, the CSV stays and the app tries again on the next start.

Running from source keeps `afk.db` next to the code, so development data stays apart
from the installed app's. Set `ANTIAFK_DATA_DIR` to use another folder.

An update replaces `rules.json` with the one from the new version. If you had changed
yours, the old one is saved as `rules.json.bak` next to it.
Updates also back up edited profiles they replace and keep profiles you added.

### Leaderboard

Sharing with the public leaderboard at [reverseboost.me](https://reverseboost.me) is **on
by default**; the first time the app starts it shows what is shared. Turn it off in
**Settings → Share with the leaderboard**. While it's on, after each finished match
(victory, defeat or tie) the app sends the AntiAFK server:

- the game,
- when the match started and how long it took,
- the result,
- the names and teams on the match's scoreboard, yours included. The server leaves your
  own name out of its player stats and never shows names publicly.

Matches you played before, or while sharing was off (including those in an old
`matches.csv`), are sent too, in the same batches. On the public leaderboard you appear
under a random name the server gives you (for example `Sleepy-Otter-4821`), never your
in-game name.

Getting that name makes your computer solve a small puzzle first, which can take up to
a minute. This makes fake accounts expensive. Matches are sent in batches of up to 100,
one batch a minute, and the server takes at most 480 matches a day per player. Matches
that can't be sent yet (the app was closed, you were offline, or the daily limit was
reached) wait in `afk.db`, however many there are, and go out as soon as the app is open
and the server takes them. `afk.db` also keeps your leaderboard identity. Updates keep it.

While sharing is on and the app is open, it also tells the server every 30 seconds
whether the bot is running: its state (playing, in a menu, paused, stopped...), the game,
when the current match and session started, and how many matches this session. That
lets the maintainer see who is AFKing right now. None of it is stored; turning sharing
off or closing the app sends a last "stopped".

To have everything you sent removed from the server, ask whoever maintains the bot.

To see who is playing, the bot opens the scoreboard with **TAB** for about a second,
30 seconds into each match, while it's playing. It reads the names under the scoreboard's
**PLAYER** columns (one table per team; the left or top one is your team), takes three
screenshots and keeps the names read in at least two. Then it checks that the scoreboard
closed. If your game toggles the scoreboard instead of showing it while TAB is held, it
presses TAB again. If the scoreboard doesn't show (you're dead, or a menu is open), the
bot tries again 20 seconds later, up to three times. The Activity log lists the names it
read (`Scoreboard: 12 players: ...`). Each game profile's `scoreboard` setting controls
this: the key, how long into the match, and the column header. Test run never presses
anything, so it only logs that it would read the scoreboard.

Neither game shows a scoreboard after the match on its own, so the bot also opens it once
the match is over: in **Black Ops 6** in the Winner's Circle, in **MW4** during **Best
Play** (after the VICTORY / DEFEAT banner). That read gives the final line-up (players who
joined late are added, those who left are kept), each player's numbers (score, kills,
objective score, time — whatever the game shows) and the two team scores. Numbers it can't
read clearly are left out rather than guessed. The match is queued for the leaderboard
after that read (`Final scoreboard: 12 players, final score 97-250`). If the scoreboard
doesn't open, or MW4 skips Best Play (the bot waits up to 30 seconds, and stops waiting as
soon as the After Action Report or the lobby shows up), the match is queued with the names
from the first read.

### Skill rating (coming soon)

Activision keeps a skill rating for every multiplayer match, and you can request a copy of
your data. A later version will read that export on your computer (it is never uploaded),
show your rating per game, and suggest when to play normally or stand AFK to bring it
down. The **Skill rating** page is a placeholder until then.

## Running from source (for developers)

Use 64-bit Python 3.12 on Windows, the same version used by CI. From the repository
root in PowerShell, create a virtual environment, install the pinned dependencies,
run the tests, and start the app.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover tests -v
.\.venv\Scripts\python.exe app.py
```

Running from source doesn't update itself; use `git pull`.

## Making a release

Push a version tag, for example:

```
git tag v1.0.0
git push origin v1.0.0
```

GitHub Actions ([`.github/workflows/release.yml`](.github/workflows/release.yml)) builds
`AntiAFK.exe` with PyInstaller, checks that it starts, zips the `AntiAFK` folder as
`AntiAFK-v1.0.0-windows.zip` and publishes it as a GitHub release. Everyone's app then
offers the update the next time it starts. Versions are compared as numbers, so always
tag a higher version than the last one. Every pull request also builds the app; it's
under **Artifacts** on the workflow run, for testing before a release.

### How the automatic update works

1. A few seconds after AntiAFK.exe starts, it asks GitHub for the latest release
   ([`updater.py`](updater.py)). If that version is higher than its own and the release has
   an `AntiAFK-v...-windows.zip`, a blue **Update to ...** button shows in the header.
   Without internet nothing happens. **Settings → Check for updates** does the same on demand.
2. Nothing installs by itself: the player clicks the button and confirms, so it never
   restarts during a game.
3. The app stops the bot, downloads the ZIP to a temporary folder and unpacks it, starts a
   small helper script, and closes.
4. The helper waits for the app to close, copies the new files over the `AntiAFK` folder
   (`settings.json` is kept, and an older version's `matches.csv` so the new version can
   import it; the match history in `%LOCALAPPDATA%\AntiAFK` isn't touched; a changed
   `rules.json` is saved as
   `rules.json.bak`), starts the new version and deletes the temporary folder.

If the folder can't be written to (for example under Program Files) or the download fails,
the app says so and links to the release page. Running from source never updates itself, so
anyone still on the Python version has to download the app once.

# How it works

## What the bot is doing

The Activity log on the Dashboard shows every state change with the time:

```
[21:04:12] SCREEN: kicked (clicking EXIT)   (after 3m10s PLAYING)
[21:04:16] SCREEN: main_menu (clicking QUICK PLAY)
[21:04:21] SCREEN: searching (waiting)
[21:05:31] SCREEN: class_select (pressing SPACE)
[21:05:34] RESUMING: playing in 1.5s   (after 1m18s SCREEN)
[21:05:35] PLAYING   (after 1s RESUMING)
```

```mermaid
flowchart TD
    start(["STARTING · countdown"]) --> play
    play(["PLAYING<br/>move, look, shoot"])

    play -- "VICTORY / DEFEAT on screen" --> over["match over<br/>banner, best play<br/><b>pause input</b>"]
    over --> report["after action report<br/><b>press ESC</b>"]
    report --> search
    play -- "ESC menu" --> pause["in-game menu<br/><b>press ESC</b>"]
    play -- "kicked for inactivity" --> kicked["kicked<br/><b>click EXIT</b>"]
    play -- "cursor shows, no rule matches" --> unknown["unknown menu or store<br/><b>send nothing</b>"]

    kicked --> main["main_menu<br/><b>click QUICK PLAY</b>"]
    main --> search["searching<br/><b>wait</b>"]
    search --> lobby["lobby / map voting<br/><b>wait</b>"]
    lobby -- "match loads" --> cls["class_select<br/><b>press SPACE</b>"]

    cls -- "cursor hidden" --> resume(["RESUMING<br/>wait 1.5s"])
    pause -- "cursor hidden" --> resume
    unknown -- "cursor hidden" --> resume
    resume --> play

    subgraph anytime["At any time"]
        direction LR
        paused(["F8 → PAUSED"])
        nf(["game not in front → NOT FOCUSED"])
        stopped(["F9 → STOPPED"])
    end

    classDef playing fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef clicks fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef waits fill:#f1f5f9,stroke:#64748b,color:#1e293b
    classDef danger fill:#ffedd5,stroke:#ea580c,color:#7c2d12
    classDef side fill:#fafafa,stroke:#a1a1aa,color:#3f3f46
    class play,resume playing
    class kicked,main,cls,report,pause clicks
    class search,lobby,over,start waits
    class unknown danger
    class paused,nf,stopped side
    style anytime fill:#ffffff,stroke:#d4d4d8,color:#52525b
```

| State | Meaning |
| --- | --- |
| STARTING | Countdown before it begins |
| PAUSED | You pressed F8 |
| NOT FOCUSED | The game isn't the window in front |
| PLAYING | In a match: the only state where it moves, shoots and presses keys |
| RESUMING | A menu just closed; it waits a moment before playing |
| SCREEN | A screen listed in `rules.json` (see below); it clicks that screen's button, presses its key, or waits. Also `post_match`: input stays paused from VICTORY / DEFEAT until the next match |
| MENU | A menu it doesn't know, or one showing STORE, PURCHASE etc.: it sends nothing |

## Match time

Each match is timed from the moment play starts until VICTORY / DEFEAT, the After Action
Report, a kick, or the main menu (or until you stop the bot mid-match). Finished matches are saved in
`afk.db`, so the total keeps adding up across runs. The app shows the session and
all-time totals on the Dashboard and every match on the **History** tab. Test runs aren't
recorded.

## Menus and the store

Input pauses whenever the mouse cursor is showing, which is how the game looks in menus,
the lobby and the store, so the bot can't click its way into a purchase. It resumes a
moment after the menu closes. Start a **Test run** and open a few menus to check that
the Dashboard says `Menu` there and `Playing` in a match.

### Which menu is it? (rules.json)

`cod.exe` uses `rules.json`. Other games use `profiles/<executable>.json`, with their
own ordered screen rules and purchase-screen phrases. For example,
`profiles/cod24-cod.exe.json` selects **Find a Match** in the Black Ops 6 Multiplayer
lobby. On Quick Play, it queues **Face Off Moshpit** when available and falls back to
**Find a Match**. Both options lead to **Searching for a Match**, where the bot waits.
This profile recognizes those screens even when the game hides the cursor.
On recognized click menus, it moves the cursor back and forth by three pixels
to keep it visible.
The bot also waits during lobby voting, the match countdown, map loading, and
Killcam. It dismisses the inactivity notice with **Exit** and records the kick.
If the match opens the Loadouts menu, the bot clicks **Default**, then **Enforcer**
in the loadout list. If the game spawns directly, the bot looks for the minimap compass
before entering gameplay. The score status and timer are a fallback in modes that show them.
The bot records **Victory**, **Defeat**, or **Tie**, waits through **Best Play** and **Winner's Circle**, and
dismisses **Progression** with **Esc** when the dismiss prompt appears.
It waits through the **After Action Report** and automatic lobby countdown.
Use **Screens → Read screen**, then switch to the game within three seconds to capture
its OCR text.

For additional profiles, mark a screen with `"pre_match": true` if it leads into a
new match. Use `"match_result"` with `"victory"`, `"defeat"`, `"tie"`, `"over"`, `"left"`, or
`"kicked"` to record an outcome. The existing `cod.exe` rules retain their defaults.

While a menu is open, the bot takes a screenshot of the game window and reads the text on
it: as soon as the menu opens, right after each click, and every 3 seconds in between
(**Menu read interval** in Settings). During a match
it only reads every 5 seconds to spot the end of the match (see below). `rules.json` says
which screen has which words and what to do there:

```json
{"name": "kicked",       "if_seen": ["KICKED FOR INACTIVITY"],  "click": "EXIT"},
{"name": "searching",    "if_seen": ["SEARCHING FOR A MATCH"]},
{"name": "main_menu",    "if_seen": ["QUICK PLAY", "FEATURED"], "click": "QUICK PLAY"},
{"name": "main_menu_hardcore", "if_seen": ["HARDCORE", "FEATURED"], "click": "HARDCORE"},
{"name": "report",       "if_seen": ["AFTER ACTION REPORT"],    "press": "ESC"},
{"name": "pause_menu",   "if_seen": ["RETURN TO GAME", "LEAVE MATCH"], "press": "ESC"},
{"name": "class_select", "if_seen": ["SELECT CLASS"],           "press": "SPACE"}
```

A screen matches when all its `if_seen` words are on screen; the bot then clicks the text
in `click` (wherever it is), presses the key in `press`, or just waits if it has neither. It never clicks while any
word in `never_click_if_seen` (STORE, PURCHASE, BUY, COD POINTS...) is visible, and a menu
that matches no rule gets no input at all. Because it reads words instead of pixel
positions, it works at any resolution or window size.

Rules with `"in_match": true` are also checked during a match, every 5 seconds, even
without a cursor. The VICTORY and DEFEAT banners are set up this way, so the bot stops
moving and shooting as soon as a match ends. These rules only pause input; they never click.
The BEST PLAY replay after the banner is one too (`best_play`); it only shows after a match.

After VICTORY / DEFEAT the bot stays in `post_match` with input paused until a pre-match
screen (searching, lobby, class select, main menu) shows up, so the screens after the banner
aren't mistaken for a new match. If none shows up within 5 minutes it plays again anyway.

Rules are checked from top to bottom and the first match wins. The After Action Report
also shows "SEARCHING FOR A MATCH" in its corner, so its rules (`report_victory`,
`report_defeat`, `report`) come before `searching`, and `searching` comes before
`main_menu` so the bot never clicks QUICK PLAY while a search is running. If Hardcore is
selected, the big play button says HARDCORE instead of QUICK PLAY; `main_menu_hardcore`
clicks that one. When the text to click appears more than once, the bot clicks the
biggest one, so it's the big play button and not the small HARDCORE tag on a mode tile. The report
records the match as a victory or defeat (in case the bot missed the banner), then the
bot presses ESC to dismiss it.

The in-game menu (ESC during a match) is `pause_menu`: the bot presses ESC to go back into
the match. It never clicks there, so LEAVE MATCH and QUIT TO DESKTOP are never touched.
While you're tabbed out the game isn't in front, so the bot sends nothing at all.

A `press` has the same safety checks as a click: a fresh read must still show the same
screen, with no `never_click_if_seen` word on it.

To add a screen, open it in the game and click **Read screen** in the app. After 3 seconds it prints the text it sees and which
rule matches. Pick a few words that are only on that screen, add a rule with **Edit**, and
check it with a **Test run**. The screen has to be readable, so use borderless or windowed
mode, not exclusive fullscreen. The first read takes a few seconds while the text
recognition model loads.

### Games that draw their own menu cursor

Some games draw their own menu cursor and keep the Windows one hidden, so the cursor check
can't see their menus. For those, set `"ocr_menus": true` in the game's profile (as the
Black Ops 6 profile does): the bot then reads the screen all the time and only plays when
no known menu is showing.
