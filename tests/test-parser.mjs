import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const NCRCore = require('../novel-clean-reader.user.js');

// ---------------------------------------------------------------------------
// 轻量零依赖 HTML DOM 解析器（专为单元测试 extractChapterData 设计）
// ---------------------------------------------------------------------------
const VOID_TAGS = new Set([
  'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
  'link', 'meta', 'param', 'source', 'track', 'wbr',
]);

function decodeEntities(str) {
  return String(str)
    .replace(/&nbsp;/gi, '\u00a0')
    .replace(/&emsp;/gi, '\u2003')
    .replace(/&ensp;/gi, '\u2002')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&amp;/gi, '&')
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/g, "'");
}

class MiniNode {
  constructor(nodeType, tagName = '') {
    this.nodeType = nodeType;
    this.tagName = tagName.toUpperCase();
    this.attrs = {};
    this.childNodes = [];
    this.parentNode = null;
    this.nodeValue = '';
  }

  get id() {
    return this.attrs.id || '';
  }

  get className() {
    return this.attrs.class || '';
  }

  getAttribute(name) {
    const key = String(name).toLowerCase();
    return Object.prototype.hasOwnProperty.call(this.attrs, key)
      ? this.attrs[key]
      : null;
  }

  appendChild(child) {
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }

  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx !== -1) {
      this.childNodes.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }

  cloneNode(deep = false) {
    const copy = new MiniNode(this.nodeType, this.tagName);
    copy.attrs = { ...this.attrs };
    copy.nodeValue = this.nodeValue;
    if (deep) {
      for (const ch of this.childNodes) {
        copy.appendChild(ch.cloneNode(true));
      }
    }
    return copy;
  }

  get textContent() {
    if (this.nodeType === 3) return this.nodeValue;
    if (this.tagName === 'SCRIPT' || this.tagName === 'STYLE') return '';
    return this.childNodes.map((c) => c.textContent).join('');
  }

  querySelectorAll(selectorList) {
    const selectors = selectorList
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    const seen = new Set();
    const out = [];

    const walk = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType === 1) {
          for (const sel of selectors) {
            if (matchesComplexSelector(child, sel, this) && !seen.has(child)) {
              seen.add(child);
              out.push(child);
              break;
            }
          }
          walk(child);
        }
      }
    };
    walk(this);
    return out;
  }

  querySelector(selectorList) {
    return this.querySelectorAll(selectorList)[0] || null;
  }
}

function matchSimpleSelector(el, part) {
  if (!el || el.nodeType !== 1) return false;
  let rest = part.trim();
  if (!rest) return false;

  // 伪类
  let pseudo = '';
  const pseudoMatch = /:(last-of-type|nth-of-type\(\d+\))$/.exec(rest);
  if (pseudoMatch) {
    pseudo = pseudoMatch[0];
    rest = rest.slice(0, pseudoMatch.index);
  }

  // 属性选择器
  const attrChecks = [];
  rest = rest.replace(/\[([^\]]+)\]/g, (_, inner) => {
    attrChecks.push(inner.trim());
    return '';
  });

  // 标签 / id / class
  const tagMatch = /^([a-zA-Z0-9*]+)/.exec(rest);
  if (tagMatch) {
    const t = tagMatch[1].toUpperCase();
    if (t !== '*' && el.tagName !== t) return false;
    rest = rest.slice(tagMatch[0].length);
  }

  const tokens = rest.match(/[#.][^#.]+/g) || [];
  for (const tok of tokens) {
    if (tok[0] === '#') {
      if (el.id !== tok.slice(1)) return false;
    } else if (tok[0] === '.') {
      const clsList = el.className.split(/\s+/).filter(Boolean);
      if (!clsList.includes(tok.slice(1))) return false;
    }
  }

  for (const expr of attrChecks) {
    const m = /^([a-zA-Z0-9_-]+)\s*(\*=|\^=|\$=|=)?\s*(?:"([^"]*)"|'([^']*)'|([^\s]*))?$/.exec(
      expr
    );
    if (!m) return false;
    const attrName = m[1];
    const op = m[2];
    const expected = m[3] ?? m[4] ?? m[5] ?? '';
    const actual = el.getAttribute(attrName);
    if (actual === null) return false;
    if (op === '=' && actual !== expected) return false;
    if (op === '*=' && !actual.includes(expected)) return false;
    if (op === '^=' && !actual.startsWith(expected)) return false;
    if (op === '$=' && !actual.endsWith(expected)) return false;
  }

  if (pseudo && el.parentNode) {
    const sameType = el.parentNode.childNodes.filter(
      (n) => n.nodeType === 1 && n.tagName === el.tagName
    );
    if (pseudo === ':last-of-type') {
      if (sameType[sameType.length - 1] !== el) return false;
    } else {
      const idx = parseInt(pseudo.match(/\d+/)[0], 10) - 1;
      if (sameType[idx] !== el) return false;
    }
  }

  return true;
}

