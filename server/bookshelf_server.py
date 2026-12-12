#!/usr/bin/env python3
"""
小说净读器 - VPS 轻量书架与多章离线缓存服务
仅依赖 Python 标准库（http.server + sqlite3），默认监听 Tailscale 内网地址 100.73.31.5:8090。
"""

import argparse
import base64
import gzip
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import struct
import sys
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)
import vocab_module  # noqa: E402
import bark_notifier as bark_module  # noqa: E402

DEFAULT_HOST = os.environ.get("NCR_HOST", "100.73.31.5")
DEFAULT_PORT = int(os.environ.get("NCR_PORT", "8090"))
DEFAULT_DB = os.environ.get("NCR_DB", "/opt/novel-reader/bookshelf.db")
DEFAULT_SCRIPT_PATH = os.environ.get(
    "NCR_SCRIPT_PATH", "/opt/novel-reader/novel-clean-reader.user.js"
)
DEFAULT_VAPID_PATH = os.environ.get("NCR_VAPID_PATH", "")
DEFAULT_VAPID_SUBJECT = os.environ.get(
    "NCR_VAPID_SUBJECT", "mailto:novelreader@example.com"
)

try:
    from pywebpush import WebPushException, webpush as _pywebpush_send
    from py_vapid import Vapid as _PyVapid
    from cryptography.hazmat.primitives import serialization as _crypto_serialization

    HAS_WEBPUSH = True
