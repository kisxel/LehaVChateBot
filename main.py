#!/usr/bin/env python3
"""Small Telegram moderation bot. Python standard library only."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.request

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "1001908450"))
DB_PATH = os.environ.get("DB_PATH", "data/moderator.sqlite3")
DEBUG_MESSAGE_PAYLOAD = os.environ.get("DEBUG_MESSAGE_PAYLOAD", "").lower() in ("1", "true", "yes")
API = f"https://api.telegram.org/bot{TOKEN}/"
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")


@contextmanager
def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS senders (user_id INTEGER PRIMARY KEY, label TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS filters (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('keep','delete')), phrase TEXT NOT NULL, UNIQUE(user_id,kind,phrase));
        CREATE TABLE IF NOT EXISTS sender_modes (user_id INTEGER PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('keep','delete','off')));
        CREATE TABLE IF NOT EXISTS sender_notifications (user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS sender_scope (user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS sender_chats (user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            PRIMARY KEY(user_id,chat_id));
        CREATE TABLE IF NOT EXISTS deletion_events (
            chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            label TEXT NOT NULL, deleted_at REAL NOT NULL, PRIMARY KEY(chat_id,message_id));
        CREATE INDEX IF NOT EXISTS deletion_events_time ON deletion_events(deleted_at);
        CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL);
    """)
    try:
        with conn:
            conn.execute("""INSERT OR IGNORE INTO sender_modes(user_id,mode)
                SELECT user_id, CASE WHEN COUNT(DISTINCT kind)=1 THEN MIN(kind) ELSE 'off' END
                FROM filters GROUP BY user_id""")
            yield conn
    finally:
        conn.close()


# Only these Telegram operations are permitted. Member management is deliberately
# absent: no banning, kicking, muting, restricting or changing admin rights.
ALLOWED_API_METHODS = frozenset({
    "getMe", "getChatMember", "getUpdates", "deleteWebhook",
    "sendMessage", "copyMessage", "editMessageText", "answerCallbackQuery",
    "setMyCommands", "deleteMyCommands", "setChatMenuButton", "deleteMessage",
})


class TelegramAPIError(RuntimeError):
    def __init__(self, description, error_code=None, retry_after=None):
        super().__init__(description)
        self.error_code = error_code
        self.retry_after = retry_after


def api(method, payload=None, timeout=45):
    if method not in ALLOWED_API_METHODS:
        raise ValueError(f"Telegram API method is forbidden: {method}")
    body = json.dumps(payload or {}).encode()
    req = urllib.request.Request(API + method, data=body, headers={"Content-Type": "application/json"})
    http_status = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        try:
            result = json.loads(exc.read())
        except Exception:
            result = {"ok": False, "description": f"Telegram HTTP {exc.code}"}
    if not result.get("ok"):
        raise TelegramAPIError(result.get("description", "Telegram API error"),
                               result.get("error_code", http_status),
                               (result.get("parameters") or {}).get("retry_after"))
    return result["result"]


# Bounded diagnostics in memory only; never retain message text or write logs.
deletion_health = {"recovered_retries": 0, "last_failure": None}


def delete_message_with_retry(message):
    payload = {"chat_id": message["chat"]["id"], "message_id": message["message_id"]}
    for attempt in range(3):
        try:
            api("deleteMessage", payload, timeout=12)
            if attempt:
                deletion_health["recovered_retries"] += 1
            return
        except Exception as exc:
            delay = 1 << attempt
            retryable = isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))
            if isinstance(exc, TelegramAPIError):
                retryable = exc.error_code == 429 or (
                    isinstance(exc.error_code, int) and 500 <= exc.error_code < 600)
                if exc.retry_after is not None:
                    delay = exc.retry_after
            # Honor Telegram's delay, but do not stall the polling loop for minutes.
            if (not retryable or attempt == 2 or not isinstance(delay, (int, float))
                    or not 0 <= delay <= 30):
                deletion_health["last_failure"] = {
                    **payload, "user_id": message.get("from", {}).get("id"),
                    "at": time.time(), "error": str(exc)[:500],
                }
                raise
            time.sleep(delay)


def send(chat_id, text, markup=None):
    if len(text) > 3500:
        for start in range(0, len(text), 3500):
            send(chat_id, text[start:start + 3500], markup if start + 3500 >= len(text) else None)
        return
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    return api("sendMessage", payload)


