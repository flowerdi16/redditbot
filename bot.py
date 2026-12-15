import asyncio
import json
import os
import sqlite3
import html
from collections import defaultdict
from contextlib import closing

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    MessageEntity, ReplyParameters, InputMediaPhoto, InputMediaVideo, InputMediaDocument
)
from dotenv import load_dotenv

# =========================================================
# CONFIG
# =========================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
ADMIN_CHAT_ID_1 = int(os.getenv("ADMIN_CHAT_ID_1", "0"))
ADMIN_CHAT_ID_2 = int(os.getenv("ADMIN_CHAT_ID_2", "0"))

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не найден в .env")
if not OWNER_ID:
    raise ValueError("OWNER_ID не найден в .env")
ADMIN_CHATS = list(dict.fromkeys(x for x in (ADMIN_CHAT_ID_1, ADMIN_CHAT_ID_2) if x))

if not ADMIN_CHATS:
    raise ValueError("Укажи ADMIN_CHAT_ID_1 и/или ADMIN_CHAT_ID_2 в .env")

DB_NAME = "bot.db"

# Если обычные символы должны автоматически становиться Premium Emoji,
# добавь сюда соответствия. Premium Emoji, отправленные админом в шаблоне,
# сохраняются из Telegram entities автоматически.
PREMIUM_EMOJI_IDS = {
    "🔮": "5316655898783937992",
    "🧹": "5316550294128062979",
    "⚔️": "5314749070743465097",
}

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Telegram sends each album item as a separate update. Collect them briefly
# before forwarding the complete media group.
album_buffer = defaultdict(list)
album_tasks = {}


# =========================================================
# FSM
# =========================================================

class UserState(StatesGroup):
    waiting_take = State()
    waiting_application = State()


class VidState(StatesGroup):
    waiting_category_name = State()
    waiting_template = State()


class AdminState(StatesGroup):
    waiting_admin_id = State()


# =========================================================
# DATABASE
# =========================================================

def db_connect():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn


def execute(sql, args=()):
    with closing(db_connect()) as conn:
        with conn:
            conn.execute(sql, args)


def rows(sql, args=()):
    with closing(db_connect()) as conn:
        return conn.execute(sql, args).fetchall()