function matchesComplexSelector(el, selector, rootBoundary) {
  const parts = selector
    .replace(/\s*>\s*/g, ' > ')
    .trim()
    .split(/\s+/);

  let idx = parts.length - 1;
  if (!matchSimpleSelector(el, parts[idx])) return false;
  idx--;

  let cur = el;
  while (idx >= 0) {
    const tok = parts[idx];
    if (tok === '>') {
      idx--;
      cur = cur.parentNode;
      if (!cur || cur === rootBoundary || !matchSimpleSelector(cur, parts[idx])) {
        return false;
      }
      idx--;
    } else {
      let matched = false;
      let anc = cur.parentNode;
      while (anc && anc !== rootBoundary) {
        if (matchSimpleSelector(anc, tok)) {
          cur = anc;
          matched = true;
          break;
        }
        anc = anc.parentNode;
      }
      if (!matched) return false;
      idx--;
    }
  }
  return true;
}

function parseHtml(html) {
  const root = new MiniNode(9, '#document');
  const stack = [root];
  const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9:-]+)\s*>|<([a-zA-Z0-9:-]+)((?:\s+[^<>]*?)?)\s*(\/?)>|([^<]+)/g;
  let m;
  let inRawTag = null;

  while ((m = tokenRe.exec(html)) !== null) {
    const [full, closeTag, openTag, attrStr, selfClose, text] = m;
    if (full.startsWith('<!--')) continue;

    if (inRawTag) {
      if (closeTag && closeTag.toLowerCase() === inRawTag) {
        inRawTag = null;
        stack.pop();
      }
      continue;
    }

    if (text !== undefined) {
      const tNode = new MiniNode(3);
      tNode.nodeValue = decodeEntities(text);
      stack[stack.length - 1].appendChild(tNode);
      continue;
    }

    if (closeTag) {
      const lower = closeTag.toLowerCase();
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i].tagName.toLowerCase() === lower) {
          stack.length = i;
          break;
        }
      }
      continue;
    }

    if (openTag) {
      const lower = openTag.toLowerCase();
      const el = new MiniNode(1, lower);
      if (attrStr) {
        const attrRe = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
        let am;
        while ((am = attrRe.exec(attrStr)) !== null) {
          el.attrs[am[1].toLowerCase()] = decodeEntities(am[2] ?? am[3] ?? am[4] ?? '');
        }
      }
      stack[stack.length - 1].appendChild(el);
      if (!selfClose && !VOID_TAGS.has(lower)) {
        stack.push(el);
        if (lower === 'script' || lower === 'style') {
          inRawTag = lower;
        }
      }
    }
  }

  const titleEl = root.querySelector('title');
  root.title = titleEl ? titleEl.textContent.trim() : '';
  return root;
}

// ---------------------------------------------------------------------------
// 测试用例
// ---------------------------------------------------------------------------

// 1. 全本小说网 (quanben.io)
{
  const html = `
  <!DOCTYPE html><html><head><title>第1章 地狱灵芝 傲世丹神 - 全本小说网</title></head>
  <body>
    <div class="name">傲世丹神</div>
    <div class="breadcrumb">当前位置：<a href="/">首页</a> › <a href="/c/xuanhuan.html">玄幻小说</a> › <a href="/n/aoshidanshen/">《傲世丹神》</a></div>
    <div class="main">
      <h1 class="headline">第1章 地狱灵芝</h1>
      <div class="articlebody"><div id="content">
        <span id="ad">广告位</span>
        <p>第1章 地狱灵芝</p>
        <p>天空中乌云密布，时不时会冒出一道闪电。</p>
        <p>卧虎城中，沈翔仰头看着天空。</p>
      </div></div>
      <div class="list_page">
        <span>上一页</span>
        <span><a href="/n/aoshidanshen/list.html" rel="contents">目录</a></span>
        <span><a href="/n/aoshidanshen/2.html" rel="next">下一页</a></span>
      </div>
    </div>
  </body></html>`;
  const doc = parseHtml(html);
  const res = NCRCore.extractChapterData(
    doc,
    'https://www.quanben.io/n/aoshidanshen/1.html'
  );
  assert.equal(res.siteId, 'quanben');
  assert.equal(res.bookTitle, '傲世丹神');
  assert.equal(res.chapterTitle, '第1章 地狱灵芝');
  assert.equal(res.blocks.length, 2, '应自动去除首段重复标题与广告节点');
  assert.equal(res.blocks[0].text, '天空中乌云密布，时不时会冒出一道闪电。');
  assert.equal(res.prevUrl, '');
  assert.equal(res.catalogUrl, 'https://www.quanben.io/n/aoshidanshen/list.html');
  assert.equal(res.nextUrl, 'https://www.quanben.io/n/aoshidanshen/2.html');
}

