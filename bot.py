"""Telegram-бот с виртуальной валютой 🪙 (aiogram 3.x)

Запуск:
    pip install -r requirements.txt
    python bot.py
Токен берётся из config.py (или из переменной окружения BOT_TOKEN).
"""
import asyncio
import html
import inspect
import re
import time
import os
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, CallbackQuery, ChatMemberUpdated, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, User)

import games
from db import DB

try:
    import config
except ImportError:
    config = None

TOKEN = os.getenv("BOT_TOKEN") or getattr(config, "TOKEN", None)
# SAVE_DATA = False -> всё хранится только в памяти, никаких файлов (но при перезапуске всё обнулится)
SAVE_DATA = getattr(config, "SAVE_DATA", True)
MSK = timezone(timedelta(hours=3))
CUR = getattr(config, "CURRENCY", "🪙")   # название валюты, меняется в config.py
BONUS_AMOUNT = 500
BONUS_COOLDOWN = 24 * 3600
WORK_COOLDOWN = 30 * 60
ROUND_PAUSE = 20         # пауза между играми рулетки в чате (сек)
AUTO_SPIN = 300          # если никто не написал «го», колесо само крутится через 5 минут
MAX_BETS_PER_CMD = 100
MAX_AMOUNT = 10 ** 15     # максимум одной ставки/перевода: 1 квадриллион (больше база не выдержит выигрыш x36 × 100 ставок)
OWNER_IDS = set(getattr(config, "OWNER_IDS", []))  # владельцы бота: могут выдавать монеты кому угодно

# На Amvera постоянное хранилище смонтировано в /data — там данные переживают перезапуск
DEFAULT_DB = "/data/casino.db" if os.path.isdir("/data") else "casino.db"
db = DB(os.getenv("DB_PATH", DEFAULT_DB) if SAVE_DATA else ":memory:")
dp = Dispatcher()


# ============================ утилиты ======================================
def uname(u: User) -> str:
    return u.username or u.first_name


def user(m: Message) -> dict:
    return db.get_or_create(m.from_user.id, uname(m.from_user))


def mention(u: User) -> str:
    return f'<a href="tg://user?id={u.id}">{html.escape(u.first_name)}</a>'


def fmt(n) -> str:
    return f"{int(n):,}".replace(",", " ") + f" {CUR}"


def fmt_time(sec: int) -> str:
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}ч {m}м" if h else f"{m}м {s}с"


def parse_amount(raw: str, uid: int):
    raw = raw.lower()
    if raw in ("все", "всё", "all", "allin"):
        return min(db.balance(uid), MAX_AMOUNT)
    raw = raw.replace("к", "000").replace("k", "000")   # 10к = 10000
    if not raw.isdigit():
        return None
    return min(int(raw), MAX_AMOUNT)


def is_group(m: Message) -> bool:
    return m.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


async def is_admin(bot: Bot, chat_id: int, uid: int) -> bool:
    member = await bot.get_chat_member(chat_id, uid)
    return member.status in ("creator", "administrator")


NO_PRIVATE = "🎰 Ставки работают только в чатах. Добавь бота в группу и играй там!"


async def place_bet(m: Message, amount) -> bool:
    if not is_group(m):
        await m.answer(NO_PRIVATE)
        return False
    if not amount or amount <= 0:
        await m.answer("Ставка должна быть положительным числом.")
        return False
    if not db.take(m.from_user.id, amount):
        await m.answer(f"Не хватает денег. Баланс: {fmt(db.balance(m.from_user.id))}")
        return False
    return True


def settle(uid: int, amount: int, mult: float) -> int:
    payout = int(amount * mult)
    if payout:
        db.add(uid, payout)
    db.record_game(uid, payout)
    db.daily_add(today(), uid, payout - amount)
    return payout


# ============================ задания ======================================
def today() -> str:
    return datetime.now(MSK).strftime("%Y-%m-%d")


def track(uid: int, event: str, value: int = 1) -> list[str]:
    """Засчитать действие в ежедневные задания. Возвращает строки-уведомления о выполненных."""
    day = today()
    notes = []
    quests = games.daily_quests(uid, day)
    for q in quests:
        if q["event"] == event and db.quest_add(uid, day, q["id"], value, q["target"]):
            db.add(uid, q["reward"])
            notes.append(f"📜 Задание выполнено: «{q['text']}» +{fmt(q['reward'])}")
            state = db.quest_state(uid, day)
            if all(state.get(x["id"], (0, 0))[1] for x in quests):
                db.add(uid, games.ALL_QUESTS_BONUS)
                notes.append(f"🏅 Все задания дня выполнены! Бонус +{fmt(games.ALL_QUESTS_BONUS)}")
    return notes


def track_game(uid: int, game: str, amount: int, payout: int) -> list[str]:
    notes = track(uid, game) + track(uid, "wager", amount)
    if payout:
        notes += track(uid, "win")
    return notes


async def say(m: Message, text: str, notes: list[str], **kw):
    if notes:
        text += "\n\n" + "\n".join(notes)
    await m.answer(text, **kw)


LINE = "━━━━━━━━━━━━━━━"

