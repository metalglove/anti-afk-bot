"""Updates the downloaded app (AntiAFK.exe) from GitHub Releases.

check() asks GitHub for the latest release and returns it if it's newer than this
version. download() fetches its ZIP, checks its size (and SHA-256, when GitHub gives one)
and unpacks it in the temp folder (the app does that in the background as soon as it finds
the update; UpdateFlow decides when). apply() then starts a small script that waits for the
app to close, puts the current version aside, copies the new files over the app folder
(keeping settings.json, and an older version's matches.csv so the new version can import it;
the match history itself is in the AntiAFK folder under LOCALAPPDATA, outside the app
folder) and starts the new version. If copying fails it puts the old version back and starts
that instead. Running from source (python app.py) has no version, so it never offers updates.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

import net

try:
    from version import VERSION  # written by the release build
except ImportError:
    VERSION = 'dev'

REPO = 'metalglove/anti-afk-bot'
RELEASES_PAGE = f'https://github.com/{REPO}/releases/latest'
LATEST_API = f'https://api.github.com/repos/{REPO}/releases/latest'
ASSET_SUFFIX = '-windows.zip'
EXE_NAME = 'AntiAFK.exe'
KEEP_FILES = ('settings.json', 'matches.csv')  # the user's own files, never replaced
TIMEOUT = 15
DOWNLOAD_PREFIX = 'antiafk-update-'  # + version: the download's folder in the temp folder
READY_FILE = 'ready.txt'             # written once a download is complete and unpacked

# Run by cmd with: pid, new files folder, app folder, temp folder, exe name.
# Arguments (not text in the script) so folder names with accents work.
# Every decision is a plain `goto` (tests/test_updater.py walks it in Python): wait for the app
# to close (still open after a minute: change nothing), put the current version aside as .old,
# copy the new version in, and on any failure put the .old version back and start it.
# Robocopy's exit codes 0-7 mean success (files copied, extra files, ...); 8 and up mean some
# files couldn't be copied. The temp folder (the download) is only deleted after a swap that
# worked, so a failed one can be retried with the same download.
UPDATE_SCRIPT = r"""@echo off
setlocal
set "moved_internal=" & set "moved_exe=" & set "saved_rules=" & set "moved_profiles="
rem 1. Wait up to about a minute for the app to close.
set /a tries=0
:wait
tasklist /FI "PID eq %~1" /NH 2>nul | find "%~1" >nul || goto closed
set /a tries+=1
if %tries% geq 60 goto still_running
ping -n 2 127.0.0.1 >nul
goto wait
:still_running
rem The app is still open: change nothing and leave it running.
exit /b 1
:closed
rem 2. Delete .old copies an earlier update left behind. If one won't go, change nothing.
if exist "%~3\_internal.old\" rmdir /s /q "%~3\_internal.old"
if exist "%~3\_internal.old\" goto start_old
if exist "%~3\%~5.old" del /f /q "%~3\%~5.old"
if exist "%~3\%~5.old" goto start_old
if exist "%~3\rules.json.old" del /f /q "%~3\rules.json.old"
if exist "%~3\rules.json.old" goto start_old
if exist "%~3\profiles.old\" rmdir /s /q "%~3\profiles.old"
if exist "%~3\profiles.old\" goto start_old
rem 3. Keep a .bak of rules the user changed.
if exist "%~3\rules.json" (fc /b "%~3\rules.json" "%~2\rules.json" >nul 2>nul || copy /y "%~3\rules.json" "%~3\rules.json.bak" >nul)
if exist "%~2\profiles\" (
    for %%F in ("%~2\profiles\*.exe.json") do if exist "%~3\profiles\%%~nxF" (
        fc /b "%~3\profiles\%%~nxF" "%%~fF" >nul 2>nul || copy /y "%~3\profiles\%%~nxF" "%~3\profiles\%%~nxF.bak" >nul
    )
)
rem 4. Put the current version aside, so a failed copy can be undone.
set /a tries=0
:aside
ren "%~3\_internal" _internal.old && goto internal_aside
set /a tries+=1
if %tries% geq 10 goto start_old
ping -n 2 127.0.0.1 >nul
goto aside
:internal_aside
set moved_internal=1
if not exist "%~3\%~5" goto exe_aside
ren "%~3\%~5" "%~5.old" || goto restore
set moved_exe=1
:exe_aside
if not exist "%~3\rules.json" goto rules_aside
copy /y "%~3\rules.json" "%~3\rules.json.old" >nul || goto restore
set saved_rules=1
:rules_aside
if not exist "%~3\profiles\" goto profiles_aside
ren "%~3\profiles" profiles.old || goto restore
set moved_profiles=1
robocopy "%~3\profiles.old" "%~3\profiles" /E /R:10 /W:1 /NFL /NDL /NJH /NJS >nul
if errorlevel 8 goto restore
:profiles_aside
rem 5. Copy the new version in.
robocopy "%~2\_internal" "%~3\_internal" /MIR /R:10 /W:1 /NFL /NDL /NJH /NJS >nul
if errorlevel 8 goto restore
if not exist "%~2\profiles\" goto new_profiles
robocopy "%~2\profiles" "%~3\profiles" *.exe.json /IS /IT /R:10 /W:1 /NFL /NDL /NJH /NJS >nul
if errorlevel 8 goto restore
:new_profiles
robocopy "%~2" "%~3" /R:10 /W:1 /XD _internal /XF settings.json matches.csv /NFL /NDL /NJH /NJS >nul
if errorlevel 8 goto restore
goto done
:restore
rem Copying failed: put the old version back. The download stays for another try.
set /a tries=0
:restore_internal
if not defined moved_internal goto restore_rest
if exist "%~3\_internal\" rmdir /s /q "%~3\_internal"
ren "%~3\_internal.old" _internal && goto restore_rest
set /a tries+=1
if %tries% geq 10 goto restore_rest
ping -n 2 127.0.0.1 >nul
goto restore_internal
:restore_rest
if defined moved_exe del /f /q "%~3\%~5" 2>nul
if defined moved_exe ren "%~3\%~5.old" "%~5"
if defined saved_rules move /y "%~3\rules.json.old" "%~3\rules.json" >nul
if defined moved_profiles rmdir /s /q "%~3\profiles"
if defined moved_profiles ren "%~3\profiles.old" profiles
:start_old
rem The app closed but wasn't updated: start the old version again.
start "" "%~3\%~5"
exit /b 1
:done
rem 6. It worked: delete the old version, start the new one and delete the temp folder.
rmdir /s /q "%~3\_internal.old"
if defined moved_exe del /f /q "%~3\%~5.old"
if defined saved_rules del /f /q "%~3\rules.json.old"
if defined moved_profiles rmdir /s /q "%~3\profiles.old"
start "" "%~3\%~5"
(goto) 2>nul & rmdir /s /q "%~4"
"""


def is_app_build():
    """True when running as the downloaded AntiAFK.exe (not from source)."""
    return getattr(sys, 'frozen', False) and parse_version(VERSION) is not None


def app_dir():
    return os.path.dirname(sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(__file__))


def parse_version(text):
    """'v1.2.3' or '1.2.3' -> (1, 2, 3); None if it isn't a plain version."""
    m = re.fullmatch(r'v?(\d+)\.(\d+)(?:\.(\d+))?', (text or '').strip())
    return tuple(int(part or 0) for part in m.groups()) if m else None