def init_db():
    with closing(db_connect()) as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                name TEXT,
                first_seen TEXT DEFAULT CURRENT_TIMESTAMP,
                last_seen TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS templates (
                category_id INTEGER NOT NULL,
                anonymous INTEGER NOT NULL DEFAULT 1,
                template_text TEXT NOT NULL,
                template_entities TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(category_id, anonymous),
                FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                anonymous INTEGER NOT NULL DEFAULT 1,
                category_id INTEGER,
                category_name TEXT,
                text TEXT,
                media_type TEXT,
                file_id TEXT,
                submission_type TEXT NOT NULL DEFAULT 'take',
                status TEXT DEFAULT 'new',
                admin_message_id_1 INTEGER,
                admin_message_id_2 INTEGER,
                user_message_id INTEGER,
                user_entities TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS admin_message_map (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                submission_id INTEGER NOT NULL,
                PRIMARY KEY(chat_id, message_id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id INTEGER PRIMARY KEY,
                banned_by INTEGER,
                username TEXT,
                name TEXT,
                message_link TEXT,
                banned_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Совместимость с прежней базой, если её положат рядом с новым кодом.
        cur.execute("PRAGMA table_info(submissions)")
        existing = {r[1] for r in cur.fetchall()}
        additions = {
            "category_id": "INTEGER",
            "category_name": "TEXT",
            "admin_message_id_1": "INTEGER",
            "admin_message_id_2": "INTEGER",
            "user_message_id": "INTEGER",
            "user_entities": "TEXT",
            "created_at": "TEXT",
        }
        for col, typ in additions.items():
            if col not in existing:
                cur.execute(f"ALTER TABLE submissions ADD COLUMN {col} {typ}")
        cur.execute("PRAGMA table_info(users)")
        user_cols = {r[1] for r in cur.fetchall()}
        for col in ("username", "name", "first_seen", "last_seen"):
            if col not in user_cols:
                cur.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")

        # Миграция старых шаблонов: теперь у каждой рубрики два независимых
        # шаблона — для анонимных и неанонимных тейков.
        cur.execute("PRAGMA table_info(templates)")
        template_info = cur.fetchall()
        template_cols = {r[1] for r in template_info}
        pk_cols = [r[1] for r in sorted(template_info, key=lambda x: x[5]) if r[5]]
        if "anonymous" not in template_cols or pk_cols != ["category_id", "anonymous"]:
            cur.execute("ALTER TABLE templates RENAME TO templates_legacy")
            cur.execute("""
                CREATE TABLE templates (
                    category_id INTEGER NOT NULL,
                    anonymous INTEGER NOT NULL DEFAULT 1,
                    template_text TEXT NOT NULL,
                    template_entities TEXT,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(category_id, anonymous),
                    FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE CASCADE
                )
            """)
            legacy_cols = {r[1] for r in cur.execute("PRAGMA table_info(templates_legacy)").fetchall()}
            if {"category_id", "template_text"}.issubset(legacy_cols):
                entity_expr = "template_entities" if "template_entities" in legacy_cols else "NULL"
                updated_expr = "updated_at" if "updated_at" in legacy_cols else "CURRENT_TIMESTAMP"
                cur.execute(f"""
                    INSERT OR IGNORE INTO templates(category_id, anonymous, template_text, template_entities, updated_at)
                    SELECT category_id, 1, template_text, {entity_expr}, {updated_expr}
                    FROM templates_legacy WHERE category_id IS NOT NULL
                """)
                # Старый общий шаблон переносится и во второй режим, чтобы ничего не потерять.
                cur.execute(f"""
                    INSERT OR IGNORE INTO templates(category_id, anonymous, template_text, template_entities, updated_at)
                    SELECT category_id, 0, template_text, {entity_expr}, {updated_expr}
                    FROM templates_legacy WHERE category_id IS NOT NULL
                """)
            cur.execute("DROP TABLE templates_legacy")

        # Перенос пользователей и администраторов из прежней версии бота.
        legacy_tables = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        if "vmn_users" in legacy_tables:
            cur.execute("""
                INSERT OR IGNORE INTO users(user_id, username, name, first_seen, last_seen)
                SELECT user_id, username, name, first_seen, last_seen FROM vmn_users
            """)
        if "vmn_admins" in legacy_tables:
            cur.execute("INSERT OR IGNORE INTO admins(user_id) SELECT user_id FROM vmn_admins")
        conn.commit()


init_db()


# =========================================================
# COMMON HELPERS
# =========================================================

def is_privileged(user_id: int) -> bool:
    if user_id == OWNER_ID:
        return True
    return bool(rows("SELECT 1 FROM admins WHERE user_id=?", (user_id,)))


def is_banned(user_id: int) -> bool:
    return bool(rows("SELECT 1 FROM banned_users WHERE user_id=?", (user_id,)))


def remember_user(user):
    execute("""
        INSERT INTO users(user_id, username, name, first_seen, last_seen)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            name=excluded.name,
            last_seen=CURRENT_TIMESTAMP
    """, (user.id, user.username, user.full_name))


def user_label(user_id, username=None, name=None):
    return (f"@{username}" if username else (name or str(user_id)))[:45]


def kb(rows_data):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows_data
    ])


async def answer_callback(callback: CallbackQuery, text="", alert=False):
    try:
        await callback.answer(text, show_alert=alert)
    except TelegramBadRequest:
        pass


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def serialize_entities(entities):
    result = []
    for entity in entities or []:
        item = {
            "type": entity.type,
            "offset": entity.offset,
            "length": entity.length,
        }
        for key in ("url", "language", "custom_emoji_id"):
            value = getattr(entity, key, None)
            if value is not None:
                item[key] = value
        if getattr(entity, "user", None) is not None:
            try:
                item["user"] = entity.user.model_dump(mode="json", exclude_none=True)
            except Exception:
                pass
        result.append(item)
    return result


def deserialize_entities(data):
    if not data:
        return []
    try:
        raw = json.loads(data) if isinstance(data, str) else data
    except Exception:
        return []
    result = []
    for item in raw:
        try:
            result.append(MessageEntity(**item))
        except Exception:
            pass
    return result


def add_premium_emoji_entities(text, entities):
    result = list(entities or [])
    existing = {(e.offset, e.length) for e in result if e.type == "custom_emoji"}
    for emoji, custom_id in PREMIUM_EMOJI_IDS.items():
        start = 0
        while True:
            pos = text.find(emoji, start)
            if pos < 0:
                break
            key = (utf16_length(text[:pos]), utf16_length(emoji))
            if key not in existing:
                result.append(MessageEntity(
                    type="custom_emoji", offset=key[0], length=key[1],
                    custom_emoji_id=custom_id
                ))
                existing.add(key)
            start = pos + len(emoji)
    return sorted(result, key=lambda e: (e.offset, e.length))




def apply_template(
    template_text,
    template_entities,
    replacements,
    user_entities=None
):

    markers = [
        "{text}",
        "{username}",
        "{name}",
        "{id}"
    ]

    replacements_list = []

    for marker in markers:

        value = replacements.get(marker, marker)

        search_from = 0

        while True:

            position = template_text.find(marker, search_from)

            if position == -1:
                break

            start_u16 = utf16_length(template_text[:position])
            end_u16 = start_u16 + utf16_length(marker)

            replacements_list.append({
                "start_u16": start_u16,
                "end_u16": end_u16,
                "start_py": position,
                "end_py": position + len(marker),
                "value": value,
                "marker": marker
            })

            search_from = position + len(marker)

    if not replacements_list:
        return template_text, template_entities or []

    replacements_list.sort(key=lambda item: item["start_py"])

    # -----------------------------------------------------
    # Собираем итоговый текст.
    # -----------------------------------------------------

    parts = []
    last_position = 0

    for replacement in replacements_list:

        parts.append(
            template_text[
                last_position:replacement["start_py"]
            ]
        )
        parts.append(replacement["value"])
        last_position = replacement["end_py"]

    parts.append(template_text[last_position:])

    final_text = "".join(parts)

    # -----------------------------------------------------
    # Переносим только entities ШАБЛОНА.
    # Entities исходного пользовательского сообщения сюда
    # вообще не передаются, поэтому пользователь не может
    # изменить оформление публикации.
    # -----------------------------------------------------

    final_entities = []

    for entity in template_entities or []:

        original_start = entity.offset
        original_end = entity.offset + entity.length
        new_start = original_start
        new_end = original_end
        valid = True

        for replacement in replacements_list:

            marker_start = replacement["start_u16"]
            marker_end = replacement["end_u16"]
            marker_length = marker_end - marker_start
            replacement_length = utf16_length(replacement["value"])
            delta = replacement_length - marker_length

            # Entity полностью после переменной — сдвигаем.
            if original_start >= marker_end:
                new_start += delta
                new_end += delta
                continue

            # Entity полностью до переменной — ничего не делаем.
            if original_end <= marker_start:
                continue

            # Entity полностью содержит переменную.
            # Например: **{text}**.
            if original_start <= marker_start and original_end >= marker_end:
                new_end += delta
                continue

            # Entity ровно равна переменной.
            # Например: **{text}** с entity только на {text}.
            if original_start == marker_start and original_end == marker_end:
                new_end = new_start + replacement_length
                continue

            valid = False
            break

        if not valid:
            raise ValueError(
                "Одно из форматирований шаблона частично "
                "пересекает переменную. Форматируй переменную "
                "целиком или не затрагивай её."
            )

        entity_data = {
            "type": entity.type,
            "offset": new_start,
            "length": new_end - new_start
        }

        if entity.url is not None:
            entity_data["url"] = entity.url

        if entity.language is not None:
            entity_data["language"] = entity.language

        if entity.custom_emoji_id is not None:
            entity_data["custom_emoji_id"] = entity.custom_emoji_id

        if entity.user is not None:
            entity_data["user"] = entity.user

        final_entities.append(MessageEntity(**entity_data))

    # -----------------------------------------------------
    # Переносим форматирование исходного текста пользователя.
    # Оно относится именно к значению {text}.
    # Например, ссылка внутри слова пользователя сохраняется.
    # -----------------------------------------------------

    user_entities = user_entities or []

    for source_entity in user_entities:

        source_data = {
            "type": source_entity.type,
            "offset": source_entity.offset,
            "length": source_entity.length
        }

        if source_entity.url is not None:
            source_data["url"] = source_entity.url

        if source_entity.language is not None:
            source_data["language"] = source_entity.language

        if source_entity.custom_emoji_id is not None:
            source_data["custom_emoji_id"] = source_entity.custom_emoji_id

        if source_entity.user is not None:
            source_data["user"] = source_entity.user

        # Пользовательские entities находятся внутри исходного {text}.
        # Находим позицию этого маркера в итоговом тексте.
        text_replacement = next(
            (
                item
                for item in replacements_list
                if item["marker"] == "{text}"
            ),
            None
        )

        if text_replacement is None:
            continue

        entity_end = (
            source_entity.offset + source_entity.length
        )

        text_length = utf16_length(
            text_replacement["value"]
        )

        # Защита от повреждённых/устаревших entities.
        if source_entity.offset < 0 or entity_end > text_length:
            continue

        shift_before = sum(
            utf16_length(item["value"]) - (item["end_u16"] - item["start_u16"])
            for item in replacements_list
            if item["start_u16"] < text_replacement["start_u16"]
        )
        source_data["offset"] = (
            text_replacement["start_u16"] + shift_before + source_entity.offset
        )

        final_entities.append(
            MessageEntity(**source_data)
        )
    # Нормализуем MessageEntity перед отправкой в Telegram.
    # Telegram использует UTF-16 offsets.
    final_text_u16 = utf16_length(final_text)

    valid_entities = []

    for entity in final_entities:
        start = entity.offset
        end = entity.offset + entity.length

        # Entity должна полностью находиться внутри текста
        if start < 0 or entity.length < 0 or end > final_text_u16:
            continue

        # Начало и конец entity должны приходиться
        # на границы Unicode-символов, а не внутрь surrogate pair.
        try:
            prefix = final_text.encode("utf-16-le")[:start * 2]
            entity_text = final_text.encode("utf-16-le")[start * 2:end * 2]

            prefix.decode("utf-16-le")
            entity_text.decode("utf-16-le")
        except UnicodeDecodeError:
            continue

        valid_entities.append(entity)

    final_entities = valid_entities

    return final_text, final_entities

# =========================================================
# KEYBOARDS
# =========================================================

def main_menu():
    return kb([
        [("Написать тейк", "menu:take")],
        [("Податься в админы", "menu:application")],
    ])


def anonymity_menu():
    return kb([
        [("Анонимно", "anon:yes")],
        [("Неанонимно", "anon:no")],
        [("Назад", "menu:home")],
    ])


def categories_keyboard(prefix="category"):
    cats = rows("SELECT id, name FROM categories ORDER BY name COLLATE NOCASE")
    buttons = [[(r["name"][:50], f"{prefix}:{r['id']}")] for r in cats]
    buttons.append([("Назад", "menu:home")])
    return kb(buttons)


# =========================================================
# /VID — CATEGORY AND TEMPLATE MANAGEMENT
# =========================================================

def vid_home():
    cats = rows("SELECT id, name FROM categories ORDER BY name COLLATE NOCASE")
    buttons = [[(f"Шаблоны: {r['name']}"[:60], f"vid:template:{r['id']}")] for r in cats]
    buttons += [
        [("Добавить рубрику", "vid:add")],
        [("Удалить рубрику", "vid:delete_menu")],
    ]
    return kb(buttons)


async def show_vid(message: Message):
    if not is_privileged(message.from_user.id):
        return
    await message.answer(
        "Управление рубриками и шаблонами.\n\n"
        "Выбери рубрику, чтобы изменить её шаблон, или добавь новую.",
        reply_markup=vid_home()
    )


@dp.message(Command("vid"))
async def vid_command(message: Message, state: FSMContext):
    if message.chat.type == "private" or message.chat.id in ADMIN_CHATS:
        if not is_privileged(message.from_user.id):
            return await message.answer("Нет доступа.")
        await state.clear()
        await show_vid(message)


@dp.callback_query(F.data.startswith("vid:"))
async def vid_callback(callback: CallbackQuery, state: FSMContext):
    if not is_privileged(callback.from_user.id):
        return await answer_callback(callback, "Нет доступа.", True)
    await answer_callback(callback)
    parts = callback.data.split(":")
    action = parts[1]

    if action == "add":
        await state.clear()
        await state.set_state(VidState.waiting_category_name)
        await callback.message.answer("Отправь название новой рубрики.")
    elif action == "template":
        category_id = int(parts[2])
        cat = rows("SELECT name FROM categories WHERE id=?", (category_id,))
        if not cat:
            return await callback.message.answer("Рубрика не найдена.")
        await callback.message.answer(
            f"Рубрика: {cat[0]['name']}\nВыбери, для какого типа тейков настроить шаблон:",
            reply_markup=kb([
                [("Анонимные тейки", f"vid:edittemplate:{category_id}:1")],
                [("Неанонимные тейки", f"vid:edittemplate:{category_id}:0")],
                [("Назад", "vid:home")],
            ])
        )
    elif action == "edittemplate":
        category_id = int(parts[2])
        anonymous = int(parts[3])
        cat = rows("SELECT name FROM categories WHERE id=?", (category_id,))
        if not cat:
            return await callback.message.answer("Рубрика не найдена.")
        await state.clear()
        await state.set_state(VidState.waiting_template)
        await state.update_data(category_id=category_id, anonymous=anonymous)
        current = rows("SELECT template_text FROM templates WHERE category_id=? AND anonymous=?", (category_id, anonymous))
        status = "Текущий шаблон:\n\n" + current[0]["template_text"] if current else "Шаблон пока не задан."
        mode_name = "анонимных" if anonymous else "неанонимных"
        await callback.message.answer(
            f"Рубрика: {cat[0]['name']}\nТип: {mode_name} тейки\n\n{status}\n\n"
            "Отправь новый шаблон обычным текстовым сообщением.\n"
            "Обязательная переменная: {text}\n"
            "Дополнительные переменные: {name}, {id}, {username}.\n\n"
            "Форматирование и Premium Emoji сохраняются."
        )
    elif action == "delete_menu":
        cats = rows("SELECT id, name FROM categories ORDER BY name COLLATE NOCASE")
        if not cats:
            return await callback.message.answer("Рубрик пока нет.")
        await callback.message.answer(
            "Выбери рубрику для удаления:",
            reply_markup=kb(
                [[(f"Удалить: {r['name']}"[:55], f"vid:delete:{r['id']}")] for r in cats]
                + [[("Отмена", "vid:home")]]
            )
        )
    elif action == "delete":
        category_id = int(parts[2])
        cat = rows("SELECT name FROM categories WHERE id=?", (category_id,))
        if cat:
            execute("DELETE FROM templates WHERE category_id=?", (category_id,))
            execute("DELETE FROM categories WHERE id=?", (category_id,))
            await callback.message.answer(f"Рубрика «{cat[0]['name']}» удалена.")
        await callback.message.answer("Управление рубриками:", reply_markup=vid_home())
    elif action == "home":
        await callback.message.answer("Управление рубриками:", reply_markup=vid_home())


@dp.message(VidState.waiting_category_name, F.text)
async def receive_category_name(message: Message, state: FSMContext):
    if not is_privileged(message.from_user.id):
        await state.clear()
        return
    name = message.text.strip()
    if not name or len(name) > 50:
        return await message.answer("Название должно быть от 1 до 50 символов.")
    try:
        with closing(db_connect()) as conn:
            with conn:
                conn.execute("INSERT INTO categories(name) VALUES (?)", (name,))
    except sqlite3.IntegrityError:
        return await message.answer("Такая рубрика уже существует. Введи другое название.")
    await state.clear()
    await message.answer(f"Рубрика «{name}» добавлена.", reply_markup=vid_home())


@dp.message(VidState.waiting_template)
async def receive_template(message: Message, state: FSMContext):
    if not is_privileged(message.from_user.id):
        await state.clear()
        return
    if not message.text:
        return await message.answer("Шаблон нужно отправить текстовым сообщением.")
    template_text = message.text
    if "{text}" not in template_text:
        return await message.answer("В шаблоне обязательно должна быть переменная {text}.")
    entities = add_premium_emoji_entities(template_text, message.entities or [])
    data = await state.get_data()
    category_id = data.get("category_id")
    if not category_id or not rows("SELECT id FROM categories WHERE id=?", (category_id,)):
        await state.clear()
        return await message.answer("Рубрика не найдена. Начни заново через /vid.")
    try:
        anonymous = int(data.get("anonymous", 1))
        preview, preview_entities = apply_template(
            template_text, entities,
            {"{text}": "Пример тейка", "{name}": "Имя пользователя",
             "{id}": "123456789", "{username}": "@username"}
        )
        with closing(db_connect()) as conn:
            with conn:
                conn.execute("""
                    INSERT INTO templates(category_id, anonymous, template_text, template_entities, updated_at)
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(category_id, anonymous) DO UPDATE SET
                        template_text=excluded.template_text,
                        template_entities=excluded.template_entities,
                        updated_at=CURRENT_TIMESTAMP
                """, (category_id, anonymous, template_text, json.dumps(serialize_entities(entities), ensure_ascii=False)))
        await state.clear()
        await message.answer("Предпросмотр шаблона:")
        await send_formatted_text(message.chat.id, preview, preview_entities)
        mode_name = "анонимных" if anonymous else "неанонимных"
        await message.answer(f"Шаблон для {mode_name} тейков сохранён.", reply_markup=vid_home())
    except Exception as error:
        await message.answer(f"Не удалось сохранить шаблон: {error}")


# =========================================================
# FORMATTED MESSAGE SENDING
# =========================================================

async def send_formatted_text(chat_id, text, entities=None, reply_to_message_id=None):
    # Telegram message limit is 4096 UTF-16 units. Split only at character boundaries.
    if not text:
        text = " "
    chunks = []
    start = 0
    while start < len(text):
        end = start
        size = 0
        while end < len(text) and size + utf16_length(text[end]) <= 4096:
            size += utf16_length(text[end])
            end += 1
        if end == start:
            end += 1
        chunks.append((start, end))
        start = end

    sent = None
    for index, (a, b) in enumerate(chunks):
        start_u16 = utf16_length(text[:a])
        end_u16 = utf16_length(text[:b])
        chunk_entities = []
        for entity in entities or []:
            e_start = entity.offset
            e_end = entity.offset + entity.length
            left = max(e_start, start_u16)
            right = min(e_end, end_u16)
            if left < right:
                data = {"type": entity.type, "offset": left - start_u16, "length": right - left}
                for key in ("url", "language", "custom_emoji_id", "user"):
                    value = getattr(entity, key, None)
                    if value is not None:
                        data[key] = value
                try:
                    chunk_entities.append(MessageEntity(**data))
                except Exception:
                    pass
        sent = await bot.send_message(
            chat_id, text[a:b], entities=chunk_entities or None,
            reply_to_message_id=reply_to_message_id if index == 0 else (sent.message_id if sent else None)
        )
    return sent


def get_message_text(message: Message):
    return message.text or message.caption or ""


def get_message_entities(message: Message):
    return (message.entities if message.text is not None else message.caption_entities) or []


def media_info(message: Message):
    if message.photo:
        return "photo", message.photo[-1].file_id
    if message.video:
        return "video", message.video.file_id
    if message.document:
        return "document", message.document.file_id
    if message.animation:
        return "animation", message.animation.file_id
    if message.voice:
        return "voice", message.voice.file_id
    if message.audio:
        return "audio", message.audio.file_id
    return None, None


async def send_media_to_chat(chat_id, media_type, file_id, reply_to_message_id=None):
    kwargs = {"chat_id": chat_id, "reply_to_message_id": reply_to_message_id}
    if media_type == "photo":
        return await bot.send_photo(**kwargs, photo=file_id)
    if media_type == "video":
        return await bot.send_video(**kwargs, video=file_id)
    if media_type == "document":
        return await bot.send_document(**kwargs, document=file_id)
    if media_type == "animation":
        return await bot.send_animation(**kwargs, animation=file_id)
    if media_type == "voice":
        return await bot.send_voice(**kwargs, voice=file_id)
    if media_type == "audio":
        return await bot.send_audio(**kwargs, audio=file_id)
    raise ValueError("Неподдерживаемый тип вложения")


# =========================================================
# SUBMISSIONS AND TEMPLATE RENDERING
# =========================================================

def render_take(category_id, category_name, message, anonymous):
    template_row = rows(
        "SELECT template_text, template_entities FROM templates WHERE category_id=? AND anonymous=?",
        (category_id, int(anonymous))
    )
    body = get_message_text(message)
    user = message.from_user
    if template_row:
        template_text = template_row[0]["template_text"]
        template_entities = deserialize_entities(template_row[0]["template_entities"])
    else:
        if anonymous:
            template_text = (
                f"НОВЫЙ АНОНИМНЫЙ ТЕЙК — {category_name}\n\n"
                "{text}"
            )
        else:
            template_text = (
                f"НОВЫЙ ТЕЙК — {category_name}\n\n"
                "{text}"
            )
        template_entities = []

    rendered, entities = apply_template(
        template_text, template_entities,
        {
            "{text}": body,
            "{name}": user.full_name or "Без имени",
            "{id}": str(user.id),
            "{username}": f"@{user.username}" if user.username else "нет username",
        },
        user_entities=get_message_entities(message)
    )
    return rendered, entities


async def save_take(message: Message, anonymous: bool, category_id: int, category_name: str):
    body = get_message_text(message)
    media_type, file_id = media_info(message)
    user_entities_json = json.dumps(serialize_entities(get_message_entities(message)), ensure_ascii=False)
    with closing(db_connect()) as conn:
        with conn:
            cur = conn.execute("""
                INSERT INTO submissions(
                    user_id, anonymous, category_id, category_name, text,
                    media_type, file_id, submission_type, user_message_id, user_entities
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'take', ?, ?)
            """, (
                message.from_user.id, int(anonymous), category_id, category_name,
                body, media_type, file_id, message.message_id, user_entities_json
            ))
            return cur.lastrowid


async def send_take_to_admins(message: Message, submission_id: int, anonymous: bool,
                              category_id: int, category_name: str):
    rendered, entities = render_take(category_id, category_name, message, anonymous)
    media_type, file_id = media_info(message)

    for index, chat_id in enumerate(ADMIN_CHATS, start=1):
        sent = await send_formatted_text(chat_id, rendered, entities)
        if media_type and file_id:
            await send_media_to_chat(chat_id, media_type, file_id, sent.message_id)
        col = "admin_message_id_1" if index == 1 else "admin_message_id_2"
        execute(f"UPDATE submissions SET {col}=? WHERE id=?", (sent.message_id, submission_id))
        execute("INSERT OR REPLACE INTO admin_message_map(chat_id,message_id,submission_id) VALUES(?,?,?)",
                (chat_id, sent.message_id, submission_id))


def album_media_items(messages):
    items = []
    for msg in sorted(messages, key=lambda x: x.message_id):
        if msg.photo:
            items.append({"type": "photo", "file_id": msg.photo[-1].file_id})
        elif msg.video:
            items.append({"type": "video", "file_id": msg.video.file_id})
        elif msg.document:
            items.append({"type": "document", "file_id": msg.document.file_id})
    return items


async def send_album_payload_to_chat(chat_id, media_items, caption, entities=None):
    if not media_items:
        raise ValueError("В альбоме нет поддерживаемых вложений")
    photo_video = [x for x in media_items if x["type"] in ("photo", "video")]
    documents = [x for x in media_items if x["type"] == "document"]
    groups = [g for g in (photo_video, documents) if g]
    fits_caption = utf16_length(caption or "") <= 1024
    root_id = None
    sent_ids = []
    if not fits_caption:
        header = await send_formatted_text(chat_id, caption, entities)
        root_id = header.message_id

    for group in groups:
        for chunk_start in range(0, len(group), 10):
            chunk = group[chunk_start:chunk_start + 10]
            attach_caption = fits_caption and root_id is None
            if len(chunk) == 1:
                item = chunk[0]
                kwargs = {"chat_id": chat_id, "caption": caption if attach_caption else None,
                          "caption_entities": (entities or None) if attach_caption else None}
                if root_id is not None:
                    kwargs["reply_parameters"] = ReplyParameters(message_id=root_id)
                if item["type"] == "photo":
                    sent = await bot.send_photo(**kwargs, photo=item["file_id"])
                elif item["type"] == "video":
                    sent = await bot.send_video(**kwargs, video=item["file_id"])
                else:
                    sent = await bot.send_document(**kwargs, document=item["file_id"])
                sent_messages = [sent]
            else:
                media_group = []
                for pos, item in enumerate(chunk):
                    kwargs = {"media": item["file_id"]}
                    if pos == 0 and attach_caption:
                        kwargs["caption"] = caption
                        kwargs["caption_entities"] = entities or None
                    if item["type"] == "photo":
                        media_group.append(InputMediaPhoto(**kwargs))
                    elif item["type"] == "video":
                        media_group.append(InputMediaVideo(**kwargs))
                    else:
                        media_group.append(InputMediaDocument(**kwargs))
                send_kwargs = {"chat_id": chat_id, "media": media_group}
                if root_id is not None:
                    send_kwargs["reply_parameters"] = ReplyParameters(message_id=root_id)
                sent_messages = await bot.send_media_group(**send_kwargs)
            if root_id is None:
                root_id = sent_messages[0].message_id
            sent_ids.extend(x.message_id for x in sent_messages)
    return root_id, sent_ids


async def send_album_to_admins(messages, submission_id, anonymous, category_id, category_name):
    messages = sorted(messages, key=lambda x: x.message_id)
    caption_source = next((m for m in messages if m.caption), messages[0])
    rendered, entities = render_take(category_id, category_name, caption_source, anonymous)
    media_items = album_media_items(messages)
    for index, chat_id in enumerate(ADMIN_CHATS, start=1):
        root_id, sent_ids = await send_album_payload_to_chat(chat_id, media_items, rendered, entities)
        col = "admin_message_id_1" if index == 1 else "admin_message_id_2"
        execute(f"UPDATE submissions SET {col}=? WHERE id=?", (root_id, submission_id))
        for mid in set(sent_ids + [root_id]):
            execute("INSERT OR REPLACE INTO admin_message_map(chat_id,message_id,submission_id) VALUES(?,?,?)",
                    (chat_id, mid, submission_id))


async def finish_take_album(group_key, state):
    try:
        await asyncio.sleep(1.0)
    except asyncio.CancelledError:
        return
    messages = album_buffer.pop(group_key, [])
    album_tasks.pop(group_key, None)
    if not messages:
        return
    messages.sort(key=lambda x: x.message_id)
    first = messages[0]
    try:
        if is_banned(first.from_user.id):
            await state.clear()
            return await first.answer("Вы не можете отправлять сообщения этому боту.")
        data = await state.get_data()
        category_id = data.get("category_id")
        anonymous = bool(data.get("anonymous", True))
        category = rows("SELECT name FROM categories WHERE id=?", (category_id,))
        if not category:
            await state.clear()
            return await first.answer("Эта рубрика больше не существует. Начни заново: /start")
        category_name = category[0]["name"]
        album_data = album_media_items(messages)
        caption_source = next((m for m in messages if m.caption), first)
        body = get_message_text(caption_source)
        entity_json = json.dumps(serialize_entities(get_message_entities(caption_source)), ensure_ascii=False)
        with closing(db_connect()) as conn:
            with conn:
                cur = conn.execute("""
                    INSERT INTO submissions(user_id, anonymous, category_id, category_name, text,
                        media_type, file_id, submission_type, user_message_id, user_entities)
                    VALUES(?,?,?,?,?,'album',?,'take',?,?)
                """, (first.from_user.id, int(anonymous), category_id, category_name, body,
                      json.dumps(album_data, ensure_ascii=False), first.message_id, entity_json))
                submission_id = cur.lastrowid
        await send_album_to_admins(messages, submission_id, anonymous, category_id, category_name)
        await state.clear()
        await first.answer("Тейк отправлен администрации на рассмотрение.")
        await first.answer("Выберите раздел:", reply_markup=main_menu())
    except Exception as error:
        print("Ошибка обработки альбома:", repr(error))
        await first.answer("Не удалось передать альбом администрации. Попробуй ещё раз позже.")


async def submit_take(message: Message, state: FSMContext):
    if is_banned(message.from_user.id):
        await state.clear()
        return await message.answer("Вы не можете отправлять сообщения этому боту.")
    data = await state.get_data()
    category_id = data.get("category_id")
    anonymous = bool(data.get("anonymous", True))
    category = rows("SELECT name FROM categories WHERE id=?", (category_id,))
    if not category:
        await state.clear()
        return await message.answer("Эта рубрика больше не существует. Начни заново: /start")
    if not get_message_text(message) and not media_info(message)[0]:
        return await message.answer("Отправь текст или поддерживаемое вложение.")
    category_name = category[0]["name"]
    submission_id = await save_take(message, anonymous, category_id, category_name)
    try:
        await send_take_to_admins(message, submission_id, anonymous, category_id, category_name)
        await message.answer("Тейк отправлен администрации на рассмотрение.")
        await message.answer("Выберите раздел:", reply_markup=main_menu())
    except Exception as error:
        print("Ошибка отправки тейка:", repr(error))
        await message.answer("Не удалось передать тейк администрации. Попробуй ещё раз позже.")
    await state.clear()


# =========================================================
# USER MENU
# =========================================================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    remember_user(message.from_user)
    if is_banned(message.from_user.id):
        return await message.answer("Вы не можете пользоваться этим ботом.")
    await message.answer("Выберите раздел:", reply_markup=main_menu())


@dp.callback_query(F.data.startswith("menu:"))
async def menu_callback(callback: CallbackQuery, state: FSMContext):
    await answer_callback(callback)
    if is_banned(callback.from_user.id):
        return await answer_callback(callback, "Вы не можете пользоваться ботом.", True)
    action = callback.data.split(":")[1]
    await state.clear()
    if action == "home":
        return await callback.message.edit_text("Выберите раздел:", reply_markup=main_menu())
    if action == "take":
        return await callback.message.edit_text(
            "Как отправить тейк?", reply_markup=anonymity_menu()
        )
    if action == "application":
        await state.set_state(UserState.waiting_application)
        return await callback.message.edit_text(
            "Отправь одним сообщением заявку в администраторы.\n\n"
            "1. Ваш псевдоним, возраст, юз\n"
            "2. Желаемая должность\n"
            "3. Ваш часовой пояс и занятость\n"
            "4. Ваш опыт работы в проектах\n"
            "4. Ваш опыт работы в проектах\n"
            "6. Почему Вы решили подать заявку в наш проект?",
            reply_markup=kb([
                [("Назад в меню", "menu:home")]
            ])
        )


@dp.callback_query(F.data.startswith("anon:"))
async def anonymity_callback(callback: CallbackQuery, state: FSMContext):
    await answer_callback(callback)
    if is_banned(callback.from_user.id):
        return await answer_callback(callback, "Вы не можете пользоваться ботом.", True)
    anonymous = callback.data.endswith(":yes")
    await state.clear()
    await state.update_data(anonymous=anonymous)
    cats = rows("SELECT id, name FROM categories ORDER BY name COLLATE NOCASE")
    if not cats:
        return await callback.message.edit_text(
            "Пока нет доступных рубрик. Попробуй позже.",
            reply_markup=kb([[("Назад", "menu:home")]])
        )
    await callback.message.edit_text(
        "Выбери рубрику:",
        reply_markup=categories_keyboard("takecat")
    )


@dp.callback_query(F.data.startswith("takecat:"))
async def choose_category(callback: CallbackQuery, state: FSMContext):
    await answer_callback(callback)
    category_id = int(callback.data.split(":")[1])
    category = rows("SELECT name FROM categories WHERE id=?", (category_id,))
    if not category:
        return await answer_callback(callback, "Рубрика не найдена.", True)
    data = await state.get_data()
    anonymous = data.get("anonymous", True)
    await state.update_data(category_id=category_id, anonymous=anonymous)
    await state.set_state(UserState.waiting_take)
    await callback.message.edit_text(
        f"Рубрика: {category[0]['name']}\n\n"
        "Теперь отправь тейк одним сообщением. Можно отправить текст, фото, видео или документ."
    )


@dp.message(UserState.waiting_take)
async def take_received(message: Message, state: FSMContext):
    remember_user(message.from_user)
    if message.media_group_id:
        key = (message.chat.id, message.media_group_id)
        album_buffer[key].append(message)
        task = album_tasks.get(key)
        if task and not task.done():
            task.cancel()
        album_tasks[key] = asyncio.create_task(finish_take_album(key, state))
        return
    await submit_take(message, state)


@dp.message(UserState.waiting_application)
async def application_received(message: Message, state: FSMContext):
    remember_user(message.from_user)
    if message.media_group_id:
        key = (message.chat.id, message.media_group_id)
        album_buffer[key].append(message)
        task = album_tasks.get(key)
        if task and not task.done():
            task.cancel()
        album_tasks[key] = asyncio.create_task(finish_application_album(key, state))
        return
    if is_banned(message.from_user.id):
        await state.clear()
        return await message.answer("Вы не можете пользоваться этим ботом.")
    body = get_message_text(message)
    if not body and not media_info(message)[0]:
        return await message.answer("Отправь текст заявки или вложение.")
    with closing(db_connect()) as conn:
        with conn:
            cur = conn.execute("""
                INSERT INTO submissions(user_id, anonymous, text, media_type, file_id,
                                         submission_type, user_message_id, user_entities)
                VALUES (?, 0, ?, ?, ?, 'application', ?, ?)
            """, (
                message.from_user.id, body, media_info(message)[0], media_info(message)[1],
                message.message_id, json.dumps(serialize_entities(get_message_entities(message)), ensure_ascii=False)
            ))
            submission_id = cur.lastrowid
    header = f"НОВАЯ ЗАЯВКА В АДМИНЫ\n\n{body}"
    for index, chat_id in enumerate(ADMIN_CHATS, start=1):
        sent = await send_formatted_text(chat_id, header)
        media_type, file_id = media_info(message)
        if media_type:
            await send_media_to_chat(chat_id, media_type, file_id, sent.message_id)
        col = "admin_message_id_1" if index == 1 else "admin_message_id_2"
        execute(f"UPDATE submissions SET {col}=? WHERE id=?", (sent.message_id, submission_id))
    await state.clear()
    await message.answer("Заявка отправлена администрации.")
    await message.answer("Выберите раздел:", reply_markup=main_menu())


async def finish_application_album(group_key, state):
    try:
        await asyncio.sleep(1.0)
    except asyncio.CancelledError:
        return
    messages = sorted(album_buffer.pop(group_key, []), key=lambda x: x.message_id)
    album_tasks.pop(group_key, None)
    if not messages:
        return
    first = messages[0]
    if is_banned(first.from_user.id):
        await state.clear()
        return await first.answer("Вы не можете пользоваться этим ботом.")
    caption_source = next((m for m in messages if m.caption), first)
    body = get_message_text(caption_source)
    media_items = album_media_items(messages)
    with closing(db_connect()) as conn:
        with conn:
            cur = conn.execute("""
                INSERT INTO submissions(user_id, anonymous, text, media_type, file_id,
                    submission_type, user_message_id, user_entities)
                VALUES(?,0,?,'album',?,'application',?,?)
            """, (first.from_user.id, body, json.dumps(media_items, ensure_ascii=False),
                  first.message_id, json.dumps(serialize_entities(get_message_entities(caption_source)), ensure_ascii=False)))
            submission_id = cur.lastrowid
    prefix = "НОВАЯ ЗАЯВКА В АДМИНЫ\n\n"
    header = prefix + body
    shifted_entities = []
    for entity in get_message_entities(caption_source):
        data = entity.model_dump(exclude_none=True)
        data["offset"] = data.get("offset", 0) + utf16_length(prefix)
        shifted_entities.append(MessageEntity(**data))
    try:
        for index, chat_id in enumerate(ADMIN_CHATS, start=1):
            root_id, sent_ids = await send_album_payload_to_chat(
                chat_id, media_items, header, shifted_entities
            )
            col = "admin_message_id_1" if index == 1 else "admin_message_id_2"
            execute(f"UPDATE submissions SET {col}=? WHERE id=?", (root_id, submission_id))
            for mid in set(sent_ids + [root_id]):
                execute("INSERT OR REPLACE INTO admin_message_map(chat_id,message_id,submission_id) VALUES(?,?,?)",
                        (chat_id, mid, submission_id))
        await state.clear()
        await first.answer("Заявка отправлена администрации.")
        await first.answer("Выберите раздел:", reply_markup=main_menu())
    except Exception as error:
        print("Ошибка отправки альбома-заявки:", repr(error))
        await first.answer("Не удалось отправить заявку. Попробуй ещё раз позже.")


# =========================================================
# ADMIN REPLIES, /LINK, BAN
# =========================================================

def find_submission_by_admin_message(message_id, chat_id=None):
    # First use the chat-specific mapping, so identical Telegram message IDs
    # in two different admin groups cannot point to the wrong author.
    if chat_id is not None:
        mapped = rows("SELECT submission_id FROM admin_message_map WHERE chat_id=? AND message_id=?",
                      (chat_id, message_id))
        if mapped:
            return rows("SELECT id,user_id,submission_type,user_message_id FROM submissions WHERE id=?",
                        (mapped[0]["submission_id"],))
        if chat_id in ADMIN_CHATS:
            column = "admin_message_id_1" if ADMIN_CHATS.index(chat_id) == 0 else "admin_message_id_2"
            return rows(f"""
                SELECT id,user_id,submission_type,user_message_id FROM submissions
                WHERE {column}=? LIMIT 1
            """, (message_id,))
    return rows("""
        SELECT id, user_id, submission_type, user_message_id
        FROM submissions
        WHERE admin_message_id_1=? OR admin_message_id_2=?
        LIMIT 1
    """, (message_id, message_id))


def message_link(message):
    chat = message.chat
    if getattr(chat, "username", None):
        return f"https://t.me/{chat.username}/{message.message_id}"
    if chat.id < 0:
        cid = str(abs(chat.id))
        if cid.startswith("100"):
            cid = cid[3:]
        return f"https://t.me/c/{cid}/{message.message_id}"
    return None


@dp.message(Command("link"))
async def link_command(message: Message):
    if message.chat.id not in ADMIN_CHATS or not is_privileged(message.from_user.id):
        return
    if not message.reply_to_message:
        return await message.answer("Используй /link ответом на тейк или заявку.")
    found = find_submission_by_admin_message(message.reply_to_message.message_id, message.chat.id)
    if not found:
        return await message.answer("Не удалось найти автора этого сообщения.")
    uid = found[0]["user_id"]
    user = rows("SELECT username, name FROM users WHERE user_id=?", (uid,))
    username = user[0]["username"] if user else None
    name = user[0]["name"] if user else "Неизвестно"
    username_text = f"@{username}" if username else "нет username"
    await message.answer(
        f"Автор сообщения:\n\nИмя: {name}\nUsername: {username_text}\n"
        f"ID: {uid}\nПрофиль: tg://user?id={uid}"
    )


@dp.message(Command("ban"))
async def ban_command(message: Message):
    if message.chat.id not in ADMIN_CHATS:
        return
    if not message.reply_to_message:
        return await message.answer("Используй /ban ответом на тейк или заявку.")
    found = find_submission_by_admin_message(message.reply_to_message.message_id, message.chat.id)
    if not found:
        return await message.answer("Не удалось определить автора.")
    uid = found[0]["user_id"]
    user = rows("SELECT username, name FROM users WHERE user_id=?", (uid,))
    username = user[0]["username"] if user else None
    name = user[0]["name"] if user else None
    execute("""
        INSERT OR REPLACE INTO banned_users(user_id, banned_by, username, name, message_link)
        VALUES (?, ?, ?, ?, ?)
    """, (uid, message.from_user.id, username, name, message_link(message.reply_to_message)))
    await message.answer("Сделано, мой господин.")


@dp.message(Command("unban"))
async def unban_command(message: Message):
    if message.chat.id not in ADMIN_CHATS:
        return
    if not message.reply_to_message:
        return await message.answer("Используй /unban ответом на тейк или заявку.")
    found = find_submission_by_admin_message(message.reply_to_message.message_id, message.chat.id)
    if not found:
        return await message.answer("Не удалось определить автора.")
    uid = found[0]["user_id"]
    with closing(db_connect()) as conn:
        with conn:
            cur = conn.execute("DELETE FROM banned_users WHERE user_id=?", (uid,))
    await message.answer("Сделано, мой господин.")


@dp.message(Command("banlist"))
async def banlist_command(message: Message):
    if message.chat.id not in ADMIN_CHATS or not is_privileged(message.from_user.id):
        return
    count = rows("SELECT COUNT(*) AS n FROM banned_users")[0]["n"]
    await message.answer(f"Количество заблокированных пользователей: {count}")


@dp.message(F.reply_to_message)
async def admin_reply_handler(message: Message):
    if message.chat.id not in ADMIN_CHATS or not is_privileged(message.from_user.id):
        return
    if message.text and message.text.startswith("/"):
        return
    found = find_submission_by_admin_message(message.reply_to_message.message_id, message.chat.id)
    if not found:
        return
    item = found[0]
    try:
        reply_params = ReplyParameters(message_id=item["user_message_id"]) if item["user_message_id"] else None
        await bot.copy_message(
            chat_id=item["user_id"],
            from_chat_id=message.chat.id,
            message_id=message.message_id,
            reply_parameters=reply_params
        )
        await message.answer("Ответ отправлен пользователю.")
    except Exception as error:
        print("Ошибка отправки ответа:", repr(error))
        await message.answer("Не удалось отправить ответ. Возможно, пользователь заблокировал бота.")


# =========================================================
# STATISTICS — /static
# =========================================================

def stats_home_text():
    data = rows("""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN last_seen >= datetime('now','-1 day') THEN 1 ELSE 0 END) AS active
        FROM users
    """)[0]
    takes = rows("SELECT COUNT(*) AS n FROM submissions WHERE submission_type='take'")[0]["n"]
    apps = rows("SELECT COUNT(*) AS n FROM submissions WHERE submission_type='application'")[0]["n"]
    return (
        "Статистика бота\n\n"
        f"Всего пользователей: {data['total'] or 0}\n"
        f"Активны за сутки: {data['active'] or 0}\n"
        f"Всего тейков: {takes}\n"
        f"Заявок в админы: {apps}"
    ), kb([
        [("Все пользователи", "stat:list:0:count")],
        [("Поиск пользователя", "stat:search")],
        [("Обновить", "stat:home")],
    ])


@dp.message(Command("static"))
async def static_command(message: Message, state: FSMContext):
    if not is_privileged(message.from_user.id):
        return await message.answer("Нет доступа.")
    if message.chat.type != "private":
        return await message.answer("Открой личный диалог с ботом и введи /static.")
    await state.clear()
    text, markup = stats_home_text()
    await message.answer(text, reply_markup=markup)


class StatsState(StatesGroup):
    search = State()


@dp.callback_query(F.data.startswith("stat:"))
async def stats_callback(callback: CallbackQuery, state: FSMContext):
    if not is_privileged(callback.from_user.id) or callback.message.chat.type != "private":
        return await answer_callback(callback, "Нет доступа.", True)
    await answer_callback(callback)
    parts = callback.data.split(":")
    action = parts[1]
    await state.clear()

    if action == "home":
        text, markup = stats_home_text()
    elif action == "search":
        await state.set_state(StatsState.search)
        text, markup = "Введи Telegram ID или username:", kb([[("Назад", "stat:home")]])
    elif action == "list":
        page = max(0, int(parts[2]))
        sort = parts[3] if len(parts) > 3 else "count"
        order = {
            "count": "n DESC, u.user_id",
            "active": "u.last_seen DESC",
            "first": "u.first_seen DESC",
        }.get(sort, "n DESC, u.user_id")
        users = rows(f"""
            SELECT u.user_id, u.username, u.name, COUNT(s.id) AS n
            FROM users u LEFT JOIN submissions s
            ON s.user_id=u.user_id AND s.submission_type='take'
            GROUP BY u.user_id ORDER BY {order} LIMIT 11 OFFSET ?
        """, (page * 10,))
        buttons = [[(
            f"{user_label(r['user_id'], r['username'], r['name'])} — {r['n']} тейков",
            f"stat:user:{r['user_id']}"
        )] for r in users[:10]]
        nav = []
        if page:
            nav.append(("Назад", f"stat:list:{page-1}:{sort}"))
        if len(users) > 10:
            nav.append(("Далее", f"stat:list:{page+1}:{sort}"))
        if nav:
            buttons.append(nav)
        buttons += [
            [("По тейкам", "stat:list:0:count"), ("По активности", "stat:list:0:active")],
            [("По первому входу", "stat:list:0:first")],
            [("Главное меню", "stat:home")],
        ]
        text, markup = f"Все пользователи — страница {page+1}", kb(buttons)
    elif action == "user":
        uid = int(parts[2])
        found = rows("SELECT username,name,first_seen,last_seen FROM users WHERE user_id=?", (uid,))
        if not found:
            return await callback.message.edit_text("Пользователь не найден.", reply_markup=kb([[("Назад", "stat:list:0:count")]]))
        u = found[0]
        stats = rows("""
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN anonymous=1 THEN 1 ELSE 0 END) AS a
            FROM submissions WHERE user_id=? AND submission_type='take'
        """, (uid,))[0]
        apps = rows("SELECT COUNT(*) AS n FROM submissions WHERE user_id=? AND submission_type='application'", (uid,))[0]["n"]
        text = (
            f"Имя: {u['name'] or 'Неизвестно'}\n"
            f"Username: @{u['username']}" if u["username"] else f"Имя: {u['name'] or 'Неизвестно'}\nUsername: нет"
        )
        text += (
            f"\nID: {uid}\nПервое взаимодействие: {u['first_seen'] or 'Неизвестно'}"
            f"\nПоследняя активность: {u['last_seen'] or 'Неизвестно'}"
            f"\nВремя в базе: UTC\nСтатус: {'Заблокирован' if is_banned(uid) else 'Не заблокирован'}"
            f"\n\nВсего тейков: {stats['n'] or 0}\n"
            f"Анонимных: {stats['a'] or 0}\n"
            f"Неанонимных: {(stats['n'] or 0) - (stats['a'] or 0)}\n"
            f"Заявок в админы: {apps}"
        )
        markup = kb([
            [("История тейков", f"stat:history:{uid}:0")],
            [("К списку", "stat:list:0:count")],
            [("Назад", "stat:home")],
        ])
    elif action == "history":
        uid, page = int(parts[2]), max(0, int(parts[3]))
        history = rows("""
            SELECT id, category_name, text, anonymous, created_at
            FROM submissions WHERE user_id=? AND submission_type='take'
            ORDER BY id DESC LIMIT 6 OFFSET ?
        """, (uid, page * 5))
        lines = [f"История тейков — страница {page+1}"]
        for r in history[:5]:
            body = (r["text"] or "Медиа").replace("\n", " ")
            lines.append(
                f"\n№{r['id']} · {r['category_name'] or 'Без рубрики'} · "
                f"{'анон' if r['anonymous'] else 'неанон'}\n{body[:180]}"
            )
        nav = []
        if page:
            nav.append(("Назад", f"stat:history:{uid}:{page-1}"))
        if len(history) > 5:
            nav.append(("Далее", f"stat:history:{uid}:{page+1}"))
        buttons = [nav] if nav else []
        buttons.append([("К пользователю", f"stat:user:{uid}")])
        text, markup = "\n".join(lines), kb(buttons)
    else:
        return

    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


@dp.message(StatsState.search, F.text)
async def stats_search(message: Message, state: FSMContext):
    if not is_privileged(message.from_user.id) or message.chat.type != "private":
        await state.clear()
        return
    value = message.text.strip().lstrip("@")
    if value.isdecimal():
        found = rows("SELECT user_id,username,name FROM users WHERE user_id=?", (int(value),))
    else:
        found = rows("SELECT user_id,username,name FROM users WHERE username=? COLLATE NOCASE LIMIT 20", (value,))
    await state.clear()
    if not found:
        return await message.answer("Пользователь не найден.", reply_markup=kb([[("Назад", "stat:home")]]))
    await message.answer(
        "Результаты поиска:",
        reply_markup=kb([
            [(user_label(r["user_id"], r["username"], r["name"]), f"stat:user:{r['user_id']}")]
            for r in found
        ] + [[("Назад", "stat:home")]])
    )


# =========================================================
# ADMIN MANAGEMENT — OWNER ONLY
# =========================================================

@dp.message(Command("admin"))
async def admin_manage_command(message: Message):
    if message.from_user.id != OWNER_ID:
        return await message.answer("Нет доступа.")
    if message.chat.type != "private":
        return await message.answer("Открой личный диалог с ботом и введи /admin.")
    await message.answer("Управление администраторами:", reply_markup=kb([
        [("Добавить администратора", "adm:add")],
        [("Удалить администратора", "adm:remove")],
        [("Список администраторов", "adm:list")],
    ]))


@dp.callback_query(F.data.startswith("adm:"))
async def admin_manage_callback(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != OWNER_ID or callback.message.chat.type != "private":
        return await answer_callback(callback, "Нет доступа.", True)
    await answer_callback(callback)
    action = callback.data.split(":")[1]
    if action in ("add", "remove"):
        await state.clear()
        await state.set_state(AdminState.waiting_admin_id)
        await state.update_data(admin_action=action)
        return await callback.message.answer("Отправь Telegram ID пользователя.")
    if action == "list":
        admins = rows("SELECT a.user_id,u.username,u.name FROM admins a LEFT JOIN users u USING(user_id)")
        text = "Администраторы:\n\n" + ("\n".join(
            f"{r['name'] or 'Без имени'} — @{r['username'] or 'нет'} — {r['user_id']}"
            for r in admins
        ) if admins else "Дополнительных администраторов нет.")
        return await callback.message.answer(text)


@dp.message(AdminState.waiting_admin_id, F.text)
async def admin_manage_input(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        await state.clear()
        return
    value = message.text.strip()
    if not value.isdecimal():
        return await message.answer("Нужен числовой Telegram ID.")
    uid = int(value)
    if uid == OWNER_ID:
        return await message.answer("Владелец уже имеет права.")
    data = await state.get_data()
    if data.get("admin_action") == "add":
        execute("INSERT OR IGNORE INTO admins(user_id) VALUES (?)", (uid,))
        result = "Администратор добавлен."
    else:
        execute("DELETE FROM admins WHERE user_id=?", (uid,))
        result = "Права администратора сняты."
    await state.clear()
    await message.answer(result)


# =========================================================
# TRACK USERS IN PRIVATE CHATS
# =========================================================

class UserTrackingMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and not user.is_bot:
            msg = event if isinstance(event, Message) else getattr(event, "message", None)
            if msg and msg.chat.type == "private":
                remember_user(user)
        return await handler(event, data)


dp.message.outer_middleware(UserTrackingMiddleware())
dp.callback_query.outer_middleware(UserTrackingMiddleware())


# =========================================================
# START POLLING
# =========================================================

async def main():
    print("Бот запущен.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
