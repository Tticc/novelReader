import base64
import gzip
import json
import os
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
            self.assertIn("离线续读", html_page)
            self.assertIn("离线目录 (1)", html_page)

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

        # 5. 脚本下载接口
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


if __name__ == "__main__":
    unittest.main()
