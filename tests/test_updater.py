"""Tests for updater.py. Run with: python -m unittest discover tests

The test that runs the update script itself only runs on Windows (it needs cmd and robocopy).
"""
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import updater  # noqa: E402


class RestoreProfile(unittest.TestCase):
    def test_restores_the_missing_profile_from_the_app(self):
        with tempfile.TemporaryDirectory() as temporary:
            profiles = Path(temporary) / 'profiles'
            shipped = Path(temporary) / 'app' / 'profiles'
            shipped.mkdir(parents=True)
            payload = b'{"screens":[{"name":"loadouts"}]}'
            (shipped / 'cod24-cod.exe.json').write_bytes(payload)
            with (patch.object(updater.sys, '_MEIPASS', str(shipped.parent), create=True),
                  patch.object(updater, '_get', side_effect=AssertionError("went online"))):
                self.assertTrue(updater.restore_bo6_profile(profiles))
                target = profiles / 'cod24-cod.exe.json'
                self.assertEqual(target.read_bytes(), payload)
                target.write_bytes(b'customized rules')
                self.assertFalse(updater.restore_bo6_profile(profiles))
                self.assertEqual(target.read_bytes(), b'customized rules')
                target.unlink()
                (shipped / 'cod24-cod.exe.json').unlink()
                with self.assertRaises(OSError):  # the app says so in its log and goes on
                    updater.restore_bo6_profile(profiles)


SIGNER = Ed25519PrivateKey.generate()
SIGNER_PUBLIC = base64.b64encode(SIGNER.public_key().public_bytes_raw()).decode()


def release(version, signer=SIGNER, purpose=updater.RELEASE_PURPOSE, **changes):
    """The signed release the server passes on."""
    data = {'version': version, 'file': f'AntiAFK-v{version}-windows.zip', 'size': 1, 'sha256': 'a' * 64, **changes}
    payload = base64.b64encode(json.dumps(data).encode()).decode()
    return {'payload': payload, 'signature': base64.b64encode(signer.sign(f'{purpose}\n{payload}'.encode())).decode()}


class PickUpdate(unittest.TestCase):
    def setUp(self):
        p = patch.object(updater, 'RELEASE_KEY', SIGNER_PUBLIC)
        p.start()
        self.addCleanup(p.stop)

    def test_versions(self):
        self.assertEqual(updater.parse_version('v1.2'), (1, 2, 0))
        self.assertEqual(updater.parse_version('1.10.3'), (1, 10, 3))
        self.assertIsNone(updater.parse_version('dev'))
        self.assertIsNone(updater.parse_version('v1.2.0-beta'))

    def test_newer_release(self):
        self.assertEqual(updater.pick_update(release('1.2.0'), '1.1.9'),
                         {'version': '1.2.0', 'size': 1, 'sha256': 'a' * 64})

    def test_no_update(self):
        rel = release('1.2.0')
        self.assertIsNone(updater.pick_update(rel, '1.2.0'))
        self.assertIsNone(updater.pick_update(rel, '1.10.0'))  # compared as numbers, not text
        self.assertIsNone(updater.pick_update(rel, 'dev'))  # running from source
        self.assertIsNone(updater.pick_update(None, '1.0.0'))  # the server has none yet

    def test_only_our_signature_counts(self):
        good = release('2.0.0')
        payload = json.loads(base64.b64decode(good['payload']))
        changed = base64.b64encode(json.dumps({**payload, 'sha256': 'b' * 64}).encode()).decode()
        for name, bad in {
                'another key': release('2.0.0', signer=Ed25519PrivateKey.generate()),
                'signed for something else': release('2.0.0', purpose='antiafk-session-v1'),
                'changed afterwards': {**good, 'payload': changed},
                'no signature': {'payload': good['payload']},
                'nonsense': {'payload': 1, 'signature': 'x'},
                'not a dict': 'x',
                'odd version': release('../../x'),
                'odd size': release('2.0.0', size=True),
                'odd checksum': release('2.0.0', sha256='A' * 64)}.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "isn't signed correctly"):
                updater.pick_update(bad, '1.0.0')

    def test_self_test_notices_a_check_that_accepts_anything(self):
        updater.check_signing()
        with patch('cryptography.hazmat.primitives.asymmetric.ed25519.Ed25519PublicKey.from_public_bytes'):
            with self.assertRaises(SystemExit):
                updater.check_signing()


