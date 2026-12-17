"""Offline checks for the user-initiated GitHub release lookup."""
import json
import threading
import unittest
from unittest.mock import patch

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QLabel, QPushButton

from guard.common import VERSION, OperationCancelled
from guard.updates import LATEST_API, RELEASES_URL, check_for_updates
from qt_support import QAPP, QtCase, pump_until


def release(tag='v3.2.2', **extra):
    return json.dumps(dict({'tag_name': tag, 'draft': False, 'prerelease': False}, **extra)) + '\n200'


class UpdateTests(unittest.TestCase):
    def lookup(self, response):
        with patch('guard.updates.run', return_value=response):
            return check_for_updates()

    @patch('guard.updates.VERSION', '3.2.2')
    def test_numeric_versions_and_original_tag_links(self):
        for tag, title in [('v3.2.10', '发现新版本'), ('V3.10.0', '发现新版本'),
                           ('4.0.0', '发现新版本'), ('v3.2.2', '已是最新版本'),
                           ('3.2.2', '已是最新版本'), ('v3.2.1', '当前版本高于最新正式版')]:
            with self.subTest(tag=tag):
                result = self.lookup(release(tag, html_url='https://example.invalid/'))
                self.assertEqual(result.title, title)
                self.assertEqual(result.url, RELEASES_URL + '/tag/' + tag)

    def test_reject_malformed_and_non_release_tags(self):
        for tag in (None, 1, [], 'V', 'v1.0', '3.0.0-rc.1', 'v01.2.3', '1.2.3/',
                    '1.2.3\n', '1.2.3?next=example.invalid', '99999999999.1.2', '１.２.３'):
            with self.subTest(tag=tag):
                result = self.lookup(release(tag))
                self.assertFalse(result.tag)
                self.assertEqual(result.url, RELEASES_URL)
                self.assertEqual(result.title, '未能检查更新')

    def test_reject_drafts_prereleases_and_malformed_json(self):
        for response in (release(draft=True), release(prerelease=True), release(draft=0),
                         release(prerelease='false'), '{"tag_name":"v9.0.0"}\n200',
                         'null\n200', '[]\n200', '<html>\n200', '200', '', 'bad\n2xx'):
            with self.subTest(response=response):
                result = self.lookup(response)
                self.assertEqual(result.title, '未能检查更新')
                self.assertEqual(result.url, RELEASES_URL)

    def test_http_errors_and_redirects_cannot_supply_links(self):
        for status, hint in [(403, '限制'), (429, '限制'), (404, '未找到'), (502, '502'), (302, '302')]:
            result = self.lookup(f'CANARY_PRIVATE_DATA\n{status}')
            self.assertIn(hint, result.message)
            self.assertNotIn('CANARY', repr(result))
            self.assertEqual(result.url, RELEASES_URL)

    def test_curl_errors_do_not_return_raw_diagnostics(self):
        for code, hint in [(6, '网络'), (28, '超时'), (35, 'HTTPS'), (60, '证书'), (63, '过大'),
                           (None, '网络')]:
            error = RuntimeError('CANARY_LOCAL_HOST')
            error.returncode = code
            with patch('guard.updates.run', side_effect=error):
                result = check_for_updates()
            self.assertIn(hint, result.message)
            self.assertNotIn('CANARY', repr(result))
        for error, hint in [(TimeoutError(), '超时'), (FileNotFoundError(), 'curl')]:
            with patch('guard.updates.run', side_effect=error):
                self.assertIn(hint, check_for_updates().message)

    def test_fixed_https_endpoint_no_user_settings_or_version(self):
        stop = threading.Event()
        with patch('guard.updates.run', return_value=release()) as request:
            check_for_updates(stop)
        args, timeout, token = request.call_args.args
        self.assertEqual(args[:2], ['curl.exe', '-q'])
        self.assertEqual(args[-1], 'https://api.github.com/repos/Pkaijie/v2rayn_split_guard/releases/latest')
        self.assertEqual(args[-1], LATEST_API)
        self.assertEqual(args[args.index('--proto') + 1], '=https')
        self.assertEqual(args[args.index('--max-time') + 1], '12')
        self.assertIn('--max-filesize', args)
        self.assertEqual(timeout, 15)
        self.assertIs(token, stop)
        self.assertFalse({'-L', '--location', '-k', '--insecure', '--user', '--data'} & set(args))
        self.assertNotIn(VERSION, ' '.join(args))

    def test_cancellation_before_during_and_after_request(self):
        stop = threading.Event()
        stop.set()
        with patch('guard.updates.run') as request, self.assertRaises(OperationCancelled):
            check_for_updates(stop)
        request.assert_not_called()
        stop.clear()
        with patch('guard.updates.run', side_effect=OperationCancelled), self.assertRaises(OperationCancelled):
            check_for_updates(stop)

        def finish(*args):
            stop.set()
            return release()

        with patch('guard.updates.run', side_effect=finish), self.assertRaises(OperationCancelled):
            check_for_updates(stop)


