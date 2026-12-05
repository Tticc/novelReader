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
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_HOST = os.environ.get("NCR_HOST", "100.73.31.5")
DEFAULT_PORT = int(os.environ.get("NCR_PORT", "8090"))
DEFAULT_DB = os.environ.get("NCR_DB", "/opt/novel-reader/bookshelf.db")
DEFAULT_SCRIPT_PATH = os.environ.get(
    "NCR_SCRIPT_PATH", "/opt/novel-reader/novel-clean-reader.user.js"
)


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
        safe_url = chapter_url.strip()
        safe_catalog = catalog_url.strip() if is_safe_http_url(catalog_url) else ""
        safe_prev = prev_url.strip() if is_safe_http_url(prev_url) else ""
        safe_next = next_url.strip() if is_safe_http_url(next_url) else ""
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
        return {"ok": True, "book_key": key, "updated_at": now}

    def list_books(self, query: str = "") -> list[dict]:
        q = (query or "").strip()
        with self._lock:
            base_sql = """
                SELECT b.*,
                    (SELECT COUNT(*) FROM cached_chapters c WHERE c.book_key = b.book_key) AS cache_count,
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
        return [dict(r) for r in rows]

    def get_book(self, book_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM books WHERE book_key = ?", (book_key,)
            ).fetchone()
        return dict(row) if row else None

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

            if not prev_cached or not next_cached:
                ordered = self._conn.execute(
                    """
                    SELECT chapter_url FROM cached_chapters
                    WHERE book_key = ?
                    ORDER BY seq ASC, cached_at ASC
                    """,
                    (book_key,),
                ).fetchall()
                urls = [r["chapter_url"] for r in ordered]
                if chapter_url in urls:
                    idx = urls.index(chapter_url)
                    if not prev_cached and idx > 0:
                        prev_cached = urls[idx - 1]
                    if not next_cached and idx + 1 < len(urls):
                        next_cached = urls[idx + 1]
                    item["_toc_page"] = (idx // 50) + 1
            else:
                pos_row = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM cached_chapters
                    WHERE book_key = ? AND (seq < ? OR (seq = ? AND cached_at < ?))
                    """,
                    (book_key, item["seq"], item["seq"], item["cached_at"]),
                ).fetchone()
                item["_toc_page"] = (int(pos_row[0]) // 50) + 1

            return item, prev_cached, next_cached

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
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
    padding: calc(env(safe-area-inset-top, 12px) + 12px) 14px calc(env(safe-area-inset-bottom, 16px) + 28px);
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


def render_bookshelf_html(books: list[dict], query: str = "", notice: str = "") -> str:
    esc = html.escape
    cards_html = []
    for b in books:
        pin_badge = '<span class="badge pin">置顶</span>' if b.get("pinned") else ""
        site_badge = f'<span class="badge">{esc(b.get("site_name") or "网页")}</span>'
        cache_count = int(b.get("cache_count") or 0)
        cache_badge = (
            f'<span class="badge cache">已离线 {cache_count} 章</span>'
            if cache_count > 0
            else ""
        )

        offline_btns = ""
        if cache_count > 0:
            toc_href = "/book?" + urllib.parse.urlencode({"key": b["book_key"]})
            read_target = b["chapter_url"] if b.get("has_cache") else (b.get("latest_cached_url") or "")
            if read_target:
                cache_href = "/cache?" + urllib.parse.urlencode({"url": read_target})
                offline_btns += f'<a class="btn ghost" href="{esc(cache_href)}">离线续读</a>'
            offline_btns += f'<a class="btn ghost" href="{esc(toc_href)}">离线目录 ({cache_count})</a>'

        cat_btn = ""
        if b.get("catalog_url"):
            cat_btn = f'<a class="btn ghost" href="{esc(b["catalog_url"])}">原站目录</a>'

        cards_html.append(
            f"""
            <article class="book-card">
              <div class="card-top">
                <div class="title-wrap">
                  <h2>{esc(b["book_title"])}</h2>
                  <div class="badges">{pin_badge}{site_badge}{cache_badge}<span class="time">{esc(format_relative_time(b["updated_at"]))}</span></div>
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
                <a class="btn primary" href="{esc(b["chapter_url"])}">继续阅读</a>
                {offline_btns}
                {cat_btn}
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
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f6f1e7">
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
  @media (prefers-color-scheme: dark) {{
    .badge.cache {{ background: rgba(66, 185, 131, 0.18); color: #6ee7b7; }}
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
      <a class="btn" href="/script">下载/更新脚本</a>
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
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f6f1e7">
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
  .inline-form {{ margin: 0; }}
  .del-btn {{ border: 1px solid var(--border); background: transparent; color: var(--muted); border-radius: 8px; padding: 5px 9px; font-size: 12px; cursor: pointer; }}
  .empty {{ padding: 28px; text-align: center; color: var(--muted); font-size: 14px; }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <a class="btn" href="/">← 返回书架</a>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        {locate_btn}
        <a class="btn" href="{esc(toggle_order_href)}">{"切回正序" if desc else "倒序看最新"}</a>
      </div>
    </div>
    <section class="head-card">
      <h1>{esc(book["book_title"])}</h1>
      <div class="sub">{esc(book.get("site_name") or "")} · 共已离线 {total_all} 章{f"（筛选命中 {total} 章）" if query else ""} · 每页 {page_size} 章</div>
      <div class="head-actions">
        <a class="btn primary" href="{esc(book["chapter_url"])}">去原站继续读</a>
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
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>已同步到 VPS 书架</title>
<style>
  body {{ font-family: -apple-system, sans-serif; background: #f6f1e7; color: #2b241d; margin: 0; padding: 36px 20px; text-align: center; }}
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
      <a class="secondary" href="/">查看书架</a>
    </div>
  </div>
</body>
</html>"""


def render_cached_chapter_html(row: dict, prev_cached_url: str = "", next_cached_url: str = "") -> str:
    esc = html.escape
    paragraphs = [
        f"<p>{esc(line.strip())}</p>"
        for line in (row.get("content_text") or "").splitlines()
        if line.strip()
    ]
    toc_page = int(row.get("_toc_page") or 1)
    toc_href = "/book?" + urllib.parse.urlencode({"key": row["book_key"], "page": str(toc_page)})
    prev_btn = (
        f'<a class="nav-btn" href="{esc("/cache?" + urllib.parse.urlencode({"url": prev_cached_url}))}">上一章</a>'
        if prev_cached_url
        else '<span class="nav-btn disabled">上一章</span>'
    )
    next_btn = (
        f'<a class="nav-btn primary" href="{esc("/cache?" + urllib.parse.urlencode({"url": next_cached_url}))}">下一章</a>'
        if next_cached_url
        else '<span class="nav-btn disabled">已到缓存末章</span>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f6f1e7">
<title>{esc(row["chapter_title"])} - 离线阅读</title>
<style>
{BASE_THEME_CSS}
  body {{ padding: calc(env(safe-area-inset-top, 12px) + 14px) 20px calc(env(safe-area-inset-bottom, 16px) + 56px); }}
  .bar {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; font-size: 13px; color: var(--muted); gap: 10px; }}
  .bar a {{ color: var(--accent); text-decoration: none; font-weight: 600; }}
  h1 {{ font-size: 24px; line-height: 1.38; margin: 0 0 20px; padding-bottom: 12px; border-bottom: 1px solid var(--border); }}
  article p {{ font-size: 19px; line-height: 1.85; text-indent: 2em; margin: 0 0 0.95em; text-align: justify; word-break: break-word; }}
  .nav-row {{ display: flex; gap: 10px; margin-top: 32px; padding-top: 18px; border-top: 1px solid var(--border); }}
  .nav-btn {{
    flex: 1; min-height: 44px; display: inline-flex; align-items: center; justify-content: center;
    border-radius: 11px; border: 1px solid var(--border); background: var(--btn);
    color: var(--text); text-decoration: none; font-size: 15px; font-weight: 600;
  }}
  .nav-btn.primary {{ background: var(--accent); color: #fff; border-color: transparent; }}
  .nav-btn.disabled {{ opacity: 0.4; pointer-events: none; }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="bar">
      <a href="{esc(toc_href)}">← 离线目录</a>
      <span>{esc(row["book_title"])}（离线模式）</span>
      <a href="{esc(row["chapter_url"])}">原站打开</a>
    </div>
    <h1>{esc(row["chapter_title"])}</h1>
    <article>{"".join(paragraphs)}</article>
    <div class="nav-row">
      {prev_btn}
      <a class="nav-btn" href="{esc(toc_href)}">目录</a>
      {next_btn}
    </div>
  </div>
</body>
</html>"""


def make_handler(store: BookshelfStore, script_path: str):
    class BookshelfHandler(BaseHTTPRequestHandler):
        timeout = 15

        def _send_bytes(self, status: int, data: bytes, content_type: str, extra_headers=None, head_only=False):
            headers = dict(extra_headers or {})
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            if "gzip" in accept_enc and len(data) >= 512 and "Content-Encoding" not in headers:
                data = gzip.compress(data, compresslevel=6)
                headers["Content-Encoding"] = "gzip"
                headers["Vary"] = "Accept-Encoding"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if not head_only:
                self.wfile.write(data)

        def _send_html(self, status: int, body: str, head_only=False):
            self._send_bytes(status, body.encode("utf-8"), "text/html; charset=utf-8", head_only=head_only)

        def _send_json(self, status: int, obj: dict, head_only=False, compact=False):
            text = (
                json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                if compact
                else json.dumps(obj, ensure_ascii=False)
            )
            self._send_bytes(
                status,
                text.encode("utf-8"),
                "application/json; charset=utf-8",
                extra_headers={"Access-Control-Allow-Origin": "*"},
                head_only=head_only,
            )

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
                    self._send_html(404, "<h3>未找到该书籍</h3><a href='/'>返回书架</a>", head_only=head_only)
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
                row, prev_cached, next_cached = store.get_cached_chapter_with_neighbors(ch_url)
                if not row:
                    self._send_html(404, "<h3>未找到该章节的离线缓存</h3><a href='/'>返回书架</a>", head_only=head_only)
                    return
                self._send_html(
                    200,
                    render_cached_chapter_html(row, prev_cached, next_cached),
                    head_only=head_only,
                )
                return

            if parsed.path in ("/script", "/novel-clean-reader.user.js"):
                if not os.path.isfile(script_path):
                    self._send_html(404, "<h3>脚本文件未部署</h3>", head_only=head_only)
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

            if parsed.path == "/pin":
                book_key = str(params.get("book_key") or "")
                if book_key:
                    store.toggle_pin(book_key)
                self.send_response(303)
                self.send_header("Location", "/")
                self.end_headers()
                return

            if parsed.path == "/delete":
                book_key = str(params.get("book_key") or "")
                if book_key:
                    store.delete_book(book_key)
                self.send_response(303)
                self.send_header("Location", "/")
                self.end_headers()
                return

            if parsed.path == "/cache/delete":
                ch_url = str(params.get("chapter_url") or "")
                book_key = str(params.get("book_key") or "")
                if ch_url:
                    book_key = store.delete_cached_chapter(ch_url) or book_key
                elif book_key:
                    store.clear_book_cache(book_key)
                self.send_response(303)
                if book_key:
                    self.send_header("Location", "/book?" + urllib.parse.urlencode({"key": book_key}))
                else:
                    self.send_header("Location", "/")
                self.end_headers()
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
