"""Игровая логика. Без Telegram — чистые функции, легко тестировать."""
import random
import re

# Криптостойкий генератор: исход нельзя предсказать или вычислить
_rng = random.SystemRandom()

RED = frozenset({1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36})
BLACK = frozenset(range(1, 37)) - RED
ALL = frozenset(range(0, 37))

# --- Рулетка 0-36 ---------------------------------------------------------
# Ставить можно на ЛЮБОЙ набор чисел. Выплата = 36 / (сколько чисел покрыто).
#   18        -> 1 число    -> x36  (1000 -> 36 000)
#   1-2, 0-1  -> 2 числа    -> x18
#   1-12      -> 12 чисел   -> x3
#   red, чет  -> 18 чисел   -> x2
#   18-36     -> 19 чисел   -> x1.89
#   1,5,7     -> 3 числа    -> x12
NAMED_BETS = {
    "red": RED, "красное": RED, "красный": RED, "к": RED,
    "black": BLACK, "черное": BLACK, "чёрное": BLACK, "черный": BLACK, "чёрный": BLACK, "ч": BLACK,
    "even": frozenset(range(2, 37, 2)), "чет": frozenset(range(2, 37, 2)), "чёт": frozenset(range(2, 37, 2)),
    "четное": frozenset(range(2, 37, 2)), "чётное": frozenset(range(2, 37, 2)),
    "odd": frozenset(range(1, 37, 2)), "нечет": frozenset(range(1, 37, 2)), "нечетное": frozenset(range(1, 37, 2)),
    "нечётное": frozenset(range(1, 37, 2)),
    "zero": frozenset({0}), "зеро": frozenset({0}),
}
LABELS = {RED: "🔴 красное", BLACK: "⚫ чёрное",
          frozenset(range(2, 37, 2)): "чёт", frozenset(range(1, 37, 2)): "нечет"}
MAX_COVER = 36  # нельзя покрыть все 37 чисел


def color_of(n: int) -> str:
    if n == 0:
        return "🟢"
    return "🔴" if n in RED else "⚫"


def parse_roulette_bet(raw: str):
    """'18' | '1-12' | '0-1' | '1,5,7' | 'red' | 'чет' -> (frozenset чисел, подпись) или None."""
    raw = raw.strip().lower()
    if raw in NAMED_BETS:
        nums = NAMED_BETS[raw]
        return nums, LABELS.get(nums, raw)
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", raw)
    if m:
        a, b = sorted((int(m[1]), int(m[2])))
        if b > 36:
            return None
        nums = frozenset(range(a, b + 1))
        label = f"{a}-{b}"
    elif re.fullmatch(r"\d{1,2}(,\d{1,2})*", raw):
        nums = frozenset(int(x) for x in raw.split(","))
        if max(nums) > 36:
            return None
        label = ",".join(str(x) for x in sorted(nums))
    else:
        return None
    if len(nums) > MAX_COVER:
        return None
    return nums, label


def roulette_multiplier(nums: frozenset) -> float:
    return 36 / len(nums)


def roulette_payout(amount: int, nums: frozenset, n: int) -> int:
    return int(amount * roulette_multiplier(nums)) if n in nums else 0


def mult_str(nums: frozenset) -> str:
    m = roulette_multiplier(nums)
    return f"x{m:g}" if m == int(m) else f"x{m:.2f}"


def spin(rng=_rng) -> int:
    return rng.randint(0, 36)


# --- Монетка --------------------------------------------------------------
COIN = {"орел": "heads", "орёл": "heads", "heads": "heads",
        "решка": "tails", "tails": "tails"}


def coinflip(choice: str, rng=_rng):
    side = rng.choice(["heads", "tails"])
    return side, (1.95 if COIN.get(choice.lower()) == side else 0)


# --- Слоты ----------------------------------------------------------------
SLOT_SYMBOLS = ["🍒", "🍋", "🍊", "🍇", "🔔", "💎", "7️⃣"]
SLOT_WEIGHTS = [30, 25, 20, 12, 7, 4, 2]
SLOT_TRIPLE = {"🍒": 3, "🍋": 5, "🍊": 8, "🍇": 12, "🔔": 20, "💎": 50, "7️⃣": 100}
SLOT_PAIR = 1.5  # два одинаковых; итоговый возврат ~95%


def slots(rng=_rng):
    reels = rng.choices(SLOT_SYMBOLS, weights=SLOT_WEIGHTS, k=3)
    a, b, c = reels
    if a == b == c:
        mult = SLOT_TRIPLE[a]
    elif a == b or b == c or a == c:
        mult = SLOT_PAIR
    else:
        mult = 0
    return reels, mult


# --- Кости: больше/меньше 7 на двух кубиках -------------------------------
def dice(choice: str, rng=_rng):
    """choice: больше (>7, x2.3), меньше (<7, x2.3), 7 (=7, x5)."""
    d1, d2 = rng.randint(1, 6), rng.randint(1, 6)
    s = d1 + d2
    choice = {"больше": "over", "меньше": "under", "7": "seven"}.get(choice.lower(), choice.lower())
    if (choice == "over" and s > 7) or (choice == "under" and s < 7):
        mult = 2.3
    elif choice == "seven" and s == 7:
        mult = 5
    else:
        mult = 0
    return (d1, d2), mult


# --- Работа ---------------------------------------------------------------
JOBS = [
    ("развёз пиццу", 150, 400),
    ("помыл машины", 200, 500),
    ("написал код на заказ", 300, 900),
    ("раздал листовки", 100, 300),
    ("починил соседу компьютер", 250, 700),
]


def work(rng=_rng):
    name, lo, hi = rng.choice(JOBS)
    return name, rng.randint(lo, hi)


# --- Ежедневные задания ---------------------------------------------------
# event — какое действие засчитывается, target — сколько нужно, reward — награда
QUESTS = [
    {"id": "roulette3", "text": "Сыграй 3 ставки в рулетке", "event": "roulette", "target": 3, "reward": 300},
    {"id": "rwin", "text": "Выиграй в рулетке", "event": "roulette_win", "target": 1, "reward": 400},
    {"id": "straight", "text": "Угадай точное число в рулетке", "event": "straight_win", "target": 1, "reward": 3000},
    {"id": "slots5", "text": "Крутани слоты 5 раз", "event": "slots", "target": 5, "reward": 250},
    {"id": "coin3", "text": "Сыграй в монетку 3 раза", "event": "coin", "target": 3, "reward": 200},
    {"id": "dice3", "text": "Брось кости 3 раза", "event": "dice", "target": 3, "reward": 200},
    {"id": "win5", "text": "Выиграй 5 раз в любых играх", "event": "win", "target": 5, "reward": 500},
    {"id": "wager5k", "text": "Поставь в сумме 5 000 🪙", "event": "wager", "target": 5000, "reward": 500},
    {"id": "work2", "text": "Поработай 2 раза (/work)", "event": "work", "target": 2, "reward": 300},
    {"id": "invite1", "text": "Пригласи 1 человека в чат", "event": "invite", "target": 1, "reward": 700},
    {"id": "give1", "text": "Переведи кому-нибудь монеты", "event": "give", "target": 1, "reward": 150},
    {"id": "bonus1", "text": "Забери ежедневный бонус", "event": "bonus", "target": 1, "reward": 100},
]
QUESTS_PER_DAY = 3
ALL_QUESTS_BONUS = 1000


def daily_quests(uid: int, day: str) -> list[dict]:
    """У каждого игрока свои 3 задания на день, одинаковые в течение дня."""
    return random.Random(f"{uid}:{day}").sample(QUESTS, QUESTS_PER_DAY)