pending = {}


ui_views = ContextVar("ui_views", default=None)
ui_pages = {}


def show(chat_id, text, markup=None):
    """Queue panel views; moderation notifications still use send()."""
    views = ui_views.get()
    if views is None:
        return send(chat_id, text, markup)
    for start in range(0, max(1, len(text)), 1800):
        views.append((text[start:start + 1800], markup or {"inline_keyboard": []}))


def render_ui(chat_id, message_id, pages, page=0):
    page = min(max(0, page), len(pages) - 1)
    text, markup = pages[page]
    rows = [list(row) for row in markup.get("inline_keyboard", [])]
    if len(pages) > 1:
        nav = []
        if page:
            nav.append({"text": "←", "callback_data": f"view:{page - 1}"})
        nav.append({"text": f"{page + 1}/{len(pages)}", "callback_data": f"view:{page}"})
        if page + 1 < len(pages):
            nav.append({"text": "→", "callback_data": f"view:{page + 1}"})
        rows.append(nav)
    markup = {"inline_keyboard": rows}
    if message_id is not None:
        try:
            api("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                   "text": text, "reply_markup": markup,
                                   "disable_web_page_preview": True})
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                pass
            elif any(reason in str(exc).lower() for reason in
                     ("message to edit not found", "message can't be edited", "message can not be edited")):
                logging.info("Panel %s is unavailable; creating a replacement", message_id)
                result = send(chat_id, text, markup)
                message_id = result["message_id"]
            else:
                raise
    else:
        result = send(chat_id, text, markup)
        message_id = result["message_id"]
    ui_pages[(chat_id, message_id)] = pages
    # Keep only recent panels; old buttons rebuild their view after a restart.
    while len(ui_pages) > 100:
        del ui_pages[next(iter(ui_pages))]
    if pending.get("step"):
        pending["_ui_message"] = message_id
    return message_id


@contextmanager
def ui_render(chat_id, message_id=None):
    views = []
    token = ui_views.set(views)
    try:
        yield
        if views:
            render_ui(chat_id, message_id, views)
    finally:
        ui_views.reset(token)


def buttons(rows):
    return {"inline_keyboard": [[{"text": title, "callback_data": data} for title, data in row] for row in rows]}


def panel(chat_id):
    pending.clear()
    show(chat_id, "Отправители для модерации", buttons([
        [("Список ID", "list"), ("Добавить ID", "add")],
        [("📊 Статистика", "stats")],
        [("Чаты", "chats"), ("Проверить права", "check")],
    ]))


MODE_NAMES = {"keep": "Удалять всё, кроме фраз", "delete": "Удалять сообщения с фразами", "off": "Выключено"}


def mode_for(conn, uid):
    row = conn.execute("SELECT mode FROM sender_modes WHERE user_id=?", (uid,)).fetchone()
    return row[0] if row else "off"


def modes(uid):
    with db() as conn:
        mode = mode_for(conn, uid)
    rows = [[(("✅ " if mode == value else "") + MODE_NAMES[value], f"{action}:{uid}")]
            for value, action in (("keep", "allowmode"), ("delete", "blockmode"), ("off", "offmode"))]
    rows.append([("Назад", f"card:{uid}")])
    show(OWNER_ID, "Выберите один режим для этого ID.\nСписки фраз хранятся отдельно; работает только выбранный режим.", buttons(rows))


def card(uid):
    with db() as conn:
        target = conn.execute("SELECT label FROM senders WHERE user_id=?", (uid,)).fetchone()
        notify = bool(conn.execute("SELECT 1 FROM sender_notifications WHERE user_id=?", (uid,)).fetchone())
        mode = mode_for(conn, uid)
        counts = dict(conn.execute("SELECT kind,COUNT(*) FROM filters WHERE user_id=? GROUP BY kind", (uid,)))
        scoped = conn.execute("SELECT 1 FROM sender_scope WHERE user_id=?", (uid,)).fetchone()
        count = conn.execute("SELECT COUNT(*) FROM sender_chats WHERE user_id=?", (uid,)).fetchone()[0]
    if target is None:
        panel(OWNER_ID)
        return
    scope = f"Выбрано групп: {count}" if scoped else "Все группы"
    text = (f"{target[0] or 'Без подписи'}\nID: {uid}\nГде работает: {scope}\n"
            f"Режим: {MODE_NAMES[mode]}\nФраз в этом режиме: {counts.get(mode, 0)}")
    if mode != "off" and not counts.get(mode):
        text += "\nУдаление выключено — добавьте фразы."
    show(OWNER_ID, text, buttons([
        [("Режим удаления", f"modes:{uid}"), ("📊 Статистика", f"stats:{uid}")],
        [("Группы", f"groups:{uid}"), ("Список фраз", f"phrases:{uid}")],
        [(("🔔 Тестовые уведомления: вкл" if notify else "🔕 Тестовые уведомления: выкл"), f"notify:{uid}")],
        [("Изменить подпись", f"label:{uid}")],
        [("Удалить ID", f"confirm:{uid}"), ("К списку", "list")],
    ]))