// 2. 69书吧 (69shuba.com) + GB18030 解码与去噪
{
  const html = `
  <!DOCTYPE html><html><head><meta charset="gbk"><title>第568章 任意门-69书吧</title></head>
  <body>
    <div class="bread"><a href="/">首页</a> &gt; <a href="/book/90442.htm">霍格沃茨的学习面板</a></div>
    <div class="txtnav">
      <h1 class="hide720">第568章 任意门</h1>
      <div class="txtinfo hide720"><span>2026-04-26</span><span>作者：林曦遇鹿</span></div>
      <div id="txtright">广告工具</div>
      &emsp;&emsp;第568章 任意门<br><br>
      &emsp;&emsp;霍格沃茨的走廊安静下来。<br><br>
      &emsp;&emsp;请记住本书首发域名：www.69shuba.com。手机版阅读网址：<br><br>
      &emsp;&emsp;哈利推开了那扇古老的木门。<br><br>
      &emsp;&emsp;(本章完)<br><br>
      <div class="bottom-ad">底部弹窗广告</div>
    </div>
    <div class="page1">
      <a href="/txt/90442/41051911">上一章</a>
      <a href="/book/90442/">目录</a>
      <a href="/txt/90442/41051737">下一章</a>
    </div>
  </body></html>`;
  const doc = parseHtml(html);
  const res = NCRCore.extractChapterData(
    doc,
    'https://www.69shuba.com/txt/90442/41051913'
  );
  assert.equal(res.siteId, '69shuba');
  assert.equal(res.bookTitle, '霍格沃茨的学习面板');
  assert.equal(res.chapterTitle, '第568章 任意门');
  assert.deepEqual(
    res.blocks.map((b) => b.text),
    ['霍格沃茨的走廊安静下来。', '哈利推开了那扇古老的木门。']
  );
  assert.equal(res.prevUrl, 'https://www.69shuba.com/txt/90442/41051911');
  assert.equal(res.catalogUrl, 'https://www.69shuba.com/book/90442/');
  assert.equal(res.nextUrl, 'https://www.69shuba.com/txt/90442/41051737');

  // GB18030 编码字节探测测试（“中文”在 GB18030 为 D6 D0 CE C4）
  const head = Buffer.from('<meta charset="gbk">', 'ascii');
  const bodyBytes = Buffer.from([0xd6, 0xd0, 0xce, 0xc4]);
  const combined = Buffer.concat([head, bodyBytes]);
  const decoded = NCRCore.decodeHtmlBytes(combined, '', 'utf-8');
  assert.ok(decoded.includes('中文'), '应按 meta charset="gbk" 自动使用 gb18030 正确解码中文');
}

// 3. 99藏书网 (99csw.com) 与防乱序回退标记
{
  const html = `
  <!DOCTYPE html><html><head>
    <meta name="client" content="QUFBJTVCQg==">
    <title>第一章_九九藏书网</title>
  </head><body>
    <div id="title"><a href="/book/100/index.htm">三体</a></div>
    <div id="content">
      <h2>第一章 科学边界</h2>
      <div class="chapter">卷一</div>
      <div>汪淼觉得，科学正在失去确定性。</div>
      <div style="display:none">隐藏防盗水印</div>
      <div>他决定去见一见丁仪。</div>
    </div>
    <div class="page">
      <a href="/book/100/1.htm">上一章</a>
      <a href="/book/100/index.htm">目录</a>
      <a href="/book/100/3.htm">下一章</a>
    </div>
  </body></html>`;
  const doc = parseHtml(html);
  const res = NCRCore.extractChapterData(
    doc,
    'https://www.99csw.com/book/100/2.htm'
  );
  assert.equal(res.siteId, '99csw');
  assert.equal(res.bookTitle, '三体');
  assert.equal(res.chapterTitle, '第一章 科学边界');
  assert.equal(res.disableSpaSwap, true, '检测到 meta[name=client] 时应禁用无刷新 SPA 换章以避免乱序');
  assert.deepEqual(
    res.blocks.map((b) => b.text),
    ['汪淼觉得，科学正在失去确定性。', '他决定去见一见丁仪。']
  );
  assert.equal(res.nextUrl, 'https://www.99csw.com/book/100/3.htm');
}