class UpdateWindowTests(QtCase):
    def setUp(self):
        super().setUp()
        self.app.show()
        self.app.navigate(3)
        QAPP.processEvents()

    def test_only_manual_lookup_preserves_unsaved_settings_and_opens_on_click(self):
        self.app.settings_fields['wlan'].setText('CANARY_UNSAVED')
        with patch('guard.updates.run', return_value=release('v99.1.0')) as request, \
             patch('guard.views.QDesktopServices.openUrl', return_value=True) as launch:
            self.app.navigate(0)
            self.app.poll()
            self.app.navigate(3)
            request.assert_not_called()
            self.app.update_button.click()
            pump_until(lambda: not self.app.busy)
            request.assert_called_once()
            self.assertNotIn('CANARY', repr(request.call_args))
            self.assertEqual(self.app.settings_fields['wlan'].text(), 'CANARY_UNSAVED')
            self.assertFalse((self.data / 'settings.json').exists())
            win = self.app._dialogs[-1]
            labels = {item.text() for item in win.findChildren(QLabel)}
            self.assertTrue({'发现新版本', 'v' + VERSION, 'v99.1.0'} <= labels)
            launch.assert_not_called()
            next(b for b in win.findChildren(QPushButton) if 'GitHub' in b.text()).click()
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0].toString(), RELEASES_URL + '/tag/v99.1.0')

    def test_failure_shows_fallback_url_if_browser_unavailable(self):
        with patch('guard.updates.run', side_effect=TimeoutError('CANARY')), \
             patch('guard.views.QDesktopServices.openUrl', return_value=False) as launch:
            self.app.update_button.click()
            pump_until(lambda: not self.app.busy)
            win = self.app._dialogs[-1]
            self.assertIn('未能检查更新', self.app.status.text())
            self.assertNotIn('CANARY', self.app.status.text())
            next(b for b in win.findChildren(QPushButton) if 'GitHub' in b.text()).click()
            self.assertEqual(launch.call_args.args[0].toString(), RELEASES_URL)
            self.assertTrue(any(RELEASES_URL in item.text() for item in win.findChildren(QLabel)))

    def test_async_cancel_prevents_duplicate_checks_and_dialog(self):
        threads = []

        def wait(args, timeout, stop):
            threads.append(QThread.currentThread() == QAPP.thread())
            stop.wait(1)
            return release()

        with patch('guard.updates.run', side_effect=wait) as request:
            self.app.update_button.click()
            pump_until(lambda: bool(threads))
            self.assertEqual(threads, [False])
            self.assertFalse(self.app.update_button.isEnabled())
            self.assertFalse(self.app.check_updates())
            self.app._operation.cancel_button.click()
            pump_until(lambda: not self.app.busy)
            request.assert_called_once()
        self.assertTrue(self.app.update_button.isEnabled())
        self.assertFalse(self.app._dialogs)
        self.assertIn('已取消检查更新', self.app.status.text())

    def test_quit_stops_check_without_result_window(self):
        started = threading.Event()

        def wait(args, timeout, stop):
            started.set()
            stop.wait(1)
            return release()

        with patch('guard.updates.run', side_effect=wait):
            self.app.update_button.click()
            pump_until(started.is_set)
            self.app.quit()
            pump_until(lambda: self.app._destroyed)
        self.assertIsNone(self.app._thread)
        self.assertFalse(self.app._dialogs)