def phrases(uid):
    with db() as conn:
        mode = mode_for(conn, uid)
        filters = conn.execute("SELECT id,kind,phrase FROM filters WHERE user_id=? AND kind=? ORDER BY id", (uid,mode)).fetchall()
    if mode == "off":
        modes(uid)
        return
    for start in range(0, max(1, len(filters)), 3):
        page = filters[start:start + 3]
        lines = [MODE_NAMES[mode]]
        rows = []
        for fid, kind, phrase in page:
            icon = "✅" if kind == "keep" else "🗑"
            lines.append(f"\n{icon} {phrase}")
            rows.append([(f"Убрать: {phrase[:35]}", f"remove:{fid}:{uid}")])
        if not filters:
            lines.append("\nПока нет фраз.")
        rows += [[("Добавить слово, букву или фразу", f"{mode}:{uid}")],
                 [("Сменить режим", f"modes:{uid}")],
                 [("Как работают фразы", f"help:{uid}"), ("Назад", f"card:{uid}")]]
        show(OWNER_ID, "\n".join(lines), buttons(rows))


def groups(uid):
    with db() as conn:
        scoped = conn.execute("SELECT 1 FROM sender_scope WHERE user_id=?", (uid,)).fetchone()
        chats = conn.execute("SELECT chat_id,title FROM chats ORDER BY title,chat_id").fetchall()
        selected = {row[0] for row in conn.execute("SELECT chat_id FROM sender_chats WHERE user_id=?", (uid,))}
    for start in range(0, max(1, len(chats)), 25):
        rows = [[("✅ Все группы" if not scoped else "Все группы", f"all:{uid}")],
                [("✅ Только выбранные" if scoped else "Только выбранные", f"selected:{uid}")]]
        for cid, title in chats[start:start + 25]:
            mark = "✅" if not scoped or cid in selected else "⬜"
            rows.append([(f"{mark} {title[:60]} ({cid})", f"toggle:{cid}:{uid}")])
        rows.append([("Назад", f"card:{uid}")])
        text = "Где модерировать этот ID?\n" + ("Режим: только выбранные группы." if scoped else "Режим: все группы, включая новые.")
        if not chats:
            text += "\nГрупп пока нет. Напишите сообщение в группе с ботом."
        elif not scoped:
            text += "\nНажмите группу, чтобы оставить только её."
        elif not selected:
            text += "\nНичего не выбрано — модерация этого ID выключена."
        show(OWNER_ID, text, buttons(rows))


