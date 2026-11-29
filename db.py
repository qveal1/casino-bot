"""SQLite-хранилище. Только стандартная библиотека."""
import sqlite3
import time

START_BALANCE = 1000
CAP = 9 * 10 ** 18   # предел числа в SQLite — балансы выше не растут

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT,
    balance INTEGER NOT NULL,
    last_bonus REAL DEFAULT 0,
    last_work REAL DEFAULT 0,
    games INTEGER DEFAULT 0,
    won INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY,
    treasury INTEGER NOT NULL DEFAULT 0,
    every_n INTEGER NOT NULL DEFAULT 1,   -- раз в сколько приглашений платить
    reward INTEGER NOT NULL DEFAULT 0     -- сколько платить
);
CREATE TABLE IF NOT EXISTS invites (
    chat_id INTEGER, inviter INTEGER, invited INTEGER, ts REAL,
    PRIMARY KEY (chat_id, invited)        -- один человек засчитывается в чате один раз
);
CREATE TABLE IF NOT EXISTS ref_links (
    chat_id INTEGER, uid INTEGER, link TEXT,
    PRIMARY KEY (chat_id, uid)
);
CREATE TABLE IF NOT EXISTS quests (
    uid INTEGER, day TEXT, qid TEXT, progress INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
    PRIMARY KEY (uid, day, qid)
);
CREATE TABLE IF NOT EXISTS history (       -- что выпадало в рулетке каждого чата
    chat_id INTEGER, n INTEGER, ts REAL
);
CREATE TABLE IF NOT EXISTS media (          -- file_id загруженных анимаций, чтобы не грузить их заново
    key TEXT PRIMARY KEY, file_id TEXT
);
CREATE TABLE IF NOT EXISTS daily (         -- чистый выигрыш игрока за игровой день
    day TEXT, uid INTEGER, net INTEGER DEFAULT 0, PRIMARY KEY (day, uid)
);
CREATE TABLE IF NOT EXISTS referrals (     -- личные приглашения по ссылке бота
    invited INTEGER PRIMARY KEY, inviter INTEGER, ts REAL
);
CREATE TABLE IF NOT EXISTS pending_bets (   -- ставки текущего раунда (на случай перезапуска)
    chat_id INTEGER, uid INTEGER, amount INTEGER
);
"""

USER_FIELDS = {"last_bonus", "last_work"}


class DB:
    def __init__(self, path="casino.db"):
        self.unlimited: set[int] = set()   # у этих игроков деньги не кончаются
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def _q(self, sql, args=()):
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur

    # --- пользователи ---
    def get_or_create(self, uid: int, name: str) -> dict:
        self._q("INSERT OR IGNORE INTO users (id, name, balance) VALUES (?,?,?)",
                (uid, name, START_BALANCE))
        self._q("UPDATE users SET name=? WHERE id=?", (name, uid))
        cur = self.conn.execute("SELECT * FROM users WHERE id=?", (uid,))
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, cur.fetchone()))

    def balance(self, uid: int) -> int:
        return self.conn.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]

    def add(self, uid: int, amount: int):
        self._q("UPDATE users SET balance=MIN(balance+?, ?) WHERE id=?", (amount, CAP, uid))

    def take(self, uid: int, amount: int) -> bool:
        """Атомарно списать, если хватает денег."""
        if uid in self.unlimited:
            return True
        return self._q("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
                       (amount, uid, amount)).rowcount == 1

    def record_game(self, uid: int, payout: int):
        self._q("UPDATE users SET games=games+1, won=MIN(won+?, ?) WHERE id=?", (payout, CAP, uid))

    def cooldown_left(self, uid: int, field: str, seconds: int) -> int:
        assert field in USER_FIELDS
        last = self.conn.execute(f"SELECT {field} FROM users WHERE id=?", (uid,)).fetchone()[0]
        return max(0, int(last + seconds - time.time()))

    def touch(self, uid: int, field: str):
        assert field in USER_FIELDS
        self._q(f"UPDATE users SET {field}=? WHERE id=?", (time.time(), uid))

    def top(self, n=10):
        hidden = tuple(self.unlimited) or (0,)
        marks = ",".join("?" * len(hidden))
        return self.conn.execute(
            f"SELECT name, balance FROM users WHERE id NOT IN ({marks}) ORDER BY balance DESC LIMIT ?",
            (*hidden, n)).fetchall()

    def find_by_name(self, name: str):
        row = self.conn.execute("SELECT id FROM users WHERE lower(name)=lower(?)",
                                (name.lstrip("@"),)).fetchone()
        return row[0] if row else None

    # --- чаты и казна ---
    def chat(self, chat_id: int) -> dict:
        self._q("INSERT OR IGNORE INTO chats (id) VALUES (?)", (chat_id,))
        cur = self.conn.execute("SELECT * FROM chats WHERE id=?", (chat_id,))
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, cur.fetchone()))

    def treasury_add(self, chat_id: int, amount: int):
        self.chat(chat_id)
        self._q("UPDATE chats SET treasury=MIN(treasury+?, ?) WHERE id=?", (amount, CAP, chat_id))

    def treasury_take(self, chat_id: int, amount: int) -> bool:
        return self._q("UPDATE chats SET treasury=treasury-? WHERE id=? AND treasury>=?",
                       (amount, chat_id, amount)).rowcount == 1

    def set_reward(self, chat_id: int, every_n: int, reward: int):
        self.chat(chat_id)
        self._q("UPDATE chats SET every_n=?, reward=? WHERE id=?", (every_n, reward, chat_id))

    # --- приглашения ---
    def add_invite(self, chat_id: int, inviter: int, invited: int):
        """Возвращает новое число приглашений пригласившего или None, если этот человек уже засчитан."""
        cur = self._q("INSERT OR IGNORE INTO invites VALUES (?,?,?,?)",
                      (chat_id, inviter, invited, time.time()))
        if cur.rowcount == 0:
            return None
        return self.invite_count(chat_id, inviter)

    def invite_count(self, chat_id: int, uid: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM invites WHERE chat_id=? AND inviter=?",
                                 (chat_id, uid)).fetchone()[0]

    def top_inviters(self, chat_id: int, n=10):
        return self.conn.execute(
            """SELECT COALESCE(u.name, i.inviter), COUNT(*) c FROM invites i
               LEFT JOIN users u ON u.id=i.inviter WHERE i.chat_id=?
               GROUP BY i.inviter ORDER BY c DESC LIMIT ?""", (chat_id, n)).fetchall()

    def get_ref_link(self, chat_id: int, uid: int):
        row = self.conn.execute("SELECT link FROM ref_links WHERE chat_id=? AND uid=?",
                                (chat_id, uid)).fetchone()
        return row[0] if row else None

    def save_ref_link(self, chat_id: int, uid: int, link: str):
        self._q("INSERT OR REPLACE INTO ref_links VALUES (?,?,?)", (chat_id, uid, link))

    # --- ставки раунда ---
    def pending_add(self, chat_id: int, uid: int, amount: int):
        self._q("INSERT INTO pending_bets VALUES (?,?,?)", (chat_id, uid, amount))

    def pending_remove_user(self, chat_id: int, uid: int):
        self._q("DELETE FROM pending_bets WHERE chat_id=? AND uid=?", (chat_id, uid))

    def pending_clear(self, chat_id: int):
        self._q("DELETE FROM pending_bets WHERE chat_id=?", (chat_id,))

    def refund_all_pending(self) -> int:
        """При старте бота вернуть деньги за раунды, прерванные перезапуском."""
        rows = self.conn.execute("SELECT uid, SUM(amount) FROM pending_bets GROUP BY uid").fetchall()
        for uid, s in rows:
            self.conn.execute("UPDATE users SET balance=balance+? WHERE id=?", (s, uid))
        self.conn.execute("DELETE FROM pending_bets")
        self.conn.commit()
        return len(rows)

    # --- ежедневные задания ---
    def quest_add(self, uid: int, day: str, qid: str, delta: int, target: int) -> bool:
        """Прибавить прогресс. True — если задание только что выполнено."""
        self._q("INSERT OR IGNORE INTO quests (uid, day, qid) VALUES (?,?,?)", (uid, day, qid))
        self._q("UPDATE quests SET progress=MIN(progress+?, ?) WHERE uid=? AND day=? AND qid=? AND done=0",
                (delta, target, uid, day, qid))
        return self._q("UPDATE quests SET done=1 WHERE uid=? AND day=? AND qid=? AND done=0 AND progress>=?",
                       (uid, day, qid, target)).rowcount == 1

    def quest_state(self, uid: int, day: str) -> dict:
        rows = self.conn.execute("SELECT qid, progress, done FROM quests WHERE uid=? AND day=?",
                                 (uid, day)).fetchall()
        return {q: (p, d) for q, p, d in rows}

    def cleanup_old_quests(self, today: str):
        self._q("DELETE FROM quests WHERE day<?", (today,))

    # --- история рулетки ---
    def history_add(self, chat_id: int, n: int):
        self._q("INSERT INTO history VALUES (?,?,?)", (chat_id, n, time.time()))
        self._q("""DELETE FROM history WHERE chat_id=? AND rowid NOT IN
                   (SELECT rowid FROM history WHERE chat_id=? ORDER BY rowid DESC LIMIT 100)""",
                (chat_id, chat_id))

    def history(self, chat_id: int, n=20) -> list[int]:
        rows = self.conn.execute("SELECT n FROM history WHERE chat_id=? ORDER BY rowid DESC LIMIT ?",
                                 (chat_id, n)).fetchall()
        return [r[0] for r in rows]

    # --- кэш медиа ---
    def media_get(self, key: str):
        row = self.conn.execute("SELECT file_id FROM media WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def media_set(self, key: str, file_id: str):
        self._q("INSERT OR REPLACE INTO media VALUES (?,?)", (key, file_id))

    # --- топ дня ---
    def daily_add(self, day: str, uid: int, delta: int):
        self._q("INSERT OR IGNORE INTO daily (day, uid, net) VALUES (?,?,0)", (day, uid))
        self._q("UPDATE daily SET net=net+? WHERE day=? AND uid=?", (delta, day, uid))

    def daily_rank(self, day: str, n: int = 1000):
        return self.conn.execute(
            "SELECT d.uid, u.name, d.net FROM daily d JOIN users u ON u.id=d.uid "
            "WHERE d.day=? ORDER BY d.net DESC LIMIT ?", (day, n)).fetchall()

    def daily_days_before(self, day: str) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT day FROM daily WHERE day<? ORDER BY day", (day,))]

    def daily_clear(self, day: str):
        self._q("DELETE FROM daily WHERE day=?", (day,))

    def all_chat_ids(self) -> list[int]:
        ids = {r[0] for r in self.conn.execute("SELECT DISTINCT chat_id FROM history")}
        ids |= {r[0] for r in self.conn.execute("SELECT id FROM chats")}
        return [i for i in ids if i < 0]

    # --- полный сброс ---
    def reset_all(self):
        self._q("UPDATE users SET balance=?, games=0, won=0, last_bonus=0, last_work=0", (START_BALANCE,))
        for t in ("daily", "quests", "pending_bets"):
            self._q(f"DELETE FROM {t}")
        self._q("UPDATE chats SET treasury=0")

    # --- личные рефералы (ссылка бота в лс) ---
    def user_exists(self, uid: int) -> bool:
        return self.conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is not None

    def ref_add(self, invited: int, inviter: int) -> bool:
        cur = self._q("INSERT OR IGNORE INTO referrals VALUES (?,?,?)", (invited, inviter, time.time()))
        return cur.rowcount == 1

    def ref_count(self, inviter: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM referrals WHERE inviter=?", (inviter,)).fetchone()[0]