def _get(url, accept='application/vnd.github+json'):
    request = urllib.request.Request(url, headers={'Accept': accept, 'User-Agent': 'AntiAFK-updater'})
    return net.urlopen(request, timeout=TIMEOUT)


def restore_bo6_profile(profiles_dir):
    """Restore the released BO6 profile if the updater skipped it."""
    filename = 'cod24-cod.exe.json'
    target = os.path.join(profiles_dir, filename)
    if os.path.exists(target):
        return False
    bundled = os.path.join(getattr(sys, '_MEIPASS', ''), 'profiles', filename)
    if os.path.isfile(bundled):
        with open(bundled, 'rb') as f:
            payload = f.read()
    else:
        url = f'https://raw.githubusercontent.com/{REPO}/refs/tags/v{VERSION}/profiles/{filename}'
        with _get(url, accept='application/json') as response:
            payload = response.read(65537)
    if len(payload) > 65536:
        raise ValueError('BO6 rules profile is too large')
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get('screens'), list) or not data['screens']:
        raise ValueError('BO6 rules profile has no screens')

    os.makedirs(profiles_dir, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=profiles_dir, delete=False) as f:
            temporary = f.name
            f.write(payload)
        try:
            os.rename(temporary, target)  # Windows refuses to replace a file created meanwhile.
        except FileExistsError:
            return False
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return True