HELP_PAGES = {
    "main": (
        f"🎰 <b>КАЗИНО-БОТ</b>\n{LINE}\n"
        "Играй с друзьями на виртуальные монеты 🪙\n"
        "Монеты не покупаются и не выводятся — только азарт.\n\n"
        f"🎁 Новичкам — <b>1 000 {CUR}</b> на старт\n"
        "🎡 Рулетка, слоты, монетка, кости\n"
        "📜 Ежедневные задания и бонусы\n"
        "🏦 Казна чата и награды за друзей\n\n"
        "Команды пишутся <b>обычным текстом, без слэша</b>.\n"
        "👇 Выбери раздел:"
    ),
    "start": (
        f"🚀 <b>КАК НАЧАТЬ</b>\n{LINE}\n"
        "1️⃣ Добавь бота в групповой чат\n"
        "2️⃣ Напиши в чате <code>б</code> — увидишь баланс\n"
        "3️⃣ Поставь: <code>1000 красное</code>\n"
        "4️⃣ Напиши <code>го</code> — колесо крутится\n\n"
        "Деньги кончились? <code>бонус</code> раз в сутки и <code>работа</code> раз в 30 минут.\n\n"
        "⚠️ Ставки работают только в чатах, в личке — нет."
    ),
    "roulette": (
        f"🎡 <b>РУЛЕТКА 0–36</b>\n{LINE}\n"
        "Пиши: <b>сумма</b> и <b>на что ставишь</b>\n\n"
        "<code>1000 18</code> — на число → <b>x36</b>\n"
        "<code>1000 1-2</code> — 2 числа → <b>x18</b>\n"
        "<code>1000 1-12</code> — 12 чисел → <b>x3</b>\n"
        "<code>1000 красное</code> / <code>черное</code> → <b>x2</b>\n"
        "<code>1000 чет</code> / <code>нечет</code> → <b>x2</b>\n"
        "<code>1000 1,5,7</code> — свой набор → <b>x12</b>\n"
        "<code>все красное</code> — весь баланс на красное\n\n"
        "💡 Выплата = 36 ÷ сколько чисел покрыл\n"
        "💡 Много ставок сразу: <code>500 1 2 3 10-20</code> (до 100)\n\n"
        "<code>го</code> — крутить колесо\n"
        "<code>ставки</code> — кто на что поставил\n"
        "<code>отмена</code> — забрать свои ставки до вращения\n"
        "<code>лог</code> — что выпадало раньше"
    ),
    "games": (
        f"🎲 <b>ДРУГИЕ ИГРЫ</b>\n{LINE}\n"
        "<code>слоты 100</code> — три в ряд до <b>x100</b> 🍒💎7️⃣\n"
        "<code>100 орел</code> / <code>все решка</code> — монетка <b>x1.95</b>\n"
        "<code>кости 100 больше</code> — сумма двух кубиков\n"
        "   больше/меньше 7 → <b>x2.3</b>, ровно 7 → <b>x5</b>\n\n"
        "💡 Вместо суммы: <code>все</code>, <code>10к</code>, <code>1кк</code>"
    ),
    "earn": (
        f"💼 <b>ЗАРАБОТОК</b>\n{LINE}\n"
        f"<code>бонус</code> — {BONUS_AMOUNT} {CUR} раз в сутки\n"
        "<code>работа</code> — 100–900 🪙 раз в 30 минут\n"
        "<code>задания</code> — 3 задания на день + бонус за все\n"
        "<code>ссылка</code> — твоя ссылка в чат, за друзей платит казна\n\n"
        f"💸 <b>Перевод:</b> ответь на сообщение человека <code>п 1000</code>\n"
        "👤 <code>профиль</code> — твоя статистика\n"
        "🏆 <code>топ</code> — самые богатые"
    ),
    "kazna": (
        f"🏦 <b>КАЗНА ЧАТА</b>\n{LINE}\n"
        "Общий кошелёк чата, из него платят за приглашённых друзей.\n\n"
        "<code>казна</code> — сколько денег и кто больше всех пригласил\n"
        "<code>казна 1000</code> — пополнить казну своими монетами\n"
        "<code>ссылка</code> — личная ссылка-приглашение\n"
        "<code>приглашения</code> — сколько ты привёл\n\n"
        "Как это работает: ты зовёшь друга по своей ссылке → он заходит в чат → тебе платят из казны."
    ),
    "admin": (
        f"⚙️ <b>ДЛЯ АДМИНОВ ЧАТА</b>\n{LINE}\n"
        "<b>Шаг 1.</b> Сделай бота админом чата с правом «Приглашать пользователей».\n\n"
        "<b>Шаг 2.</b> Пополни казну: <code>казна 10000</code>\n\n"
        "<b>Шаг 3.</b> Назначь награду:\n"
        "<code>казна 1000 чел</code> — 1000 за каждого друга\n"
        "<code>казна 10000 10 чел</code> — 10 000 за каждые 10\n"
        "<code>казна 0 чел</code> — выключить награду\n\n"
        "<code>го</code> — админ может крутить рулетку в любой момент\n"
        "<code>/kazna_take 500</code> — владелец чата забирает из казны"
    ),
}
HELP_BUTTONS = [
    [("🚀 Как начать", "start"), ("🎡 Рулетка", "roulette")],
    [("🎲 Игры", "games"), ("💼 Заработок", "earn")],
    [("🏦 Казна", "kazna"), ("⚙️ Админам", "admin")],
]


def help_kb(current: str = "main"):
    rows = [[InlineKeyboardButton(text=("• " + t if key == current else t), callback_data=f"help:{key}")
             for t, key in row] for row in HELP_BUTTONS]
    if current != "main":
        rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="help:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


GROUP_ONLY = "Эта команда работает в группе."

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup


def main_kb() -> ReplyKeyboardMarkup:
    rows = [["👤 Профиль", "📋 Команды"],
            ["🎁 Бонус", "💼 Работа"],
            ["🎮 Игры", "🔗 Ссылка"],
            ["🏆 Топ", "💬 Чаты"]]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in r] for r in rows],
        resize_keyboard=True, input_field_placeholder="Например: 1000 красное")


COMMANDS_TEXT = (
    f"📋 <b>КОМАНДЫ</b>\n{LINE}\n"
    "<code>б</code> или <code>баланс</code> — проверка баланса 💰\n"
    "<code>п сумма</code> — перевод монет (в ответ на сообщение игрока)\n"
    "<code>п @ник сумма</code> — перевод по нику\n"
    "<code>профиль</code> — ваш профиль\n"
    "<code>топ</code> — топ богачей\n"
    "<code>лог</code> — что выпадало в рулетке\n"
    "<code>бонус</code> — ежедневный бонус · <code>работа</code> — подработка\n"
    "<code>задания</code> — задания на сегодня\n\n"
    f"🎡 <b>Рулетка</b>\n{LINE}\n"
    "<code>1000 красное</code> · <code>500 17</code> · <code>200 1-12</code> — ставка\n"
    "<code>все красное</code> — поставить всё\n"
    "<code>го</code> — крутить · <code>ставки</code> — список · <code>отмена</code> — убрать ставки\n\n"
    f"🏦 <b>Казна</b>\n{LINE}\n"
    "<code>казна</code> — баланс казны чата\n"
    "<code>казна n</code> — пополнить казну на n\n"
    "<code>ссылка</code> — в лс бота: личная реф-ссылка, +2 000 за каждого друга\n"
    "<code>приглашения</code> — сколько ты пригласил"
)



# ============================ основное =====================================
@dp.message(CommandStart())
@dp.message(Command("help", "menu"))
async def cmd_start(m: Message, bot: Bot, command: CommandObject = None):
    payload = (command.args or "") if command and command.command == "start" else ""
    is_new = not db.user_exists(m.from_user.id)
    user(m)
    if m.chat.type == "private" and is_new and payload.startswith("ref_") and payload[4:].isdigit():
        inviter = int(payload[4:])
        if inviter != m.from_user.id and db.user_exists(inviter) and db.ref_add(m.from_user.id, inviter):
            db.add(inviter, REF_REWARD)
            try:
                await bot.send_message(
                    inviter, f"🎉 По твоей ссылке пришёл {html.escape(uname(m.from_user))}!\n"
                             f"+{fmt(REF_REWARD)} на баланс. Всего приглашено: {db.ref_count(inviter)}",
                    parse_mode="HTML")
            except Exception:
                pass
    await m.answer(HELP_PAGES["main"], parse_mode="HTML", reply_markup=help_kb())
    if m.chat.type == "private":
        await m.answer("👇 Кнопки меню внизу", reply_markup=main_kb())


REF_REWARD = 2000
_bot_username: list = []


async def cmd_myref(m: Message, bot: Bot):
    """Личная реф-ссылка (в лс бота): +2000 за каждого, кто запустит бота по ней."""
    user(m)
    if not _bot_username:
        _bot_username.append((await bot.get_me()).username)
    link = f"https://t.me/{_bot_username[0]}?start=ref_{m.from_user.id}"
    await m.answer(f"🔗 <b>ТВОЯ ССЫЛКА</b>\n{LINE}\n{link}\n\n"
                   f"🎁 За каждого нового игрока, который запустит бота по ссылке, — "
                   f"<b>{fmt(REF_REWARD)}</b>.\n"
                   f"👥 Приглашено: <b>{db.ref_count(m.from_user.id)}</b>\n"
                   f"💰 Заработано: <b>{fmt(db.ref_count(m.from_user.id) * REF_REWARD)}</b>",
                   parse_mode="HTML", disable_web_page_preview=True)


