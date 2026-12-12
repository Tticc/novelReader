#!/usr/bin/env python3
"""
四六级每日单词学习与早晚 Web Push 调度模块（与书架模块解耦）。
- 独立 SQLite 数据库（vocab.db），记录学习递增序号 learn_seq (1, 2, 3...)
- 支持 CET-4 / CET-6 合并词库导入、随机抽新词与随机抽复习词
- 支持北京时间 (Asia/Shanghai) 早 08:00 / 晚 18:00 自动双推送及幂等防重
"""

from __future__ import annotations

import datetime as _dt
import gzip
import hashlib
import html
import json
import os
import re
import sqlite3
import threading
import time
try:
    from zoneinfo import ZoneInfo

    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    SHANGHAI_TZ = _dt.timezone(_dt.timedelta(hours=8), name="Asia/Shanghai")
DEFAULT_VOCAB_SEED_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "cet46_vocab.json.gz"
)
DAILY_SLOTS = (
    ("morning", 8, 0),
    ("evening", 18, 0),
)
SLOT_WINDOW_SECONDS = 30 * 60


def shanghai_now(ts: float | None = None) -> _dt.datetime:
    if ts is None:
        return _dt.datetime.now(SHANGHAI_TZ)
    return _dt.datetime.fromtimestamp(ts, tz=SHANGHAI_TZ)


