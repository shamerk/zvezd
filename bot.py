import asyncio
import html
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime
from urllib.parse import quote, urlencode

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder


def _load_config():
    """Читает config.env рядом с bot.py (BOT_TOKEN, BOT_USERNAME, ADMIN_ID)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_config()

# ============== НАСТРОЙКИ ==============
BOT_TOKEN = os.getenv("BOT_TOKEN") or ""
ADMIN_ID = int(os.getenv("ADMIN_ID") or 0)  # твой Telegram ID, сюда приходят заявки на вывод
BOT_USERNAME = (os.getenv("BOT_USERNAME") or "StarMine_bot").lstrip("@")

BASE_SPEED = 2.0          # ⭐ в час
REF_BONUS = 0.05          # ⭐/час за активного реферала
REF_MIN_LAUNCHES = 3      # реферал засчитывается, только если запускал добычу минимум столько раз
BROADCAST_BONUS = 5.0     # сколько ⭐ начислять всем, если выбрать «рассылка + бонус»
BACKUP_SEND_EVERY = 3600  # раз в час бот присылает копию базы админу в Telegram
MAX_REFS_COUNTED = 5      # больше стольких рефералов на скорость не влияют
BOOST_COST = 0.0          # ускорение x2 бесплатное (за него нужно пройти 5 кнопок со спонсорами)
BOOST_SECONDS = 3600
MIN_WITHDRAW = 100.0
WITHDRAW_MIN_REFS = 3     # сколько рефералов нужно для вывода

# Напоминания тем, у кого давно не работает добыча
REMIND_AFTER = 3 * 3600   # первое напоминание, когда добыча не включена больше 3 часов
REMIND_EVERY = 6 * 3600   # дальше напоминать раз в 6 часов, пока не запустит
MAX_REMINDERS = 5         # сколько напоминаний максимум подряд (чтобы не заблокировали бота)
QUIET_HOURS = (0, 9)      # ночью не напоминать: с 0:00 до 9:00 по времени компьютера (None — отключить)
MINING_DURATION = 1 * 3600  # добыча сама останавливается через 1 час после запуска

# Ссылка, которая стоит на ВСЕХ кнопках со спонсорами (запуск добычи и ускорение x2)
SPONSOR_LINK = "https://telegram.me/linknibot/app?startapp=x_45jo7"
SPONSOR_BUTTONS = 5  # сколько кнопок «Mini App» показывать
# «Проверить» не проходит, пока с момента показа кнопок не прошло столько секунд
# (чтобы нельзя было нажать сразу, не открыв Mini App)
SPONSOR_MIN_SECONDS = 60

# Каналы для РЕАЛЬНОЙ проверки подписки (на кнопки не влияют).
# Если список пустой — «Проверить» пропускает всех, т.к. по Mini App-ссылке подписку проверить нельзя.
# Спонсоры: (название кнопки, @канал, ссылка). Бот должен быть админом в каналах!
SPONSORS = [
    # ("Канал 1", "@channel1", "https://t.me/channel1"),
    # ("Канал 2", "@channel2", "https://t.me/channel2"),
]

# Спонсоры для ускорения x2 (4 кнопки). Если список пустой — используются SPONSORS.
SPONSORS_BOOST = [
    # ("Канал 3", "@channel3", "https://t.me/channel3"),
    # ("Канал 4", "@channel4", "https://t.me/channel4"),
    # ("Канал 5", "@channel5", "https://t.me/channel5"),
    # ("Канал 6", "@channel6", "https://t.me/channel6"),
]
# =======================================

# База лежит рядом с bot.py (а не там, откуда запущен скрипт) — так её не потерять при перезапуске
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# На хостинге можно указать другой путь переменной DB_PATH (например, на постоянный диск)
DB = os.getenv("DB_PATH") or os.path.join(BASE_DIR, "starmine.db")
router = Router()
_shown = {}  # (uid, kind) -> когда показали кнопки спонсоров


def mark_shown(uid: int, kind: str):
    _shown[(uid, kind)] = time.time()


def too_early(uid: int, kind: str) -> bool:
    """True, если кнопки показали слишком недавно (или бот перезапускался)."""
    t = _shown.get((uid, kind))
    if t is None:
        _shown[(uid, kind)] = time.time()
        return True
    return time.time() - t < SPONSOR_MIN_SECONDS


EARLY_TEXT = "Сначала откройте все Mini App, пройдите проверку и подпишитесь, затем нажмите «Проверить» ❌"


async def init_db():
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY,
                balance REAL DEFAULT 0,
                last_update REAL,
                mining INTEGER DEFAULT 0,
                boost_until REAL DEFAULT 0,
                referrer INTEGER,
                verified INTEGER DEFAULT 0,
                mining_started REAL DEFAULT 0,
                launches INTEGER DEFAULT 0
            )"""
        )
        try:
            await db.execute("ALTER TABLE users ADD COLUMN launches INTEGER DEFAULT 0")
        except Exception:
            pass
        for col in ("created REAL", "username TEXT", "name TEXT", "last_remind REAL", "remind_count INTEGER DEFAULT 0"):
            try:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except Exception:
                pass
        try:  # для старых баз без этой колонки
            await db.execute("ALTER TABLE users ADD COLUMN mining_started REAL DEFAULT 0")
        except Exception:
            pass
        await db.commit()