async def cmd_commands(m: Message):
    await m.answer(COMMANDS_TEXT, parse_mode="HTML")


async def cmd_games(m: Message):
    await m.answer(HELP_PAGES["games"], parse_mode="HTML", reply_markup=help_kb("games"))


@dp.callback_query(F.data.startswith("help:"))
async def help_page(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    if key in HELP_PAGES:
        try:
            await cb.message.edit_text(HELP_PAGES[key], parse_mode="HTML", reply_markup=help_kb(key))
        except Exception:
            pass   # та же страница — Telegram не даёт «изменить» на то же самое
    await cb.answer()


def bal_str(uid: int) -> str:
    return fmt(db.balance(uid))


@dp.message(Command("balance", "bal", "b"))
async def cmd_balance(m: Message):
    target = m.reply_to_message.from_user if m.reply_to_message and not m.reply_to_message.from_user.is_bot \
        else m.from_user
    db.get_or_create(target.id, uname(target))
    who = "Твой баланс" if target.id == m.from_user.id else f"Баланс {mention(target)}"
    await m.answer(f"💰 {who}: <b>{bal_str(target.id)}</b>", parse_mode="HTML")


@dp.message(Command("profile", "me"))
async def cmd_profile(m: Message):
    target = m.reply_to_message.from_user if m.reply_to_message and not m.reply_to_message.from_user.is_bot \
        else m.from_user
    u = db.get_or_create(target.id, uname(target))
    day = today()
    state = db.quest_state(target.id, day)
    done = sum(1 for q in games.daily_quests(target.id, day) if state.get(q["id"], (0, 0))[1])
    invites = db.invite_count(m.chat.id, target.id) if is_group(m) else None
    status = "👑 Владелец" if target.id in OWNER_IDS else "🎲 Игрок"
    text = (f"👤 <b>{html.escape(target.first_name)}</b> · {status}\n{LINE}\n"
            f"💰 Баланс: <b>{bal_str(target.id)}</b>\n"
            f"🎲 Сыграно ставок: <b>{u['games']}</b>\n"
            f"🏆 Выиграно всего: <b>{fmt(u['won'])}</b>\n"
            f"📜 Задания сегодня: <b>{done}/{games.QUESTS_PER_DAY}</b>")
    if invites is not None:
        text += f"\n👥 Пригласил в этот чат: <b>{invites}</b>"
    await m.answer(text, parse_mode="HTML")


@dp.message(Command("bonus"))
async def cmd_bonus(m: Message):
    user(m)
    left = db.cooldown_left(m.from_user.id, "last_bonus", BONUS_COOLDOWN)
    if left:
        return await m.answer(f"⏳ Следующий бонус через {fmt_time(left)}")
    db.add(m.from_user.id, BONUS_AMOUNT)
    db.touch(m.from_user.id, "last_bonus")
    notes = track(m.from_user.id, "bonus")
    await say(m, f"🎁 +{fmt(BONUS_AMOUNT)}! Баланс: {fmt(db.balance(m.from_user.id))}", notes)


@dp.message(Command("work"))
async def cmd_work(m: Message):
    user(m)
    left = db.cooldown_left(m.from_user.id, "last_work", WORK_COOLDOWN)
    if left:
        return await m.answer(f"😮‍💨 Ты устал. Отдохни ещё {fmt_time(left)}")
    job, pay = games.work()
    db.add(m.from_user.id, pay)
    db.touch(m.from_user.id, "last_work")
    await say(m, f"💼 Ты {job} и заработал {fmt(pay)}", track(m.from_user.id, "work"))


# ============================ рулетка ======================================
@dataclass
class Bet:
    uid: int
    who: str          # html-упоминание
    amount: int
    nums: frozenset
    label: str


@dataclass
class Round:
    bets: list = field(default_factory=list)
    task: asyncio.Task | None = None
    starter: int = 0
    ack_lines: list = field(default_factory=list)   # принятые ставки, ещё не показанные в чате
    ack_task: asyncio.Task | None = None
    closed: bool = False


rounds: dict[int, Round] = {}   # chat_id -> текущий раунд (у каждого чата свой)
next_round_at: dict[int, float] = {}   # chat_id -> когда можно открыть новый раунд


def parse_bets(args: list[str], uid: int):
    """['1000','18','500','red'] -> ([(1000, nums, label), ...], [ошибки])."""
    if len(args) < 2 or len(args) % 2:
        return [], ["Формат: /r <сумма> <на что> [<сумма> <на что> ...]\nНапример: /r 1000 18 500 red"]
    out, bad = [], []
    for i in range(0, len(args), 2):
        amount = parse_amount(args[i], uid)
        parsed = games.parse_roulette_bet(args[i + 1])
        if not amount or amount <= 0:
            bad.append(args[i])
        elif parsed is None:
            bad.append(args[i + 1])
        else:
            out.append((amount, *parsed))
    return out, bad


def bet_line(b: Bet) -> str:
    return f"{fmt(b.amount)} на <b>{html.escape(b.label)}</b> ({games.mult_str(b.nums)})"


@dp.message(Command("roulette", "r", "рулетка"))
async def cmd_roulette(m: Message, command: CommandObject, bot: Bot):
    user(m)
    if not is_group(m):
        return await m.answer(NO_PRIVATE)
    wait = int(next_round_at.get(m.chat.id, 0) - time.time()) + 1
    if m.chat.id not in rounds and wait > 0:
        return await m.reply(f"⏳ Новая игра через {wait} сек")
    parsed, bad = parse_bets((command.args or "").split(), m.from_user.id)
    if not parsed:
        if bad and bad[0].startswith("Формат"):
            return await m.answer(bad[0])
        return await m.answer("Не понял ставки: " + ", ".join(bad[:10]) +
                              "\nМожно: число 0–36, диапазон 1-12, набор 1,5,7, red/black, чет/нечет")
    over_limit = max(0, len(parsed) - MAX_BETS_PER_CMD)
    parsed = parsed[:MAX_BETS_PER_CMD]
    # списываем по одной: ставим столько, на сколько хватает денег
    accepted = []
    for a, nums, label in parsed:
        if not db.take(m.from_user.id, a):
            break
        accepted.append((a, nums, label))
    no_money = len(parsed) - len(accepted)
    problems = []
    if bad:
        problems.append(f"❓ не понял {len(bad)}: " + ", ".join(bad[:10]) + ("…" if len(bad) > 10 else ""))
    if over_limit:
        problems.append(f"✋ лишние {over_limit} (максимум {MAX_BETS_PER_CMD} ставок за раз)")
    if no_money:
        problems.append(f"💸 на {no_money} не хватило денег (баланс: {fmt(db.balance(m.from_user.id))})")
    if not accepted:
        return await m.answer("Ставки не приняты.\n" + "\n".join(problems))
    parsed = accepted
    bets = [Bet(m.from_user.id, mention(m.from_user), a, nums, label) for a, nums, label in parsed]

    # группа — общий раунд
    chat_id = m.chat.id
    for b in bets:
        db.pending_add(chat_id, b.uid, b.amount)
    rnd = rounds.get(chat_id)
    new_round = rnd is None
    if new_round:
        rnd = rounds[chat_id] = Round(starter=m.from_user.id)
        rnd.task = asyncio.create_task(auto_spin(bot, chat_id))
    rnd.bets.extend(bets)

    # Ответ в чат только если что-то не принято — иначе всё видно на табло.
    if problems:
        await m.reply("⚠️ Часть ставок не принята:\n" + "\n".join(problems), parse_mode="HTML")

    if new_round:
        rnd.ack_lines.append("🎡 <b>Ставки принимаются!</b> Крутить: <b>го</b> · забрать: <code>отмена</code>\n")
    rnd.ack_lines += [f"{x.who} {fmt(x.amount)} на {html.escape(x.label)}" for x in bets]
    schedule_ack(bot, chat_id, rnd)


def join_limited(lines: list[str], limit: int = 3800) -> str:
    """Склеивает строки, не превышая лимит Telegram и не разрезая HTML-теги."""
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > limit:
            out.append(f"… и ещё {len(lines) - i} строк")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def chunks(lines: list[str], limit: int = 3800) -> list[str]:
    """Режет длинный список строк на сообщения до лимита Telegram (4096), не разрывая строки."""
    out, cur, size = [], [], 0
    for line in lines:
        if cur and size + len(line) + 1 > limit:
            out.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        out.append("\n".join(cur))
    return out


async def send_lines(bot: Bot, chat_id: int, lines: list[str], **kw):
    for part in chunks(lines):
        await bot.send_message(chat_id, part, parse_mode="HTML", **kw)
        kw.pop("reply_to_message_id", None)


def schedule_ack(bot: Bot, chat_id: int, rnd: Round):
    """Принятые ставки копим 1.5 сек и выводим одним сообщением — при толпе игроков
    это в разы меньше сообщений, и Telegram не начинает тормозить бота."""
    if rnd.ack_task and not rnd.ack_task.done():
        return

    async def later():
        await asyncio.sleep(1.5)
        await flush_ack(bot, chat_id, rnd)
    rnd.ack_task = asyncio.create_task(later())


async def flush_ack(bot: Bot, chat_id: int, rnd: Round):
    lines, rnd.ack_lines = rnd.ack_lines, []
    if lines:
        try:
            await send_lines(bot, chat_id, lines)
        except Exception as e:
            print("Не удалось показать ставки:", e)


async def auto_spin(bot: Bot, chat_id: int):
    """Страховка: если «го» так никто и не написал, крутим сами, чтобы ставки не зависли."""
    await asyncio.sleep(AUTO_SPIN)
    await finish_round(bot, chat_id)


SPIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spin")
SPIN_SECONDS = 4          # сколько ждём, пока на анимации докрутится колесо


async def send_spin(bot: Bot, chat_id: int, n: int):
    """Анимация колеса, которое останавливается на n. После первой отправки Telegram отдаёт file_id,
    и дальше видео не загружается заново — отправка мгновенная."""
    cached = db.media_get(f"spin{n}")
    path = os.path.join(SPIN_DIR, f"{n}.mp4")
    try:
        if cached:
            return await bot.send_animation(chat_id, cached, caption="🎡 Крутим колесо…")
        if os.path.exists(path):
            msg = await bot.send_animation(chat_id, FSInputFile(path), caption="🎡 Крутим колесо…")
            if msg.animation:
                db.media_set(f"spin{n}", msg.animation.file_id)
            return msg
    except Exception as e:
        print("Не удалось отправить анимацию:", e)
    return await bot.send_message(chat_id, "🎡 Крутим колесо…")


async def finish_round(bot: Bot, chat_id: int):
    rnd = rounds.pop(chat_id, None)
    if rnd is None:
        return
    rnd.closed = True
    next_round_at[chat_id] = time.time() + SPIN_SECONDS + ROUND_PAUSE + 5   # пока крутится — тоже нельзя
    if rnd.ack_task:
        rnd.ack_task.cancel()
    await flush_ack(bot, chat_id, rnd)         # досылаем ставки, которые ещё не показали
    n = games.spin()
    db.pending_clear(chat_id)
    lines = resolve_round(n, rnd.bets)         # деньги начисляются сразу
    db.history_add(chat_id, n)
    anim = await send_spin(bot, chat_id, n)
    await asyncio.sleep(SPIN_SECONDS)
    lines += ["", "📜 Последние: " + history_line(chat_id, 12),
              f"⏳ Новая игра через {ROUND_PAUSE} сек"]
    await send_lines(bot, chat_id, lines, reply_to_message_id=anim.message_id)
    next_round_at[chat_id] = time.time() + ROUND_PAUSE


def resolve_round(n: int, bets: list[Bet]) -> str:
    """Начисляет выигрыши и возвращает текст итогов: кто, какая ставка, какой плюс."""
    by_user: dict[int, list] = {}
    for x in bets:
        payout = games.roulette_payout(x.amount, x.nums, n)
        if payout:
            db.add(x.uid, payout)
        db.record_game(x.uid, payout)
        db.daily_add(today(), x.uid, payout - x.amount)
        by_user.setdefault(x.uid, []).append((x, payout))

    color = {"🟢": "зелёное", "🔴": "красное", "⚫": "чёрное"}[games.color_of(n)]
    lines = [f"🎡 Рулетка: {games.color_of(n)} <b>{n}</b> · {color}", ""]
    notes = []
    any_win = False
    for uid, items in by_user.items():
        user_notes = []
        for x, p in items:
            user_notes += track(uid, "roulette") + track(uid, "wager", x.amount)
            if p:
                any_win = True
                user_notes += track(uid, "roulette_win") + track(uid, "win")
                if len(x.nums) == 1:
                    user_notes += track(uid, "straight_win")
                lines.append(f"{x.who} ставка {fmt(x.amount)} выиграл <b>{fmt(p)}</b> "
                             f"на {html.escape(x.label)}")
        notes += [f"{items[0][0].who}: {t}" for t in user_notes]
    if not any_win:
        lines.append("Никто не выиграл 😢")
    if notes:
        lines += [""] + notes[:8]
    return lines


def history_line(chat_id: int, n: int) -> str:
    return " ".join(f"{games.color_of(x)}{x}" for x in db.history(chat_id, n)) or "пусто"


@dp.message(Command("log", "history", "лог"))
async def cmd_log(m: Message):
    if not is_group(m):
        return await m.answer(GROUP_ONLY)
    hist = db.history(m.chat.id, 30)
    if not hist:
        return await m.answer("В этом чате рулетку ещё не крутили.")
    red = sum(1 for x in hist if x in games.RED)
    zero = hist.count(0)
    await m.answer(f"📜 <b>Последние {len(hist)} вращений</b> (новые слева):\n"
                   f"{history_line(m.chat.id, 30)}\n\n"
                   f"🔴 {red} · ⚫ {len(hist) - red - zero} · 🟢 {zero}",
                   parse_mode="HTML")


@dp.message(Command("go", "start_roulette"))
async def cmd_go(m: Message, bot: Bot):
    rnd = rounds.get(m.chat.id)
    if rnd is None:
        return await m.answer("Сейчас нет открытого раунда. Сделай ставку: /r 100 red")
    players = {b.uid for b in rnd.bets}
    if m.from_user.id not in players and not await is_admin(bot, m.chat.id, m.from_user.id):
        return await m.answer("Крутить может тот, кто сделал ставку в этом раунде, или админ.")
    rnd.task.cancel()
    await finish_round(bot, m.chat.id)


@dp.message(Command("bets"))
async def cmd_bets(m: Message):
    rnd = rounds.get(m.chat.id)
    if rnd is None:
        return await m.answer("Открытого раунда нет.")
    lines = ["📋 <b>Ставки раунда:</b>"] + [f"{x.who} {fmt(x.amount)} на {html.escape(x.label)}"
                                          for x in rnd.bets]
    lines.append(f"\nВсего: {len(rnd.bets)} ставок на {fmt(sum(x.amount for x in rnd.bets))} · крутить: <b>го</b>")
    for part in chunks(lines):
        await m.answer(part, parse_mode="HTML")


# ============================ другие игры ==================================
@dp.message(Command("coin"))
async def cmd_coin(m: Message, command: CommandObject):
    user(m)
    args = (command.args or "").split()
    if len(args) != 2 or args[1].lower() not in games.COIN:
        return await m.answer("Пример: /coin 200 орел")
    amount = parse_amount(args[0], m.from_user.id)
    if not await place_bet(m, amount):
        return
    side, mult = games.coinflip(args[1])
    payout = settle(m.from_user.id, amount, mult)
    side_ru = "🦅 Орёл" if side == "heads" else "🪙 Решка"
    res = f"Выигрыш {fmt(payout)}!" if payout else "Мимо."
    notes = track_game(m.from_user.id, "coin", amount, payout)
    await say(m, f"{side_ru}. {res}\nБаланс: {fmt(db.balance(m.from_user.id))}", notes)


@dp.message(Command("slots", "s"))
async def cmd_slots(m: Message, command: CommandObject):
    user(m)
    amount = parse_amount((command.args or "").strip(), m.from_user.id)
    if amount is None:
        return await m.answer("Пример: /slots 100")
    if not await place_bet(m, amount):
        return
    reels, mult = games.slots()
    payout = settle(m.from_user.id, amount, mult)
    res = f"🎉 x{mult:g} — {fmt(payout)}!" if payout else "Пусто."
    notes = track_game(m.from_user.id, "slots", amount, payout)
    await say(m, f"[ {' | '.join(reels)} ]\n{res}\nБаланс: {fmt(db.balance(m.from_user.id))}", notes)


@dp.message(Command("dice"))
async def cmd_dice(m: Message, command: CommandObject):
    user(m)
    args = (command.args or "").split()
    if len(args) != 2:
        return await m.answer("Пример: /dice 300 больше  (больше/меньше 7, или 7)")
    amount = parse_amount(args[0], m.from_user.id)
    if not await place_bet(m, amount):
        return
    (d1, d2), mult = games.dice(args[1])
    payout = settle(m.from_user.id, amount, mult)
    res = f"Выигрыш {fmt(payout)}!" if payout else "Не повезло."
    notes = track_game(m.from_user.id, "dice", amount, payout)
    await say(m, f"🎲 {d1} + {d2} = {d1 + d2}. {res}\nБаланс: {fmt(db.balance(m.from_user.id))}", notes)


@dp.message(Command("give"))
async def cmd_give(m: Message, command: CommandObject):
    user(m)
    args = (command.args or "").split()
    if len(args) != 2:
        return await m.answer("Пример: /give @vasya 500")
    target = db.find_by_name(args[0])
    amount = parse_amount(args[1], m.from_user.id)
    if target is None:
        return await m.answer("Такой игрок ещё не пользовался ботом.")
    if target == m.from_user.id or not amount or amount <= 0:
        return await m.answer("Так нельзя 🙂")
    if not db.take(m.from_user.id, amount):
        return await m.answer("Не хватает денег.")
    db.add(target, amount)
    await say(m, f"✅ Переведено {fmt(amount)} игроку {html.escape(args[0])}",
              track(m.from_user.id, "give"), parse_mode="HTML")


# Перевод ответом на сообщение: «п 10000», «п 10к», «п все»
@dp.message(F.reply_to_message, F.text.regexp(r"(?i)^(п|перевод|дать|pay)\s+(\S+)$").as_("match"))
async def reply_transfer(m: Message, match):
    target = m.reply_to_message.from_user
    if target is None or target.is_bot:
        return await m.answer("Ботам переводить нельзя.")
    if target.id == m.from_user.id:
        return await m.answer("Самому себе нельзя 🙂")
    user(m)
    db.get_or_create(target.id, uname(target))
    amount = parse_amount(match.group(2), m.from_user.id)
    if not amount or amount <= 0:
        return await m.answer("Пример: ответь на сообщение человека текстом «п 10000»")
    if not db.take(m.from_user.id, amount):
        return await m.answer(f"Не хватает денег. Баланс: {fmt(db.balance(m.from_user.id))}")
    db.add(target.id, amount)
    await say(m, f"💸 {mention(m.from_user)} → {mention(target)}: {fmt(amount)}\n"
                 f"Твой баланс: {fmt(db.balance(m.from_user.id))}",
              track(m.from_user.id, "give"), parse_mode="HTML")


@dp.message(Command("quests", "q", "задания"))
async def cmd_quests(m: Message):
    user(m)
    day = today()
    state = db.quest_state(m.from_user.id, day)
    lines = []
    for q in games.daily_quests(m.from_user.id, day):
        prog, done = state.get(q["id"], (0, 0))
        mark = "✅" if done else "▫️"
        lines.append(f"{mark} {q['text']} — {min(prog, q['target'])}/{q['target']} · +{fmt(q['reward'])}")
    await m.answer(f"📜 <b>Задания на сегодня</b> (обновятся в 00:00 МСК)\n\n" + "\n".join(lines) +
                   f"\n\nЗа все три — ещё +{fmt(games.ALL_QUESTS_BONUS)}", parse_mode="HTML")


# ---- награды за топ дня (по чистому выигрышу, полночь по Москве) ----
DAILY_PRIZES = [500_000, 400_000, 300_000, 200_000, 100_000, 50_000, 40_000, 30_000, 20_000, 10_000]
DAILY_CONSOLATION = 1_000   # всем остальным, кто играл в этот день


async def pay_daily(bot: Bot):
    for day in db.daily_days_before(today()):
        rank = db.daily_rank(day)
        lines, medals = [], ["🥇", "🥈", "🥉"]
        winners = [r for r in rank if r[2] > 0][:len(DAILY_PRIZES)]
        won_ids = set()
        for i, (uid, name, net) in enumerate(winners):
            db.add(uid, DAILY_PRIZES[i])
            won_ids.add(uid)
            lines.append(f"{medals[i] if i < 3 else f'{i + 1}.'} {html.escape(str(name))} — "
                         f"+{fmt(net)} → награда {fmt(DAILY_PRIZES[i])}")
        others = [r[0] for r in rank if r[0] not in won_ids]
        for uid in others:
            db.add(uid, DAILY_CONSOLATION)
        db.daily_clear(day)
        if not rank:
            continue
        text = (f"🏆 <b>ИТОГИ ДНЯ {day}</b>\n{LINE}\n"
                + ("\n".join(lines) if lines else "Никто не вышел в плюс.")
                + f"\n\n🎁 Остальные игроки ({len(others)}) получили по {fmt(DAILY_CONSOLATION)}")
        for chat_id in db.all_chat_ids():
            try:
                await bot.send_message(chat_id, text, parse_mode="HTML")
            except Exception:
                pass


async def daily_loop(bot: Bot):
    while True:
        try:
            await pay_daily(bot)
        except Exception as e:
            print("Ошибка награды дня:", e)
        await asyncio.sleep(60)


@dp.message(Command("topday"))
async def cmd_topday(m: Message):
    rows = [r for r in db.daily_rank(today(), 10) if r[2] > 0]
    if not rows:
        return await m.answer("📅 Сегодня пока никто не в плюсе. Играй!")
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i] if i < 3 else f'{i + 1}.'} {html.escape(str(n))} — +{fmt(net)}"
             f"  (приз {fmt(DAILY_PRIZES[i])})" for i, (_, n, net) in enumerate(rows)]
    await m.answer("📅 <b>Топ дня</b> (награды в 00:00 МСК)\n" + "\n".join(lines), parse_mode="HTML")