class VocabStore:
    """线程安全的四六级词库与学习进度 SQLite 存储。"""

    def __init__(self, db_path: str, seed_path: str = DEFAULT_VOCAB_SEED_PATH):
        self.db_path = db_path
        self.seed_path = seed_path
        db_dir = os.path.dirname(os.path.abspath(db_path))
        if db_dir and db_path != ":memory:":
            os.makedirs(db_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        if seed_path and os.path.isfile(seed_path):
            self.seed_from_json_gz(seed_path)

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS words (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    word TEXT NOT NULL UNIQUE,
                    level TEXT NOT NULL DEFAULT 'CET4',
                    phonetic TEXT NOT NULL DEFAULT '',
                    usphone TEXT NOT NULL DEFAULT '',
                    ukphone TEXT NOT NULL DEFAULT '',
                    meanings_json TEXT NOT NULL DEFAULT '[]',
                    summary TEXT NOT NULL DEFAULT '',
                    example_en TEXT NOT NULL DEFAULT '',
                    example_zh TEXT NOT NULL DEFAULT '',
                    learn_seq INTEGER UNIQUE,
                    pushed_at INTEGER NOT NULL DEFAULT 0,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    last_reviewed_at INTEGER NOT NULL DEFAULT 0,
                    mastered INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_words_learn_seq
                    ON words(learn_seq);
                CREATE INDEX IF NOT EXISTS idx_words_review_pool
                    ON words(learn_seq, mastered);
                CREATE TABLE IF NOT EXISTS vocab_push_log (
                    push_date TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    new_word_id INTEGER,
                    review_word_id INTEGER,
                    sent_at INTEGER NOT NULL,
                    PRIMARY KEY (push_date, slot)
                );
                CREATE TABLE IF NOT EXISTS vocab_meta (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO vocab_meta (k, v) VALUES ('schedule_enabled', '1')"
            )
            self._conn.commit()

    def seed_from_json_gz(self, seed_path: str) -> int:
        with open(seed_path, "rb") as bf:
            seed_hash = hashlib.sha1(bf.read()).hexdigest()[:12]
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM words").fetchone()
            existing_count = int(row["c"]) if row else 0
            meta_row = self._conn.execute(
                "SELECT v FROM vocab_meta WHERE k = 'seed_hash'"
            ).fetchone()
            saved_hash = meta_row["v"] if meta_row else ""
            if existing_count > 0 and saved_hash == seed_hash:
                return 0
            with gzip.open(seed_path, "rt", encoding="utf-8") as gz:
                items = json.load(gz)
            if existing_count == 0:
                cnt = self._insert_items_locked(items)
            else:
                cnt = self._sync_items_locked(items)
            self._conn.execute(
                "INSERT OR REPLACE INTO vocab_meta (k, v) VALUES ('seed_hash', ?)",
                (seed_hash,),
            )
            self._conn.commit()
            return cnt

    def _sync_items_locked(self, items: list[dict]) -> int:
        """当词库升级时无损刷新释义/音标/例句，同时保留已学序号和掌握状态。"""
        self._insert_items_locked(items)
        updates = []
        for it in items or []:
            w = str(it.get("word") or "").strip()
            if not w:
                continue
            meanings = it.get("meanings")
            meanings_json = (
                meanings
                if isinstance(meanings, str)
                else json.dumps(meanings or [], ensure_ascii=False)
            )
            updates.append(
                (
                    str(it.get("level") or "CET4"),
                    str(it.get("phonetic") or ""),
                    str(it.get("usphone") or ""),
                    str(it.get("ukphone") or ""),
                    meanings_json,
                    str(it.get("summary") or ""),
                    str(it.get("example_en") or ""),
                    str(it.get("example_zh") or ""),
                    w,
                )
            )
        if updates:
            self._conn.executemany(
                """
                UPDATE words SET
                    level = ?, phonetic = ?, usphone = ?, ukphone = ?,
                    meanings_json = ?, summary = ?, example_en = ?, example_zh = ?
                WHERE word = ?
                """,
                updates,
            )
            self._conn.commit()
        return len(updates)

    def reset_progress(self) -> None:
        """清空全部学习顺序、复习次数、掌握标记与早晚推送历史记录。"""
        with self._lock:
            self._conn.execute(
                """
                UPDATE words SET
                    learn_seq = NULL,
                    pushed_at = 0,
                    review_count = 0,
                    last_reviewed_at = 0,
                    mastered = 0
                """
            )
            self._conn.execute("DELETE FROM vocab_push_log")
            self._conn.commit()

    def seed_items(self, items: list[dict]) -> int:
        with self._lock:
            return self._insert_items_locked(items)

    def _insert_items_locked(self, items: list[dict]) -> int:
        inserted = 0
        rows_to_insert = []
        for it in items or []:
            w = str(it.get("word") or "").strip()
            if not w:
                continue
            meanings = it.get("meanings")
            if isinstance(meanings, str):
                meanings_json = meanings
            else:
                meanings_json = json.dumps(meanings or [], ensure_ascii=False)
            rows_to_insert.append(
                (
                    w,
                    str(it.get("level") or "CET4"),
                    str(it.get("phonetic") or ""),
                    str(it.get("usphone") or ""),
                    str(it.get("ukphone") or ""),
                    meanings_json,
                    str(it.get("summary") or ""),
                    str(it.get("example_en") or ""),
                    str(it.get("example_zh") or ""),
                )
            )
        if not rows_to_insert:
            return 0
        self._conn.executemany(
            """
            INSERT OR IGNORE INTO words (
                word, level, phonetic, usphone, ukphone,
                meanings_json, summary, example_en, example_zh
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )
        inserted = self._conn.total_changes
        self._conn.commit()
        return inserted

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
        if not row:
            return None
        d = dict(row)
        try:
            d["meanings"] = json.loads(d.get("meanings_json") or "[]")
        except Exception:
            d["meanings"] = []
        d.pop("meanings_json", None)
        return d

    def is_schedule_enabled(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT v FROM vocab_meta WHERE k = 'schedule_enabled'"
            ).fetchone()
            return (row["v"] if row else "1") == "1"

    def set_schedule_enabled(self, enabled: bool) -> bool:
        val = "1" if enabled else "0"
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO vocab_meta (k, v) VALUES ('schedule_enabled', ?)",
                (val,),
            )
            self._conn.commit()
        return bool(enabled)

    def get_stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_words,
                    SUM(CASE WHEN learn_seq IS NOT NULL THEN 1 ELSE 0 END) AS learned_count,
                    SUM(CASE WHEN learn_seq IS NOT NULL AND mastered = 1 THEN 1 ELSE 0 END) AS mastered_count,
                    MAX(learn_seq) AS max_seq
                FROM words
                """
            ).fetchone()
            sched_row = self._conn.execute(
                "SELECT v FROM vocab_meta WHERE k = 'schedule_enabled'"
            ).fetchone()
            total = int((row["total_words"] if row else 0) or 0)
            learned = int((row["learned_count"] if row else 0) or 0)
            mastered = int((row["mastered_count"] if row else 0) or 0)
            return {
                "total_words": total,
                "learned_count": learned,
                "mastered_count": mastered,
                "unlearned_count": max(0, total - learned),
                "max_seq": int((row["max_seq"] if row else 0) or 0),
                "schedule_enabled": (sched_row["v"] if sched_row else "1") == "1",
            }

    def has_push_log(self, push_date: str, slot: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM vocab_push_log WHERE push_date = ? AND slot = ?",
                (push_date, slot),
            ).fetchone()
            return row is not None

    def list_recent_push_logs(self, limit: int = 10) -> list[dict]:
        lim = max(1, min(50, int(limit or 10)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    l.push_date, l.slot, l.sent_at,
                    wn.word AS new_word, wn.learn_seq AS new_seq,
                    wr.word AS review_word, wr.learn_seq AS review_seq
                FROM vocab_push_log l
                LEFT JOIN words wn ON wn.id = l.new_word_id
                LEFT JOIN words wr ON wr.id = l.review_word_id
                ORDER BY l.sent_at DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]

    def draw_new_word_only(self) -> dict | None:
        """单独抽取 1 个未学过的新词并记录递增学习序号 learn_seq。"""
        now = int(time.time())
        with self._lock:
            picked = self._conn.execute(
                "SELECT * FROM words WHERE learn_seq IS NULL ORDER BY RANDOM() LIMIT 1"
            ).fetchone()
            if not picked:
                return None
            max_row = self._conn.execute(
                "SELECT COALESCE(MAX(learn_seq), 0) AS m FROM words"
            ).fetchone()
            next_seq = int(max_row["m"]) + 1
            self._conn.execute(
                "UPDATE words SET learn_seq = ?, pushed_at = ? WHERE id = ?",
                (next_seq, now, picked["id"]),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM words WHERE id = ?", (picked["id"],)
            ).fetchone()
            return self._row_to_dict(updated)

    def draw_daily_pair(
        self,
        push_date: str = "",
        slot: str = "",
        force: bool = False,
    ) -> dict:
        """抽取 1 个随机新词 + 1 个随机历史未掌握复习词；若提供 push_date/slot 则幂等记录。"""
        now = int(time.time())
        with self._lock:
            if push_date and slot and not force:
                exists = self._conn.execute(
                    "SELECT 1 FROM vocab_push_log WHERE push_date = ? AND slot = ?",
                    (push_date, slot),
                ).fetchone()
                if exists:
                    return {"already_sent": True, "new_word": None, "review_word": None}

            # 1. 抽一个未学习新词
            new_row = self._conn.execute(
                "SELECT * FROM words WHERE learn_seq IS NULL ORDER BY RANDOM() LIMIT 1"
            ).fetchone()
            new_word = None
            new_id = None
            if new_row:
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(learn_seq), 0) AS m FROM words"
                ).fetchone()
                next_seq = int(max_row["m"]) + 1
                self._conn.execute(
                    "UPDATE words SET learn_seq = ?, pushed_at = ? WHERE id = ?",
                    (next_seq, now, new_row["id"]),
                )
                new_id = int(new_row["id"])
                new_word = self._row_to_dict(
                    self._conn.execute(
                        "SELECT * FROM words WHERE id = ?", (new_id,)
                    ).fetchone()
                )

            # 2. 从历史已学且未掌握的词（排除本次刚抽的新词）中纯随机抽 1 个复习词
            if new_id is not None:
                rev_row = self._conn.execute(
                    """
                    SELECT * FROM words
                    WHERE learn_seq IS NOT NULL AND mastered = 0 AND id != ?
                    ORDER BY RANDOM() LIMIT 1
                    """,
                    (new_id,),
                ).fetchone()
            else:
                rev_row = self._conn.execute(
                    """
                    SELECT * FROM words
                    WHERE learn_seq IS NOT NULL AND mastered = 0
                    ORDER BY RANDOM() LIMIT 1
                    """
                ).fetchone()

            review_word = None
            rev_id = None
            if rev_row:
                rev_id = int(rev_row["id"])
                self._conn.execute(
                    """
                    UPDATE words
                    SET review_count = review_count + 1, last_reviewed_at = ?
                    WHERE id = ?
                    """,
                    (now, rev_id),
                )
                review_word = self._row_to_dict(
                    self._conn.execute(
                        "SELECT * FROM words WHERE id = ?", (rev_id,)
                    ).fetchone()
                )

            if push_date and slot:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO vocab_push_log
                        (push_date, slot, new_word_id, review_word_id, sent_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (push_date, slot, new_id, rev_id, now),
                )

            self._conn.commit()
            return {
                "already_sent": False,
                "new_word": new_word,
                "review_word": review_word,
            }

    def get_word(
        self, seq: int | None = None, word_id: int | None = None, word: str = ""
    ) -> dict | None:
        with self._lock:
            row = None
            if seq is not None and seq > 0:
                row = self._conn.execute(
                    "SELECT * FROM words WHERE learn_seq = ?", (int(seq),)
                ).fetchone()
            elif word_id is not None and word_id > 0:
                row = self._conn.execute(
                    "SELECT * FROM words WHERE id = ?", (int(word_id),)
                ).fetchone()
            elif word:
                row = self._conn.execute(
                    "SELECT * FROM words WHERE lower(word) = lower(?)", (word.strip(),)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM words WHERE learn_seq IS NOT NULL ORDER BY learn_seq DESC LIMIT 1"
                ).fetchone()
            return self._row_to_dict(row)

    def set_mastered(self, word_id: int, mastered: bool) -> dict | None:
        val = 1 if mastered else 0
        with self._lock:
            cur = self._conn.execute(
                "UPDATE words SET mastered = ? WHERE id = ?", (val, int(word_id))
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM words WHERE id = ?", (int(word_id),)
            ).fetchone()
            return self._row_to_dict(row)

    def list_learned_words(
        self,
        page: int = 1,
        page_size: int = 10,
        desc: bool = False,
        query: str = "",
        mastered_filter: str = "all",
    ) -> dict:
        size = max(1, min(100, int(page_size or 10)))
        q = (query or "").strip()
        mf = (mastered_filter or "all").strip().lower()
        where = ["learn_seq IS NOT NULL"]
        params: list = []
        if mf == "mastered":
            where.append("mastered = 1")
        elif mf == "unmastered":
            where.append("mastered = 0")
        if q:
            like = f"%{q}%"
            where.append("(word LIKE ? OR summary LIKE ?)")
            params.extend([like, like])
        where_sql = " AND ".join(where)
        order_dir = "DESC" if desc else "ASC"

        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM words WHERE {where_sql}", params
                ).fetchone()[0]
            )
            total_pages = max(1, (total + size - 1) // size)
            cur_page = max(1, min(int(page or 1), total_pages))
            offset = (cur_page - 1) * size
            rows = self._conn.execute(
                f"""
                SELECT * FROM words
                WHERE {where_sql}
                ORDER BY learn_seq {order_dir}
                LIMIT ? OFFSET ?
                """,
                [*params, size, offset],
            ).fetchall()
            items = [self._row_to_dict(r) for r in rows]
        return {
            "items": items,
            "total": total,
            "page": cur_page,
            "page_size": size,
            "total_pages": total_pages,
            "desc": desc,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


TITLE_MAX_CHARS = 24
NOTIFY_SUMMARY_MAX_CHARS = 85


def _clip_summary_for_notify(summary: str, limit: int = NOTIFY_SUMMARY_MAX_CHARS) -> str:
    s = (summary or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    for sep in ("；", "，", ";", ","):
        idx = cut.rfind(sep)
        if idx >= limit // 2:
            return cut[:idx] + "…"
    return cut.rstrip() + "…"


def _primary_phonetic(phonetic: str) -> str:
    """提取第一条主音标并去除括号说明，保证通知单行展示简洁不截断。"""
    raw = (phonetic or "").strip().strip("/").strip()
    if not raw:
        return ""
    first = re.split(r"[;,]", raw)[0].strip()
    first = re.sub(r"\([^)]*\)", "", first).strip()
    return f"/{first}/" if first else ""


def format_new_word_notification(w: dict) -> dict:
    """构建新词推送内容：标题仅单词+读音，正文仅释义与例句，不含序号与级别前缀。"""
    seq = w.get("learn_seq") or 0
    short_ph = _primary_phonetic(w.get("phonetic") or "")
    combined = f"{w['word']} {short_ph}".strip() if short_ph else w["word"]
    summary_text = _clip_summary_for_notify(w.get("summary") or "")
    lines = []

    if short_ph and len(combined) <= TITLE_MAX_CHARS:
        title = combined
    else:
        title = w["word"]
        if short_ph:
            lines.append(short_ph)

    if summary_text:
        lines.append(summary_text)

    if w.get("example_en"):
        ex = f"例：{w['example_en']}"
        if w.get("example_zh"):
            ex += f"\n{w['example_zh']}"
        lines.append(ex)
    body = "\n".join(lines) or w["word"]
    word_id = w.get("id")
    bark_url = f"novelreader://vocab?id={word_id}" if word_id else f"novelreader://vocab?seq={seq}"
    return {
        "title": title,
        "body": body,
        "url": f"/vocab?seq={seq}",
        "bark_url": bark_url,
        "tag": f"vocab-new-{seq}",
    }


def format_review_word_notification(w: dict) -> dict:
    """构建复习词推送内容（严格只显示单词本身与读音，不剧透中文含义）。"""
    seq = w.get("learn_seq") or 0
    word_id = w.get("id")
    short_ph = _primary_phonetic(w.get("phonetic") or "")
    fallback_ph = (w.get("phonetic") or "").strip()
    bark_url = (
        f"novelreader://vocab?id={word_id}&mode=review"
        if word_id
        else f"novelreader://vocab?seq={seq}&mode=review"
    )
    return {
        "title": w["word"],
        "body": short_ph or fallback_ph or " ",
        "url": f"/vocab?seq={seq}&mode=review",
        "bark_url": bark_url,
        "tag": f"vocab-rev-{seq}",
    }


def dispatch_vocab_pair_push(
    vocab_store: VocabStore,
    bookshelf_store,
    push_manager,
    pair: dict,
    bark_notifier=None,
    enable_web_push: bool = False,
) -> dict:
    """将新词与复习词作为两条独立通知下发（默认仅走 Bark，不再向 PWA 发 Web Push）。"""
    results = {"new_word": pair.get("new_word"), "review_word": pair.get("review_word"), "push": []}
    web_supported = bool(enable_web_push and push_manager and push_manager.is_supported)
    web_has_subs = bool(
        web_supported and bookshelf_store is not None and bookshelf_store.count_push_subscriptions() > 0
    )
    bark_active = bool(bark_notifier and bark_notifier.is_active)

    if not web_supported and not bark_active:
        return {**results, "ok": False, "error": "Bark 推送未配置或已关闭（已禁用 PWA 推送）"}
    if not web_has_subs and not bark_active:
        return {**results, "ok": False, "error": "暂无已订阅设备且未配置 Bark 推送"}

    msgs = []
    if pair.get("new_word"):
        msgs.append(("new", format_new_word_notification(pair["new_word"])))
    if pair.get("review_word"):
        msgs.append(("review", format_review_word_notification(pair["review_word"])))

    if not msgs:
        return {**results, "ok": False, "error": "词库暂无可推送单词"}

    total_sent = 0
    for idx, (kind, msg) in enumerate(msgs):
        if idx > 0:
            time.sleep(0.25)
        web_res = None
        if web_has_subs:
            web_res = push_manager.send_to_subscriptions(
                bookshelf_store,
                title=msg["title"],
                body=msg["body"],
                url=msg["url"],
                tag=msg["tag"],
            )
            total_sent += int(web_res.get("sent") or 0)

        bark_res = None
        if bark_active:
            bark_res = bark_notifier.send(
                title=msg["title"],
                body=msg["body"],
                url=msg.get("bark_url") or "novelreader://vocab",
                group="四六级单词",
            )
            if bark_res.get("ok"):
                total_sent += 1

        entry = {"kind": kind, **msg}
        if web_res is not None:
            entry["result"] = web_res
        if bark_res is not None:
            entry["bark_result"] = bark_res
        results["push"].append(entry)

    results["ok"] = total_sent > 0
    results["sent_notifications"] = len(msgs)
    return results


class VocabScheduler:
    """北京时间早 08:00 / 晚 18:00 自动触发单词推送的后台线程。"""

    def __init__(
        self,
        vocab_store: VocabStore,
        bookshelf_store,
        push_manager,
        poll_interval: float = 20.0,
        bark_notifier=None,
        enable_web_push: bool = False,
    ):
        self.vocab_store = vocab_store
        self.bookshelf_store = bookshelf_store
        self.push_manager = push_manager
        self.bark_notifier = bark_notifier
        self.enable_web_push = bool(enable_web_push)
        self.poll_interval = max(1.0, float(poll_interval))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vocab-daily-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_and_run_once()
            except Exception:
                pass
            self._stop_event.wait(self.poll_interval)

    def check_and_run_once(self, now_dt: _dt.datetime | None = None) -> dict | None:
        if now_dt is None:
            now_dt = shanghai_now()
        elif now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=SHANGHAI_TZ)
        else:
            now_dt = now_dt.astimezone(SHANGHAI_TZ)

        if not self.vocab_store.is_schedule_enabled():
            return None
        has_web_push = bool(
            self.enable_web_push
            and self.push_manager
            and self.push_manager.is_supported
            and self.bookshelf_store.count_push_subscriptions() > 0
        )
        has_bark = bool(self.bark_notifier and self.bark_notifier.is_active)
        if not has_web_push and not has_bark:
            return None

        date_str = now_dt.strftime("%Y-%m-%d")
        matched_slot = None
        for slot_name, hour, minute in DAILY_SLOTS:
            target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
            diff = (now_dt - target).total_seconds()
            if 0 <= diff < SLOT_WINDOW_SECONDS:
                matched_slot = slot_name
                break

        if not matched_slot:
            return None

        with self._run_lock:
            if self.vocab_store.has_push_log(date_str, matched_slot):
                return None
            pair = self.vocab_store.draw_daily_pair(
                push_date=date_str, slot=matched_slot, force=False
            )
            if pair.get("already_sent"):
                return None
            return dispatch_vocab_pair_push(
                self.vocab_store,
                self.bookshelf_store,
                self.push_manager,
                pair,
                bark_notifier=self.bark_notifier,
                enable_web_push=self.enable_web_push,
            )


def render_vocab_html(
    vocab_store: VocabStore,
    base_theme_css: str,
    pwa_meta_common: str,
    pwa_theme_color_auto: str,
    offline_idb_script: str,
    pwa_standalone_nav_script: str,
    initial_seq: int | None = None,
    initial_mode: str = "",
) -> str:
    """渲染独立的 /vocab 四六级每日单词 PWA 页面。"""
    esc = html.escape
    stats = vocab_store.get_stats()
    current_word = vocab_store.get_word(seq=initial_seq) if initial_seq else vocab_store.get_word()
    initial_list = vocab_store.list_learned_words(page=1, page_size=10, desc=False)
    recent_logs = vocab_store.list_recent_push_logs(limit=6)

    init_payload = {
        "stats": stats,
        "current_word": current_word,
        "list_data": initial_list,
        "recent_logs": recent_logs,
        "review_mode": (initial_mode == "review"),
    }
    init_json = json.dumps(init_payload, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{pwa_meta_common}
<meta name="theme-color" id="ncr-theme-color" content="#f6f1e7">
{pwa_theme_color_auto}
<title>四六级每日单词 - Novel Clean Reader</title>
<style>
{base_theme_css}
  header {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }}
  .head-left {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
  h1 {{ font-size: 20px; margin: 0; }}
  .stat-pill {{
    font-size: 12px; padding: 3px 9px; border-radius: 999px;
    background: var(--btn); color: var(--muted); font-weight: 600;
  }}
  .word-card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 16px;
    padding: 18px 16px; margin-bottom: 14px; box-shadow: 0 2px 12px rgba(0,0,0,0.03);
  }}
  .word-meta {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }}
  .badges {{ display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }}
  .badge {{ font-size: 12px; padding: 2px 8px; border-radius: 6px; background: var(--btn); color: var(--muted); font-weight: 600; }}
  .badge.seq {{ background: var(--accent); color: #fff; }}
  .badge.mastered {{ background: rgba(34, 139, 82, 0.16); color: #1b6b3a; }}
  @media (prefers-color-scheme: dark) {{
    .badge.mastered {{ background: rgba(66, 185, 131, 0.2); color: #6ee7b7; }}
  }}
  .word-text {{ font-size: 32px; font-weight: 800; letter-spacing: 0.3px; margin: 2px 0 6px; word-break: break-word; }}
  .phonetic-row {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }}
  .phonetic-txt {{ font-size: 15px; color: var(--muted); font-family: "Lucida Sans Unicode", "Arial Unicode MS", -apple-system, sans-serif; }}
  .meaning-box {{ border-top: 1px solid var(--border); padding-top: 12px; margin-top: 8px; }}
  .meaning-item {{ font-size: 16px; line-height: 1.65; margin-bottom: 4px; }}
  .pos-tag {{ font-weight: 700; color: var(--accent); margin-right: 6px; }}
  .example-box {{
    margin-top: 12px; padding: 11px 12px; border-radius: 11px;
    background: var(--bg); border: 1px solid var(--border);
  }}
  .ex-en {{ font-size: 15px; line-height: 1.55; margin-bottom: 5px; font-weight: 500; }}
  .ex-zh {{ font-size: 14px; line-height: 1.5; color: var(--muted); }}
  .reveal-mask {{
    margin-top: 12px; padding: 20px 14px; border-radius: 12px; text-align: center;
    background: var(--bg); border: 1px dashed var(--border);
  }}
  .card-ops {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }}
  .panel {{
    background: var(--card); border: 1px solid var(--border); border-radius: 14px;
    padding: 14px 15px; margin-bottom: 14px;
  }}
  .panel-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }}
  .panel-title {{ font-size: 15px; font-weight: 700; }}
  .filter-row {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }}
  input[type="search"] {{
    flex: 1; min-width: 150px; height: 38px; padding: 0 11px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 14px;
  }}
  .word-list {{ display: flex; flex-direction: column; gap: 8px; }}
  .word-item {{
    border-radius: 11px; background: var(--bg);
    border: 1px solid var(--border); overflow: hidden;
  }}
  .word-item.expanded {{ border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }}
  .word-row {{
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 12px; background: transparent;
    border: none; cursor: pointer; text-align: left; width: 100%; color: var(--text);
  }}
  .wr-right {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
  .wr-arrow {{ font-size: 12px; color: var(--muted); transition: transform 0.16s ease; }}
  .word-item.expanded .wr-arrow {{ transform: rotate(90deg); color: var(--accent); }}
  .word-detail {{
    padding: 10px 12px 12px; border-top: 1px solid var(--border);
    background: var(--card);
  }}
  .wd-phone-row {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }}
  .wd-ops {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; margin-top: 10px; }}
  .wd-meta {{ font-size: 12px; color: var(--muted); }}
  .wr-main {{ min-width: 0; flex: 1; }}
  .wr-top {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
  .wr-seq {{ font-size: 12px; font-weight: 700; color: var(--accent); }}
  .wr-word {{ font-size: 16px; font-weight: 700; }}
  .wr-phone {{ font-size: 12px; color: var(--muted); }}
  .wr-sum {{ font-size: 13px; color: var(--muted); margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .pager {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-top: 12px; flex-wrap: wrap; }}
  .pager-info {{ font-size: 13px; color: var(--muted); }}
  .sched-info {{ font-size: 13px; color: var(--muted); line-height: 1.6; }}
  .vocab-toast {{
    margin-top: 10px; font-size: 12px; color: var(--muted); line-height: 1.5;
    padding: 8px 10px; border-radius: 9px; background: var(--bg); border: 1px solid var(--border);
    display: none; word-break: break-all;
  }}
  .vocab-toast.show {{ display: block; }}
  .empty-state {{ text-align: center; padding: 26px 14px; color: var(--muted); font-size: 14px; line-height: 1.7; }}
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="head-left">
        <a class="btn" href="/?home=1" data-go-home="1">← 书架</a>
        <h1>四六级单词</h1>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span class="stat-pill" id="v-stat-pill">已学 {stats['learned_count']} / {stats['total_words']}</span>
        <button type="button" class="btn" id="v-refresh-btn" title="刷新页面">↻</button>
      </div>
    </header>

    <section class="word-card" id="v-word-card">
      <div id="v-card-body"></div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="panel-title">学习顺序列表（1~10 分页）</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn" id="v-order-btn">正序 1→N</button>
          <button type="button" class="btn" id="v-filter-btn">全部</button>
        </div>
      </div>
      <form class="filter-row" id="v-search-form">
        <input type="search" id="v-search-input" placeholder="搜索已学单词或中文释义...">
        <button type="submit" class="btn">搜索</button>
      </form>
      <div class="word-list" id="v-word-list"></div>
      <div class="pager" id="v-pager">
        <button type="button" class="btn" id="v-prev-page">上一页</button>
        <span class="pager-info" id="v-page-info">第 1 / 1 页</span>
        <button type="button" class="btn" id="v-next-page">下一页</button>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="panel-title">早晚定时推送（北京时间 08:00 / 18:00）</div>
        <button type="button" class="btn" id="v-sched-toggle">{'定时：开启' if stats['schedule_enabled'] else '定时：关闭'}</button>
      </div>
      <div class="sched-info">
        每次准点下发 2 条独立通知：<strong>1 条新词</strong>（含音标、词性、释义与例句）+ <strong>1 条随机复习词</strong>（仅显示单词与音标）。
      </div>
      <div class="card-ops" style="margin-top:10px;padding-top:10px;">
        <button type="button" class="btn primary" id="v-push-now-btn">立即发一次早晚测试推送</button>
      </div>
      <div class="vocab-toast" id="v-push-log"></div>
    </section>
  </div>

<script>
window.__VOCAB_INIT__ = {init_json};
</script>
{offline_idb_script}
<script>
(function(){{
  var initData = window.__VOCAB_INIT__ || {{}};
  var state = {{
    stats: initData.stats || {{ total_words: 0, learned_count: 0, mastered_count: 0, schedule_enabled: true }},
    currentWord: initData.current_word || null,
    listData: initData.list_data || {{ items: [], total: 0, page: 1, page_size: 10, total_pages: 1 }},
    reviewMasked: !!initData.review_mode,
    expandedSeq: null,
    desc: false,
    filter: 'all',
    query: '',
    page: 1
  }};

  var elStatPill = document.getElementById('v-stat-pill');
  var elCardBody = document.getElementById('v-card-body');
  var elWordList = document.getElementById('v-word-list');
  var elPageInfo = document.getElementById('v-page-info');
  var elPrevPage = document.getElementById('v-prev-page');
  var elNextPage = document.getElementById('v-next-page');
  var elOrderBtn = document.getElementById('v-order-btn');
  var elFilterBtn = document.getElementById('v-filter-btn');
  var elSearchForm = document.getElementById('v-search-form');
  var elSearchInput = document.getElementById('v-search-input');
  var elSchedToggle = document.getElementById('v-sched-toggle');
  var elPushNowBtn = document.getElementById('v-push-now-btn');
  var elPushLog = document.getElementById('v-push-log');
  var elRefreshBtn = document.getElementById('v-refresh-btn');

  if (elRefreshBtn) {{
    elRefreshBtn.addEventListener('click', function() {{
      elRefreshBtn.disabled = true;
      elRefreshBtn.textContent = '...';
      if (window.NCR_OFFLINE && window.NCR_OFFLINE.forceRefreshPage) {{
        window.NCR_OFFLINE.forceRefreshPage();
      }} else {{
        window.location.reload();
      }}
    }});
  }}

  function esc(str) {{
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }}

  function showLog(msg) {{
    if (!elPushLog) return;
    if (!msg) {{
      elPushLog.classList.remove('show');
      elPushLog.textContent = '';
      return;
    }}
    elPushLog.textContent = msg;
    elPushLog.classList.add('show');
  }}

  function speakEnglish(text) {{
    if (!text || typeof window === 'undefined' || !('speechSynthesis' in window) || typeof window.SpeechSynthesisUtterance !== 'function') {{
      showLog('当前浏览器不支持 speechSynthesis 语音朗读');
      return;
    }}
    try {{
      window.speechSynthesis.cancel();
      var u = new window.SpeechSynthesisUtterance(text);
      u.lang = 'en-US';
      var voices = window.speechSynthesis.getVoices ? (window.speechSynthesis.getVoices() || []) : [];
      var enVoice = voices.find(function(v) {{ return /^en[-_](US|GB)/i.test(v.lang || ''); }}) ||
                    voices.find(function(v) {{ return /^en/i.test(v.lang || ''); }});
      if (enVoice) u.voice = enVoice;
      u.rate = 0.95;
      window.speechSynthesis.speak(u);
    }} catch (e) {{}}
  }}

  function renderStats() {{
    var st = state.stats || {{}};
    if (elStatPill) {{
      elStatPill.textContent = '已学 ' + (st.learned_count || 0) + ' / ' + (st.total_words || 0) + ' · 已掌握 ' + (st.mastered_count || 0);
    }}
    if (elSchedToggle) {{
      elSchedToggle.textContent = st.schedule_enabled ? '定时：开启' : '定时：关闭';
    }}
  }}

  function formatPhoneStr(w) {{
    var phoneParts = [];
    if (w.usphone) phoneParts.push('美 /' + w.usphone + '/');
    if (w.ukphone && w.ukphone !== w.usphone) phoneParts.push('英 /' + w.ukphone + '/');
    return phoneParts.length ? phoneParts.join(' · ') : (w.phonetic || '');
  }}

  function buildMeaningsAndExampleHtml(w) {{
    var meaningsHtml = '';
    if (Array.isArray(w.meanings) && w.meanings.length) {{
      meaningsHtml = w.meanings.map(function(m) {{
        var pos = m.pos ? '<span class="pos-tag">' + esc(m.pos) + '</span>' : '';
        return '<div class="meaning-item">' + pos + esc(m.cn || '') + '</div>';
      }}).join('');
    }} else if (w.summary) {{
      meaningsHtml = '<div class="meaning-item">' + esc(w.summary) + '</div>';
    }}
    var exampleHtml = '';
    if (w.example_en) {{
      exampleHtml = '<div class="example-box"><div class="ex-en">' + esc(w.example_en) + '</div>' +
        (w.example_zh ? '<div class="ex-zh">' + esc(w.example_zh) + '</div>' : '') + '</div>';
    }}
    return meaningsHtml + exampleHtml;
  }}

  function renderCard() {{
    var w = state.currentWord;
    if (!w) {{
      elCardBody.innerHTML =
        '<div class="empty-state">还没有推送记录。<br>你可以等待早 08:00 / 晚 18:00 自动推送，或点击下方「抽一个新词」立即开始学习。</div>' +
        '<div class="card-ops" style="justify-content:center;"><button type="button" class="btn primary" id="v-draw-btn">抽一个新词</button></div>';
      return;
    }}

    var phoneStr = formatPhoneStr(w);
    var detailInner = buildMeaningsAndExampleHtml(w);

    var bodySection = state.reviewMasked
      ? '<div class="reveal-mask"><div style="font-size:14px;color:var(--muted);margin-bottom:10px;">复习回忆模式：先想想它的词义与用法</div><button type="button" class="btn primary" id="v-reveal-btn">显示释义与例句</button></div>'
      : '<div class="meaning-box">' + detailInner + '</div>';

    elCardBody.innerHTML =
      '<div class="word-meta">' +
        '<div class="badges">' +
          '<span class="badge seq">#' + esc(w.learn_seq) + '</span>' +
          '<span class="badge">' + esc(w.level || 'CET4/6') + '</span>' +
          (w.mastered ? '<span class="badge mastered">✓ 已掌握</span>' : '') +
        '</div>' +
        '<button type="button" class="icon-btn" id="v-toggle-mask">' + (state.reviewMasked ? '关闭遮罩' : '复习遮罩') + '</button>' +
      '</div>' +
      '<div class="word-text">' + esc(w.word) + '</div>' +
      '<div class="phonetic-row">' +
        '<span class="phonetic-txt">' + esc(phoneStr) + '</span>' +
        '<button type="button" class="btn" id="v-speak-word">🔊 读单词</button>' +
        (w.example_en ? '<button type="button" class="btn ghost" id="v-speak-ex">🔊 读例句</button>' : '') +
      '</div>' +
      bodySection +
      '<div class="card-ops">' +
        '<button type="button" class="btn primary" id="v-draw-btn">抽下一个新词</button>' +
        '<button type="button" class="btn" id="v-master-btn">' + (w.mastered ? '取消已掌握' : '标记已掌握') + '</button>' +
      '</div>';
  }}

  function renderList() {{
    var ld = state.listData || {{ items: [], total: 0, page: 1, total_pages: 1 }};
    var items = ld.items || [];
    if (!items.length) {{
      elWordList.innerHTML = '<div class="empty-state">当前筛选下暂无已学单词。</div>';
    }} else {{
      elWordList.innerHTML = items.map(function(it) {{
        var isExpanded = state.expandedSeq === it.learn_seq;
        var cls = 'word-item' + (isExpanded ? ' expanded' : '');
        var badge = it.mastered ? '<span class="badge mastered">已掌握</span>' : '<span class="badge">' + esc(it.level || '') + '</span>';
        var detailHtml = '';
        if (isExpanded) {{
          var pStr = formatPhoneStr(it);
          detailHtml = '<div class="word-detail">' +
            '<div class="wd-phone-row">' +
              '<span class="phonetic-txt">' + esc(pStr) + '</span>' +
              '<button type="button" class="btn" data-list-speak="' + esc(it.learn_seq) + '">🔊 读单词</button>' +
              (it.example_en ? '<button type="button" class="btn ghost" data-list-speak-ex="' + esc(it.learn_seq) + '">🔊 读例句</button>' : '') +
            '</div>' +
            buildMeaningsAndExampleHtml(it) +
            '<div class="wd-ops">' +
              '<span class="wd-meta">已复习 ' + esc(it.review_count || 0) + ' 次</span>' +
              '<button type="button" class="btn" data-list-master="' + esc(it.id) + '" data-list-mastered="' + (it.mastered ? '1' : '0') + '">' +
                (it.mastered ? '取消已掌握' : '标记已掌握') +
              '</button>' +
            '</div>' +
          '</div>';
        }}
        return '<div class="' + cls + '">' +
          '<button type="button" class="word-row" data-word-seq="' + esc(it.learn_seq) + '" aria-expanded="' + (isExpanded ? 'true' : 'false') + '">' +
            '<div class="wr-main">' +
              '<div class="wr-top"><span class="wr-seq">#' + esc(it.learn_seq) + '</span><span class="wr-word">' + esc(it.word) + '</span><span class="wr-phone">' + esc(it.phonetic || '') + '</span></div>' +
              '<div class="wr-sum">' + esc(it.summary || '') + '</div>' +
            '</div>' +
            '<div class="wr-right">' + badge + '<span class="wr-arrow">▸</span></div>' +
          '</button>' +
          detailHtml +
        '</div>';
      }}).join('');
    }}
    var startIdx = ld.total > 0 ? ((ld.page - 1) * (ld.page_size || 10) + 1) : 0;
    var endIdx = ld.total > 0 ? Math.min(ld.total, startIdx + items.length - 1) : 0;
    elPageInfo.textContent = '第 ' + ld.page + ' / ' + ld.total_pages + ' 页（' + startIdx + '-' + endIdx + ' / 共 ' + ld.total + ' 词）';
    elPrevPage.disabled = ld.page <= 1;
    elNextPage.disabled = ld.page >= ld.total_pages;
    elOrderBtn.textContent = state.desc ? '倒序 N→1' : '正序 1→N';
    elFilterBtn.textContent = state.filter === 'unmastered' ? '未掌握' : (state.filter === 'mastered' ? '已掌握' : '全部');
  }}

  async function loadList(pageNum, syncLatestCard) {{
    state.page = pageNum || 1;
    var qs = new URLSearchParams({{
      page: String(state.page),
      size: '10',
      desc: state.desc ? '1' : '0',
      filter: state.filter,
      q: state.query
    }});
    try {{
      var r = await fetch('/api/vocab/list?' + qs.toString(), {{ cache: 'no-store' }});
      var res = await r.json();
      if (res && res.ok) {{
        state.listData = res.list_data;
        if (res.stats) state.stats = res.stats;
        if (state.stats && !state.stats.learned_count) {{
          state.currentWord = null;
          renderCard();
        }} else if (syncLatestCard && res.latest_word) {{
          state.currentWord = res.latest_word;
          renderCard();
        }}
        renderStats();
        renderList();
      }}
    }} catch (e) {{}}
  }}

  document.addEventListener('click', async function(e) {{
    var target = e.target;
    if (!target || !target.closest) return;

    if (target.closest('#v-reveal-btn')) {{
      state.reviewMasked = false;
      renderCard();
      return;
    }}
    if (target.closest('#v-toggle-mask')) {{
      state.reviewMasked = !state.reviewMasked;
      renderCard();
      return;
    }}
    if (target.closest('#v-speak-word') && state.currentWord) {{
      speakEnglish(state.currentWord.word);
      return;
    }}
    if (target.closest('#v-speak-ex') && state.currentWord && state.currentWord.example_en) {{
      speakEnglish(state.currentWord.example_en);
      return;
    }}
    if (target.closest('#v-draw-btn')) {{
      try {{
        var r = await fetch('/api/vocab/draw', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json' }}, body: '{{}}' }});
        var res = await r.json();
        if (res && res.ok && res.word) {{
          state.currentWord = res.word;
          state.reviewMasked = false;
          if (res.stats) state.stats = res.stats;
          if (window.history && window.history.replaceState) {{
            window.history.replaceState(null, '', '/vocab?seq=' + encodeURIComponent(res.word.learn_seq));
          }}
          renderStats();
          renderCard();
          loadList(state.desc ? 1 : Math.max(1, Math.ceil((state.stats.learned_count || 1) / 10)));
        }}
      }} catch (err) {{}}
      return;
    }}
    if (target.closest('#v-master-btn') && state.currentWord) {{
      try {{
        var r = await fetch('/api/vocab/master', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ id: state.currentWord.id, mastered: !state.currentWord.mastered }})
        }});
        var res = await r.json();
        if (res && res.ok && res.word) {{
          state.currentWord = res.word;
          if (res.stats) state.stats = res.stats;
          renderStats();
          renderCard();
          loadList(state.page);
        }}
      }} catch (err) {{}}
      return;
    }}
    var listSpeakBtn = target.closest('[data-list-speak]');
    if (listSpeakBtn) {{
      var sSeq = Number(listSpeakBtn.getAttribute('data-list-speak') || 0);
      var foundW = (state.listData.items || []).find(function(x) {{ return x.learn_seq === sSeq; }});
      if (foundW) speakEnglish(foundW.word);
      return;
    }}
    var listSpeakExBtn = target.closest('[data-list-speak-ex]');
    if (listSpeakExBtn) {{
      var exSeq = Number(listSpeakExBtn.getAttribute('data-list-speak-ex') || 0);
      var foundExW = (state.listData.items || []).find(function(x) {{ return x.learn_seq === exSeq; }});
      if (foundExW && foundExW.example_en) speakEnglish(foundExW.example_en);
      return;
    }}
    var listMasterBtn = target.closest('[data-list-master]');
    if (listMasterBtn) {{
      var mId = Number(listMasterBtn.getAttribute('data-list-master') || 0);
      var curMastered = listMasterBtn.getAttribute('data-list-mastered') === '1';
      if (mId > 0) {{
        try {{
          var rm = await fetch('/api/vocab/master', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ id: mId, mastered: !curMastered }})
          }});
          var rres = await rm.json();
          if (rres && rres.ok && rres.word) {{
            if (state.currentWord && state.currentWord.id === mId) {{
              state.currentWord = rres.word;
              renderCard();
            }}
            if (rres.stats) state.stats = rres.stats;
            renderStats();
            loadList(state.page);
          }}
        }} catch (err) {{}}
      }}
      return;
    }}
    var rowEl = target.closest('[data-word-seq]');
    if (rowEl) {{
      var seq = Number(rowEl.getAttribute('data-word-seq') || 0);
      if (seq > 0) {{
        state.expandedSeq = (state.expandedSeq === seq) ? null : seq;
        renderList();
      }}
      return;
    }}
  }});

  if (elOrderBtn) {{
    elOrderBtn.addEventListener('click', function() {{
      state.desc = !state.desc;
      loadList(1);
    }});
  }}
  if (elFilterBtn) {{
    elFilterBtn.addEventListener('click', function() {{
      var seq = ['all', 'unmastered', 'mastered'];
      state.filter = seq[(seq.indexOf(state.filter) + 1) % seq.length];
      loadList(1);
    }});
  }}
  if (elPrevPage) {{
    elPrevPage.addEventListener('click', function() {{
      if (state.page > 1) loadList(state.page - 1);
    }});
  }}
  if (elNextPage) {{
    elNextPage.addEventListener('click', function() {{
      if (state.page < (state.listData.total_pages || 1)) loadList(state.page + 1);
    }});
  }}
  if (elSearchForm) {{
    elSearchForm.addEventListener('submit', function(e) {{
      e.preventDefault();
      state.query = (elSearchInput && elSearchInput.value ? elSearchInput.value : '').trim();
      loadList(1);
    }});
  }}
  if (elSchedToggle) {{
    elSchedToggle.addEventListener('click', async function() {{
      try {{
        var r = await fetch('/api/vocab/schedule', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ enabled: !state.stats.schedule_enabled }})
        }});
        var res = await r.json();
        if (res && res.ok) {{
          state.stats.schedule_enabled = !!res.schedule_enabled;
          renderStats();
        }}
      }} catch (e) {{}}
    }});
  }}
  if (elPushNowBtn) {{
    elPushNowBtn.addEventListener('click', async function() {{
      showLog('正在抽取新词与复习词并下发 2 条通知...');
      try {{
        var r = await fetch('/api/vocab/push-now', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: '{{}}'
        }});
        var res = await r.json();
        if (res && res.ok) {{
          if (res.new_word) state.currentWord = res.new_word;
          state.reviewMasked = false;
          if (res.stats) state.stats = res.stats;
          renderStats();
          renderCard();
          loadList(state.page);
          var summary = [];
          if (res.new_word) summary.push('新词 #' + res.new_word.learn_seq + ' ' + res.new_word.word);
          if (res.review_word) summary.push('复习 #' + res.review_word.learn_seq + ' ' + res.review_word.word);
          showLog('已下发：' + summary.join(' + '));
        }} else {{
          showLog('发送失败：' + JSON.stringify(res));
        }}
      }} catch (e) {{
        showLog('请求异常：' + String(e));
      }}
    }});
  }}

  renderStats();
  renderCard();
  renderList();
  var initSeq = new URLSearchParams(window.location.search || '').get('seq');
  loadList(1, !initSeq);
  window.addEventListener('pageshow', function(e) {{
    if (e.persisted) loadList(state.page, !initSeq);
  }});
}})();
</script>
{pwa_standalone_nav_script}
</body>
</html>"""