class Server(unittest.TestCase):
    """What the app asks the server, and what it makes of the replies."""
    UPDATE = {'version': '2.0.0', 'size': 1, 'sha256': 'a' * 64}

    def reply(self, data):
        return patch.object(updater, '_get', return_value=io.BytesIO(json.dumps(data).encode()))

    def test_check(self):
        with (self.reply({'release': release('9.0.0'), 'contact': {}}) as get, patch.object(updater, 'RELEASE_KEY', SIGNER_PUBLIC),
              patch.object(updater.pick_update, '__defaults__', ('1.0.0',))):
            self.assertEqual(updater.check()['version'], '9.0.0')
        get.assert_called_once_with('https://reverseboost.me/v1/app/latest', data=None)
        with self.reply({'release': None}):
            self.assertIsNone(updater.check())

    def test_link(self):
        with self.reply({'url': 'https://dl.reverseboost.me/x', 'version': '2.0.0'}) as get:
            self.assertEqual(updater.download_link(self.UPDATE), 'https://dl.reverseboost.me/x')
        get.assert_called_once_with('https://reverseboost.me/v1/app/download', data=b'')
        for bad in ({'url': 'http://dl.reverseboost.me/x', 'version': '2.0.0'}, {'url': 'file:///c:/x', 'version': '2.0.0'},
                    {'version': '2.0.0'}, []):
            with self.subTest(bad), self.reply(bad), self.assertRaises(ValueError):
                updater.download_link(self.UPDATE)
        with self.reply({'url': 'https://x', 'version': '2.0.1'}), self.assertRaisesRegex(ValueError, 'just came out'):
            updater.download_link(self.UPDATE)

    def test_the_servers_explanation_is_shown(self):
        for body, text in ((b'{"message": "Too many downloads today."}', 'Too many downloads today.'),
                           (b'<html>', 'The update server answered 429.')):
            error = urllib.error.HTTPError('u', 429, 'x', {}, io.BytesIO(body))
            with patch.object(updater, '_get', side_effect=error), self.assertRaises(OSError) as raised:
                updater.download_link(self.UPDATE)
            self.assertEqual(updater.problem_text(raised.exception), text)

    def test_nothing_points_to_github(self):
        folder = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ('updater.py', 'app.py', 'net.py', 'anti_afk.py', 'stats_client.py'):
            with open(os.path.join(folder, name), encoding='utf-8') as f:
                self.assertNotIn('github', f.read().lower(), name)


def use_file_links(test):
    """Instead of asking the server, download the file make_zip() put in update['url']."""
    p = patch.object(updater, 'download_link', lambda update: update['url'])
    p.start()
    test.addCleanup(p.stop)


def file_update(path, version='2.0.0'):
    with open(path, 'rb') as f:
        sha256 = hashlib.sha256(f.read()).hexdigest()
    return {'version': version, 'url': Path(path).as_uri(), 'size': os.path.getsize(path), 'sha256': sha256}


def make_zip(folder, version='2.0.0'):
    """A release ZIP in `folder`, and the update dict check() would return for it."""
    zip_path = os.path.join(folder, f'AntiAFK-v{version}-windows.zip')
    with zipfile.ZipFile(zip_path, 'w') as z:
        z.writestr('AntiAFK/AntiAFK.exe', 'new exe')
        z.writestr('AntiAFK/_internal/lib.dll', 'lib')
        z.writestr('AntiAFK/settings.json', '{}')
    return file_update(zip_path, version)


class Install(unittest.TestCase):
    def setUp(self):
        use_file_links(self)

    def test_unpacks_and_starts_script(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, 'tempdir', tmp):
            update = make_zip(tmp)
            app = os.path.join(tmp, 'app')
            os.mkdir(app)
            started = []
            real_popen, real_app_dir = subprocess.Popen, updater.app_dir
            subprocess.Popen = lambda command, **kw: started.append(command)
            updater.app_dir = lambda: app
            try:
                updater.install(update)
            finally:
                subprocess.Popen, updater.app_dir = real_popen, real_app_dir
            # cmd /d /s /c ""script" "pid" "source" "target" "work" "exe""
            pid, source, target, work, exe = started[0].split('"')[4::2][:5]
            self.assertEqual((pid, target, exe), (str(os.getpid()), app, 'AntiAFK.exe'))
            self.assertEqual(sorted(os.listdir(source)), ['AntiAFK.exe', '_internal'])  # settings.json dropped
            self.assertTrue(os.path.exists(os.path.join(work, 'update.cmd')))