@dp.message(Command("top"))
async def cmd_top(m: Message, command: CommandObject = None):
    if command and command.args and command.args.lower().startswith(("дн", "day")):
        return await cmd_topday(m)
    rows = db.top()
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i] if i < 3 else f'{i + 1}.'} {html.escape(str(name))} — {fmt(bal)}"
             for i, (name, bal) in enumerate(rows)]
    await m.answer("🏆 Топ богачей:\n" + "\n".join(lines), parse_mode="HTML")


# ============================ казна чата ===================================
@dp.message(Command("kazna", "казна"))
async def cmd_kazna(m: Message):
    if not is_group(m):
        return await m.answer(GROUP_ONLY)
    c = db.chat(m.chat.id)
    if c["reward"] > 0:
        rule = (f"за каждого приглашённого — {fmt(c['reward'])}" if c["every_n"] == 1
                else f"за каждые {c['every_n']} приглашённых — {fmt(c['reward'])}")
    else:
        rule = "награда не настроена (админ: /kazna_reward 10 10000)"
    top = db.top_inviters(m.chat.id)
    top_txt = "\n".join(f"{i + 1}. {html.escape(str(n))} — {cnt}" for i, (n, cnt) in enumerate(top)) or "пока никого"
    await m.answer(f"🏦 <b>Казна чата:</b> {fmt(c['treasury'])}\n"
                   f"🎁 Награда: {rule}\n\n"
                   f"👥 <b>Топ пригласивших:</b>\n{top_txt}\n\n"
                   f"Пополнить: /kazna_add 1000 · Твоя ссылка: /mylink",
                   parse_mode="HTML")