except ImportError:
    WebPushException = None
    _pywebpush_send = None
    _PyVapid = None
    _crypto_serialization = None
    HAS_WEBPUSH = False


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
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    endpoint TEXT PRIMARY KEY,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_settings (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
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
                canon = canonicalize_chapter_url(chapter_url)
                if canon and canon != chapter_url:
                    row = self._conn.execute(
                        "SELECT * FROM cached_chapters WHERE chapter_url = ?",
                        (canon,),
                    ).fetchone()
            if not row:
                return None, "", ""
            item = dict(row)
            actual_url = item["chapter_url"]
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
            if actual_url in urls:
                idx = urls.index(actual_url)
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

    def get_cached_chapters_batch(
        self, start_url: str, count: int = 10, include_start: bool = True
    ) -> list[dict]:
        """按阅读链顺序批量获取最多 count 章离线正文（默认 10 章，上限 200 章），用于客户端预缓存与全本下载。"""
        limit = max(1, min(200, int(count or 10)))
        if not start_url:
            return []
        with self._lock:
            start_row = self._conn.execute(
                "SELECT chapter_url, book_key FROM cached_chapters WHERE chapter_url = ?",
                (start_url,),
            ).fetchone()
            if not start_row:
                canon = canonicalize_chapter_url(start_url)
                if canon and canon != start_url:
                    start_row = self._conn.execute(
                        "SELECT chapter_url, book_key FROM cached_chapters WHERE chapter_url = ?",
                        (canon,),
                    ).fetchone()
            if not start_row:
                return []

            actual_start = start_row["chapter_url"]
            book_key = start_row["book_key"]

            ordered_rows = self._conn.execute(
                """
                SELECT chapter_url, prev_url, next_url
                FROM cached_chapters
                WHERE book_key = ?
                ORDER BY seq ASC, cached_at ASC
                """,
                (book_key,),
            ).fetchall()
            if not ordered_rows:
                return []

            urls = [r["chapter_url"] for r in ordered_rows]
            url_to_idx = {u: i for i, u in enumerate(urls)}
            link_map = {r["chapter_url"]: (r["prev_url"] or "", r["next_url"] or "") for r in ordered_rows}
            total_cached = len(urls)

            def resolve_prev(u: str) -> str:
                p, _ = link_map.get(u, ("", ""))
                if p and p in url_to_idx:
                    return p
                idx = url_to_idx.get(u, -1)
                return urls[idx - 1] if idx > 0 else ""

            def resolve_next(u: str) -> str:
                _, n = link_map.get(u, ("", ""))
                if n and n in url_to_idx:
                    return n
                idx = url_to_idx.get(u, -1)
                return urls[idx + 1] if 0 <= idx < total_cached - 1 else ""

            selected_urls: list[str] = []
            visited: set[str] = set()
            cur = actual_start if include_start else resolve_next(actual_start)
            while cur and cur not in visited and len(selected_urls) < limit:
                visited.add(cur)
                selected_urls.append(cur)
                cur = resolve_next(cur)

            if not selected_urls:
                return []

            placeholders = ",".join("?" for _ in selected_urls)
            fetched = self._conn.execute(
                f"SELECT * FROM cached_chapters WHERE chapter_url IN ({placeholders})",
                tuple(selected_urls),
            ).fetchall()
            by_url = {r["chapter_url"]: dict(r) for r in fetched}

            result = []
            for u in selected_urls:
                item = by_url.get(u)
                if not item:
                    continue
                idx = url_to_idx.get(u, 0)
                item["_total_cached"] = total_cached
                item["_chapter_index"] = idx + 1
                item["_toc_page"] = (idx // 50) + 1
                result.append(build_cache_payload(item, resolve_prev(u), resolve_next(u)))
            return result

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

    def upsert_push_subscription(
        self, endpoint: str, p256dh: str, auth: str, user_agent: str = ""
    ) -> dict:
        ep = (endpoint or "").strip()
        k_p256dh = (p256dh or "").strip()
        k_auth = (auth or "").strip()
        if not is_safe_http_url(ep) or not k_p256dh or not k_auth:
            raise ValueError("invalid push subscription")
        now = int(time.time())
        ua = (user_agent or "").strip()[:300]
        with self._lock:
            existing = self._conn.execute(
                "SELECT created_at FROM push_subscriptions WHERE endpoint = ?",
                (ep,),
            ).fetchone()
            created_at = int(existing["created_at"]) if existing else now
            self._conn.execute(
                """
                INSERT INTO push_subscriptions (endpoint, p256dh, auth, user_agent, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = CASE
                        WHEN excluded.user_agent != '' THEN excluded.user_agent
                        ELSE push_subscriptions.user_agent
                    END,
                    updated_at = excluded.updated_at
                """,
                (ep, k_p256dh, k_auth, ua, created_at, now),
            )
            self._conn.commit()
            return {
                "endpoint": ep,
                "p256dh": k_p256dh,
                "auth": k_auth,
                "user_agent": ua,
                "created_at": created_at,
                "updated_at": now,
            }

    def delete_push_subscription(self, endpoint: str) -> bool:
        ep = (endpoint or "").strip()
        if not ep:
            return False
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?",
                (ep,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_push_subscriptions(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT endpoint, p256dh, auth, user_agent, created_at, updated_at
                FROM push_subscriptions
                ORDER BY updated_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def count_push_subscriptions(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM push_subscriptions"
            ).fetchone()
            return int(row["c"]) if row else 0

    def get_setting(self, key: str, default: str = "") -> str:
        clean_key = (key or "").strip()
        if not clean_key:
            return default
        with self._lock:
            row = self._conn.execute(
                "SELECT v FROM app_settings WHERE k = ?",
                (clean_key,),
            ).fetchone()
            return str(row["v"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        clean_key = (key or "").strip()
        if not clean_key:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO app_settings (k, v) VALUES (?, ?)
                ON CONFLICT(k) DO UPDATE SET v = excluded.v
                """,
                (clean_key, "" if value is None else str(value)),
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()


class WebPushManager:
    """管理 VAPID 密钥对并向已订阅的 PWA 客户端发送 Web Push 通知。"""

    def __init__(
        self,
        vapid_path: str = "",
        subject: str = DEFAULT_VAPID_SUBJECT,
        sender=None,
    ):
        self.vapid_path = (vapid_path or "").strip()
        self.subject = (subject or DEFAULT_VAPID_SUBJECT).strip()
        self._sender = sender
        self._lock = threading.Lock()
        self._public_key: str = ""
        self._private_key = None

    @property
    def is_supported(self) -> bool:
        return self._sender is not None or HAS_WEBPUSH

    def ensure_keys(self) -> tuple[str, object]:
        with self._lock:
            if self._public_key and self._private_key is not None:
                return self._public_key, self._private_key

            if self.vapid_path and os.path.isfile(self.vapid_path):
                try:
                    with open(self.vapid_path, "r", encoding="utf-8") as f:
                        saved = json.load(f)
                    pub = str(saved.get("public_key") or "").strip()
                    priv_pem = str(saved.get("private_pem") or "").strip()
                    if pub and priv_pem:
                        if HAS_WEBPUSH:
                            self._private_key = _PyVapid.from_pem(priv_pem.encode("utf-8"))
                            self._public_key = pub
                            return self._public_key, self._private_key
                        if self._sender is not None:
                            self._private_key = priv_pem
                            self._public_key = pub
                            return self._public_key, self._private_key
                except Exception:
                    pass

            if not HAS_WEBPUSH:
                if self._sender is not None:
                    # 测试注入自定义 sender 且未安装 pywebpush 时的确定性测试密钥占位
                    self._public_key = "BTestPublicKeyForUnitTestOnly000000000000000000000000000000000000000000000000000000000"
                    self._private_key = "TEST_PRIVATE_KEY"
                    return self._public_key, self._private_key
                raise RuntimeError("pywebpush is not installed")

            vapid = _PyVapid()
            vapid.generate_keys()
            raw_pub = vapid.public_key.public_bytes(
                _crypto_serialization.Encoding.X962,
                _crypto_serialization.PublicFormat.UncompressedPoint,
            )
            pub_b64 = base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode("ascii")
            priv_pem = vapid.private_pem().decode("utf-8")

            if self.vapid_path:
                parent = os.path.dirname(self.vapid_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.vapid_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "public_key": pub_b64,
                            "private_pem": priv_pem,
                            "subject": self.subject,
                        },
                        f,
                        indent=2,
                    )
                try:
                    os.chmod(self.vapid_path, 0o600)
                except OSError:
                    pass

            self._public_key = pub_b64
            self._private_key = vapid
            return self._public_key, self._private_key

    def get_public_key(self) -> str:
        if not self.is_supported:
            return ""
        pub, _ = self.ensure_keys()
        return pub

    def send_to_subscriptions(
        self,
        store: BookshelfStore,
        title: str,
        body: str,
        url: str = "/",
        tag: str = "ncr-test",
        endpoint: str = "",
    ) -> dict:
        if not self.is_supported:
            raise RuntimeError("pywebpush is not installed")

        subs = store.list_push_subscriptions()
        target_ep = (endpoint or "").strip()
        if target_ep:
            subs = [s for s in subs if s["endpoint"] == target_ep]

        if not subs:
            return {
                "ok": False,
                "error": "暂无已订阅设备，请先开启本机推送",
                "sent": 0,
                "failed": 0,
                "removed": 0,
                "total": 0,
                "details": [],
            }

        _, priv_key = self.ensure_keys()
        payload_str = json.dumps(
            {
                "title": (title or "小说净读器测试通知")[:120],
                "body": (body or "Web Push 通道已打通，iPhone PWA 可正常接收通知！")[:300],
                "url": (url or "/")[:500],
                "tag": (tag or "ncr-test")[:64],
                "ts": int(time.time()),
            },
            ensure_ascii=False,
        )
        sender = self._sender or _pywebpush_send

        sent = 0
        failed = 0
        removed = 0
        details = []
        for sub in subs:
            sub_info = {
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            }
            ep_host = urllib.parse.urlparse(sub["endpoint"]).netloc or "push-endpoint"
            try:
                resp = sender(
                    subscription_info=sub_info,
                    data=payload_str,
                    vapid_private_key=priv_key,
                    vapid_claims={"sub": self.subject},
                    ttl=86400,
                    timeout=12,
                )
                status_code = getattr(resp, "status_code", 201)
                sent += 1
                details.append({"host": ep_host, "status": status_code, "ok": True})
            except Exception as exc:
                resp = getattr(exc, "response", None)
                status_code = getattr(resp, "status_code", 0)
                expired = status_code in (404, 410)
                if expired:
                    if store.delete_push_subscription(sub["endpoint"]):
                        removed += 1
                failed += 1
                err_msg = str(exc)[:180]
                details.append(
                    {
                        "host": ep_host,
                        "status": status_code,
                        "ok": False,
                        "expired_removed": expired,
                        "error": err_msg,
                    }
                )

        return {
            "ok": sent > 0,
            "sent": sent,
            "failed": failed,
            "removed": removed,
            "total": len(subs),
            "details": details,
        }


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

# 共享客户端 IndexedDB 离线章节缓存 + 弱网进度同步队列 + Service Worker 注册
OFFLINE_IDB_SCRIPT = """<script>
(function(){
  var DB_NAME = 'ncr_offline_v1';
  var DB_VER = 1;
  var PENDING_KEY = 'ncr_pending_progress_v1';
  var BOOKS_SNAP_KEY = 'ncr_books_snapshot_v1';
  var MAX_CHAPTERS = 600;
  var dbPromise = null;

  function openDb() {
    if (dbPromise) return dbPromise;
    if (typeof indexedDB === 'undefined') {
      dbPromise = Promise.resolve(null);
      return dbPromise;
    }
    dbPromise = new Promise(function(resolve) {
      try {
        var req = indexedDB.open(DB_NAME, DB_VER);
        req.onupgradeneeded = function(e) {
          var db = e.target.result;
          if (!db.objectStoreNames.contains('chapters')) {
            var chStore = db.createObjectStore('chapters', { keyPath: 'chapter_url' });
            chStore.createIndex('by_book', 'book_key', { unique: false });
          }
          if (!db.objectStoreNames.contains('books')) {
            db.createObjectStore('books', { keyPath: 'book_key' });
          }
        };
        req.onsuccess = function(e) { resolve(e.target.result); };
        req.onerror = function() { resolve(null); };
      } catch (err) {
        resolve(null);
      }
    });
    return dbPromise;
  }

  function saveChapters(list) {
    if (!Array.isArray(list) || !list.length) return Promise.resolve(0);
    return openDb().then(function(db) {
      if (!db) return 0;
      return new Promise(function(resolve) {
        try {
          var tx = db.transaction('chapters', 'readwrite');
          var store = tx.objectStore('chapters');
          var now = Date.now();
          var saved = 0;
          list.forEach(function(item) {
            if (!item || !item.chapter_url || item.is_shell) return;
            var rec = Object.assign({}, item, {
              cached_at: item.cached_at || now,
              accessed_at: now
            });
            store.put(rec);
            saved++;
          });
          tx.oncomplete = function() {
            trimChapters(db).then(function() { resolve(saved); });
          };
          tx.onerror = function() { resolve(saved); };
        } catch (err) {
          resolve(0);
        }
      });
    });
  }

  function trimChapters(db) {
    return new Promise(function(resolve) {
      try {
        var tx = db.transaction('chapters', 'readwrite');
        var store = tx.objectStore('chapters');
        var cntReq = store.count();
        cntReq.onsuccess = function() {
          var total = cntReq.result || 0;
          if (total <= MAX_CHAPTERS) { resolve(); return; }
          var allReq = store.getAll();
          allReq.onsuccess = function() {
            var items = allReq.result || [];
            items.sort(function(a, b) { return (a.accessed_at || 0) - (b.accessed_at || 0); });
            var removeCount = items.length - MAX_CHAPTERS;
            for (var i = 0; i < removeCount; i++) {
              store.delete(items[i].chapter_url);
            }
            resolve();
          };
          allReq.onerror = function() { resolve(); };
        };
        cntReq.onerror = function() { resolve(); };
      } catch (err) {
        resolve();
      }
    });
  }

  function getChapter(url) {
    if (!url) return Promise.resolve(null);
    return openDb().then(function(db) {
      if (!db) return null;
      return new Promise(function(resolve) {
        try {
          var tx = db.transaction('chapters', 'readonly');
          var req = tx.objectStore('chapters').get(url);
          req.onsuccess = function() { resolve(req.result || null); };
          req.onerror = function() { resolve(null); };
        } catch (err) {
          resolve(null);
        }
      });
    });
  }

  function getBookChapters(bookKey) {
    if (!bookKey) return Promise.resolve([]);
    return openDb().then(function(db) {
      if (!db) return [];
      return new Promise(function(resolve) {
        try {
          var tx = db.transaction('chapters', 'readonly');
          var idx = tx.objectStore('chapters').index('by_book');
          var req = idx.getAll(bookKey);
          req.onsuccess = function() {
            var list = req.result || [];
            list.sort(function(a, b) { return (a.chapter_index || 0) - (b.chapter_index || 0); });
            resolve(list);
          };
          req.onerror = function() { resolve([]); };
        } catch (err) {
          resolve([]);
        }
      });
    });
  }

  function getLatestChapterForBook(bookKey) {
    return getBookChapters(bookKey).then(function(list) {
      if (!list.length) return null;
      try {
        var rawP = localStorage.getItem(PENDING_KEY);
        var pending = rawP ? JSON.parse(rawP) : {};
        if (pending && pending[bookKey] && pending[bookKey].chapter_url) {
          var targetU = pending[bookKey].chapter_url;
          for (var i = 0; i < list.length; i++) {
            if (list[i].chapter_url === targetU) return list[i];
          }
        }
      } catch (e) {}
      list.sort(function(a, b) { return (b.accessed_at || 0) - (a.accessed_at || 0); });
      return list[0];
    });
  }

  function countAhead(startUrl, maxCount) {
    var limit = Math.max(1, maxCount || 10);
    return openDb().then(function(db) {
      if (!db || !startUrl) return { count: 0, lastCachedUrl: startUrl, nextMissingUrl: '' };
      return new Promise(function(resolve) {
        try {
          var tx = db.transaction('chapters', 'readonly');
          var store = tx.objectStore('chapters');
          var visited = {};
          var ahead = 0;
          var lastCached = startUrl;

          function step(curUrl, isFirst) {
            if (!curUrl || visited[curUrl] || ahead >= limit) {
              resolve({ count: ahead, lastCachedUrl: lastCached, nextMissingUrl: ahead >= limit ? '' : curUrl });
              return;
            }
            visited[curUrl] = true;
            var req = store.get(curUrl);
            req.onsuccess = function() {
              var rec = req.result;
              if (!rec) {
                resolve({ count: ahead, lastCachedUrl: lastCached, nextMissingUrl: curUrl });
                return;
              }
              if (!isFirst) {
                ahead++;
                lastCached = rec.chapter_url;
              }
              if (ahead >= limit || !rec.next_cached_url) {
                resolve({
                  count: ahead,
                  lastCachedUrl: lastCached,
                  nextMissingUrl: ahead >= limit ? '' : (rec.next_cached_url || '')
                });
                return;
              }
              step(rec.next_cached_url, false);
            };
            req.onerror = function() {
              resolve({ count: ahead, lastCachedUrl: lastCached, nextMissingUrl: curUrl });
            };
          }
          step(startUrl, true);
        } catch (err) {
          resolve({ count: 0, lastCachedUrl: startUrl, nextMissingUrl: '' });
        }
      });
    });
  }

  function clearLocalCache() {
    return openDb().then(function(db) {
      if (!db) return;
      return new Promise(function(resolve) {
        try {
          var tx = db.transaction('chapters', 'readwrite');
          tx.objectStore('chapters').clear();
          tx.oncomplete = function() { resolve(); };
          tx.onerror = function() { resolve(); };
        } catch (err) {
          resolve();
        }
      });
    });
  }

  function getStats() {
    return openDb().then(function(db) {
      if (!db) return { total: 0 };
      return new Promise(function(resolve) {
        try {
          var tx = db.transaction('chapters', 'readonly');
          var req = tx.objectStore('chapters').count();
          req.onsuccess = function() { resolve({ total: req.result || 0 }); };
          req.onerror = function() { resolve({ total: 0 }); };
        } catch (err) {
          resolve({ total: 0 });
        }
      });
    });
  }

  function loadPendingMap() {
    try {
      var raw = localStorage.getItem(PENDING_KEY);
      var parsed = raw ? JSON.parse(raw) : {};
      return (parsed && typeof parsed === 'object') ? parsed : {};
    } catch (e) { return {}; }
  }

  function savePendingMap(map) {
    try { localStorage.setItem(PENDING_KEY, JSON.stringify(map || {})); } catch (e) {}
  }

  function queueProgress(bookKey, chapterTitle, chapterUrl) {
    if (!bookKey || !chapterUrl) return;
    var map = loadPendingMap();
    map[bookKey] = {
      book_key: bookKey,
      chapter_title: chapterTitle || '',
      chapter_url: chapterUrl,
      ts: Date.now()
    };
    savePendingMap(map);
  }

  function flushProgressQueue() {
    var map = loadPendingMap();
    var keys = Object.keys(map);
    if (!keys.length) return Promise.resolve(0);
    if (typeof navigator !== 'undefined' && navigator.onLine === false) return Promise.resolve(0);
    var synced = 0;
    return Promise.all(keys.map(function(bk) {
      var item = map[bk];
      if (!item || !item.chapter_url) { delete map[bk]; return Promise.resolve(); }
      return fetchWithTimeout('/api/progress', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        keepalive: true,
        body: JSON.stringify({
          book_key: item.book_key,
          chapter_title: item.chapter_title,
          chapter_url: item.chapter_url
        })
      }, 4000).then(function(r) {
        if (r && (r.ok || r.status === 404 || r.status === 400)) {
          var cur = loadPendingMap();
          if (cur[bk] && cur[bk].ts === item.ts) {
            delete cur[bk];
            savePendingMap(cur);
          }
          if (r.ok) synced++;
        }
      }).catch(function() {});
    })).then(function() { return synced; });
  }

  function fetchWithTimeout(url, opts, timeoutMs) {
    if (typeof AbortController === 'undefined') {
      return fetch(url, opts);
    }
    var ctrl = new AbortController();
    var tid = setTimeout(function() { ctrl.abort(); }, timeoutMs || 3500);
    var merged = Object.assign({}, opts || {}, { signal: ctrl.signal });
    return fetch(url, merged).finally(function() { clearTimeout(tid); });
  }

  function saveBooksSnapshot(books) {
    if (!Array.isArray(books)) return;
    try { localStorage.setItem(BOOKS_SNAP_KEY, JSON.stringify({ ts: Date.now(), books: books })); } catch (e) {}
  }

  function getBooksSnapshot() {
    try {
      var raw = localStorage.getItem(BOOKS_SNAP_KEY);
      var obj = raw ? JSON.parse(raw) : null;
      return (obj && Array.isArray(obj.books)) ? obj.books : [];
    } catch (e) { return []; }
  }

  function registerSW() {
    try {
      if ('serviceWorker' in navigator && window.isSecureContext) {
        navigator.serviceWorker.register('/sw.js', { scope: '/' }).then(function(reg) {
          if (reg && reg.update) reg.update().catch(function() {});
        }).catch(function() {});
      }
    } catch (e) {}
  }

  function forceRefreshPage(fallbackUrl) {
    var done = false;
    function go() {
      if (done) return;
      done = true;
      if (fallbackUrl) {
        window.location.replace(fallbackUrl);
        return;
      }
      var sep = window.location.search ? '&' : '?';
      var base = window.location.pathname || '/';
      if (base === '/' || base === '/index.html') {
        window.location.replace('/?home=1&_r=' + Date.now());
      } else {
        var cleanQs = (window.location.search || '').replace(/([?&])_r=\\d+&?/g, '$1').replace(/[?&]$/, '');
        var s = cleanQs ? (cleanQs + '&') : '?';
        window.location.replace(base + s + '_r=' + Date.now());
      }
    }
    try {
      if ('serviceWorker' in navigator && window.isSecureContext) {
        navigator.serviceWorker.getRegistration('/').then(function(reg) {
          if (reg && reg.update) {
            return Promise.race([
              reg.update().catch(function() {}),
              new Promise(function(resolve) { setTimeout(resolve, 1200); })
            ]);
          }
        }).finally(go);
        setTimeout(go, 1500);
        return;
      }
    } catch (e) {}
    go();
  }

  window.NCR_OFFLINE = {
    saveChapters: saveChapters,
    getChapter: getChapter,
    getBookChapters: getBookChapters,
    getLatestChapterForBook: getLatestChapterForBook,
    countAhead: countAhead,
    clearLocalCache: clearLocalCache,
    getStats: getStats,
    queueProgress: queueProgress,
    loadPendingMap: loadPendingMap,
    flushProgressQueue: flushProgressQueue,
    fetchWithTimeout: fetchWithTimeout,
    saveBooksSnapshot: saveBooksSnapshot,
    getBooksSnapshot: getBooksSnapshot,
    forceRefreshPage: forceRefreshPage
  };

  registerSW();
  window.addEventListener('online', function() { flushProgressQueue(); });
  setTimeout(function() { flushProgressQueue(); }, 300);
})();
</script>"""

# 首页冷启动恢复脚本：iOS 杀掉独立 App 后重开会从 start_url("/") 启动。
# 优化为「非阻塞探活 + 离线本地缓存兜底」，避免弱网下直接跳转 /read 导致白屏。
PWA_HOME_BOOT_SCRIPT = """<script>
(function(){
  var LAST_KEY = 'ncr_pwa_last_view_v1';
  var SESS_KEY = 'ncr_pwa_session_v1';
  function isStandalone(){
    return window.navigator.standalone === true ||
      (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);
  }
  window.__NCR_BOOT_TARGET__ = null;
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
        if (last && (last.type === 'cache' || last.type === 'book')) {
          window.__NCR_BOOT_TARGET__ = last;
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

# 通用独立 App 导航与 bfcache 处理脚本（不强制 reload 避免弱网白屏）
PWA_STANDALONE_NAV_SCRIPT = """<script>
(function(){
  var LAST_KEY = 'ncr_pwa_last_view_v1';
  var SESS_KEY = 'ncr_pwa_session_v1';
  try { sessionStorage.setItem(SESS_KEY, '1'); } catch (e) {}
  window.addEventListener('pageshow', function(e){
    if (e.persisted && window.NCR_OFFLINE) {
      window.NCR_OFFLINE.flushProgressQueue();
    }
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


READER_THEME_BOOT_SCRIPT = """<script>
(function(){
  var THEMES = { paper: '#f6f1e7', green: '#cce8cf', light: '#ffffff', oled: '#000000' };
  try {
    var raw = localStorage.getItem('ncr_offline_settings_v1');
    var s = raw ? JSON.parse(raw) : {};
    var theme = s.theme;
    if (!theme || !THEMES[theme]) {
      theme = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'oled' : 'paper';
    }
    document.documentElement.setAttribute('data-reader-theme', theme);
    window.__NCR_READER_THEME_COLOR__ = THEMES[theme];
  } catch (e) {}
})();
</script>"""


READER_STYLES = """
  html[data-reader-theme="paper"] body.ncr-reader-active {
    --bg: #f6f1e7; --text: #2b241d; --muted: #7c6f5e; --bar-bg: rgba(240, 232, 217, 0.94);
    --card: #efe7d8; --border: rgba(90,72,48,0.14); --accent: #9a5b13; --btn: #e8decb;
  }
  html[data-reader-theme="green"] body.ncr-reader-active {
    --bg: #cce8cf; --text: #1e3322; --muted: #4d6b53; --bar-bg: rgba(193, 226, 197, 0.94);
    --card: #bfe0c3; --border: rgba(30,51,34,0.14); --accent: #1b6b3a; --btn: #b5dbb9;
  }
  html[data-reader-theme="light"] body.ncr-reader-active {
    --bg: #ffffff; --text: #1c1c1e; --muted: #6e6e73; --bar-bg: rgba(247, 247, 249, 0.94);
    --card: #f2f2f7; --border: rgba(0,0,0,0.10); --accent: #0066cc; --btn: #ebebf0;
  }
  html[data-reader-theme="oled"] body.ncr-reader-active {
    --bg: #000000; --text: #b8b8be; --muted: #73737a; --bar-bg: rgba(20, 20, 22, 0.94);
    --card: #161618; --border: rgba(255,255,255,0.12); --accent: #5ea1ff; --btn: #222226;
  }
  body.ncr-reader-active {
    background: var(--bg); color: var(--text);
    font-family: var(--reader-font, -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif);
    min-height: 100vh;
    padding: calc(env(safe-area-inset-top, 0px) + 12px) calc(env(safe-area-inset-right, 0px) + 20px) calc(env(safe-area-inset-bottom, 0px) + 40px) calc(env(safe-area-inset-left, 0px) + 20px);
    transition: background-color 0.16s ease, color 0.16s ease;
  }
  body.ncr-reader-active #bookshelf-root { display: none !important; }
  #ncr-reader-root { display: none; }
  body.ncr-reader-active #ncr-reader-root { display: block; }
  #ncr-reader-root .status-line {
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    font-size: 12px; color: var(--muted); opacity: 0.85; margin-bottom: 14px;
    white-space: nowrap; overflow: hidden;
  }
  #ncr-reader-root .status-line .book-name { overflow: hidden; text-overflow: ellipsis; flex: 1; min-width: 0; }
  #ncr-reader-root .status-right { display: inline-flex; align-items: center; gap: 8px; flex-shrink: 0; }
  #ncr-reader-root .cache-pill {
    font-size: 11px; padding: 1px 6px; border-radius: 5px;
    background: rgba(128,128,128,0.12); color: var(--muted);
  }
  #ncr-reader-root .cache-pill.ready { color: var(--accent); background: rgba(154, 91, 19, 0.10); }
  #ncr-reader-root h1 {
    font-size: calc(var(--reader-fs, 19px) + 5px); line-height: 1.38; margin: 0 0 20px;
    padding-bottom: 12px; border-bottom: 1px solid var(--border); font-weight: 700;
    word-break: break-word;
  }
  #ncr-reader-root article p {
    font-size: var(--reader-fs, 19px); line-height: 1.85; text-indent: 2em;
    margin: 0 0 0.95em; text-align: justify; word-break: break-word;
  }
  #ncr-reader-root .offline-empty {
    padding: 28px 16px; text-align: center; color: var(--muted); font-size: 15px; line-height: 1.7;
  }
  #r-tail-spacer { height: 0px; width: 100%; }
  #ncr-reader-root .nav-row {
    display: flex; gap: 10px; margin-top: 28px; padding-top: 18px;
    margin-bottom: 22vh;
    border-top: 1px solid var(--border);
  }
  #ncr-reader-root .nav-btn {
    flex: 1; min-height: 44px; display: inline-flex; align-items: center; justify-content: center;
    border-radius: 11px; border: 1px solid var(--border); background: var(--btn);
    color: var(--text); text-decoration: none; font-size: 15px; font-weight: 600; cursor: pointer;
  }
  #ncr-reader-root .nav-btn.primary { background: var(--accent); color: #fff; border-color: transparent; }
  #ncr-reader-root .nav-btn.disabled { opacity: 0.38; pointer-events: none; }

  .r-topbar, .r-bottombar {
    position: fixed; left: 0; right: 0; z-index: 50;
    background: var(--bar-bg);
    -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px);
    transition: transform 0.22s ease, opacity 0.2s ease;
    opacity: 0; pointer-events: none;
  }
  .r-topbar {
    top: 0; border-bottom: 1px solid var(--border);
    padding: calc(env(safe-area-inset-top, 0px) + 8px) calc(env(safe-area-inset-right, 0px) + 12px) 10px calc(env(safe-area-inset-left, 0px) + 12px);
    transform: translateY(-100%);
    display: flex; align-items: center; gap: 8px;
  }
  .r-topbar.visible { transform: translateY(0); opacity: 1; pointer-events: auto; }
  .r-topbar-title {
    flex: 1; min-width: 0; text-align: center; font-size: 14px; font-weight: 600;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .r-bottombar {
    bottom: 0; border-top: 1px solid var(--border);
    padding: 10px calc(env(safe-area-inset-right, 0px) + 12px) calc(env(safe-area-inset-bottom, 0px) + 10px) calc(env(safe-area-inset-left, 0px) + 12px);
    transform: translateY(100%);
    display: flex; gap: 6px; align-items: center;
  }
  .r-bottombar.visible { transform: translateY(0); opacity: 1; pointer-events: auto; }
  .tb-btn {
    display: inline-flex; align-items: center; justify-content: center; min-height: 36px;
    padding: 0 10px; border-radius: 9px; border: 1px solid var(--border);
    background: var(--btn); color: var(--text); text-decoration: none; font-size: 13px; font-weight: 600;
    white-space: nowrap; cursor: pointer;
  }
  .tb-btn.primary { background: var(--accent); color: #fff; border-color: transparent; }
  .tb-btn.active { background: var(--accent); color: #fff; border-color: transparent; }
  .tb-btn.disabled { opacity: 0.38; pointer-events: none; }
  .r-bottombar .tb-btn { flex: 1; min-width: 0; min-height: 40px; padding: 0 6px; font-size: 13px; }

  .r-sheet {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 60;
    background: var(--card); border-top: 1px solid var(--border);
    border-radius: 18px 18px 0 0;
    padding: 16px calc(env(safe-area-inset-right, 0px) + 16px) calc(env(safe-area-inset-bottom, 0px) + 18px) calc(env(safe-area-inset-left, 0px) + 16px);
    transform: translateY(110%); transition: transform 0.22s ease;
    box-shadow: 0 -8px 28px rgba(0,0,0,0.16);
    max-width: 720px; margin: 0 auto;
    max-height: 82vh; overflow-y: auto; -webkit-overflow-scrolling: touch;
  }
  .r-sheet.visible { transform: translateY(0); }
  .sheet-head {
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 14px; font-size: 15px; font-weight: 700;
  }
  .sheet-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    margin-bottom: 12px; font-size: 14px;
  }
  .sheet-row:last-child { margin-bottom: 0; }
  .sheet-divider {
    height: 1px; background: var(--border); margin: 12px 0;
  }
  .sheet-label { color: var(--muted); flex-shrink: 0; }
  .seg-group { display: flex; gap: 6px; flex: 1; justify-content: flex-end; flex-wrap: wrap; align-items: center; }
  .seg-btn {
    min-height: 34px; padding: 0 11px; border-radius: 8px;
    border: 1px solid var(--border); background: var(--btn); color: var(--text);
    font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .seg-btn.active { background: var(--accent); color: #fff; border-color: transparent; }
  .fs-val { min-width: 44px; text-align: center; font-weight: 700; font-size: 14px; line-height: 34px; }
  .cache-stat-txt { font-size: 12px; color: var(--muted); margin-right: 4px; }
  .tts-select {
    flex: 1; min-width: 0; max-width: 220px; height: 34px; padding: 0 8px;
    border-radius: 8px; border: 1px solid var(--border);
    background: var(--btn); color: var(--text); font-size: 13px; font-weight: 600;
  }

  #ncr-reader-root .tts-speaking {
    background: rgba(154, 91, 19, 0.14);
    border-radius: 6px;
    box-shadow: -6px 0 0 rgba(154, 91, 19, 0.14), 6px 0 0 rgba(154, 91, 19, 0.14);
    transition: background-color 0.2s ease;
  }
  html[data-reader-theme="green"] #ncr-reader-root .tts-speaking {
    background: rgba(27, 107, 58, 0.14);
    box-shadow: -6px 0 0 rgba(27, 107, 58, 0.14), 6px 0 0 rgba(27, 107, 58, 0.14);
  }
  html[data-reader-theme="light"] #ncr-reader-root .tts-speaking {
    background: rgba(0, 102, 204, 0.11);
    box-shadow: -6px 0 0 rgba(0, 102, 204, 0.11), 6px 0 0 rgba(0, 102, 204, 0.11);
  }
  html[data-reader-theme="oled"] #ncr-reader-root .tts-speaking {
    background: rgba(94, 161, 255, 0.18);
    box-shadow: -6px 0 0 rgba(94, 161, 255, 0.18), 6px 0 0 rgba(94, 161, 255, 0.18);
  }

  .r-tts-dock {
    position: fixed; left: 50%; bottom: calc(env(safe-area-inset-bottom, 0px) + 12px);
    transform: translateX(-50%) translateY(130%); opacity: 0; pointer-events: none;
    z-index: 55; width: calc(100% - 24px); max-width: 520px;
    background: var(--bar-bg); border: 1px solid var(--border); border-radius: 14px;
    padding: 8px 10px; display: flex; align-items: center; gap: 6px;
    -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px);
    box-shadow: 0 6px 22px rgba(0,0,0,0.14);
    transition: transform 0.22s ease, opacity 0.2s ease, bottom 0.22s ease;
  }
  .r-tts-dock.visible { transform: translateX(-50%) translateY(0); opacity: 1; pointer-events: auto; }
  .r-tts-dock.lifted { bottom: calc(env(safe-area-inset-bottom, 0px) + 68px); }
  .r-tts-dock.hidden-by-sheet { opacity: 0; pointer-events: none; transform: translateX(-50%) translateY(130%); }
  .tts-dock-btn {
    min-height: 34px; padding: 0 10px; border-radius: 9px;
    border: 1px solid var(--border); background: var(--btn); color: var(--text);
    font-size: 13px; font-weight: 600; white-space: nowrap; cursor: pointer;
    display: inline-flex; align-items: center; justify-content: center;
  }
  .tts-dock-btn.primary { background: var(--accent); color: #fff; border-color: transparent; }
  .tts-dock-btn.danger { color: #c94a4a; }
  .tts-dock-spacer { flex: 1; min-width: 2px; }
  .tts-sleep-pill {
    font-size: 11px; color: var(--accent); font-weight: 700; white-space: nowrap;
    padding: 2px 6px; border-radius: 6px; background: rgba(128,128,128,0.12);
    display: none; cursor: pointer;
  }
  .tts-sleep-pill.show { display: inline-block; }

  .r-toast {
    position: fixed; left: 50%; bottom: calc(env(safe-area-inset-bottom, 0px) + 74px);
    transform: translateX(-50%) translateY(10px); opacity: 0; pointer-events: none;
    background: rgba(28, 28, 30, 0.88); color: #fff; padding: 8px 15px; border-radius: 999px;
    font-size: 13px; font-weight: 600; z-index: 80; transition: opacity 0.2s, transform 0.2s;
    white-space: nowrap; max-width: 86vw; overflow: hidden; text-overflow: ellipsis;
  }
  .r-toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
"""


def render_reader_body_markup(
    book_title: str = "",
    chapter_title: str = "",
    chapter_url: str = "",
    paragraphs_html: str = "",
    prev_href: str = "",
    next_href: str = "",
    toc_href: str = "/",
) -> str:
    esc = html.escape
    prev_foot = (
        f'<a id="r-foot-prev" class="nav-btn" data-nav="prev" href="{esc(prev_href)}">上一章</a>'
        if prev_href
        else '<a id="r-foot-prev" class="nav-btn disabled" data-nav="prev" href="#" aria-disabled="true">上一章</a>'
    )
    next_foot = (
        f'<a id="r-foot-next" class="nav-btn primary" data-nav="next" href="{esc(next_href)}">下一章</a>'
        if next_href
        else '<a id="r-foot-next" class="nav-btn disabled" data-nav="next" href="#" aria-disabled="true">已到缓存末章</a>'
    )
    return f"""  <div id="ncr-reader-root">
    <header class="r-topbar" id="r-topbar">
      <a class="tb-btn" id="r-home-btn" href="/?home=1" data-go-home="1">← 书架</a>
      <div class="r-topbar-title" id="r-topbar-title">{esc(chapter_title)}</div>
      <a class="tb-btn" id="r-origin-link" href="{esc(chapter_url or '#')}" target="_blank" rel="noopener noreferrer">原站</a>
    </header>

    <main class="wrap" id="r-main">
      <div class="status-line">
        <span class="book-name" id="r-book-name">{esc(book_title)}</span>
        <span class="status-right">
          <span class="cache-pill" id="r-cache-badge"></span>
        </span>
      </div>
      <h1 id="r-title">{esc(chapter_title)}</h1>
      <article id="r-content">{paragraphs_html}</article>
      <div id="r-tail-spacer"></div>
      <div class="nav-row">
        {next_foot}
        <a id="r-foot-toc" class="nav-btn" href="{esc(toc_href)}">目录</a>
        {prev_foot}
      </div>
    </main>

    <footer class="r-bottombar" id="r-bottombar">
      <a id="r-bar-prev" class="tb-btn{' disabled' if not prev_href else ''}" data-nav="prev" href="{esc(prev_href or '#')}">上一章</a>
      <a id="r-bar-toc" class="tb-btn" href="{esc(toc_href)}">目录</a>
      <button id="r-bar-tts" type="button" class="tb-btn">听书</button>
      <button id="r-bar-settings" type="button" class="tb-btn">设置</button>
      <a id="r-bar-next" class="tb-btn primary{' disabled' if not next_href else ''}" data-nav="next" href="{esc(next_href or '#')}">下一章</a>
    </footer>

    <div class="r-tts-dock" id="r-tts-dock" aria-hidden="true">
      <button type="button" class="tts-dock-btn primary" id="r-tts-toggle">暂停</button>
      <button type="button" class="tts-dock-btn" id="r-tts-prev">上段</button>
      <button type="button" class="tts-dock-btn" id="r-tts-next">下段</button>
      <button type="button" class="tts-dock-btn" id="r-tts-rate-quick">1.0x</button>
      <span class="tts-sleep-pill" id="r-tts-sleep-pill"></span>
      <span class="tts-dock-spacer"></span>
      <button type="button" class="tts-dock-btn danger" id="r-tts-stop">停止</button>
    </div>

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
        <span class="sheet-label">预缓章数</span>
        <div class="seg-group" id="r-prefetch-group">
          <button type="button" class="seg-btn" data-set-prefetch="5">5章</button>
          <button type="button" class="seg-btn" data-set-prefetch="10">10章</button>
          <button type="button" class="seg-btn" data-set-prefetch="20">20章</button>
          <button type="button" class="seg-btn" data-set-prefetch="30">30章</button>
        </div>
      </div>
      <div class="sheet-row">
        <span class="sheet-label">本地缓存</span>
        <div class="seg-group">
          <span class="cache-stat-txt" id="r-local-stat">--</span>
          <button type="button" class="seg-btn" id="r-cache-now">补齐缓存</button>
          <button type="button" class="seg-btn" id="r-cache-clear">清空</button>
        </div>
      </div>
      <div class="sheet-row">
        <span class="sheet-label">点击翻屏</span>
        <div class="seg-group">
          <button type="button" class="seg-btn" id="r-tap-toggle">已开启</button>
        </div>
      </div>
      <div class="sheet-divider"></div>
      <div class="sheet-row">
        <span class="sheet-label">朗读语速</span>
        <div class="seg-group">
          <button type="button" class="seg-btn" id="r-tts-rate-dec">-</button>
          <span class="fs-val" id="r-tts-rate-val">1.0x</span>
          <button type="button" class="seg-btn" id="r-tts-rate-inc">+</button>
        </div>
      </div>
      <div class="sheet-row">
        <span class="sheet-label">朗读音色</span>
        <div class="seg-group">
          <select id="r-tts-voice" class="tts-select" aria-label="朗读音色">
            <option value="">跟随系统中文</option>
          </select>
        </div>
      </div>
      <div class="sheet-row">
        <span class="sheet-label">定时停止</span>
        <div class="seg-group" id="r-tts-sleep-group">
          <button type="button" class="seg-btn active" data-set-sleep="0">关闭</button>
          <button type="button" class="seg-btn" data-set-sleep="chapter">本章末</button>
          <button type="button" class="seg-btn" data-set-sleep="15">15分</button>
          <button type="button" class="seg-btn" data-set-sleep="30">30分</button>
          <button type="button" class="seg-btn" data-set-sleep="60">60分</button>
        </div>
      </div>
    </section>
  </div>
  <div class="r-toast" id="r-toast"></div>"""


READER_CORE_SCRIPT = """<script>
(function(){
  var LAST_KEY = 'ncr_pwa_last_view_v1';
  var SESS_KEY = 'ncr_pwa_session_v1';
  var SETTINGS_KEY = 'ncr_offline_settings_v1';
  var SCROLL_KEY = 'ncr_offline_scroll_v1';

  var THEME_COLORS = { paper: '#f6f1e7', green: '#cce8cf', light: '#ffffff', oled: '#000000' };
  var FONTS = {
    sans: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
    serif: '"Songti SC", "Noto Serif CJK SC", "Source Han Serif SC", "SimSun", Georgia, serif',
    kai: '"Kaiti SC", "STKaiti", "KaiTi", "BiauKai", serif'
  };

  var state = window.__NCR_INITIAL_CHAPTER__ || { is_shell: true };
  var embeddedMode = !!window.__NCR_EMBEDDED_READER__;
  var prefetchCache = new Map();
  var prefetchRunId = 0;
  var loadingChapter = false;
  var barsVisible = false;
  var sheetVisible = false;
  var toastTimer = null;
  var scrollSaveTimer = null;

  var elHomeBtn = document.getElementById('r-home-btn');
  var elTopbar = document.getElementById('r-topbar');
  var elBottombar = document.getElementById('r-bottombar');
  var elSheet = document.getElementById('r-sheet');
  var elTopTitle = document.getElementById('r-topbar-title');
  var elOriginLink = document.getElementById('r-origin-link');
  var elBookName = document.getElementById('r-book-name');
  var elCacheBadge = document.getElementById('r-cache-badge');
  var elTitle = document.getElementById('r-title');
  var elContent = document.getElementById('r-content');
  var elTailSpacer = document.getElementById('r-tail-spacer');
  var elFootPrev = document.getElementById('r-foot-prev');
  var elFootToc = document.getElementById('r-foot-toc');
  var elFootNext = document.getElementById('r-foot-next');
  var elBarPrev = document.getElementById('r-bar-prev');
  var elBarToc = document.getElementById('r-bar-toc');
  var elBarTts = document.getElementById('r-bar-tts');
  var elBarNext = document.getElementById('r-bar-next');
  var elTtsDock = document.getElementById('r-tts-dock');
  var elTtsToggle = document.getElementById('r-tts-toggle');
  var elTtsRateQuick = document.getElementById('r-tts-rate-quick');
  var elTtsSleepPill = document.getElementById('r-tts-sleep-pill');
  var elTtsVoiceSelect = document.getElementById('r-tts-voice');
  var elLocalStat = document.getElementById('r-local-stat');
  var elToast = document.getElementById('r-toast');

  var ttsState = 'idle'; // idle | playing | paused
  var ttsQueue = [];
  var ttsChunkIdx = 0;
  var ttsSessionId = 0;
  var ttsPendingAuto = false;
  var ttsHighlightEl = null;
  var ttsCurrentUtterance = null;
  var ttsSleepMode = '0'; // '0' | 'chapter' | '15' | '30' | '60'
  var ttsSleepEndAt = 0;
  var ttsSleepTimer = null;
  var wakeLockSentinel = null;
  var TTS_QUICK_RATES = [1.0, 1.2, 1.5, 1.8, 2.0, 0.8];

  function isReaderActive() {
    return document.body.classList.contains('ncr-reader-active');
  }

  function loadSettings() {
    var defTheme = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'oled' : 'paper';
    var base = { theme: defTheme, fontSize: 19, fontFamily: 'sans', tapToPage: true, prefetchCount: 10, ttsRate: 1.0, ttsVoice: '' };
    try {
      var raw = localStorage.getItem(SETTINGS_KEY);
      if (raw) {
        var parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {
          if (THEME_COLORS[parsed.theme]) base.theme = parsed.theme;
          if (typeof parsed.fontSize === 'number') base.fontSize = Math.max(15, Math.min(28, Math.round(parsed.fontSize)));
          if (FONTS[parsed.fontFamily]) base.fontFamily = parsed.fontFamily;
          if (typeof parsed.tapToPage === 'boolean') base.tapToPage = parsed.tapToPage;
          if (typeof parsed.prefetchCount === 'number' && [5, 10, 20, 30].indexOf(parsed.prefetchCount) >= 0) {
            base.prefetchCount = parsed.prefetchCount;
          }
          if (typeof parsed.ttsRate === 'number' && isFinite(parsed.ttsRate)) {
            base.ttsRate = Math.max(0.7, Math.min(2.2, Math.round(parsed.ttsRate * 10) / 10));
          }
          if (typeof parsed.ttsVoice === 'string') {
            base.ttsVoice = parsed.ttsVoice;
          }
        }
      }
    } catch (e) {}
    return base;
  }

  var settings = loadSettings();

  function saveSettings() {
    try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
  }

  function applySettings() {
    document.documentElement.setAttribute('data-reader-theme', settings.theme);
    document.documentElement.style.setProperty('--reader-fs', settings.fontSize + 'px');
    document.documentElement.style.setProperty('--reader-font', FONTS[settings.fontFamily] || FONTS.sans);
    if (isReaderActive()) {
      var meta = document.getElementById('ncr-theme-color');
      if (meta && THEME_COLORS[settings.theme]) meta.setAttribute('content', THEME_COLORS[settings.theme]);
    }
    var fsVal = document.getElementById('r-fs-val');
    if (fsVal) fsVal.textContent = settings.fontSize + 'px';
    var tapBtn = document.getElementById('r-tap-toggle');
    if (tapBtn) {
      tapBtn.textContent = settings.tapToPage ? '已开启' : '已关闭';
      tapBtn.classList.toggle('active', !!settings.tapToPage);
    }
    document.querySelectorAll('[data-set-theme]').forEach(function(b) {
      b.classList.toggle('active', b.getAttribute('data-set-theme') === settings.theme);
    });
    document.querySelectorAll('[data-set-font]').forEach(function(b) {
      b.classList.toggle('active', b.getAttribute('data-set-font') === settings.fontFamily);
    });
    document.querySelectorAll('[data-set-prefetch]').forEach(function(b) {
      b.classList.toggle('active', Number(b.getAttribute('data-set-prefetch')) === settings.prefetchCount);
    });
    var rateText = (settings.ttsRate || 1.0).toFixed(1) + 'x';
    var rateVal = document.getElementById('r-tts-rate-val');
    if (rateVal) rateVal.textContent = rateText;
    if (elTtsRateQuick) elTtsRateQuick.textContent = rateText;
    if (elTtsVoiceSelect && elTtsVoiceSelect.value !== (settings.ttsVoice || '')) {
      var hasOpt = false;
      for (var vi = 0; vi < elTtsVoiceSelect.options.length; vi++) {
        if (elTtsVoiceSelect.options[vi].value === (settings.ttsVoice || '')) {
          hasOpt = true;
          break;
        }
      }
      if (hasOpt) elTtsVoiceSelect.value = settings.ttsVoice || '';
    }
    document.querySelectorAll('[data-set-sleep]').forEach(function(b) {
      b.classList.toggle('active', b.getAttribute('data-set-sleep') === ttsSleepMode);
    });
  }

  function ttsSupported() {
    return typeof window !== 'undefined' && 'speechSynthesis' in window && typeof window.SpeechSynthesisUtterance === 'function';
  }

  function ttsCleanText(raw) {
    var s = String(raw || '')
      .replace(/[\\u200b-\\u200f\\ufeff]/g, '')
      .replace(/\\u3000/g, ' ')
      .replace(/[=_\\-*~—─━·•◆★☆■□]{3,}/g, ' ')
      .replace(/\\s+/g, ' ')
      .trim();
    if (!s || !/[\\u4e00-\\u9fffA-Za-z0-9]/.test(s)) return '';
    return s;
  }

  function ttsSplitText(raw, maxLen) {
    var limit = maxLen || 140;
    var cleaned = ttsCleanText(raw);
    if (!cleaned) return [];
    if (cleaned.length <= limit) return [cleaned];
    var parts = cleaned.match(/[^。！？；.!?;…]+[。！？；.!?;…]*/g) || [cleaned];
    var out = [];
    var buf = '';
    function pushPiece(piece) {
      if (piece.length <= limit + 20) {
        if (buf && (buf.length + piece.length) > limit) {
          out.push(buf.trim());
          buf = piece;
        } else {
          buf += piece;
        }
        return;
      }
      if (buf) {
        out.push(buf.trim());
        buf = '';
      }
      var subs = piece.match(/[^，、,：:]+[，、,：:]*/g) || [piece];
      var subBuf = '';
      for (var si = 0; si < subs.length; si++) {
        var sub = subs[si];
        if (sub.length > limit) {
          if (subBuf) { out.push(subBuf.trim()); subBuf = ''; }
          for (var k = 0; k < sub.length; k += limit) {
            out.push(sub.slice(k, k + limit).trim());
          }
        } else if (subBuf && (subBuf.length + sub.length) > limit) {
          out.push(subBuf.trim());
          subBuf = sub;
        } else {
          subBuf += sub;
        }
      }
      if (subBuf.trim()) out.push(subBuf.trim());
    }
    for (var pi = 0; pi < parts.length; pi++) {
      pushPiece(parts[pi]);
    }
    if (buf.trim()) out.push(buf.trim());
    return out.filter(function(x) { return !!x; });
  }

  function getChineseVoices() {
    if (!ttsSupported()) return [];
    var all = [];
    try { all = window.speechSynthesis.getVoices() || []; } catch (e) { all = []; }
    var zh = all.filter(function(v) {
      var lang = String(v.lang || '').toLowerCase();
      var name = String(v.name || '');
      return lang.indexOf('zh') === 0 || /chinese|中文|普通话|粤语|tingting|meijia|sinji/i.test(name);
    });
    zh.sort(function(a, b) {
      var al = String(a.lang || '').toLowerCase().replace('_', '-');
      var bl = String(b.lang || '').toLowerCase().replace('_', '-');
      var aCn = al === 'zh-cn' ? 0 : 1;
      var bCn = bl === 'zh-cn' ? 0 : 1;
      if (aCn !== bCn) return aCn - bCn;
      var aLoc = a.localService ? 0 : 1;
      var bLoc = b.localService ? 0 : 1;
      if (aLoc !== bLoc) return aLoc - bLoc;
      return String(a.name || '').localeCompare(String(b.name || ''));
    });
    return zh;
  }

  function populateTtsVoices() {
    if (!elTtsVoiceSelect) return;
    var voices = getChineseVoices();
    elTtsVoiceSelect.innerHTML = '';
    var defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = voices.length ? '跟随系统中文（自动）' : '跟随系统默认';
    elTtsVoiceSelect.appendChild(defOpt);
    voices.forEach(function(v) {
      var opt = document.createElement('option');
      opt.value = v.voiceURI || v.name || '';
      var langTag = String(v.lang || '').replace('_', '-');
      opt.textContent = (v.name || opt.value) + (langTag ? (' (' + langTag + ')') : '');
      elTtsVoiceSelect.appendChild(opt);
    });
    if (settings.ttsVoice) {
      elTtsVoiceSelect.value = settings.ttsVoice;
      if (elTtsVoiceSelect.value !== settings.ttsVoice) {
        elTtsVoiceSelect.value = '';
      }
    }
  }

  function pickTtsVoice() {
    var voices = getChineseVoices();
    if (!voices.length) return null;
    if (settings.ttsVoice) {
      for (var i = 0; i < voices.length; i++) {
        if (voices[i].voiceURI === settings.ttsVoice || voices[i].name === settings.ttsVoice) {
          return voices[i];
        }
      }
    }
    return voices[0];
  }

  function acquireWakeLock() {
    if (typeof navigator === 'undefined' || !navigator.wakeLock || !navigator.wakeLock.request) return;
    if (wakeLockSentinel) return;
    try {
      navigator.wakeLock.request('screen').then(function(sentinel) {
        if (ttsState !== 'playing') {
          try { sentinel.release(); } catch (e) {}
          return;
        }
        wakeLockSentinel = sentinel;
        sentinel.addEventListener('release', function() {
          if (wakeLockSentinel === sentinel) wakeLockSentinel = null;
        });
      }).catch(function() {});
    } catch (e) {}
  }

  function releaseWakeLock() {
    if (!wakeLockSentinel) return;
    var s = wakeLockSentinel;
    wakeLockSentinel = null;
    try { s.release().catch(function() {}); } catch (e) {}
  }

  function setTtsHighlight(el, shouldScroll) {
    var prevEl = ttsHighlightEl;
    if (prevEl && prevEl !== el) {
      prevEl.classList.remove('tts-speaking');
    }
    ttsHighlightEl = el || null;
    if (ttsHighlightEl) {
      ttsHighlightEl.classList.add('tts-speaking');
      if (shouldScroll && ttsHighlightEl !== prevEl && typeof ttsHighlightEl.scrollIntoView === 'function') {
        try {
          ttsHighlightEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        } catch (e) {
          ttsHighlightEl.scrollIntoView(true);
        }
      }
    }
  }

  function updateSleepUi() {
    document.querySelectorAll('[data-set-sleep]').forEach(function(b) {
      b.classList.toggle('active', b.getAttribute('data-set-sleep') === ttsSleepMode);
    });
    if (!elTtsSleepPill) return;
    if (ttsSleepMode === 'chapter') {
      elTtsSleepPill.textContent = '本章末停';
      elTtsSleepPill.classList.add('show');
    } else if (ttsSleepEndAt > 0) {
      var remMin = Math.max(1, Math.ceil((ttsSleepEndAt - Date.now()) / 60000));
      elTtsSleepPill.textContent = remMin + '分后停';
      elTtsSleepPill.classList.add('show');
    } else {
      elTtsSleepPill.textContent = '';
      elTtsSleepPill.classList.remove('show');
    }
  }

  function setSleepTimer(mode) {
    ttsSleepMode = String(mode || '0');
    ttsSleepEndAt = 0;
    if (ttsSleepTimer) {
      clearInterval(ttsSleepTimer);
      ttsSleepTimer = null;
    }
    if (ttsSleepMode === '15' || ttsSleepMode === '30' || ttsSleepMode === '60') {
      var mins = Number(ttsSleepMode);
      ttsSleepEndAt = Date.now() + mins * 60000;
      ttsSleepTimer = setInterval(function() {
        if (ttsState === 'idle') {
          updateSleepUi();
          return;
        }
        if (ttsSleepEndAt > 0 && Date.now() >= ttsSleepEndAt) {
          setSleepTimer('0');
          stopTts('定时时间到，已停止听书');
          return;
        }
        updateSleepUi();
      }, 15000);
    }
    updateSleepUi();
  }

  function updateTtsUi() {
    var active = ttsState !== 'idle';
    if (elBarTts) {
      elBarTts.classList.toggle('active', active);
      elBarTts.textContent = ttsState === 'playing' ? '听书中' : (ttsState === 'paused' ? '已暂停' : '听书');
    }
    if (elTtsDock) {
      elTtsDock.classList.toggle('visible', active);
      elTtsDock.classList.toggle('lifted', active && barsVisible);
      elTtsDock.classList.toggle('hidden-by-sheet', active && sheetVisible);
      elTtsDock.setAttribute('aria-hidden', (active && !sheetVisible) ? 'false' : 'true');
    }
    if (elTtsToggle) {
      elTtsToggle.textContent = ttsState === 'playing' ? '暂停' : '继续';
    }
    var rateText = (settings.ttsRate || 1.0).toFixed(1) + 'x';
    if (elTtsRateQuick) elTtsRateQuick.textContent = rateText;
    updateSleepUi();
  }

  function buildTtsQueue() {
    var queue = [];
    var titleClean = elTitle ? ttsCleanText(elTitle.textContent) : '';
    if (titleClean) {
      ttsSplitText(titleClean, 140).forEach(function(t) {
        queue.push({ text: t, el: elTitle, paraIdx: 0 });
      });
    }
    var paras = elContent ? elContent.querySelectorAll('p') : [];
    for (var i = 0; i < paras.length; i++) {
      var pEl = paras[i];
      var pClean = ttsCleanText(pEl.textContent);
      if (!pClean) continue;
      if (i === 0 && titleClean && pClean === titleClean) continue;
      var chunks = ttsSplitText(pClean, 140);
      for (var c = 0; c < chunks.length; c++) {
        queue.push({ text: chunks[c], el: pEl, paraIdx: i + 1 });
      }
    }
    return queue;
  }

  function findFirstVisibleParaIdx() {
    if ((window.scrollY || 0) < 40) return 0;
    var paras = elContent ? elContent.querySelectorAll('p') : [];
    for (var i = 0; i < paras.length; i++) {
      var rect = paras[i].getBoundingClientRect();
      if (rect.bottom > 48 && rect.height > 0) {
        return i + 1;
      }
    }
    return 0;
  }

  function findChunkIdxForPara(queue, paraIdx) {
    for (var i = 0; i < queue.length; i++) {
      if (queue[i].paraIdx >= paraIdx) return i;
    }
    return 0;
  }

  function stopTts(toastMsg) {
    ttsSessionId++;
    ttsState = 'idle';
    ttsPendingAuto = false;
    ttsQueue = [];
    ttsChunkIdx = 0;
    ttsCurrentUtterance = null;
    if (ttsSupported()) {
      try { window.speechSynthesis.cancel(); } catch (e) {}
    }
    setTtsHighlight(null, false);
    releaseWakeLock();
    updateTtsUi();
    if (toastMsg) showToast(toastMsg);
  }

  function pauseTts() {
    if (ttsState !== 'playing') return;
    ttsSessionId++;
    ttsState = 'paused';
    ttsPendingAuto = false;
    ttsCurrentUtterance = null;
    if (ttsSupported()) {
      try { window.speechSynthesis.cancel(); } catch (e) {}
    }
    releaseWakeLock();
    updateTtsUi();
  }

  function speakCurrentChunk(needCancel) {
    if (!ttsSupported()) {
      stopTts('当前浏览器不支持语音朗读');
      return;
    }
    if (ttsSleepEndAt > 0 && Date.now() >= ttsSleepEndAt) {
      setSleepTimer('0');
      stopTts('定时时间到，已停止听书');
      return;
    }
    if (!ttsQueue.length) {
      stopTts('当前章节暂无可朗读正文');
      return;
    }
    if (ttsChunkIdx >= ttsQueue.length) {
      if (ttsSleepMode === 'chapter') {
        setSleepTimer('0');
        stopTts('本章朗读完毕，已定时停止');
        return;
      }
      if (state && !state.is_shell && state.next_cached_url) {
        ttsPendingAuto = true;
        switchChapter('next');
        return;
      }
      stopTts('已朗读至缓存末章');
      return;
    }
    var item = ttsQueue[ttsChunkIdx];
    var mySession = ++ttsSessionId;
    if (needCancel !== false) {
      try { window.speechSynthesis.cancel(); } catch (e) {}
    }
    var u = new window.SpeechSynthesisUtterance(item.text);
    var voice = pickTtsVoice();
    if (voice) u.voice = voice;
    u.lang = (voice && voice.lang) ? voice.lang : 'zh-CN';
    u.rate = settings.ttsRate || 1.0;
    u.pitch = 1.0;
    ttsCurrentUtterance = u;
    ttsState = 'playing';
    setTtsHighlight(item.el, true);
    updateTtsUi();
    acquireWakeLock();

    u.onend = function() {
      if (mySession !== ttsSessionId || ttsState !== 'playing') return;
      ttsCurrentUtterance = null;
      ttsChunkIdx++;
      speakCurrentChunk(false);
    };
    u.onerror = function(ev) {
      if (mySession !== ttsSessionId) return;
      var code = ev && ev.error ? String(ev.error) : '';
      if (code === 'canceled' || code === 'interrupted') return;
      ttsState = 'paused';
      ttsCurrentUtterance = null;
      releaseWakeLock();
      updateTtsUi();
      showToast('朗读中断，可点继续重试');
    };
    try {
      window.speechSynthesis.speak(u);
    } catch (e) {
      ttsState = 'paused';
      ttsCurrentUtterance = null;
      releaseWakeLock();
      updateTtsUi();
      showToast('启动朗读失败，请重试');
    }
  }

  function startTtsFrom(paraIdx) {
    if (!ttsSupported()) {
      showToast('当前浏览器不支持语音朗读');
      return;
    }
    if (!state || state.is_shell) {
      showToast('暂无可朗读章节');
      return;
    }
    populateTtsVoices();
    ttsQueue = buildTtsQueue();
    if (!ttsQueue.length) {
      showToast('当前章节暂无可朗读正文');
      return;
    }
    var startPara = (typeof paraIdx === 'number') ? paraIdx : findFirstVisibleParaIdx();
    ttsChunkIdx = findChunkIdxForPara(ttsQueue, startPara);
    speakCurrentChunk();
  }

  function jumpTtsPara(delta) {
    if (ttsState === 'idle' || !ttsQueue.length) return;
    var curItem = ttsQueue[Math.min(ttsChunkIdx, ttsQueue.length - 1)];
    var curPara = curItem ? curItem.paraIdx : 0;
    var targetIdx = -1;
    if (delta > 0) {
      for (var i = ttsChunkIdx + 1; i < ttsQueue.length; i++) {
        if (ttsQueue[i].paraIdx > curPara) {
          targetIdx = i;
          break;
        }
      }
      if (targetIdx < 0) {
        if (state && state.next_cached_url) {
          ttsPendingAuto = (ttsState === 'playing');
          switchChapter('next');
        } else {
          showToast('已是本章最后一段');
        }
        return;
      }
    } else {
      var prevPara = -1;
      for (var j = ttsChunkIdx - 1; j >= 0; j--) {
        if (ttsQueue[j].paraIdx < curPara) {
          prevPara = ttsQueue[j].paraIdx;
          break;
        }
      }
      if (prevPara < 0) {
        if (ttsChunkIdx > 0) {
          targetIdx = 0;
        } else if (state && state.prev_cached_url) {
          ttsPendingAuto = (ttsState === 'playing');
          switchChapter('prev');
          return;
        } else {
          showToast('已是本章第一段');
          return;
        }
      } else {
        targetIdx = findChunkIdxForPara(ttsQueue, prevPara);
      }
    }
    ttsChunkIdx = targetIdx;
    if (ttsState === 'playing') {
      speakCurrentChunk();
    } else {
      setTtsHighlight(ttsQueue[ttsChunkIdx].el, true);
      updateTtsUi();
    }
  }

  function setTtsRate(newRate, notify) {
    settings.ttsRate = Math.max(0.7, Math.min(2.2, Math.round(newRate * 10) / 10));
    applySettings();
    saveSettings();
    if (ttsState === 'playing') {
      speakCurrentChunk();
    }
    if (notify) showToast('朗读语速 ' + settings.ttsRate.toFixed(1) + 'x');
  }

  if (ttsSupported()) {
    populateTtsVoices();
    try {
      if ('onvoiceschanged' in window.speechSynthesis) {
        window.speechSynthesis.onvoiceschanged = populateTtsVoices;
      }
    } catch (e) {}
  }

  if (elTtsVoiceSelect) {
    elTtsVoiceSelect.addEventListener('change', function() {
      settings.ttsVoice = elTtsVoiceSelect.value || '';
      saveSettings();
      if (ttsState === 'playing') {
        speakCurrentChunk();
      }
    });
  }

  function showToast(msg) {
    if (!elToast) return;
    elToast.textContent = msg;
    elToast.classList.add('show');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function() { elToast.classList.remove('show'); }, 1800);
  }

  function setBars(visible) {
    barsVisible = !!visible;
    elTopbar.classList.toggle('visible', barsVisible);
    elBottombar.classList.toggle('visible', barsVisible);
    if (!barsVisible) setSheet(false);
    if (barsVisible) updateLocalStats();
    updateTtsUi();
  }

  function setSheet(visible) {
    sheetVisible = !!visible;
    elSheet.classList.toggle('visible', sheetVisible);
    elSheet.setAttribute('aria-hidden', sheetVisible ? 'false' : 'true');
    if (sheetVisible) {
      updateLocalStats();
      populateTtsVoices();
    }
    updateTtsUi();
  }

  function cachePageHref(chUrl) {
    return '/cache?url=' + encodeURIComponent(chUrl);
  }

  function recordLastView() {
    if (!state || state.is_shell || !state.chapter_url) return;
    try {
      sessionStorage.setItem(SESS_KEY, '1');
      localStorage.setItem(LAST_KEY, JSON.stringify({
        type: 'cache',
        url: cachePageHref(state.chapter_url),
        bookKey: state.book_key,
        chapterTitle: state.chapter_title,
        ts: Date.now()
      }));
    } catch (e) {}
  }

  function loadScrollMap() {
    try {
      var raw = localStorage.getItem(SCROLL_KEY);
      var map = raw ? JSON.parse(raw) : {};
      return (map && typeof map === 'object') ? map : {};
    } catch (e) { return {}; }
  }

  function saveScrollPos(immediate) {
    if (!isReaderActive() || !state || state.is_shell || !state.chapter_url) return;
    var doSave = function() {
      try {
        var map = loadScrollMap();
        map[state.chapter_url] = { y: Math.max(0, Math.round(window.scrollY || 0)), ts: Date.now() };
        var keys = Object.keys(map);
        if (keys.length > 40) {
          keys.sort(function(a, b) { return (map[a].ts || 0) - (map[b].ts || 0); });
          for (var i = 0; i < keys.length - 40; i++) delete map[keys[i]];
        }
        localStorage.setItem(SCROLL_KEY, JSON.stringify(map));
      } catch (e) {}
    };
    if (immediate) {
      if (scrollSaveTimer) { clearTimeout(scrollSaveTimer); scrollSaveTimer = null; }
      doSave();
      return;
    }
    if (scrollSaveTimer) clearTimeout(scrollSaveTimer);
    scrollSaveTimer = setTimeout(doSave, 240);
  }

  function restoreInitialScroll() {
    if (!state || !state.chapter_url) return;
    var map = loadScrollMap();
    var rec = map[state.chapter_url];
    if (rec && rec.y > 40) {
      requestAnimationFrame(function() {
        window.scrollTo(0, rec.y);
      });
    }
  }

  function reportProgress(data) {
    if (!data || !data.book_key || !data.chapter_url) return;
    var store = window.NCR_OFFLINE;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      if (store) store.queueProgress(data.book_key, data.chapter_title, data.chapter_url);
      return;
    }
    var doFetch = store && store.fetchWithTimeout ? store.fetchWithTimeout : fetch;
    doFetch('/api/progress', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      keepalive: true,
      body: JSON.stringify({
        book_key: data.book_key,
        chapter_title: data.chapter_title,
        chapter_url: data.chapter_url
      })
    }, 4000).then(function(r) {
      if (!r || !r.ok) {
        if (store) store.queueProgress(data.book_key, data.chapter_title, data.chapter_url);
      } else if (store) {
        store.flushProgressQueue();
      }
    }).catch(function() {
      if (store) store.queueProgress(data.book_key, data.chapter_title, data.chapter_url);
    });
  }

  function setNavBtn(el, targetUrl, disabledText, enabledText) {
    if (!el) return;
    if (targetUrl) {
      el.setAttribute('href', cachePageHref(targetUrl));
      el.classList.remove('disabled');
      el.removeAttribute('aria-disabled');
      if (enabledText) el.textContent = enabledText;
    } else {
      el.setAttribute('href', '#');
      el.classList.add('disabled');
      el.setAttribute('aria-disabled', 'true');
      if (disabledText) el.textContent = disabledText;
    }
  }

  function updateLocalStats() {
    var store = window.NCR_OFFLINE;
    if (!store) return;
    store.getStats().then(function(st) {
      if (elLocalStat) elLocalStat.textContent = '共 ' + (st.total || 0) + ' 章';
    });
  }

  function updateAheadBadge(aheadCount) {
    if (!elCacheBadge) return;
    if (!state || state.is_shell || !state.chapter_url) {
      elCacheBadge.textContent = '';
      elCacheBadge.classList.remove('ready');
      return;
    }
    if (!state.next_cached_url) {
      elCacheBadge.textContent = '末章已缓存';
      elCacheBadge.classList.add('ready');
    } else if (aheadCount > 0) {
      elCacheBadge.textContent = '已预缓 ' + aheadCount + ' 章';
      elCacheBadge.classList.add('ready');
    } else {
      elCacheBadge.textContent = '仅本章';
      elCacheBadge.classList.remove('ready');
    }
  }

  function ensureAheadCached(forceToast) {
    var store = window.NCR_OFFLINE;
    if (!store || !state || state.is_shell || !state.chapter_url) return Promise.resolve();
    var targetAhead = settings.prefetchCount || 10;
    var myRunId = ++prefetchRunId;
    var anchorUrl = state.chapter_url;
    var fetchedCount = 0;

    function step() {
      if (myRunId !== prefetchRunId || !isReaderActive() || !state || state.chapter_url !== anchorUrl) {
        return Promise.resolve();
      }
      return store.countAhead(anchorUrl, targetAhead).then(function(info) {
        if (myRunId !== prefetchRunId || !isReaderActive()) return;
        updateAheadBadge(info.count);
        if (info.count >= targetAhead || !info.nextMissingUrl) {
          if (forceToast) {
            if (fetchedCount > 0) {
              showToast('已逐章预缓后续 ' + info.count + ' 章');
            } else {
              showToast(info.count > 0 ? ('后续 ' + info.count + ' 章已在本地缓存') : '已到缓存末章');
            }
          }
          return;
        }
        if (typeof navigator !== 'undefined' && navigator.onLine === false) {
          if (forceToast) showToast('当前离线，本地已预缓 ' + info.count + ' 章');
          return;
        }
        var nextUrl = info.nextMissingUrl;
        var apiUrl = '/api/cache?url=' + encodeURIComponent(nextUrl) + '&sync=0';
        return store.fetchWithTimeout(apiUrl, {}, 6000)
          .then(function(r) { return (r && r.ok) ? r.json() : null; })
          .then(function(ch) {
            if (myRunId !== prefetchRunId) return;
            if (!ch || !ch.ok || !ch.chapter_url) {
              if (forceToast) showToast('暂无更多可预缓章节');
              return;
            }
            fetchedCount++;
            if (prefetchCache.size >= 30) {
              var fk = prefetchCache.keys().next().value;
              prefetchCache.delete(fk);
            }
            prefetchCache.set(ch.chapter_url, ch);
            return store.saveChapters([ch]).then(function() {
              if (myRunId !== prefetchRunId) return;
              updateAheadBadge(info.count + 1);
              updateLocalStats();
              return new Promise(function(resolve) {
                setTimeout(function() {
                  step().then(resolve);
                }, 120);
              });
            });
          })
          .catch(function() {
            if (forceToast && myRunId === prefetchRunId) {
              showToast('网络不佳，已预缓 ' + info.count + ' 章');
            }
          });
      });
    }

    return step();
  }

  function renderChapter(data, opts) {
    opts = opts || {};
    var shouldContinueTts = ttsPendingAuto || ttsState === 'playing';
    ttsPendingAuto = false;
    if (ttsState !== 'idle') {
      ttsSessionId++;
      ttsCurrentUtterance = null;
      if (ttsSupported()) {
        try { window.speechSynthesis.cancel(); } catch (e) {}
      }
      setTtsHighlight(null, false);
    }

    state = data;
    document.title = data.chapter_title + ' - 离线阅读';
    elTopTitle.textContent = data.chapter_title;
    elBookName.textContent = data.book_title;
    elTitle.textContent = data.chapter_title;
    elOriginLink.setAttribute('href', data.chapter_url || '#');
    elFootToc.setAttribute('href', data.toc_href || '/?home=1');
    elBarToc.setAttribute('href', data.toc_href || '/?home=1');

    var frag = document.createDocumentFragment();
    (data.paragraphs || []).forEach(function(line) {
      var p = document.createElement('p');
      p.textContent = line;
      frag.appendChild(p);
    });
    elContent.innerHTML = '';
    elContent.appendChild(frag);
    elTailSpacer.style.height = '0px';

    setNavBtn(elFootPrev, data.prev_cached_url, '上一章', '上一章');
    setNavBtn(elBarPrev, data.prev_cached_url, '上一章', '上一章');
    setNavBtn(elFootNext, data.next_cached_url, '已到缓存末章', '下一章');
    setNavBtn(elBarNext, data.next_cached_url, '末章', '下一章');

    setBars(false);
    if (!opts.keepScroll) {
      window.scrollTo(0, 0);
    } else {
      restoreInitialScroll();
    }
    if (!embeddedMode && window.history && window.history.replaceState) {
      window.history.replaceState(null, '', cachePageHref(data.chapter_url));
    }
    recordLastView();
    if (!opts.keepScroll) saveScrollPos(true);
    if (window.NCR_OFFLINE) {
      window.NCR_OFFLINE.saveChapters([data]);
    }
    if (opts.reportRemote) {
      reportProgress(data);
    }
    ensureAheadCached(false);
    if (shouldContinueTts) {
      startTtsFrom(0);
    } else if (ttsState === 'paused') {
      stopTts();
    }
  }

  function renderOfflineUnavailable(msg) {
    stopTts();
    state = { is_shell: true };
    elTopTitle.textContent = '暂无本地缓存';
    elBookName.textContent = '离线模式';
    elTitle.textContent = '无法加载章节';
    elContent.innerHTML = '<div class="offline-empty">' + (msg || '当前网络异常，且本地暂未缓存该章节。请联网后打开一次书架或章节以完成本地缓存。') + '</div>';
    setNavBtn(elFootPrev, '', '上一章', '上一章');
    setNavBtn(elBarPrev, '', '上一章', '上一章');
    setNavBtn(elFootNext, '', '已到缓存末章', '下一章');
    setNavBtn(elBarNext, '', '末章', '下一章');
    setBars(true);
  }

  function switchChapter(dir) {
    if (loadingChapter || !state || state.is_shell) return;
    var targetUrl = dir === 'prev' ? state.prev_cached_url : state.next_cached_url;
    if (!targetUrl) {
      if (ttsPendingAuto) {
        stopTts(dir === 'prev' ? '已经是缓存首章' : '已朗读至缓存末章');
      } else {
        showToast(dir === 'prev' ? '已经是缓存首章' : '已到缓存末章');
      }
      return;
    }
    if (prefetchCache.has(targetUrl)) {
      var memCached = prefetchCache.get(targetUrl);
      prefetchCache.delete(targetUrl);
      renderChapter(memCached, { reportRemote: true });
      return;
    }
    var store = window.NCR_OFFLINE;
    var idbPromise = store ? store.getChapter(targetUrl) : Promise.resolve(null);
    idbPromise.then(function(localCh) {
      if (localCh && localCh.chapter_url) {
        renderChapter(localCh, { reportRemote: true });
        return;
      }
      if (typeof navigator !== 'undefined' && navigator.onLine === false) {
        if (ttsPendingAuto) {
          stopTts('当前离线，下一章尚未本地缓存');
        } else {
          showToast('当前离线，该章尚未本地缓存');
        }
        return;
      }
      loadingChapter = true;
      var singleUrl = '/api/cache?url=' + encodeURIComponent(targetUrl) + '&sync=1';
      var fetchFn = store && store.fetchWithTimeout ? store.fetchWithTimeout : fetch;
      fetchFn(singleUrl, {}, 6000)
        .then(function(r) {
          if (!r || !r.ok) throw new Error('HTTP ' + (r ? r.status : 0));
          return r.json();
        })
        .then(function(ch) {
          loadingChapter = false;
          if (ch && ch.ok && ch.chapter_url) {
            renderChapter(ch, { reportRemote: false });
          } else {
            if (ttsPendingAuto) stopTts('下一章加载失败，已停止听书');
            else showToast('章节加载失败，请稍后重试');
          }
        })
        .catch(function() {
          loadingChapter = false;
          if (ttsPendingAuto) stopTts('网络不佳，未能加载下一章');
          else showToast('网络不佳，未能加载下一章');
        });
    });
  }

  function collectTextLineRects() {
    var rects = [];
    if (!elContent || !document.createRange) return rects;
    var walker = document.createTreeWalker(elContent, NodeFilter.SHOW_TEXT, null);
    var node;
    var range = document.createRange();
    while ((node = walker.nextNode())) {
      if (!node.nodeValue || !node.nodeValue.trim()) continue;
      range.selectNodeContents(node);
      var list = range.getClientRects();
      for (var i = 0; i < list.length; i++) {
        var r = list[i];
        if (r.height > 4 && r.width > 1) {
          rects.push({ top: r.top, bottom: r.bottom });
        }
      }
    }
    rects.sort(function(a, b) { return a.top - b.top; });
    var merged = [];
    for (var j = 0; j < rects.length; j++) {
      var cur = rects[j];
      if (!merged.length || Math.abs(cur.top - merged[merged.length - 1].top) > 6) {
        merged.push({ top: cur.top, bottom: cur.bottom });
      } else {
        merged[merged.length - 1].bottom = Math.max(merged[merged.length - 1].bottom, cur.bottom);
      }
    }
    return merged;
  }

  function pageScroll(direction) {
    var h = window.innerHeight || document.documentElement.clientHeight || 640;
    var visibleTop = 18;
    var visibleBottom = h - 18;
    var lines = collectTextLineRects();
    var curScroll = window.scrollY || 0;
    var maxScroll = Math.max(0, (document.documentElement.scrollHeight || 0) - h);
    var nearBottom = curScroll >= maxScroll - 16;

    if (direction > 0) {
      if (nearBottom) {
        switchChapter('next');
        return;
      }
      var targetLine = null;
      for (var i = 0; i < lines.length; i++) {
        var r = lines[i];
        if (r.top < visibleBottom && r.bottom > visibleBottom - 2) {
          targetLine = r;
          break;
        }
      }
      if (!targetLine) {
        for (var k = lines.length - 1; k >= 0; k--) {
          var r2 = lines[k];
          if (r2.top >= visibleTop && r2.bottom <= visibleBottom + 2) {
            targetLine = r2;
            break;
          }
        }
      }
      var delta = targetLine
        ? Math.round(targetLine.top - visibleTop)
        : Math.round(visibleBottom - visibleTop - 24);
      if (delta <= 12) {
        window.scrollBy({ top: Math.max(60, Math.round(visibleBottom - visibleTop - 24)), behavior: 'smooth' });
        return;
      }
      var neededScroll = curScroll + delta;
      if (elTailSpacer && neededScroll > maxScroll) {
        var curH = parseFloat(elTailSpacer.style.height) || 0;
        elTailSpacer.style.height = Math.ceil(curH + (neededScroll - maxScroll)) + 'px';
      }
      window.scrollBy({ top: delta, behavior: 'smooth' });
    } else {
      if (curScroll <= 4) {
        switchChapter('prev');
        return;
      }
      var firstLine = null;
      for (var m = 0; m < lines.length; m++) {
        var r3 = lines[m];
        if (r3.top >= Math.max(0, visibleTop - 5) && r3.bottom <= visibleBottom + 2) {
          firstLine = r3;
          break;
        }
      }
      var deltaUp = firstLine
        ? -Math.round(visibleBottom - firstLine.bottom)
        : -Math.round(visibleBottom - visibleTop - 24);
      window.scrollBy({
        top: deltaUp < -12 ? deltaUp : -Math.round(visibleBottom - visibleTop - 24),
        behavior: 'smooth'
      });
    }
  }

  function openOfflineTarget(bookKey, chapterUrl) {
    var store = window.NCR_OFFLINE;
    document.body.classList.add('ncr-reader-active');
    applySettings();
    if (!store) {
      renderOfflineUnavailable();
      return Promise.resolve(false);
    }
    var lookup = chapterUrl
      ? store.getChapter(chapterUrl).then(function(ch) {
          return ch || (bookKey ? store.getLatestChapterForBook(bookKey) : null);
        })
      : (bookKey ? store.getLatestChapterForBook(bookKey) : Promise.resolve(null));

    return lookup.then(function(ch) {
      if (ch && ch.chapter_url) {
        renderChapter(ch, { keepScroll: true, reportRemote: true });
        showToast('正在阅读本地缓存章节');
        return true;
      }
      if (typeof navigator !== 'undefined' && navigator.onLine !== false && (chapterUrl || bookKey)) {
        var apiUrl = chapterUrl
          ? ('/api/cache?url=' + encodeURIComponent(chapterUrl) + '&sync=1')
          : '';
        if (apiUrl) {
          return store.fetchWithTimeout(apiUrl, {}, 6000)
            .then(function(r) { return (r && r.ok) ? r.json() : null; })
            .then(function(ch) {
              if (ch && ch.ok && ch.chapter_url) {
                renderChapter(ch, { keepScroll: true, reportRemote: false });
                return true;
              }
              renderOfflineUnavailable();
              return false;
            })
            .catch(function() {
              renderOfflineUnavailable();
              return false;
            });
        }
      }
      renderOfflineUnavailable();
      return false;
    });
  }

  function exitEmbeddedMode() {
    stopTts();
    prefetchRunId++;
    saveScrollPos(true);
    document.body.classList.remove('ncr-reader-active');
    setBars(false);
    var meta = document.getElementById('ncr-theme-color');
    if (meta) {
      var dark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
      meta.setAttribute('content', dark ? '#0f0f11' : '#f6f1e7');
    }
    try { localStorage.setItem(LAST_KEY, JSON.stringify({ type: 'home', ts: Date.now() })); } catch (e) {}
    if (typeof window.__NCR_REFRESH_BOOKSHELF__ === 'function') {
      window.__NCR_REFRESH_BOOKSHELF__();
    }
  }

  document.addEventListener('click', function(e) {
    if (!isReaderActive()) return;
    var target = e.target;
    if (!target || !target.closest) return;

    if (embeddedMode && target.closest('#r-home-btn')) {
      e.preventDefault();
      exitEmbeddedMode();
      return;
    }

    var navEl = target.closest('[data-nav]');
    if (navEl) {
      e.preventDefault();
      if (!navEl.classList.contains('disabled')) {
        switchChapter(navEl.getAttribute('data-nav'));
      }
      return;
    }

    if (target.closest('#r-bar-tts')) {
      if (ttsState === 'idle') {
        setBars(false);
        startTtsFrom();
      } else if (ttsState === 'playing') {
        pauseTts();
      } else {
        speakCurrentChunk();
      }
      return;
    }
    if (target.closest('#r-tts-toggle')) {
      if (ttsState === 'playing') {
        pauseTts();
      } else if (ttsState === 'paused') {
        speakCurrentChunk();
      } else {
        startTtsFrom();
      }
      return;
    }
    if (target.closest('#r-tts-prev')) {
      jumpTtsPara(-1);
      return;
    }
    if (target.closest('#r-tts-next')) {
      jumpTtsPara(1);
      return;
    }
    if (target.closest('#r-tts-rate-quick')) {
      var curR = Number((settings.ttsRate || 1.0).toFixed(1));
      var rIdx = TTS_QUICK_RATES.indexOf(curR);
      var nextR = TTS_QUICK_RATES[(rIdx + 1) % TTS_QUICK_RATES.length];
      setTtsRate(nextR, true);
      return;
    }
    if (target.closest('#r-tts-sleep-pill')) {
      setBars(true);
      setSheet(true);
      return;
    }
    if (target.closest('#r-tts-stop')) {
      stopTts('已停止听书');
      return;
    }
    if (target.closest('#r-tts-rate-dec')) {
      setTtsRate((settings.ttsRate || 1.0) - 0.1, false);
      return;
    }
    if (target.closest('#r-tts-rate-inc')) {
      setTtsRate((settings.ttsRate || 1.0) + 0.1, false);
      return;
    }
    var sleepBtn = target.closest('[data-set-sleep]');
    if (sleepBtn) {
      var sm = sleepBtn.getAttribute('data-set-sleep') || '0';
      setSleepTimer(sm);
      showToast(sm === '0' ? '已关闭定时停止' : (sm === 'chapter' ? '已设为本章末停止' : ('已设为 ' + sm + ' 分钟后停止')));
      return;
    }

    if (target.closest('#r-bar-settings')) {
      setSheet(!sheetVisible);
      return;
    }
    if (target.closest('#r-sheet-close')) {
      setSheet(false);
      return;
    }

    var themeBtn = target.closest('[data-set-theme]');
    if (themeBtn) {
      settings.theme = themeBtn.getAttribute('data-set-theme');
      applySettings();
      saveSettings();
      return;
    }
    var fontBtn = target.closest('[data-set-font]');
    if (fontBtn) {
      settings.fontFamily = fontBtn.getAttribute('data-set-font');
      applySettings();
      saveSettings();
      return;
    }
    var preBtn = target.closest('[data-set-prefetch]');
    if (preBtn) {
      settings.prefetchCount = Number(preBtn.getAttribute('data-set-prefetch')) || 10;
      applySettings();
      saveSettings();
      ensureAheadCached(true);
      return;
    }
    if (target.closest('#r-cache-now')) {
      ensureAheadCached(true);
      return;
    }
    if (target.closest('#r-cache-clear')) {
      if (window.NCR_OFFLINE) {
        prefetchRunId++;
        window.NCR_OFFLINE.clearLocalCache().then(function() {
          prefetchCache.clear();
          updateAheadBadge(0);
          updateLocalStats();
          showToast('已清空本地章节缓存');
        });
      }
      return;
    }
    if (target.closest('#r-fs-dec')) {
      settings.fontSize = Math.max(15, settings.fontSize - 1);
      applySettings();
      saveSettings();
      return;
    }
    if (target.closest('#r-fs-inc')) {
      settings.fontSize = Math.min(28, settings.fontSize + 1);
      applySettings();
      saveSettings();
      return;
    }
    if (target.closest('#r-tap-toggle')) {
      settings.tapToPage = !settings.tapToPage;
      applySettings();
      saveSettings();
      return;
    }

    if (target.closest('#r-topbar, #r-bottombar, #r-sheet, #r-tts-dock, a, button, input, select')) {
      return;
    }

    var sel = window.getSelection ? window.getSelection().toString() : '';
    if (sel && sel.trim().length > 0) return;

    if (sheetVisible) {
      setSheet(false);
      setBars(false);
      return;
    }
    if (barsVisible) {
      setBars(false);
      return;
    }

    var h = window.innerHeight || document.documentElement.clientHeight || 640;
    var ratio = e.clientY / Math.max(1, h);
    if (!settings.tapToPage) {
      setBars(true);
      return;
    }
    if (ratio < 0.30) {
      pageScroll(-1);
    } else if (ratio <= 0.50) {
      setBars(true);
    } else {
      pageScroll(1);
    }
  });

  document.addEventListener('dblclick', function(e) {
    if (!isReaderActive() || ttsState === 'idle') return;
    var p = e.target && e.target.closest ? e.target.closest('#r-content p') : null;
    if (!p || !elContent) return;
    var paras = elContent.querySelectorAll('p');
    for (var i = 0; i < paras.length; i++) {
      if (paras[i] === p) {
        startTtsFrom(i + 1);
        showToast('已从该段开始朗读');
        return;
      }
    }
  });

  window.addEventListener('scroll', function() {
    saveScrollPos(false);
  }, { passive: true });

  window.addEventListener('pagehide', function() {
    stopTts();
    saveScrollPos(true);
    recordLastView();
  });

  document.addEventListener('visibilitychange', function() {
    if (document.visibilityState === 'hidden') {
      saveScrollPos(true);
      recordLastView();
    } else if (document.visibilityState === 'visible' && isReaderActive()) {
      ensureAheadCached(false);
      if (ttsState === 'playing') acquireWakeLock();
    }
  });

  window.NCR_READER = {
    openOfflineTarget: openOfflineTarget,
    ensureAheadCached: ensureAheadCached,
    startTtsFrom: startTtsFrom,
    stopTts: stopTts,
    ttsCleanText: ttsCleanText,
    ttsSplitText: ttsSplitText
  };

  applySettings();
  if (!embeddedMode) {
    var qsParams = new URLSearchParams(window.location.search || '');
    var qUrl = qsParams.get('url') || '';
    var qKey = qsParams.get('key') || '';
    if (state && !state.is_shell && (!qUrl || qUrl === state.chapter_url)) {
      recordLastView();
      restoreInitialScroll();
      if (window.NCR_OFFLINE) window.NCR_OFFLINE.saveChapters([state]);
      ensureAheadCached(false);
    } else {
      // 由 Service Worker 返回的 /cache-shell 或跨章离线唤醒
      var targetUrl = qUrl;
      var targetKey = qKey;
      if (!targetUrl && !targetKey) {
        try {
          var lastRaw = localStorage.getItem(LAST_KEY);
          var lastObj = lastRaw ? JSON.parse(lastRaw) : null;
          if (lastObj) {
            targetKey = lastObj.bookKey || '';
            if (lastObj.url && lastObj.url.indexOf('url=') >= 0) {
              targetUrl = new URLSearchParams(lastObj.url.split('?')[1] || '').get('url') || '';
            }
          }
        } catch (e) {}
      }
      openOfflineTarget(targetKey, targetUrl);
    }
  }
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


UI_BUILD_HASH = hashlib.sha1(
    (
        BASE_THEME_CSS
        + READER_STYLES
        + READER_CORE_SCRIPT
        + OFFLINE_IDB_SCRIPT
        + PWA_HOME_BOOT_SCRIPT
        + PWA_STANDALONE_NAV_SCRIPT
        + render_reader_body_markup()
        + "vocab-v2"
    ).encode("utf-8")
).hexdigest()[:10]


SERVICE_WORKER_JS = f"""const SW_CACHE_SHELL = 'ncr-shell-{UI_BUILD_HASH}';
const SW_CACHE_DATA = 'ncr-data-{UI_BUILD_HASH}';
const SHELL_URLS = [
  '/',
  '/cache-shell',
  '/manifest.json',
  '/apple-touch-icon.png?v=2',
  '/icon-192.png?v=2',
  '/icon-512.png?v=2'
];

self.addEventListener('install', (event) => {{
  event.waitUntil(
    caches.open(SW_CACHE_SHELL)
      .then((cache) => cache.addAll(SHELL_URLS.map((u) => new Request(u, {{ cache: 'reload' }}))))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting())
  );
}});

self.addEventListener('activate', (event) => {{
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys.filter((k) => k !== SW_CACHE_SHELL && k !== SW_CACHE_DATA)
          .map((k) => caches.delete(k))
    )).then(() => self.clients.claim())
  );
}});

function fetchWithTimeout(request, timeoutMs) {{
  if (typeof AbortController === 'undefined') {{
    return fetch(request);
  }}
  const ctrl = new AbortController();
  const tid = setTimeout(() => ctrl.abort(), timeoutMs);
  return fetch(request, {{ signal: ctrl.signal }}).finally(() => clearTimeout(tid));
}}

self.addEventListener('fetch', (event) => {{
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 静态图标与清单：缓存优先 + 后台更新
  if (url.pathname === '/manifest.json' || url.pathname.endsWith('.png')) {{
    event.respondWith(
      caches.match(req).then((cached) => {{
        const net = fetch(req).then((resp) => {{
          if (resp && resp.ok) {{
            const copy = resp.clone();
            caches.open(SW_CACHE_SHELL).then((c) => c.put(req, copy));
          }}
          return resp;
        }}).catch(() => cached);
        return cached || net;
      }})
    );
    return;
  }}

  // 页面导航：4.5 秒网络优先（兼容跨洋 Tailscale 延迟），超时或断网立即回退本地 Shell（零白屏）
  if (req.mode === 'navigate') {{
    event.respondWith(
      fetchWithTimeout(req, 4500).then((resp) => {{
        if (resp && resp.ok) {{
          if (url.pathname === '/' || url.pathname === '/index.html') {{
            const copy = resp.clone();
            caches.open(SW_CACHE_SHELL).then((c) => c.put('/', copy));
          }} else if (url.pathname === '/vocab') {{
            const copy = resp.clone();
            caches.open(SW_CACHE_DATA).then((c) => c.put('/vocab', copy));
          }} else if (url.pathname === '/book') {{
            const copy = resp.clone();
            caches.open(SW_CACHE_DATA).then((c) => c.put(req, copy));
          }}
        }}
        return resp;
      }}).catch(async () => {{
        if (url.pathname === '/cache' || url.pathname === '/cache-shell' || url.pathname === '/read') {{
          const shell = await caches.match('/cache-shell');
          if (shell) return shell;
        }}
        if (url.pathname === '/vocab') {{
          const cachedVocab = await caches.match('/vocab');
          if (cachedVocab) return cachedVocab;
        }}
        if (url.pathname === '/book') {{
          const cachedToc = await caches.match(req);
          if (cachedToc) return cachedToc;
        }}
        const home = await caches.match('/');
        if (home) return home;
        return new Response('<h3>当前离线，请联网后打开一次书架以激活离线缓存</h3>', {{
          status: 503,
          headers: {{ 'Content-Type': 'text/html; charset=utf-8' }}
        }});
      }})
    );
    return;
  }}

  // 书架与目录列表 API：3 秒网络优先，离线回退缓存
  if (url.pathname === '/api/books' || url.pathname === '/api/book') {{
    event.respondWith(
      fetchWithTimeout(req, 3000).then((resp) => {{
        if (resp && resp.ok) {{
          const copy = resp.clone();
          caches.open(SW_CACHE_DATA).then((c) => c.put(req, copy));
        }}
        return resp;
      }}).catch(() => caches.match(req))
    );
  }}
}});

self.addEventListener('push', (event) => {{
  let payload = {{}};
  try {{
    payload = event.data ? event.data.json() : {{}};
  }} catch (err) {{
    payload = {{ body: event.data ? event.data.text() : '' }};
  }}
  const title = payload.title || '小说净读器';
  const options = {{
    body: payload.body || '收到一条测试推送通知',
    icon: '/icon-192.png?v=2',
    badge: '/icon-192.png?v=2',
    tag: payload.tag || 'ncr-push',
    renotify: true,
    data: {{ url: payload.url || '/' }}
  }};
  event.waitUntil(self.registration.showNotification(title, options));
}});

self.addEventListener('notificationclick', (event) => {{
  event.notification.close();
  const targetPath = (event.notification && event.notification.data && event.notification.data.url) || '/';
  const targetUrl = new URL(targetPath, self.location.origin).href;
  event.waitUntil(
    clients.matchAll({{ type: 'window', includeUncontrolled: true }}).then((winClients) => {{
      for (const client of winClients) {{
        if (client.url && client.url.startsWith(self.location.origin) && 'focus' in client) {{
          if ('navigate' in client) {{
            return client.navigate(targetUrl).then(() => client.focus()).catch(() => client.focus());
          }}
          return client.focus();
        }}
      }}
      if (clients.openWindow) return clients.openWindow(targetUrl);
    }})
  );
}});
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
                f'<a class="btn primary js-read-btn" href="{esc(read_href)}" data-book-key="{esc(b["book_key"])}">继续阅读</a>'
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
            <article class="book-card" data-book-key="{esc(b["book_key"])}">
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
    snap_books = (
        [
            {
                "book_key": b["book_key"],
                "book_title": b["book_title"],
                "chapter_title": b["chapter_title"],
                "chapter_url": b["chapter_url"],
                "updated_at": b["updated_at"],
                "cache_count": int(b.get("cache_count") or 0),
            }
            for b in books
        ]
        if not query
        else None
    )
    snap_json = json.dumps(snap_books, ensure_ascii=False).replace("</", "<\\/")
    reader_markup = render_reader_body_markup()

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
<meta name="theme-color" id="ncr-theme-color" content="#f6f1e7">
{PWA_THEME_COLOR_AUTO}
{READER_THEME_BOOT_SCRIPT}
{PWA_HOME_BOOT_SCRIPT}
<title>我的小说书架 - Novel Clean Reader</title>
<style>
{BASE_THEME_CSS}
  header {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }}
  .header-actions {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
  h1 {{ font-size: 22px; margin: 0; }}
  .push-panel {{
    display: none; background: var(--card); border: 1px solid var(--border);
    border-radius: 14px; padding: 14px 15px; margin-bottom: 14px;
  }}
  .push-panel.show {{ display: block; }}
  .push-panel-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }}
  .push-panel-title {{ font-size: 15px; font-weight: 700; }}
  .push-status {{ font-size: 13px; color: var(--muted); line-height: 1.55; margin-bottom: 10px; }}
  .push-hint {{
    font-size: 12px; color: #b45309; background: rgba(217, 119, 6, 0.12);
    border-radius: 9px; padding: 8px 10px; margin-bottom: 10px; line-height: 1.5; display: none;
  }}
  .push-hint.show {{ display: block; }}
  .push-inputs {{ display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; }}
  .push-btns {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
  .push-log {{
    margin-top: 10px; font-size: 12px; color: var(--muted); line-height: 1.5;
    word-break: break-all; white-space: pre-wrap; display: none;
    background: var(--bg); border-radius: 9px; padding: 8px 10px; border: 1px solid var(--border);
  }}
  .push-log.show {{ display: block; }}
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
  .offline-banner {{
    display: none; align-items: center; justify-content: space-between; gap: 10px;
    background: rgba(154, 91, 19, 0.10); border: 1px solid var(--border);
    border-radius: 11px; padding: 10px 13px; margin-bottom: 12px; font-size: 13px; color: var(--text);
  }}
  .offline-banner.show {{ display: flex; }}
  #ncr-boot-splash {{
    display: none; position: fixed; inset: 0; z-index: 90;
    background: var(--bg); color: var(--text);
    align-items: center; justify-content: center; flex-direction: column; gap: 14px;
    padding: 24px; text-align: center;
  }}
  #ncr-boot-splash.show {{ display: flex; }}
  .ncr-ptr {{
    height: 0; overflow: hidden; display: flex; align-items: center; justify-content: center;
    font-size: 13px; color: var(--muted); font-weight: 600;
    transition: height 0.16s ease, opacity 0.16s ease; opacity: 0;
  }}
  .ncr-ptr.dragging {{ transition: none; }}
  .ncr-ptr.ready {{ color: var(--accent); }}
{READER_STYLES}
</style>
</head>
<body>
  <div id="ncr-boot-splash">
    <div style="font-size:16px;font-weight:600;">正在恢复上次阅读...</div>
    <button type="button" class="btn" id="ncr-boot-cancel">直接查看书架</button>
  </div>
  <div id="bookshelf-root">
    <div class="wrap">
      <div class="ncr-ptr" id="ncr-ptr">↓ 下拉刷新</div>
      <header>
        <h1>小说书架</h1>
        <div class="header-actions">
          <a class="btn" href="/vocab">每日单词</a>
          <button type="button" class="btn" id="ncr-push-toggle">推送测试</button>
          <button type="button" class="btn" id="ncr-refresh-btn" title="刷新书架">↻</button>
          <a class="btn" href="/script" download="novel-clean-reader.user.js" data-pwa-external="1" data-no-pwa-intercept="1">下载/更新脚本</a>
        </div>
      </header>
      <section class="push-panel" id="ncr-push-panel" aria-label="Web Push 推送测试">
        <div class="push-panel-head">
          <div class="push-panel-title">PWA 推送通知验证（最小原型）</div>
          <button type="button" class="icon-btn" id="ncr-push-close">收起</button>
        </div>
        <div class="push-status" id="ncr-push-status">正在检测设备与推送服务状态...</div>
        <div class="push-hint" id="ncr-push-hint"></div>
        <div class="push-inputs">
          <input type="text" id="ncr-push-title" value="小说净读器 · 测试通知" placeholder="通知标题">
          <input type="text" id="ncr-push-body" value="恭喜，你的 iPhone PWA Web Push 弹窗通路已打通！" placeholder="通知正文">
        </div>
        <div class="push-btns">
          <button type="button" class="btn primary" id="ncr-push-sub-btn">开启本机推送</button>
          <button type="button" class="btn" id="ncr-push-test-btn">发送测试通知</button>
          <button type="button" class="btn ghost danger" id="ncr-push-unsub-btn">取消订阅</button>
        </div>
        <div class="push-log" id="ncr-push-log"></div>
      </section>
      <script>
      (function(){{
        var btn = document.getElementById('ncr-push-toggle');
        var panel = document.getElementById('ncr-push-panel');
        var closeBtn = document.getElementById('ncr-push-close');
        if (btn && panel) {{
          btn.addEventListener('click', function(e) {{
            e.preventDefault();
            panel.classList.toggle('show');
            if (panel.classList.contains('show') && typeof window.__NCR_REFRESH_PUSH__ === 'function') {{
              window.__NCR_REFRESH_PUSH__();
            }}
          }});
        }}
        if (closeBtn && panel) {{
          closeBtn.addEventListener('click', function(e) {{
            e.preventDefault();
            panel.classList.remove('show');
          }});
        }}
        var refreshBtn = document.getElementById('ncr-refresh-btn');
        if (refreshBtn) {{
          refreshBtn.addEventListener('click', function(e) {{
            e.preventDefault();
            refreshBtn.disabled = true;
            refreshBtn.textContent = '...';
            if (window.NCR_OFFLINE && window.NCR_OFFLINE.forceRefreshPage) {{
              window.NCR_OFFLINE.forceRefreshPage();
            }} else {{
              window.location.replace('/?home=1&_r=' + Date.now());
            }}
          }});
        }}
        var ptrEl = document.getElementById('ncr-ptr');
        if (ptrEl) {{
          var ptrArmed = false, ptrReady = false, ptrStartY = 0, ptrStartX = 0;
          document.addEventListener('touchstart', function(e) {{
            if (document.body.classList.contains('ncr-reader-active')) return;
            if (!e.touches || e.touches.length !== 1) return;
            if ((window.scrollY || document.documentElement.scrollTop || 0) <= 2) {{
              ptrArmed = true;
              ptrReady = false;
              ptrStartY = e.touches[0].clientY;
              ptrStartX = e.touches[0].clientX;
            }} else {{
              ptrArmed = false;
            }}
          }}, {{ passive: true }});
          document.addEventListener('touchmove', function(e) {{
            if (!ptrArmed || !e.touches || e.touches.length !== 1) return;
            var dy = e.touches[0].clientY - ptrStartY;
            var dx = Math.abs(e.touches[0].clientX - ptrStartX);
            if (dy <= 6 || dx > dy) {{
              if (dy < 0) ptrArmed = false;
              return;
            }}
            var h = Math.min(60, Math.round(dy * 0.45));
            ptrEl.classList.add('dragging');
            ptrEl.style.height = h + 'px';
            ptrEl.style.opacity = String(Math.min(1, h / 36));
            ptrReady = h >= 44;
            ptrEl.classList.toggle('ready', ptrReady);
            ptrEl.textContent = ptrReady ? '↑ 松手刷新书架' : '↓ 下拉刷新';
          }}, {{ passive: true }});
          document.addEventListener('touchend', function() {{
            if (!ptrArmed) return;
            ptrArmed = false;
            ptrEl.classList.remove('dragging');
            if (ptrReady) {{
              ptrReady = false;
              ptrEl.style.height = '44px';
              ptrEl.style.opacity = '1';
              ptrEl.textContent = '正在刷新...';
              if (navigator.onLine === false) {{
                ptrEl.textContent = '当前离线，已显示本地缓存';
                setTimeout(function() {{ ptrEl.style.height = '0'; ptrEl.style.opacity = '0'; }}, 1200);
                return;
              }}
              if (window.NCR_OFFLINE && window.NCR_OFFLINE.forceRefreshPage) {{
                window.NCR_OFFLINE.forceRefreshPage();
              }} else {{
                window.location.replace('/?home=1&_r=' + Date.now());
              }}
            }} else {{
              ptrEl.style.height = '0';
              ptrEl.style.opacity = '0';
            }}
          }}, {{ passive: true }});
        }}
      }})();
      </script>
      <div class="offline-banner" id="ncr-offline-banner">
        <span>当前处于离线/弱网模式，可点击「继续阅读」直接读取本地缓存章节。</span>
      </div>
      {notice_html}
      <form class="search-bar" method="GET" action="/">
        <input type="search" name="q" value="{esc(query)}" placeholder="搜索书名、章节或站点...">
        <button type="submit" class="btn">搜索</button>
      </form>
      <div id="bookshelf-list">{empty_html}</div>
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
  </div>
{reader_markup}
<script>
window.__NCR_EMBEDDED_READER__ = true;
window.__NCR_INITIAL_CHAPTER__ = {{ is_shell: true }};
window.__NCR_INITIAL_BOOKS__ = {snap_json};
</script>
{OFFLINE_IDB_SCRIPT}
{READER_CORE_SCRIPT}
<script>
(function(){{
  var store = window.NCR_OFFLINE;
  var splash = document.getElementById('ncr-boot-splash');
  var cancelBtn = document.getElementById('ncr-boot-cancel');
  var offlineBanner = document.getElementById('ncr-offline-banner');
  var bootCancelled = false;

  if (store && Array.isArray(window.__NCR_INITIAL_BOOKS__)) {{
    store.saveBooksSnapshot(window.__NCR_INITIAL_BOOKS__);
  }}

  function hideSplash() {{
    if (splash) splash.classList.remove('show');
  }}

  if (cancelBtn) {{
    cancelBtn.addEventListener('click', function() {{
      bootCancelled = true;
      hideSplash();
      try {{ localStorage.setItem('ncr_pwa_last_view_v1', JSON.stringify({{ type: 'home', ts: Date.now() }})); }} catch (e) {{}}
    }});
  }}

  function applyLocalProgressToCards(remoteBooks) {{
    var pending = store ? store.loadPendingMap() : {{}};
    var byKey = {{}};
    if (Array.isArray(remoteBooks)) {{
      remoteBooks.forEach(function(b) {{ if (b && b.book_key) byKey[b.book_key] = b; }});
    }}
    document.querySelectorAll('.book-card[data-book-key]').forEach(function(card) {{
      var bk = card.getAttribute('data-book-key');
      var pEl = card.querySelector('.chapter-name');
      if (!pEl) return;
      var pend = pending[bk];
      var rem = byKey[bk];
      if (pend && pend.chapter_title) {{
        pEl.textContent = '读至：' + pend.chapter_title;
      }} else if (rem && rem.chapter_title) {{
        pEl.textContent = '读至：' + rem.chapter_title;
      }}
    }});
  }}

  function refreshBookshelf() {{
    if (!store) return;
    applyLocalProgressToCards(null);
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {{
      if (offlineBanner) offlineBanner.classList.add('show');
      return;
    }}
    store.flushProgressQueue().then(function() {{
      return store.fetchWithTimeout('/api/books', {{}}, 3500);
    }}).then(function(r) {{
      return (r && r.ok) ? r.json() : null;
    }}).then(function(res) {{
      if (res && res.ok && Array.isArray(res.books)) {{
        if (offlineBanner) offlineBanner.classList.remove('show');
        store.saveBooksSnapshot(res.books);
        applyLocalProgressToCards(res.books);
      }}
    }}).catch(function() {{
      if (offlineBanner) offlineBanner.classList.add('show');
    }});
  }}

  window.__NCR_REFRESH_BOOKSHELF__ = refreshBookshelf;

  function openBookWithFallback(bookKey, fallbackUrl) {{
    if (!store) {{
      window.location.href = '/read?key=' + encodeURIComponent(bookKey);
      return;
    }}
    var hasSW = !!(navigator.serviceWorker && navigator.serviceWorker.controller);
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {{
      if (hasSW) {{
        window.location.href = '/cache-shell?key=' + encodeURIComponent(bookKey) + (fallbackUrl ? '&url=' + encodeURIComponent(fallbackUrl) : '');
      }} else if (window.NCR_READER) {{
        window.NCR_READER.openOfflineTarget(bookKey, fallbackUrl);
      }}
      return;
    }}
    store.fetchWithTimeout('/api/read-target?key=' + encodeURIComponent(bookKey), {{}}, 2200)
      .then(function(r) {{ return (r && r.ok) ? r.json() : null; }})
      .then(function(res) {{
        if (bootCancelled) return;
        if (res && res.ok && res.url) {{
          if (res.mode === 'cache') {{
            window.location.href = '/cache?url=' + encodeURIComponent(res.url);
          }} else {{
            window.location.href = res.url;
          }}
        }} else {{
          hideSplash();
          if (window.NCR_READER) window.NCR_READER.openOfflineTarget(bookKey, fallbackUrl);
        }}
      }})
      .catch(function() {{
        if (bootCancelled) return;
        hideSplash();
        if (window.NCR_READER) window.NCR_READER.openOfflineTarget(bookKey, fallbackUrl);
      }});
  }}

  document.addEventListener('click', function(e) {{
    var readBtn = e.target && e.target.closest ? e.target.closest('.js-read-btn') : null;
    if (!readBtn) return;
    var bk = readBtn.getAttribute('data-book-key');
    if (!bk) return;
    e.preventDefault();
    openBookWithFallback(bk, '');
  }});

  // 冷启动恢复处理：优先 0ms 打开本地 IndexedDB 已缓存章节，后台校对服务端是否有更新进度
  var bootTarget = window.__NCR_BOOT_TARGET__;
  if (bootTarget) {{
    if (bootTarget.type === 'cache') {{
      var bk = bootTarget.bookKey || '';
      var lastUrl = '';
      if (bootTarget.url && bootTarget.url.indexOf('url=') >= 0) {{
        lastUrl = new URLSearchParams(bootTarget.url.split('?')[1] || '').get('url') || '';
      }}
      var openedLocally = false;
      var localCheck = (store && lastUrl) ? store.getChapter(lastUrl) : Promise.resolve(null);
      localCheck.then(function(localCh) {{
        if (bootCancelled) return;
        if (localCh && localCh.chapter_url && window.NCR_READER) {{
          openedLocally = true;
          window.NCR_READER.openOfflineTarget(bk, lastUrl);
        }} else if (splash && navigator.onLine !== false) {{
          splash.classList.add('show');
        }}
        if (typeof navigator !== 'undefined' && navigator.onLine === false) {{
          if (!openedLocally && window.NCR_READER) {{
            window.NCR_READER.openOfflineTarget(bk, lastUrl);
          }}
          return;
        }}
        store.fetchWithTimeout('/api/read-target?key=' + encodeURIComponent(bk), {{}}, 2000)
          .then(function(r) {{ return (r && r.ok) ? r.json() : null; }})
          .then(function(res) {{
            if (bootCancelled) return;
            if (res && res.ok && res.mode === 'cache' && res.url) {{
              if (!openedLocally) {{
                window.location.replace('/cache?url=' + encodeURIComponent(res.url));
              }} else if (res.url !== lastUrl && document.body.classList.contains('ncr-reader-active')) {{
                window.location.replace('/cache?url=' + encodeURIComponent(res.url));
              }}
            }} else if (!openedLocally) {{
              hideSplash();
              if (window.NCR_READER) window.NCR_READER.openOfflineTarget(bk, lastUrl);
            }}
          }})
          .catch(function() {{
            if (bootCancelled || openedLocally) return;
            hideSplash();
            if (window.NCR_READER) window.NCR_READER.openOfflineTarget(bk, lastUrl);
          }});
      }});
    }} else if (bootTarget.type === 'book' && bootTarget.url) {{
      if (typeof navigator !== 'undefined' && navigator.onLine !== false) {{
        if (splash) splash.classList.add('show');
        store.fetchWithTimeout('/api/book?key=' + encodeURIComponent(bootTarget.bookKey || '') + '&lite=1', {{}}, 2000)
          .then(function(r) {{
            if (bootCancelled) return;
            if (r && r.ok) {{
              window.location.replace(bootTarget.url);
            }} else {{
              hideSplash();
              if (offlineBanner) offlineBanner.classList.add('show');
            }}
          }})
          .catch(function() {{
            hideSplash();
            if (offlineBanner) offlineBanner.classList.add('show');
          }});
      }} else if (offlineBanner) {{
        offlineBanner.classList.add('show');
      }}
    }}
  }}

  refreshBookshelf();
  window.addEventListener('pageshow', function(e) {{
    if (e.persisted) refreshBookshelf();
  }});
  window.addEventListener('online', function() {{ refreshBookshelf(); }});

  // Web Push 最小原型控制器（独立绑定，避免前置逻辑异常影响；SW 获取带超时防卡死）
  (function initPushTester() {{
    var toggleBtn = document.getElementById('ncr-push-toggle');
    var panel = document.getElementById('ncr-push-panel');
    var statusEl = document.getElementById('ncr-push-status');
    var hintEl = document.getElementById('ncr-push-hint');
    var subBtn = document.getElementById('ncr-push-sub-btn');
    var testBtn = document.getElementById('ncr-push-test-btn');
    var unsubBtn = document.getElementById('ncr-push-unsub-btn');
    var titleInput = document.getElementById('ncr-push-title');
    var bodyInput = document.getElementById('ncr-push-body');
    var logEl = document.getElementById('ncr-push-log');
    if (!toggleBtn || !panel) return;

    var pushState = {{ supported: false, publicKey: '', subCount: 0, currentEndpoint: '' }};

    function showLog(msg) {{
      if (!logEl) return;
      if (!msg) {{
        logEl.classList.remove('show');
        logEl.textContent = '';
        return;
      }}
      logEl.textContent = msg;
      logEl.classList.add('show');
    }}

    function urlBase64ToUint8Array(base64String) {{
      var padding = '='.repeat((4 - (base64String.length % 4)) % 4);
      var base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
      var rawData = window.atob(base64);
      var outputArray = new Uint8Array(rawData.length);
      for (var i = 0; i < rawData.length; ++i) {{
        outputArray[i] = rawData.charCodeAt(i);
      }}
      return outputArray;
    }}

    function isStandaloneMode() {{
      return window.navigator.standalone === true ||
        (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);
    }}

    function getSwRegWithTimeout(ms) {{
      if (!('serviceWorker' in navigator) || !window.isSecureContext) {{
        return Promise.resolve(null);
      }}
      return navigator.serviceWorker.getRegistration('/').then(function(reg) {{
        if (!reg) {{
          return navigator.serviceWorker.register('/sw.js', {{ scope: '/' }});
        }}
        return reg;
      }}).then(function(reg) {{
        if (!reg) return null;
        if (reg.active) return reg;
        return Promise.race([
          navigator.serviceWorker.ready,
          new Promise(function(resolve) {{ setTimeout(function() {{ resolve(reg); }}, ms || 3000); }})
        ]);
      }}).catch(function() {{ return null; }});
    }}

    async function refreshPushStatus() {{
      try {{
        var r = await fetch('/api/push/status', {{ cache: 'no-store' }});
        var data = await r.json();
        if (data && data.ok) {{
          pushState.supported = !!data.supported;
          pushState.publicKey = data.public_key || '';
          pushState.subCount = Number(data.subscription_count || 0);
        }}
      }} catch (e) {{}}

      var hasPush = 'PushManager' in window && 'Notification' in window;
      var perm = ('Notification' in window) ? Notification.permission : 'unsupported';
      var standalone = isStandaloneMode();
      var localSub = null;
      if (hasPush && window.isSecureContext) {{
        try {{
          var reg = await getSwRegWithTimeout(2500);
          if (reg && reg.pushManager) {{
            localSub = await reg.pushManager.getSubscription();
            pushState.currentEndpoint = localSub ? localSub.endpoint : '';
          }}
        }} catch (e) {{}}
      }}

      if (hintEl) {{
        if (!window.isSecureContext) {{
          hintEl.textContent = '当前不是 HTTPS 安全上下文，无法启用 Service Worker 与推送，请通过 tailscale serve HTTPS 域名访问。';
          hintEl.classList.add('show');
        }} else if (!hasPush && /iPhone|iPad|iPod/i.test(navigator.userAgent || '') && !standalone) {{
          hintEl.textContent = '检测到 iOS 浏览器标签页模式：请先点 Safari 底部「分享 → 添加到主屏幕」，再从桌面图标打开即可开启 Web Push。';
          hintEl.classList.add('show');
        }} else if (perm === 'denied') {{
          hintEl.textContent = '通知权限已被系统拒绝，请前往 iPhone「设置 → 通知」中重新允许本应用发送通知。';
          hintEl.classList.add('show');
        }} else {{
          hintEl.classList.remove('show');
        }}
      }}

      if (statusEl) {{
        var lines = [
          '服务端 Web Push：' + (pushState.supported ? '已就绪' : '未安装 pywebpush') + ' · 已订阅设备：' + pushState.subCount,
          '本机状态：' + (localSub ? '已订阅' : '未订阅') + ' · 权限：' + perm + (standalone ? ' · PWA 独立模式' : '')
        ];
        statusEl.textContent = lines.join(' ｜ ');
      }}
      toggleBtn.textContent = localSub ? '推送测试 ✓' : '推送测试';
    }}

    window.__NCR_REFRESH_PUSH__ = refreshPushStatus;

    if (subBtn) {{
      subBtn.addEventListener('click', async function() {{
        showLog('正在请求通知权限并注册推送...');
        if (!('Notification' in window) || !('PushManager' in window) || !('serviceWorker' in navigator)) {{
          showLog('当前环境不支持 Web Push（iPhone 需 iOS 16.4+ 且从主屏幕 PWA 图标打开）。');
          return;
        }}
        if (!pushState.publicKey) {{
          try {{
            var sr = await fetch('/api/push/status', {{ cache: 'no-store' }});
            var sd = await sr.json();
            if (sd && sd.public_key) pushState.publicKey = sd.public_key;
          }} catch (e) {{}}
          if (!pushState.publicKey) {{
            showLog('未获取到服务端 VAPID 公钥，请检查网络与服务端状态。');
            refreshPushStatus();
            return;
          }}
        }}
        try {{
          var perm = Notification.permission;
          if (perm === 'default') {{
            perm = await Notification.requestPermission();
          }}
          if (perm !== 'granted') {{
            showLog('未获得通知权限：' + perm);
            refreshPushStatus();
            return;
          }}
          var reg = await getSwRegWithTimeout(4000);
          if (!reg || !reg.pushManager) {{
            showLog('Service Worker 尚未就绪，请下拉刷新页面后再试。');
            return;
          }}
          if (reg.update) {{
            try {{ await reg.update(); }} catch (e) {{}}
          }}
          var sub = await reg.pushManager.getSubscription();
          if (!sub) {{
            sub = await reg.pushManager.subscribe({{
              userVisibleOnly: true,
              applicationServerKey: urlBase64ToUint8Array(pushState.publicKey)
            }});
          }}
          var subJson = sub.toJSON ? sub.toJSON() : JSON.parse(JSON.stringify(sub));
          var resp = await fetch('/api/push/subscribe', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ subscription: subJson }})
          }});
          var res = await resp.json();
          if (res && res.ok) {{
            showLog('订阅成功！当前服务端共有 ' + res.subscription_count + ' 个已订阅设备。现在可以点「发送测试通知」或锁屏后测试。');
          }} else {{
            showLog('保存订阅失败：' + JSON.stringify(res));
          }}
        }} catch (err) {{
          showLog('订阅异常：' + (err && err.message ? err.message : String(err)));
        }}
        refreshPushStatus();
      }});
    }}

    if (testBtn) {{
      testBtn.addEventListener('click', async function() {{
        showLog('正在通过 APNs / Push 网关发送测试通知...');
        try {{
          var resp = await fetch('/api/push/test', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{
              title: (titleInput && titleInput.value) ? titleInput.value : '小说净读器测试通知',
              body: (bodyInput && bodyInput.value) ? bodyInput.value : 'Web Push 通道正常！',
              url: '/'
            }})
          }});
          var res = await resp.json();
          if (res && res.ok) {{
            showLog('发送成功：送达 ' + res.sent + ' / ' + res.total + ' 台设备。详情：' + JSON.stringify(res.details || []));
          }} else {{
            showLog('发送未成功：' + JSON.stringify(res));
          }}
        }} catch (err) {{
          showLog('请求失败：' + (err && err.message ? err.message : String(err)));
        }}
        refreshPushStatus();
      }});
    }}

    if (unsubBtn) {{
      unsubBtn.addEventListener('click', async function() {{
        showLog('正在取消订阅...');
        try {{
          var ep = pushState.currentEndpoint;
          var reg = await getSwRegWithTimeout(2500);
          var sub = reg && reg.pushManager ? await reg.pushManager.getSubscription() : null;
          if (sub) {{
            ep = sub.endpoint || ep;
            await sub.unsubscribe();
          }}
          if (ep) {{
            await fetch('/api/push/unsubscribe', {{
              method: 'POST',
              headers: {{ 'Content-Type': 'application/json' }},
              body: JSON.stringify({{ endpoint: ep }})
            }});
          }}
          showLog('已取消本机订阅。');
        }} catch (err) {{
          showLog('取消订阅失败：' + (err && err.message ? err.message : String(err)));
        }}
        refreshPushStatus();
      }});
    }}

    refreshPushStatus();
  }})();
}})();
</script>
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
{OFFLINE_IDB_SCRIPT}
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


def render_cached_chapter_html(
    row: dict, prev_cached_url: str = "", next_cached_url: str = "", is_shell: bool = False
) -> str:
    esc = html.escape
    if is_shell:
        payload = {"is_shell": True, "ok": True}
        paragraphs_html = ""
        toc_href = "/?home=1"
        prev_href = ""
        next_href = ""
        title_txt = "离线阅读 - 小说书架"
    else:
        payload = build_cache_payload(row, prev_cached_url, next_cached_url)
        paragraphs_html = "".join(f"<p>{esc(p)}</p>" for p in payload["paragraphs"])
        toc_href = payload["toc_href"]
        prev_href = "/cache?" + urllib.parse.urlencode({"url": prev_cached_url}) if prev_cached_url else ""
        next_href = "/cache?" + urllib.parse.urlencode({"url": next_cached_url}) if next_cached_url else ""
        title_txt = f"{row['chapter_title']} - 离线阅读"

    initial_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    reader_markup = render_reader_body_markup(
        book_title=row.get("book_title", "") if not is_shell else "离线阅读",
        chapter_title=row.get("chapter_title", "") if not is_shell else "正在载入本地缓存...",
        chapter_url=row.get("chapter_url", "") if not is_shell else "",
        paragraphs_html=paragraphs_html,
        prev_href=prev_href,
        next_href=next_href,
        toc_href=toc_href,
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
{PWA_META_COMMON}
<meta name="theme-color" id="ncr-theme-color" content="#f6f1e7">
{READER_THEME_BOOT_SCRIPT}
<title>{esc(title_txt)}</title>
<style>
{BASE_THEME_CSS}
{READER_STYLES}
</style>
</head>
<body class="ncr-reader-active">
{reader_markup}
<script>
window.__NCR_EMBEDDED_READER__ = false;
window.__NCR_INITIAL_CHAPTER__ = {initial_json};
</script>
{OFFLINE_IDB_SCRIPT}
{READER_CORE_SCRIPT}
{PWA_STANDALONE_NAV_SCRIPT}
</body>
</html>"""


def make_handler(
    store: BookshelfStore,
    script_path: str,
    push_manager: WebPushManager | None = None,
    vocab_store: vocab_module.VocabStore | None = None,
    bark_notifier: bark_module.BarkNotifier | None = None,
    enable_pwa_push: bool = False,
):
    if push_manager is None:
        default_vapid = DEFAULT_VAPID_PATH
        if not default_vapid and getattr(store, "db_path", "") not in ("", ":memory:"):
            default_vapid = os.path.join(
                os.path.dirname(os.path.abspath(store.db_path)), "vapid.json"
            )
        push_manager = WebPushManager(default_vapid)
    if vocab_store is None:
        if getattr(store, "db_path", "") not in ("", ":memory:"):
            vdb = os.path.join(
                os.path.dirname(os.path.abspath(store.db_path)), "vocab.db"
            )
        else:
            vdb = ":memory:"
        vocab_store = vocab_module.VocabStore(vdb)
    if bark_notifier is None:
        bark_notifier = bark_module.BarkNotifier(store=store)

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
            self._send_bytes(
                status,
                body.encode("utf-8"),
                "text/html; charset=utf-8",
                extra_headers={"Cache-Control": "no-cache"},
                head_only=head_only,
            )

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

            if parsed.path == "/sw.js":
                self._send_bytes(
                    200,
                    SERVICE_WORKER_JS.encode("utf-8"),
                    "application/javascript; charset=utf-8",
                    extra_headers={
                        "Cache-Control": "no-cache",
                        "Service-Worker-Allowed": "/",
                    },
                    head_only=head_only,
                )
                return

            if parsed.path == "/cache-shell":
                self._send_html(
                    200,
                    render_cached_chapter_html({}, is_shell=True),
                    head_only=head_only,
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

            if parsed.path == "/api/read-target":
                book_key = qs.get("key", [""])[0]
                target = store.resolve_read_target(book_key)
                if not target:
                    self._send_json(404, {"ok": False, "error": "not found"}, head_only=head_only)
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "mode": target["mode"],
                        "url": target.get("url") or "",
                        "book_key": book_key,
                    },
                    head_only=head_only,
                )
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

            if parsed.path == "/api/push/status":
                pub_key = ""
                if push_manager.is_supported:
                    try:
                        pub_key = push_manager.get_public_key()
                    except Exception:
                        pub_key = ""
                bark_cfg = bark_notifier.get_public_config()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "supported": push_manager.is_supported,
                        "public_key": pub_key,
                        "subscription_count": store.count_push_subscriptions(),
                        "pwa_push_disabled": not enable_pwa_push,
                        "bark_configured": bark_cfg["configured"],
                        "bark_enabled": bark_cfg["enabled"],
                        "bark_active": bark_cfg["active"],
                        "bark_server": bark_cfg["bark_server"],
                        "bark_key_masked": bark_cfg["bark_key_masked"],
                    },
                    head_only=head_only,
                )
                return

            if parsed.path == "/api/bark/config":
                self._send_json(
                    200,
                    {"ok": True, **bark_notifier.get_public_config()},
                    head_only=head_only,
                )
                return

            if parsed.path == "/vocab":
                seq_raw = qs.get("seq", [""])[0]
                mode_raw = qs.get("mode", [""])[0]
                try:
                    seq_val = int(seq_raw) if seq_raw else None
                except ValueError:
                    seq_val = None
                html_body = vocab_module.render_vocab_html(
                    vocab_store=vocab_store,
                    base_theme_css=BASE_THEME_CSS,
                    pwa_meta_common=PWA_META_COMMON,
                    pwa_theme_color_auto=PWA_THEME_COLOR_AUTO,
                    offline_idb_script=OFFLINE_IDB_SCRIPT,
                    pwa_standalone_nav_script=PWA_STANDALONE_NAV_SCRIPT,
                    initial_seq=seq_val,
                    initial_mode=mode_raw,
                )
                self._send_html(200, html_body, head_only=head_only)
                return

            if parsed.path == "/api/vocab/list":
                try:
                    page = int(qs.get("page", ["1"])[0])
                except ValueError:
                    page = 1
                try:
                    size = int(qs.get("size", ["10"])[0])
                except ValueError:
                    size = 10
                desc = qs.get("desc", ["0"])[0] == "1"
                q = qs.get("q", [""])[0]
                mf = qs.get("filter", ["all"])[0]
                list_data = vocab_store.list_learned_words(
                    page=page, page_size=size, desc=desc, query=q, mastered_filter=mf
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "list_data": list_data,
                        "stats": vocab_store.get_stats(),
                        "latest_word": vocab_store.get_word(),
                    },
                    head_only=head_only,
                )
                return

            if parsed.path == "/api/vocab/word":
                seq_raw = qs.get("seq", [""])[0]
                id_raw = qs.get("id", [""])[0]
                w_raw = qs.get("word", [""])[0]
                try:
                    seq_val = int(seq_raw) if seq_raw else None
                except ValueError:
                    seq_val = None
                try:
                    id_val = int(id_raw) if id_raw else None
                except ValueError:
                    id_val = None
                word_obj = vocab_store.get_word(seq=seq_val, word_id=id_val, word=w_raw)
                if not word_obj:
                    self._send_json(404, {"ok": False, "error": "word not found"}, head_only=head_only)
                    return
                self._send_json(200, {"ok": True, "word": word_obj}, head_only=head_only)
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

            if parsed.path == "/api/cache/batch":
                ch_url = qs.get("url", [""])[0]
                include_start = qs.get("include_start", ["1"])[0].lower() not in ("0", "false", "no")
                should_sync = qs.get("sync", ["0"])[0].lower() in ("1", "true", "yes")
                try:
                    count = int(qs.get("count", ["10"])[0])
                except ValueError:
                    count = 10
                items = store.get_cached_chapters_batch(
                    ch_url, count=count, include_start=include_start
                )
                if not items:
                    self._send_json(404, {"ok": False, "error": "not found"}, head_only=head_only)
                    return
                if not head_only and should_sync:
                    first = items[0]
                    store.update_reading_progress(
                        first["book_key"], first["chapter_title"], first["chapter_url"]
                    )
                self._send_json(
                    200,
                    {"ok": True, "count": len(items), "chapters": items},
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

            if parsed.path == "/api/push/subscribe":
                sub = params.get("subscription")
                if not isinstance(sub, dict):
                    sub = params
                keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
                endpoint = str(sub.get("endpoint") or "")
                p256dh = str(keys.get("p256dh") or sub.get("p256dh") or "")
                auth = str(keys.get("auth") or sub.get("auth") or "")
                ua = str(self.headers.get("User-Agent") or "")
                try:
                    store.upsert_push_subscription(endpoint, p256dh, auth, user_agent=ua)
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid push subscription"})
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "subscription_count": store.count_push_subscriptions(),
                    },
                )
                return

            if parsed.path == "/api/push/unsubscribe":
                endpoint = str(params.get("endpoint") or "")
                if not endpoint:
                    self._send_json(400, {"ok": False, "error": "missing endpoint"})
                    return
                removed = store.delete_push_subscription(endpoint)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "removed": removed,
                        "subscription_count": store.count_push_subscriptions(),
                    },
                )
                return

            if parsed.path == "/api/bark/config":
                bark_server = params.get("bark_server")
                bark_key = params.get("bark_key")
                default_group = params.get("default_group") or params.get("group")
                clear_key = params.get("clear_key") in (True, 1, "1", "true", "True")
                if clear_key:
                    bark_key = ""
                elif bark_key is not None and str(bark_key).strip() == "":
                    bark_key = None
                enabled_raw = params.get("enabled")
                enabled_val = None
                if enabled_raw is not None:
                    enabled_val = enabled_raw in (True, 1, "1", "true", "True")
                cfg = bark_notifier.save_config(
                    bark_server=str(bark_server) if bark_server is not None else None,
                    bark_key=str(bark_key) if bark_key is not None else None,
                    enabled=enabled_val,
                    default_group=str(default_group) if default_group is not None else None,
                )
                self._send_json(200, {"ok": True, **cfg})
                return

            if parsed.path in ("/api/bark/test", "/api/notify/bark"):
                is_test = parsed.path == "/api/bark/test"
                title = str(params.get("title") or ("小说净读 · Bark 推送已打通" if is_test else ""))
                body = str(
                    params.get("body")
                    or ("点击此通知可直接跳回「小说净读」App" if is_test else "")
                )
                target_url = str(params.get("url") or ("novelreader://bookshelf" if is_test else ""))
                group = str(params.get("group") or "")
                icon = str(params.get("icon") or "")
                sound = str(params.get("sound") or "")
                level = str(params.get("level") or "")
                ttl_raw = params.get("ttl")
                try:
                    ttl_val = int(ttl_raw) if ttl_raw not in (None, "") else None
                except (TypeError, ValueError):
                    ttl_val = None
                res = bark_notifier.send(
                    title=title,
                    body=body,
                    url=target_url,
                    group=group,
                    icon=icon,
                    sound=sound,
                    level=level,
                    ttl=ttl_val,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/push/test":
                web_ok = bool(enable_pwa_push and push_manager.is_supported)
                bark_ok = bark_notifier.is_active
                if not web_ok and not bark_ok:
                    self._send_json(
                        400 if bark_notifier.is_configured else 503,
                        {"ok": False, "error": "已停止向 PWA 推送，且 Bark 未配置或未启用"},
                    )
                    return
                title = str(params.get("title") or "小说净读器 · 测试通知")
                body = str(params.get("body") or "通知通道已打通，点击可直达小说净读！")
                target_url = str(params.get("url") or "/")
                endpoint = str(params.get("endpoint") or "")
                res = (
                    push_manager.send_to_subscriptions(
                        store,
                        title=title,
                        body=body,
                        url=target_url,
                        tag="ncr-test",
                        endpoint=endpoint,
                    )
                    if web_ok
                    else {"ok": False, "total": 0, "sent": 0, "failed": 0, "removed": 0}
                )
                if bark_ok:
                    bark_url = str(params.get("bark_url") or "")
                    if not bark_url:
                        bark_url = target_url if target_url.startswith("novelreader://") else "novelreader://bookshelf"
                    bark_res = bark_notifier.send(title=title, body=body, url=bark_url)
                    res["bark"] = bark_res
                    if bark_res.get("ok"):
                        res["ok"] = True
                status = 200 if (res.get("total", 0) > 0 or res.get("ok")) else 400
                self._send_json(status, res)
                return

            if parsed.path == "/api/vocab/draw":
                word_obj = vocab_store.draw_new_word_only()
                if not word_obj:
                    self._send_json(404, {"ok": False, "error": "no unlearned words left"})
                    return
                self._send_json(
                    200,
                    {"ok": True, "word": word_obj, "stats": vocab_store.get_stats()},
                )
                return

            if parsed.path == "/api/vocab/master":
                try:
                    word_id = int(params.get("id") or 0)
                except (TypeError, ValueError):
                    word_id = 0
                mastered = params.get("mastered") in (True, 1, "1", "true", "True")
                if word_id <= 0:
                    self._send_json(400, {"ok": False, "error": "invalid word id"})
                    return
                word_obj = vocab_store.set_mastered(word_id, mastered)
                if not word_obj:
                    self._send_json(404, {"ok": False, "error": "word not found"})
                    return
                self._send_json(
                    200,
                    {"ok": True, "word": word_obj, "stats": vocab_store.get_stats()},
                )
                return

            if parsed.path == "/api/vocab/schedule":
                enabled = params.get("enabled") in (True, 1, "1", "true", "True")
                vocab_store.set_schedule_enabled(enabled)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "schedule_enabled": vocab_store.is_schedule_enabled(),
                    },
                )
                return

            if parsed.path == "/api/vocab/push-now":
                has_web_push = bool(enable_pwa_push and push_manager.is_supported and store.count_push_subscriptions() > 0)
                has_bark = bool(bark_notifier.is_active)
                if not has_web_push and not has_bark:
                    if not bark_notifier.is_configured:
                        self._send_json(503, {"ok": False, "error": "已停用 PWA 推送，请先配置 Bark"})
                    else:
                        self._send_json(400, {"ok": False, "error": "Bark 推送未开启"})
                    return
                pair = vocab_store.draw_daily_pair(force=True)
                res = vocab_module.dispatch_vocab_pair_push(
                    vocab_store,
                    store,
                    push_manager,
                    pair,
                    bark_notifier=bark_notifier,
                    enable_web_push=enable_pwa_push,
                )
                res["stats"] = vocab_store.get_stats()
                self._send_json(200 if res.get("ok") else 400, res)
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