class Download(unittest.TestCase):
    """download() stages an update in the temp folder without starting anything."""

    def setUp(self):
        use_file_links(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = os.path.join(self.tmp.name, 'app')
        os.mkdir(self.app)
        self.temp = os.path.join(self.tmp.name, 'temp')  # stands in for the user's temp folder
        os.mkdir(self.temp)
        for p in (patch.object(tempfile, 'tempdir', self.temp),
                  patch.object(updater, 'app_dir', lambda: self.app),
                  patch.object(subprocess, 'Popen', side_effect=AssertionError("nothing may start"))):
            p.start()
            self.addCleanup(p.stop)

    def test_downloads_once_and_reuses_it(self):
        update = make_zip(self.tmp.name)
        seen = []
        work = updater.download(update, seen.append)
        self.assertEqual(work, os.path.join(self.temp, 'antiafk-update-2.0.0'))
        self.assertEqual(seen[-1], 1.0)
        self.assertEqual(updater.downloaded(update), work)
        self.assertEqual(sorted(os.listdir(updater.find_app_folder(os.path.join(work, 'new')))),
                         ['AntiAFK.exe', '_internal'])  # settings.json dropped
        self.assertEqual(os.listdir(self.app), [])  # the app folder is only changed by the swap script
        with patch.object(updater, '_get', side_effect=AssertionError("downloaded twice")):
            self.assertEqual(updater.download(update), work)  # e.g. after the app restarted
            self.assertEqual(updater.download({**update, 'url': 'https://another.link'}), work)  # links change
        self.assertIsNone(updater.downloaded({**update, 'sha256': '0' * 64}))  # another file

    def test_tried_is_remembered_with_the_download(self):
        update = make_zip(self.tmp.name)
        work = updater.download(update)
        self.assertFalse(updater.tried(work))
        updater.mark_tried(work)
        self.assertTrue(updater.tried(updater.download(update)))  # the same download, after a restart

    def test_a_download_that_stopped_halfway_starts_over(self):
        update = make_zip(self.tmp.name)
        work = updater.download_dir(update)
        os.makedirs(os.path.join(work, 'new', 'AntiAFK'))
        with open(os.path.join(work, 'new', 'AntiAFK', 'AntiAFK.exe'), 'w') as f:
            f.write('half')
        self.assertIsNone(updater.downloaded(update))  # no ready marker
        self.assertEqual(updater.download(update), work)
        with open(os.path.join(work, 'new', 'AntiAFK', 'AntiAFK.exe')) as f:
            self.assertEqual(f.read(), 'new exe')

    def test_other_versions_downloads_are_removed(self):
        old = os.path.join(self.temp, 'antiafk-update-1.9.0')
        unrelated = os.path.join(self.temp, 'something-else')
        os.makedirs(old)
        os.makedirs(unrelated)
        updater.download(make_zip(self.tmp.name))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(unrelated))

    def test_a_broken_download_is_not_ready(self):
        zip_path = os.path.join(self.tmp.name, 'broken.zip')
        with open(zip_path, 'w') as f:
            f.write('not a zip')
        update = file_update(zip_path)
        with self.assertRaises(zipfile.BadZipFile):
            updater.download(update)
        self.assertIsNone(updater.downloaded(update))
        self.assertFalse(os.path.exists(updater.download_dir(update)))  # nothing left in the temp folder

    def test_read_only_app_folder_fails_before_downloading(self):
        with (patch.object(updater, 'can_write', return_value=False),
              patch.object(updater, '_get', side_effect=AssertionError("downloaded"))):
            with self.assertRaises(OSError):
                updater.download(make_zip(self.tmp.name))