@dp.message(Command("kazna_add"))
async def cmd_kazna_add(m: Message, command: CommandObject):
    if not is_group(m):
        return await m.answer(GROUP_ONLY)
    user(m)
    amount = parse_amount((command.args or "").strip(), m.from_user.id)
    if not amount or amount <= 0:
        return await m.answer("Пример: /kazna_add 1000")
    if not db.take(m.from_user.id, amount):
        return await m.answer(f"Не хватает денег. Баланс: {fmt(db.balance(m.from_user.id))}")
    db.treasury_add(m.chat.id, amount)
    await m.answer(f"🏦 {mention(m.from_user)} пополнил казну на {fmt(amount)}.\n"
                   f"В казне: {fmt(db.chat(m.chat.id)['treasury'])}", parse_mode="HTML")


@dp.message(Command("kazna_reward"))
async def cmd_kazna_reward(m: Message, command: CommandObject, bot: Bot):
    if not is_group(m):
        return await m.answer(GROUP_ONLY)
    if not await is_admin(bot, m.chat.id, m.from_user.id):
        return await m.answer("Настраивать награду может только админ чата.")
    args = (command.args or "").split()
    if len(args) == 1:
        args = ["1", args[0]]
    if len(args) != 2 or not args[0].isdigit() or parse_amount(args[1], m.from_user.id) is None:
        return await m.answer("Пример: /kazna_reward 10 10000 — за каждые 10 приглашённых 10 000\n"
                              "или /kazna_reward 1000 — за каждого приглашённого 1 000\n"
                              "/kazna_reward 0 — выключить")
    every_n = max(1, int(args[0]))
    reward = parse_amount(args[1], m.from_user.id)
    db.set_reward(m.chat.id, every_n, reward)
    if reward == 0:
        return await m.answer("Награда за приглашения выключена.")
    await m.answer(f"✅ Теперь за каждые {every_n} приглашённых из казны платится {fmt(reward)}.")


