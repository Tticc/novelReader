#!/usr/bin/env python3
"""
小说净读器 - VPS 轻量书架与多章离线缓存服务
仅依赖 Python 标准库（http.server + sqlite3），默认监听 Tailscale 内网地址 100.73.31.5:8090。
"""

import argparse
import base64
import gzip
import html
import json
import math
import os
import re
import sqlite3
import struct
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_HOST = os.environ.get("NCR_HOST", "100.73.31.5")
DEFAULT_PORT = int(os.environ.get("NCR_PORT", "8090"))
DEFAULT_DB = os.environ.get("NCR_DB", "/opt/novel-reader/bookshelf.db")
DEFAULT_SCRIPT_PATH = os.environ.get(
    "NCR_SCRIPT_PATH", "/opt/novel-reader/novel-clean-reader.user.js"
)


_CF_QUERY_PARAMS = {
    "__cf_chl_rt_tk",
    "__cf_chl_f_tk",
    "__cf_chl_jschl_tk__",
    "__cf_chl_captcha_tk__",
    "__cf_chl_managed_tk__",
    "__cf_chl_tk",
}


def canonicalize_chapter_url(url: str) -> str:
    """剥离 Cloudflare 临时验证参数与 Google 插屏锚点，防止生成重复分身章节。"""
    s = (url or "").strip()
    if not s:
        return ""
    try:
        parsed = urllib.parse.urlparse(s)
        if parsed.query:
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            kept = [(k, v) for (k, v) in pairs if k not in _CF_QUERY_PARAMS]
            new_query = urllib.parse.urlencode(kept, doseq=True)
        else:
            new_query = ""
        frag = "" if parsed.fragment.lower().startswith("google_vignette") else parsed.fragment
        return urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, frag)
        )
    except Exception:
        return s


def is_safe_http_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def _parse_cn_number(s: str) -> int | None:
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    sec = 0
    num = 0
    matched = False
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            matched = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            matched = True
            if unit == 10000:
                sec = (sec + num) * unit
                total += sec
                sec = 0
                num = 0
            else:
                if num == 0 and unit == 10:
                    num = 1
                sec += num * unit
                num = 0
        else:
            return None
    if not matched:
        return None
    return total + sec + num


def extract_chapter_number(title: str) -> float:
    t = (title or "").strip()
    m = re.search(r"第\s*([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*[章回节话卷课]", t)
    if m:
        val = _parse_cn_number(m.group(1))
        if val is not None:
            return float(val)
    m2 = re.match(r"^\s*([0-9]+)(?:[\.、\s：:-]|$)", t)
    if m2:
        return float(int(m2.group(1)))
    if re.search(
        r"(?:^|[\s（(\[【])(?:序)(?:$|[\s）)\]】])|(?:代自序|自序|序言|序章|序论|前言|引言|引子|楔子|导言|凡例|内容简介|内容提要)",
        t,
    ):
        return 0.0
    return float("inf")