async def get_user(uid: int):
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE id=?", (uid,))
        return await cur.fetchone()


async def count_active_refs(uid: int) -> int:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM users WHERE referrer=? AND mining=1 "
            "AND mining_started>? AND launches>=?",
            (uid, time.time() - MINING_DURATION, REF_MIN_LAUNCHES),
        )
        return min((await cur.fetchone())[0], MAX_REFS_COUNTED)


async def count_qualified_refs(uid: int) -> int:
    """Рефералы, которые запускали добычу минимум REF_MIN_LAUNCHES раз (не пустые аккаунты)."""
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM users WHERE referrer=? AND launches>=?",
            (uid, REF_MIN_LAUNCHES),
        )
        return (await cur.fetchone())[0]


async def count_all_refs(uid: int) -> int:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT COUNT(*) FROM users WHERE referrer=?", (uid,))
        return (await cur.fetchone())[0]


def speed_of(refs: int, boosted: bool) -> float:
    # x2 удваивает только базовую скорость, бонус за рефералов не удваивается
    return BASE_SPEED * (2 if boosted else 1) + refs * REF_BONUS


async def settle(uid: int) -> bool:
    """Начисляет накопленное (с учётом буста), не дальше конца цикла добычи.
    Возвращает True, если добыча только что остановилась по таймеру."""
    u = await get_user(uid)
    if not u or not u["mining"] or not u["last_update"]:
        return False
    now = time.time()
    stop_at = (u["mining_started"] or 0) + MINING_DURATION
    end_t = min(now, stop_at)
    t0 = u["last_update"]
    earned = 0.0
    if end_t > t0:
        refs = await count_active_refs(uid)
        spd = speed_of(refs, False)
        spd_boost = speed_of(refs, True)
        boost_end = u["boost_until"] or 0
        boosted_time = max(0.0, min(end_t, boost_end) - t0)
        normal_time = (end_t - t0) - boosted_time
        earned = (spd * normal_time + spd_boost * boosted_time) / 3600
    stopped = now >= stop_at
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "UPDATE users SET balance=balance+?, last_update=?, mining=? WHERE id=?",
            (earned, now, 0 if stopped else 1, uid),
        )
        await db.commit()
    return stopped


async def is_subscribed(bot: Bot, uid: int, sponsors=None) -> bool:
    for _, chat, _ in (SPONSORS if sponsors is None else sponsors):
        try:
            m = await bot.get_chat_member(chat, uid)
            if m.status in ("left", "kicked"):
                return False
        except Exception:
            return False
    return True


def boost_sponsors() -> list:
    return SPONSORS_BOOST or SPONSORS


def sponsors_kb(sponsors=None, check_data: str = "check_sub") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i in range(1, SPONSOR_BUTTONS + 1):
        kb.button(text=f"🚀 Mini App {i}", url=SPONSOR_LINK)
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="✅ Проверить", callback_data=check_data))
    return kb.as_markup()


BANNER_PATH = os.path.join(BASE_DIR, "banner.jpg")
_banner_id = None  # file_id баннера после первой отправки (чтобы не загружать файл каждый раз)


async def show_main(message: Message, uid: int, edit: bool):
    """Главное сообщение. Когда добыча идёт — с баннером (фото + подпись), иначе обычный текст."""
    global _banner_id
    text = await render(uid)
    u = await get_user(uid)
    active = bool(u["mining"])
    kb = main_kb(uid) if active else start_kb()
    has_photo = bool(getattr(message, "photo", None))
    banner = _banner_id or (FSInputFile(BANNER_PATH) if os.path.exists(BANNER_PATH) else None)

    if active and banner and len(text) <= 1024:  # лимит подписи к фото в Telegram
        if edit and has_photo:
            try:
                await message.edit_caption(caption=text, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass  # текст не изменился
            return
        if edit:  # текстовое сообщение в фото не превратить — удаляем и шлём новое
            try:
                await message.delete()
            except Exception:
                pass
        try:
            sent = await message.answer_photo(
                photo=banner, caption=text, reply_markup=kb, parse_mode="HTML"
            )
            if sent.photo:
                _banner_id = sent.photo[-1].file_id
            return
        except Exception:
            _banner_id = None
            logging.exception("Не удалось отправить баннер, шлю обычный текст")
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
            return

    # обычный текст (добыча остановлена или баннера нет)
    if edit and not has_photo:
        try:
            await message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass
        return
    if edit:
        try:
            await message.delete()
        except Exception:
            pass
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


def start_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="▶️ Начать добывать звезды", callback_data="start_miner")
    return kb.as_markup()