@dp.message(Command("kazna_take"))
async def cmd_kazna_take(m: Message, command: CommandObject, bot: Bot):
    if not is_group(m):
        return await m.answer(GROUP_ONLY)
    member = await bot.get_chat_member(m.chat.id, m.from_user.id)
    if member.status != "creator":
        return await m.answer("Забирать из казны может только владелец чата.")
    user(m)
    raw = (command.args or "").strip()
    amount = db.chat(m.chat.id)["treasury"] if raw.lower() in ("все", "всё") else parse_amount(raw, 0)
    if not amount or not db.treasury_take(m.chat.id, amount):
        return await m.answer("В казне нет столько.")
    db.add(m.from_user.id, amount)
    await m.answer(f"🏦 Владелец забрал из казны {fmt(amount)}.")


OFFICIAL_CHATS = [
    ("💬", "Официальный чат", "@fans_chat_off", "Общение, игра в рулетку и новости бота."),
]


@dp.message(Command("chats", "чаты"))
async def cmd_chats(m: Message):
    blocks = [f"{i}. {ico} <b>{name}</b>\n{link}\n{desc}"
              for i, (ico, name, link, desc) in enumerate(OFFICIAL_CHATS, 1)]
    await m.answer("\n\n".join(blocks), parse_mode="HTML")


@dp.message(Command("mylink"))
async def cmd_mylink(m: Message, bot: Bot):
    if not is_group(m):
        return await cmd_myref(m, bot)
    user(m)
    link = db.get_ref_link(m.chat.id, m.from_user.id)
    if not link:
        try:
            inv = await bot.create_chat_invite_link(m.chat.id, name=f"ref_{m.from_user.id}")
        except Exception:
            return await m.answer("Не могу создать ссылку: сделайте бота админом с правом «Приглашать пользователей».")
        link = inv.invite_link
        db.save_ref_link(m.chat.id, m.from_user.id, link)
    await m.answer(f"🔗 {mention(m.from_user)}, твоя ссылка-приглашение:\n{link}\n"
                   f"Кто зайдёт по ней — засчитается тебе. Также засчитывается, если добавишь человека вручную.",
                   parse_mode="HTML")


@dp.message(Command("invites"))
async def cmd_invites(m: Message):
    if not is_group(m):
        return await m.answer(GROUP_ONLY)
    c = db.chat(m.chat.id)
    cnt = db.invite_count(m.chat.id, m.from_user.id)
    extra = ""
    if c["reward"] > 0 and c["every_n"] > 1:
        extra = f"\nДо следующей награды: {c['every_n'] - cnt % c['every_n']}"
    await m.answer(f"👥 Ты пригласил в этот чат: {cnt}{extra}")


