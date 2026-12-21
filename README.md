<img src="assets/icon.png" width="96" alt="">

# anti-afk-bot

Plays for you while you're away, so Call of Duty doesn't kick you for inactivity.
Supports **Modern Warfare 4** and **Black Ops 6**.

> Using automation in online games may break the game's terms of service and can get your
> account banned. Use it at your own risk.

## What it does

- Moves, looks around and shoots during a match, like a player would.
- Gets through the menus on its own: queues the next match, picks a class, dismisses
  reports and the inactivity notice.
- Never clicks anything in the store or on purchase screens.
- Keeps a history of every match it played.
- Shows your skill rating from your Activision data export, and when to play normally
  or stand AFK (**Skill rating** tab).

## Get started

1. Download the **-windows.zip** from the [latest release](https://github.com/metalglove/anti-afk-bot/releases/latest).
2. Unzip it to your Desktop or Documents (not Program Files, or it can't update itself).
3. Start **AntiAFK.exe**. If Windows says "Windows protected your PC", click
   **More info** → **Run anyway**.
4. Set the game to **Borderless** or **Windowed**.
5. Click **Test run** and switch to the game to check it recognizes the menus. Then
   **Stop**, **Start**, and switch to the game within 5 seconds.

In the game, **F8** pauses or resumes the bot and **F9** stops it.

## Leaderboard

The app shares the matches it plays with the public leaderboard at
[reverseboost.me](https://reverseboost.me). It sends each match's game, start, length and
result, the names and teams on its scoreboard (the bot opens the scoreboard with **Tab**
for a moment), and each AFK session (Start to Stop). Matches you played before are sent
too. While the app is open, it also tells the server every 30 seconds what the bot is
doing (its state, the game, when the current match and session started, and the matches
this session), the app version and an ID of your PC. That ID is a scrambled form
(SHA-256) of the number Windows gave your PC; it can't be turned back into that number.
If you import your Activision data export, only the
skill rating of matches the leaderboard already has is sent; the export itself stays on
your computer.

On the public leaderboard you show up under a random name. The names on the scoreboard,
yours included, are sent to the leaderboard server, where only its maintainer can see them.

Sharing is on by default. Turn it off in **Settings → Share with the leaderboard**. It
stays off when you update the app or unzip a new copy. To have your data deleted, ask the
maintainer.

## Updates

When a new version is out, the app downloads it from reverseboost.me in the background when it starts (a blue
button at the top shows the progress). Once it's downloaded, the button says **Restart to
update to ...**: click it and the app updates and restarts itself. It never restarts on its
own, and asks first if the bot is running. Your settings and history are kept.

## Something went wrong?

| Problem | Fix |
| --- | --- |
| The bot does nothing in the game | Use Borderless or Windowed. If the game runs as administrator, run `AntiAFK.exe` as administrator too. |
| A screen isn't recognized | **Screens → Read screen**, switch to the game, and send the text it shows to the maintainer. |
| "Anti-AFK is already running" | Only one can run at a time. Use the window that's already open. |
| The update didn't work | Try again later. If it keeps happening, message [@glovali on Twitter](https://x.com/glovali). |
| Windows deletes the app | Some antivirus programs don't trust new apps. Download it again, or ask the maintainer. |

Your match history is kept in `%LOCALAPPDATA%\AntiAFK`, separate from the app folder.

## For developers

Use 64-bit Python 3.12 on Windows:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover tests -v
.\.venv\Scripts\python.exe app.py
```

- The screens the bot recognizes, and what it does on each, are in `rules.json` (MW4)
  and `profiles/<executable>.json` (other games). Use **Read screen** to see the text
  of a new screen, then add a rule for it.
- To release, push a version tag (`git tag v1.2.3 && git push origin v1.2.3`). GitHub
  Actions builds, tests and publishes it, and everyone's app offers the update.