def check_access():
    me = api("getMe")
    with db() as conn:
        chats = conn.execute("SELECT chat_id,title FROM chats ORDER BY title").fetchall()
    privacy = "выключен" if me.get("can_read_all_group_messages") else "включён"
    lines = [f"Бот: @{me.get('username', me['id'])}", f"Group Privacy: {privacy}"]
    for cid, title in chats:
        try:
            member = api("getChatMember", {"chat_id": cid, "user_id": me["id"]})
            status = member.get("status")
            can_delete = status == "creator" or (status == "administrator" and member.get("can_delete_messages"))
            lines.append(f"\n{title} ({cid})\n" + ("✅ Есть право удаления." if can_delete else
                         "❌ Нет права удаления. Назначьте бота администратором с правом «Удаление сообщений»."))
        except Exception as exc:
            lines.append(f"\n{title} ({cid})\nНе удалось проверить права: {exc}")
    if not chats:
        lines.append("\nГруппы ещё не обнаружены. Добавьте бота администратором и напишите в группе.")
    lines.append(f"\nУдалений после повторной попытки: {deletion_health['recovered_retries']}")
    failure = deletion_health["last_failure"]
    if failure:
        stamp = datetime.fromtimestamp(failure["at"], timezone(timedelta(hours=3)))
        lines.append(f"\nПоследняя ошибка удаления ({stamp:%d.%m %H:%M:%S} МСК):\n"
                     f"ID {failure['user_id']}, чат {failure['chat_id']}, сообщение {failure['message_id']}\n"
                     f"{failure['error']}")
    else:
        lines.append("Неустранённых ошибок удаления с запуска не было.")
    lines.append("Диагностика хранится только до перезапуска, без текста сообщений и записи на диск.")
    lines.append("\nДля модерации других ботов включите Bot-to-Bot Communication Mode в @BotFather. "
                 "Эта настройка не проверяется этой кнопкой. Для получения обычных сообщений других ботов "
                 "наш бот должен быть администратором или иметь выключенный Group Privacy.")
    show(OWNER_ID, "\n".join(lines), buttons([[("Главная", "home")]]))


def record_deletion(message, label):
    with db() as conn:
        conn.execute("""INSERT OR IGNORE INTO deletion_events(chat_id,message_id,user_id,label,deleted_at)
                        VALUES(?,?,?,?,?)""", (message["chat"]["id"], message["message_id"],
                                               message["from"]["id"], label, time.time()))


def statistics(uid=None, now=None):
    now = time.time() if now is None else now
    local_now = datetime.fromtimestamp(now, timezone(timedelta(hours=3)))
    today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = today.timestamp()
    week_start = (today - timedelta(days=6)).timestamp()
    query = """SELECT e.user_id,COALESCE(s.label,MAX(e.label)),
                      SUM(CASE WHEN e.deleted_at>=? THEN 1 ELSE 0 END),COUNT(*)
               FROM deletion_events e LEFT JOIN senders s ON s.user_id=e.user_id
               WHERE e.deleted_at>=? AND e.deleted_at<=?"""
    args = [today_start, week_start, now]
    if uid is not None:
        query += " AND e.user_id=?"
        args.append(uid)
    query += " GROUP BY e.user_id ORDER BY COUNT(*) DESC,e.user_id"
    with db() as conn:
        rows = conn.execute(query, args).fetchall()
    today_total = sum(row[2] for row in rows)
    week_total = sum(row[3] for row in rows)
    title = f"📊 Удаления · ID {uid}" if uid is not None else "📊 Удаления"
    header = (f"{title}\nСегодня: {today_total}\nЗа 7 дней, включая сегодня: {week_total}\n"
              "Дни по Москве (UTC+3).\nУчёт ведётся с установки статистики.")
    for start in range(0, max(1, len(rows)), 10):
        lines = [header]
        if uid is None:
            for user_id, label, daily, weekly in rows[start:start + 10]:
                lines.append(f"\n{label or 'Без подписи'} · {user_id}\nСегодня: {daily} · 7 дней: {weekly}")
        back = f"card:{uid}" if uid is not None else "home"
        refresh = f"stats:{uid}" if uid is not None else "stats"
        show(OWNER_ID, "\n".join(lines), buttons([[("Обновить", refresh), ("Назад", back)]]))