// 4. 笔趣阁 (biquge.tw) 章节识别与非章节目录页排除
{
  const html = `
  <!DOCTYPE html><html><head><title>第2章 出发_笔趣阁</title></head>
  <body>
    <div class="con_top"><a href="/">首页</a> &gt; <a href="/book/555/">大奉打更人</a></div>
    <div class="bookname"><h1>第2章 出发</h1></div>
    <div id="content">
      　　天才一秒记住本站地址：www.biquge.tw。<br><br>
      　　许七安睁开眼睛，发现自己身处大牢。<br><br>
      　　阳光从高窗照进来。<br><br>
      <div class="bottem">
        <a href="/book/555/1.html">上一章</a>
        <a href="/book/555/">目录</a>
        <a href="/book/555/3.html">下一章</a>
      </div>
    </div>
  </body></html>`;
  const doc = parseHtml(html);
  const biqugeProfile = NCRCore.matchSiteProfile('https://www.biquge.tw/book/555/2.html');
  assert.equal(
    biqugeProfile.isChapterUrl(new URL('https://www.biquge.tw/book/555.html'), parseHtml('<html><body></body></html>')),
    false,
    '书籍详情页不应被误判为章节页'
  );
  assert.equal(
    biqugeProfile.isChapterUrl(new URL('https://www.biquge.tw/book/555/2.html'), doc),
    true
  );
  const res = NCRCore.extractChapterData(
    doc,
    'https://www.biquge.tw/book/555/2.html'
  );
  assert.deepEqual(
    res.blocks.map((b) => b.text),
    ['许七安睁开眼睛，发现自己身处大牢。', '阳光从高窗照进来。']
  );
  assert.equal(res.catalogUrl, 'https://www.biquge.tw/book/555/');
  assert.equal(res.nextUrl, 'https://www.biquge.tw/book/555/3.html');

  // 4b. 笔趣阁移动/响应式模板（#nr + 表格导航 + 分页后缀 _2.html）
  const mobileHtml = `
  <!DOCTYPE html><html><head><title>三体I 第一章 科学边界（1 / 1）</title></head>
  <body>
    <h1 class="nr_title">三体I 第一章 科学边界（1 / 1）</h1>
    <table><tr><td><a href="/book/260853/75978085.html">上一章</a></td><td><a href="/book/260853/">目录</a></td><td><a href="/book/260853/75978086_2.html">下一章</a></td></tr></table>
    <div id="nr">
      <p>汪淼觉得，来找他的这四个人是一个奇怪的组合：两名警察和两名军人。</p>
      <p>汪淼第一眼就对来找他的警察没有好感，其实那名穿警服的年轻人还行。</p>
    </div>
  </body></html>`;
  const mDoc = parseHtml(mobileHtml);
  assert.equal(
    biqugeProfile.isChapterUrl(new URL('https://www.biquge.tw/book/260853/75978086_2.html'), mDoc),
    true
  );
  const mRes = NCRCore.extractChapterData(
    mDoc,
    'https://www.biquge.tw/book/260853/75978086.html',
    biqugeProfile,
    true
  );
  assert.ok(mRes);
  assert.equal(mRes.blocks.length, 2);
  assert.equal(mRes.catalogUrl, 'https://www.biquge.tw/book/260853/');
  assert.equal(mRes.nextUrl, 'https://www.biquge.tw/book/260853/75978086_2.html');
}

