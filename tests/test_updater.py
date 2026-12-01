"""Tests for updater.py. Run with: python -m unittest discover tests

The test that runs the update script itself only runs on Windows (it needs cmd and robocopy).
"""
import os
import io
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import updater  # noqa: E402


class RestoreProfile(unittest.TestCase):
    def test_downloads_missing_profile_for_the_installed_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            profiles = Path(temporary) / 'profiles'
            payload = b'{"screens":[{"name":"loadouts"}]}'
            with (patch.object(updater.sys, '_MEIPASS', temporary, create=True),
                  patch.object(updater, 'VERSION', '1.1.1'),
                  patch.object(updater, '_get', return_value=io.BytesIO(payload)) as get):
                self.assertFalse(profiles.exists())
                self.assertTrue(updater.restore_bo6_profile(profiles))
                target = profiles / 'cod24-cod.exe.json'
                self.assertEqual(target.read_bytes(), payload)
                target.write_bytes(b'customized rules')
                self.assertFalse(updater.restore_bo6_profile(profiles))
                self.assertEqual(target.read_bytes(), b'customized rules')
            get.assert_called_once_with(
                f'https://raw.githubusercontent.com/{updater.REPO}/refs/tags/v1.1.1/profiles/cod24-cod.exe.json',
                accept='application/json')


def release(tag, *names):
    return {'tag_name': tag, 'html_url': 'page',
            'assets': [{'name': n, 'browser_download_url': f'https://example.com/{n}', 'size': 1} for n in names]}


class PickUpdate(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(updater.parse_version('v1.2'), (1, 2, 0))
        self.assertEqual(updater.parse_version('1.10.3'), (1, 10, 3))
        self.assertIsNone(updater.parse_version('dev'))
        self.assertIsNone(updater.parse_version('v1.2.0-beta'))

    def test_newer_release_with_zip(self):
        found = updater.pick_update(release('v1.2.0', 'notes.txt', 'AntiAFK-v1.2.0-windows.zip'), '1.1.9')
        self.assertEqual(found['version'], '1.2.0')
        self.assertTrue(found['url'].endswith('-windows.zip'))

    def test_no_update(self):
        rel = release('v1.2.0', 'AntiAFK-v1.2.0-windows.zip')
        self.assertIsNone(updater.pick_update(rel, '1.2.0'))
        self.assertIsNone(updater.pick_update(rel, '1.10.0'))  # compared as numbers, not text
        self.assertIsNone(updater.pick_update(rel, 'dev'))  # running from source
        self.assertIsNone(updater.pick_update(release('v2.0.0', 'source.zip'), '1.0.0'))  # no app ZIP


def make_zip(folder, version='2.0.0'):
    """A release ZIP in `folder`, and the update dict check() would return for it."""
    zip_path = os.path.join(folder, f'AntiAFK-v{version}-windows.zip')
    with zipfile.ZipFile(zip_path, 'w') as z:
        z.writestr('AntiAFK/AntiAFK.exe', 'new exe')
        z.writestr('AntiAFK/_internal/lib.dll', 'lib')
        z.writestr('AntiAFK/settings.json', '{}')
    return {'version': version, 'url': 'file:///' + zip_path.replace(os.sep, '/').lstrip('/'), 'size': 1}


class Install(unittest.TestCase):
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
        update = {'version': '2.0.0', 'url': 'file:///' + zip_path.replace(os.sep, '/').lstrip('/'), 'size': 1}
        with self.assertRaises(zipfile.BadZipFile):
            updater.download(update)
        self.assertIsNone(updater.downloaded(update))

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

    def test_found_update_downloads_by_itself_then_waits_for_a_click(self):
        flow = self.found()
        self.assertEqual(flow.chip_text(), "⬆ Update to 1.3.2")
        self.assertTrue(flow.should_download())
        self.assertTrue(flow.start_download())
        self.assertEqual(flow.chip_text(), "Downloading 1.3.2…")
        flow.progress(0.4)
        self.assertEqual(flow.chip_text(), "Downloading 1.3.2… 40%")
        self.assertFalse(flow.download_done('work', bot_running=False))  # never restarts unasked
        self.assertEqual(flow.state, updater.READY)
        self.assertEqual(flow.chip_text(), "⬆ Restart to update to 1.3.2")
        self.assertFalse(flow.needs_confirmation(bot_running=False))
        self.assertEqual(flow.request_install(), 'install')
        self.assertEqual(flow.chip_text(), "Updating to 1.3.2…")
        self.assertFalse(flow.can_update())

    def test_running_bot_is_never_restarted_unasked(self):
        flow = self.found()
        flow.start_download()
        self.assertFalse(flow.download_done('work', bot_running=True))
        self.assertEqual(flow.state, updater.READY)
        self.assertTrue(flow.needs_confirmation(bot_running=True))  # clicking asks first

    def test_source_runs_never_download_by_themselves(self):
        flow = self.found(auto=False)
        self.assertFalse(flow.should_download())
        self.assertEqual(flow.chip_text(), "⬆ Update to 1.3.2")
        self.assertEqual(flow.request_install(), 'download')  # only after a click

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
        flow.request_install()
        flow.install_failed()
        self.assertEqual(flow.state, updater.READY)
        self.assertTrue(flow.can_update())

    def test_newer_version_replaces_a_finished_download(self):
        flow = self.found()
        flow.start_download()
        flow.download_done('work', bot_running=False)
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