def callback(data):
    if data not in ("list", "home", "add", "chats", "check", "stats"):
        parts = data.split(":")
        actions = {"card", "confirm", "drop", "remove", "label", "keep", "delete",
                   "phrases", "groups", "all", "selected", "toggle", "help",
                   "modes", "allowmode", "blockmode", "offmode", "notify", "stats"}
        valid = len(parts) == (3 if parts[0] in ("remove", "toggle") else 2) and parts[0] in actions
        if valid:
            values = parts[1:]
            valid = all(v.removeprefix("-").isascii() and v.removeprefix("-").isdigit()
                        and 0 < abs(int(v)) < 2**52 for v in values)
            valid = valid and int(parts[-1]) > 0
            if parts[0] != "toggle":
                valid = valid and all(int(v) > 0 for v in values)
        if not valid:
            panel(OWNER_ID)
            return
    pending.clear()
    if data == "stats":
        statistics()
    elif data == "check":
        check_access()
    elif data == "chats":
        with db() as conn:
            chats = conn.execute("SELECT title,chat_id FROM chats ORDER BY title").fetchall()
        for start in range(0, max(1, len(chats)), 20):
            show(OWNER_ID, "\n".join(f"{title}: {cid}" for title, cid in chats[start:start + 20]) or "Чаты пока не обнаружены.", buttons([[("Главная", "home")]]))
    elif data == "list":
        with db() as conn:
            targets = conn.execute("SELECT user_id,label FROM senders ORDER BY user_id").fetchall()
        # Send in small pages to keep Telegram keyboards within limits.
        for start in range(0, max(1, len(targets)), 30):
            rows = [[(f"{uid} ({label or 'без подписи'})", f"card:{uid}")] for uid,label in targets[start:start+30]]
            rows += [[("Добавить ID", "add"), ("Главная", "home")]]
            show(OWNER_ID, "Отслеживаемые ID" if targets else "Список пуст", buttons(rows))
    elif data == "home":
        panel(OWNER_ID)
    elif data == "add":
        pending["step"] = ("id", None)
        show(OWNER_ID, "Введите числовой Telegram ID пользователя или бота.", buttons([[("Отмена", "home")]]))
    else:
        parts = data.split(":")
        action, uid = parts[0], int(parts[-1])
        with db() as conn:
            exists = conn.execute("SELECT 1 FROM senders WHERE user_id=?", (uid,)).fetchone()
        if not exists:
            callback("list")
            return
        if action == "stats":
            statistics(uid)
        elif action == "notify":
            with db() as conn:
                removed = conn.execute("DELETE FROM sender_notifications WHERE user_id=?", (uid,)).rowcount
                if not removed:
                    conn.execute("INSERT INTO sender_notifications VALUES(?)", (uid,))
            card(uid)
        elif action in ("modes", "allowmode", "blockmode", "offmode"):
            if action != "modes":
                mode = {"allowmode": "keep", "blockmode": "delete", "offmode": "off"}[action]
                with db() as conn:
                    conn.execute("INSERT INTO sender_modes VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode", (uid,mode))
                if mode != "off":
                    phrases(uid)
                else:
                    card(uid)
            else:
                modes(uid)
        elif action == "phrases":
            phrases(uid)
        elif action == "help":
            show(OWNER_ID, "Удалять всё, кроме фраз: остаются только сообщения, содержащие хотя бы одну фразу из списка. Остальные удаляются, в том числе медиа без подписи.\n\n"
                 "Удалять сообщения с фразами: удаляются только сообщения с совпадением.\n\n"
                 "Можно добавить слово, одну букву или фразу. Регистр не важен, совпадение ищется внутри текста и подписи.\n"
                 "Режимы не совмещаются. Если список выбранного режима пуст, удаление выключено.", buttons([[("К фразам", f"phrases:{uid}")]]))
        elif action in ("groups", "all", "selected", "toggle"):
            with db() as conn:
                if action == "all":
                    conn.execute("DELETE FROM sender_scope WHERE user_id=?", (uid,))
                elif action == "selected":
                    conn.execute("INSERT OR IGNORE INTO sender_scope VALUES(?)", (uid,))
                elif action == "toggle":
                    cid = int(parts[1])
                    if conn.execute("SELECT 1 FROM chats WHERE chat_id=?", (cid,)).fetchone():
                        scoped = conn.execute("SELECT 1 FROM sender_scope WHERE user_id=?", (uid,)).fetchone()
                        if not scoped:
                            conn.execute("INSERT INTO sender_scope VALUES(?)", (uid,))
                            conn.execute("DELETE FROM sender_chats WHERE user_id=?", (uid,))
                        removed = conn.execute("DELETE FROM sender_chats WHERE user_id=? AND chat_id=?", (uid,cid)).rowcount
                        if not removed:
                            conn.execute("INSERT INTO sender_chats VALUES(?,?)", (uid,cid))
            groups(uid)
        elif action == "card":
            card(uid)
        elif action == "confirm":
            show(OWNER_ID, f"Удалить {uid} и его фильтры?", buttons([[("Да, удалить", f"drop:{uid}"), ("Отмена", f"card:{uid}")]]))
        elif action == "drop":
            with db() as conn:
                conn.execute("DELETE FROM filters WHERE user_id=?", (uid,))
                conn.execute("DELETE FROM sender_notifications WHERE user_id=?", (uid,))
                conn.execute("DELETE FROM sender_modes WHERE user_id=?", (uid,))
                conn.execute("DELETE FROM sender_scope WHERE user_id=?", (uid,))
                conn.execute("DELETE FROM sender_chats WHERE user_id=?", (uid,))
                conn.execute("DELETE FROM senders WHERE user_id=?", (uid,))
            callback("list")
        elif action == "remove":
            with db() as conn:
                conn.execute("DELETE FROM filters WHERE id=? AND user_id=?", (int(parts[1]),uid))
            phrases(uid)
        elif action in ("label", "keep", "delete"):
            with db() as conn:
                mode = mode_for(conn, uid)
            if action != "label" and mode != action:
                modes(uid)
                return
            pending["step"] = (action, uid)
            show(OWNER_ID, "Введите подпись (до 80 символов)." if action == "label" else "Введите фразу (до 500 символов).", buttons([[("Отмена", f"card:{uid}")]]))