def main_kb(uid: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Обновить баланс", callback_data="refresh")
    kb.button(text="🚀 Ускорить x2 на 1 час", callback_data="boost")
    kb.button(text="💰 Вывести", callback_data="withdraw")
    link = f"https://t.me/{BOT_USERNAME}?start={uid}"
    share = "https://t.me/share/url?" + urlencode(
        {"url": link, "text": "⭐ Майни звёзды каждый час!"}, quote_via=quote
    )
    kb.button(text="👥 Пригласить друга", url=share)
    kb.adjust(1)
    return kb.as_markup()


async def render(uid: int) -> str:
    await settle(uid)
    u = await get_user(uid)
    refs = await count_active_refs(uid)
    boosted = (u["boost_until"] or 0) > time.time()
    spd = speed_of(refs, boosted)
    if not u["mining"]:
        return (
            "❌ <b>ДОБЫЧА ОСТАНОВЛЕНА</b>\n\n"
            f"┌ 💰 Баланс — <b>{u['balance']:.4f}</b> ⭐\n"
            f"├ ⚡ Скорость — <b>{spd:.1f}</b> ⭐/час\n"
            f"└ 👥 Активных рефералов — <b>{refs}</b>\n\n"
            "<blockquote>Нажмите ▶️ «Начать добывать звезды» чтобы начать добычу.</blockquote>"
        )
    boost_line = ""
    if boosted:
        left = int((u["boost_until"] - time.time()) // 60)
        boost_line = f"\n🔥 Ускорение x2 активно ещё ~{left} мин."
    stop_in = int(((u["mining_started"] or 0) + MINING_DURATION - time.time()) // 60)
    boost_line += f"\n⏳ Добыча остановится через {stop_in // 60} ч {stop_in % 60} мин."
    return (
        "⛏ <b>ДОБЫЧА АКТИВНА</b>\n\n"
        f"┌ 💰 Баланс — <b>{u['balance']:.4f}</b> ⭐\n"
        f"├ ⚡ Скорость — <b>{spd:.1f}</b> ⭐/час\n"
        f"└ 👥 Активных рефералов — <b>{refs}</b>\n"
        f"{boost_line}\n"
        "<blockquote>🔗 <b>Ваша реферальная ссылка:</b>\n"
        f"https://t.me/{BOT_USERNAME}?start={uid}\n\n"
        f"+{REF_BONUS} ⭐/час за каждого реферала, который активно добывает (до {MAX_REFS_COUNTED} человек). "
        "Приглашайте друзей чтобы увеличить скорость!\n\n"
        f"ℹ️ Реферал активируется, когда запустит добычу {REF_MIN_LAUNCHES} раза. "
        f"Для вывода нужно {WITHDRAW_MIN_REFS} таких реферала.</blockquote>"
    )


@router.message(CommandStart())
async def cmd_start(msg: Message, command: CommandObject):
    uid = msg.from_user.id
    if not await get_user(uid):
        ref = None
        if command.args and command.args.isdigit():
            r = int(command.args)
            if r != uid and await get_user(r):
                ref = r
        async with aiosqlite.connect(DB) as db:
            await db.execute(
                "INSERT INTO users(id, last_update, referrer, created) VALUES(?,?,?,?)",
                (uid, time.time(), ref, time.time()),
            )
            await db.commit()
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "UPDATE users SET username=?, name=? WHERE id=?",
            (msg.from_user.username, msg.from_user.full_name, uid),
        )
        await db.commit()
    await settle(uid)
    await show_main(msg, uid, edit=False)


@router.callback_query(F.data == "start_miner")
async def start_miner(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    # спонсоры показываются при КАЖДОМ запуске добычи (в том числе после остановки через 4 часа)
    mark_shown(uid, "start")
    await cb.message.answer(
        "Чтобы начать добывать звезды:\n1. Откройте все Mini App ниже и пройдите проверку\n2. Подпишитесь на канал или запустите бота, куда вас перекинет\n3. Вернитесь и нажмите «Проверить»",
        reply_markup=sponsors_kb(),
    )
    await cb.answer()


async def launch(cb: CallbackQuery):
    uid = cb.from_user.id
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "UPDATE users SET mining=1, last_update=?, mining_started=?, launches=launches+1, "
            "remind_count=0, last_remind=0 WHERE id=?",
            (time.time(), time.time(), uid),
        )
        await db.commit()
    await show_main(cb.message, uid, edit=False)
    await cb.answer("Добыча звезд началась!")


@router.callback_query(F.data == "check_sub")
async def check_sub(cb: CallbackQuery, bot: Bot):
    if too_early(cb.from_user.id, "start"):
        return await cb.answer(EARLY_TEXT, show_alert=True)
    if not await is_subscribed(bot, cb.from_user.id):
        return await cb.answer("Вы подписались не на все каналы ❌", show_alert=True)
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE users SET verified=1 WHERE id=?", (cb.from_user.id,))
        await db.commit()
    await cb.message.delete()
    await launch(cb)


@router.callback_query(F.data == "refresh")
async def refresh(cb: CallbackQuery):
    uid = cb.from_user.id
    await show_main(cb.message, uid, edit=True)
    await cb.answer("Обновлено")


async def apply_boost(cb: CallbackQuery, edit: bool):
    uid = cb.from_user.id
    await settle(uid)
    u = await get_user(uid)
    if u["balance"] < BOOST_COST:
        return await cb.answer(f"Нужно минимум {BOOST_COST} ⭐ на балансе", show_alert=True)
    now = time.time()
    begin = max(now, u["boost_until"] or 0)
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "UPDATE users SET balance=balance-?, boost_until=? WHERE id=?",
            (BOOST_COST, begin + BOOST_SECONDS, uid),
        )
        await db.commit()
    await show_main(cb.message, uid, edit=edit)
    await cb.answer("🚀 Ускорение x2 на 1 час включено!", show_alert=True)


@router.callback_query(F.data == "boost")
async def boost(cb: CallbackQuery):
    uid = cb.from_user.id
    await settle(uid)
    u = await get_user(uid)
    if not u["mining"]:
        return await cb.answer("Сначала начните добывать звезды", show_alert=True)
    if u["balance"] < BOOST_COST:
        return await cb.answer(f"Нужно минимум {BOOST_COST} ⭐ на балансе", show_alert=True)
    mark_shown(uid, "boost")
    await cb.message.answer(
        "Для запуска ускорения x2:\n1. Откройте все Mini App ниже и пройдите проверку\n2. Подпишитесь на канал или запустите бота, куда вас перекинет\n3. Вернитесь и нажмите «Проверить»",
        reply_markup=sponsors_kb(None, "check_boost"),
    )
    await cb.answer()


@router.callback_query(F.data == "check_boost")
async def check_boost(cb: CallbackQuery, bot: Bot):
    if too_early(cb.from_user.id, "boost"):
        return await cb.answer(EARLY_TEXT, show_alert=True)
    if not await is_subscribed(bot, cb.from_user.id, boost_sponsors()):
        return await cb.answer("Вы подписались не на все каналы ❌", show_alert=True)
    await cb.message.delete()
    await apply_boost(cb, edit=False)


@router.callback_query(F.data == "withdraw")
async def withdraw(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    await settle(uid)
    u = await get_user(uid)
    refs = await count_qualified_refs(uid)
    if u["balance"] < MIN_WITHDRAW or refs < WITHDRAW_MIN_REFS:
        ok_bal = "✅" if u["balance"] >= MIN_WITHDRAW else "❌"
        ok_refs = "✅" if refs >= WITHDRAW_MIN_REFS else "❌"
        return await cb.answer(
            "Для вывода нужно:\n"
            f"{ok_bal} {MIN_WITHDRAW:g} ⭐ на балансе (у вас {u['balance']:.1f})\n"
            f"{ok_refs} {WITHDRAW_MIN_REFS} реферала, которые запустили добычу "
            f"{REF_MIN_LAUNCHES}+ раза (сейчас {min(refs, WITHDRAW_MIN_REFS)}/{WITHDRAW_MIN_REFS})",
            show_alert=True,
        )
    amount = u["balance"]
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE users SET balance=0 WHERE id=?", (uid,))
        await db.commit()
    if ADMIN_ID:
        all_refs = await count_all_refs(uid)
        active_refs = await count_active_refs(uid)
        await bot.send_message(
            ADMIN_ID,
            f"💰 Заявка на вывод\nПользователь: <a href='tg://user?id={uid}'>{uid}</a>\n"
            f"Сумма: {amount:.2f} ⭐\n"
            f"Запусков добычи: {u['launches']}\n"
            f"Привёл по ссылке: {all_refs} (сейчас активных: {active_refs})\n"
            f"Пришёл от: {u['referrer'] or '—'}",
            parse_mode="HTML",
        )
    await cb.answer("Заявка на вывод отправлена администратору ✅", show_alert=True)



# ===================== АДМИНКА (только для ADMIN_ID) =====================
PAGE_SIZE = 10


def is_admin(uid: int) -> bool:
    return ADMIN_ID != 0 and uid == ADMIN_ID


async def _scalar(q: str, args: tuple = ()):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(q, args)
        row = await cur.fetchone()
        return row[0] or 0


async def admin_stats_text() -> str:
    now = time.time()
    since = now - MINING_DURATION
    total = await _scalar("SELECT COUNT(*) FROM users")
    mining = await _scalar(
        "SELECT COUNT(*) FROM users WHERE mining=1 AND mining_started>?", (since,)
    )
    boosted = await _scalar(
        "SELECT COUNT(*) FROM users WHERE mining=1 AND mining_started>? AND boost_until>?",
        (since, now),
    )
    new24 = await _scalar("SELECT COUNT(*) FROM users WHERE created>?", (now - 86400,))
    total_balance = await _scalar("SELECT SUM(balance) FROM users")
    can_withdraw = await _scalar(
        "SELECT COUNT(*) FROM users WHERE balance>=?", (MIN_WITHDRAW,)
    )
    return (
        "🛠 <b>АДМИН-ПАНЕЛЬ</b>\n\n"
        f"👥 Пользователей всего: <b>{total}</b>\n"
        f"🆕 Новых за 24 часа: <b>{new24}</b>\n"
        f"⛏ Добыча запущена: <b>{mining}</b>\n"
        f"🚀 Из них с включённым x2: <b>{boosted}</b>\n"
        f"💰 Звёзд на балансах (всего): <b>{total_balance:.2f}</b>\n"
        f"✅ Набрали {MIN_WITHDRAW:g}+ ⭐ для вывода: <b>{can_withdraw}</b>\n\n"
        "Профиль по ID: <code>/user 123456789</code>"
    )


def admin_main_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Пользователи", callback_data="adm_list:0")
    kb.button(text="📢 Рассылка всем", callback_data="adm_bc")
    kb.button(text="♻️ Сбросить балансы всем", callback_data="adm_ra")
    kb.button(text="💾 Скачать базу", callback_data="adm_dbd")
    kb.button(text="📥 Загрузить базу", callback_data="adm_dbu")
    kb.button(text="🔄 Обновить", callback_data="adm_stats")
    kb.adjust(1)
    return kb.as_markup()


def _label(r) -> str:
    if r["username"]:
        return "@" + r["username"]
    if r["name"]:
        return r["name"][:20]
    return str(r["id"])


async def admin_list(page: int):
    now = time.time()
    total = await _scalar("SELECT COUNT(*) FROM users")
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, username, name, balance, mining, mining_started FROM users "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (PAGE_SIZE, page * PAGE_SIZE),
        )
        rows = await cur.fetchall()
    kb = InlineKeyboardBuilder()
    for r in rows:
        active = r["mining"] and (r["mining_started"] or 0) > now - MINING_DURATION
        icon = "⛏" if active else "⏸"
        kb.button(
            text=f"{icon} {_label(r)} · {r['balance']:.1f}⭐",
            callback_data=f"adm_u:{r['id']}:{page}",
        )
    kb.adjust(1)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"adm_list:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm_noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"adm_list:{page + 1}"))
    kb.row(*nav)
    kb.row(InlineKeyboardButton(text="📊 Статистика", callback_data="adm_stats"))
    text = f"👥 <b>Пользователи</b> (всего {total}), страница {page + 1}/{pages}\n⛏ — добыча идёт, ⏸ — стоит"
    return text, kb.as_markup()


async def admin_profile(uid: int, page: int = 0):
    """Возвращает (text, kb) или None, если пользователя нет."""
    await settle(uid)
    u = await get_user(uid)
    if not u:
        return None
    now = time.time()
    active = u["mining"] and (u["mining_started"] or 0) > now - MINING_DURATION
    if active:
        left = int(((u["mining_started"] or 0) + MINING_DURATION - now) // 60)
        mining_line = f"⛏ активна, осталось ~{left} мин"
    else:
        mining_line = "⏸ остановлена"
    if (u["boost_until"] or 0) > now:
        boost_line = f"🚀 активно, ещё ~{int(((u['boost_until'] - now)) // 60)} мин"
    else:
        boost_line = "нет"
    all_refs = await count_all_refs(uid)
    active_refs = await count_active_refs(uid)
    name = html.escape(u["name"] or "—")
    uname = f"@{html.escape(u['username'])}" if u["username"] else "—"
    ref = u["referrer"]
    ref_line = f"<a href='tg://user?id={ref}'>{ref}</a>" if ref else "—"
    created = (
        datetime.fromtimestamp(u["created"]).strftime("%d.%m.%Y %H:%M")
        if u["created"]
        else "—"
    )
    text = (
        f"👤 <b>Профиль</b>\n\n"
        f"Имя: <a href='tg://user?id={uid}'>{name}</a>\n"
        f"Username: {uname}\n"
        f"ID: <code>{uid}</code>\n"
        f"Зарегистрирован: {created}\n\n"
        f"💰 Баланс: <b>{u['balance']:.4f}</b> ⭐\n"
        f"Добыча: {mining_line}\n"
        f"x2: {boost_line}\n"
        f"Запусков добычи: <b>{u['launches'] or 0}</b>\n"
        f"Привёл по ссылке: <b>{all_refs}</b> (активных сейчас: {active_refs})\n"
        f"Пришёл от: {ref_line}"
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="🗑 Сбросить баланс до 0", callback_data=f"adm_rb:{uid}:{page}")
    kb.button(text="⬅️ К списку", callback_data=f"adm_list:{page}")
    kb.adjust(1)
    return text, kb.as_markup()


async def _edit(cb: CallbackQuery, text: str, kb):
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass  # текст не изменился


@router.message(Command("admin"))
async def cmd_admin(msg: Message):
    if not is_admin(msg.from_user.id):
        return  # для чужих бот молчит, как будто команды нет
    await msg.answer(await admin_stats_text(), reply_markup=admin_main_kb(), parse_mode="HTML")


@router.message(Command("user"))
async def cmd_user(msg: Message, command: CommandObject):
    if not is_admin(msg.from_user.id):
        return
    if not command.args or not command.args.strip().isdigit():
        return await msg.answer("Напиши так: /user 123456789")
    res = await admin_profile(int(command.args.strip()))
    if not res:
        return await msg.answer("Такого пользователя нет в базе.")
    text, kb = res
    await msg.answer(text, reply_markup=kb, parse_mode="HTML")


def _snapshot_db(dst_path: str):
    """Целостная копия базы в файл (безопасно, пока бот работает)."""
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _check_db_file(path: str) -> int:
    """Проверяет, что это база бота, и возвращает число пользователей. Иначе бросает ошибку."""
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        con.close()


async def restore_db_from(path: str) -> int:
    """Заменяет текущую базу файлом path (старая сохраняется в backups). Возвращает число пользователей."""
    count = await asyncio.to_thread(_check_db_file, path)
    try:
        await asyncio.to_thread(_backup_db)  # страховка: копия текущей базы перед заменой
    except Exception:
        logging.exception("backup before restore failed")
    shutil.copyfile(path, DB)
    await init_db()  # добавит новые колонки, если загружена база от старой версии
    return count


_admin_wait = {}   # admin_id -> "broadcast" (ждём текст рассылки)
_draft = {}        # admin_id -> текст рассылки
_bg_tasks = set()  # чтобы фоновые задачи не пропали


async def reset_balance(uid=None):
    """Обнуляет баланс одному (uid) или всем (None). Накопленное до сброса тоже обнуляется."""
    async with aiosqlite.connect(DB) as db:
        if uid is None:
            await db.execute("UPDATE users SET balance=0, last_update=?", (time.time(),))
        else:
            await db.execute(
                "UPDATE users SET balance=0, last_update=? WHERE id=?", (time.time(), uid)
            )
        await db.commit()


async def _send_text(bot: Bot, uid: int, text: str) -> bool:
    for _ in range(2):
        try:
            await bot.send_message(uid, text)  # без разметки: текст уходит как есть
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception:
            return False  # заблокировал бота, удалил чат и т.п.
    return False


async def do_broadcast(bot: Bot, admin_id: int, text: str, bonus: float):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT id FROM users")
        ids = [r[0] for r in await cur.fetchall()]
        if bonus > 0:
            await db.execute("UPDATE users SET balance=balance+?", (bonus,))
            await db.commit()
    sent = failed = 0
    for uid in ids:
        if await _send_text(bot, uid, text):
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(0.05)  # ~20 сообщений в секунду, чтобы не поймать лимит Telegram
    bonus_line = f"\nНачислено по {bonus:g} ⭐ всем ({len(ids)} чел.)" if bonus > 0 else ""
    await bot.send_message(
        admin_id,
        f"📢 Рассылка завершена\nДоставлено: {sent}\nНе доставлено (заблокировали бота и т.п.): {failed}{bonus_line}",
    )


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message):
    if not is_admin(msg.from_user.id):
        return
    _admin_wait.pop(msg.from_user.id, None)
    _draft.pop(msg.from_user.id, None)
    await msg.answer("Отменено.")


@router.message(F.document)
async def admin_document(msg: Message, bot: Bot):
    uid = msg.from_user.id
    if not is_admin(uid) or _admin_wait.get(uid) != "restore":
        return
    doc = msg.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        return await msg.answer("Файл больше 20 МБ, бот не сможет его скачать.")
    tmp = os.path.join(os.path.dirname(os.path.abspath(DB)), "restore_tmp.db")
    try:
        await bot.download(doc, destination=tmp)
        count = await restore_db_from(tmp)
    except Exception:
        logging.exception("restore error")
        return await msg.answer(
            "❌ Не получилось: это не база «Звёздной шахты» или файл повреждён. "
            "Текущая база не тронута. Пришли другой файл или /cancel."
        )
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    _admin_wait.pop(uid, None)
    await msg.answer(f"✅ База загружена. Пользователей: {count}.\nСтарая база сохранена в папке backups.")


@router.message(F.text & ~F.text.startswith("/"))
async def admin_text(msg: Message):
    uid = msg.from_user.id
    if not is_admin(uid) or _admin_wait.get(uid) != "broadcast":
        return
    _admin_wait.pop(uid, None)
    _draft[uid] = msg.text
    total = await _scalar("SELECT COUNT(*) FROM users")
    kb = InlineKeyboardBuilder()
    kb.button(text="📤 Отправить всем", callback_data="adm_bcs:0")
    kb.button(text=f"📤 Отправить + начислить {BROADCAST_BONUS:g} ⭐ всем", callback_data="adm_bcs:1")
    kb.button(text="❌ Отмена", callback_data="adm_bcc")
    kb.adjust(1)
    await msg.answer(
        f"👀 Так увидят пользователи:\n\n{msg.text}\n\n———\nПолучателей: {total}",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("adm_"))
async def admin_callbacks(cb: CallbackQuery, bot: Bot):
    admin = cb.from_user.id
    if not is_admin(admin):
        return await cb.answer()
    parts = cb.data.split(":")
    action = parts[0]
    if action == "adm_stats":
        await _edit(cb, await admin_stats_text(), admin_main_kb())
    elif action == "adm_list":
        text, kb = await admin_list(int(parts[1]))
        await _edit(cb, text, kb)
    elif action == "adm_u":
        res = await admin_profile(int(parts[1]), int(parts[2]))
        if res:
            await _edit(cb, *res)
    elif action == "adm_rb":  # сброс одному: подтверждение
        uid, page = int(parts[1]), int(parts[2])
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ Да, обнулить", callback_data=f"adm_rby:{uid}:{page}")
        kb.button(text="❌ Отмена", callback_data=f"adm_u:{uid}:{page}")
        kb.adjust(1)
        await _edit(cb, f"Обнулить баланс пользователя <code>{uid}</code>?", kb.as_markup())
    elif action == "adm_rby":
        uid, page = int(parts[1]), int(parts[2])
        await reset_balance(uid)
        res = await admin_profile(uid, page)
        if res:
            await _edit(cb, *res)
        return await cb.answer("Баланс обнулён", show_alert=True)
    elif action == "adm_ra":  # сброс всем: подтверждение
        total = await _scalar("SELECT COUNT(*) FROM users")
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ Да, обнулить всем", callback_data="adm_ray")
        kb.button(text="❌ Отмена", callback_data="adm_stats")
        kb.adjust(1)
        await _edit(
            cb,
            f"⚠️ Обнулить баланс у <b>всех {total}</b> пользователей?\nОтменить это нельзя.",
            kb.as_markup(),
        )
    elif action == "adm_ray":
        await reset_balance(None)
        await _edit(cb, "♻️ Балансы у всех обнулены.\n\n" + await admin_stats_text(), admin_main_kb())
        return await cb.answer("Готово", show_alert=True)
    elif action == "adm_dbd":  # скачать базу
        tmp = os.path.join(os.path.dirname(os.path.abspath(DB)), "export_tmp.db")
        try:
            await asyncio.to_thread(_snapshot_db, tmp)
            name = datetime.now().strftime("starmine_%Y%m%d_%H%M.db")
            await cb.message.answer_document(
                FSInputFile(tmp, filename=name),
                caption="💾 Копия базы. Чтобы восстановить: «📥 Загрузить базу» и пришли этот файл.",
            )
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    elif action == "adm_dbu":  # загрузить базу: ждём файл
        _admin_wait[admin] = "restore"
        await cb.message.answer(
            "📥 Пришли файл базы (starmine_….db) одним документом. Можно переслать сюда "
            "сообщение с файлом, который бот присылал раньше.\n\n"
            "⚠️ Текущая база будет заменена (её копия сохранится в backups).\n/cancel — отмена"
        )
    elif action == "adm_bc":  # начать рассылку: ждём текст
        _admin_wait[admin] = "broadcast"
        await cb.message.answer(
            "Пришли текст сообщения для всех пользователей одним сообщением.\n"
            "Например: «Произошло обновление, балансы сбросились. Приносим извинения, "
            "начислили вам 5 ⭐ за неудобства».\n\n/cancel — отмена"
        )
    elif action == "adm_bcs":  # отправить
        text = _draft.pop(admin, None)
        if not text:
            return await cb.answer("Черновик пропал, начни рассылку заново", show_alert=True)
        bonus = BROADCAST_BONUS if parts[1] == "1" else 0.0
        task = asyncio.create_task(do_broadcast(bot, admin, text, bonus))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
        await _edit(cb, "🚀 Рассылка запущена. Когда закончится, пришлю отчёт.", None)
    elif action == "adm_bcc":
        _draft.pop(admin, None)
        await _edit(cb, "Рассылка отменена.", None)
    await cb.answer()
# =========================================================================


REMIND_TEXTS = [
    "⛏ <b>Добыча давно не работает!</b>\n\nПока майнер стоит, звёзды не капают. 😴\n"
    "Нажмите кнопку ниже и запустите добычу 👇",
    "⭐ <b>Пора добывать звёзды!</b>\n\nВаш майнер простаивает уже несколько часов. "
    "Запустите его, чтобы звёзды снова копились 🚀",
    "🔔 <b>Эй, звёзды ждут!</b>\n\nДобыча остановлена. Запустите её заново "
    "и продолжайте копить на вывод 💰",
]


async def reminder_candidates(now: float) -> list:
    """Кому пора напомнить: добыча выключена дольше REMIND_AFTER, и интервал с прошлого напоминания прошёл."""
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, balance, mining_started, created, last_update, last_remind, remind_count "
            "FROM users WHERE mining=0"
        )
        rows = await cur.fetchall()
    result = []
    for r in rows:
        if r["mining_started"]:
            idle_since = r["mining_started"] + MINING_DURATION  # когда добыча остановилась
        else:
            idle_since = r["created"] or r["last_update"] or now  # ещё ни разу не запускал
        if now - idle_since < REMIND_AFTER:
            continue
        count = r["remind_count"] or 0
        if count >= MAX_REMINDERS:
            continue
        if count > 0 and now - (r["last_remind"] or 0) < REMIND_EVERY:
            continue
        result.append((r["id"], r["balance"], count))
    return result