class Flow(unittest.TestCase):
    """UpdateFlow: what the chip says and when the app downloads or installs."""
    UPDATE = {'version': '1.3.2', 'url': 'https://example.com/AntiAFK-v1.3.2-windows.zip', 'size': 1}

    def found(self, auto=True):
        flow = updater.UpdateFlow(auto_download=auto)
        self.assertEqual(flow.chip_text(), '')  # hidden until a version is found
        self.assertTrue(flow.found(dict(self.UPDATE)))
        return flow

    def test_found_update_downloads_and_installs_by_itself(self):
        flow = self.found()
        self.assertEqual(flow.chip_text(), "⬆ Update to 1.3.2")
        self.assertFalse(flow.blocks_start())
        self.assertTrue(flow.should_download())
        self.assertTrue(flow.start_download())
        self.assertTrue(flow.blocks_start())  # from now on the bot has to wait for it
        self.assertEqual(flow.chip_text(), "Downloading 1.3.2…")
        flow.progress(0.4)
        self.assertEqual(flow.chip_text(), "Downloading 1.3.2… 40%")
        self.assertTrue(flow.download_done('work', bot_running=False))
        self.assertEqual(flow.chip_text(), "Updating to 1.3.2…")
        self.assertTrue(flow.blocks_start())
        self.assertFalse(flow.can_update())
        self.assertFalse(flow.bot_stopped())  # not twice

    def test_a_running_bot_goes_on_and_the_update_waits(self):
        flow = self.found()
        flow.start_download()
        self.assertFalse(flow.download_done('work', bot_running=True))
        self.assertEqual(flow.state, updater.READY)
        self.assertTrue(flow.needs_confirmation(bot_running=True))  # clicking asks first
        self.assertTrue(flow.blocks_start())  # no new session before it
        self.assertTrue(flow.bot_stopped())   # now it installs
        self.assertFalse(flow.bot_stopped())  # once
        self.assertEqual(flow.state, updater.INSTALLING)

    def test_never_a_restart_loop(self):
        flow = self.found()
        flow.start_download()
        self.assertFalse(flow.download_done('work', bot_running=False, tried=True))  # the swap failed last time
        self.assertFalse(flow.bot_stopped())
        self.assertFalse(flow.blocks_start())  # the old version can be used
        self.assertEqual(flow.chip_text(), "⬆ Restart to update to 1.3.2")
        self.assertEqual(flow.request_install(), 'install')  # a click tries again

    def test_source_runs_never_download_by_themselves(self):
        flow = self.found(auto=False)
        self.assertFalse(flow.should_download())
        self.assertEqual(flow.chip_text(), "⬆ Update to 1.3.2")
        self.assertEqual(flow.request_install(), 'download')  # only after a click
        self.assertFalse(flow.blocks_start())

    def test_one_download_at_a_time_and_never_twice(self):
        flow = self.found()
        self.assertTrue(flow.start_download())
        self.assertFalse(flow.start_download())
        self.assertFalse(flow.should_download())
        self.assertFalse(flow.found(dict(self.UPDATE)))  # "Check for updates" again: same version
        self.assertFalse(flow.found({**self.UPDATE, 'version': '1.3.3'}))  # busy downloading
        flow.download_done('work', bot_running=False)
        self.assertFalse(flow.found(dict(self.UPDATE)))
        self.assertFalse(flow.start_download())
        self.assertEqual(flow.work, 'work')

    def test_failed_download_falls_back_to_the_update_chip_quietly(self):
        flow = self.found()
        flow.start_download()
        flow.progress(0.7)
        self.assertFalse(flow.download_failed())  # the app started it: no error dialog
        self.assertFalse(flow.blocks_start())  # offline or a broken server: the bot still works
        self.assertEqual(flow.chip_text(), "⬆ Update to 1.3.2")
        self.assertEqual(flow.request_install(), 'download')  # a click retries...
        self.assertTrue(flow.start_download())
        self.assertTrue(flow.download_failed())  # ...and then a failure is shown
        self.assertEqual(flow.state, updater.AVAILABLE)
        self.assertFalse(flow.install_when_ready)

    def test_click_while_downloading_installs_when_done(self):
        flow = self.found()
        flow.start_download()
        self.assertIsNone(flow.request_install())  # keeps downloading
        self.assertEqual(flow.state, updater.DOWNLOADING)
        self.assertTrue(flow.download_done('work', bot_running=False))
        self.assertEqual(flow.state, updater.INSTALLING)

    def test_click_while_downloading_but_bot_started_again_waits(self):
        flow = self.found()
        flow.start_download()
        flow.request_install()
        self.assertFalse(flow.download_done('work', bot_running=True))
        self.assertEqual(flow.chip_text(), "⬆ Restart to update to 1.3.2")

    def test_failed_install_goes_back_to_restart(self):
        flow = self.found()
        flow.start_download()
        flow.download_done('work', bot_running=False)
        self.assertEqual(flow.state, updater.INSTALLING)
        flow.install_failed()
        self.assertEqual(flow.state, updater.READY)
        self.assertFalse(flow.bot_stopped())  # not again on its own
        self.assertFalse(flow.blocks_start())
        self.assertTrue(flow.can_update())

    def test_failed_install_without_the_download_downloads_again(self):
        flow = self.found()
        flow.start_download()
        flow.download_done('work', bot_running=False)
        flow.install_failed(download_kept=False)  # e.g. the temp folder was cleaned
        self.assertEqual((flow.state, flow.work), (updater.AVAILABLE, None))
        self.assertEqual(flow.chip_text(), "⬆ Update to 1.3.2")
        self.assertEqual(flow.request_install(), 'download')

    def test_newer_version_replaces_a_finished_download(self):
        flow = self.found()
        flow.start_download()
        flow.download_done('work', bot_running=True)
        self.assertTrue(flow.found({**self.UPDATE, 'version': '1.4.0'}))
        self.assertEqual((flow.state, flow.work), (updater.AVAILABLE, None))
        self.assertTrue(flow.should_download())

    def test_nothing_found(self):
        flow = updater.UpdateFlow(auto_download=True)
        self.assertFalse(flow.found(None))
        self.assertFalse(flow.should_download())
        self.assertFalse(flow.can_update())
        self.assertIsNone(flow.request_install())
        self.assertEqual((flow.chip_text(), flow.status_text()), ('', ''))