def owner_text(text):
    if text.split("@", 1)[0] in ("/start", "/panel", "/cancel") :
        panel(OWNER_ID)
        return
    step = pending.get("step")
    if not step:
        panel(OWNER_ID)
        return
    action, uid = step
    text = text.strip()
    if action == "id":
        if not text.isascii() or not text.isdigit() or not 0 < int(text) < 2**52:
            show(OWNER_ID, "Нужен положительный числовой Telegram ID.")
            return
        uid = int(text)
        with db() as conn:
            exists = conn.execute("SELECT 1 FROM senders WHERE user_id=?", (uid,)).fetchone()
        if exists:
            pending.clear()
            card(uid)
            return
        pending["step"] = ("newlabel", uid)
        show(OWNER_ID, "Введите подпись для этого ID (до 80 символов).", buttons([[("Без подписи", f"create:{uid}"), ("Отмена", "home")]]))
        return
    limit = 80 if action in ("label", "newlabel") else 500
    if not text or len(text) > limit:
        show(OWNER_ID, f"Введите от 1 до {limit} символов.")
        return
    with db() as conn:
        if action == "newlabel":
            conn.execute("INSERT OR IGNORE INTO senders(user_id,label) VALUES(?,?)", (uid,text))
        elif action == "label":
            conn.execute("UPDATE senders SET label=? WHERE user_id=?", (text,uid))
        elif mode_for(conn, uid) == action and conn.execute("SELECT 1 FROM senders WHERE user_id=?", (uid,)).fetchone():
            conn.execute("INSERT OR IGNORE INTO filters(user_id,kind,phrase) VALUES(?,?,?)", (uid,action,text.casefold()))
    pending.clear()
    if action in ("keep", "delete"):
        phrases(uid)
    else:
        card(uid)


def rich_text(value):
    """Extract displayed inline text, without URLs, IDs or callback data."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(rich_text(item) for item in value)
    if isinstance(value, dict):
        if value.get("type") == "button":
            return rich_text(value.get("button", {}).get("text", ""))
        return rich_text(value.get("text", value.get("alternative_text", value.get("expression", ""))))
    return ""


def rich_block_text(block):
    if not isinstance(block, dict):
        return ""
    pieces = [rich_text(block.get(key, "")) for key in ("text", "summary", "credit", "expression", "label")]
    caption = block.get("caption", "")
    pieces.append(rich_text(caption))
    if isinstance(caption, dict):
        pieces.append(rich_text(caption.get("credit", "")))
    for key in ("blocks", "items"):
        pieces.extend(rich_block_text(child) for child in block.get(key, []))
    for row in block.get("cells", []):
        pieces.append("\t".join(rich_text(cell.get("text", "")) for cell in row))
    pieces.extend(rich_text(button.get("text", "")) for button in block.get("buttons", []))
    return "\n".join(piece for piece in pieces if piece)


def message_text(message):
    pieces = [message.get("text", ""), message.get("caption", "")]
    pieces.extend(rich_block_text(block) for block in (message.get("rich_message") or {}).get("blocks", []))
    return "\n".join(p for p in pieces if p).casefold()


def notification_excerpt(text, limit):
    """Keep one notification within Telegram's UTF-16 text/caption limit."""
    encoded = text.encode("utf-16-le")
    if len(encoded) <= limit * 2:
        return text
    suffix = "\n… [текст сокращён]"
    budget = limit - len(suffix.encode("utf-16-le")) // 2
    return encoded[:budget * 2].decode("utf-16-le", errors="ignore") + suffix


