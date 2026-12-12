import base64
import gzip
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import bookshelf_server as bs


class BookshelfServerTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        self.script_path = os.path.join(self.tmpdir.name, "novel-clean-reader.user.js")
        with open(self.script_path, "w", encoding="utf-8") as f:
            f.write("// ==UserScript==\n// test\n")
        self.server, self.store = bs.create_server("127.0.0.1", 0, self.db_path, self.script_path)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        if getattr(self.server, "vocab_store", None):
            self.server.vocab_store.close()
        self.store.close()
        self.tmpdir.cleanup()

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_sync_pin_cache_delete_and_script(self):
        # 1. POST /sync 同步书籍和缓存正文
        payload = urllib.parse.urlencode(
            {
                "book_title": "巫师之旅",
                "chapter_title": "第6章 则拉托海港",
                "chapter_url": "https://www.69shuba.com/txt/123/456",
                "catalog_url": "https://www.69shuba.com/book/123/",
                "site_name": "69书吧",
                "content_text": "半月后，格林一行人终于到达了著名的则拉托海港。\n\n起因很简单。",
                "return": "1",
            }
        ).encode("utf-8")
        req = urllib.request.Request(self._url("/sync"), data=payload, method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
            self.assertIn("已同步到 VPS 书架", body)
            self.assertIn("巫师之旅", body)

        # 2. 首页与 API 检索
        with urllib.request.urlopen(self._url("/api/books")) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["books"]), 1)
            book = data["books"][0]
            self.assertEqual(book["book_title"], "巫师之旅")
            self.assertEqual(book["has_cache"], 1)
            self.assertEqual(book["cache_count"], 1)

        with urllib.request.urlopen(self._url("/")) as resp:
            html_page = resp.read().decode("utf-8")
            self.assertIn("第6章 则拉托海港", html_page)
            self.assertIn("继续阅读", html_page)
            self.assertIn("/read?key=", html_page)
            self.assertIn("离线目录 (1)", html_page)
            self.assertIn("apple-mobile-web-app-capable", html_page)
            self.assertIn("/manifest.json", html_page)

        # 2.5 预缓存后续两章（cache_only=True 不覆盖当前进度第6章）
        for ch_title, ch_url, prev_u, next_u, body_txt in [
            (
                "第7章 海港风波",
                "https://www.69shuba.com/txt/123/457",
                "https://www.69shuba.com/txt/123/456",
                "https://www.69shuba.com/txt/123/458",
                "第7章正文内容",
            ),
            (
                "第8章 启航",
                "https://www.69shuba.com/txt/123/458",
                "https://www.69shuba.com/txt/123/457",
                "",
                "第8章正文内容",
            ),
        ]:
            req_c = urllib.request.Request(
                self._url("/api/sync"),
                data=json.dumps(
                    {
                        "book_title": "巫师之旅",
                        "chapter_title": ch_title,
                        "chapter_url": ch_url,
                        "catalog_url": "https://www.69shuba.com/book/123/",
                        "site_name": "69书吧",
                        "content_text": body_txt,
                        "prev_url": prev_u,
                        "next_url": next_u,
                        "cache_only": True,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_c) as resp:
                self.assertEqual(resp.status, 200)

        with urllib.request.urlopen(self._url("/api/books")) as resp:
            book_after = json.loads(resp.read().decode("utf-8"))["books"][0]
            self.assertEqual(book_after["chapter_title"], "第6章 则拉托海港")
            self.assertEqual(book_after["cache_count"], 3)

        # 检查离线目录页 /book
        toc_url = self._url("/book?" + urllib.parse.urlencode({"key": book["book_key"]}))
        with urllib.request.urlopen(toc_url) as resp:
            toc_html = resp.read().decode("utf-8")
            self.assertIn("第6章 则拉托海港", toc_html)
            self.assertIn("第7章 海港风波", toc_html)
            self.assertIn("第8章 启航", toc_html)

        # 3. 离线缓存阅读页（第7章应包含第6章与第8章的上下章链接）
        cache_url = self._url("/cache?" + urllib.parse.urlencode({"url": "https://www.69shuba.com/txt/123/457"}))
        with urllib.request.urlopen(cache_url) as resp:
            cache_html = resp.read().decode("utf-8")
            self.assertIn("第7章 海港风波", cache_html)
            self.assertIn("456", cache_html)
            self.assertIn("458", cache_html)

        # 4. 置顶
        pin_data = urllib.parse.urlencode({"book_key": book["book_key"]}).encode("utf-8")
        with urllib.request.urlopen(urllib.request.Request(self._url("/pin"), data=pin_data, method="POST")) as resp:
            self.assertEqual(resp.status, 200)
        with urllib.request.urlopen(self._url("/api/books")) as resp:
            self.assertEqual(json.loads(resp.read().decode("utf-8"))["books"][0]["pinned"], 1)

        # 5. 脚本下载接口（首页下载按钮不应在普通浏览器强开新标签页）
        with urllib.request.urlopen(self._url("/")) as resp:
            home_html = resp.read().decode("utf-8")
            self.assertIn('href="/script" download="novel-clean-reader.user.js"', home_html)
            self.assertNotIn('href="/script" target="_blank"', home_html)
        with urllib.request.urlopen(self._url("/script")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("UserScript", resp.read().decode("utf-8"))

        # 6. 非法 URL 防注入校验
        bad_payload = urllib.parse.urlencode({"chapter_url": "javascript:alert(1)"}).encode("utf-8")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(urllib.request.Request(self._url("/api/sync"), data=bad_payload, method="POST"))
        self.assertEqual(ctx.exception.code, 400)

        # 7. 删除
        del_data = urllib.parse.urlencode({"book_key": book["book_key"]}).encode("utf-8")
        with urllib.request.urlopen(urllib.request.Request(self._url("/delete"), data=del_data, method="POST")) as resp:
            self.assertEqual(resp.status, 200)
        with urllib.request.urlopen(self._url("/api/books")) as resp:
            self.assertEqual(len(json.loads(resp.read().decode("utf-8"))["books"]), 0)

    def test_gb18030_and_b64_sync(self):
        # 8. GB18030 表单 POST 兼容与 payload_b64 纯 ASCII UTF-8 解码
        gb_payload = urllib.parse.urlencode(
            {
                "book_title": "巫师之旅",
                "chapter_title": "第8章 意外冲突",
                "chapter_url": "https://www.69shuba.com/txt/15188/29634147",
                "catalog_url": "https://www.69shuba.com/book/15188/",
                "site_name": "69书吧",
                "return": "1",
            },
            encoding="gb18030",
        ).encode("ascii")
        req_gb = urllib.request.Request(self._url("/sync"), data=gb_payload, method="POST")
        with urllib.request.urlopen(req_gb) as resp:
            body_gb = resp.read().decode("utf-8")
            self.assertIn("巫师之旅", body_gb)
            self.assertIn("第8章 意外冲突", body_gb)

        b64_json = base64.b64encode(
            json.dumps(
                {
                    "book_title": "全本测试",
                    "chapter_title": "第1章 测试",
                    "chapter_url": "https://www.quanben.io/n/test/1.html",
                    "site_name": "全本小说网",
                    "return": "1",
                },
                ensure_ascii=False,
            ).encode("utf-8")
        ).decode("ascii")
        req_b64 = urllib.request.Request(
            self._url("/sync"),
            data=urllib.parse.urlencode({"payload_b64": b64_json}).encode("ascii"),
            method="POST",
        )
        with urllib.request.urlopen(req_b64) as resp:
            body_b64 = resp.read().decode("utf-8")
            self.assertIn("全本测试", body_b64)

    def test_toc_pagination_50_per_page(self):
        # 写入 65 章测试默认 50 章/页的分页、跳页和章名搜索
        for i in range(1, 66):
            self.store.upsert_progress(
                book_title="分页测试小说",
                chapter_title=f"第{i}章 测试章节",
                chapter_url=f"https://www.quanben.io/n/page/{i}.html",
                catalog_url="https://www.quanben.io/n/page/list.html",
                site_name="全本小说网",
                content_text=f"第{i}章内容",
                cache_only=(i != 55),
            )
        key = "https://www.quanben.io/n/page/list.html"

        # 第 1 页：第 1~50 章
        p1_url = self._url("/book?" + urllib.parse.urlencode({"key": key, "page": "1"}))
        with urllib.request.urlopen(p1_url) as resp:
            p1_html = resp.read().decode("utf-8")
            self.assertIn("第 1/2 页（1-50）", p1_html)
            self.assertIn("第1章 测试章节", p1_html)
            self.assertIn("第50章 测试章节", p1_html)
            self.assertNotIn("第51章 测试章节", p1_html)
            self.assertIn("定位当前 (第2页)", p1_html)

        # 第 2 页：第 51~65 章
        p2_url = self._url("/book?" + urllib.parse.urlencode({"key": key, "page": "2"}))
        with urllib.request.urlopen(p2_url) as resp:
            p2_html = resp.read().decode("utf-8")
            self.assertIn("第 2/2 页（51-65）", p2_html)
            self.assertIn("第55章 测试章节", p2_html)
            self.assertNotIn("第50章 测试章节", p2_html)

        # 第 55 章阅读页「目录」应自动回到第 2 页
        c55_url = self._url("/cache?" + urllib.parse.urlencode({"url": "https://www.quanben.io/n/page/55.html"}))
        with urllib.request.urlopen(c55_url) as resp:
            c55_html = resp.read().decode("utf-8")
            self.assertIn("page=2", c55_html)

        # 章内搜索过滤
        q_url = self._url("/book?" + urllib.parse.urlencode({"key": key, "q": "第65章"}))
        with urllib.request.urlopen(q_url) as resp:
            q_html = resp.read().decode("utf-8")
            self.assertIn("第65章 测试章节", q_html)
            self.assertIn("筛选命中 1 章", q_html)

    def test_backfill_earlier_chapters_ordering(self):
        # 先从第8章往后存，再回到第1、2章补存，目录应自动排成 第1章 -> 第2章 -> 第8章 -> 第9章
        cat = "https://www.69shuba.com/book/999/"
        for title, u, pu, nu in [
            ("第8章 开始", "https://www.69shuba.com/txt/999/8", "https://www.69shuba.com/txt/999/7", "https://www.69shuba.com/txt/999/9"),
            ("第9章 继续", "https://www.69shuba.com/txt/999/9", "https://www.69shuba.com/txt/999/8", ""),
            ("第1章 序幕", "https://www.69shuba.com/txt/999/1", "", "https://www.69shuba.com/txt/999/2"),
            ("第2章 启程", "https://www.69shuba.com/txt/999/2", "https://www.69shuba.com/txt/999/1", "https://www.69shuba.com/txt/999/3"),
        ]:
            self.store.upsert_progress(
                book_title="补章测试",
                chapter_title=title,
                chapter_url=u,
                catalog_url=cat,
                site_name="69书吧",
                content_text=title + " 正文",
                prev_url=pu,
                next_url=nu,
            )
        ordered = self.store.list_cached_chapters(cat, desc=False)
        self.assertEqual(
            [c["chapter_title"] for c in ordered],
            ["第1章 序幕", "第2章 启程", "第8章 开始", "第9章 继续"],
        )

    def test_api_book_lite_and_gzip(self):
        missing_key = "https://www.69shuba.com/book/not_exists/"
        lite_missing = self._url("/api/book?" + urllib.parse.urlencode({"key": missing_key, "lite": "1"}))
        with urllib.request.urlopen(lite_missing) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data, {"ok": True, "exists": False, "count": 0, "links": []})

        cat = "https://www.69shuba.com/book/777/"
        for i in range(1, 26):
            self.store.upsert_progress(
                book_title="轻量接口测试",
                chapter_title=f"第{i}章",
                chapter_url=f"https://www.69shuba.com/txt/777/{i}",
                catalog_url=cat,
                site_name="69书吧",
                content_text=f"正文 {i}",
                prev_url=f"https://www.69shuba.com/txt/777/{i-1}" if i > 1 else "",
                next_url=f"https://www.69shuba.com/txt/777/{i+1}" if i < 25 else "",
                cache_only=(i > 1),
            )

        lite_url = self._url("/api/book?" + urllib.parse.urlencode({"key": cat, "lite": "1"}))
        req = urllib.request.Request(lite_url, headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            raw = gzip.decompress(resp.read()).decode("utf-8")
            payload = json.loads(raw)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["exists"])
            self.assertEqual(payload["count"], 25)
            self.assertEqual(len(payload["links"]), 25)
            self.assertEqual(
                payload["links"][0],
                ["https://www.69shuba.com/txt/777/1", "https://www.69shuba.com/txt/777/2"],
            )
            self.assertEqual(
                payload["links"][-1],
                ["https://www.69shuba.com/txt/777/25", ""],
            )

    def test_pwa_manifest_icons_and_meta(self):
        # 1. /manifest.json 校验
        with urllib.request.urlopen(self._url("/manifest.json")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/manifest+json", resp.headers.get("Content-Type", ""))
            manifest = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(manifest["display"], "standalone")
            self.assertEqual(manifest["start_url"], "/")
            self.assertEqual(manifest["scope"], "/")
            self.assertTrue(manifest["theme_color"])
            self.assertGreaterEqual(len(manifest["icons"]), 2)

        # 2. PNG 图标校验（合法 PNG 头部与 IHDR 尺寸）
        for path, expected_size in [
            ("/apple-touch-icon.png", 180),
            ("/icon-192.png", 192),
            ("/icon-512.png", 512),
        ]:
            with urllib.request.urlopen(self._url(path)) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                raw = resp.read()
                self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(raw[12:16], b"IHDR")
                w, h = struct.unpack("!II", raw[16:24])
                self.assertEqual((w, h), (expected_size, expected_size))

        # 3. 首页、目录页、离线阅读页均注入 PWA 与安全区 meta
        cat = "https://www.69shuba.com/book/888/"
        self.store.upsert_progress(
            book_title="PWA测试书",
            chapter_title="第1章 开篇",
            chapter_url="https://www.69shuba.com/txt/888/1",
            catalog_url=cat,
            site_name="69书吧",
            content_text="第一段正文。\n第二段正文。",
        )
        for page_path in [
            "/",
            "/book?" + urllib.parse.urlencode({"key": cat}),
            "/cache?" + urllib.parse.urlencode({"url": "https://www.69shuba.com/txt/888/1"}),
        ]:
            with urllib.request.urlopen(self._url(page_path)) as resp:
                html_body = resp.read().decode("utf-8")
                self.assertIn('name="apple-mobile-web-app-capable" content="yes"', html_body)
                self.assertIn('rel="manifest" href="/manifest.json"', html_body)
                self.assertIn('rel="apple-touch-icon"', html_body)
                self.assertIn("viewport-fit=cover", html_body)
                self.assertIn("safe-area-inset", html_body)

    def test_offline_reading_auto_saves_progress_and_read_redirect(self):
        cat = "https://www.69shuba.com/book/555/"
        u1 = "https://www.69shuba.com/txt/555/1"
        u2 = "https://www.69shuba.com/txt/555/2"
        u3 = "https://www.69shuba.com/txt/555/3"

        self.store.upsert_progress(
            book_title="自动进度测试",
            chapter_title="第1章 起点",
            chapter_url=u1,
            catalog_url=cat,
            site_name="69书吧",
            content_text="第1章内容",
            next_url=u2,
            cache_only=False,
        )
        self.store.upsert_progress(
            book_title="自动进度测试",
            chapter_title="第2章 进阶",
            chapter_url=u2,
            catalog_url=cat,
            site_name="69书吧",
            content_text="第2章内容",
            prev_url=u1,
            next_url=u3,
            cache_only=True,
        )
        self.store.upsert_progress(
            book_title="自动进度测试",
            chapter_title="第3章 高潮",
            chapter_url=u3,
            catalog_url=cat,
            site_name="69书吧",
            content_text="第3章内容",
            prev_url=u2,
            cache_only=True,
        )

        # 不自动跟随重定向的 opener，用于校验 302 Location 和 Cache-Control
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        no_redir_opener = urllib.request.build_opener(NoRedirect)

        # 1. 初始 /read?key=... 应 302 指向第 1 章
        read_url = self._url("/read?" + urllib.parse.urlencode({"key": cat}))
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            no_redir_opener.open(read_url)
        self.assertEqual(ctx.exception.code, 302)
        self.assertEqual(ctx.exception.headers.get("Cache-Control"), "no-store")
        self.assertEqual(
            ctx.exception.headers.get("Location"),
            "/cache?" + urllib.parse.urlencode({"url": u1}),
        )

        # 2. 预取第 2 章（sync=0）与 HEAD 请求都不应修改当前进度
        with urllib.request.urlopen(
            self._url("/cache?" + urllib.parse.urlencode({"url": u2, "sync": "0"}))
        ) as resp:
            self.assertEqual(resp.status, 200)
        head_req = urllib.request.Request(
            self._url("/cache?" + urllib.parse.urlencode({"url": u2})), method="HEAD"
        )
        with urllib.request.urlopen(head_req) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(self.store.get_book(cat)["chapter_url"], u1)

        # 3. 正常打开 /cache?url=第2章 应自动把数据库进度更新到第 2 章
        with urllib.request.urlopen(
            self._url("/cache?" + urllib.parse.urlencode({"url": u2}))
        ) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
            self.assertIn("r-cache-badge", body)
            self.assertNotIn("离线 2/3 章", body)
            self.assertIn("margin-bottom: 22vh", body)
            self.assertLess(body.index('id="r-foot-next"'), body.index('id="r-foot-prev"'))
        book_now = self.store.get_book(cat)
        self.assertEqual(book_now["chapter_url"], u2)
        self.assertEqual(book_now["chapter_title"], "第2章 进阶")

        # 4. 此时 /read?key=... 应 302 指向第 2 章
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            no_redir_opener.open(read_url)
        self.assertEqual(ctx.exception.code, 302)
        self.assertEqual(
            ctx.exception.headers.get("Location"),
            "/cache?" + urllib.parse.urlencode({"url": u2}),
        )

        # 5. /api/cache?url=第3章&sync=0 预取不改进度，正式请求则更新到第 3 章
        with urllib.request.urlopen(
            self._url("/api/cache?" + urllib.parse.urlencode({"url": u3, "sync": "0"}))
        ) as resp:
            api_pre = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(api_pre["ok"])
            self.assertEqual(api_pre["chapter_title"], "第3章 高潮")
            self.assertEqual(api_pre["prev_cached_url"], u2)
            self.assertEqual(api_pre["next_cached_url"], "")
            self.assertEqual(api_pre["chapter_index"], 3)
            self.assertEqual(api_pre["total_cached"], 3)
        self.assertEqual(self.store.get_book(cat)["chapter_url"], u2)

        with urllib.request.urlopen(
            self._url("/api/cache?" + urllib.parse.urlencode({"url": u3}))
        ) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(self.store.get_book(cat)["chapter_url"], u3)

        # 6. POST /api/progress 显式同步进度回第 1 章（用于命中预取缓存切章场景）
        prog_req = urllib.request.Request(
            self._url("/api/progress"),
            data=json.dumps(
                {
                    "book_key": cat,
                    "chapter_title": "第1章 起点",
                    "chapter_url": u1,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(prog_req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
        self.assertEqual(self.store.get_book(cat)["chapter_url"], u1)

        # 7. 无缓存书籍访问 /read?key=... 应 302 跳转原站 URL；不存在书籍返回 404
        uncached_cat = "https://www.69shuba.com/book/666/"
        uncached_ch = "https://www.69shuba.com/txt/666/1"
        self.store.upsert_progress(
            book_title="纯书签书",
            chapter_title="第1章",
            chapter_url=uncached_ch,
            catalog_url=uncached_cat,
            site_name="69书吧",
            content_text="",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            no_redir_opener.open(
                self._url("/read?" + urllib.parse.urlencode({"key": uncached_cat}))
            )
        self.assertEqual(ctx.exception.code, 302)
        self.assertEqual(ctx.exception.headers.get("Location"), uncached_ch)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/read?key=not_exist"))
        self.assertEqual(ctx.exception.code, 404)

    def test_book_complete_badge(self):
        cat = "https://www.69shuba.com/book/888/"
        # 1. 前 3 章尚未到终点（第 3 章仍有 next_url=4）-> 未囤完
        for i in range(1, 4):
            self.store.upsert_progress(
                book_title="完本标记测试",
                chapter_title=f"第{i}章",
                chapter_url=f"https://www.69shuba.com/txt/888/{i}",
                catalog_url=cat,
                site_name="69书吧",
                content_text=f"正文 {i}",
                prev_url=f"https://www.69shuba.com/txt/888/{i-1}" if i > 1 else "",
                next_url=f"https://www.69shuba.com/txt/888/{i+1}",
                cache_only=(i > 1),
            )
        books = self.store.list_books()
        self.assertEqual(books[0]["is_complete"], 0)
        with urllib.request.urlopen(self._url("/")) as resp:
            home_html = resp.read().decode("utf-8")
            self.assertIn("已离线 3 章", home_html)
            self.assertNotIn("✓ 已囤完", home_html)

        # 2. 存入第 4 章且 next_url 为空 -> 已囤完
        self.store.upsert_progress(
            book_title="完本标记测试",
            chapter_title="第4章 大结局",
            chapter_url="https://www.69shuba.com/txt/888/4",
            catalog_url=cat,
            site_name="69书吧",
            content_text="正文 4 大结局",
            prev_url="https://www.69shuba.com/txt/888/3",
            next_url="",
            cache_only=True,
        )
        with urllib.request.urlopen(self._url("/api/books")) as resp:
            api_books = json.loads(resp.read().decode("utf-8"))["books"]
            self.assertEqual(api_books[0]["is_complete"], 1)
        with urllib.request.urlopen(self._url("/")) as resp:
            self.assertIn("✓ 已囤完", resp.read().decode("utf-8"))
        with urllib.request.urlopen(self._url("/book?" + urllib.parse.urlencode({"key": cat}))) as resp:
            self.assertIn("✓ 已囤完", resp.read().decode("utf-8"))

        # 3. 若之后连载更新出现第 5 章链接（第 4 章 next_url 变为 5）-> 自动恢复为未囤完
        self.store.upsert_progress(
            book_title="完本标记测试",
            chapter_title="第4章 大结局",
            chapter_url="https://www.69shuba.com/txt/888/4",
            catalog_url=cat,
            site_name="69书吧",
            content_text="正文 4 大结局",
            prev_url="https://www.69shuba.com/txt/888/3",
            next_url="https://www.69shuba.com/txt/888/5",
            cache_only=True,
        )
        self.assertEqual(self.store.list_books()[0]["is_complete"], 0)

    def test_bookshelf_wan_words_display(self):
        self.assertEqual(bs.format_wan_words(0), "0.0 万字")
        self.assertEqual(bs.format_wan_words(499), "0.0 万字")
        self.assertEqual(bs.format_wan_words(500), "0.1 万字")
        self.assertEqual(bs.format_wan_words(1500), "0.2 万字")
        self.assertEqual(bs.format_wan_words(12345), "1.2 万字")
        self.assertEqual(bs.format_wan_words(5342532), "534.3 万字")

        cat = "https://www.69shuba.com/book/901/"
        self.store.upsert_progress(
            book_title="字数展示测试",
            chapter_title="第1章",
            chapter_url="https://www.69shuba.com/txt/901/1",
            catalog_url=cat,
            site_name="69书吧",
            content_text="测" * 12500,
        )
        with urllib.request.urlopen(self._url("/api/books")) as resp:
            api_books = json.loads(resp.read().decode("utf-8"))["books"]
            self.assertEqual(api_books[0]["total_chars"], 12500)
        with urllib.request.urlopen(self._url("/")) as resp:
            self.assertIn("1.3 万字", resp.read().decode("utf-8"))
        with urllib.request.urlopen(self._url("/book?" + urllib.parse.urlencode({"key": cat}))) as resp:
            self.assertIn("1.3 万字", resp.read().decode("utf-8"))

    def test_cf_token_url_canonicalization_and_preface_ordering(self):
        self.assertEqual(bs.extract_chapter_number("我与明史（代自序）"), 0.0)
        self.assertEqual(bs.extract_chapter_number("原版序论"), 0.0)
        self.assertEqual(bs.extract_chapter_number("凡例"), 0.0)
        self.assertLess(bs.extract_chapter_number("我与明史（代自序）"), bs.extract_chapter_number("第一章"))
        self.assertEqual(bs.extract_chapter_number("引用书目"), float("inf"))

        cat = "https://m.99csw.com/book/11078/"
        # 先写入序章和第一章，再模拟带 __cf_chl_rt_tk 的第二十章分身链接与干净链接同时入库
        self.store.upsert_progress(
            book_title="南明史",
            chapter_title="我与明史（代自序）",
            chapter_url="https://m.99csw.com/book/11078/399243.html",
            catalog_url=cat,
            site_name="九九藏书网",
            content_text="序言正文",
            prev_url="",
            next_url="https://m.99csw.com/book/11078/399244.html",
        )
        self.store.upsert_progress(
            book_title="南明史",
            chapter_title="第一章",
            chapter_url="https://m.99csw.com/book/11078/399244.html",
            catalog_url=cat,
            site_name="九九藏书网",
            content_text="第一章正文",
            prev_url="https://m.99csw.com/book/11078/399243.html",
            next_url="https://m.99csw.com/book/11078/399334.html",
            cache_only=True,
        )
        self.store.upsert_progress(
            book_title="南明史",
            chapter_title="第二十章",
            chapter_url="https://m.99csw.com/book/11078/399334.html?__cf_chl_rt_tk=token_123",
            catalog_url=cat,
            site_name="九九藏书网",
            content_text="第二十章正文",
            prev_url="https://m.99csw.com/book/11078/399244.html",
            next_url="",
            cache_only=True,
        )
        self.store.upsert_progress(
            book_title="南明史",
            chapter_title="第二十章",
            chapter_url="https://m.99csw.com/book/11078/399334.html",
            catalog_url=cat,
            site_name="九九藏书网",
            content_text="第二十章正文",
            prev_url="https://m.99csw.com/book/11078/399244.html",
            next_url="",
            cache_only=True,
        )

        ordered = self.store.list_cached_chapters(cat, desc=False)
        self.assertEqual(len(ordered), 3)
        self.assertEqual(
            [c["chapter_title"] for c in ordered],
            ["我与明史（代自序）", "第一章", "第二十章"],
        )
        self.assertEqual(ordered[-1]["chapter_url"], "https://m.99csw.com/book/11078/399334.html")

    def test_batch_cache_10_chapters_sw_shell_and_read_target(self):
        # 1. /sw.js 与 /cache-shell 检查
        with urllib.request.urlopen(self._url("/sw.js")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", resp.headers.get("Content-Type", ""))
            self.assertEqual(resp.headers.get("Service-Worker-Allowed"), "/")
            sw_body = resp.read().decode("utf-8")
            self.assertIn("/cache-shell", sw_body)
            self.assertIn("/manifest.json", sw_body)

        with urllib.request.urlopen(self._url("/cache-shell")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")
            shell_html = resp.read().decode("utf-8")
            self.assertIn("NCR_OFFLINE", shell_html)
            self.assertIn('data-set-prefetch="10"', shell_html)
            self.assertIn('"is_shell": true', shell_html)

        # 2. 写入 15 章测试默认 10 章批量缓存接口
        cat = "https://www.69shuba.com/book/321/"
        for i in range(1, 16):
            self.store.upsert_progress(
                book_title="批量缓存测试",
                chapter_title=f"第{i}章",
                chapter_url=f"https://www.69shuba.com/txt/321/{i}",
                catalog_url=cat,
                site_name="69书吧",
                content_text=f"第{i}章第一段\n第{i}章第二段",
                prev_url=f"https://www.69shuba.com/txt/321/{i-1}" if i > 1 else "",
                next_url=f"https://www.69shuba.com/txt/321/{i+1}" if i < 15 else "",
                cache_only=(i > 1),
            )

        # 默认 count=10, include_start=1, sync=0
        u2 = "https://www.69shuba.com/txt/321/2"
        batch_url = self._url("/api/cache/batch?" + urllib.parse.urlencode({"url": u2}))
        req = urllib.request.Request(batch_url, headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["count"], 10)
            self.assertEqual(len(data["chapters"]), 10)
            self.assertEqual(data["chapters"][0]["chapter_title"], "第2章")
            self.assertEqual(data["chapters"][-1]["chapter_title"], "第11章")
            self.assertEqual(data["chapters"][0]["paragraphs"], ["第2章第一段", "第2章第二段"])
        # sync=0 时不覆盖当前进度第 1 章
        self.assertEqual(
            self.store.get_book(cat)["chapter_url"],
            "https://www.69shuba.com/txt/321/1",
        )

        # include_start=0 & sync=1 时从第 3 章开始返回并同步第 3 章进度
        batch_sync_url = self._url(
            "/api/cache/batch?"
            + urllib.parse.urlencode({"url": u2, "count": "5", "include_start": "0", "sync": "1"})
        )
        with urllib.request.urlopen(batch_sync_url) as resp:
            data2 = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data2["count"], 5)
            self.assertEqual(data2["chapters"][0]["chapter_title"], "第3章")
            self.assertEqual(data2["chapters"][-1]["chapter_title"], "第7章")
        self.assertEqual(
            self.store.get_book(cat)["chapter_url"],
            "https://www.69shuba.com/txt/321/3",
        )

        # /api/read-target 返回最新解析目标
        with urllib.request.urlopen(
            self._url("/api/read-target?" + urllib.parse.urlencode({"key": cat}))
        ) as resp:
            rt = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(rt["ok"])
            self.assertEqual(rt["mode"], "cache")
            self.assertEqual(rt["url"], "https://www.69shuba.com/txt/321/3")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/api/read-target?key=missing"))
        self.assertEqual(ctx.exception.code, 404)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                self._url("/api/cache/batch?" + urllib.parse.urlencode({"url": "https://www.69shuba.com/txt/321/999"}))
            )
        self.assertEqual(ctx.exception.code, 404)

        # 验证单批上限支持到 200 章（写入 45 章，请求 count=200 返回全部 45 章）
        cat200 = "https://www.69shuba.com/book/200test/"
        for i in range(1, 46):
            self.store.upsert_progress(
                book_title="大批量200测试",
                chapter_title=f"第{i}章",
                chapter_url=f"https://www.69shuba.com/txt/200test/{i}",
                catalog_url=cat200,
                site_name="69书吧",
                content_text=f"第{i}章正文",
                prev_url=f"https://www.69shuba.com/txt/200test/{i-1}" if i > 1 else "",
                next_url=f"https://www.69shuba.com/txt/200test/{i+1}" if i < 45 else "",
                cache_only=(i > 1),
            )
        batch200_url = self._url(
            "/api/cache/batch?"
            + urllib.parse.urlencode({"url": "https://www.69shuba.com/txt/200test/1", "count": "200"})
        )
        with urllib.request.urlopen(batch200_url) as resp:
            d200 = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(d200["count"], 45)
            self.assertEqual(d200["chapters"][-1]["chapter_title"], "第45章")

    def test_frontend_speech_synthesis_tts_controls(self):
        cat = "https://www.69shuba.com/book/555/"
        u1 = "https://www.69shuba.com/txt/555/1"
        self.store.upsert_progress(
            book_title="听书测试",
            chapter_title="第一章 初试朗读",
            chapter_url=u1,
            catalog_url=cat,
            site_name="69书吧",
            content_text="第一段正文内容。\n\n第二段正文内容。",
            prev_url="",
            next_url="",
        )
        for path in ("/cache?" + urllib.parse.urlencode({"url": u1}), "/cache-shell", "/"):
            with urllib.request.urlopen(self._url(path)) as resp:
                self.assertEqual(resp.status, 200)
                page_html = resp.read().decode("utf-8")
                self.assertIn('id="r-bar-tts"', page_html)
                self.assertIn('id="r-tts-dock"', page_html)
                self.assertIn('id="r-tts-toggle"', page_html)
                self.assertIn('id="r-tts-prev"', page_html)
                self.assertIn('id="r-tts-next"', page_html)
                self.assertIn('id="r-tts-rate-quick"', page_html)
                self.assertIn('id="r-tts-stop"', page_html)
                self.assertIn('id="r-tts-voice"', page_html)
                self.assertIn('data-set-sleep="chapter"', page_html)
                self.assertIn("speechSynthesis", page_html)
                self.assertIn("SpeechSynthesisUtterance", page_html)

    def test_web_push_mvp_endpoints_sw_and_expired_cleanup(self):
        # 1. Service Worker 与首页 UI 检查
        with urllib.request.urlopen(self._url("/sw.js")) as resp:
            sw_js = resp.read().decode("utf-8")
            self.assertIn("addEventListener('push'", sw_js)
            self.assertIn("addEventListener('notificationclick'", sw_js)
            self.assertIn("showNotification", sw_js)

        with urllib.request.urlopen(self._url("/")) as resp:
            home_html = resp.read().decode("utf-8")
            self.assertIn('id="ncr-push-toggle"', home_html)
            self.assertIn('id="ncr-push-panel"', home_html)
            self.assertIn('id="ncr-push-sub-btn"', home_html)
            self.assertIn('id="ncr-push-test-btn"', home_html)

        # 2. 使用带 mock sender 的独立服务测试订阅、测试推送及 410 自动清理
        sent_calls = []

        class FakeResp:
            def __init__(self, status_code):
                self.status_code = status_code

        class FakePushError(Exception):
            def __init__(self, status_code):
                super().__init__(f"HTTP {status_code}")
                self.response = FakeResp(status_code)

        def fake_sender(**kwargs):
            sent_calls.append(kwargs)
            ep = kwargs["subscription_info"]["endpoint"]
            if "expired" in ep:
                raise FakePushError(410)
            return FakeResp(201)

        with tempfile.TemporaryDirectory() as push_dir:
            db2 = os.path.join(push_dir, "push.db")
            vapid2 = os.path.join(push_dir, "vapid.json")
            mgr = bs.WebPushManager(vapid_path=vapid2, sender=fake_sender)
            srv2, store2 = bs.create_server(
                "127.0.0.1", 0, db2, self.script_path, push_manager=mgr, enable_pwa_push=True
            )
            port2 = srv2.server_address[1]
            t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            t2.start()
            try:
                def u2(p):
                    return f"http://127.0.0.1:{port2}{p}"

                # 初始状态
                with urllib.request.urlopen(u2("/api/push/status")) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(st["ok"])
                    self.assertTrue(st["supported"])
                    self.assertTrue(len(st["public_key"]) > 20)
                    self.assertEqual(st["subscription_count"], 0)

                # 无订阅时测试推送返回 400
                req_empty = urllib.request.Request(
                    u2("/api/push/test"),
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_empty)
                self.assertEqual(ctx.exception.code, 400)

                # 非法订阅校验
                req_bad = urllib.request.Request(
                    u2("/api/push/subscribe"),
                    data=json.dumps({"endpoint": "javascript:alert(1)"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req_bad)
                self.assertEqual(ctx2.exception.code, 400)

                # 订阅 1 个正常端点 + 1 个 410 失效端点
                for ep in (
                    "https://web.push.apple.com/Qvalid-token?x=1",
                    "https://web.push.apple.com/Qexpired-token",
                ):
                    req_sub = urllib.request.Request(
                        u2("/api/push/subscribe"),
                        data=json.dumps(
                            {
                                "subscription": {
                                    "endpoint": ep,
                                    "keys": {"p256dh": "BTestP256dh", "auth": "TestAuth"},
                                }
                            }
                        ).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "User-Agent": "iPhone Safari PWA",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req_sub) as resp:
                        self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

                self.assertEqual(store2.count_push_subscriptions(), 2)

                # 发送测试通知：1 成功 + 1 因 410 被自动清理
                req_test = urllib.request.Request(
                    u2("/api/push/test"),
                    data=json.dumps(
                        {"title": "测试标题", "body": "测试正文", "url": "/book?key=abc"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_test) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["sent"], 1)
                    self.assertEqual(res["failed"], 1)
                    self.assertEqual(res["removed"], 1)

                self.assertEqual(store2.count_push_subscriptions(), 1)
                self.assertEqual(len(sent_calls), 2)
                self.assertEqual(sent_calls[0]["ttl"], 86400)
                payload = json.loads(sent_calls[0]["data"])
                self.assertEqual(payload["title"], "测试标题")
                self.assertEqual(payload["body"], "测试正文")
                self.assertEqual(payload["url"], "/book?key=abc")

                # 取消剩余订阅
                req_unsub = urllib.request.Request(
                    u2("/api/push/unsubscribe"),
                    data=json.dumps(
                        {"endpoint": "https://web.push.apple.com/Qvalid-token?x=1"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_unsub) as resp:
                    u_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(u_res["ok"])
                    self.assertTrue(u_res["removed"])
                    self.assertEqual(u_res["subscription_count"], 0)
            finally:
                srv2.shutdown()
                srv2.server_close()
                if getattr(srv2, "vocab_store", None):
                    srv2.vocab_store.close()
                store2.close()

    def test_vocab_seed_sequence_review_scheduler_and_pages(self):
        import datetime as dt
        import vocab_module as vm

        # 1. 验证真实打包的四六级合并词库（5000+ 词）可正常导入且含 ECDICT 完整多义项
        stats = self.server.vocab_store.get_stats()
        self.assertGreater(stats["total_words"], 5000)
        self.assertEqual(stats["learned_count"], 0)
        manual_w = self.server.vocab_store.get_word(word="manual")
        self.assertIsNotNone(manual_w)
        self.assertIn("手册", manual_w["summary"])
        self.assertIn("指南", manual_w["summary"])
        self.assertIn("手动的", manual_w["summary"])

        # 2. 验证书架首页包含独立 /vocab 入口，/vocab 独立页面正常渲染
        with urllib.request.urlopen(self._url("/")) as resp:
            home_html = resp.read().decode("utf-8")
            self.assertIn('href="/vocab"', home_html)
            self.assertIn("每日单词", home_html)

        with urllib.request.urlopen(self._url("/vocab")) as resp:
            self.assertEqual(resp.status, 200)
            v_html = resp.read().decode("utf-8")
            self.assertIn("四六级单词", v_html)
            self.assertIn("学习顺序列表（1~10 分页）", v_html)
            self.assertIn("word-detail", v_html)
            self.assertIn("data-list-speak", v_html)
            self.assertIn("data-list-master", v_html)
            self.assertIn("speechSynthesis", v_html)

        # 3. 验证通过 API 连续抽 12 个词并记录严格递增 learn_seq = 1..12，以及 1~10 分页
        drawn_seqs = []
        for idx in range(1, 13):
            req_draw = urllib.request.Request(
                self._url("/api/vocab/draw"),
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_draw) as resp:
                d_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(d_res["ok"])
                self.assertEqual(d_res["word"]["learn_seq"], idx)
                drawn_seqs.append(d_res["word"])

        # 默认 page=1, size=10 返回学习顺序 1~10
        with urllib.request.urlopen(self._url("/api/vocab/list?page=1&size=10&desc=0")) as resp:
            l1 = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(l1["ok"])
            self.assertEqual(l1["list_data"]["total"], 12)
            self.assertEqual(l1["list_data"]["total_pages"], 2)
            self.assertEqual(
                [x["learn_seq"] for x in l1["list_data"]["items"]],
                list(range(1, 11)),
            )
        with urllib.request.urlopen(self._url("/api/vocab/list?page=2&size=10&desc=0")) as resp:
            l2 = json.loads(resp.read().decode("utf-8"))
            self.assertEqual([x["learn_seq"] for x in l2["list_data"]["items"]], [11, 12])

        # 标记第 1 个词为已掌握
        w1 = drawn_seqs[0]
        req_m = urllib.request.Request(
            self._url("/api/vocab/master"),
            data=json.dumps({"id": w1["id"], "mastered": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_m) as resp:
            m_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(m_res["ok"])
            self.assertEqual(m_res["word"]["mastered"], 1)
            self.assertEqual(m_res["stats"]["mastered_count"], 1)

        # 4. 使用可控词库 + mock push sender 测试早 08:00 / 晚 18:00 调度与双条通知内容
        pushed_payloads = []

        class FakeResp:
            status_code = 201

        def fake_sender(**kwargs):
            pushed_payloads.append(json.loads(kwargs["data"]))
            return FakeResp()

        with tempfile.TemporaryDirectory() as vdir:
            b_db = os.path.join(vdir, "b.db")
            v_db = os.path.join(vdir, "v.db")
            vapid_p = os.path.join(vdir, "vapid.json")
            b_store = bs.BookshelfStore(b_db)
            b_store.upsert_push_subscription(
                "https://web.push.apple.com/Qvocab-device",
                "BTestP256dh",
                "TestAuth",
            )
            v_store = vm.VocabStore(v_db, seed_path="")
            v_store.seed_items(
                [
                    {
                        "word": "abandon",
                        "level": "CET4/6",
                        "phonetic": "/ə'bændən/",
                        "summary": "vt. 放弃；遗弃",
                        "example_en": "Never abandon hope.",
                        "example_zh": "永不放弃希望。",
                    },
                    {
                        "word": "vivid",
                        "level": "CET6",
                        "phonetic": "/'vɪvɪd/",
                        "summary": "adj. 生动的；鲜艳的",
                        "example_en": "She has a vivid imagination.",
                        "example_zh": "她有丰富的想象力。",
                    },
                    {
                        "word": "zeal",
                        "level": "CET6",
                        "phonetic": "/ziːl/",
                        "summary": "n. 热情，热忱",
                        "example_en": "Work with zeal.",
                        "example_zh": "充满热情地工作。",
                    },
                ]
            )
            mgr = bs.WebPushManager(vapid_path=vapid_p, sender=fake_sender)
            sched = vm.VocabScheduler(v_store, b_store, mgr, enable_web_push=True)
            try:
                # 07:59 不触发
                t_before = dt.datetime(2026, 12, 10, 7, 59, tzinfo=vm.SHANGHAI_TZ)
                self.assertIsNone(sched.check_and_run_once(t_before))
                self.assertEqual(len(pushed_payloads), 0)

                # 08:05 首次推送（只有 1 个新词，无历史词可复习 -> 发 1 条新词通知）
                t_morn = dt.datetime(2026, 12, 10, 8, 5, tzinfo=vm.SHANGHAI_TZ)
                r1 = sched.check_and_run_once(t_morn)
                self.assertTrue(r1["ok"])
                self.assertEqual(len(pushed_payloads), 1)
                self.assertIn("例：", pushed_payloads[0]["body"])
                self.assertTrue(pushed_payloads[0]["tag"].startswith("vocab-new-"))

                # 08:15 同日同槽位幂等不重复发
                t_morn2 = dt.datetime(2026, 12, 10, 8, 15, tzinfo=vm.SHANGHAI_TZ)
                self.assertIsNone(sched.check_and_run_once(t_morn2))
                self.assertEqual(len(pushed_payloads), 1)

                # 18:02 晚间推送（抽 1 个新词 + 1 个历史复习词 -> 发 2 条独立通知）
                pushed_payloads.clear()
                t_eve = dt.datetime(2026, 12, 10, 18, 2, tzinfo=vm.SHANGHAI_TZ)
                r2 = sched.check_and_run_once(t_eve)
                self.assertTrue(r2["ok"])
                self.assertEqual(len(pushed_payloads), 2)
                new_p, rev_p = pushed_payloads[0], pushed_payloads[1]
                self.assertTrue(new_p["tag"].startswith("vocab-new-"))
                self.assertTrue(rev_p["tag"].startswith("vocab-rev-"))
                self.assertNotEqual(new_p["url"], rev_p["url"])
                # 复习词通知严格只含单词本身与音标，不剧透中文含义
                first_word = r1["new_word"]
                self.assertEqual(rev_p["title"], first_word["word"])
                self.assertEqual(rev_p["body"], first_word["phonetic"])
                self.assertIn("mode=review", rev_p["url"])

                # 5. 验证新词标题只含单词+主音标，以及超长词 (>24 字符) 自动将音标下移至正文第一行
                short_n = vm.format_new_word_notification(
                    {
                        "word": "compassion",
                        "level": "CET4",
                        "learn_seq": 2,
                        "phonetic": "/kəm'pæʃn/",
                        "summary": "n. 同情，怜悯",
                        "example_en": "Show compassion.",
                        "example_zh": "展现同情心。",
                    }
                )
                self.assertEqual(short_n["title"], "compassion /kəm'pæʃn/")
                self.assertTrue(short_n["body"].startswith("n. 同情，怜悯"))
                self.assertNotIn("#2", short_n["body"])
                self.assertNotIn("CET4", short_n["body"])

                long_n = vm.format_new_word_notification(
                    {
                        "word": "extraordinary",
                        "level": "CET4/6",
                        "learn_seq": 15,
                        "phonetic": "/ɛkˈstrɔrdənˌɛri; ɪkˈstrɔrdəˌnɛri/",
                        "summary": "adj. 非凡的",
                        "example_en": "An extraordinary day.",
                        "example_zh": "非凡的一天。",
                    }
                )
                self.assertEqual(long_n["title"], "extraordinary")
                self.assertTrue(long_n["body"].startswith("/ɛkˈstrɔrdənˌɛri/\nadj. 非凡的"))
                self.assertNotIn("#15", long_n["body"])
                self.assertNotIn("CET4", long_n["body"])

                multi_rev = vm.format_review_word_notification(
                    {
                        "word": "adverse",
                        "learn_seq": 7,
                        "phonetic": "/ædˈvɚs, ˈædˌvɚs/",
                    }
                )
                self.assertEqual(multi_rev["title"], "adverse")
                self.assertEqual(multi_rev["body"], "/ædˈvɚs/")
            finally:
                v_store.close()
                b_store.close()

    def test_bark_notifier_config_generic_notify_and_vocab_scheduler_without_webpush(self):
        import datetime as dt
        import bark_notifier as bn
        import vocab_module as vm

        bark_calls = []
        pwa_calls = []

        def fake_bark_sender(endpoint, payload, timeout):
            bark_calls.append((endpoint, payload))
            return {"code": 200, "message": "success"}

        def fake_pwa_sender(**kwargs):
            pwa_calls.append(kwargs)
            return {"status_code": 201}

        with tempfile.TemporaryDirectory() as bdir:
            db_p = os.path.join(bdir, "b.db")
            v_db = os.path.join(bdir, "v.db")
            bark = bn.BarkNotifier(sender=fake_bark_sender)
            # 即使存在已订阅的 PWA Web Push 设备，默认也不再向 PWA 推送
            pwa_mgr = bs.WebPushManager(vapid_path=os.path.join(bdir, "v.json"), sender=fake_pwa_sender)
            srv, st = bs.create_server(
                "127.0.0.1",
                0,
                db_p,
                self.script_path,
                push_manager=pwa_mgr,
                vocab_db_path=v_db,
                vocab_seed_path="",
                bark=bark,
            )
            st.upsert_push_subscription("https://web.push.apple.com/Qlegacy-pwa", "BTest", "Auth")
            srv.vocab_store.seed_items(
                [
                    {
                        "word": "resilient",
                        "level": "CET6",
                        "phonetic": "/rɪˈzɪliənt/",
                        "summary": "adj. 有弹性的；能迅速恢复的",
                        "example_en": "She is resilient.",
                        "example_zh": "她很坚韧。",
                    },
                    {
                        "word": "allocate",
                        "level": "CET4",
                        "phonetic": "/ˈæləkeɪt/",
                        "summary": "vt. 分配；拨出",
                        "example_en": "Allocate time wisely.",
                        "example_zh": "明智地分配时间。",
                    },
                ]
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def u(path):
                    return f"http://127.0.0.1:{port}{path}"

                # 1. 兼容传入完整 Bark URL 提取 key，持久化至 app_settings
                req_cfg = urllib.request.Request(
                    u("/api/bark/config"),
                    data=json.dumps(
                        {
                            "bark_key": "https://api.day.app/TestBarkKey123456/title/body?group=test",
                            "default_group": "小说净读",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_cfg) as resp:
                    cfg_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(cfg_res["ok"])
                    self.assertTrue(cfg_res["active"])
                    self.assertEqual(cfg_res["bark_server"], "https://api.day.app")
                    self.assertEqual(cfg_res["bark_key_masked"], "Test****3456")

                # 2. 验证通用 VPS 通知接口 /api/notify/bark 支持传 url=novelreader://...
                req_notify = urllib.request.Request(
                    u("/api/notify/bark"),
                    data=json.dumps(
                        {
                            "title": "抓源完成",
                            "body": "新章节已写入书架",
                            "url": "novelreader://bookshelf",
                            "ttl": 600,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_notify) as resp:
                    n_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(n_res["ok"])
                self.assertEqual(len(bark_calls), 1)
                self.assertEqual(bark_calls[0][0], "https://api.day.app/TestBarkKey123456")
                self.assertEqual(bark_calls[0][1]["url"], "novelreader://bookshelf")
                self.assertEqual(bark_calls[0][1]["ttl"], 600)

                # 3. 零 Web Push 订阅下验证 /api/vocab/push-now 正常通过 Bark 推送并携带 novelreader://vocab?id=...
                bark_calls.clear()
                req_push_now = urllib.request.Request(
                    u("/api/vocab/push-now"),
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_push_now) as resp:
                    p_res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(p_res["ok"])
                    new_id = p_res["new_word"]["id"]
                self.assertEqual(len(bark_calls), 1)
                self.assertEqual(bark_calls[0][1]["url"], f"novelreader://vocab?id={new_id}")

                # 4. 零 Web Push 订阅下验证定时调度器晚 18:00 触发（新词 + 复习词两条 Bark 推送）
                bark_calls.clear()
                t_eve = dt.datetime(2026, 12, 12, 18, 2, tzinfo=vm.SHANGHAI_TZ)
                sched_res = srv.vocab_scheduler.check_and_run_once(t_eve)
                self.assertIsNotNone(sched_res)
                self.assertTrue(sched_res["ok"])
                self.assertEqual(len(bark_calls), 2)
                self.assertIn("novelreader://vocab?id=", bark_calls[0][1]["url"])
                self.assertIn("&mode=review", bark_calls[1][1]["url"])
                self.assertEqual(len(pwa_calls), 0)
            finally:
                srv.shutdown()
                srv.server_close()
                srv.vocab_store.close()
                st.close()


if __name__ == "__main__":
    unittest.main()