def pick_update(release, current=VERSION):
    """The update in a GitHub release (API JSON), or None if it's not newer or has no ZIP."""
    latest, have = parse_version(release.get('tag_name')), parse_version(current)
    if latest is None or have is None or latest <= have:
        return None
    for asset in release.get('assets', []):
        if asset.get('name', '').lower().endswith(ASSET_SUFFIX):
            return {'version': release['tag_name'].lstrip('v'), 'url': asset['browser_download_url'],
                    'size': asset.get('size', 0), 'digest': asset.get('digest'),
                    'page': release.get('html_url', RELEASES_PAGE)}
    return None


def check():
    """The newer release as a dict (version, url, size, page), or None. Raises OSError/ValueError
    when GitHub can't be reached."""
    with _get(LATEST_API) as response:
        return pick_update(json.load(response))


def can_write(folder):
    """True if new files can be put in the app folder (not e.g. Program Files)."""
    probe = os.path.join(folder, '.update-check')
    try:
        with open(probe, 'w'):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


def find_app_folder(root):
    """The folder inside an unpacked ZIP that holds AntiAFK.exe."""
    for folder, _, files in os.walk(root):
        if EXE_NAME in files:
            return folder
    return None


def download_dir(update):
    """The temp folder an update is downloaded and unpacked into: one per version, so a finished
    download is found again (also after the app restarts). The update script deletes it."""
    return os.path.join(tempfile.gettempdir(), f"{DOWNLOAD_PREFIX}{update['version']}")


def downloaded(update):
    """The folder holding this update, completely downloaded and unpacked, or None."""
    work = download_dir(update)
    try:
        with open(os.path.join(work, READY_FILE)) as f:
            if f.read().strip() != update['url']:
                return None
    except OSError:
        return None
    return work if find_app_folder(os.path.join(work, 'new')) else None


def remove_old_downloads(keep=None):
    """Delete other versions' download folders (a version that was skipped, a download that
    stopped halfway). Everything in them was copied already or is no longer wanted."""
    root = tempfile.gettempdir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        path = os.path.join(root, name)
        if name.startswith(DOWNLOAD_PREFIX) and path != keep and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)


def download(update, progress=None):
    """Download and unpack the update into its temp folder, ready for apply(); returns that
    folder. A download that finished before is reused. Raises OSError/ValueError (or
    zipfile.BadZipFile) on failure, after deleting the half-done folder. progress(fraction)
    is called while downloading."""
    target = app_dir()
    if not can_write(target):
        raise OSError(f"Can't write to {target}. Move the AntiAFK folder to your Desktop or "
                      f"Documents and start it from there.")
    work = downloaded(update)
    if work:
        if progress:
            progress(1.0)
        return work
    work = download_dir(update)
    remove_old_downloads(keep=work)
    shutil.rmtree(work, ignore_errors=True)  # a download that didn't finish
    try:
        os.makedirs(work, exist_ok=True)
        zip_path = os.path.join(work, 'update.zip')
        fetch(update, zip_path, progress)
        unpacked = os.path.join(work, 'new')
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(unpacked)
        os.remove(zip_path)
        source = find_app_folder(unpacked)
        if source is None:
            raise ValueError(f"The download doesn't contain {EXE_NAME}.")
        for name in KEEP_FILES:  # a release never ships these, but don't overwrite them if it does
            path = os.path.join(source, name)
            if os.path.exists(path):
                os.remove(path)
        with open(os.path.join(work, READY_FILE), 'w') as f:  # written last: the download is complete
            f.write(update['url'])
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)  # never leave half a download (~100 MB) behind
        raise
    return work