// 5. 枫之羁绊 (fengmr.com) 保留配图、清除广告与分享模板
{
  const html = `
  <!DOCTYPE html><html><head><title>缠论第1课 - 枫之羁绊</title></head>
  <body>
    <nav class="bread"><div class="breadcrumb"><span><a href="/">首页</a></span><span><a href="https://www.fengmr.com/chan/">缠论</a></span></div></nav>
    <article>
      <h1 class="entry-title">缠论第1课：不会赢钱的经济人，只是废人！</h1>
      <div class="begin-single-meta"><span class="meta-cat"><a href="https://www.fengmr.com/chan/" rel="category tag">缠论</a></span></div>
      <div class="single-content">
        <div class="tg-pc tg-site betip">京东推广广告</div>
        <p>作者：缠中说禅(2006-06-07 18:08:15)</p>
        <p>“教你炒股票”这样的题目，全中国不会有第二人比本ID更适合写的。</p>
        <p><img src="data:image/gif;base64,R0lGOD" data-src="/wp-content/uploads/2022/04/chart.png" alt="走势图"></p>
        <template id="be-share-template"><div>分享按钮</div></template>
      </div>
      <div class="sharing-box betip">点赞收藏</div>
    </article>
    <nav class="nav-single betip">
      <a href="https://www.fengmr.com/cl108kxp.html" rel="prev">上一篇</a>
      <a href="https://www.fengmr.com/cld2kc.html" rel="next">下一篇</a>
    </nav>
  </body></html>`;
  const doc = parseHtml(html);
  const res = NCRCore.extractChapterData(doc, 'https://www.fengmr.com/cld1kb.html');
  assert.equal(res.siteId, 'fengmr');
  assert.equal(res.bookTitle, '缠论');
  assert.equal(res.blocks.length, 3);
  assert.equal(res.blocks[2].type, 'image');
  assert.equal(
    res.blocks[2].src,
    'https://www.fengmr.com/wp-content/uploads/2022/04/chart.png'
  );
  assert.equal(res.prevUrl, 'https://www.fengmr.com/cl108kxp.html');
  assert.equal(res.catalogUrl, 'https://www.fengmr.com/chan/');
  assert.equal(res.nextUrl, 'https://www.fengmr.com/cld2kc.html');
}

// 6. Cloudflare 质检页检测
{
  const cfDoc = parseHtml('<html><head><title>Just a moment...</title></head><body><div id="turnstile-wrapper"></div></body></html>');
  assert.equal(NCRCore.isCloudflareChallenge(cfDoc), true);
  const cfRes = NCRCore.extractChapterData(cfDoc, 'https://www.69shuba.com/txt/1/2');
  assert.equal(cfRes.cfBlocked, true);
  assert.equal(
    NCRCore.isCloudflareChallenge(parseHtml('<html><head><title>请稍候…</title></head><body></body></html>')),
    true
  );
  assert.equal(
    NCRCore.isCloudflareChallenge(parseHtml('<html><head><title>Sorry, you have been blocked</title></head><body></body></html>')),
    true
  );
}

// 7. 通用兜底解析测试
{
  const genericHtml = `
  <!DOCTYPE html><html><head><title>第10章 远行 - 某小众书站</title></head>
  <body>
    <header><a href="/">首页</a><a href="/list">书库</a><a href="/rank">排行</a></header>
    <h1>第10章 远行</h1>
    <article class="post-body">
      <p>清晨的薄雾还未散尽，山谷里已经传来清脆的鸟鸣声。少年背起行囊，沿着石板小路缓缓向北走去，心中满是对远方未知世界的期待与忐忑。</p>
      <p>走了大约两个时辰，路旁出现一座破旧的茶棚，几名赶路的商旅正坐在木凳上歇脚喝茶，低声交谈着前方的路况与见闻。</p>
    </article>
    <footer><a href="/book/9/9.html">上一章</a> <a href="/book/9/">目录</a> <a href="/book/9/11.html">下一章</a></footer>
  </body></html>`;
  const doc = parseHtml(genericHtml);
  const res = NCRCore.extractChapterData(doc, 'https://unknown-novel.example/book/9/10.html', null, true);
  assert.equal(res.siteId, 'generic');
  assert.equal(res.blocks.length, 2);
  assert.equal(res.prevUrl, 'https://unknown-novel.example/book/9/9.html');
  assert.equal(res.catalogUrl, 'https://unknown-novel.example/book/9/');
  assert.equal(res.nextUrl, 'https://unknown-novel.example/book/9/11.html');
}