async def reminder_loop(bot: Bot):
    while True:
        try:
            hour = datetime.now().hour
            quiet = QUIET_HOURS and QUIET_HOURS[0] <= hour < QUIET_HOURS[1]
            if not quiet:
                now = time.time()
                for uid, balance, count in await reminder_candidates(now):
                    text = REMIND_TEXTS[count % len(REMIND_TEXTS)]
                    text += f"\n\n💰 Ваш баланс: <b>{balance:.2f}</b> ⭐"
                    try:
                        await bot.send_message(
                            uid, text, reply_markup=start_kb(), parse_mode="HTML"
                        )
                    except Exception:
                        pass  # заблокировал бота — повторим по расписанию, но не чаще
                    async with aiosqlite.connect(DB) as db:
                        await db.execute(
                            "UPDATE users SET last_remind=?, remind_count=? WHERE id=?",
                            (now, count + 1, uid),
                        )
                        await db.commit()
                    await asyncio.sleep(0.05)
        except Exception:
            logging.exception("reminder error")
        await asyncio.sleep(60)


def _backup_db():
    """Копия базы в папку backups (хранятся последние 24, то есть сутки при почасовых копиях)."""
    import glob
    import sqlite3

    folder = os.path.join(os.path.dirname(os.path.abspath(DB)), "backups")
    os.makedirs(folder, exist_ok=True)
    dst_path = os.path.join(folder, datetime.now().strftime("starmine_%Y%m%d_%H%M.db"))
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for old in sorted(glob.glob(os.path.join(folder, "starmine_*.db")))[:-24]:
        os.remove(old)