def create_server(
    host: str,
    port: int,
    db_path: str,
    script_path: str,
    push_manager: WebPushManager | None = None,
    vocab_db_path: str = "",
    vocab_seed_path: str = vocab_module.DEFAULT_VOCAB_SEED_PATH,
    start_scheduler: bool = False,
    bark: bark_module.BarkNotifier | None = None,
    enable_pwa_push: bool = False,
):
    store = BookshelfStore(db_path)
    if push_manager is None:
        default_vapid = DEFAULT_VAPID_PATH
        if not default_vapid and db_path not in ("", ":memory:"):
            default_vapid = os.path.join(
                os.path.dirname(os.path.abspath(db_path)), "vapid.json"
            )
        push_manager = WebPushManager(default_vapid)
    if bark is None:
        bark = bark_module.BarkNotifier(store=store)

    vdb = (vocab_db_path or "").strip()
    if not vdb:
        if db_path not in ("", ":memory:"):
            vdb = os.path.join(os.path.dirname(os.path.abspath(db_path)), "vocab.db")
        else:
            vdb = ":memory:"
    vocab_store = vocab_module.VocabStore(vdb, seed_path=vocab_seed_path)

    handler_cls = make_handler(
        store,
        script_path,
        push_manager=push_manager,
        vocab_store=vocab_store,
        bark_notifier=bark,
        enable_pwa_push=enable_pwa_push,
    )
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    server.vocab_store = vocab_store
    server.push_manager = push_manager
    server.bark_notifier = bark
    scheduler = vocab_module.VocabScheduler(
        vocab_store,
        store,
        push_manager,
        bark_notifier=bark,
        enable_web_push=enable_pwa_push,
    )
    server.vocab_scheduler = scheduler
    if start_scheduler:
        scheduler.start()
    return server, store


def main():
    parser = argparse.ArgumentParser(description="Novel Clean Reader VPS Bookshelf Server")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--script", default=DEFAULT_SCRIPT_PATH)
    parser.add_argument("--vocab-db", default=os.environ.get("NCR_VOCAB_DB", ""))
    args = parser.parse_args()

    server, store = create_server(
        args.host,
        args.port,
        args.db,
        args.script,
        vocab_db_path=args.vocab_db,
        start_scheduler=True,
    )
    print(f"Novel Bookshelf listening on http://{args.host}:{args.port} (db={args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if getattr(server, "vocab_scheduler", None):
            server.vocab_scheduler.stop()
        server.server_close()
        if getattr(server, "vocab_store", None):
            server.vocab_store.close()
        store.close()


if __name__ == "__main__":
    main()