def fetch(update, zip_path, progress=None):
    """Download the update's ZIP to zip_path and check it's the file the release lists: its
    size, and its SHA-256 when GitHub gives one. Raises ValueError if not (the caller deletes it)."""
    expected = update.get('size') or 0
    digest = (update.get('digest') or '').lower()
    sha256 = hashlib.sha256()
    with _get(update['url'], accept='application/octet-stream') as response, open(zip_path, 'wb') as out:
        total = expected or int(response.headers.get('Content-Length') or 0)
        done = 0
        while chunk := response.read(256 * 1024):
            done += len(chunk)
            if total and done > total:
                break  # more than the release's file: wrong or damaged, stop right away
            out.write(chunk)
            sha256.update(chunk)
            if progress and total:
                progress(min(done / total, 1.0))
    if total and done != total:
        raise ValueError(f"The download is incomplete or damaged ({done:,} bytes instead of {total:,}). "
                         f"Try again.")
    if digest.startswith('sha256:') and sha256.hexdigest() != digest[len('sha256:'):]:
        raise ValueError("The download is damaged (its checksum doesn't match the release). Try again.")


def apply(work):
    """Start the script that swaps the downloaded update (from download()) in once this app
    closes. The caller must close the app right after. Raises OSError/ValueError on failure."""
    target = app_dir()
    source = find_app_folder(os.path.join(work, 'new'))
    if source is None:
        raise ValueError(f"The download doesn't contain {EXE_NAME}.")
    script = os.path.join(work, 'update.cmd')
    with open(script, 'w', newline='\r\n') as f:
        f.write(UPDATE_SCRIPT)
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen(script_command(script, os.getpid(), source, target, work, EXE_NAME),
                     creationflags=flags, close_fds=True, cwd=tempfile.gettempdir())


def install(update, progress=None):
    """Download the update (or reuse a finished download) and start the swap: download() and
    apply() in one go. The caller must close the app right after."""
    apply(download(update, progress))


def problem_text(error):
    """How a failed check, download or install is put in the log and the error dialog. The
    expected failures (no internet, a damaged download, ...) say what happened themselves."""
    if isinstance(error, (OSError, ValueError, zipfile.BadZipFile)):
        return str(error) or type(error).__name__
    return f"Unexpected error ({type(error).__name__}: {error})"


def script_command(script, *args):
    """The command line that runs the update script. cmd /c mangles a list of quoted paths
    (folders with spaces), so wrap them all in one more pair of quotes and use /s."""
    quoted = ' '.join(f'"{arg}"' for arg in (script, *args))
    return f'cmd /d /s /c "{quoted}"'


# Where an update is (UpdateFlow.state).
NONE = 'none'                # no newer version known
AVAILABLE = 'available'      # a newer version, not downloaded (yet, or the download failed)
DOWNLOADING = 'downloading'
READY = 'ready'              # downloaded: waiting for a click on "Restart to update"
INSTALLING = 'installing'    # the swap script started; the app closes