def notify_before_delete(message, mode, label):
    chat = message["chat"]
    uid = message.get("from", {}).get("id")
    reason = "нет разрешённых фраз" if mode == "keep" else "найдена запрещённая фраза"
    header = (f"🧪 Собираюсь удалить сообщение\n"
              f"Отправитель: {label or uid} (ID: {uid})\n"
              f"Группа: {chat.get('title', chat['id'])} ({chat['id']})\n"
              f"Сообщение: {message['message_id']}\nПричина: {reason}")
    pieces = [message.get("text", ""), message.get("caption", "")]
    pieces.extend(rich_block_text(block) for block in (message.get("rich_message") or {}).get("blocks", []))
    preview = "\n".join(piece for piece in pieces if piece)
    try:
        if any(key in message for key in ("photo", "video", "animation", "audio", "document", "voice")):
            try:
                api("copyMessage", {"chat_id": OWNER_ID, "from_chat_id": chat["id"],
                                    "message_id": message["message_id"],
                                    "caption": notification_excerpt(header + ("\n\n" + preview if preview else ""), 1024)})
                return
            except Exception as exc:
                logging.warning("Could not copy message %s to owner: %s; sending text instead", message.get("message_id"), exc)
        if not preview:
            preview = "[Сообщение без текста; предпросмотр вложения недоступен.]"
        send(OWNER_ID, notification_excerpt(header + "\n\n" + preview, 3500))
    except Exception as exc:
        logging.warning("Could not notify owner before deleting message %s: %s", message.get("message_id"), exc)


def moderate(message):
    chat = message.get("chat", {})
    if chat.get("type") not in ("group", "supergroup"):
        return
    sender = message.get("from", {})
    user_id = sender.get("id")
    if sender.get("is_bot"):
        if DEBUG_MESSAGE_PAYLOAD:
            logging.info("BOT_MESSAGE_JSON %s", json.dumps(message, ensure_ascii=False, separators=(",", ":")))
            logging.info("BOT_MESSAGE_TEXT message %s: %r", message.get("message_id"), message_text(message))
        logging.info("Received bot message: sender ID %s, chat %s, message %s", user_id, chat.get("id"), message.get("message_id"))
    text = message_text(message)
    with db() as conn:
        conn.execute("INSERT INTO chats(chat_id,title,type) VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,type=excluded.type", (chat["id"], chat.get("title", str(chat["id"])), chat.get("type", "group")))
        # Discover the chat even when the sender is an anonymous administrator or channel.
        if message.get("sender_chat"):
            return
        watched = conn.execute("SELECT label FROM senders WHERE user_id=?", (user_id,)).fetchone()
        if not watched:
            return
        scoped = conn.execute("SELECT 1 FROM sender_scope WHERE user_id=?", (user_id,)).fetchone()
        if scoped and not conn.execute("SELECT 1 FROM sender_chats WHERE user_id=? AND chat_id=?", (user_id,chat["id"])).fetchone():
            return
        notify = bool(conn.execute("SELECT 1 FROM sender_notifications WHERE user_id=?", (user_id,)).fetchone())
        mode = mode_for(conn, user_id)
        rules = conn.execute("SELECT phrase FROM filters WHERE user_id=? AND kind=?", (user_id,mode)).fetchall()
    if mode == "off" or not rules:
        return
    matched = any(phrase in text for (phrase,) in rules)
    should_delete = not matched if mode == "keep" else matched
    logging.info("Moderation: sender ID %s, chat %s, mode %s, matched %s, action %s",
                 user_id, chat["id"], mode, matched, "delete" if should_delete else "keep")
    if should_delete:
        if notify:
            notify_before_delete(message, mode, watched[0])
        try:
            delete_message_with_retry(message)
        except Exception as exc:
            logging.warning("Could not delete message %s: %s", message.get("message_id"), exc)
        else:
            logging.info("Deleted message from ID %s in chat %s", user_id, chat["id"])
            try:
                record_deletion(message, watched[0])
            except Exception:
                logging.exception("Message %s deleted, but statistics could not be saved", message.get("message_id"))