class BookshelfStore:
    """线程安全的 SQLite 书架与多章节离线缓存存储。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        db_dir = os.path.dirname(os.path.abspath(db_path))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS books (
                    book_key TEXT PRIMARY KEY,
                    book_title TEXT NOT NULL,
                    site_name TEXT NOT NULL DEFAULT '',
                    chapter_title TEXT NOT NULL DEFAULT '',
                    chapter_url TEXT NOT NULL,
                    catalog_url TEXT NOT NULL DEFAULT '',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cached_chapters (
                    chapter_url TEXT PRIMARY KEY,
                    book_key TEXT NOT NULL,
                    book_title TEXT NOT NULL,
                    chapter_title TEXT NOT NULL,
                    content_text TEXT NOT NULL,
                    cached_at INTEGER NOT NULL,
                    prev_url TEXT NOT NULL DEFAULT '',
                    next_url TEXT NOT NULL DEFAULT '',
                    seq INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_books_updated
                    ON books(pinned DESC, updated_at DESC);
                """
            )
            # 兼容迁移老版本数据库的 cached_chapters 字段
            cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(cached_chapters)").fetchall()
            }
            if "prev_url" not in cols:
                self._conn.execute(
                    "ALTER TABLE cached_chapters ADD COLUMN prev_url TEXT NOT NULL DEFAULT ''"
                )
            if "next_url" not in cols:
                self._conn.execute(
                    "ALTER TABLE cached_chapters ADD COLUMN next_url TEXT NOT NULL DEFAULT ''"
                )
            if "seq" not in cols:
                self._conn.execute(
                    "ALTER TABLE cached_chapters ADD COLUMN seq INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cached_book_seq ON cached_chapters(book_key, seq ASC, cached_at ASC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cached_book_next ON cached_chapters(book_key, next_url)"
            )
            book_keys = [
                r[0]
                for r in self._conn.execute(
                    "SELECT DISTINCT book_key FROM cached_chapters"
                ).fetchall()
            ]
            for bk in book_keys:
                self._resequence_book_locked(bk)
            self._conn.commit()

    def _resequence_book_locked(self, book_key: str) -> None:
        rows = self._conn.execute(
            """
            SELECT chapter_url, chapter_title, prev_url, next_url, seq, cached_at
            FROM cached_chapters
            WHERE book_key = ?
            ORDER BY seq ASC, cached_at ASC
            """,
            (book_key,),
        ).fetchall()
        if len(rows) <= 1:
            return

        by_url = {r["chapter_url"]: dict(r) for r in rows}
        next_map = {}
        in_degree = {u: 0 for u in by_url}

        for u, r in by_url.items():
            nxt = r.get("next_url") or ""
            if nxt and nxt in by_url and nxt != u:
                if u not in next_map:
                    next_map[u] = nxt
                    in_degree[nxt] += 1
            prv = r.get("prev_url") or ""
            if prv and prv in by_url and prv != u:
                if prv not in next_map:
                    next_map[prv] = u
                    in_degree[u] += 1

        # 找出所有链头（入度为 0 的节点），按章节号优先、其次原有 seq/cached_at 排序
        roots = [u for u, deg in in_degree.items() if deg == 0]
        roots.sort(
            key=lambda u: (
                extract_chapter_number(by_url[u]["chapter_title"]),
                by_url[u]["seq"],
                by_url[u]["cached_at"],
            )
        )

        ordered = []
        visited = set()

        def walk_chain(start_u):
            cur = start_u
            while cur and cur not in visited:
                visited.add(cur)
                ordered.append(cur)
                cur = next_map.get(cur)

        for r_u in roots:
            walk_chain(r_u)

        # 兜底处理极端环形引用
        if len(ordered) < len(by_url):
            rest = [u for u in by_url if u not in visited]
            rest.sort(
                key=lambda u: (
                    extract_chapter_number(by_url[u]["chapter_title"]),
                    by_url[u]["seq"],
                    by_url[u]["cached_at"],
                )
            )
            for u in rest:
                walk_chain(u)

        for new_seq, u in enumerate(ordered, start=1):
            if by_url[u]["seq"] != new_seq:
                self._conn.execute(
                    "UPDATE cached_chapters SET seq = ? WHERE chapter_url = ?",
                    (new_seq, u),
                )

    def upsert_progress(
        self,
        book_title: str,
        chapter_title: str,
        chapter_url: str,
        site_name: str = "",
        catalog_url: str = "",
        book_key: str = "",
        content_text: str = "",
        prev_url: str = "",
        next_url: str = "",
        cache_only: bool = False,
    ) -> dict:
        if not is_safe_http_url(chapter_url):
            raise ValueError("invalid chapter_url")
        safe_url = canonicalize_chapter_url(chapter_url)
        safe_catalog = canonicalize_chapter_url(catalog_url) if is_safe_http_url(catalog_url) else ""
        safe_prev = canonicalize_chapter_url(prev_url) if is_safe_http_url(prev_url) else ""
        safe_next = canonicalize_chapter_url(next_url) if is_safe_http_url(next_url) else ""
        clean_book = (book_title or "").strip() or "未命名书籍"
        clean_ch = (chapter_title or "").strip() or safe_url
        clean_site = (site_name or "").strip()
        parsed = urllib.parse.urlparse(safe_url)
        key = (
            (book_key or "").strip()
            or safe_catalog
            or f"{parsed.hostname or 'site'}::{clean_book}"
        )
        now = int(time.time())

        with self._lock:
            if cache_only:
                # 预缓存后续章节时：仅在书架尚无此书时创建，不覆盖用户当前阅读进度
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO books (
                        book_key, book_title, site_name, chapter_title,
                        chapter_url, catalog_url, pinned, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (key, clean_book, clean_site, clean_ch, safe_url, safe_catalog, now),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO books (
                        book_key, book_title, site_name, chapter_title,
                        chapter_url, catalog_url, pinned, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(book_key) DO UPDATE SET
                        book_title = excluded.book_title,
                        site_name = CASE WHEN excluded.site_name != '' THEN excluded.site_name ELSE books.site_name END,
                        chapter_title = excluded.chapter_title,
                        chapter_url = excluded.chapter_url,
                        catalog_url = CASE WHEN excluded.catalog_url != '' THEN excluded.catalog_url ELSE books.catalog_url END,
                        updated_at = excluded.updated_at
                    """,
                    (key, clean_book, clean_site, clean_ch, safe_url, safe_catalog, now),
                )

            if content_text and content_text.strip():
                existing = self._conn.execute(
                    "SELECT seq FROM cached_chapters WHERE chapter_url = ?",
                    (safe_url,),
                ).fetchone()
                if existing is not None:
                    seq = existing["seq"]
                else:
                    max_row = self._conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS m FROM cached_chapters WHERE book_key = ?",
                        (key,),
                    ).fetchone()
                    seq = int(max_row["m"]) + 1

                self._conn.execute(
                    """
                    INSERT INTO cached_chapters (
                        chapter_url, book_key, book_title, chapter_title,
                        content_text, cached_at, prev_url, next_url, seq
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chapter_url) DO UPDATE SET
                        book_key = excluded.book_key,
                        book_title = excluded.book_title,
                        chapter_title = excluded.chapter_title,
                        content_text = excluded.content_text,
                        cached_at = excluded.cached_at,
                        prev_url = CASE WHEN excluded.prev_url != '' THEN excluded.prev_url ELSE cached_chapters.prev_url END,
                        next_url = CASE WHEN excluded.next_url != '' THEN excluded.next_url ELSE cached_chapters.next_url END
                    """,
                    (
                        safe_url,
                        key,
                        clean_book,
                        clean_ch,
                        content_text.strip()[:250000],
                        now,
                        safe_prev,
                        safe_next,
                        seq,
                    ),
                )
                self._resequence_book_locked(key)
            self._conn.commit()
            cache_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM cached_chapters WHERE book_key = ?", (key,)
                ).fetchone()[0]
            )
        return {"ok": True, "book_key": key, "updated_at": now, "cache_count": cache_count}

    def _is_book_complete_locked(self, book_key: str) -> int:
        """判断本书是否已连续囤至末章（仅有 1 个终点 next_url='' 且无任何缺失的 next_url）。"""
        row = self._conn.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM cached_chapters c WHERE c.book_key = ?) AS total_cnt,
              (SELECT COUNT(*) FROM cached_chapters c WHERE c.book_key = ? AND c.next_url = '') AS tail_cnt,
              EXISTS(
                SELECT 1 FROM cached_chapters c
                WHERE c.book_key = ? AND c.next_url != ''
                  AND NOT EXISTS(
                    SELECT 1 FROM cached_chapters c2
                    WHERE c2.book_key = ? AND c2.chapter_url = c.next_url
                  )
              ) AS has_gap
            """,
            (book_key, book_key, book_key, book_key),
        ).fetchone()
        if not row:
            return 0
        ok = int(row["total_cnt"] or 0) > 0 and int(row["tail_cnt"] or 0) == 1 and not row["has_gap"]
        return 1 if ok else 0

    def list_books(self, query: str = "") -> list[dict]:
        q = (query or "").strip()
        with self._lock:
            base_sql = """
                SELECT b.*,
                    (SELECT COUNT(*) FROM cached_chapters c WHERE c.book_key = b.book_key) AS cache_count,
                    COALESCE((SELECT SUM(LENGTH(c.content_text)) FROM cached_chapters c WHERE c.book_key = b.book_key), 0) AS total_chars,
                    EXISTS(SELECT 1 FROM cached_chapters c WHERE c.chapter_url = b.chapter_url) AS has_cache,
                    (SELECT c.chapter_url FROM cached_chapters c WHERE c.book_key = b.book_key ORDER BY c.seq DESC, c.cached_at DESC LIMIT 1) AS latest_cached_url
                FROM books b
            """
            if q:
                like = f"%{q}%"
                rows = self._conn.execute(
                    base_sql
                    + " WHERE b.book_title LIKE ? OR b.chapter_title LIKE ? OR b.site_name LIKE ? ORDER BY b.pinned DESC, b.updated_at DESC",
                    (like, like, like),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    base_sql + " ORDER BY b.pinned DESC, b.updated_at DESC"
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["is_complete"] = (
                    self._is_book_complete_locked(d["book_key"])
                    if int(d.get("cache_count") or 0) > 0
                    else 0
                )
                out.append(d)
        return out

    def get_book(self, book_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM books WHERE book_key = ?", (book_key,)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["total_chars"] = int(
                self._conn.execute(
                    "SELECT COALESCE(SUM(LENGTH(content_text)), 0) FROM cached_chapters WHERE book_key = ?",
                    (book_key,),
                ).fetchone()[0]
            )
            d["is_complete"] = self._is_book_complete_locked(book_key)
        return d

    def list_cached_chapters(self, book_key: str, desc: bool = False) -> list[dict]:
        order = "DESC" if desc else "ASC"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT chapter_url, book_key, book_title, chapter_title,
                       cached_at, prev_url, next_url, seq,
                       LENGTH(content_text) AS char_count
                FROM cached_chapters
                WHERE book_key = ?
                ORDER BY seq {order}, cached_at {order}
                """,
                (book_key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_cached_chapter_links(self, book_key: str) -> list[list[str]]:
        """只返回 [chapter_url, next_url]，用于脚本断点续囤快速比对。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT chapter_url, next_url
                FROM cached_chapters
                WHERE book_key = ?
                ORDER BY seq ASC, cached_at ASC
                """,
                (book_key,),
            ).fetchall()
        return [[r["chapter_url"], r["next_url"] or ""] for r in rows]

    def list_cached_chapters_page(
        self,
        book_key: str,
        page: int = 1,
        page_size: int = 50,
        desc: bool = False,
        query: str = "",
        current_url: str = "",
    ) -> dict:
        order = "DESC" if desc else "ASC"
        q = (query or "").strip()
        size = max(10, min(200, int(page_size or 50)))

        with self._lock:
            total_all = self._conn.execute(
                "SELECT COUNT(*) FROM cached_chapters WHERE book_key = ?",
                (book_key,),
            ).fetchone()[0]

            if q:
                like = f"%{q}%"
                total = self._conn.execute(
                    "SELECT COUNT(*) FROM cached_chapters WHERE book_key = ? AND chapter_title LIKE ?",
                    (book_key, like),
                ).fetchone()[0]
            else:
                total = total_all

            total_pages = max(1, (total + size - 1) // size)
            cur_page = max(1, min(int(page or 1), total_pages))
            offset = (cur_page - 1) * size

            if q:
                like = f"%{q}%"
                rows = self._conn.execute(
                    f"""
                    SELECT chapter_url, book_key, book_title, chapter_title,
                           cached_at, prev_url, next_url, seq,
                           LENGTH(content_text) AS char_count
                    FROM cached_chapters
                    WHERE book_key = ? AND chapter_title LIKE ?
                    ORDER BY seq {order}, cached_at {order}
                    LIMIT ? OFFSET ?
                    """,
                    (book_key, like, size, offset),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"""
                    SELECT chapter_url, book_key, book_title, chapter_title,
                           cached_at, prev_url, next_url, seq,
                           LENGTH(content_text) AS char_count
                    FROM cached_chapters
                    WHERE book_key = ?
                    ORDER BY seq {order}, cached_at {order}
                    LIMIT ? OFFSET ?
                    """,
                    (book_key, size, offset),
                ).fetchall()

            # 计算当前阅读进度所在页码（在无搜索过滤下定位）
            progress_page = 0
            if current_url and not q:
                ordered_urls = self._conn.execute(
                    f"SELECT chapter_url FROM cached_chapters WHERE book_key = ? ORDER BY seq {order}, cached_at {order}",
                    (book_key,),
                ).fetchall()
                for idx, r in enumerate(ordered_urls):
                    if r["chapter_url"] == current_url:
                        progress_page = (idx // size) + 1
                        break

        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "total_all": total_all,
            "page": cur_page,
            "page_size": size,
            "total_pages": total_pages,
            "progress_page": progress_page,
        }

    def get_cached_chapter_with_neighbors(self, chapter_url: str) -> tuple[dict | None, str, str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cached_chapters WHERE chapter_url = ?",
                (chapter_url,),
            ).fetchone()
            if not row:
                return None, "", ""
            item = dict(row)
            book_key = item["book_key"]

            # 优先使用章节记录的 prev_url / next_url（需确认也在离线库中），否则按顺序查找相邻缓存章
            prev_cached = ""
            next_cached = ""
            if item.get("prev_url"):
                p = self._conn.execute(
                    "SELECT chapter_url FROM cached_chapters WHERE chapter_url = ?",
                    (item["prev_url"],),
                ).fetchone()
                if p:
                    prev_cached = p["chapter_url"]
            if item.get("next_url"):
                n = self._conn.execute(
                    "SELECT chapter_url FROM cached_chapters WHERE chapter_url = ?",
                    (item["next_url"],),
                ).fetchone()
                if n:
                    next_cached = n["chapter_url"]

            ordered = self._conn.execute(
                """
                SELECT chapter_url FROM cached_chapters
                WHERE book_key = ?
                ORDER BY seq ASC, cached_at ASC
                """,
                (book_key,),
            ).fetchall()
            urls = [r["chapter_url"] for r in ordered]
            item["_total_cached"] = len(urls)
            if chapter_url in urls:
                idx = urls.index(chapter_url)
                if not prev_cached and idx > 0:
                    prev_cached = urls[idx - 1]
                if not next_cached and idx + 1 < len(urls):
                    next_cached = urls[idx + 1]
                item["_chapter_index"] = idx + 1
                item["_toc_page"] = (idx // 50) + 1
            else:
                item["_chapter_index"] = 1
                item["_toc_page"] = 1

            return item, prev_cached, next_cached

    def update_reading_progress(
        self, book_key: str, chapter_title: str, chapter_url: str
    ) -> bool:
        """离线阅读翻页时同步更新本书在书架中的最新阅读进度。"""
        if not book_key or not is_safe_http_url(chapter_url):
            return False
        safe_url = canonicalize_chapter_url(chapter_url)
        clean_title = (chapter_title or "").strip() or safe_url
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE books
                SET chapter_title = ?, chapter_url = ?, updated_at = ?
                WHERE book_key = ?
                """,
                (clean_title, safe_url, now, book_key),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def resolve_read_target(self, book_key: str) -> dict | None:
        """动态解析某书当前应打开的阅读目标（优先当前进度离线缓存，其次最新缓存，最后原站）。"""
        if not book_key:
            return None
        with self._lock:
            book_row = self._conn.execute(
                "SELECT * FROM books WHERE book_key = ?", (book_key,)
            ).fetchone()
            if not book_row:
                return None
            book = dict(book_row)
            cur_url = book.get("chapter_url") or ""
            if cur_url:
                hit = self._conn.execute(
                    "SELECT chapter_url FROM cached_chapters WHERE chapter_url = ?",
                    (cur_url,),
                ).fetchone()
                if hit:
                    return {"mode": "cache", "url": hit["chapter_url"], "book": book}
            latest = self._conn.execute(
                """
                SELECT chapter_url FROM cached_chapters
                WHERE book_key = ?
                ORDER BY seq DESC, cached_at DESC
                LIMIT 1
                """,
                (book_key,),
            ).fetchone()
            if latest:
                return {"mode": "cache", "url": latest["chapter_url"], "book": book}
            return {"mode": "online", "url": cur_url, "book": book}

    def toggle_pin(self, book_key: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE books SET pinned = CASE WHEN pinned = 1 THEN 0 ELSE 1 END WHERE book_key = ?",
                (book_key,),
            )
            self._conn.commit()

    def delete_book(self, book_key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM books WHERE book_key = ?", (book_key,))
            self._conn.execute("DELETE FROM cached_chapters WHERE book_key = ?", (book_key,))
            self._conn.commit()

    def delete_cached_chapter(self, chapter_url: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT book_key FROM cached_chapters WHERE chapter_url = ?",
                (chapter_url,),
            ).fetchone()
            book_key = row["book_key"] if row else ""
            self._conn.execute(
                "DELETE FROM cached_chapters WHERE chapter_url = ?", (chapter_url,)
            )
            self._conn.commit()
            return book_key

    def clear_book_cache(self, book_key: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM cached_chapters WHERE book_key = ?", (book_key,)
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()


def format_relative_time(ts: int) -> str:
    diff = max(0, int(time.time()) - int(ts))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60} 分钟前"
    if diff < 86400:
        return f"{diff // 3600} 小时前"
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def format_wan_words(total_chars: int) -> str:
    """将总字数换算为以万为单位的四舍五入一位小数字符串。"""
    chars = max(0, int(total_chars or 0))
    tenths = (chars + 500) // 1000
    return f"{tenths // 10}.{tenths % 10} 万字"


_ICON_CACHE: dict[int, bytes] = {}
_ICON_LOCK = threading.Lock()


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + chunk_type + data + struct.pack("!I", crc)


def generate_app_icon_png(size: int) -> bytes:
    """使用纯 Python 标准库生成抗锯齿「晴空开卷」极简浅蓝 PNG 应用图标。"""
    s = max(64, min(512, int(size)))
    inv_s = 180.0 / s
    denom = max(1.0, 2.0 * (s - 1))

    # 晴空浅蓝对角柔和渐变 #EAF4FF -> #CCE2FF
    bg0 = (0xEA, 0xF4, 0xFF)
    bg1 = (0xCC, 0xE2, 0xFF)

    def page_curve(t: float) -> tuple[float, float]:
        # t=0 为书页外侧，t=1 为书脊中缝，模拟平滑拱起并向中缝收敛的展开双页
        arch = -4.6 * math.sin(math.pi * t) + 3.8 * (t ** 1.55)
        y_top = 56.5 + arch
        y_bot = y_top + 70.5
        return y_top, y_bot

    def in_page(u: float, v: float, u0: float, u1: float, flip: bool) -> bool:
        if u < u0 or u > u1:
            return False
        t = (u1 - u) / (u1 - u0) if flip else (u - u0) / (u1 - u0)
        y_top, y_bot = page_curve(t)
        if v < y_top or v > y_bot:
            return False
        # 外侧圆角 r_out=6.0，书脊侧微圆角 r_in=2.2
        r_out = 6.0
        r_in = 2.2
        dist_out = (u1 - u) if flip else (u - u0)
        dist_in = (u - u0) if flip else (u1 - u)
        if dist_out < r_out:
            if v < y_top + r_out:
                dx = r_out - dist_out
                dy = (y_top + r_out) - v
                if dx * dx + dy * dy > r_out * r_out:
                    return False
            elif v > y_bot - r_out:
                dx = r_out - dist_out
                dy = v - (y_bot - r_out)
                if dx * dx + dy * dy > r_out * r_out:
                    return False
        if dist_in < r_in:
            if v < y_top + r_in:
                dx = r_in - dist_in
                dy = (y_top + r_in) - v
                if dx * dx + dy * dy > r_in * r_in:
                    return False
            elif v > y_bot - r_in:
                dx = r_in - dist_in
                dy = v - (y_bot - r_in)
                if dx * dx + dy * dy > r_in * r_in:
                    return False
        return True

    # 预计算 4x4 超采样偏移（相对单像素中心，16 子采样点保证弧线丝滑无锯齿）
    sub_offsets = (0.125, 0.375, 0.625, 0.875)
    raw = bytearray()

    for y in range(s):
        raw.append(0)  # PNG filter type 0 (None)
        v_min = y * inv_s
        v_max = (y + 1) * inv_s
        in_v_band = v_max >= 48.0 and v_min <= 139.0
        row = bytearray(s * 3)

        for x in range(s):
            g = (x + y) / denom
            br = bg0[0] + (bg1[0] - bg0[0]) * g
            bg_c = bg0[1] + (bg1[1] - bg0[1]) * g
            bb = bg0[2] + (bg1[2] - bg0[2]) * g

            u_min = x * inv_s
            u_max = (x + 1) * inv_s

            if in_v_band and u_max >= 28.0 and u_min <= 152.0:
                left_hits = 0
                right_hits = 0
                sh_hits = 0
                for oy in sub_offsets:
                    vv = (y + oy) * inv_s
                    vv_sh = vv - 3.2
                    for ox in sub_offsets:
                        uu = (x + ox) * inv_s
                        if in_page(uu, vv, 31.0, 87.0, False):
                            left_hits += 1
                        elif in_page(uu, vv, 93.0, 149.0, True):
                            right_hits += 1
                        elif in_page(uu, vv_sh, 31.0, 87.0, False) or in_page(uu, vv_sh, 93.0, 149.0, True):
                            sh_hits += 1

                if sh_hits:
                    sa = (sh_hits / 16.0) * 0.13
                    br = br * (1.0 - sa) + 125.0 * sa
                    bg_c = bg_c * (1.0 - sa) + 168.0 * sa
                    bb = bb * (1.0 - sa) + 224.0 * sa

                # 左页纯白 (1.0)，右页轻微透蓝柔白 (0.87)
                alpha = (left_hits + right_hits * 0.87) / 16.0
                if alpha > 0.0:
                    br = br * (1.0 - alpha) + 255.0 * alpha
                    bg_c = bg_c * (1.0 - alpha) + 255.0 * alpha
                    bb = bb * (1.0 - alpha) + 255.0 * alpha

            off = x * 3
            row[off] = int(br + 0.5)
            row[off + 1] = int(bg_c + 0.5)
            row[off + 2] = int(bb + 0.5)
        raw.extend(row)

    ihdr = struct.pack("!IIBBBBB", s, s, 8, 2, 0, 0, 0)  # 8-bit RGB
    idat = zlib.compress(bytes(raw), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def get_app_icon_png(size: int) -> bytes:
    with _ICON_LOCK:
        cached = _ICON_CACHE.get(size)
        if cached is not None:
            return cached
        data = generate_app_icon_png(size)
        _ICON_CACHE[size] = data
        return data


def build_manifest_dict() -> dict:
    return {
        "name": "小说书架 - Novel Clean Reader",
        "short_name": "小说书架",
        "description": "VPS 离线小说书架与纯净阅读器",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#f6f1e7",
        "theme_color": "#f6f1e7",
        "icons": [
            {
                "src": "/icon-192.png?v=2",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": "/icon-512.png?v=2",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
            },
        ],
    }


PWA_META_COMMON = """<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="小说书架">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png?v=2">"""

PWA_THEME_COLOR_AUTO = """<meta name="theme-color" content="#f6f1e7" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0f0f11" media="(prefers-color-scheme: dark)">"""

# 首页冷启动恢复脚本：iOS 杀掉独立 App 后重开会从 start_url("/") 启动，
# 此时根据 sessionStorage 判定为冷启动，若上次停留在阅读页或目录页则无闪烁恢复。
PWA_HOME_BOOT_SCRIPT = """<script>
(function(){
  var LAST_KEY = 'ncr_pwa_last_view_v1';
  var SESS_KEY = 'ncr_pwa_session_v1';
  function isStandalone(){
    return window.navigator.standalone === true ||
      (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);
  }
  try {
    var params = new URLSearchParams(window.location.search || '');
    var forcedHome = params.get('home') === '1';
    if (forcedHome) {
      sessionStorage.setItem(SESS_KEY, '1');
      localStorage.setItem(LAST_KEY, JSON.stringify({type: 'home', ts: Date.now()}));
      if (window.history && window.history.replaceState) {
        window.history.replaceState(null, '', '/');
      }
      return;
    }
    var hasSearch = !!(window.location.search && window.location.search.length > 1);
    var alreadyBooted = sessionStorage.getItem(SESS_KEY) === '1';
    sessionStorage.setItem(SESS_KEY, '1');
    if (isStandalone() && !alreadyBooted && !hasSearch) {
      var raw = localStorage.getItem(LAST_KEY);
      if (raw) {
        var last = JSON.parse(raw);
        if (last && last.type === 'cache') {
          if (last.bookKey) {
            window.location.replace('/read?key=' + encodeURIComponent(last.bookKey));
            return;
          }
          if (last.url && last.url.indexOf('/cache?') === 0) {
            window.location.replace(last.url);
            return;
          }
        } else if (last && last.type === 'book' && last.url && last.url.indexOf('/book?') === 0) {
          window.location.replace(last.url);
          return;
        }
      }
    }
    if (!hasSearch) {
      localStorage.setItem(LAST_KEY, JSON.stringify({type: 'home', ts: Date.now()}));
    }
  } catch (e) {}
})();
</script>"""

# 通用独立 App 导航与 bfcache 刷新脚本（站内跳转留在独立窗口，外链正常交由系统处理）
PWA_STANDALONE_NAV_SCRIPT = """<script>
(function(){
  var LAST_KEY = 'ncr_pwa_last_view_v1';
  var SESS_KEY = 'ncr_pwa_session_v1';
  try { sessionStorage.setItem(SESS_KEY, '1'); } catch (e) {}
  window.addEventListener('pageshow', function(e){
    if (e.persisted) { window.location.reload(); }
  });
  var isStandalone = window.navigator.standalone === true ||
    (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);
  document.addEventListener('click', function(e){
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    if (a.getAttribute('data-go-home') === '1') {
      try { localStorage.setItem(LAST_KEY, JSON.stringify({type: 'home', ts: Date.now()})); } catch (err) {}
    }
    if (!isStandalone) return;
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (a.getAttribute('data-pwa-external') === '1') {
      e.preventDefault();
      window.open(a.href, '_blank', 'noopener,noreferrer');
      return;
    }
    if (a.target === '_blank' || a.hasAttribute('download') || a.getAttribute('data-no-pwa-intercept') === '1') return;
    var href = a.getAttribute('href') || '';
    if (!href || href.charAt(0) === '#' || href.indexOf('javascript:') === 0) return;
    try {
      var u = new URL(a.href, window.location.href);
      if (u.origin === window.location.origin && u.pathname !== '/script' && u.pathname !== '/novel-clean-reader.user.js') {
        e.preventDefault();
        window.location.href = u.href;
      }
    } catch (err) {}
  });
})();
</script>"""


BASE_THEME_CSS = """
  :root {
    --bg: #f6f1e7; --card: #fffdf8; --text: #2b241d; --muted: #7c6f5e;
    --border: rgba(90,72,48,0.14); --accent: #9a5b13; --btn: #efe7d8;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0f0f11; --card: #1a1a1e; --text: #dcdce0; --muted: #8e8e93;
      --border: rgba(255,255,255,0.12); --accent: #d48932; --btn: #26262b;
    }
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { touch-action: manipulation; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
    padding: calc(env(safe-area-inset-top, 0px) + 14px) calc(env(safe-area-inset-right, 0px) + 14px) calc(env(safe-area-inset-bottom, 0px) + 28px) calc(env(safe-area-inset-left, 0px) + 14px);
    min-height: 100vh;
  }
  .wrap { max-width: 720px; margin: 0 auto; }
  .btn {
    display: inline-flex; align-items: center; justify-content: center; min-height: 38px;
    padding: 0 13px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--btn); color: var(--text); text-decoration: none; font-size: 14px; font-weight: 600; cursor: pointer;
  }
  .btn.primary { background: var(--accent); color: #fff; border-color: transparent; }
  .btn.ghost { background: transparent; }
  .btn.danger { color: #c94a4a; }
"""


def render_not_found_html(message: str, clear_last_view: bool = True) -> str:
    esc = html.escape
    clear_js = (
        "<script>try{localStorage.removeItem('ncr_pwa_last_view_v1');}catch(e){}</script>"
        if clear_last_view
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
{PWA_THEME_COLOR_AUTO}
<title>{esc(message)} - 小说书架</title>
<style>
{BASE_THEME_CSS}
  .box {{ max-width: 420px; margin: 48px auto; background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 24px; text-align: center; }}
  h1 {{ font-size: 18px; margin: 0 0 14px; }}
</style>
{clear_js}
</head>
<body>
  <div class="box">
    <h1>{esc(message)}</h1>
    <a class="btn primary" href="/?home=1" data-go-home="1">返回书架</a>
  </div>
{PWA_STANDALONE_NAV_SCRIPT}
</body>
</html>"""


def render_bookshelf_html(books: list[dict], query: str = "", notice: str = "") -> str:
    esc = html.escape
    cards_html = []
    for b in books:
        pin_badge = '<span class="badge pin">置顶</span>' if b.get("pinned") else ""
        site_badge = f'<span class="badge">{esc(b.get("site_name") or "网页")}</span>'
        cache_count = int(b.get("cache_count") or 0)
        total_chars = int(b.get("total_chars") or 0)
        cache_badge = (
            f'<span class="badge cache">已离线 {cache_count} 章</span>'
            if cache_count > 0
            else ""
        )
        words_badge = (
            f'<span class="badge words">{esc(format_wan_words(total_chars))}</span>'
            if cache_count > 0 and total_chars > 0
            else ""
        )
        complete_badge = (
            '<span class="badge complete">✓ 已囤完</span>'
            if cache_count > 0 and b.get("is_complete")
            else ""
        )

        cat_btn = ""
        if b.get("catalog_url"):
            cat_btn = f'<a class="btn ghost" href="{esc(b["catalog_url"])}" target="_blank" rel="noopener noreferrer">原站目录</a>'

        if cache_count > 0:
            read_href = "/read?" + urllib.parse.urlencode({"key": b["book_key"]})
            toc_href = "/book?" + urllib.parse.urlencode({"key": b["book_key"]})
            actions_html = (
                f'<a class="btn primary" href="{esc(read_href)}">继续阅读</a>'
                f'<a class="btn" href="{esc(toc_href)}">离线目录 ({cache_count})</a>'
                f'<a class="btn ghost" href="{esc(b["chapter_url"])}" target="_blank" rel="noopener noreferrer">原站打开</a>'
                f"{cat_btn}"
            )
        else:
            actions_html = (
                f'<a class="btn primary" href="{esc(b["chapter_url"])}" target="_blank" rel="noopener noreferrer">原站阅读</a>'
                f"{cat_btn}"
            )

        cards_html.append(
            f"""
            <article class="book-card">
              <div class="card-top">
                <div class="title-wrap">
                  <h2>{esc(b["book_title"])}</h2>
                  <div class="badges">{pin_badge}{site_badge}{cache_badge}{words_badge}{complete_badge}<span class="time">{esc(format_relative_time(b["updated_at"]))}</span></div>
                </div>
                <div class="mini-actions">
                  <form method="POST" action="/pin" class="inline-form">
                    <input type="hidden" name="book_key" value="{esc(b["book_key"])}">
                    <button type="submit" class="icon-btn">{"取消置顶" if b.get("pinned") else "置顶"}</button>
                  </form>
                  <form method="POST" action="/delete" class="inline-form" onsubmit="return confirm('确定从书架移除《{esc(b["book_title"])}》及其离线缓存吗？')">
                    <input type="hidden" name="book_key" value="{esc(b["book_key"])}">
                    <button type="submit" class="icon-btn danger">删除</button>
                  </form>
                </div>
              </div>
              <p class="chapter-name">读至：{esc(b["chapter_title"])}</p>
              <div class="card-actions">
                {actions_html}
              </div>
            </article>
            """
        )

    empty_html = (
        '<div class="empty">书架还是空的。<br>在 iPhone Safari 看小说时开启「自动存」或点「存书架」，即可在这里查看并离线连续阅读。</div>'
        if not cards_html
        else "".join(cards_html)
    )
    notice_html = f'<div class="notice">{esc(notice)}</div>' if notice else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
{PWA_THEME_COLOR_AUTO}
{PWA_HOME_BOOT_SCRIPT}
<title>我的小说书架 - Novel Clean Reader</title>
<style>
{BASE_THEME_CSS}
  header {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }}
  h1 {{ font-size: 22px; margin: 0; }}
  .search-bar {{ display: flex; gap: 8px; margin-bottom: 14px; }}
  input[type="search"], input[type="text"], input[type="url"] {{
    flex: 1; min-width: 0; height: 42px; padding: 0 12px; border-radius: 11px;
    border: 1px solid var(--border); background: var(--card); color: var(--text); font-size: 15px;
  }}
  .book-card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 14px;
    padding: 14px 15px; margin-bottom: 12px; box-shadow: 0 2px 10px rgba(0,0,0,0.03);
  }}
  .card-top {{ display: flex; justify-content: space-between; gap: 10px; align-items: flex-start; }}
  .title-wrap h2 {{ font-size: 17px; margin: 0 0 6px; line-height: 1.35; }}
  .badges {{ display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 12px; color: var(--muted); }}
  .badge {{ background: var(--btn); padding: 2px 7px; border-radius: 6px; }}
  .badge.pin {{ background: var(--accent); color: #fff; }}
  .badge.cache {{ background: rgba(34, 139, 82, 0.14); color: #1b6b3a; }}
  .badge.complete {{ background: rgba(217, 119, 6, 0.16); color: #b45309; font-weight: 600; }}
  @media (prefers-color-scheme: dark) {{
    .badge.cache {{ background: rgba(66, 185, 131, 0.18); color: #6ee7b7; }}
    .badge.complete {{ background: rgba(251, 191, 36, 0.20); color: #fcd34d; }}
  }}
  .chapter-name {{ margin: 10px 0 12px; font-size: 14px; color: var(--muted); word-break: break-all; }}
  .card-actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
  .mini-actions {{ display: flex; gap: 6px; flex-shrink: 0; }}
  .inline-form {{ display: inline; margin: 0; }}
  .icon-btn {{
    border: 1px solid var(--border); background: transparent; color: var(--muted);
    border-radius: 8px; padding: 4px 8px; font-size: 12px; cursor: pointer;
  }}
  .icon-btn.danger {{ color: #c94a4a; }}
  .add-box {{
    margin-top: 22px; background: var(--card); border: 1px solid var(--border);
    border-radius: 14px; padding: 14px 15px;
  }}
  .add-box summary {{ font-size: 14px; font-weight: 600; cursor: pointer; }}
  .add-grid {{ display: flex; flex-direction: column; gap: 10px; margin-top: 12px; }}
  .notice {{
    background: var(--accent); color: #fff; padding: 10px 14px; border-radius: 11px;
    font-size: 14px; margin-bottom: 12px;
  }}
  .empty {{
    text-align: center; padding: 38px 18px; color: var(--muted); font-size: 14px;
    line-height: 1.7; background: var(--card); border-radius: 14px; border: 1px dashed var(--border);
  }}
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <h1>小说书架</h1>
      <a class="btn" href="/script" download="novel-clean-reader.user.js" data-pwa-external="1" data-no-pwa-intercept="1">下载/更新脚本</a>
    </header>
    {notice_html}
    <form class="search-bar" method="GET" action="/">
      <input type="search" name="q" value="{esc(query)}" placeholder="搜索书名、章节或站点...">
      <button type="submit" class="btn">搜索</button>
    </form>
    {empty_html}
    <details class="add-box">
      <summary>+ 手动添加网址到书架</summary>
      <form class="add-grid" method="POST" action="/sync">
        <input type="text" name="book_title" placeholder="书名（如：巫师之旅）" required>
        <input type="text" name="chapter_title" placeholder="当前章节名（可选）">
        <input type="url" name="chapter_url" placeholder="章节完整 URL（https://...）" required>
        <input type="url" name="catalog_url" placeholder="目录页 URL（可选）">
        <input type="text" name="site_name" placeholder="站点名称（如：69书吧）">
        <button type="submit" class="btn primary">添加到书架</button>
      </form>
    </details>
  </div>
{PWA_STANDALONE_NAV_SCRIPT}
</body>
</html>"""


def render_book_toc_html(
    book: dict,
    page_data: dict,
    desc: bool = False,
    query: str = "",
) -> str:
    esc = html.escape
    book_key = book["book_key"]
    current_url = book.get("chapter_url") or ""
    chapters = page_data["items"]
    total = page_data["total"]
    total_all = page_data["total_all"]
    page = page_data["page"]
    page_size = page_data["page_size"]
    total_pages = page_data["total_pages"]
    progress_page = page_data["progress_page"]

    def make_toc_url(p=1, d=desc, q=query):
        params = {"key": book_key, "page": str(p), "size": str(page_size)}
        if d:
            params["desc"] = "1"
        if q:
            params["q"] = q
        return "/book?" + urllib.parse.urlencode(params)

    toggle_order_href = make_toc_url(p=1, d=not desc, q=query)
    locate_btn = ""
    if progress_page > 0 and progress_page != page:
        locate_btn = f'<a class="btn" href="{esc(make_toc_url(p=progress_page, d=desc, q=""))}">定位当前 (第{progress_page}页)</a>'

    read_href = "/read?" + urllib.parse.urlencode({"key": book_key})
    read_btn = (
        f'<a class="btn primary" href="{esc(read_href)}">继续阅读</a>'
        if total_all > 0
        else ""
    )

    items_html = []
    for ch in chapters:
        is_current = ch["chapter_url"] == current_url
        cur_tag = '<span class="cur-badge">当前进度</span>' if is_current else ""
        ch_href = "/cache?" + urllib.parse.urlencode({"url": ch["chapter_url"]})
        items_html.append(
            f"""
            <div class="toc-row {'current' if is_current else ''}">
              <a class="toc-link" href="{esc(ch_href)}">
                <div class="toc-title">{esc(ch["chapter_title"])} {cur_tag}</div>
                <div class="toc-meta">{int(ch.get("char_count") or 0)} 字 · 缓存于 {esc(format_relative_time(ch["cached_at"]))}</div>
              </a>
              <form method="POST" action="/cache/delete" class="inline-form">
                <input type="hidden" name="chapter_url" value="{esc(ch["chapter_url"])}">
                <button type="submit" class="del-btn" title="删除此章缓存">删</button>
              </form>
            </div>
            """
        )

    list_body = (
        "".join(items_html)
        if items_html
        else '<div class="empty">没有匹配的离线章节。</div>'
    )

    pager_html = ""
    if total_pages > 1:
        options = []
        for p in range(1, total_pages + 1):
            start_idx = (p - 1) * page_size + 1
            end_idx = min(p * page_size, total)
            sel = " selected" if p == page else ""
            options.append(
                f'<option value="{esc(make_toc_url(p=p))}"{sel}>第 {p}/{total_pages} 页（{start_idx}-{end_idx}）</option>'
            )
        prev_p = (
            f'<a class="btn" href="{esc(make_toc_url(p=page - 1))}">上一页</a>'
            if page > 1
            else '<span class="btn disabled">上一页</span>'
        )
        next_p = (
            f'<a class="btn" href="{esc(make_toc_url(p=page + 1))}">下一页</a>'
            if page < total_pages
            else '<span class="btn disabled">下一页</span>'
        )
        pager_html = f"""
        <div class="pager">
          {prev_p}
          <select class="page-select" onchange="if(this.value)location.href=this.value">{"".join(options)}</select>
          {next_p}
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
{PWA_THEME_COLOR_AUTO}
<title>{esc(book["book_title"])} - 离线目录</title>
<style>
{BASE_THEME_CSS}
  .topbar {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }}
  .head-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 14px 15px; margin-bottom: 12px; }}
  .head-card h1 {{ font-size: 19px; margin: 0 0 6px; }}
  .sub {{ font-size: 13px; color: var(--muted); margin-bottom: 12px; }}
  .head-actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
  .search-bar {{ display: flex; gap: 8px; margin-bottom: 12px; }}
  input[type="search"] {{
    flex: 1; min-width: 0; height: 40px; padding: 0 12px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--card); color: var(--text); font-size: 14px;
  }}
  .pager {{ display: flex; gap: 8px; align-items: center; margin: 12px 0; }}
  .page-select {{
    flex: 1; min-width: 0; height: 38px; padding: 0 10px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--card); color: var(--text); font-size: 14px; font-weight: 600;
  }}
  .btn.disabled {{ opacity: 0.4; pointer-events: none; }}
  .toc-list {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; overflow: hidden; }}
  .toc-row {{ display: flex; align-items: center; border-bottom: 1px solid var(--border); padding: 2px 10px 2px 0; }}
  .toc-row:last-child {{ border-bottom: none; }}
  .toc-row.current {{ background: rgba(154, 91, 19, 0.08); }}
  .toc-link {{ flex: 1; min-width: 0; padding: 12px 14px; text-decoration: none; color: var(--text); }}
  .toc-title {{ font-size: 15px; font-weight: 600; margin-bottom: 3px; word-break: break-word; }}
  .toc-meta {{ font-size: 12px; color: var(--muted); }}
  .cur-badge {{ display: inline-block; font-size: 11px; background: var(--accent); color: #fff; padding: 1px 6px; border-radius: 5px; margin-left: 6px; vertical-align: middle; }}
  .complete-badge {{ display: inline-block; font-size: 12px; background: rgba(217, 119, 6, 0.16); color: #b45309; padding: 2px 8px; border-radius: 6px; margin-left: 8px; vertical-align: middle; font-weight: 600; }}
  @media (prefers-color-scheme: dark) {{
    .complete-badge {{ background: rgba(251, 191, 36, 0.20); color: #fcd34d; }}
  }}
  .inline-form {{ margin: 0; }}
  .del-btn {{ border: 1px solid var(--border); background: transparent; color: var(--muted); border-radius: 8px; padding: 5px 9px; font-size: 12px; cursor: pointer; }}
  .empty {{ padding: 28px; text-align: center; color: var(--muted); font-size: 14px; }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <a class="btn" href="/?home=1" data-go-home="1">← 返回书架</a>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        {locate_btn}
        <a class="btn" href="{esc(toggle_order_href)}">{"切回正序" if desc else "倒序看最新"}</a>
      </div>
    </div>
    <section class="head-card">
      <h1>{esc(book["book_title"])}{' <span class="complete-badge">✓ 已囤完</span>' if total_all > 0 and book.get("is_complete") else ""}</h1>
      <div class="sub">{esc(book.get("site_name") or "")} · 共已离线 {total_all} 章{f" · {esc(format_wan_words(book.get('total_chars') or 0))}" if total_all > 0 and int(book.get("total_chars") or 0) > 0 else ""}{f"（筛选命中 {total} 章）" if query else ""} · 每页 {page_size} 章</div>
      <div class="head-actions">
        {read_btn}
        <a class="btn {'ghost' if total_all > 0 else 'primary'}" href="{esc(book["chapter_url"])}" target="_blank" rel="noopener noreferrer">原站打开</a>
        <form method="POST" action="/cache/delete" class="inline-form" onsubmit="return confirm('确定清空本书所有离线章节缓存吗？（保留书架进度）')">
          <input type="hidden" name="book_key" value="{esc(book_key)}">
          <button type="submit" class="btn danger">清空离线缓存</button>
        </form>
      </div>
    </section>
    <form class="search-bar" method="GET" action="/book">
      <input type="hidden" name="key" value="{esc(book_key)}">
      <input type="hidden" name="size" value="{page_size}">
      {"<input type='hidden' name='desc' value='1'>" if desc else ""}
      <input type="search" name="q" value="{esc(query)}" placeholder="搜索本书已离线章节名...">
      <button type="submit" class="btn">搜章</button>
    </form>
    {pager_html}
    <div class="toc-list">{list_body}</div>
    {pager_html}
  </div>
<script>
try {{
  localStorage.setItem('ncr_pwa_last_view_v1', JSON.stringify({{
    type: 'book',
    url: window.location.pathname + window.location.search,
    bookKey: {json.dumps(book_key)},
    ts: Date.now()
  }}));
}} catch (e) {{}}
</script>
{PWA_STANDALONE_NAV_SCRIPT}
</body>
</html>"""


def render_sync_result_html(book_title: str, chapter_title: str, chapter_url: str, auto_return: bool) -> str:
    esc = html.escape
    auto_js = (
        f'<script>setTimeout(function(){{ window.location.replace({json.dumps(chapter_url)}); }}, 900);</script>'
        if auto_return and is_safe_http_url(chapter_url)
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
{PWA_THEME_COLOR_AUTO}
<title>已同步到 VPS 书架</title>
<style>
  body {{ font-family: -apple-system, sans-serif; background: #f6f1e7; color: #2b241d; margin: 0; padding: calc(env(safe-area-inset-top, 0px) + 36px) 20px calc(env(safe-area-inset-bottom, 0px) + 20px); text-align: center; }}
  .card {{ max-width: 420px; margin: 0 auto; background: #fffdf8; border-radius: 16px; padding: 24px; box-shadow: 0 4px 16px rgba(0,0,0,0.06); }}
  h1 {{ font-size: 19px; margin: 0 0 8px; }}
  p {{ font-size: 14px; color: #6e6253; line-height: 1.6; }}
  .actions {{ display: flex; gap: 10px; margin-top: 18px; }}
  a {{ flex: 1; padding: 12px; border-radius: 10px; text-decoration: none; font-weight: 600; font-size: 14px; }}
  .primary {{ background: #9a5b13; color: #fff; }}
  .secondary {{ background: #efe7d8; color: #2b241d; }}
</style>
{auto_js}
</head>
<body>
  <div class="card">
    <h1>已同步到 VPS 书架</h1>
    <p><strong>{esc(book_title)}</strong><br>{esc(chapter_title)}</p>
    <p>{"正在自动返回阅读页面..." if auto_return else "进度已保存。"}</p>
    <div class="actions">
      <a class="primary" href="{esc(chapter_url)}">继续阅读</a>
      <a class="secondary" href="/?home=1" data-go-home="1">查看书架</a>
    </div>
  </div>
</body>
</html>"""


def _chapter_paragraphs(content_text: str) -> list[str]:
    return [line.strip() for line in (content_text or "").splitlines() if line.strip()]


def build_cache_payload(row: dict, prev_cached_url: str = "", next_cached_url: str = "") -> dict:
    toc_page = int(row.get("_toc_page") or 1)
    toc_href = "/book?" + urllib.parse.urlencode({"key": row["book_key"], "page": str(toc_page)})
    return {
        "ok": True,
        "book_key": row["book_key"],
        "book_title": row["book_title"],
        "chapter_title": row["chapter_title"],
        "chapter_url": row["chapter_url"],
        "paragraphs": _chapter_paragraphs(row.get("content_text") or ""),
        "prev_cached_url": prev_cached_url or "",
        "next_cached_url": next_cached_url or "",
        "toc_page": toc_page,
        "toc_href": toc_href,
        "chapter_index": int(row.get("_chapter_index") or 1),
        "total_cached": int(row.get("_total_cached") or 1),
    }


def render_cached_chapter_html(row: dict, prev_cached_url: str = "", next_cached_url: str = "") -> str:
    esc = html.escape
    payload = build_cache_payload(row, prev_cached_url, next_cached_url)
    paragraphs_html = "".join(f"<p>{esc(p)}</p>" for p in payload["paragraphs"])
    toc_href = payload["toc_href"]
    prev_href = "/cache?" + urllib.parse.urlencode({"url": prev_cached_url}) if prev_cached_url else ""
    next_href = "/cache?" + urllib.parse.urlencode({"url": next_cached_url}) if next_cached_url else ""
    progress_text = f"离线 {payload['chapter_index']}/{payload['total_cached']} 章"
    initial_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    prev_btn = (
        f'<a id="r-foot-prev" class="nav-btn" data-nav="prev" href="{esc(prev_href)}">上一章</a>'
        if prev_href
        else '<a id="r-foot-prev" class="nav-btn disabled" data-nav="prev" href="#" aria-disabled="true">上一章</a>'
    )
    next_btn = (
        f'<a id="r-foot-next" class="nav-btn primary" data-nav="next" href="{esc(next_href)}">下一章</a>'
        if next_href
        else '<a id="r-foot-next" class="nav-btn disabled" data-nav="next" href="#" aria-disabled="true">已到缓存末章</a>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
<meta name="theme-color" id="ncr-theme-color" content="#f6f1e7">
<title>{esc(row["chapter_title"])} - 离线阅读</title>
<script>
(function(){{
  var THEMES = {{
    paper: '#f6f1e7',
    green: '#cce8cf',
    light: '#ffffff',
    oled: '#000000'
  }};
  try {{
    var raw = localStorage.getItem('ncr_offline_settings_v1');
    var s = raw ? JSON.parse(raw) : {{}};
    var theme = s.theme;
    if (!theme || !THEMES[theme]) {{
      theme = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'oled' : 'paper';
    }}
    document.documentElement.setAttribute('data-theme', theme);
    var meta = document.getElementById('ncr-theme-color');
    if (meta) meta.setAttribute('content', THEMES[theme]);
  }} catch (e) {{}}
}})();
</script>
<style>
  :root, html[data-theme="paper"] {{
    --bg: #f6f1e7; --text: #2b241d; --muted: #7c6f5e; --bar-bg: rgba(240, 232, 217, 0.94);
    --card: #efe7d8; --border: rgba(90,72,48,0.14); --accent: #9a5b13; --btn: #e8decb;
  }}
  html[data-theme="green"] {{
    --bg: #cce8cf; --text: #1e3322; --muted: #4d6b53; --bar-bg: rgba(193, 226, 197, 0.94);
    --card: #bfe0c3; --border: rgba(30,51,34,0.14); --accent: #1b6b3a; --btn: #b5dbb9;
  }}
  html[data-theme="light"] {{
    --bg: #ffffff; --text: #1c1c1e; --muted: #6e6e73; --bar-bg: rgba(247, 247, 249, 0.94);
    --card: #f2f2f7; --border: rgba(0,0,0,0.10); --accent: #0066cc; --btn: #ebebf0;
  }}
  html[data-theme="oled"] {{
    --bg: #000000; --text: #b8b8be; --muted: #73737a; --bar-bg: rgba(20, 20, 22, 0.94);
    --card: #161618; --border: rgba(255,255,255,0.12); --accent: #5ea1ff; --btn: #222226;
  }}
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
  html, body {{
    margin: 0; padding: 0; background: var(--bg); color: var(--text);
    touch-action: manipulation;
    transition: background-color 0.16s ease, color 0.16s ease;
  }}
  body {{
    font-family: var(--reader-font, -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif);
    min-height: 100vh;
    padding: calc(env(safe-area-inset-top, 0px) + 12px) calc(env(safe-area-inset-right, 0px) + 20px) calc(env(safe-area-inset-bottom, 0px) + 40px) calc(env(safe-area-inset-left, 0px) + 20px);
  }}
  .wrap {{ max-width: 720px; margin: 0 auto; }}
  .status-line {{
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    font-size: 12px; color: var(--muted); opacity: 0.82; margin-bottom: 14px;
    white-space: nowrap; overflow: hidden;
  }}
  .status-line .book-name {{ overflow: hidden; text-overflow: ellipsis; }}
  h1 {{
    font-size: calc(var(--reader-fs, 19px) + 5px); line-height: 1.38; margin: 0 0 20px;
    padding-bottom: 12px; border-bottom: 1px solid var(--border); font-weight: 700;
    word-break: break-word;
  }}
  article p {{
    font-size: var(--reader-fs, 19px); line-height: 1.85; text-indent: 2em;
    margin: 0 0 0.95em; text-align: justify; word-break: break-word;
  }}
  #r-tail-spacer {{ height: 0px; width: 100%; }}
  .nav-row {{
    display: flex; gap: 10px; margin-top: 28px; padding-top: 18px;
    border-top: 1px solid var(--border);
  }}
  .nav-btn {{
    flex: 1; min-height: 44px; display: inline-flex; align-items: center; justify-content: center;
    border-radius: 11px; border: 1px solid var(--border); background: var(--btn);
    color: var(--text); text-decoration: none; font-size: 15px; font-weight: 600; cursor: pointer;
  }}
  .nav-btn.primary {{ background: var(--accent); color: #fff; border-color: transparent; }}
  .nav-btn.disabled {{ opacity: 0.38; pointer-events: none; }}

  /* 呼出式顶部 & 底部工具栏 */
  .r-topbar, .r-bottombar {{
    position: fixed; left: 0; right: 0; z-index: 50;
    background: var(--bar-bg);
    -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px);
    transition: transform 0.22s ease, opacity 0.2s ease;
    opacity: 0; pointer-events: none;
  }}
  .r-topbar {{
    top: 0; border-bottom: 1px solid var(--border);
    padding: calc(env(safe-area-inset-top, 0px) + 8px) calc(env(safe-area-inset-right, 0px) + 12px) 10px calc(env(safe-area-inset-left, 0px) + 12px);
    transform: translateY(-100%);
    display: flex; align-items: center; gap: 8px;
  }}
  .r-topbar.visible {{ transform: translateY(0); opacity: 1; pointer-events: auto; }}
  .r-topbar-title {{
    flex: 1; min-width: 0; text-align: center; font-size: 14px; font-weight: 600;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }}
  .r-bottombar {{
    bottom: 0; border-top: 1px solid var(--border);
    padding: 10px calc(env(safe-area-inset-right, 0px) + 12px) calc(env(safe-area-inset-bottom, 0px) + 10px) calc(env(safe-area-inset-left, 0px) + 12px);
    transform: translateY(100%);
    display: flex; gap: 8px; align-items: center;
  }}
  .r-bottombar.visible {{ transform: translateY(0); opacity: 1; pointer-events: auto; }}
  .tb-btn {{
    display: inline-flex; align-items: center; justify-content: center; min-height: 36px;
    padding: 0 11px; border-radius: 9px; border: 1px solid var(--border);
    background: var(--btn); color: var(--text); text-decoration: none; font-size: 13px; font-weight: 600;
    white-space: nowrap; cursor: pointer;
  }}
  .tb-btn.primary {{ background: var(--accent); color: #fff; border-color: transparent; }}
  .tb-btn.disabled {{ opacity: 0.38; pointer-events: none; }}
  .r-bottombar .tb-btn {{ flex: 1; min-height: 40px; font-size: 14px; }}

  /* 设置抽屉 */
  .r-sheet {{
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 60;
    background: var(--card); border-top: 1px solid var(--border);
    border-radius: 18px 18px 0 0;
    padding: 16px calc(env(safe-area-inset-right, 0px) + 16px) calc(env(safe-area-inset-bottom, 0px) + 18px) calc(env(safe-area-inset-left, 0px) + 16px);
    transform: translateY(110%); transition: transform 0.22s ease;
    box-shadow: 0 -8px 28px rgba(0,0,0,0.16);
    max-width: 720px; margin: 0 auto;
  }}
  .r-sheet.visible {{ transform: translateY(0); }}
  .sheet-head {{
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 14px; font-size: 15px; font-weight: 700;
  }}
  .sheet-row {{
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    margin-bottom: 12px; font-size: 14px;
  }}
  .sheet-row:last-child {{ margin-bottom: 0; }}
  .sheet-label {{ color: var(--muted); flex-shrink: 0; }}
  .seg-group {{ display: flex; gap: 6px; flex: 1; justify-content: flex-end; flex-wrap: wrap; }}
  .seg-btn {{
    min-height: 34px; padding: 0 11px; border-radius: 8px;
    border: 1px solid var(--border); background: var(--btn); color: var(--text);
    font-size: 13px; font-weight: 600; cursor: pointer;
  }}
  .seg-btn.active {{ background: var(--accent); color: #fff; border-color: transparent; }}
  .fs-val {{ min-width: 44px; text-align: center; font-weight: 700; font-size: 14px; line-height: 34px; }}

  /* Toast 提示 */
  .r-toast {{
    position: fixed; left: 50%; bottom: calc(env(safe-area-inset-bottom, 0px) + 74px);
    transform: translateX(-50%) translateY(10px); opacity: 0; pointer-events: none;
    background: rgba(28, 28, 30, 0.88); color: #fff; padding: 8px 15px; border-radius: 999px;
    font-size: 13px; font-weight: 600; z-index: 80; transition: opacity 0.2s, transform 0.2s;
    white-space: nowrap; max-width: 86vw; overflow: hidden; text-overflow: ellipsis;
  }}
  .r-toast.show {{ opacity: 1; transform: translateX(-50%) translateY(0); }}
</style>
</head>
<body>
  <header class="r-topbar" id="r-topbar">
    <a class="tb-btn" href="/?home=1" data-go-home="1">← 书架</a>
    <div class="r-topbar-title" id="r-topbar-title">{esc(row["chapter_title"])}</div>
    <a class="tb-btn" id="r-origin-link" href="{esc(row["chapter_url"])}" target="_blank" rel="noopener noreferrer">原站</a>
  </header>

  <main class="wrap" id="r-main">
    <div class="status-line">
      <span class="book-name" id="r-book-name">{esc(row["book_title"])}</span>
      <span id="r-progress-text">{esc(progress_text)}</span>
    </div>
    <h1 id="r-title">{esc(row["chapter_title"])}</h1>
    <article id="r-content">{paragraphs_html}</article>
    <div id="r-tail-spacer"></div>
    <div class="nav-row">
      {prev_btn}
      <a id="r-foot-toc" class="nav-btn" href="{esc(toc_href)}">目录</a>
      {next_btn}
    </div>
  </main>

  <footer class="r-bottombar" id="r-bottombar">
    <a id="r-bar-prev" class="tb-btn{' disabled' if not prev_href else ''}" data-nav="prev" href="{esc(prev_href or '#')}">上一章</a>
    <a id="r-bar-toc" class="tb-btn" href="{esc(toc_href)}">目录</a>
    <button id="r-bar-settings" type="button" class="tb-btn">设置</button>
    <a id="r-bar-next" class="tb-btn primary{' disabled' if not next_href else ''}" data-nav="next" href="{esc(next_href or '#')}">下一章</a>
  </footer>

  <section class="r-sheet" id="r-sheet" aria-hidden="true">
    <div class="sheet-head">
      <span>阅读设置</span>
      <button type="button" class="seg-btn" id="r-sheet-close">完成</button>
    </div>
    <div class="sheet-row">
      <span class="sheet-label">主题配色</span>
      <div class="seg-group" id="r-theme-group">
        <button type="button" class="seg-btn" data-set-theme="paper">羊皮纸</button>
        <button type="button" class="seg-btn" data-set-theme="green">豆沙绿</button>
        <button type="button" class="seg-btn" data-set-theme="light">纯净白</button>
        <button type="button" class="seg-btn" data-set-theme="oled">OLED 黑</button>
      </div>
    </div>
    <div class="sheet-row">
      <span class="sheet-label">字号大小</span>
      <div class="seg-group">
        <button type="button" class="seg-btn" id="r-fs-dec">A-</button>
        <span class="fs-val" id="r-fs-val">19px</span>
        <button type="button" class="seg-btn" id="r-fs-inc">A+</button>
      </div>
    </div>
    <div class="sheet-row">
      <span class="sheet-label">字体风格</span>
      <div class="seg-group" id="r-font-group">
        <button type="button" class="seg-btn" data-set-font="sans">黑体</button>
        <button type="button" class="seg-btn" data-set-font="serif">宋体</button>
        <button type="button" class="seg-btn" data-set-font="kai">楷体</button>
      </div>
    </div>
    <div class="sheet-row">
      <span class="sheet-label">点击翻屏</span>
      <div class="seg-group">
        <button type="button" class="seg-btn" id="r-tap-toggle">已开启</button>
      </div>
    </div>
  </section>

  <div class="r-toast" id="r-toast"></div>

<script>
(function(){{
  var LAST_KEY = 'ncr_pwa_last_view_v1';
  var SESS_KEY = 'ncr_pwa_session_v1';
  var SETTINGS_KEY = 'ncr_offline_settings_v1';
  var SCROLL_KEY = 'ncr_offline_scroll_v1';

  var THEME_COLORS = {{ paper: '#f6f1e7', green: '#cce8cf', light: '#ffffff', oled: '#000000' }};
  var FONTS = {{
    sans: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
    serif: '"Songti SC", "Noto Serif CJK SC", "Source Han Serif SC", "SimSun", Georgia, serif',
    kai: '"Kaiti SC", "STKaiti", "KaiTi", "BiauKai", serif'
  }};

  var state = {initial_json};
  var prefetchCache = new Map();
  var loadingChapter = false;
  var barsVisible = false;
  var sheetVisible = false;
  var toastTimer = null;
  var scrollSaveTimer = null;

  var elTopbar = document.getElementById('r-topbar');
  var elBottombar = document.getElementById('r-bottombar');
  var elSheet = document.getElementById('r-sheet');
  var elTopTitle = document.getElementById('r-topbar-title');
  var elOriginLink = document.getElementById('r-origin-link');
  var elBookName = document.getElementById('r-book-name');
  var elProgressText = document.getElementById('r-progress-text');
  var elTitle = document.getElementById('r-title');
  var elContent = document.getElementById('r-content');
  var elTailSpacer = document.getElementById('r-tail-spacer');
  var elFootPrev = document.getElementById('r-foot-prev');
  var elFootToc = document.getElementById('r-foot-toc');
  var elFootNext = document.getElementById('r-foot-next');
  var elBarPrev = document.getElementById('r-bar-prev');
  var elBarToc = document.getElementById('r-bar-toc');
  var elBarNext = document.getElementById('r-bar-next');
  var elToast = document.getElementById('r-toast');

  function loadSettings() {{
    var defTheme = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'oled' : 'paper';
    var base = {{ theme: defTheme, fontSize: 19, fontFamily: 'sans', tapToPage: true }};
    try {{
      var raw = localStorage.getItem(SETTINGS_KEY);
      if (raw) {{
        var parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {{
          if (THEME_COLORS[parsed.theme]) base.theme = parsed.theme;
          if (typeof parsed.fontSize === 'number') base.fontSize = Math.max(15, Math.min(28, Math.round(parsed.fontSize)));
          if (FONTS[parsed.fontFamily]) base.fontFamily = parsed.fontFamily;
          if (typeof parsed.tapToPage === 'boolean') base.tapToPage = parsed.tapToPage;
        }}
      }}
    }} catch (e) {{}}
    return base;
  }}

  var settings = loadSettings();

  function saveSettings() {{
    try {{ localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); }} catch (e) {{}}
  }}

  function applySettings() {{
    document.documentElement.setAttribute('data-theme', settings.theme);
    document.documentElement.style.setProperty('--reader-fs', settings.fontSize + 'px');
    document.documentElement.style.setProperty('--reader-font', FONTS[settings.fontFamily] || FONTS.sans);
    var meta = document.getElementById('ncr-theme-color');
    if (meta && THEME_COLORS[settings.theme]) meta.setAttribute('content', THEME_COLORS[settings.theme]);
    var fsVal = document.getElementById('r-fs-val');
    if (fsVal) fsVal.textContent = settings.fontSize + 'px';
    var tapBtn = document.getElementById('r-tap-toggle');
    if (tapBtn) {{
      tapBtn.textContent = settings.tapToPage ? '已开启' : '已关闭';
      tapBtn.classList.toggle('active', !!settings.tapToPage);
    }}
    document.querySelectorAll('[data-set-theme]').forEach(function(b) {{
      b.classList.toggle('active', b.getAttribute('data-set-theme') === settings.theme);
    }});
    document.querySelectorAll('[data-set-font]').forEach(function(b) {{
      b.classList.toggle('active', b.getAttribute('data-set-font') === settings.fontFamily);
    }});
  }}

  function showToast(msg) {{
    if (!elToast) return;
    elToast.textContent = msg;
    elToast.classList.add('show');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function() {{ elToast.classList.remove('show'); }}, 1600);
  }}

  function setBars(visible) {{
    barsVisible = !!visible;
    elTopbar.classList.toggle('visible', barsVisible);
    elBottombar.classList.toggle('visible', barsVisible);
    if (!barsVisible) setSheet(false);
  }}

  function setSheet(visible) {{
    sheetVisible = !!visible;
    elSheet.classList.toggle('visible', sheetVisible);
    elSheet.setAttribute('aria-hidden', sheetVisible ? 'false' : 'true');
  }}

  function cachePageHref(chUrl) {{
    return '/cache?url=' + encodeURIComponent(chUrl);
  }}

  function recordLastView() {{
    try {{
      sessionStorage.setItem(SESS_KEY, '1');
      localStorage.setItem(LAST_KEY, JSON.stringify({{
        type: 'cache',
        url: cachePageHref(state.chapter_url),
        bookKey: state.book_key,
        ts: Date.now()
      }}));
    }} catch (e) {{}}
  }}

  function loadScrollMap() {{
    try {{
      var raw = localStorage.getItem(SCROLL_KEY);
      var map = raw ? JSON.parse(raw) : {{}};
      return (map && typeof map === 'object') ? map : {{}};
    }} catch (e) {{ return {{}}; }}
  }}

  function saveScrollPos(immediate) {{
    var doSave = function() {{
      try {{
        var map = loadScrollMap();
        map[state.chapter_url] = {{ y: Math.max(0, Math.round(window.scrollY || 0)), ts: Date.now() }};
        var keys = Object.keys(map);
        if (keys.length > 30) {{
          keys.sort(function(a, b) {{ return (map[a].ts || 0) - (map[b].ts || 0); }});
          for (var i = 0; i < keys.length - 30; i++) delete map[keys[i]];
        }}
        localStorage.setItem(SCROLL_KEY, JSON.stringify(map));
      }} catch (e) {{}}
    }};
    if (immediate) {{
      if (scrollSaveTimer) {{ clearTimeout(scrollSaveTimer); scrollSaveTimer = null; }}
      doSave();
      return;
    }}
    if (scrollSaveTimer) clearTimeout(scrollSaveTimer);
    scrollSaveTimer = setTimeout(doSave, 240);
  }}

  function restoreInitialScroll() {{
    var map = loadScrollMap();
    var rec = map[state.chapter_url];
    if (rec && rec.y > 40) {{
      requestAnimationFrame(function() {{
        window.scrollTo(0, rec.y);
      }});
    }}
  }}

  function reportProgress(data) {{
    try {{
      fetch('/api/progress', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        keepalive: true,
        body: JSON.stringify({{
          book_key: data.book_key,
          chapter_title: data.chapter_title,
          chapter_url: data.chapter_url
        }})
      }}).catch(function() {{}});
    }} catch (e) {{}}
  }}

  function setNavBtn(el, targetUrl, disabledText, enabledText) {{
    if (!el) return;
    if (targetUrl) {{
      el.setAttribute('href', cachePageHref(targetUrl));
      el.classList.remove('disabled');
      el.removeAttribute('aria-disabled');
      if (enabledText) el.textContent = enabledText;
    }} else {{
      el.setAttribute('href', '#');
      el.classList.add('disabled');
      el.setAttribute('aria-disabled', 'true');
      if (disabledText) el.textContent = disabledText;
    }}
  }}

  function prefetchNext() {{
    var nextUrl = state.next_cached_url;
    if (!nextUrl || prefetchCache.has(nextUrl)) return;
    fetch('/api/cache?url=' + encodeURIComponent(nextUrl) + '&sync=0')
      .then(function(r) {{ return r.ok ? r.json() : null; }})
      .then(function(data) {{
        if (data && data.ok) {{
          if (prefetchCache.size >= 5) {{
            var firstKey = prefetchCache.keys().next().value;
            prefetchCache.delete(firstKey);
          }}
          prefetchCache.set(nextUrl, data);
        }}
      }})
      .catch(function() {{}});
  }}

  function renderChapter(data, fromPrefetch) {{
    state = data;
    document.title = data.chapter_title + ' - 离线阅读';
    elTopTitle.textContent = data.chapter_title;
    elBookName.textContent = data.book_title;
    elProgressText.textContent = '离线 ' + data.chapter_index + '/' + data.total_cached + ' 章';
    elTitle.textContent = data.chapter_title;
    elOriginLink.setAttribute('href', data.chapter_url);
    elFootToc.setAttribute('href', data.toc_href);
    elBarToc.setAttribute('href', data.toc_href);

    var frag = document.createDocumentFragment();
    (data.paragraphs || []).forEach(function(line) {{
      var p = document.createElement('p');
      p.textContent = line;
      frag.appendChild(p);
    }});
    elContent.innerHTML = '';
    elContent.appendChild(frag);
    elTailSpacer.style.height = '0px';

    setNavBtn(elFootPrev, data.prev_cached_url, '上一章', '上一章');
    setNavBtn(elBarPrev, data.prev_cached_url, '上一章', '上一章');
    setNavBtn(elFootNext, data.next_cached_url, '已到缓存末章', '下一章');
    setNavBtn(elBarNext, data.next_cached_url, '末章', '下一章');

    setBars(false);
    window.scrollTo(0, 0);
    if (window.history && window.history.replaceState) {{
      window.history.replaceState(null, '', cachePageHref(data.chapter_url));
    }}
    recordLastView();
    saveScrollPos(true);
    if (fromPrefetch) {{
      reportProgress(data);
    }}
    prefetchNext();
  }}

  function switchChapter(dir) {{
    if (loadingChapter) return;
    var targetUrl = dir === 'prev' ? state.prev_cached_url : state.next_cached_url;
    if (!targetUrl) {{
      showToast(dir === 'prev' ? '已经是缓存首章' : '已到缓存末章');
      return;
    }}
    if (prefetchCache.has(targetUrl)) {{
      var cached = prefetchCache.get(targetUrl);
      prefetchCache.delete(targetUrl);
      renderChapter(cached, true);
      return;
    }}
    loadingChapter = true;
    fetch('/api/cache?url=' + encodeURIComponent(targetUrl))
      .then(function(r) {{
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      }})
      .then(function(data) {{
        loadingChapter = false;
        if (data && data.ok) {{
          renderChapter(data, false);
        }} else {{
          window.location.href = cachePageHref(targetUrl);
        }}
      }})
      .catch(function() {{
        loadingChapter = false;
        window.location.href = cachePageHref(targetUrl);
      }});
  }}

  function collectTextLineRects() {{
    var rects = [];
    if (!elContent || !document.createRange) return rects;
    var walker = document.createTreeWalker(elContent, NodeFilter.SHOW_TEXT, null);
    var node;
    var range = document.createRange();
    while ((node = walker.nextNode())) {{
      if (!node.nodeValue || !node.nodeValue.trim()) continue;
      range.selectNodeContents(node);
      var list = range.getClientRects();
      for (var i = 0; i < list.length; i++) {{
        var r = list[i];
        if (r.height > 4 && r.width > 1) {{
          rects.push({{ top: r.top, bottom: r.bottom }});
        }}
      }}
    }}
    rects.sort(function(a, b) {{ return a.top - b.top; }});
    // 合并同一行的多个片段
    var merged = [];
    for (var j = 0; j < rects.length; j++) {{
      var cur = rects[j];
      if (!merged.length || Math.abs(cur.top - merged[merged.length - 1].top) > 6) {{
        merged.push({{ top: cur.top, bottom: cur.bottom }});
      }} else {{
        merged[merged.length - 1].bottom = Math.max(merged[merged.length - 1].bottom, cur.bottom);
      }}
    }}
    return merged;
  }}

  function pageScroll(direction) {{
    var h = window.innerHeight || document.documentElement.clientHeight || 640;
    var visibleTop = 18;
    var visibleBottom = h - 18;
    var lines = collectTextLineRects();
    var curScroll = window.scrollY || 0;
    var maxScroll = Math.max(0, (document.documentElement.scrollHeight || 0) - h);
    var nearBottom = curScroll >= maxScroll - 16;

    if (direction > 0) {{
      if (nearBottom) {{
        switchChapter('next');
        return;
      }}
      var targetLine = null;
      for (var i = 0; i < lines.length; i++) {{
        var r = lines[i];
        if (r.top < visibleBottom && r.bottom > visibleBottom - 2) {{
          targetLine = r;
          break;
        }}
      }}
      if (!targetLine) {{
        for (var k = lines.length - 1; k >= 0; k--) {{
          var r2 = lines[k];
          if (r2.top >= visibleTop && r2.bottom <= visibleBottom + 2) {{
            targetLine = r2;
            break;
          }}
        }}
      }}
      var delta = targetLine
        ? Math.round(targetLine.top - visibleTop)
        : Math.round(visibleBottom - visibleTop - 24);
      if (delta <= 12) {{
        window.scrollBy({{ top: Math.max(60, Math.round(visibleBottom - visibleTop - 24)), behavior: 'smooth' }});
        return;
      }}
      var neededScroll = curScroll + delta;
      if (elTailSpacer && neededScroll > maxScroll) {{
        var curH = parseFloat(elTailSpacer.style.height) || 0;
        elTailSpacer.style.height = Math.ceil(curH + (neededScroll - maxScroll)) + 'px';
      }}
      window.scrollBy({{ top: delta, behavior: 'smooth' }});
    }} else {{
      if (curScroll <= 4) {{
        switchChapter('prev');
        return;
      }}
      var firstLine = null;
      for (var m = 0; m < lines.length; m++) {{
        var r3 = lines[m];
        if (r3.top >= Math.max(0, visibleTop - 5) && r3.bottom <= visibleBottom + 2) {{
          firstLine = r3;
          break;
        }}
      }}
      var deltaUp = firstLine
        ? -Math.round(visibleBottom - firstLine.bottom)
        : -Math.round(visibleBottom - visibleTop - 24);
      window.scrollBy({{
        top: deltaUp < -12 ? deltaUp : -Math.round(visibleBottom - visibleTop - 24),
        behavior: 'smooth'
      }});
    }}
  }}

  // 绑定事件
  document.addEventListener('click', function(e) {{
    var target = e.target;
    if (!target || !target.closest) return;

    var navEl = target.closest('[data-nav]');
    if (navEl) {{
      e.preventDefault();
      if (!navEl.classList.contains('disabled')) {{
        switchChapter(navEl.getAttribute('data-nav'));
      }}
      return;
    }}

    if (target.closest('#r-bar-settings')) {{
      setSheet(!sheetVisible);
      return;
    }}
    if (target.closest('#r-sheet-close')) {{
      setSheet(false);
      return;
    }}

    var themeBtn = target.closest('[data-set-theme]');
    if (themeBtn) {{
      settings.theme = themeBtn.getAttribute('data-set-theme');
      applySettings();
      saveSettings();
      return;
    }}
    var fontBtn = target.closest('[data-set-font]');
    if (fontBtn) {{
      settings.fontFamily = fontBtn.getAttribute('data-set-font');
      applySettings();
      saveSettings();
      return;
    }}
    if (target.closest('#r-fs-dec')) {{
      settings.fontSize = Math.max(15, settings.fontSize - 1);
      applySettings();
      saveSettings();
      return;
    }}
    if (target.closest('#r-fs-inc')) {{
      settings.fontSize = Math.min(28, settings.fontSize + 1);
      applySettings();
      saveSettings();
      return;
    }}
    if (target.closest('#r-tap-toggle')) {{
      settings.tapToPage = !settings.tapToPage;
      applySettings();
      saveSettings();
      return;
    }}

    // 工具栏、设置抽屉、链接、按钮内的点击不触发热区
    if (target.closest('#r-topbar, #r-bottombar, #r-sheet, a, button, input, select')) {{
      return;
    }}

    var sel = window.getSelection ? window.getSelection().toString() : '';
    if (sel && sel.trim().length > 0) return;

    if (sheetVisible) {{
      setSheet(false);
      setBars(false);
      return;
    }}
    if (barsVisible) {{
      setBars(false);
      return;
    }}

    var h = window.innerHeight || document.documentElement.clientHeight || 640;
    var ratio = e.clientY / Math.max(1, h);
    if (!settings.tapToPage) {{
      setBars(true);
      return;
    }}
    if (ratio < 0.30) {{
      pageScroll(-1);
    }} else if (ratio <= 0.50) {{
      setBars(true);
    }} else {{
      pageScroll(1);
    }}
  }});

  window.addEventListener('scroll', function() {{
    saveScrollPos(false);
  }}, {{ passive: true }});

  window.addEventListener('pagehide', function() {{
    saveScrollPos(true);
    recordLastView();
  }});

  document.addEventListener('visibilitychange', function() {{
    if (document.visibilityState === 'hidden') {{
      saveScrollPos(true);
      recordLastView();
    }}
  }});

  applySettings();
  recordLastView();
  restoreInitialScroll();
  prefetchNext();
}})();
</script>
{PWA_STANDALONE_NAV_SCRIPT}
</body>
</html>"""


def make_handler(store: BookshelfStore, script_path: str):
    class BookshelfHandler(BaseHTTPRequestHandler):
        timeout = 15

        def _send_bytes(self, status: int, data: bytes, content_type: str, extra_headers=None, head_only=False):
            headers = dict(extra_headers or {})
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            is_binary_image = content_type.startswith("image/")
            if (
                not is_binary_image
                and "gzip" in accept_enc
                and len(data) >= 512
                and "Content-Encoding" not in headers
            ):
                data = gzip.compress(data, compresslevel=6)
                headers["Content-Encoding"] = "gzip"
                headers["Vary"] = "Accept-Encoding"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if not any(k.lower() == "cache-control" for k in headers):
                self.send_header("Cache-Control", "no-store")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if not head_only:
                self.wfile.write(data)

        def _send_html(self, status: int, body: str, head_only=False):
            self._send_bytes(status, body.encode("utf-8"), "text/html; charset=utf-8", head_only=head_only)

        def _send_json(self, status: int, obj: dict, head_only=False, compact=False, content_type="application/json; charset=utf-8", extra_headers=None):
            text = (
                json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                if compact
                else json.dumps(obj, ensure_ascii=False)
            )
            hdrs = {"Access-Control-Allow-Origin": "*"}
            if extra_headers:
                hdrs.update(extra_headers)
            self._send_bytes(
                status,
                text.encode("utf-8"),
                content_type,
                extra_headers=hdrs,
                head_only=head_only,
            )

        def _send_redirect(self, status: int, location: str):
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _decode_form_bytes(self, val: str) -> str:
            raw_bytes = urllib.parse.unquote_to_bytes(val.replace("+", " "))
            for enc in ("utf-8", "gb18030", "big5"):
                try:
                    return raw_bytes.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw_bytes.decode("utf-8", "replace")

        def _read_post_params(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 2 * 1024 * 1024:
                return {}
            raw_bytes = self.rfile.read(length)
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                try:
                    data = json.loads(raw_bytes.decode("utf-8", "replace"))
                    return data if isinstance(data, dict) else {}
                except Exception:
                    return {}
            raw_text = raw_bytes.decode("latin-1")
            out = {}
            for pair in raw_text.split("&"):
                if not pair:
                    continue
                if "=" in pair:
                    k_raw, v_raw = pair.split("=", 1)
                else:
                    k_raw, v_raw = pair, ""
                out[self._decode_form_bytes(k_raw)] = self._decode_form_bytes(v_raw)

            if "payload_b64" in out and out["payload_b64"]:
                try:
                    decoded = base64.b64decode(out["payload_b64"]).decode("utf-8")
                    data = json.loads(decoded)
                    if isinstance(data, dict):
                        return data
                except Exception:
                    pass
            return out

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_HEAD(self):
            self._handle_get(head_only=True)

        def do_GET(self):
            self._handle_get(head_only=False)

        def _handle_get(self, head_only=False):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                q = qs.get("q", [""])[0]
                notice = qs.get("notice", [""])[0]
                books = store.list_books(q)
                self._send_html(200, render_bookshelf_html(books, q, notice), head_only=head_only)
                return

            if parsed.path == "/manifest.json":
                self._send_json(
                    200,
                    build_manifest_dict(),
                    head_only=head_only,
                    content_type="application/manifest+json; charset=utf-8",
                    extra_headers={"Cache-Control": "no-cache"},
                )
                return

            if parsed.path in ("/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"):
                size_map = {
                    "/apple-touch-icon.png": 180,
                    "/icon-192.png": 192,
                    "/icon-512.png": 512,
                }
                png_data = get_app_icon_png(size_map[parsed.path])
                self._send_bytes(
                    200,
                    png_data,
                    "image/png",
                    extra_headers={"Cache-Control": "public, max-age=86400"},
                    head_only=head_only,
                )
                return

            if parsed.path == "/read":
                book_key = qs.get("key", [""])[0]
                target = store.resolve_read_target(book_key)
                if not target:
                    self._send_html(404, render_not_found_html("未找到该书籍"), head_only=head_only)
                    return
                if target["mode"] == "cache" and target.get("url"):
                    loc = "/cache?" + urllib.parse.urlencode({"url": target["url"]})
                    self._send_redirect(302, loc)
                    return
                if target.get("url") and is_safe_http_url(target["url"]):
                    self._send_redirect(302, target["url"])
                    return
                self._send_redirect(302, "/book?" + urllib.parse.urlencode({"key": book_key}))
                return

            if parsed.path == "/api/books":
                q = qs.get("q", [""])[0]
                self._send_json(200, {"ok": True, "books": store.list_books(q)}, head_only=head_only)
                return

            if parsed.path == "/book":
                book_key = qs.get("key", [""])[0]
                desc = qs.get("desc", ["0"])[0] == "1"
                q = qs.get("q", [""])[0]
                try:
                    page = int(qs.get("page", ["1"])[0])
                except ValueError:
                    page = 1
                try:
                    page_size = int(qs.get("size", ["50"])[0])
                except ValueError:
                    page_size = 50
                book = store.get_book(book_key)
                if not book:
                    self._send_html(404, render_not_found_html("未找到该书籍"), head_only=head_only)
                    return
                page_data = store.list_cached_chapters_page(
                    book_key,
                    page=page,
                    page_size=page_size,
                    desc=desc,
                    query=q,
                    current_url=book.get("chapter_url") or "",
                )
                self._send_html(
                    200,
                    render_book_toc_html(book, page_data, desc=desc, query=q),
                    head_only=head_only,
                )
                return

            if parsed.path == "/api/book":
                book_key = qs.get("key", [""])[0]
                lite = qs.get("lite", [""])[0].lower() in ("1", "true", "yes")
                book = store.get_book(book_key)
                if lite:
                    links = store.list_cached_chapter_links(book_key) if book else []
                    self._send_json(
                        200,
                        {"ok": True, "exists": bool(book), "count": len(links), "links": links},
                        head_only=head_only,
                        compact=True,
                    )
                    return
                if not book:
                    self._send_json(404, {"ok": False, "error": "not found"}, head_only=head_only)
                    return
                chapters = store.list_cached_chapters(book_key, desc=False)
                self._send_json(200, {"ok": True, "book": book, "chapters": chapters}, head_only=head_only)
                return

            if parsed.path == "/health":
                self._send_json(200, {"ok": True}, head_only=head_only)
                return

            if parsed.path == "/cache":
                ch_url = qs.get("url", [""])[0]
                should_sync = qs.get("sync", ["1"])[0].lower() not in ("0", "false", "no")
                row, prev_cached, next_cached = store.get_cached_chapter_with_neighbors(ch_url)
                if not row:
                    self._send_html(404, render_not_found_html("未找到该章节的离线缓存"), head_only=head_only)
                    return
                if not head_only and should_sync:
                    store.update_reading_progress(
                        row["book_key"], row["chapter_title"], row["chapter_url"]
                    )
                self._send_html(
                    200,
                    render_cached_chapter_html(row, prev_cached, next_cached),
                    head_only=head_only,
                )
                return

            if parsed.path == "/api/cache":
                ch_url = qs.get("url", [""])[0]
                should_sync = qs.get("sync", ["1"])[0].lower() not in ("0", "false", "no")
                row, prev_cached, next_cached = store.get_cached_chapter_with_neighbors(ch_url)
                if not row:
                    self._send_json(404, {"ok": False, "error": "not found"}, head_only=head_only)
                    return
                if not head_only and should_sync:
                    store.update_reading_progress(
                        row["book_key"], row["chapter_title"], row["chapter_url"]
                    )
                self._send_json(
                    200,
                    build_cache_payload(row, prev_cached, next_cached),
                    head_only=head_only,
                    compact=True,
                )
                return

            if parsed.path in ("/script", "/novel-clean-reader.user.js"):
                if not os.path.isfile(script_path):
                    self._send_html(404, render_not_found_html("脚本文件未部署", clear_last_view=False), head_only=head_only)
                    return
                with open(script_path, "rb") as f:
                    data = f.read()
                self._send_bytes(
                    200,
                    data,
                    "application/javascript; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": 'attachment; filename="novel-clean-reader.user.js"'
                    },
                    head_only=head_only,
                )
                return

            if parsed.path == "/sync":
                params = {k: v[0] for k, v in qs.items()}
                self._process_sync(params, want_json=False)
                return

            self.send_error(404)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            params = self._read_post_params()

            if parsed.path in ("/sync", "/api/sync"):
                want_json = parsed.path == "/api/sync" or (
                    "application/json" in (self.headers.get("Content-Type") or "").lower()
                )
                self._process_sync(params, want_json=want_json)
                return

            if parsed.path == "/api/progress":
                book_key = str(params.get("book_key") or "")
                chapter_title = str(params.get("chapter_title") or "")
                chapter_url = str(params.get("chapter_url") or "")
                if not book_key or not is_safe_http_url(chapter_url):
                    self._send_json(400, {"ok": False, "error": "invalid progress params"})
                    return
                updated = store.update_reading_progress(book_key, chapter_title, chapter_url)
                if not updated:
                    self._send_json(404, {"ok": False, "error": "book not found"})
                    return
                self._send_json(200, {"ok": True, "book_key": book_key, "chapter_url": chapter_url})
                return

            if parsed.path == "/pin":
                book_key = str(params.get("book_key") or "")
                if book_key:
                    store.toggle_pin(book_key)
                self._send_redirect(303, "/")
                return

            if parsed.path == "/delete":
                book_key = str(params.get("book_key") or "")
                if book_key:
                    store.delete_book(book_key)
                self._send_redirect(303, "/")
                return

            if parsed.path == "/cache/delete":
                ch_url = str(params.get("chapter_url") or "")
                book_key = str(params.get("book_key") or "")
                if ch_url:
                    book_key = store.delete_cached_chapter(ch_url) or book_key
                elif book_key:
                    store.clear_book_cache(book_key)
                if book_key:
                    self._send_redirect(303, "/book?" + urllib.parse.urlencode({"key": book_key}))
                else:
                    self._send_redirect(303, "/")
                return

            self.send_error(404)

        def _process_sync(self, params: dict, want_json: bool):
            chapter_url = str(params.get("chapter_url") or "")
            book_title = str(params.get("book_title") or "")
            chapter_title = str(params.get("chapter_title") or "")
            site_name = str(params.get("site_name") or "")
            catalog_url = str(params.get("catalog_url") or "")
            book_key = str(params.get("book_key") or "")
            content_text = str(params.get("content_text") or "")
            prev_url = str(params.get("prev_url") or "")
            next_url = str(params.get("next_url") or "")
            cache_only_raw = params.get("cache_only")
            cache_only = cache_only_raw in (True, "1", "true", "True")
            auto_return = str(params.get("return") or "") == "1"

            try:
                res = store.upsert_progress(
                    book_title=book_title,
                    chapter_title=chapter_title,
                    chapter_url=chapter_url,
                    site_name=site_name,
                    catalog_url=catalog_url,
                    book_key=book_key,
                    content_text=content_text,
                    prev_url=prev_url,
                    next_url=next_url,
                    cache_only=cache_only,
                )
            except ValueError:
                if want_json:
                    self._send_json(400, {"ok": False, "error": "invalid chapter_url"})
                else:
                    self._send_html(400, "<h3>无效的章节链接</h3><a href='/'>返回书架</a>")
                return

            if want_json:
                self._send_json(200, res)
            elif auto_return:
                self._send_html(
                    200,
                    render_sync_result_html(
                        book_title or "未命名书籍",
                        chapter_title or chapter_url,
                        chapter_url,
                        auto_return=True,
                    ),
                )
            else:
                self.send_response(303)
                self.send_header(
                    "Location",
                    "/?" + urllib.parse.urlencode({"notice": f"已保存《{book_title or '书籍'}》进度"}),
                )
                self.end_headers()

        def log_message(self, format, *args):
            pass

    return BookshelfHandler


def create_server(host: str, port: int, db_path: str, script_path: str):
    store = BookshelfStore(db_path)
    handler_cls = make_handler(store, script_path)
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    return server, store


def main():
    parser = argparse.ArgumentParser(description="Novel Clean Reader VPS Bookshelf Server")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--script", default=DEFAULT_SCRIPT_PATH)
    args = parser.parse_args()

    server, store = create_server(args.host, args.port, args.db, args.script)
    print(f"Novel Bookshelf listening on http://{args.host}:{args.port} (db={args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
