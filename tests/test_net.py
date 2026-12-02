"""Tests for HTTPS certificate checks (net.py). Run with: python -m unittest tests.test_net"""
import os
import ssl
import sys
import unittest
import urllib.request
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import net  # noqa: E402
import stats_client  # noqa: E402
import updater  # noqa: E402


class Certificates(unittest.TestCase):
    def setUp(self):
        net.ssl_context.cache_clear()
        self.addCleanup(net.ssl_context.cache_clear)

    def test_the_bundled_root_certificates_are_trusted_too(self):
        # On top of Windows' own store: a PC that lacks a root still connects.
        import certifi
        real = ssl.SSLContext.load_verify_locations
        files = []

        def load(self, *args, **kwargs):  # Windows' store loads through here too (as cadata)
            files.append(kwargs.get('cafile'))
            return real(self, *args, **kwargs)
        with patch.object(ssl.SSLContext, 'load_verify_locations', load):
            context = net.ssl_context()
        self.assertIn(certifi.where(), files)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)  # still checked, never switched off
        self.assertTrue(context.check_hostname)

    def test_without_the_bundled_certificates_windows_ones_still_work(self):
        real = ssl.SSLContext.load_verify_locations

        def load(self, *args, **kwargs):
            if kwargs.get('cafile'):
                raise OSError('missing')
            return real(self, *args, **kwargs)
        with patch.object(ssl.SSLContext, 'load_verify_locations', load), patch('builtins.print') as log:
            context = net.ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIn('only Windows', log.call_args.args[0])

    def test_the_bundle_is_mozillas_list(self):
        self.assertGreater(net.bundled_certificates(), 100)  # what the release self-test checks

    def test_uploads_and_update_checks_use_these_checks(self):
        reply = MagicMock()
        reply.__enter__.return_value.read.return_value = b'{}'
        with patch.object(urllib.request, 'urlopen', return_value=reply) as urlopen:
            stats_client.request('GET', '/v1/challenge')
            updater._get('https://api.github.com/repos/x/y/releases/latest')
        self.assertEqual(urlopen.call_count, 2)
        for call in urlopen.call_args_list:
            self.assertIs(call.kwargs['context'], net.ssl_context())


if __name__ == '__main__':
    unittest.main()