async def credit_invite(bot: Bot, chat_id: int, inviter: User, invited: User):
    if invited.is_bot or inviter.is_bot or inviter.id == invited.id:
        return
    db.get_or_create(inviter.id, uname(inviter))
    cnt = db.add_invite(chat_id, inviter.id, invited.id)
    if cnt is None:          # этот человек уже был засчитан раньше
        return
    for note in track(inviter.id, "invite"):
        await bot.send_message(chat_id, f"{mention(inviter)}: {note}", parse_mode="HTML")
    c = db.chat(chat_id)
    if c["reward"] <= 0:
        return
    if cnt % c["every_n"]:
        left = c["every_n"] - cnt % c["every_n"]
        await bot.send_message(chat_id, f"👋 {mention(inviter)} пригласил {mention(invited)}. "
                                        f"Приглашений: {cnt}, до награды ещё {left}.", parse_mode="HTML")
        return
    if db.treasury_take(chat_id, c["reward"]):
        db.add(inviter.id, c["reward"])
        await bot.send_message(chat_id, f"🎉 {mention(inviter)} пригласил уже {cnt} чел. "
                                        f"и получает из казны {fmt(c['reward'])}!", parse_mode="HTML")
    else:
        await bot.send_message(chat_id, f"👋 {mention(inviter)} заработал награду {fmt(c['reward'])}, "
                                        f"но в казне не хватает денег 😢 Пополните: /kazna_add",
                               parse_mode="HTML")


# Вход в чат (нужно, чтобы бот был админом) — ловит и ссылки, и ручное добавление
@dp.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
async def on_join(event: ChatMemberUpdated, bot: Bot):
    invited = event.new_chat_member.user
    inviter = None
    if event.invite_link and (event.invite_link.name or "").startswith("ref_"):
        ref_id = int(event.invite_link.name[4:])
        inviter = (await bot.get_chat_member(event.chat.id, ref_id)).user
    elif event.from_user.id != invited.id:
        inviter = event.from_user
    if inviter:
        await credit_invite(bot, event.chat.id, inviter, invited)


# Запасной вариант, если бот не админ: сервисное сообщение «X добавил Y»
@dp.message(F.new_chat_members)
async def on_new_members(m: Message, bot: Bot):
    for invited in m.new_chat_members:
        if m.from_user.id != invited.id:
            await credit_invite(bot, m.chat.id, m.from_user, invited)


# ============================ владелец бота ================================
@dp.message(Command("give_money", "vydat"))
async def cmd_owner_give(m: Message, command: CommandObject):
    """Только для владельца:
       выдать 10кк            — себе
       выдать 10кк (ответом)  — тому, на чьё сообщение ответил
       выдать @ник 10кк       — игроку по нику"""
    if m.from_user.id not in OWNER_IDS:
        return
    user(m)
    args = (command.args or "").split()
    nick = next((a for a in args if a.startswith("@")), None)
    amount_raw = next((a for a in args if not a.startswith("@")), "")
    amount = parse_amount(amount_raw, 0)
    if not amount:
        return await m.answer("👑 <b>Выдача монет</b>\n"
                              "<code>выдать 10кк</code> — себе\n"
                              "<code>выдать 10кк</code> ответом на сообщение — тому человеку\n"
                              "<code>выдать @ник 10кк</code> — по нику", parse_mode="HTML")
    if nick:
        target_id = db.find_by_name(nick)
        if target_id is None:
            return await m.answer(f"Игрок {html.escape(nick)} ещё не пользовался ботом.")
        who = html.escape(nick)
    else:
        target = m.reply_to_message.from_user if m.reply_to_message else m.from_user
        db.get_or_create(target.id, uname(target))
        target_id, who = target.id, mention(target)
    db.add(target_id, amount)
    await m.answer(f"👑 Выдано {who}: <b>{fmt(amount)}</b>\nБаланс: {fmt(db.balance(target_id))}",
                   parse_mode="HTML")


@dp.message(Command("reset_all"))
async def cmd_reset_all(m: Message, command: CommandObject):
    """Только владелец: «обнулить все подтверждаю» — всем баланс 1000, статистика с нуля."""
    if m.from_user.id not in OWNER_IDS:
        return
    if (command.args or "").strip().lower() != "подтверждаю":
        return await m.answer("⚠️ Это обнулит <b>всех</b>: баланс станет "
                              f"{fmt(db.START_BALANCE if hasattr(db, 'START_BALANCE') else 1000)}, "
                              "статистика, казны и задания сотрутся.\n"
                              "Подтверди: <code>обнулить подтверждаю</code>", parse_mode="HTML")
    for r in list(rounds.values()):
        r.closed = True
        if r.task:
            r.task.cancel()
    rounds.clear()
    db.reset_all()
    await m.answer("♻️ Все игроки обнулены. Новая эпоха! 🎰")


@dp.message(Command("take_money"))
async def cmd_owner_take(m: Message, command: CommandObject):
    """Только для владельца:
       забрать 10к (ответом)   — забрать у того, на чьё сообщение ответил
       забрать @ник 10к        — у игрока по нику
       забрать @ник все        — обнулить баланс игрока"""
    if m.from_user.id not in OWNER_IDS:
        return
    args = (command.args or "").split()
    nick = next((a for a in args if a.startswith("@")), None)
    amount_raw = next((a for a in args if not a.startswith("@")), "").lower()
    if nick:
        target_id = db.find_by_name(nick)
        if target_id is None:
            return await m.answer(f"Игрок {html.escape(nick)} ещё не пользовался ботом.")
        who = html.escape(nick)
    elif m.reply_to_message and not m.reply_to_message.from_user.is_bot:
        target = m.reply_to_message.from_user
        db.get_or_create(target.id, uname(target))
        target_id, who = target.id, mention(target)
    else:
        target_id, who = None, None
    bal = db.balance(target_id) if target_id else 0
    amount = bal if amount_raw in ("все", "всё", "all") else parse_amount(amount_raw, 0)
    if not target_id or amount is None:
        return await m.answer("👑 <b>Забрать монеты</b>\n"
                              "<code>забрать 10к</code> ответом на сообщение — у того человека\n"
                              "<code>забрать @ник 10к</code> — по нику\n"
                              "<code>забрать @ник все</code> — обнулить баланс", parse_mode="HTML")
    amount = min(amount, bal)          # в минус не уводим
    db.take(target_id, amount)
    await m.answer(f"👑 Забрано у {who}: <b>{fmt(amount)}</b>\nБаланс: {fmt(db.balance(target_id))}",
                   parse_mode="HTML")


@dp.message(Command("cancel"))
async def cmd_cancel(m: Message):
    """Забрать свои ставки из текущего раунда, пока колесо не крутилось."""
    rnd = rounds.get(m.chat.id)
    mine = [x for x in rnd.bets if x.uid == m.from_user.id] if rnd else []
    if not mine:
        return await m.answer("У тебя нет ставок в текущем раунде.")
    rnd.bets = [x for x in rnd.bets if x.uid != m.from_user.id]
    total = sum(x.amount for x in mine)
    db.add(m.from_user.id, total)
    db.pending_remove_user(m.chat.id, m.from_user.id)
    if not rnd.bets:
        rnd.task.cancel()
        rnd.closed = True
        rounds.pop(m.chat.id, None)
    await m.answer(f"↩️ {mention(m.from_user)} забрал {len(mine)} ставок, вернул {fmt(total)}",
                   parse_mode="HTML")