class UpdateFlow:
    """What the update chip shows and when to download or install, without any window code
    (so it can be tested). A found update downloads by itself in the app (never when running
    from source); it's only installed after a click, and never while the bot runs unasked.

    none -> available -> downloading -> ready -> installing
                  ^-- download failed --'
    """

    def __init__(self, auto_download):
        self.auto_download = auto_download
        self.update = None              # the newer release, from check()
        self.state = NONE
        self.fraction = None            # how far the download is, 0..1, if known
        self.work = None                # the finished download's folder
        self.install_when_ready = False  # the user asked to update before the download finished

    def found(self, update):
        """check() returned this (None: nothing newer). Returns True if it's news."""
        if (update is None or self.state in (DOWNLOADING, INSTALLING)
                or (self.update and self.update['version'] == update['version'])):
            return False  # nothing new, or busy with a download: one at a time
        self.update, self.state, self.fraction, self.work = update, AVAILABLE, None, None
        self.install_when_ready = False
        return True

    def should_download(self):
        """True when the app should start downloading on its own right now."""
        return self.auto_download and self.state == AVAILABLE

    def start_download(self):
        """Mark the download as started. False if there's nothing to download or it's
        already downloading or downloaded (never twice)."""
        if self.state != AVAILABLE:
            return False
        self.state, self.fraction = DOWNLOADING, None
        return True

    def progress(self, fraction):
        if self.state == DOWNLOADING:
            self.fraction = fraction

    def download_done(self, work, bot_running):
        """The download finished into `work`. Returns True if the app should install now: only
        when the user already asked to update and the bot isn't running."""
        if self.state != DOWNLOADING:
            return False
        self.work, self.fraction = work, None
        if self.install_when_ready and not bot_running:
            self.state = INSTALLING
            return True
        self.state, self.install_when_ready = READY, False
        return False

    def download_failed(self):
        """Back to "Update to ..." so a click retries. Returns True if the user had asked to
        update (then the app says what went wrong; a download it started itself stays quiet)."""
        asked = self.install_when_ready
        if self.state == DOWNLOADING:
            self.state, self.fraction, self.install_when_ready = AVAILABLE, None, False
        return asked

    def can_update(self):
        """True while a click can start updating (not before a version is found or once installing)."""
        return self.state in (AVAILABLE, DOWNLOADING, READY)

    def needs_confirmation(self, bot_running):
        """Clicking the chip asks first only when updating would stop a running bot."""
        return bot_running and self.can_update()

    def request_install(self):
        """The user asked to update (clicked the chip, or said yes after "Check for updates").
        Returns 'install' (downloaded: install now), 'download' (start the download; it
        installs when done), or None (already downloading and installs when done, or nothing
        to install)."""
        if self.state == READY:
            self.state = INSTALLING
            return 'install'
        if self.state in (AVAILABLE, DOWNLOADING):
            self.install_when_ready = True
            return 'download' if self.state == AVAILABLE else None
        return None

    def install_failed(self, download_kept=True):
        """The swap script couldn't start: back to "Restart to update", or to "Update to" (a
        click downloads again) when the download is gone, e.g. the temp folder was cleaned."""
        if self.state == INSTALLING:
            if not download_kept:
                self.work = None
            self.state = READY if self.work else AVAILABLE
        self.install_when_ready = False

    def chip_text(self):
        """The header chip's text; empty hides it."""
        version = self.update['version'] if self.update else ''
        if self.state == AVAILABLE:
            return f"⬆ Update to {version}"
        if self.state == DOWNLOADING:
            done = f" {self.fraction:.0%}" if self.fraction is not None else ''
            return f"Downloading {version}…{done}"
        if self.state == READY:
            return f"⬆ Restart to update to {version}"
        if self.state == INSTALLING:
            return f"Updating to {version}…"
        return ''

    def status_text(self):
        """The line next to "Check for updates" in Settings; empty leaves it as it is."""
        version = self.update['version'] if self.update else ''
        return {AVAILABLE: f"Version {version} is available",
                DOWNLOADING: f"Downloading version {version}…",
                READY: f"Version {version} is ready: restart to update",
                INSTALLING: f"Updating to version {version}…"}.get(self.state, '')