// 8. 失败自动重试策略测试（默认 3s 间隔，最多重试 3 次）
await (async () => {
  assert.equal(NCRCore.RETRY_DELAY_MS, 3000);
  assert.equal(NCRCore.RETRY_MAX, 3);

  // 8a. 前 3 次失败，第 4 次（第 3 次重试）成功
  let attempts = 0;
  const retryLog = [];
  const okVal = await NCRCore.runWithRetry(
    async () => {
      attempts += 1;
      if (attempts < 4) throw new Error('TEMP_NET_ERR_' + attempts);
      return 'OK_' + attempts;
    },
    {
      delayMs: 10,
      onRetry: (idx, max) => retryLog.push([idx, max]),
    }
  );
  assert.equal(okVal, 'OK_4');
  assert.equal(attempts, 4);
  assert.deepEqual(retryLog, [[1, 3], [2, 3], [3, 3]]);

  // 8b. 连续 4 次全部失败后抛出错误（不再继续第 5 次）
  let failAttempts = 0;
  await assert.rejects(
    () =>
      NCRCore.runWithRetry(
        async () => {
          failAttempts += 1;
          throw new Error('ALWAYS_FAIL');
        },
        { delayMs: 10 }
      ),
    /ALWAYS_FAIL/
  );
  assert.equal(failAttempts, 4);

  // 8c. validateResult 对瞬时拦截恢复有效，且支持中途 abort
  let cfAttempts = 0;
  const cfRecovered = await NCRCore.runWithRetry(
    async () => {
      cfAttempts += 1;
      return cfAttempts < 2 ? { cfBlocked: true } : { cfBlocked: false, title: 'ok' };
    },
    {
      delayMs: 10,
      validateResult: (d) => Boolean(d && !d.cfBlocked),
    }
  );
  assert.equal(cfRecovered.title, 'ok');
  assert.equal(cfAttempts, 2);

  let abortedAfterFirst = false;
  let abortCalls = 0;
  await assert.rejects(
    () =>
      NCRCore.runWithRetry(
        async () => {
          abortCalls += 1;
          abortedAfterFirst = true;
          throw new Error('RETRY_ME');
        },
        {
          delayMs: 50,
          shouldAbort: () => abortedAfterFirst,
        }
      ),
    (err) => err && err.aborted === true
  );
  assert.equal(abortCalls, 1);

  // 8d. 403 / 429 / 503 拦截应立即熔断返回（仅 1 次尝试，绝不重复撞风控）
  let blockedCalls = 0;
  const blockedRes = await NCRCore.runWithRetry(
    async () => {
      blockedCalls += 1;
      return { cfBlocked: true, status: 403 };
    },
    {
      delayMs: 10,
      validateResult: (d) => Boolean(d),
    }
  );
  assert.equal(blockedRes.cfBlocked, true);
  assert.equal(blockedCalls, 1);

  for (const code of [403, 429, 503]) {
    let errCalls = 0;
    await assert.rejects(
      () =>
        NCRCore.runWithRetry(
          async () => {
            errCalls += 1;
            throw new Error('HTTP_' + code);
          },
          {
            delayMs: 10,
            isRetryable: (err) => !/^HTTP_(403|429|503)$/.test(String((err && err.message) || '')),
          }
        ),
      new RegExp('HTTP_' + code)
    );
    assert.equal(errCalls, 1);
  }
})();

// 9. 超短章节 / 作者请假条解析测试（如“月底请假条：请假一天。”）
{
  const leaveHtml = `
  <!DOCTYPE html><html><head><title>月底请假条-巫师之旅-69书吧</title></head>
  <body>
    <div class="bread"><a href="/book/15188/">巫师之旅</a></div>
    <div class="txtnav">
      <h1 class="hide720">月底请假条</h1>
      <div class="txtinfo hide720"><span>2022-07-22</span> <span>作者：一行白鹭上青天</span></div>
      月底请假条<br><br>请假一天。<br><br>(本章完)
      <div class="page1">
        <a href="/txt/15188/29635571">上一章</a>
        <a href="/book/15188/">目录</a>
        <a href="/txt/15188/29635573">下一章</a>
      </div>
    </div>
  </body></html>`;
  const leaveDoc = parseHtml(leaveHtml);
  const leaveRes = NCRCore.extractChapterData(
    leaveDoc,
    'https://www.69shuba.com/txt/15188/29635572',
    null,
    true
  );
  assert.ok(leaveRes, '月底请假条等超短章节不应被丢弃为 null');
  assert.equal(leaveRes.chapterTitle, '月底请假条');
  assert.deepEqual(leaveRes.blocks, [{ type: 'text', text: '请假一天。' }]);
  assert.equal(leaveRes.nextUrl, 'https://www.69shuba.com/txt/15188/29635573');

  // 即使正文剔除噪音后只剩标题，只要有上下章链接也应保留，不能阻断后续囤章
  const titleOnlyHtml = `
  <!DOCTYPE html><html><head><title>请假条-巫师之旅-69书吧</title></head>
  <body>
    <div class="txtnav">
      <h1 class="hide720">请假条</h1>
      <br>(本章完)
      <div class="page1">
        <a href="/txt/15188/29635571">上一章</a>
        <a href="/txt/15188/29635573">下一章</a>
      </div>
    </div>
  </body></html>`;
  const titleOnlyRes = NCRCore.extractChapterData(
    parseHtml(titleOnlyHtml),
    'https://www.69shuba.com/txt/15188/29635572',
    null,
    true
  );
  assert.ok(titleOnlyRes);
  assert.deepEqual(titleOnlyRes.blocks, [{ type: 'text', text: '请假条' }]);
  assert.equal(titleOnlyRes.nextUrl, 'https://www.69shuba.com/txt/15188/29635573');
}