_last_sent = 0.0


async def backup_tick(bot: Bot, first: bool):
    """Копия базы в папку backups + (раз в час) копия админу в Telegram, чтобы она жила вне хостинга."""
    global _last_sent
    await asyncio.to_thread(_backup_db)
    if not ADMIN_ID:
        return
    total = await _scalar("SELECT COUNT(*) FROM users")
    if first and total == 0:
        await bot.send_message(
            ADMIN_ID,
            "⚠️ База данных пустая. Если это не первый запуск бота, значит хостинг стёр файл.\n"
            "Восстанови: /admin → «📥 Загрузить базу» и пришли последний файл starmine_….db "
            "(их бот присылает в этот чат).",
        )
        return
    if total > 0 and (first or time.time() - _last_sent >= BACKUP_SEND_EVERY):
        tmp = os.path.join(os.path.dirname(os.path.abspath(DB)), "export_tmp.db")
        try:
            await asyncio.to_thread(_snapshot_db, tmp)
            name = datetime.now().strftime("starmine_%Y%m%d_%H%M.db")
            await bot.send_document(
                ADMIN_ID,
                FSInputFile(tmp, filename=name),
                caption=f"💾 Автокопия базы. Пользователей: {total}. Храни последний файл.",
                disable_notification=True,
            )
            _last_sent = time.time()
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


