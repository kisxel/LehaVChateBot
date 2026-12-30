import copy
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class DeletionReliabilityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch.object(main, 'DB_PATH', str(Path(folder.name) / 'test.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        health = patch.dict(main.deletion_health, {'recovered_retries': 0, 'last_failure': None}, clear=True)
        health.start()
        self.addCleanup(health.stop)
        with main.db() as conn:
            conn.execute("INSERT INTO senders VALUES(1264548383,'Pipisa Bot')")
            conn.execute("INSERT INTO sender_modes VALUES(1264548383,'keep')")
            conn.executemany("INSERT INTO filters(user_id,kind,phrase) VALUES(1264548383,'keep',?)",
                             [('писюн вырос',), ('топ',), ('уже играл',)])
            conn.execute("INSERT INTO sender_scope VALUES(1264548383)")
            conn.execute("INSERT INTO sender_chats VALUES(1264548383,-1001666369093)")
        self.message = {
            'message_id': 100, 'from': {'id': 1264548383, 'is_bot': True},
            'chat': {'id': -1001666369093, 'type': 'supergroup'},
            'animation': {'file_id': 'sample-gif'},
            'caption': ('🌟 Сегодня на вскрытии случилось то, о чем я не могу говорить с коллегами...'
                        '\nПомоги выбрать между этими платьями, а то я застряла...'
                        '\nПомочь ИИ вайфу 👈'),
            'caption_entities': [{'type': 'text_link', 'offset': 0, 'length': 2,
                                  'url': 'https://t.me/anychars18_bot?start=sample'}],
            'reply_markup': {'inline_keyboard': [[{'text': 'топ', 'url': 'https://example.com/'}]]},
            'forward_origin': {'type': 'user', 'sender_user': {'id': 42, 'is_bot': True}},
        }

    def count_deletions(self):
        with main.db() as conn:
            return conn.execute('SELECT COUNT(*) FROM deletion_events').fetchone()[0]

    def test_reported_ad_uses_actual_sender_and_caption(self):
        with patch.object(main, 'api') as api:
            main.moderate(self.message)
            api.assert_called_once_with('deleteMessage', {'chat_id': -1001666369093, 'message_id': 100}, timeout=12)
        self.assertEqual(self.count_deletions(), 1)

    def test_untracked_sender_and_unselected_chat_are_untouched(self):
        with patch.object(main, 'api') as api:
            other_sender = copy.deepcopy(self.message)
            other_sender['from']['id'] = 42
            main.moderate(other_sender)
            other_chat = copy.deepcopy(self.message)
            other_chat['chat']['id'] = -200
            main.moderate(other_chat)
            api.assert_not_called()
        self.assertEqual(self.count_deletions(), 0)

    def test_transient_failures_recover_and_count_once(self):
        errors = [main.urllib.error.URLError('temporary network failure'),
                  main.TelegramAPIError('Bad Gateway', 502)]
        with patch.object(main, 'api', side_effect=errors + [True]) as api, patch.object(main.time, 'sleep') as sleep:
            main.moderate(self.message)
            self.assertEqual(api.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
            self.assertTrue(all(call.args[1] == {'chat_id': -1001666369093, 'message_id': 100}
                                for call in api.call_args_list))
        self.assertEqual(self.count_deletions(), 1)
        self.assertEqual(main.deletion_health['recovered_retries'], 1)
        self.assertIsNone(main.deletion_health['last_failure'])

    def test_telegram_rate_limit_delay_is_respected(self):
        with patch.object(main, 'api', side_effect=[main.TelegramAPIError('Too Many Requests', 429, 7), True]) as api, patch.object(main.time, 'sleep') as sleep:
            main.moderate(self.message)
            sleep.assert_called_once_with(7)
            self.assertEqual(api.call_count, 2)
        self.assertEqual(self.count_deletions(), 1)

    def test_permanent_errors_do_not_retry(self):
        for code in (400, 401, 403):
            with self.subTest(code=code), patch.object(main, 'api', side_effect=main.TelegramAPIError('Forbidden', code)) as api, patch.object(main.time, 'sleep') as sleep:
                main.moderate(self.message)
                self.assertEqual(api.call_count, 1)
                sleep.assert_not_called()
        self.assertEqual(self.count_deletions(), 0)
        self.assertEqual(main.deletion_health['last_failure']['message_id'], 100)
        self.assertNotIn('caption', main.deletion_health['last_failure'])

    def test_attempts_and_wait_are_bounded(self):
        with patch.object(main, 'api', side_effect=TimeoutError('timed out')) as api, patch.object(main.time, 'sleep') as sleep:
            main.moderate(self.message)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
        self.assertEqual(self.count_deletions(), 0)
        with patch.object(main, 'api', side_effect=main.TelegramAPIError('Too Many Requests', 429, 120)) as api, patch.object(main.time, 'sleep') as sleep:
            main.moderate(self.message)
            self.assertEqual(api.call_count, 1)
            sleep.assert_not_called()

    def test_last_failure_visible_in_owner_diagnostics(self):
        with patch.object(main, 'api', side_effect=main.TelegramAPIError('Forbidden: cannot delete', 403)):
            main.moderate(self.message)
        with patch.object(main, 'api', return_value={'id': 5}), patch.object(main, 'show') as show:
            main.check_access()
            self.assertIn('Forbidden: cannot delete', show.call_args.args[1])
            self.assertIn('сообщение 100', show.call_args.args[1])
            self.assertNotIn('Сегодня на вскрытии', show.call_args.args[1])


class TelegramErrorParsingTests(unittest.TestCase):
    def test_http_error_preserves_rate_limit_metadata(self):
        error = main.urllib.error.HTTPError('https://example.invalid/', 429, 'rate limited', {},
            io.BytesIO(b'{"ok":false,"error_code":429,"description":"Too Many Requests","parameters":{"retry_after":5}}'))
        with patch.object(main.urllib.request, 'urlopen', side_effect=error):
            with self.assertRaises(main.TelegramAPIError) as caught:
                main.api('deleteMessage', {})
        self.assertEqual(caught.exception.error_code, 429)
        self.assertEqual(caught.exception.retry_after, 5)

    def test_non_json_server_error_preserves_http_status(self):
        error = main.urllib.error.HTTPError('https://example.invalid/', 502, 'gateway', {},
                                           io.BytesIO(b'<html>Bad Gateway</html>'))
        with patch.object(main.urllib.request, 'urlopen', side_effect=error):
            with self.assertRaises(main.TelegramAPIError) as caught:
                main.api('deleteMessage', {})
        self.assertEqual(caught.exception.error_code, 502)


if __name__ == '__main__':
    unittest.main()