class DownloadChecks(unittest.TestCase):
    """download() checks the file against the release and never leaves half a download behind."""

    def setUp(self):
        use_file_links(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = os.path.join(self.tmp.name, 'app')
        os.mkdir(self.app)
        self.temp = os.path.join(self.tmp.name, 'temp')
        os.mkdir(self.temp)
        for p in (patch.object(tempfile, 'tempdir', self.temp),
                  patch.object(updater, 'app_dir', lambda: self.app),
                  patch.object(subprocess, 'Popen', side_effect=AssertionError("nothing may start"))):
            p.start()
            self.addCleanup(p.stop)

    def assert_nothing_left(self, update):
        self.assertIsNone(updater.downloaded(update))
        self.assertEqual(os.listdir(self.temp), [], "the half-done download is deleted")

    def test_size_must_match_the_release(self):
        update = make_zip(self.tmp.name)
        for size in (update['size'] + 1, update['size'] - 1):  # cut short, or more than listed
            with self.subTest(size=size):
                with self.assertRaisesRegex(ValueError, 'incomplete or damaged'):
                    updater.download({**update, 'size': size})
                self.assert_nothing_left(update)
        self.assertTrue(updater.download(update))  # the right size is fine

    def test_checksum_must_match_the_release(self):
        update = make_zip(self.tmp.name)
        with self.assertRaisesRegex(ValueError, 'checksum'):
            updater.download({**update, 'sha256': '0' * 64})
        self.assert_nothing_left(update)

    def test_connection_lost_midway_deletes_the_partial_download(self):
        update = make_zip(self.tmp.name)

        class Broken(io.BytesIO):
            headers = {}

            def read(self, n=-1):
                if self.tell():
                    raise ConnectionResetError("connection lost")
                return super().read(10)
        with patch.object(updater, '_get', return_value=Broken(b'x' * 100)):
            with self.assertRaises(OSError):
                updater.download(update)
        self.assert_nothing_left(update)

    def test_a_zip_without_the_app_is_deleted(self):
        zip_path = os.path.join(self.tmp.name, 'other.zip')
        with zipfile.ZipFile(zip_path, 'w') as z:
            z.writestr('readme.txt', 'no exe here')
        update = file_update(zip_path)
        with self.assertRaisesRegex(ValueError, 'AntiAFK.exe'):
            updater.download(update)
        self.assert_nothing_left(update)

    def test_any_failure_while_unpacking_deletes_the_partial_download(self):
        update = make_zip(self.tmp.name)
        with patch.object(updater.zipfile.ZipFile, 'extractall', side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                updater.download(update)
        self.assert_nothing_left(update)

    def test_problem_text(self):
        self.assertEqual(updater.problem_text(OSError("offline")), "offline")
        self.assertEqual(updater.problem_text(zipfile.BadZipFile()), "BadZipFile")
        self.assertEqual(updater.problem_text(KeyError('url')), "Unexpected error (KeyError: 'url')")


class SwapScript(unittest.TestCase):
    """The update script's text and its decisions, walked in Python. Never runs it: cmd and
    robocopy only run in UpdateScript below."""
    SCRIPT = updater.UPDATE_SCRIPT

    def walk(self, alive=False, codes=None, exists=lambda path: '.old' not in path):
        """Follow the script's gotos like cmd would. alive: the app never closes. codes: exit
        codes of the commands containing these texts (all others succeed).
        exists: whether an `if [not] exist` path is there. Returns the commands run and the
        exit code. Lines that aren't a jump or a flag are commands, run in order."""
        lines = [line.strip() for line in self.SCRIPT.splitlines()]
        labels = {line[1:]: i for i, line in enumerate(lines) if line.startswith(':')}
        ran, flags, tries, errorlevel, i = [], set(), 0, 0, 0
        codes = codes or {}

        def run(command):
            ran.append(command)
            if 'tasklist' in command:
                return 0 if alive else 1
            return next((code for text, code in codes.items() if text in command), 0)
        while i < len(lines):
            line, i = lines[i], i + 1
            self.assertLess(len(ran), 1000, "endless loop")
            if not line or line.startswith((':', 'rem ', '@echo', 'setlocal', 'set "')):
                continue
            if m := re.fullmatch(r'goto (\w+)', line):
                i = labels[m[1]]
            elif m := re.fullmatch(r'exit /b (\d+)', line):
                return ran, int(m[1])
            elif line == 'set /a tries=0':
                tries = 0
            elif line == 'set /a tries+=1':
                tries += 1
            elif m := re.fullmatch(r'set (\w+)=1', line):
                flags.add(m[1])
            elif m := re.fullmatch(r'if %tries% geq (\d+) goto (\w+)', line):
                i = labels[m[2]] if tries >= int(m[1]) else i
            elif m := re.fullmatch(r'if errorlevel (\d+) goto (\w+)', line):
                i = labels[m[2]] if errorlevel >= int(m[1]) else i
            elif m := re.fullmatch(r'if (not )?(?:exist "([^"]+)"|defined (\w+)) (.+)', line):
                if (exists(m[2]) if m[2] else m[3] in flags) != bool(m[1]):
                    if jump := re.fullmatch(r'goto (\w+)', m[4]):
                        i = labels[jump[1]]
                    else:
                        errorlevel = run(m[4])
            elif m := re.fullmatch(r'(.+) (\|\||&&) goto (\w+)', line):
                errorlevel = run(m[1])
                if (errorlevel != 0) == (m[2] == '||'):
                    i = labels[m[3]]
            else:
                errorlevel = run(line)
        return ran, 0

    def index(self, ran, text):
        found = [n for n, command in enumerate(ran) if text in command]
        self.assertTrue(found, f"{text!r} wasn't run")
        return found[0]

    def assert_not_run(self, ran, *texts):
        for text in texts:
            self.assertFalse([c for c in ran if text in c], f"{text!r} was run")

    # What each step looks like in the script.
    INTERNAL_ASIDE = r'ren "%~3\_internal" _internal.old'
    EXE_ASIDE = r'ren "%~3\%~5" "%~5.old"'
    COPY_INTERNAL = r'robocopy "%~2\_internal" "%~3\_internal"'
    COPY_PROFILES = r'robocopy "%~2\profiles"'
    COPY_FILES = r'robocopy "%~2" "%~3"'
    PUT_BACK_INTERNAL = r'ren "%~3\_internal.old" _internal'
    PUT_BACK_EXE = r'ren "%~3\%~5.old" "%~5"'
    PUT_BACK_RULES = r'move /y "%~3\rules.json.old" "%~3\rules.json"'
    PUT_BACK_PROFILES = r'ren "%~3\profiles.old" profiles'
    DELETE_OLD = r'rmdir /s /q "%~3\_internal.old"'
    START = r'start "" "%~3\%~5"'
    DELETE_DOWNLOAD = r'rmdir /s /q "%~4"'

    def test_every_robocopy_is_checked(self):
        lines = [line.strip() for line in self.SCRIPT.splitlines()]
        copies = [n for n, line in enumerate(lines) if line.startswith('robocopy ')]
        self.assertEqual(len(copies), 4)  # profiles aside, _internal, profiles, the other files
        for n in copies:
            self.assertEqual(lines[n + 1], 'if errorlevel 8 goto restore', lines[n])

    def test_waits_for_the_app_and_swaps_with_the_old_version_aside(self):
        ran, code = self.walk()
        self.assertEqual(code, 0)
        self.assertIn('tasklist /FI "PID eq %~1"', ran[0])
        order = [self.index(ran, text) for text in (
            'tasklist', self.INTERNAL_ASIDE, self.EXE_ASIDE, r'copy /y "%~3\rules.json" "%~3\rules.json.old"',
            r'ren "%~3\profiles" profiles.old', self.COPY_INTERNAL, self.COPY_PROFILES, self.COPY_FILES,
            self.DELETE_OLD, r'del /f /q "%~3\%~5.old"', r'rmdir /s /q "%~3\profiles.old"', self.START,
            self.DELETE_DOWNLOAD)]
        self.assertEqual(order, sorted(order))
        self.assertIn('/MIR', ran[self.index(ran, self.COPY_INTERNAL)])
        self.assertIn('/XF settings.json matches.csv', ran[self.index(ran, self.COPY_FILES)])
        self.assert_not_run(ran, self.PUT_BACK_INTERNAL, self.PUT_BACK_EXE, self.PUT_BACK_RULES)
        self.assertEqual(sum(self.START in c for c in ran), 1)

    def test_waits_a_minute_then_changes_nothing_if_the_app_is_still_open(self):
        ran, code = self.walk(alive=True)
        self.assertEqual(code, 1)
        self.assertEqual(sum('tasklist' in c for c in ran), 60)
        self.assert_not_run(ran, 'ren ', 'robocopy', 'copy ', 'del ', 'rmdir', 'move ', 'start ')

    def test_robocopy_codes_below_8_are_success(self):
        for code in range(1, 8):  # 1 = files copied, 2 = extra files, ...
            ran, exit_code = self.walk(codes={self.COPY_INTERNAL: code, self.COPY_FILES: code})
            self.assertEqual(exit_code, 0, code)
            self.assert_not_run(ran, self.PUT_BACK_INTERNAL)

    def test_failed_copy_puts_the_old_version_back(self):
        for failing in (self.COPY_INTERNAL, self.COPY_PROFILES, self.COPY_FILES):
            for code in (8, 16):
                with self.subTest(failing=failing, code=code):
                    ran, exit_code = self.walk(codes={failing: code})
                    self.assertEqual(exit_code, 1)
                    failed_at = self.index(ran, failing)
                    order = [self.index(ran, text) for text in (
                        r'rmdir /s /q "%~3\_internal"', self.PUT_BACK_INTERNAL, r'del /f /q "%~3\%~5"',
                        self.PUT_BACK_EXE, self.PUT_BACK_RULES, r'rmdir /s /q "%~3\profiles"',
                        self.PUT_BACK_PROFILES, self.START)]
                    self.assertEqual(order, sorted(order))
                    self.assertGreater(order[0], failed_at)
                    self.assertEqual(ran[-1], self.START)  # the old version starts again...
                    self.assert_not_run(ran, self.DELETE_OLD, self.DELETE_DOWNLOAD)  # ...and the download stays
                    self.assertEqual(sum('robocopy "%~2' in c for c in ran),  # nothing copied after the failure
                                     1 + [self.COPY_INTERNAL, self.COPY_PROFILES, self.COPY_FILES].index(failing))

    def test_old_version_that_cant_be_put_aside_is_started_again(self):
        ran, code = self.walk(codes={self.INTERNAL_ASIDE: 1})
        self.assertEqual(code, 1)
        self.assertEqual(sum(self.INTERNAL_ASIDE in c for c in ran), 10)  # retried for ~10 s
        self.assert_not_run(ran, 'robocopy', self.PUT_BACK_INTERNAL, self.DELETE_DOWNLOAD)
        self.assertEqual(ran[-1], self.START)

    def test_only_what_was_put_aside_is_put_back(self):
        ran, code = self.walk(codes={self.EXE_ASIDE: 1})
        self.assertEqual(code, 1)
        self.index(ran, self.PUT_BACK_INTERNAL)
        self.assert_not_run(ran, 'robocopy', self.PUT_BACK_EXE, self.PUT_BACK_RULES, self.PUT_BACK_PROFILES)
        self.assertEqual(ran[-1], self.START)

    def test_putting_back_is_retried(self):
        ran, code = self.walk(codes={self.COPY_INTERNAL: 8, self.PUT_BACK_INTERNAL: 1})
        self.assertEqual((code, sum(self.PUT_BACK_INTERNAL in c for c in ran)), (1, 10))
        self.assertEqual(ran[-1], self.START)

    def test_left_over_old_copies_that_cant_be_deleted_change_nothing(self):
        ran, code = self.walk(exists=lambda path: True)
        self.assertEqual(code, 1)
        self.assert_not_run(ran, 'ren ', 'robocopy', self.DELETE_DOWNLOAD)
        self.assertEqual(ran[-1], self.START)

    def test_without_an_exe_profiles_or_rules_only_internal_is_put_aside(self):
        ran, code = self.walk(exists=lambda path: '.old' not in path and '%~2' not in path
                              and not path.endswith(('%~5', 'rules.json', 'profiles\\')))
        self.assertEqual(code, 0)
        self.assert_not_run(ran, self.EXE_ASIDE, 'rules.json.old', 'profiles.old', self.COPY_PROFILES)
        self.index(ran, self.COPY_INTERNAL)
        self.index(ran, self.DELETE_OLD)


@unittest.skipUnless(sys.platform == 'win32', "needs cmd and robocopy")
class UpdateScript(unittest.TestCase):
    def test_swaps_files_and_keeps_user_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, 'work ä')  # spaces and accents in folder names
            new = os.path.join(work, 'new')
            app = os.path.join(tmp, 'My Apps', 'AntiAFK é')
            files = {
                new: {'AntiAFK.exe': 'new exe', 'rules.json': 'new rules', '_internal/lib.dll': 'new lib',
                      'profiles/cod24-cod.exe.json': 'new profile',
                      # stands in for AntiAFK.exe, so the test can see that it was started
                      'launch.cmd': f'@echo started> "{os.path.join(tmp, "started.txt")}"'},
                app: {'AntiAFK.exe': 'old exe', 'rules.json': 'my rules', '_internal/lib.dll': 'old lib',
                      'profiles/cod24-cod.exe.json': 'my profile', 'profiles/custom.exe.json': 'custom profile',
                      '_internal/stale.dll': 'old', 'settings.json': 'my settings', 'matches.csv': 'my matches'},
            }
            for root, content in files.items():
                for name, text in content.items():
                    path = os.path.join(root, name)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, 'w') as f:
                        f.write(text)
            script = os.path.join(work, 'update.cmd')
            with open(script, 'w', newline='\r\n') as f:
                f.write(updater.UPDATE_SCRIPT)
            subprocess.run(updater.script_command(script, 999999, new, app, work, 'launch.cmd'), timeout=60)

            def read(name):
                with open(os.path.join(app, name)) as f:
                    return f.read()
            self.assertEqual(read('AntiAFK.exe'), 'new exe')
            self.assertEqual(read('rules.json'), 'new rules')
            self.assertEqual(read('rules.json.bak'), 'my rules')
            self.assertEqual(read('profiles/cod24-cod.exe.json'), 'new profile')
            self.assertEqual(read('profiles/cod24-cod.exe.json.bak'), 'my profile')
            self.assertEqual(read('profiles/custom.exe.json'), 'custom profile')
            self.assertEqual(read('_internal/lib.dll'), 'new lib')
            self.assertFalse(os.path.exists(os.path.join(app, '_internal', 'stale.dll')))
            self.assertEqual(read('settings.json'), 'my settings')
            self.assertEqual(read('matches.csv'), 'my matches')
            for _ in range(50):  # the new app is started in the background
                if os.path.exists(os.path.join(tmp, 'started.txt')) and not os.path.exists(work):
                    break
                time.sleep(0.2)
            self.assertTrue(os.path.exists(os.path.join(tmp, 'started.txt')))
            self.assertFalse(os.path.exists(work), "the temporary folder is cleaned up")


if __name__ == '__main__':
    unittest.main()
