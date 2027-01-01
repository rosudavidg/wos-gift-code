import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib import error as urllib_error

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

import crawler
import migrate_gift_codes


class CrawlerTests(unittest.TestCase):
	def test_parser_extracts_only_expected_section_and_deduplicates(self):
		parser = crawler.GiftCodeParser()
		parser.feed('<h2>Other</h2><span class="known-code-text">IGNORE</span>'
			'<h2>Known Gift Codes</h2><span class="known-code-text">ABC123</span>'
			'<span class="known-code-text">ABC123</span><h2>Expired</h2>'
			'<span class="known-code-text">OLD</span>')
		self.assertEqual(parser.codes, ['ABC123'])

	def test_empty_source_does_not_update_database(self):
		with patch('crawler.fetch_gift_codes_html', return_value='<h2>Changed page</h2>'), \
			patch('crawler.fetch_fallback_gift_codes_html', return_value='<h2>Changed page</h2>'):
			with self.assertRaises(RuntimeError):
				crawler.get_gift_codes()

	def test_fetch_retries_browser_timeout_and_returns_content(self):
		first_page = unittest.mock.Mock()
		first_page.goto.return_value.status = 200
		first_page.wait_for_selector.side_effect = PlaywrightTimeoutError('timeout')
		second_page = unittest.mock.Mock()
		second_page.goto.return_value.status = 200
		second_page.content.return_value = '<span class="known-code-text">ABC</span>'
		browser = unittest.mock.Mock()
		browser.new_page.side_effect = [first_page, second_page]
		with patch('crawler.sync_playwright') as playwright, patch('crawler.sleep') as sleep:
			playwright.return_value.__enter__.return_value.chromium.launch.return_value = browser
			self.assertEqual(crawler.fetch_gift_codes_html(), second_page.content.return_value)
		sleep.assert_called_once_with(2)
		first_page.close.assert_called_once()
		second_page.close.assert_called_once()
		browser.close.assert_called_once()

	def test_fetch_reports_status_after_retries_exhausted(self):
		page = unittest.mock.Mock()
		page.goto.return_value.status = 403
		page.wait_for_selector.side_effect = PlaywrightTimeoutError('timeout')
		page.title.return_value = 'Access denied'
		page.url = 'https://example.com/'
		browser = unittest.mock.Mock()
		browser.new_page.return_value = page
		with patch('crawler.sync_playwright') as playwright, patch('crawler.sleep'), \
			patch('crawler.fetch_fallback_gift_codes_html', side_effect=RuntimeError('fallback unavailable')), \
			patch('builtins.print') as log, patch('crawler.api_request') as api:
			playwright.return_value.__enter__.return_value.chromium.launch.return_value = browser
			with self.assertRaisesRegex(RuntimeError, 'after 1 attempts:.*status=403'):
				crawler.main()
		self.assertEqual(browser.new_page.call_count, 1)
		self.assertEqual(page.close.call_count, 1)
		self.assertEqual(log.call_count, 2)
		browser.close.assert_called_once()
		api.assert_not_called()

	def test_fetch_reports_unknown_status_when_navigation_fails(self):
		page = unittest.mock.Mock()
		page.goto.side_effect = crawler.PlaywrightError('navigation failed')
		page.title.return_value = 'Error'
		page.url = 'about:blank'
		browser = unittest.mock.Mock()
		browser.new_page.return_value = page
		with patch('crawler.sync_playwright') as playwright, patch('crawler.sleep'), \
			patch('builtins.print'):
			playwright.return_value.__enter__.return_value.chromium.launch.return_value = browser
			with self.assertRaisesRegex(RuntimeError, 'status=unknown'):
				crawler.fetch_gift_codes_html()

	def test_discord_success_acknowledges_only_sent_codes(self):
		now = datetime.now(timezone.utc)
		state = {'pendingNewCodes': ['NEW'], 'notificationBaselineAt': now.isoformat(),
			'lastStatusSentAt': None, 'lastNewCodeAt': now.isoformat()}
		with patch('crawler.get_gift_codes', return_value=['NEW']), \
			patch('crawler.api_request', side_effect=[state, {}]) as api, \
			patch('crawler.send_discord_message', return_value=True):
			crawler.main()
		self.assertEqual(api.call_args_list[1].args, ('/notifications/acknowledge', {'codes': ['NEW']}))

	def test_failed_or_missing_discord_does_not_acknowledge(self):
		now = datetime.now(timezone.utc)
		state = {'pendingNewCodes': ['NEW'], 'notificationBaselineAt': now.isoformat(),
			'lastStatusSentAt': None, 'lastNewCodeAt': now.isoformat()}
		with patch('crawler.get_gift_codes', return_value=['NEW']), \
			patch('crawler.api_request', return_value=state) as api, \
			patch('crawler.send_discord_message', return_value=False):
			crawler.main()
		self.assertEqual(api.call_count, 1)

	def test_heartbeat_waits_for_last_discovery(self):
		now = datetime.now(timezone.utc)
		state = {'pendingNewCodes': [], 'notificationBaselineAt': (now - timedelta(days=2)).isoformat(),
			'lastStatusSentAt': (now - timedelta(days=2)).isoformat(), 'lastNewCodeAt': now.isoformat()}
		with patch('crawler.get_gift_codes', return_value=['OLD']), \
			patch('crawler.api_request', return_value=state), \
			patch('crawler.send_discord_message') as send:
			crawler.main()
		send.assert_not_called()

	def test_large_backlog_fits_discord_limit(self):
		codes = [f'CODE{index:04d}' for index in range(500)]
		batches = list(crawler.notification_batches(codes))
		self.assertGreater(len(batches), 1)
		self.assertEqual([code for batch in batches for code in batch], codes)
		for batch in batches:
			self.assertLessEqual(len(crawler.build_discord_message(batch).encode('utf-16-le')) // 2, 2000)

	def test_migration_passes_legacy_data_to_create_only_endpoint(self):
		legacy = {'codes': ['OLD'], 'last_status_sent_at': '2026-01-01T00:00:00+00:00'}
		with patch('sys.argv', ['migrate_gift_codes.py', 'legacy.json']), \
			patch('pathlib.Path.open', return_value=io.StringIO(json.dumps(legacy))), \
			patch('migrate_gift_codes.api_request', return_value={'codes': [{}]}) as api:
			migrate_gift_codes.main()
		api.assert_called_once_with('/initialize', {'codes': ['OLD'], 'lastStatusSentAt': legacy['last_status_sent_at']})

	def test_api_request_retries_transient_http_error(self):
		error = urllib_error.HTTPError(
			"https://example.com/gift-codes/observations", 503, "Unavailable", {},
			io.BytesIO(b"temporary"),
		)
		response = io.StringIO('{"ok": true}')
		opener = unittest.mock.Mock()
		opener.open.side_effect = [error, response]
		with patch.dict('os.environ', {
			'GIFT_CODE_API_URL': 'https://example.com',
			'GIFT_CODE_API_KEY': 'test-key',
		}), patch('crawler.build_opener', return_value=opener), patch('crawler.sleep'):
			result = crawler.api_request('/observations', {'codes': ['ABC']})
		self.assertEqual(result, {'ok': True})
		self.assertEqual(opener.open.call_count, 2)

	def test_fallback_parser_extracts_active_item_list(self):
		html = ('<script type="application/ld+json">'
			'{"@type":"ItemList","itemListElement":['
			'{"name":"Bye2026 — 1K Gems"},{"name":"JESSIE1230 — 100 Gems"}]}'
			'</script>')
		self.assertEqual(crawler.parse_fallback_gift_codes(html), ['Bye2026', 'JESSIE1230'])


if __name__ == '__main__':
	unittest.main()