async def backup_loop(bot: Bot):
    first = True
    while True:
        try:
            await backup_tick(bot, first)
        except Exception:
            logging.exception("backup error")
        first = False
        await asyncio.sleep(BACKUP_SEND_EVERY)  # проверка и копия раз в час


async def watcher(bot: Bot):
    """Раз в минуту останавливает добычу тем, у кого прошло 4 часа, и пишет им."""
    while True:
        try:
            async with aiosqlite.connect(DB) as db:
                cur = await db.execute(
                    "SELECT id FROM users WHERE mining=1 AND mining_started<=?",
                    (time.time() - MINING_DURATION,),
                )
                ids = [r[0] for r in await cur.fetchall()]
            for uid in ids:
                if await settle(uid):
                    try:
                        await bot.send_message(
                            uid,
                            f"⏹ <b>ДОБЫЧА ОСТАНОВЛЕНА</b>\n\nПрошло {MINING_DURATION // 3600} ч. "
                            "Нажмите «Начать добывать звезды», чтобы продолжить.",
                            reply_markup=start_kb(),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass  # пользователь заблокировал бота
        except Exception:
            logging.exception("watcher error")
        await asyncio.sleep(60)


async def main():
    logging.basicConfig(level=logging.INFO)
    if ":" not in BOT_TOKEN:
        print("Не указан BOT_TOKEN. Открой config.env и впиши токен от @BotFather.")
        return
    await init_db()
    print(f"База данных: {DB}")
    bot = Bot(BOT_TOKEN)
    # Плашка «Меню» с командами внизу чата
    try:
        await bot.set_my_commands([BotCommand(command="start", description="Запустить бота")])
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        if ADMIN_ID:  # админу показываем дополнительные команды, остальные их не видят
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Запустить бота"),
                    BotCommand(command="admin", description="Админ-панель"),
                    BotCommand(command="user", description="Профиль пользователя по ID"),
                ],
                scope=BotCommandScopeChat(chat_id=ADMIN_ID),
            )
    except Exception:
        logging.exception("Не удалось настроить меню команд")
    dp = Dispatcher()
    dp.include_router(router)
    asyncio.create_task(watcher(bot))
    _bg_tasks.add(asyncio.create_task(backup_loop(bot)))
    _bg_tasks.add(asyncio.create_task(reminder_loop(bot)))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