// 10. 99藏书网移动端（#google_vignette 去尾、避免把站名当书名、自动派生目录 bookKey）
{
  const m99Html = `
  <!DOCTYPE html><html><head>
    <meta name="client" content="abc">
    <title>第一章_南明史_九九藏书网</title>
  </head>
  <body>
    <div id="title"><a href="/">九九藏书网</a> &gt; <a href="/book/11078/">南明史</a></div>
    <div id="content">
      <h2>第一章</h2>
      <div>恭城失守使桂林东南面已受到威胁，另一路清军由全州、兴安进攻严关，构成南北合击之势。</div>
    </div>
    <div class="page">
      <a href="/book/11078/399244.html">下一章</a>
    </div>
  </body></html>`;
  const doc = parseHtml(m99Html);
  const p = NCRCore.matchSiteProfile('https://m.99csw.com/book/11078/399243.html#google_vignette');
  const res = NCRCore.extractChapterData(
    doc,
    'https://m.99csw.com/book/11078/399243.html#google_vignette',
    p,
    false
  );
  assert.ok(res);
  assert.equal(res.url, 'https://m.99csw.com/book/11078/399243.html');
  assert.equal(res.bookTitle, '南明史');
  assert.equal(res.chapterTitle, '第一章');
  assert.equal(res.catalogUrl, 'https://m.99csw.com/book/11078/');
}

// 11. 99藏书网 meta[name="client"] 乱序正文解扰与后台连囤解锁测试
{
  const clientB64 = Buffer.from('4A%0B%8C%2D%1E%10', 'ascii').toString('base64');
  const scrambledHtml = `
  <!DOCTYPE html><html><head>
    <meta name="client" content="${clientB64}">
    <title>自序_南明史_九九藏书网</title>
  </head>
  <body>
    <div id="title"><a href="/">九九藏书网</a> &gt; <a href="/book/11078/">南明史</a></div>
    <h1>南明史</h1>
    <div id="content">
      <div class="chapter">卷一</div>
      <div>五、第五段</div>
      <div>一、第一段</div>
      <div>六、第六段</div>
      <div>三、第三段</div>
      <div>二、第二段</div>
      <div>四、第四段</div>
    </div>
    <div class="page">
      <a href="/book/11078/399246.html">下一章</a>
    </div>
  </body></html>`;
  const doc = parseHtml(scrambledHtml);
  const p = NCRCore.matchSiteProfile('https://m.99csw.com/book/11078/399245.html');
  const res = NCRCore.extractChapterData(
    doc,
    'https://m.99csw.com/book/11078/399245.html',
    p,
    true,
    { allowDeScramble99csw: true }
  );
  assert.ok(res);
  assert.equal(res.bookTitle, '南明史');
  assert.equal(res.chapterTitle, '自序');
  assert.equal(res.disableSpaSwap, false, '成功解扰 meta[name=client] 后应解锁自动后台囤章');
  assert.deepEqual(
    res.blocks.map((b) => b.text),
    ['一、第一段', '二、第二段', '三、第三段', '四、第四段', '五、第五段', '六、第六段']
  );
}

// 12. 99藏书网单段长章末尾内联反爬水印（tt/bdo/figure/code/abbr）不得误删正文，且 m.99csw 标题正确拆分
{
  const real399274Html = `
  <!DOCTYPE html><html><head>
    <meta name="client" content="MA==">
    <title>南明史_第六章 清廷统治者推行的民族征服和民族压迫政策 第二节 清兵的滥杀无辜百姓_顾诚_九九藏书网_手机版</title>
  </head>
  <body>
    <div id="content">
      <div>清廷统治者从努尔哈赤、皇太极到多尔衮，都以凶悍残忍著称于史册。只是因为这种疯狂的屠杀政策不仅没有吓倒汉族人民，反而激起更加顽强的抵抗，清廷在屡遭覆师失将之后，才被迫在政策上作出部分调整。<tt>九*九*藏*书*网</tt><bdo>99lib•net</bdo><figure>藏书网</figure><code>ｗｗｗ.99lib•nｅｔ</code><abbr>九九藏书</abbr></div>
    </div>
    <div class="page">
      <a href="/book/11078/399273.html">上一页</a>
      <a href="/book/11078/index.html">南明史</a>
      <a href="/book/11078/399275.html">下一页</a>
    </div>
  </body></html>`;
  const doc = parseHtml(real399274Html);
  const p = NCRCore.matchSiteProfile('https://m.99csw.com/book/11078/399274.html');
  const res = NCRCore.extractChapterData(
    doc,
    'https://m.99csw.com/book/11078/399274.html',
    p,
    true,
    { allowDeScramble99csw: true }
  );
  assert.ok(res);
  assert.equal(res.bookTitle, '南明史');
  assert.equal(
    res.chapterTitle,
    '第六章 清廷统治者推行的民族征服和民族压迫政策 第二节 清兵的滥杀无辜百姓'
  );
  assert.equal(res.disableSpaSwap, false);
  assert.equal(res.blocks.length, 1);
  assert.ok(res.blocks[0].text.startsWith('清廷统治者从努尔哈赤、皇太极到多尔衮'));
  assert.ok(res.blocks[0].text.endsWith('才被迫在政策上作出部分调整。'));
  assert.ok(!res.blocks[0].text.includes('99lib'));
  assert.ok(!res.blocks[0].text.includes('九九藏书'));
}