# ============================ команды без слэша ============================
# «1000 1 2 3 4 4-5» — по 1000 на каждое: 1, 2, 3, 4 и диапазон 4-5
BET_RE = r"(?i)^(\d+[кk]*|все|всё)((?:\s+\S+)+)$"


# «все орел», «1000 решка» — монетка без слова «монетка». Стоит выше рулетки, чтобы та не перехватила.
COIN_RE = r"(?i)^(\d+[кk]*|все|всё)\s+(орел|орёл|решка)$"


@dp.message(F.text.regexp(COIN_RE).as_("match"))
async def text_coin(m: Message, match):
    await cmd_coin(m, CommandObject(prefix="", command="coin", args=f"{match.group(1)} {match.group(2)}"))


@dp.message(F.text.regexp(BET_RE).as_("match"))
async def text_bet(m: Message, match, bot: Bot):
    targets = match.group(2).split()
    valid = sum(1 for t in targets if games.parse_roulette_bet(t))
    if not games.parse_roulette_bet(targets[0]) or valid * 2 < len(targets):
        return   # похоже на обычное сообщение («1000 рублей вчера») — молчим
    args = []
    for t in targets:
        args += [match.group(1), t]
    await cmd_roulette(m, CommandObject(prefix="", command="r", args=" ".join(args)), bot)


async def kazna_text(m: Message, command: CommandObject, bot: Bot):
    """казна                 — показать
       казна 1000            — пополнить на 1000
       казна 1000 чел        — (админ) 1000 за каждого приглашённого
       казна 10000 10 чел    — (админ) 10 000 за каждые 10 приглашённых
       казна 0 чел           — (админ) выключить награду"""
    if not is_group(m):
        return await cmd_myref(m, bot)
    args = (command.args or "").split()
    if not args:
        return await cmd_kazna(m)
    if args[-1].lower().startswith("чел"):
        amount = args[0]
        every_n = args[1] if len(args) == 3 else "1"
        return await cmd_kazna_reward(m, CommandObject(prefix="", command="kazna_reward",
                                                       args=f"{every_n} {amount}"), bot)
    if len(args) == 1:
        return await cmd_kazna_add(m, command)
    await m.answer("Казна:\n• <code>казна</code> — посмотреть\n• <code>казна 1000</code> — пополнить\n"
                   "• <code>казна 1000 чел</code> — 1000 за каждого приглашённого\n"
                   "• <code>казна 10000 10 чел</code> — 10 000 за каждые 10", parse_mode="HTML")


TEXT_COMMANDS = {}


def text_alias(handler, *words):
    for w in words:
        TEXT_COMMANDS[w] = handler


def _register_aliases():
    text_alias(cmd_start, "помощь", "хелп", "меню", "help", "казино")
    text_alias(cmd_balance, "б", "баланс", "бал", "b")
    text_alias(cmd_profile, "профиль", "я", "стата", "статистика")
    text_alias(cmd_cancel, "отмена", "отменить")
    text_alias(cmd_log, "лог", "история")
    text_alias(cmd_bonus, "бонус")
    text_alias(cmd_work, "работа", "работать", "ворк")
    text_alias(cmd_quests, "задания", "квесты")
    text_alias(cmd_top, "топ")
    text_alias(cmd_go, "го", "go", "старт", "крути", "крутить")
    text_alias(cmd_bets, "ставки")
    text_alias(cmd_roulette, "рулетка", "р")
    text_alias(cmd_slots, "слоты", "слот")
    text_alias(cmd_coin, "монетка", "монета")
    text_alias(cmd_dice, "кости", "кубики")
    text_alias(kazna_text, "казна")
    text_alias(cmd_kazna_add, "пополнить")
    text_alias(cmd_mylink, "ссылка")
    text_alias(cmd_chats, "чаты", "чат")
    text_alias(cmd_commands, "команды")
    text_alias(cmd_games, "игры")
    text_alias(cmd_invites, "приглашения", "инвайты")
    text_alias(cmd_owner_give, "выдать")
    text_alias(cmd_owner_take, "забрать")
    text_alias(cmd_reset_all, "обнулить")
    text_alias(cmd_topday, "топдня", "итогидня")


def _norm(text: str) -> str:
    """Убирает эмодзи/знаки в начале («👤 Профиль» -> «Профиль»)."""
    return re.sub(r"^[^\w@]+", "", text or "").strip()


def _is_text_cmd(m: Message) -> bool:
    t = _norm(m.text)
    return bool(t) and t.split()[0].lower() in TEXT_COMMANDS


@dp.message(F.text, _is_text_cmd)
async def text_command(m: Message, bot: Bot):
    word, _, rest = _norm(m.text).partition(" ")
    handler = TEXT_COMMANDS[word.lower()]
    available = {"m": m, "bot": bot,
                 "command": CommandObject(prefix="", command=word, args=rest.strip() or None)}
    params = inspect.signature(handler).parameters
    await handler(**{k: v for k, v in available.items() if k in params})


# ============================ запуск =======================================
async def main():
    if not TOKEN:
        raise SystemExit("Нет токена: впиши его в config.py или задай BOT_TOKEN")
    refunded = db.refund_all_pending()
    if refunded:
        print(f"Возвращены ставки прерванных раундов: {refunded} игрокам")
    _register_aliases()
    db.cleanup_old_quests(today())
    bot = Bot(TOKEN)
    asyncio.create_task(daily_loop(bot))
    try:
        await bot.set_my_commands([
            BotCommand(command="help", description="📖 Меню и как играть"),
            BotCommand(command="balance", description="💰 Баланс"),
            BotCommand(command="profile", description="👤 Профиль"),
            BotCommand(command="bonus", description="🎁 Ежедневный бонус"),
            BotCommand(command="work", description="💼 Подработка"),
            BotCommand(command="quests", description="📜 Задания на сегодня"),
            BotCommand(command="log", description="📜 Что выпадало в рулетке"),
            BotCommand(command="top", description="🏆 Топ богачей"),
            BotCommand(command="topday", description="📅 Топ дня и награды"),
            BotCommand(command="kazna", description="🏦 Казна чата"),
            BotCommand(command="chats", description="💬 Официальные чаты"),
        ])
        await bot.set_my_short_description(
            "🎰 Рулетка, слоты и кости на виртуальные монеты. Играй с друзьями в чате!")
        await bot.set_my_description(
            "🎰 Казино-бот для чатов\n\n"
            "🎡 Общая рулетка 0–36: ставь на числа и диапазоны\n"
            "🎲 Слоты, монетка, кости\n"
            "📜 Ежедневные задания и бонусы\n"
            "🏦 Казна чата и награды за друзей\n\n"
            "🎁 Новичкам 1 000 монет. Монеты виртуальные, не покупаются и не выводятся.\n"
            "Добавь бота в чат и напиши «помощь».")
    except Exception as e:
        print("Не удалось обновить описание бота:", e)
    print("Бот запущен")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
