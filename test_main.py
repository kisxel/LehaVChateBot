import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


# Incoming rich_message structure captured from Pipisa Bot's leaderboard.
LEADERBOARD = {
    'message_id': 1628,
    'from': {'id': 1264548383, 'is_bot': True},
    'chat': {'id': -1003377952473, 'type': 'supergroup'},
    'rich_message': {'blocks': [
        {'type': 'heading', 'text': ['Топ 10 игроков ', {
            'type': 'custom_emoji', 'custom_emoji_id': '5415655814079723871',
            'alternative_text': '🔝'}], 'size': 3},
        {'type': 'table', 'cells': [
            [{'text': '№'}, {'text': 'Игрок'}, {'text': 'См'}, {'text': 'Сегодня'}],
            [{'text': '1'}, {'text': ['Алексей', {'type': 'custom_emoji',
                'custom_emoji_id': '5314628399342299006', 'alternative_text': '🍆'}]},
             {'text': {'type': 'bold', 'text': '25'}}, {'text': '+7'}]
        ], 'is_bordered': True, 'is_striped': True, 'is_compact': True}
    ]}
}


class RichMessageTests(unittest.TestCase):
    def test_captured_leaderboard(self):
        text = main.message_text(LEADERBOARD)
        self.assertIn('топ 10 игроков 🔝', text)
        self.assertIn('алексей🍆\t25\t+7', text)
        self.assertNotIn('5415655814079723871', text)

    def test_split_inline_word_and_hidden_metadata(self):
        value = {'rich_message': {'blocks': [{'type': 'paragraph', 'text': [
            'Т', {'type': 'bold', 'text': 'о'},
            {'type': 'url', 'text': 'п', 'url': 'https://hidden.example/spam'}]}]}}
        self.assertEqual(main.message_text(value), 'топ')

    def test_nested_blocks_and_caption(self):
        message = {'rich_message': {'blocks': [
            {'type': 'details', 'summary': 'Заголовок', 'blocks': [
                {'type': 'list', 'items': [{'label': '1.', 'blocks': [
                    {'type': 'paragraph', 'text': 'Вложенный текст'}]}]}]},
            {'type': 'photo', 'photo': [{'file_id': 'hidden'}],
             'caption': {'text': {'type': 'italic', 'text': 'Подпись'}, 'credit': 'Автор'}}]}}
        text = main.message_text(message)
        for phrase in ('заголовок', 'вложенный текст', 'подпись', 'автор'):
            self.assertIn(phrase, text)
        self.assertNotIn('hidden', text)

    def test_regular_messages(self):
        self.assertEqual(main.message_text({'text': 'ТОП', 'entities': [{'type': 'bold'}]}), 'топ')
        self.assertEqual(main.message_text({'caption': 'ТОП'}), 'топ')
        self.assertEqual(main.message_text({'photo': [{'file_id': 'топ'}]}), '')

    def test_moderation_for_both_modes_and_edits(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(main, 'DB_PATH', str(Path(folder) / 'test.db')), patch.object(main, 'api') as api:
            with main.db() as conn:
                conn.execute("INSERT INTO senders VALUES(1264548383, 'Test')")
                conn.execute("INSERT INTO sender_modes VALUES(1264548383, 'keep')")
                conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(1264548383,'keep','топ')")
                conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(1264548383,'delete','топ')")
            main.handle_update({'message': LEADERBOARD})
            api.assert_not_called()
            changed = copy.deepcopy(LEADERBOARD)
            changed['rich_message']['blocks'][0]['text'] = 'Другой заголовок'
            main.handle_update({'edited_message': changed})
            api.assert_called_once_with('deleteMessage', {'chat_id': -1003377952473, 'message_id': 1628}, timeout=12)
            api.reset_mock()
            with main.db() as conn:
                conn.execute("UPDATE sender_modes SET mode='delete'")
            main.handle_update({'message': LEADERBOARD})
            api.assert_called_once()
            api.reset_mock()
            main.handle_update({'message': changed})
            api.assert_not_called()


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = patch.object(main, 'DB_PATH', str(Path(self.folder.name) / 'test.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        with main.db() as conn:
            for uid in (7, 8):
                conn.execute("INSERT INTO senders VALUES(?, 'Test')", (uid,))
                conn.execute("INSERT INTO sender_modes VALUES(?, 'keep')", (uid,))
                conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(?,'keep','топ')", (uid,))
        self.message = {'message_id': 1, 'from': {'id': 7},
                        'chat': {'id': -100, 'type': 'supergroup', 'title': 'Group'}, 'text': 'Удаляемое'}

    def enable(self):
        with patch.object(main, 'api'):
            main.callback('notify:7')

    def test_default_off_toggle_persistence_and_independent_ids(self):
        with patch.object(main, 'api') as api:
            main.moderate(self.message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['deleteMessage'])
        self.enable()
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT * FROM sender_notifications').fetchall(), [(7,)])
        with patch.object(main, 'api') as api:
            other = copy.deepcopy(self.message)
            other['from']['id'] = 8
            main.moderate(other)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['deleteMessage'])
        self.enable()
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT * FROM sender_notifications').fetchall(), [])

    def test_copy_before_delete_and_no_notification_for_kept_messages(self):
        self.enable()
        with patch.object(main, 'api') as api:
            main.moderate(self.message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['sendMessage', 'deleteMessage'])
            self.assertIn('Собираюсь удалить', api.call_args_list[0].args[1]['text'])
            self.assertIn('Удаляемое', api.call_args_list[0].args[1]['text'])
            api.reset_mock()
            kept = copy.deepcopy(self.message)
            kept['text'] = 'ТОП'
            main.moderate(kept)
            api.assert_not_called()

    def test_rich_message_fallback_and_delivery_failure(self):
        self.enable()
        message = copy.deepcopy(self.message)
        message.pop('text')
        message['rich_message'] = {'blocks': [{'type': 'heading', 'text': 'Заголовок'}]}
        def fail_copy(method, payload=None, **kwargs):
            if method == 'copyMessage':
                raise RuntimeError('cannot copy')
        with patch.object(main, 'api', side_effect=fail_copy) as api:
            main.moderate(message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['sendMessage', 'deleteMessage'])
            self.assertIn('Заголовок', api.call_args_list[0].args[1]['text'])
        with patch.object(main, 'api') as api:
            api.side_effect = lambda method, payload=None, **kwargs: (_ for _ in ()).throw(RuntimeError('unavailable')) if method == 'sendMessage' else None
            main.moderate(message)
            self.assertEqual(api.call_args_list[-1].args[0], 'deleteMessage')

    def test_photo_caption_is_one_notification_before_delete(self):
        self.enable()
        message = copy.deepcopy(self.message)
        message.pop('text')
        message['photo'] = [{'file_id': 'photo'}]
        message['caption'] = 'Оригинальная подпись'
        with patch.object(main, 'api') as api:
            main.moderate(message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['copyMessage', 'deleteMessage'])
            payload = api.call_args_list[0].args[1]
            self.assertIn('Собираюсь удалить', payload['caption'])
            self.assertIn('Оригинальная подпись', payload['caption'])
            self.assertEqual(payload['chat_id'], main.OWNER_ID)
        def fail_copy(method, payload=None, **kwargs):
            if method == 'copyMessage':
                raise RuntimeError('cannot copy')
        with patch.object(main, 'api', side_effect=fail_copy) as api:
            main.moderate(message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['copyMessage', 'sendMessage', 'deleteMessage'])

    def test_long_notification_remains_one_message(self):
        self.enable()
        message = copy.deepcopy(self.message)
        message['text'] = '😀' * 4000
        with patch.object(main, 'api') as api:
            main.moderate(message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['sendMessage', 'deleteMessage'])
            text = api.call_args_list[0].args[1]['text']
            self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 3500)
            self.assertIn('текст сокращён', text)
        message.pop('text')
        message['photo'] = [{'file_id': 'photo'}]
        message['caption'] = '😀' * 1000
        with patch.object(main, 'api') as api:
            main.moderate(message)
            self.assertEqual([c.args[0] for c in api.call_args_list], ['copyMessage', 'deleteMessage'])
            caption = api.call_args_list[0].args[1]['caption']
            self.assertLessEqual(len(caption.encode('utf-16-le')) // 2, 1024)

    def test_unauthorized_callback_and_cleanup(self):
        with patch.object(main, 'api') as api:
            main.handle_update({'callback_query': {'id': 'x', 'from': {'id': 123},
                'message': {'chat': {'id': 123}}, 'data': 'notify:7'}})
            api.assert_not_called()
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT * FROM sender_notifications').fetchall(), [])
        self.enable()
        with patch.object(main, 'api'):
            main.callback('drop:7')
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT * FROM sender_notifications').fetchall(), [])


class PrivateMenuTests(unittest.TestCase):
    def test_commands_are_published_only_to_owner(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(main, 'DB_PATH', str(Path(folder) / 'test.db')), patch.object(main, 'api') as api:
            with main.db() as conn:
                conn.execute("INSERT INTO chats VALUES(-100,'Group','supergroup')")
            main.configure_commands()
            published = [c.args[1] for c in api.call_args_list if c.args[0] == 'setMyCommands']
            self.assertEqual(len(published), 3)
            for payload in published:
                self.assertEqual(payload['scope'], {'type': 'chat', 'chat_id': main.OWNER_ID})
                self.assertEqual(payload['commands'][0]['command'], 'start')
            cleared = [c.args[1]['scope'] for c in api.call_args_list if c.args[0] == 'deleteMyCommands']
            self.assertIn({'type': 'default'}, cleared)
            self.assertIn({'type': 'all_group_chats'}, cleared)
            self.assertIn({'type': 'chat', 'chat_id': -100}, cleared)

    def test_no_answers_in_groups_or_to_other_users(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(main, 'DB_PATH', str(Path(folder) / 'test.db')), patch.object(main, 'api') as api:
            for uid in (main.OWNER_ID, 42):
                for text in ('/start', '/start@lehavchatebot', 'hello'):
                    main.handle_update({'message': {'message_id': 1, 'from': {'id': uid},
                        'chat': {'id': -100, 'type': 'supergroup'}, 'text': text}})
            main.handle_update({'message': {'message_id': 1, 'from': {'id': 42},
                'chat': {'id': 42, 'type': 'private'}, 'text': '/start'}})
            main.handle_update({'callback_query': {'id': 'x', 'from': {'id': main.OWNER_ID},
                'message': {'chat': {'id': -100}}, 'data': 'home'}})
            api.assert_not_called()
            main.handle_update({'message': {'message_id': 1, 'from': {'id': main.OWNER_ID},
                'chat': {'id': main.OWNER_ID, 'type': 'private'}, 'text': '/start'}})
            self.assertEqual(api.call_args.args[0], 'sendMessage')
            self.assertEqual(api.call_args.args[1]['chat_id'], main.OWNER_ID)


class PanelEditingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = patch.object(main, 'DB_PATH', str(Path(self.folder.name) / 'test.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        main.pending.clear()
        main.ui_pages.clear()
        self.addCleanup(main.pending.clear)
        self.addCleanup(main.ui_pages.clear)
        with main.db() as conn:
            conn.execute("INSERT INTO senders VALUES(7,'Test')")
            conn.execute("INSERT INTO sender_modes VALUES(7,'keep')")
            conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(7,'keep','топ')")
            conn.execute("INSERT INTO chats VALUES(-100,'Group','supergroup')")

    def press(self, data):
        main.handle_update({'callback_query': {'id': 'query', 'from': {'id': main.OWNER_ID},
            'message': {'message_id': 99, 'chat': {'id': main.OWNER_ID}}, 'data': data}})

    def type_text(self, text):
        main.handle_update({'message': {'message_id': 101, 'from': {'id': main.OWNER_ID},
            'chat': {'id': main.OWNER_ID, 'type': 'private'}, 'text': text}})

    def test_navigation_and_switches_edit_same_message(self):
        with patch.object(main, 'api') as api:
            for data in ('home', 'list', 'card:7', 'notify:7', 'notify:7', 'modes:7',
                         'allowmode:7', 'blockmode:7', 'offmode:7', 'allowmode:7',
                         'groups:7', 'selected:7', 'toggle:-100:7', 'all:7',
                         'phrases:7', 'help:7', 'confirm:7', 'card:7', 'chats', 'add'):
                api.reset_mock()
                self.press(data)
                self.assertEqual([c.args[0] for c in api.call_args_list],
                                 ['answerCallbackQuery', 'editMessageText'], data)
                self.assertEqual(api.call_args.args[1]['message_id'], 99)

    def test_text_input_reuses_panel(self):
        with patch.object(main, 'api') as api:
            self.press('label:7')
            api.reset_mock()
            self.type_text('New label')
            self.assertEqual(api.call_args.args[0], 'editMessageText')
            self.assertEqual(api.call_args.args[1]['message_id'], 99)
            self.press('keep:7')
            api.reset_mock()
            self.type_text('новая фраза')
            self.assertEqual(api.call_args.args[0], 'editMessageText')
            self.assertIn('новая фраза', api.call_args.args[1]['text'])
            self.press('add')
            self.type_text('123')
            self.press('create:123')
            self.assertEqual(api.call_args.args[0], 'editMessageText')
            self.assertIn('123', api.call_args.args[1]['text'])

    def test_multiple_pages_do_not_send_extra_messages(self):
        with main.db() as conn:
            conn.executemany("INSERT INTO filters(user_id,kind,phrase) VALUES(7,'keep',?)",
                             [(f'phrase {i}',) for i in range(15)])
        with patch.object(main, 'api') as api:
            self.press('phrases:7')
            self.assertEqual(len(main.ui_pages[(main.OWNER_ID, 99)]), 6)
            api.reset_mock()
            self.press('view:1')
            self.assertEqual([c.args[0] for c in api.call_args_list], ['answerCallbackQuery', 'editMessageText'])
            self.assertIn('phrase 2', api.call_args.args[1]['text'])
            self.assertNotIn('phrase 0', api.call_args.args[1]['text'])

    def test_repeated_view_and_missing_message(self):
        def unchanged(method, payload=None):
            if method == 'editMessageText':
                raise RuntimeError('Bad Request: message is not modified')
        with patch.object(main, 'api', side_effect=unchanged) as api:
            self.press('card:7')
            self.assertNotIn('sendMessage', [c.args[0] for c in api.call_args_list])
        def missing(method, payload=None):
            if method == 'editMessageText':
                raise RuntimeError('Bad Request: message to edit not found')
            return {'message_id': 100}
        with patch.object(main, 'api', side_effect=missing) as api:
            self.press('card:7')
            self.assertEqual(api.call_args.args[0], 'sendMessage')


class MemberSafetyTests(unittest.TestCase):
    def test_member_management_is_blocked_before_network(self):
        methods = ('banChatMember', 'kickChatMember', 'unbanChatMember',
                   'restrictChatMember', 'banChatSenderChat', 'unbanChatSenderChat',
                   'promoteChatMember', 'setChatPermissions', 'deleteMessages',
                   'leaveChat', 'unknownMethod', 'BANChatMember')
        with patch.object(main.urllib.request, 'urlopen') as network:
            for method in methods:
                with self.subTest(method=method), self.assertRaises(ValueError):
                    main.api(method, {'chat_id': -100, 'user_id': 7})
            network.assert_not_called()

    def test_all_current_calls_use_explicit_permitted_methods(self):
        import ast
        tree = ast.parse(Path(main.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'api':
                self.assertIsInstance(node.args[0], ast.Constant)
                self.assertIn(node.args[0].value, main.ALLOWED_API_METHODS)

    def test_unlisted_sender_messages_are_not_deleted(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(main, 'DB_PATH', str(Path(folder) / 'test.db')), patch.object(main, 'api') as api:
            with main.db() as conn:
                conn.execute("INSERT INTO senders VALUES(7,'Watched')")
                conn.execute("INSERT INTO sender_modes VALUES(7,'keep')")
                conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(7,'keep','топ')")
            for is_bot in (True, False):
                main.moderate({'message_id': 1, 'from': {'id': 8, 'is_bot': is_bot},
                               'chat': {'id': -100, 'type': 'supergroup'}, 'text': 'другое'})
            api.assert_not_called()


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = patch.object(main, 'DB_PATH', str(Path(self.folder.name) / 'test.db'))
        patcher.start()
        self.addCleanup(patcher.stop)
        main.pending.clear()
        self.addCleanup(main.pending.clear)
        with main.db() as conn:
            conn.execute("INSERT INTO senders VALUES(7,'Test')")
            conn.execute("INSERT INTO sender_modes VALUES(7,'keep')")
            conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(7,'keep','топ')")
        self.message = {'message_id': 1, 'from': {'id': 7},
                        'chat': {'id': -100, 'type': 'supergroup'}, 'text': 'other'}

    def test_success_only_and_duplicates(self):
        with patch.object(main, 'api', side_effect=RuntimeError('no permission')):
            main.moderate(self.message)
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM deletion_events').fetchone()[0], 0)
        with patch.object(main, 'api'):
            main.moderate(self.message)
            main.moderate(self.message)
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM deletion_events').fetchone()[0], 1)
        with patch.object(main, 'api'):
            main.callback('drop:7')
        with main.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM deletion_events').fetchone()[0], 1)

    def test_moscow_day_and_seven_calendar_days(self):
        tz = main.timezone(main.timedelta(hours=3))
        today = main.datetime(2026, 11, 15, tzinfo=tz).timestamp()
        week = today - 6 * 86400
        now = today + 3600
        with main.db() as conn:
            conn.executemany('INSERT INTO deletion_events VALUES(-100,?,7,?,?)',
                [(i, 'Test', ts) for i, ts in enumerate((week - 1, week, today - 1, today, now, now + 1), 1)])
            conn.execute('INSERT INTO deletion_events VALUES(-100,10,8,?,?)', ('Other', today))
        with patch.object(main, 'show') as show:
            main.statistics(now=now)
            text = show.call_args.args[1]
            self.assertIn('Сегодня: 3', text)
            self.assertIn('За 7 дней, включая сегодня: 5', text)
            main.statistics(7, now=now)
            text = show.call_args.args[1]
            self.assertIn('Сегодня: 2', text)
            self.assertIn('За 7 дней, включая сегодня: 4', text)

    def test_button_edits_panel_and_empty_statistics(self):
        with patch.object(main, 'api') as api:
            for action in ('stats', 'stats:7'):
                api.reset_mock()
                main.handle_update({'callback_query': {'id': 'query', 'from': {'id': main.OWNER_ID},
                    'message': {'message_id': 99, 'chat': {'id': main.OWNER_ID}}, 'data': action}})
                self.assertEqual([c.args[0] for c in api.call_args_list], ['answerCallbackQuery', 'editMessageText'])
                self.assertIn('Сегодня: 0', api.call_args.args[1]['text'])
                self.assertIn('За 7 дней, включая сегодня: 0', api.call_args.args[1]['text'])


class ChatDiscoveryTests(unittest.TestCase):
    def test_anonymous_message_discovers_chat_without_moderation(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(main, 'DB_PATH', str(Path(folder) / 'test.db')), patch.object(main, 'api') as api:
            with main.db() as conn:
                conn.execute("INSERT INTO senders VALUES(1087968824,'Anonymous')")
                conn.execute("INSERT INTO sender_modes VALUES(1087968824,'keep')")
                conn.execute("INSERT INTO filters(user_id,kind,phrase) VALUES(1087968824,'keep','топ')")
            message = {'message_id': 1160006, 'from': {'id': 1087968824, 'is_bot': True},
                       'sender_chat': {'id': -1001361134513, 'type': 'supergroup'},
                       'chat': {'id': -1001361134513, 'type': 'supergroup', 'title': 'Лексик беседа бибизян'},
                       'text': '.'}
            main.handle_update({'message': message})
            api.assert_not_called()
            with main.db() as conn:
                self.assertEqual(conn.execute('SELECT chat_id,title FROM chats').fetchall(),
                                 [(-1001361134513, 'Лексик беседа бибизян')])
            message['chat']['title'] = 'Новое название'
            main.handle_update({'message': message})
            with main.db() as conn:
                self.assertEqual(conn.execute('SELECT title FROM chats').fetchall(), [('Новое название',)])
            with patch.object(main, 'show') as show:
                main.callback('chats')
                self.assertIn('-1001361134513', show.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