// 13. novel543.com (稷下书院) 站点识别、VIP广告清理与书名/目录提取测试
{
  const n543Html = `
  <!DOCTYPE html><html><head>
    <title>第一章 行商浪人</title>
    <meta name="keywords" content="戰錘，行商浪人筆記官方首發,戰錘，行商浪人筆記小說">
    <meta name="description" content="戰錘，行商浪人筆記,戰錘，行商浪人筆記小說閱讀">
  </head>
  <body>
    <div class="header"><ul class="nav"><li><a href="/">首页</a></li><li><a href="/0217320101/"></a></li></ul></div>
    <div class="chapter-content">
      <h1>第一章 行商浪人</h1>
      <div class="content py-5">
        <div class="gadBlock">广告</div>
        <p>卡利西斯星区，漫游港，国宾馆。</p>
        <p>西格尔从熟睡中醒来，他的左手完全是机械制成的。</p>
        <a href="https://www.novel543.com/auth/govip.html"><p>VIP免广告阅读在 ttread.net (稷下书院VIP站)生效</p><button>点击查看</button></a>
      </div>
    </div>
    <div class="foot-nav">
      <a href="/0217320101/8001_4.html">上一章</a>
      <a href="/0217320101/dir">目录</a>
      <a href="/0217320101/8001_6.html">下一章</a>
    </div>
  </body></html>`;
  const p = NCRCore.matchSiteProfile('https://www.novel543.com/0217320101/8001_5.html');
  assert.equal(p.id, 'novel543');
  assert.equal(p.isChapterUrl(new URL('https://www.novel543.com/0217320101/8001_5.html')), true);
  assert.equal(p.isChapterUrl(new URL('https://www.novel543.com/0217320101/dir')), false);
  assert.equal(p.isChapterUrl(new URL('https://www.novel543.com/0217320101/')), false);

  const res = NCRCore.extractChapterData(
    parseHtml(n543Html),
    'https://www.novel543.com/0217320101/8001_5.html',
    p,
    false
  );
  assert.ok(res);
  assert.equal(res.bookTitle, '戰錘，行商浪人筆記');
  assert.equal(res.chapterTitle, '第一章 行商浪人');
  assert.deepEqual(
    res.blocks.map((b) => b.text),
    ['卡利西斯星区，漫游港，国宾馆。', '西格尔从熟睡中醒来，他的左手完全是机械制成的。']
  );
  assert.equal(res.prevUrl, 'https://www.novel543.com/0217320101/8001_4.html');
  assert.equal(res.catalogUrl, 'https://www.novel543.com/0217320101/dir');
  assert.equal(res.nextUrl, 'https://www.novel543.com/0217320101/8001_6.html');
  assert.equal(res.disableSpaSwap, false);
}

// 14. Cloudflare 验证参数与 Google 锚点 URL 规范化（防止分身章节乱序）
{
  const dirty =
    'https://m.99csw.com/book/11078/399334.html?__cf_chl_rt_tk=abc123&__cf_chl_f_tk=xyz#google_vignette';
  const clean = NCRCore.canonicalizeChapterUrl(dirty);
  assert.equal(clean, 'https://m.99csw.com/book/11078/399334.html');
  assert.equal(
    NCRCore.canonicalizeChapterUrl('https://example.com/read?id=42&__cf_chl_tk=zzz'),
    'https://example.com/read?id=42'
  );
}

console.log('ALL 14 TEST SUITES PASSED!');