def handle_callback(query):
    user_id = query.get("from", {}).get("id")
    chat_id = query.get("message", {}).get("chat", {}).get("id")
    if user_id == OWNER_ID and chat_id == OWNER_ID:
        try:
            api("answerCallbackQuery", {"callback_query_id": query["id"]})
        except Exception as exc:
            logging.warning("Could not acknowledge callback %s; processing action anyway: %s", query.get("id"), exc)
        data = query.get("data", "")
        if data.startswith("view:"):
            raw_page = data.removeprefix("view:")
            message_id = query.get("message", {}).get("message_id")
            pages = ui_pages.get((chat_id, message_id))
            if pages and raw_page.isascii() and raw_page.isdigit():
                render_ui(chat_id, message_id, pages, int(raw_page))
            else:
                panel(OWNER_ID)
        elif data.startswith("create:"):
            raw_id = data.removeprefix("create:")
            if not raw_id.isascii() or not raw_id.isdigit() or not 0 < int(raw_id) < 2**52:
                panel(OWNER_ID)
                return
            uid = int(raw_id)
            if pending.get("step") == ("newlabel", uid):
                with db() as conn:
                    conn.execute("INSERT OR IGNORE INTO senders(user_id,label) VALUES(?, '')", (uid,))
                pending.clear()
                card(uid)
        else:
            callback(data)


def handle_update(update):
    if "callback_query" in update:
        query = update["callback_query"]
        chat_id = query.get("message", {}).get("chat", {}).get("id")
        if query.get("from", {}).get("id") == OWNER_ID and chat_id == OWNER_ID:
            message_id = query.get("message", {}).get("message_id")
            with ui_render(chat_id, message_id):
                handle_callback(query)
        return
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    chat = message.get("chat", {})
    if chat.get("type") == "private":
        if chat.get("id") != OWNER_ID or message.get("from", {}).get("id") != OWNER_ID:
            return
        text = message.get("text", "")
        target = pending.get("_ui_message") if pending.get("step") else None
        with ui_render(chat["id"], target):
            owner_text(text)
        return
    moderate(message)


def configure_commands():
    """Publish the control menu only in the owner's private chat."""
    scopes = [{"type": kind} for kind in
              ("default", "all_private_chats", "all_group_chats", "all_chat_administrators")]
    with db() as conn:
        chats = conn.execute("SELECT chat_id FROM chats").fetchall()
    for (cid,) in chats:
        scopes.extend([{"type": "chat", "chat_id": cid},
                       {"type": "chat_administrators", "chat_id": cid},
                       {"type": "chat_member", "chat_id": cid, "user_id": OWNER_ID}])
    for scope in scopes:
        for language in ("", "ru", "en"):
            try:
                api("deleteMyCommands", {"scope": scope, "language_code": language})
            except Exception as exc:
                logging.warning("Could not clear command menu for %s (%s): %s", scope, language, exc)
    for language in ("", "ru", "en"):
        api("setMyCommands", {"scope": {"type": "chat", "chat_id": OWNER_ID},
                              "language_code": language,
                              "commands": [{"command": "start", "description": "Открыть панель"}]})
    api("setChatMenuButton", {"chat_id": OWNER_ID, "menu_button": {"type": "commands"}})
    logging.info("Command menu configured for owner private chat only")


def main():
    if not TOKEN:
        raise SystemExit("Задайте BOT_TOKEN в .env (см. README.md).")
    offset = None
    webhook_cleared = False
    commands_configured = False
    logging.info("Bot started; owner ID %s", OWNER_ID)
    if DEBUG_MESSAGE_PAYLOAD:
        logging.info("Message diagnostics enabled: full incoming bot messages will be logged")
    while True:
        try:
            if not webhook_cleared:
                api("deleteWebhook", {"drop_pending_updates": False})
                webhook_cleared = True
            if not commands_configured:
                configure_commands()
                commands_configured = True
            payload = {"timeout": 30, "allowed_updates": ["message", "edited_message", "callback_query"]}
            if offset is not None:
                payload["offset"] = offset
            for update in api("getUpdates", payload, timeout=40):
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception:
                    logging.exception("Failed to process update %s", update.get("update_id"))
        except Exception as exc:
            logging.warning("Polling error: %s; retry in 3 seconds", exc)
            time.sleep(3)


if __name__ == "__main__":
    main()
