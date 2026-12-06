// ==UserScript==
// @name         小说净读器 (Novel Clean Reader)
// @namespace    https://github.com/novel-clean-reader
// @version      1.4.18
// @description  专为 iPhone Safari 打造的小说网站去广告与护眼重排版脚本，支持后台静默预读下一章与无刷新翻页（内置 69书吧、全本小说网、99藏书网、笔趣阁、枫之羁绊、稷下书院 rules 及通用正文兜底）
// @author       NovelReader
// @match        *://*.69shuba.com/*
// @match        *://*.69shuba.cx/*
// @match        *://*.69yuedu.net/*
// @match        *://*.69shu.com/*
// @match        *://*.quanben.io/*
// @match        *://*.99csw.com/*
// @match        *://*.biquge.tw/*
// @match        *://biquge.tw/*
// @match        *://*.fengmr.com/*
// @match        *://*.novel543.com/*
// @match        *://novel543.com/*
// @run-at       document-end
// @inject-into  content
// @noframes
// @grant        GM.xmlHttpRequest
// @grant        GM_xmlhttpRequest
// @connect      100.73.31.5
// @connect      *
// ==/UserScript==

(function (globalScope) {
  'use strict';

  // =========================================================================
  // 1. 常量与默认配置
  // =========================================================================

  const STORAGE_KEYS = {
    SETTINGS: 'ncr_settings_v1',
    HISTORY: 'ncr_history_v1',
    SITE_DISABLED: 'ncr_site_disabled_v1',
    AUTO_SYNC_BOOKS: 'ncr_auto_sync_books_v1',
  };

  const DEFAULT_SETTINGS = {
    theme: 'paper', // paper | green | light | oled
    fontSize: 19,
    lineHeight: 1.85,
    paragraphGap: 0.95,
    paddingX: 20,
    indent: true,
    fontFamily: 'sans', // sans | serif | kai
    tapToPage: true,
    prefetchNext: true,
    vpsUrl: 'http://100.73.31.5:8090',
    syncIncludeText: true,
    defaultAutoSync: false,
    autoCacheAheadCount: -1, // -1 表示全部囤完，0 表示仅存已读，正数表示向后囤 N 章
  };

  const THEMES = {
    paper: {
      name: '羊皮纸',
      bg: '#f6f1e7',
      text: '#2b241d',
      muted: '#7c6f5e',
      barBg: 'rgba(240, 232, 217, 0.96)',
      cardBg: '#efe7d8',
      border: 'rgba(90, 72, 48, 0.14)',
      accent: '#9a5b13',
      btnBg: '#e8decb',
    },
    green: {
      name: '豆沙绿',
      bg: '#cce8cf',
      text: '#1e3322',
      muted: '#4d6b53',
      barBg: 'rgba(193, 226, 197, 0.96)',
      cardBg: '#bfe0c3',
      border: 'rgba(30, 51, 34, 0.14)',
      accent: '#1b6b3a',
      btnBg: '#b5dbb9',
    },
    light: {
      name: '纯净白',
      bg: '#ffffff',
      text: '#1c1c1e',
      muted: '#6e6e73',
      barBg: 'rgba(247, 247, 249, 0.96)',
      cardBg: '#f2f2f7',
      border: 'rgba(0, 0, 0, 0.1)',
      accent: '#0066cc',
      btnBg: '#ebebf0',
    },
    oled: {
      name: 'OLED 黑',
      bg: '#000000',
      text: '#b8b8be',
      muted: '#73737a',
      barBg: 'rgba(20, 20, 22, 0.96)',
      cardBg: '#161618',
      border: 'rgba(255, 255, 255, 0.12)',
      accent: '#5ea1ff',
      btnBg: '#222226',
    },
  };

  const FONT_FAMILIES = {
    sans: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
    serif: '"Songti SC", "Noto Serif CJK SC", "Source Han Serif SC", "SimSun", Georgia, serif',
    kai: '"Kaiti SC", "STKaiti", "KaiTi", "BiauKai", serif',
  };

  // 常见全站通用去噪正则（广告/求票/防盗提醒）
  const GLOBAL_NOISE_PATTERNS = [
    /^\s*\(本章完\)\s*$/i,
    /^\s*（本章完）\s*$/i,
    /^\s*本章未完[，,]?.*?(下一页|继续阅读)/,
    /^\s*请记住本书首发域名/,
    /^\s*手机版阅读网址[:：]?/,
    /^\s*天才一秒记住/,
    /^\s*求推荐票|求月票|求收藏|求订阅/,
    /^\s*PS\d*[:：].{0,80}(推荐|月票|收藏|打赏|订阅)/i,
    /^\s*感谢.{0,30}(打赏|月票|推荐票)/,
    /^\s*最新章节.*?(第一时间|更新最快|免费阅读)/,
    /^\s*下载.*?APP.*?免费/i,
  ];

  // =========================================================================
  // 2. 站点规则配置 (Site Profiles)
  // =========================================================================

  const SITE_PROFILES = [
    {
      id: '69shuba',
      name: '69书吧',
      hosts: ['69shuba.com', '69shuba.cx', '69yuedu.net', '69shu.com'],
      isChapterUrl(urlObj) {
        return /\/txt\/\d+\/\d+/i.test(urlObj.pathname);
      },
      titleSelectors: ['.txtnav h1.hide720', '.txtnav h1', 'h1'],
      bookTitleSelectors: [
        '.bread a[href*="/book/"]',
        '.txtinfo a[href*="/book/"]',
        'meta[property="og:novel:book_name"]',
      ],
      contentSelectors: ['.txtnav'],
      removeInsideContent: [
        'h1',
        '.txtinfo',
        '#txtright',
        '.bottom-ad',
        '.adsbox',
        '.page1',
        '.contentadv',
        '.ad',
        '.ads',
        '[class^="ad-"]',
        '[class*="-ad"]',
        '[id^="ad"]',
        'script',
        'style',
        'ins',
        'iframe',
      ],
      navSelectors: {
        prev: ['.page1 a', '.pagebox a', 'a'],
        catalog: ['.page1 a', '.pagebox a', '.bread a[href*="/book/"]', 'a'],
        next: ['.page1 a', '.pagebox a', 'a'],
      },
      nonChapterAdSelectors: [
        '#infoad',
        '.adsbox',
        '.bottom-ad',
        'div[id*="ad"]',
        'iframe',
      ],
      noisePatterns: [
        /69书吧|www\.69shuba/i,
        /^\s*\d{4}-\d{2}-\d{2}\s*作者[:：]/,
      ],
      preserveImages: false,
      disableSpaSwap: false,
      defaultCharset: 'gb18030',
    },
    {
      id: 'quanben',
      name: '全本小说网',
      hosts: ['quanben.io'],
      isChapterUrl(urlObj) {
        return /^\/(?:amp\/)?n\/[^/]+\/\d+\.html$/i.test(urlObj.pathname);
      },
      titleSelectors: ['h1.headline', '.headline', 'h1'],
      bookTitleSelectors: ['.name', '.breadcrumb a[href*="/n/"]'],
      contentSelectors: ['#content', '.articlebody #content', '.articlebody'],
      removeInsideContent: [
        '#ad',
        '.ads',
        '.ads_auto',
        '.left_ad',
        '.right_ad',
        'script',
        'style',
        'ins',
        'iframe',
      ],
      navSelectors: {
        prev: ['.list_page a[rel="prev"]', '.list_page a'],
        catalog: ['.list_page a[rel="contents"]', '.list_page a', '.breadcrumb a[href*="/n/"]'],
        next: ['.list_page a[rel="next"]', '.list_page a'],
      },
      nonChapterAdSelectors: ['.ads', '.ads_auto', '.left_ad', '.right_ad', '#ad', 'iframe'],
      noisePatterns: [/quanben\.io|全本小说网/i],
      preserveImages: false,
      disableSpaSwap: false,
      defaultCharset: 'utf-8',
    },
    {
      id: '99csw',
      name: '九九藏书网',
      hosts: ['99csw.com'],
      isChapterUrl(urlObj) {
        return /\/book\/\d+\/\d+\.htm/i.test(urlObj.pathname);
      },
      titleSelectors: ['#content h2', '.chapter h2', '#title h2', 'h2'],
      bookTitleSelectors: [
        'a[href*="/book/"][href$="/"]',
        'a[href*="/book/"][href$="index.htm"]',
        'a[href*="/book/"][href$="index.html"]',
        '#title a:last-of-type',
        '.bread a:last-of-type',
        'meta[property="og:novel:book_name"]',
        '#title a',
        '.bread a',
        'h1',
      ],
      contentSelectors: ['#content'],
      removeInsideContent: [
        'h2',
        '.chapter',
        '.ad',
        '.ads',
        '.notetext',
        'a.floatpage',
        'tt',
        'bdo',
        'figure',
        'code',
        'abbr',
        'samp',
        'kbd',
        'var',
        'script',
        'style',
        'ins',
        'iframe',
        '[style*="display:none"]',
        '[style*="display: none"]',
      ],
      navSelectors: {
        prev: ['.page a', '#page a', 'a'],
        catalog: ['.page a', '#page a', 'a[href$="/"]', 'a'],
        next: ['.page a', '#page a', 'a'],
      },
      nonChapterAdSelectors: ['.ad', '.ads', 'ins.adsbygoogle', '.adsbygoogle', '.google-auto-placed', 'iframe'],
      noisePatterns: [
        /^\s*(?:https?:\/\/)?(?:www\.|m\.)?(?:99csw|99lib)[^\n]{0,40}$/i,
        /^\s*[九9][*•.\s]*[九9][*•.\s]*藏[*•.\s]*书[^\n]{0,30}$/,
      ],
      preserveImages: false,
      // 99csw 通过页面内嵌脚本对 meta[name="client"] 执行 DOM 重排，
      // 后台 fetch 无法安全执行原站混淆重排脚本，因此翻页直接触发原生导航保证段落绝对正序。
      disableSpaSwap: true,
      defaultCharset: 'utf-8',
    },
    {
      id: 'biquge',
      name: '笔趣阁',
      hosts: ['biquge.tw'],
      isChapterUrl(urlObj, doc) {
        if (
          doc &&
          !doc.querySelector(
            '#content, #chaptercontent, .showtxt, #nr, #nr1, #txt, .txt, .read-content'
          )
        ) {
          return false;
        }
        return (
          /\/book\/\d+\/\d+(?:_\d+)?\.html$/i.test(urlObj.pathname) ||
          /^\/(?!book\/|sort\/|top\/|author\/)[^/]+\/\d+(?:_\d+)?\.html$/i.test(
            urlObj.pathname
          )
        );
      },
      titleSelectors: ['.bookname h1', '.content h1', '#nr_title', '.nr_title', 'h1', 'h2'],
      bookTitleSelectors: [
        'meta[property="og:novel:book_name"]',
        '.con_top a[href*="/book/"]',
        '.con_top a:nth-of-type(2)',
        '.breadcrumb a[href*="/book/"]',
        '.bread a[href*="/book/"]',
        '.breadcrumb a:last-of-type',
      ],
      contentSelectors: [
        '#content',
        '#chaptercontent',
        '.showtxt',
        '#nr',
        '#nr1',
        '#txt',
        '.txt',
        '.read-content',
      ],
      removeInsideContent: [
        '.bottem',
        '.bottem1',
        '.bottem2',
        '.nr_page',
        '.readpage',
        '.ads',
        '.ad',
        '#ad',
        'script',
        'style',
        'ins',
        'iframe',
        'div[style*="display:none"]',
        'div[style*="display: none"]',
      ],
      navSelectors: {
        prev: ['.bottem a', '.bottem1 a', '.bottem2 a', '.page_chapter a', '.nr_page a', '.readpage a', 'table a', 'a'],
        catalog: ['.bottem a', '.bottem1 a', '.bottem2 a', '.page_chapter a', '.nr_page a', '.readpage a', 'table a', 'a'],
        next: ['.bottem a', '.bottem1 a', '.bottem2 a', '.page_chapter a', '.nr_page a', '.readpage a', 'table a', 'a'],
      },
      nonChapterAdSelectors: ['.ads', '.ad', '#ad', 'iframe'],
      noisePatterns: [/biquge\.tw|笔趣阁/i],
      preserveImages: false,
      disableSpaSwap: false,
      defaultCharset: 'utf-8',
    },
    {
      id: 'fengmr',
      name: '枫之羁绊',
      hosts: ['fengmr.com'],
      isChapterUrl(urlObj, doc) {
        if (!doc) {
          return /\/\d+\.html$|^\/[a-z0-9_-]+\.html$/i.test(urlObj.pathname);
        }
        return Boolean(
          doc.querySelector('.single-content') && doc.querySelector('h1.entry-title')
        );
      },
      titleSelectors: ['h1.entry-title', 'article h1', 'h1'],
      bookTitleSelectors: ['.meta-cat a', 'nav.bread .breadcrumb span:last-child a'],
      contentSelectors: ['.single-content'],
      removeInsideContent: [
        '.tg-pc',
        '.tg-site',
        '.betip',
        'template',
        '.sharing-box',
        '.content-empty',
        '.be-share-list',
        'script',
        'style',
        'ins',
        'iframe',
      ],
      navSelectors: {
        prev: ['nav.nav-single a[rel="prev"]', 'a[rel="prev"]'],
        catalog: ['.meta-cat a', 'nav.bread .breadcrumb span:last-child a'],
        next: ['nav.nav-single a[rel="next"]', 'a[rel="next"]'],
      },
      nonChapterAdSelectors: ['.tg-pc', '.tg-site', '.betip', 'iframe'],
      noisePatterns: [],
      preserveImages: true,
      disableSpaSwap: false,
      defaultCharset: 'utf-8',
    },
    {
      id: 'novel543',
      name: '稷下书院',
      hosts: ['novel543.com'],
      isChapterUrl(urlObj) {
        return /^\/\d+\/\d+(?:_\d+)*\.html$/i.test(urlObj.pathname);
      },
      titleSelectors: ['.chapter-content h1', 'h1'],
      bookTitleSelectors: [
        'meta[property="og:novel:book_name"]',
        'ul.nav a[href^="/"]:not([href="/"])',
        '.header .nav a[href^="/"]:not([href="/"])',
      ],
      contentSelectors: ['.chapter-content .content', '.content'],
      removeInsideContent: [
        '.adBlock',
        '.gadBlock',
        '[id^="div-onead"]',
        '[id^="div-tam-ad"]',
        'a[href*="govip"]',
        'script',
        'style',
        'ins',
        'iframe',
      ],
      navSelectors: {
        prev: ['.foot-nav a', '.read-prog-info a', 'a'],
        catalog: ['.foot-nav a', 'ul.nav a[href^="/"]:not([href="/"])', 'a'],
        next: ['.foot-nav a', '.read-prog-info a', 'a'],
      },
      nonChapterAdSelectors: [
        '.adBlock',
        '.gadBlock',
        'vmfive-ad-unit',
        'ins.adsbygoogle',
        'iframe',
      ],
      noisePatterns: [
        /VIP會員免廣告|VIP会员免广告|ttread\.net|稷下書院|稷下书院|點擊查看|点击查看/i,
      ],
      preserveImages: false,
      disableSpaSwap: false,
      defaultCharset: 'utf-8',
    },
  ];

  // =========================================================================
  // 3. 纯净解析与工具函数 (可被 Node 测试直接调用)
  // =========================================================================

  function matchSiteProfile(urlStr) {
    let urlObj;
    try {
      urlObj = new URL(urlStr);
    } catch (_) {
      return null;
    }
    const hostname = urlObj.hostname.toLowerCase();
    for (const profile of SITE_PROFILES) {
      for (const h of profile.hosts) {
        if (hostname === h || hostname.endsWith('.' + h)) {
          return profile;
        }
      }
    }
    return null;
  }

  function canonicalizeChapterUrl(urlStr) {
    const raw = String(urlStr || '').trim();
    if (!raw) return '';
    try {
      const u = new URL(raw);
      [
        '__cf_chl_rt_tk',
        '__cf_chl_f_tk',
        '__cf_chl_jschl_tk__',
        '__cf_chl_captcha_tk__',
        '__cf_chl_managed_tk__',
        '__cf_chl_tk',
      ].forEach((p) => u.searchParams.delete(p));
      if (u.hash && /^#google_vignette/i.test(u.hash)) {
        u.hash = '';
      }
      return u.href;
    } catch (_) {
      return raw.replace(/#google_vignette.*$/i, '');
    }
  }

  function resolveHref(href, baseUrl) {
    if (!href) return '';
    const trimmed = String(href).trim();
    if (
      !trimmed ||
      trimmed === '#' ||
      trimmed.startsWith('javascript:') ||
      trimmed.startsWith('mailto:')
    ) {
      return '';
    }
    try {
      return canonicalizeChapterUrl(new URL(trimmed, baseUrl).href);
    } catch (_) {
      return '';
    }
  }

  function normalizeText(str) {
    return String(str || '')
      .replace(/\u00a0/g, ' ')
      .replace(/\r\n?/g, '\n')
      .replace(/[ \t]+/g, ' ')
      .trim();
  }

  function stripLeadingIndent(str) {
    return normalizeText(str).replace(/^[\s\u3000]+/, '').replace(/[\s\u3000]+$/, '');
  }

  function isNoiseParagraph(text, extraPatterns) {
    if (!text) return true;
    for (const pat of GLOBAL_NOISE_PATTERNS) {
      if (pat.test(text)) return true;
    }
    if (Array.isArray(extraPatterns) && text.length <= 80) {
      for (const pat of extraPatterns) {
        if (pat.test(text)) return true;
      }
    }
    return false;
  }

  function isCloudflareChallenge(doc) {
    if (!doc) return false;
    const title = (doc.title || '').trim().toLowerCase();
    if (
      title === 'just a moment...' ||
      title.includes('attention required') ||
      title.includes('you have been blocked') ||
      title.includes('请稍候')
    ) {
      return true;
    }
    if (
      doc.querySelector(
        '#challenge-form, #challenge-stage, .cf-browser-verification, #turnstile-wrapper'
      )
    ) {
      return true;
    }
    return false;
  }

  function detectCharsetFromBytes(uint8, headerContentType, fallbackCharset) {
    if (headerContentType) {
      const m = /charset\s*=\s*["']?([a-zA-Z0-9_-]+)/i.exec(headerContentType);
      if (m) return normalizeCharsetName(m[1]);
    }
    const len = Math.min(uint8.length, 4096);
    let headAscii = '';
    for (let i = 0; i < len; i++) {
      const c = uint8[i];
      headAscii += c < 128 ? String.fromCharCode(c) : ' ';
    }
    const meta1 = /<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_-]+)/i.exec(headAscii);
    if (meta1) return normalizeCharsetName(meta1[1]);

    const meta2 = /content\s*=\s*["'][^"']*charset=([a-zA-Z0-9_-]+)/i.exec(headAscii);
    if (meta2) return normalizeCharsetName(meta2[1]);

    return normalizeCharsetName(fallbackCharset || 'utf-8');
  }

  function normalizeCharsetName(cs) {
    const lower = String(cs || 'utf-8').trim().toLowerCase();
    if (lower === 'gbk' || lower === 'gb2312' || lower === 'gb_2312-80' || lower === 'x-gbk') {
      return 'gb18030';
    }
    return lower;
  }

  function decodeHtmlBytes(arrayBuffer, headerContentType, fallbackCharset) {
    const bytes =
      arrayBuffer instanceof Uint8Array ? arrayBuffer : new Uint8Array(arrayBuffer);
    const charset = detectCharsetFromBytes(bytes, headerContentType, fallbackCharset);
    try {
      return new TextDecoder(charset).decode(bytes);
    } catch (_) {
      return new TextDecoder('utf-8').decode(bytes);
    }
  }

  function findFirstAttrOrText(doc, selectors) {
    if (!doc || !Array.isArray(selectors)) return '';
    for (const sel of selectors) {
      const el = doc.querySelector(sel);
      if (!el) continue;
      if (el.tagName && el.tagName.toLowerCase() === 'meta') {
        const content = (el.getAttribute('content') || '').trim();
        if (content) return content;
      } else {
        const txt = normalizeText(el.textContent);
        if (txt) return txt;
      }
    }
    return '';
  }

  function findNavUrl(doc, selectors, baseUrl, textRegex, relAttr) {
    if (!doc) return '';
    const list = Array.isArray(selectors) ? selectors : ['a'];
    for (const sel of list) {
      const links = doc.querySelectorAll(sel);
      for (const a of links) {
        const href = resolveHref(a.getAttribute('href'), baseUrl);
        if (!href) continue;
        if (relAttr && (a.getAttribute('rel') || '').toLowerCase() === relAttr) {
          return href;
        }
        const txt = normalizeText(a.textContent);
        if (textRegex && textRegex.test(txt)) {
          return href;
        }
        // 如果是明确指向目录/上一篇/下一篇的专用选择器（非泛用 'a'），允许直接匹配
        if (!textRegex && sel !== 'a') {
          return href;
        }
      }
    }
    return '';
  }

  function findGenericContentElement(doc) {
    const candidates = doc.querySelectorAll(
      '#content, .txtnav, #chaptercontent, .articlebody, .single-content, .entry-content, article, main, div'
    );
    let bestEl = null;
    let bestScore = 0;

    for (const el of candidates) {
      const idClass = ((el.id || '') + ' ' + (el.className || '')).toLowerCase();
      if (
        /(nav|header|footer|sidebar|comment|menu|bread|copyright|share|recommend|related|widget)/.test(
          idClass
        )
      ) {
        continue;
      }
      const text = normalizeText(el.textContent);
      if (text.length < 100) continue;

      const links = el.querySelectorAll('a');
      let linkTextLen = 0;
      for (const a of links) {
        linkTextLen += (a.textContent || '').length;
      }
      // 链接文字占比过高（> 35%）多为目录页或导航页，而非正文
      if (linkTextLen / Math.max(text.length, 1) > 0.35) continue;

      const chineseCount = (text.match(/[\u4e00-\u9fa5]/g) || []).length;
      const pCount = el.querySelectorAll('p, br').length;
      const score = chineseCount + pCount * 15 - linkTextLen * 2;
      if (score > bestScore) {
        bestScore = score;
        bestEl = el;
      }
    }
    return bestEl;
  }

  function extractBlocksFromContainer(container, options) {
    const preserveImages = Boolean(options && options.preserveImages);
    const noisePatterns = (options && options.noisePatterns) || [];
    const chapterTitle = (options && options.chapterTitle) || '';

    const blocks = [];
    let inlineBuffer = '';

    function flushBuffer() {
      const cleaned = stripLeadingIndent(inlineBuffer);
      inlineBuffer = '';
      if (!cleaned) return;
      if (isNoiseParagraph(cleaned, noisePatterns)) return;
      // 如果正文第一段与章节标题重复，自动跳过
      if (
        blocks.length === 0 &&
        chapterTitle &&
        (cleaned === chapterTitle ||
          cleaned.replace(/\s+/g, '') === chapterTitle.replace(/\s+/g, ''))
      ) {
        return;
      }
      blocks.push({ type: 'text', text: cleaned });
    }

    const BLOCK_TAGS = new Set([
      'p',
      'div',
      'section',
      'article',
      'blockquote',
      'h1',
      'h2',
      'h3',
      'h4',
      'h5',
      'h6',
      'li',
      'tr',
    ]);

    function walk(node) {
      if (!node) return;
      if (node.nodeType === 3) {
        // TEXT_NODE
        inlineBuffer += node.nodeValue || '';
        return;
      }
      if (node.nodeType !== 1) return; // ELEMENT_NODE

      const tag = (node.tagName || '').toLowerCase();
      if (tag === 'script' || tag === 'style' || tag === 'noscript' || tag === 'template') {
        return;
      }
      if (tag === 'br') {
        flushBuffer();
        return;
      }
      if (tag === 'img') {
        if (preserveImages) {
          flushBuffer();
          const rawSrc =
            node.getAttribute('data-src') ||
            node.getAttribute('data-original') ||
            node.getAttribute('src') ||
            '';
          const src = resolveHref(rawSrc, (options && options.baseUrl) || 'https://example.com/');
          // 跳过 1x1 占位图与 base64 gif 占位图
          if (src && !src.startsWith('data:image/gif')) {
            blocks.push({
              type: 'image',
              src,
              alt: node.getAttribute('alt') || '',
            });
          }
        }
        return;
      }

      const isBlock = BLOCK_TAGS.has(tag);
      if (isBlock) flushBuffer();

      const children = node.childNodes || [];
      for (let i = 0; i < children.length; i++) {
        walk(children[i]);
      }

      if (isBlock) flushBuffer();
    }

    walk(container);
    flushBuffer();
    return blocks;
  }

  function decodeBase64Latin1(b64) {
    const clean = String(b64 || '').trim();
    if (!clean) return '';
    if (typeof atob === 'function') {
      return atob(clean);
    }
    if (typeof Buffer !== 'undefined') {
      return Buffer.from(clean, 'base64').toString('latin1');
    }
    return '';
  }

  /**
   * 还原 99csw 基于 meta[name="client"] 的段落乱序（必须作用于尚未执行原站重排的原始 HTML DOM）。
   */
  function deScramble99cswClone(doc, clone) {
    if (!doc || !clone) return false;
    const meta = doc.querySelector('meta[name="client"]');
    const b64 = meta ? meta.getAttribute('content') : '';
    if (!b64) return false;
    let decoded = '';
    try {
      decoded = decodeBase64Latin1(b64);
    } catch (_) {
      return false;
    }
    if (!decoded) return false;
    const parts = decoded.split(/[A-Z]+%/);
    const indices = [];
    for (const part of parts) {
      if (!/^\d+$/.test(part.trim())) return false;
      indices.push(parseInt(part.trim(), 10));
    }
    if (!indices.length) return false;

    const divChildren = Array.from(clone.childNodes || []).filter(
      (n) => n && n.nodeType === 1 && String(n.tagName || '').toLowerCase() === 'div'
    );
    if (divChildren.length !== indices.length) return false;

    const ordered = new Array(indices.length);
    let j = 0;
    for (let i = 0; i < indices.length; i++) {
      const val = indices[i];
      let targetIdx;
      if (val < 3) {
        targetIdx = val;
        j += 1;
      } else {
        targetIdx = val - j;
        j += 2;
      }
      if (targetIdx < 0 || targetIdx >= indices.length || ordered[targetIdx]) {
        return false;
      }
      ordered[targetIdx] = divChildren[i];
    }

    for (const node of divChildren) {
      clone.removeChild(node);
    }
    for (const node of ordered) {
      clone.appendChild(node);
    }
    return true;
  }

  function extractChapterData(doc, urlStr, profile, forceGeneric, options) {
    if (!doc) return null;
    const cleanUrlStr = canonicalizeChapterUrl(urlStr);
    if (isCloudflareChallenge(doc)) {
      return { cfBlocked: true, url: cleanUrlStr };
    }

    const activeProfile = profile || matchSiteProfile(cleanUrlStr);
    let isKnownChapterUrl = false;
    if (activeProfile && typeof activeProfile.isChapterUrl === 'function') {
      try {
        isKnownChapterUrl = Boolean(activeProfile.isChapterUrl(new URL(cleanUrlStr)));
      } catch (_) {}
    }
    let contentEl = null;
    let matchedByProfileSelector = false;

    if (activeProfile && Array.isArray(activeProfile.contentSelectors)) {
      const minRawLen = isKnownChapterUrl ? 4 : 30;
      for (const sel of activeProfile.contentSelectors) {
        const el = doc.querySelector(sel);
        if (el && normalizeText(el.textContent).length > minRawLen) {
          contentEl = el;
          matchedByProfileSelector = true;
          break;
        }
      }
    }

    if (!contentEl && (forceGeneric || !activeProfile)) {
      contentEl = findGenericContentElement(doc);
    }

    if (!contentEl) return null;

    // 克隆正文容器后再剔除广告与冗余节点，确保不破坏原页面 DOM
    const clone = contentEl.cloneNode(true);
    const removeSelectors =
      (activeProfile && activeProfile.removeInsideContent) || ['script', 'style', 'ins', 'iframe'];

    for (const sel of removeSelectors) {
      const garbage = clone.querySelectorAll(sel);
      for (const g of garbage) {
        if (g.parentNode) g.parentNode.removeChild(g);
      }
    }

    const hasMetaClient = Boolean(doc.querySelector('meta[name="client"]'));
    let descrambled99 = false;
    if (
      activeProfile &&
      activeProfile.id === '99csw' &&
      hasMetaClient &&
      options &&
      options.allowDeScramble99csw
    ) {
      descrambled99 = deScramble99cswClone(doc, clone);
    }

    let chapterTitle = activeProfile
      ? findFirstAttrOrText(doc, activeProfile.titleSelectors)
      : findFirstAttrOrText(doc, ['h1', '.headline', '.bookname h1', 'h2']);

    const isBadBookTitle = (cand) => {
      const t = String(cand || '').replace(/^《|》$/g, '').trim();
      if (!t) return true;
      if (activeProfile && activeProfile.name && t === activeProfile.name) return true;
      return /^(首页|主页|返回首页|目录|目錄|章节目录|章節目錄|返回目录|返回目錄|书页|書頁|书架|加入书架|加入書架|书签|書籤|简介|簡介|上一页|上一頁|下一页|下一頁|上一章|下一章|上一篇|下一篇|手机版|手機版|九九藏书|九九藏书网|笔趣阁|69书吧|全本小说网|枫之羁绊|稷下书院|稷下書院)$/.test(
        t
      );
    };

    if (!chapterTitle) {
      const titleParts = normalizeText(doc.title || '')
        .split(/[-_|_]/)
        .map((s) => s.replace(/^《|》$/g, '').trim())
        .filter((s) => s && !isBadBookTitle(s));
      // m.99csw.com 页面标题格式常为「书名_章节名_作者_九九藏书网_手机版」，第 2 段才是章节名
      if (
        activeProfile &&
        activeProfile.id === '99csw' &&
        titleParts.length >= 3
      ) {
        chapterTitle = titleParts[1];
      } else {
        chapterTitle = titleParts[0] || '';
      }
    }

    let bookTitle = '';
    if (activeProfile && Array.isArray(activeProfile.bookTitleSelectors)) {
      for (const sel of activeProfile.bookTitleSelectors) {
        const els = doc.querySelectorAll(sel);
        for (const el of els) {
          const val =
            el.tagName && el.tagName.toLowerCase() === 'meta'
              ? (el.getAttribute('content') || '').trim()
              : normalizeText(el.textContent);
          const cleanedVal = val.replace(/^《|》$/g, '').trim();
          if (!isBadBookTitle(cleanedVal)) {
            bookTitle = cleanedVal;
            break;
          }
        }
        if (bookTitle) break;
      }
    }
    if (!bookTitle && activeProfile && activeProfile.id === 'novel543') {
      const descMeta = doc.querySelector('meta[name="description"]');
      const descContent = descMeta ? descMeta.getAttribute('content') || '' : '';
      const firstDesc = descContent.split(',')[0].replace(/^《|》$/g, '').trim();
      if (!isBadBookTitle(firstDesc)) {
        bookTitle = firstDesc;
      } else {
        const kwMeta = doc.querySelector('meta[name="keywords"]');
        const kwContent = kwMeta ? kwMeta.getAttribute('content') || '' : '';
        const firstKw = kwContent
          .split(',')[0]
          .replace(/官方首[發发].*$/, '')
          .replace(/^《|》$/g, '')
          .trim();
        if (!isBadBookTitle(firstKw)) {
          bookTitle = firstKw;
        }
      }
    }
    if (!bookTitle && doc.title) {
      const titleParts = normalizeText(doc.title)
        .split(/[-_|_]/)
        .map((s) => s.replace(/^《|》$/g, '').trim())
        .filter((s) => s && !isBadBookTitle(s));
      const matchedPart = titleParts.find((s) => s !== chapterTitle);
      if (matchedPart) bookTitle = matchedPart;
    }
    if (bookTitle && chapterTitle === bookTitle && doc.title) {
      const chParts = normalizeText(doc.title)
        .split(/[-_|_]/)
        .map((s) => s.replace(/^《|》$/g, '').trim())
        .filter((s) => s && !isBadBookTitle(s) && s !== bookTitle);
      if (chParts.length > 0) chapterTitle = chParts[0];
    }

    const blocks = extractBlocksFromContainer(clone, {
      preserveImages: Boolean(activeProfile && activeProfile.preserveImages),
      noisePatterns: (activeProfile && activeProfile.noisePatterns) || [],
      chapterTitle,
      baseUrl: cleanUrlStr,
    });

    const nav = activeProfile ? activeProfile.navSelectors : {};
    const prevUrlRaw = findNavUrl(
      doc,
      nav.prev || ['a[rel="prev"]', 'a'],
      cleanUrlStr,
      /上一章|上一页|上一篇/,
      'prev'
    );
    let catalogUrl = findNavUrl(
      doc,
      nav.catalog || ['a[rel="contents"]', 'a'],
      cleanUrlStr,
      activeProfile && activeProfile.id === 'fengmr'
        ? null
        : /目录|目錄|章节目录|章節目錄|返回目录|返回目錄|章节列表|章節列表|书页|書頁/,
      'contents'
    );
    if (!catalogUrl && activeProfile && activeProfile.id === '99csw') {
      const mCat = /^(https?:\/\/[^/]+\/book\/\d+\/)/i.exec(cleanUrlStr);
      if (mCat) catalogUrl = mCat[1];
    }
    if (!catalogUrl && activeProfile && activeProfile.id === 'novel543') {
      const m543 = /^(https?:\/\/[^/]+\/\d+\/)/i.exec(cleanUrlStr);
      if (m543) catalogUrl = m543[1] + 'dir';
    }
    const nextUrlRaw = findNavUrl(
      doc,
      nav.next || ['a[rel="next"]', 'a'],
      cleanUrlStr,
      /下一章|下一页|下一篇/,
      'next'
    );
    function isNavChapterCandidate(targetUrl, catalogUrl) {
      if (!targetUrl || targetUrl === catalogUrl) return false;
      if (!activeProfile || activeProfile.id === 'fengmr') return true;
      try {
        return Boolean(activeProfile.isChapterUrl(new URL(targetUrl)));
      } catch (_) {
        return false;
      }
    }

    const prevUrl = isNavChapterCandidate(prevUrlRaw, catalogUrl) ? prevUrlRaw : '';
    const nextUrl = isNavChapterCandidate(nextUrlRaw, catalogUrl) ? nextUrlRaw : '';

    let totalTextLen = blocks.reduce(
      (sum, b) => sum + (b.type === 'text' ? b.text.length : 0),
      0
    );
    const hasImages = blocks.some((b) => b.type === 'image');
    // 已知站点明确章节页（如“月底请假条：请假一天。”）即使正文不足 20 字也应保留，防止阻断后续囤章链路
    if (
      matchedByProfileSelector &&
      isKnownChapterUrl &&
      !hasImages &&
      totalTextLen === 0 &&
      (nextUrl || prevUrl)
    ) {
      blocks.push({ type: 'text', text: chapterTitle || '（本章暂无正文内容）' });
      totalTextLen = blocks[0].text.length;
    }
    const minContentLen = matchedByProfileSelector && isKnownChapterUrl ? 1 : 20;
    if (totalTextLen < minContentLen && !hasImages) {
      return null;
    }

    return {
      cfBlocked: false,
      url: cleanUrlStr,
      siteId: activeProfile ? activeProfile.id : 'generic',
      siteName: activeProfile ? activeProfile.name : '通用净读',
      bookTitle,
      chapterTitle: chapterTitle || '正文阅读',
      blocks,
      prevUrl,
      catalogUrl,
      nextUrl,
      disableSpaSwap: Boolean(
        activeProfile && activeProfile.disableSpaSwap && hasMetaClient && !descrambled99
      ),
    };
  }

  const RETRY_DELAY_MS = 3000;
  const RETRY_MAX = 3;

  /**
   * 可中断的等待函数，用于重试间隔期间响应取消信号。
   */
  async function sleepWithAbort(ms, shouldAbort) {
    const step = Math.min(250, Math.max(10, ms));
    let elapsed = 0;
    while (elapsed < ms) {
      if (shouldAbort && shouldAbort()) return false;
      const wait = Math.min(step, ms - elapsed);
      await new Promise((r) => setTimeout(r, wait));
      elapsed += wait;
    }
    return !(shouldAbort && shouldAbort());
  }

  /**
   * 失败重试执行器：默认失败后每隔 3 秒重试 1 次，最多重试 3 次（共 4 次尝试）。
   */
  async function runWithRetry(fn, opts) {
    const maxRetries =
      opts && typeof opts.maxRetries === 'number' ? opts.maxRetries : RETRY_MAX;
    const delayMs =
      opts && typeof opts.delayMs === 'number' ? opts.delayMs : RETRY_DELAY_MS;
    const shouldAbort = opts && opts.shouldAbort;
    const isRetryable = (opts && opts.isRetryable) || (() => true);
    let lastErr = null;

    for (let attempt = 0; attempt <= maxRetries; attempt++) {
      if (shouldAbort && shouldAbort()) {
        const abortErr = new Error('ABORTED');
        abortErr.aborted = true;
        throw abortErr;
      }
      try {
        const result = await fn(attempt);
        if (
          opts &&
          typeof opts.validateResult === 'function' &&
          !opts.validateResult(result)
        ) {
          const invalidErr = new Error('INVALID_RESULT');
          invalidErr.result = result;
          throw invalidErr;
        }
        return result;
      } catch (err) {
        lastErr = err;
        if (err && err.aborted) throw err;
        if (attempt >= maxRetries || !isRetryable(err)) {
          throw err;
        }
        if (opts && typeof opts.onRetry === 'function') {
          opts.onRetry(attempt + 1, maxRetries, err);
        }
        const canContinue = await sleepWithAbort(delayMs, shouldAbort);
        if (!canContinue) {
          const abortErr = new Error('ABORTED');
          abortErr.aborted = true;
          throw abortErr;
        }
      }
    }
    throw lastErr;
  }

  // =========================================================================
  // 4. 浏览器阅读器 UI 与交互控制器 (仅在浏览器环境运行)
  // =========================================================================

  function bootBrowserReader() {
    const doc = globalScope.document;
    const win = globalScope.window;
    if (!doc || !win) return;

    // 防重复注入
    if (doc.documentElement.dataset.ncrInitialized === '1') return;
    doc.documentElement.dataset.ncrInitialized = '1';

    // Cloudflare 验证页绝不接管，交由用户原生通过
    if (isCloudflareChallenge(doc)) return;

    const currentUrl = win.location.href;
    let urlObj;
    try {
      urlObj = new URL(currentUrl);
    } catch (_) {
      return;
    }

    const profile = matchSiteProfile(currentUrl);

    // 存储工具
    function loadSettings() {
      try {
        const raw = win.localStorage.getItem(STORAGE_KEYS.SETTINGS);
        return Object.assign({}, DEFAULT_SETTINGS, raw ? JSON.parse(raw) : {});
      } catch (_) {
        return Object.assign({}, DEFAULT_SETTINGS);
      }
    }

    function saveSettings(s) {
      try {
        win.localStorage.setItem(STORAGE_KEYS.SETTINGS, JSON.stringify(s));
      } catch (_) {}
    }

    function loadHistory() {
      try {
        const raw = win.localStorage.getItem(STORAGE_KEYS.HISTORY);
        const list = raw ? JSON.parse(raw) : [];
        return Array.isArray(list) ? list : [];
      } catch (_) {
        return [];
      }
    }

    function saveToHistory(chapter) {
      if (!chapter || !chapter.url) return;
      try {
        const list = loadHistory();
        const key = chapter.catalogUrl || chapter.bookTitle || chapter.url;
        const filtered = list.filter(
          (item) => item.key !== key && item.url !== chapter.url
        );
        filtered.unshift({
          key,
          siteName: chapter.siteName,
          bookTitle: chapter.bookTitle || chapter.siteName,
          chapterTitle: chapter.chapterTitle,
          url: chapter.url,
          updatedAt: Date.now(),
        });
        win.localStorage.setItem(
          STORAGE_KEYS.HISTORY,
          JSON.stringify(filtered.slice(0, 15))
        );
      } catch (_) {}
    }

    function isAutoDisabledForHost() {
      try {
        const raw = win.localStorage.getItem(STORAGE_KEYS.SITE_DISABLED);
        const map = raw ? JSON.parse(raw) : {};
        return Boolean(map && map[urlObj.hostname]);
      } catch (_) {
        return false;
      }
    }

    function setAutoDisabledForHost(disabled) {
      try {
        const raw = win.localStorage.getItem(STORAGE_KEYS.SITE_DISABLED);
        const map = (raw ? JSON.parse(raw) : {}) || {};
        if (disabled) {
          map[urlObj.hostname] = true;
        } else {
          delete map[urlObj.hostname];
        }
        win.localStorage.setItem(STORAGE_KEYS.SITE_DISABLED, JSON.stringify(map));
      } catch (_) {}
    }

    function getBookKey(chapter) {
      if (!chapter) return '';
      if (chapter.catalogUrl) return chapter.catalogUrl;
      return (
        urlObj.hostname +
        '::' +
        (chapter.bookTitle || chapter.siteName || chapter.url)
      );
    }

    function loadAutoSyncBooksMap() {
      try {
        const raw = win.localStorage.getItem(STORAGE_KEYS.AUTO_SYNC_BOOKS);
        const map = raw ? JSON.parse(raw) : {};
        return map && typeof map === 'object' ? map : {};
      } catch (_) {
        return {};
      }
    }

    function isAutoSyncForBook(chapter) {
      const key = getBookKey(chapter);
      if (!key) return false;
      const map = loadAutoSyncBooksMap();
      if (typeof map[key] === 'boolean') return map[key];
      return Boolean(settings.defaultAutoSync);
    }

    function setAutoSyncForBook(chapter, enabled) {
      const key = getBookKey(chapter);
      if (!key) return;
      try {
        const map = loadAutoSyncBooksMap();
        map[key] = Boolean(enabled);
        win.localStorage.setItem(STORAGE_KEYS.AUTO_SYNC_BOOKS, JSON.stringify(map));
      } catch (_) {}
    }

    // 非章节页仅做轻量广告清理 + 显示悬浮入口
    function cleanNonChapterAds() {
      if (!profile || !Array.isArray(profile.nonChapterAdSelectors)) return;
      for (const sel of profile.nonChapterAdSelectors) {
        doc.querySelectorAll(sel).forEach((el) => {
          el.style.setProperty('display', 'none', 'important');
        });
      }
    }

    // 状态变量
    const initialPageUrl = currentUrl;
    const settings = loadSettings();
    const chapterCache = new Map();
    const syncedUrlsThisSession = new Set();
    let autoSyncHttpBlockedNotified = false;
    let nextCrawlJobId = 1;
    const bookCachedCountMap = new Map();
    let crawlJob = {
      id: 0,
      active: false,
      abort: false,
      bookKey: '',
      done: 0,
      total: 0,
      statusNote: '',
    };
    let currentChapter = null;
    let isReaderActive = false;
    let barsVisible = false;
    let settingsOpen = false;
    let historyOpen = false;
    let originalViewportContent = null;
    let originalThemeColor = null;
    let originalHtmlCssText = null;
    let originalBodyCssText = null;
    const hiddenOriginals = new WeakMap();
    let hiddenElementsList = [];
    let bodyObserver = null;
    let barsOpenedScrollY = 0;
    let readerHost = null;
    let shadowRoot = null;
    let floatingPill = null;
    let toastTimer = null;

    // 确保 viewport 支持 iPhone 安全区
    function applySafeViewport(enable) {
      let vp = doc.querySelector('meta[name="viewport"]');
      if (enable) {
        if (!vp) {
          vp = doc.createElement('meta');
          vp.name = 'viewport';
          vp.content = 'width=device-width, initial-scale=1, viewport-fit=cover';
          doc.head && doc.head.appendChild(vp);
        } else {
          if (originalViewportContent === null) {
            originalViewportContent = vp.getAttribute('content') || '';
          }
          if (!/viewport-fit\s*=\s*cover/i.test(originalViewportContent)) {
            vp.setAttribute(
              'content',
              (originalViewportContent ? originalViewportContent + ', ' : '') +
                'viewport-fit=cover'
            );
          }
        }
      } else if (vp && originalViewportContent !== null) {
        vp.setAttribute('content', originalViewportContent);
      }
    }

    function applyThemeChrome(bgColor, enable) {
      let tc = doc.querySelector('meta[name="theme-color"]');
      if (enable) {
        if (originalThemeColor === null) {
          originalThemeColor = tc ? (tc.getAttribute('content') || '') : '';
        }
        if (!tc) {
          tc = doc.createElement('meta');
          tc.name = 'theme-color';
          doc.head && doc.head.appendChild(tc);
        }
        tc.setAttribute('content', bgColor);
      } else {
        if (tc && originalThemeColor !== null) {
          if (originalThemeColor) tc.setAttribute('content', originalThemeColor);
          else tc.removeAttribute('content');
        }
      }
      setRootScrollActive(enable, bgColor);
    }

    function hideOriginalBodyNode(el) {
      if (!el || el.nodeType !== 1) return;
      if (el === readerHost || el === floatingPill) return;
      const tag = (el.tagName || '').toLowerCase();
      if (tag === 'script' || tag === 'style' || tag === 'link' || tag === 'meta' || tag === 'form') {
        return;
      }
      if (!hiddenOriginals.has(el)) {
        hiddenOriginals.set(el, {
          display: el.style.getPropertyValue('display'),
          priority: el.style.getPropertyPriority('display'),
        });
        hiddenElementsList.push(el);
      }
      el.style.setProperty('display', 'none', 'important');
    }

    function hideOriginalRootNode(el) {
      if (!el || el.nodeType !== 1) return;
      if (el === readerHost || el === floatingPill) return;
      const tag = (el.tagName || '').toLowerCase();
      if (tag === 'head' || tag === 'body') return;
      hideOriginalBodyNode(el);
    }

    function setHostHideStyle(enable) {
      const styleId = 'ncr-host-hide-style';
      let st = doc.getElementById(styleId);
      if (enable) {
        if (!st) {
          st = doc.createElement('style');
          st.id = styleId;
          st.textContent = [
            'html, body { padding: 0 !important; margin: 0 !important; }',
            'html > *:not(head):not(body):not(#ncr-reader-host):not(#ncr-floating-pill),',
            'body > *:not(#ncr-reader-host):not(#ncr-floating-pill):not(script):not(style):not(link):not(meta):not(form),',
            'ins.adsbygoogle, .adsbygoogle, .google-auto-placed,',
            'iframe[id^="aswift_"], iframe[id^="google_ads_iframe"] {',
            '  display: none !important; visibility: hidden !important; opacity: 0 !important;',
            '  pointer-events: none !important; width: 0 !important; height: 0 !important; max-height: 0 !important; overflow: hidden !important;',
            '}',
          ].join('\n');
          (doc.head || doc.documentElement).appendChild(st);
        }
      } else if (st && st.parentNode) {
        st.parentNode.removeChild(st);
      }
    }

    function setRootScrollActive(enable, bgColor) {
      const rootEl = doc.documentElement;
      const bodyEl = doc.body;
      setHostHideStyle(enable);
      if (enable) {
        if (originalHtmlCssText === null) {
          originalHtmlCssText = rootEl.style.cssText || '';
        }
        if (bodyEl && originalBodyCssText === null) {
          originalBodyCssText = bodyEl.style.cssText || '';
        }

        // 让 Safari 主页面（window）负责滚动，从而在向上滑阅读时触发原生工具栏自动收起
        rootEl.style.setProperty('margin', '0', 'important');
        rootEl.style.setProperty('padding', '0', 'important');
        rootEl.style.setProperty('max-width', 'none', 'important');
        rootEl.style.setProperty('width', '100%', 'important');
        rootEl.style.setProperty('height', 'auto', 'important');
        rootEl.style.setProperty('min-height', '100vh', 'important');
        rootEl.style.setProperty('overflow', 'visible', 'important');
        rootEl.style.setProperty('background-color', bgColor, 'important');
        rootEl.style.setProperty('background-image', 'none', 'important');

        Array.from(rootEl.children).forEach(hideOriginalRootNode);

        if (bodyEl) {
          bodyEl.style.setProperty('margin', '0', 'important');
          bodyEl.style.setProperty('padding', '0', 'important');
          bodyEl.style.setProperty('max-width', 'none', 'important');
          bodyEl.style.setProperty('width', '100%', 'important');
          bodyEl.style.setProperty('min-width', '0', 'important');
          bodyEl.style.setProperty('height', 'auto', 'important');
          bodyEl.style.setProperty('min-height', '100vh', 'important');
          bodyEl.style.setProperty('overflow', 'visible', 'important');
          bodyEl.style.setProperty('position', 'static', 'important');
          bodyEl.style.setProperty('text-align', 'left', 'important');
          bodyEl.style.setProperty('background-color', bgColor, 'important');
          bodyEl.style.setProperty('background-image', 'none', 'important');

          Array.from(bodyEl.children).forEach(hideOriginalBodyNode);
        }
        if (!bodyObserver && typeof win.MutationObserver === 'function') {
          bodyObserver = new win.MutationObserver((mutations) => {
            if (!isReaderActive) return;
            for (const m of mutations) {
              if (m.target === rootEl) {
                for (const node of m.addedNodes) hideOriginalRootNode(node);
              } else if (bodyEl && m.target === bodyEl) {
                for (const node of m.addedNodes) hideOriginalBodyNode(node);
              }
            }
          });
          bodyObserver.observe(rootEl, { childList: true });
          if (bodyEl) {
            bodyObserver.observe(bodyEl, { childList: true });
          }
        }
      } else {
        if (bodyObserver) {
          bodyObserver.disconnect();
          bodyObserver = null;
        }
        for (const el of hiddenElementsList) {
          const prev = hiddenOriginals.get(el);
          if (prev) {
            if (prev.display) el.style.setProperty('display', prev.display, prev.priority || '');
            else el.style.removeProperty('display');
            hiddenOriginals.delete(el);
          }
        }
        hiddenElementsList = [];
        if (originalHtmlCssText !== null) {
          rootEl.style.cssText = originalHtmlCssText;
          originalHtmlCssText = null;
        }
        if (bodyEl && originalBodyCssText !== null) {
          bodyEl.style.cssText = originalBodyCssText;
          originalBodyCssText = null;
        }
      }
    }

    function createShadowUI() {
      if (readerHost) return;
      readerHost = doc.createElement('div');
      readerHost.id = 'ncr-reader-host';
      readerHost.style.cssText =
        'all:initial;display:none;width:100%;min-height:100vh;';
      shadowRoot = readerHost.attachShadow({ mode: 'open' });

      const styleEl = doc.createElement('style');
      styleEl.id = 'ncr-style';
      shadowRoot.appendChild(styleEl);

      const container = doc.createElement('div');
      container.id = 'ncr-root';
      container.innerHTML = `
        <div class="ncr-scroll" id="ncr-scroll">
          <main class="ncr-article" id="ncr-article">
            <div class="ncr-book-meta-row">
              <div class="ncr-book-meta" id="ncr-book-meta"></div>
              <button type="button" class="ncr-autosync-pill" id="ncr-book-autosync-btn" data-action="toggle-book-autosync">自动存: 关</button>
            </div>
            <h1 class="ncr-title" id="ncr-title"></h1>
            <div class="ncr-body" id="ncr-body"></div>
            <div class="ncr-tail-spacer" id="ncr-tail-spacer"></div>
            <div class="ncr-inline-nav" id="ncr-inline-nav">
              <button type="button" class="ncr-inline-btn" data-action="prev">上一章</button>
              <button type="button" class="ncr-inline-btn" data-action="catalog">目录</button>
              <button type="button" class="ncr-inline-btn ncr-primary" data-action="next">下一章</button>
            </div>
          </main>
        </div>

        <header class="ncr-topbar" id="ncr-topbar">
          <button type="button" class="ncr-bar-btn" data-action="exit">回原网页</button>
          <div class="ncr-topbar-title" id="ncr-topbar-title"></div>
          <div class="ncr-topbar-right">
            <button type="button" class="ncr-bar-btn" data-action="sync-vps">存书架</button>
            <button type="button" class="ncr-bar-btn" data-action="toggle-history">书架</button>
            <button type="button" class="ncr-bar-btn" data-action="toggle-settings">设置</button>
          </div>
        </header>

        <footer class="ncr-bottombar" id="ncr-bottombar">
          <button type="button" class="ncr-nav-btn" data-action="prev">上一章</button>
          <button type="button" class="ncr-nav-btn" data-action="catalog">目录</button>
          <button type="button" class="ncr-nav-btn ncr-primary" data-action="next">下一章</button>
        </footer>

        <div class="ncr-sheet-backdrop" id="ncr-sheet-backdrop"></div>

        <section class="ncr-sheet" id="ncr-settings-sheet" aria-label="阅读设置">
          <div class="ncr-sheet-head">
            <span>阅读设置</span>
            <button type="button" class="ncr-close-btn" data-action="close-sheets">完成</button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">护眼配色</span>
            <div class="ncr-theme-grid" id="ncr-theme-grid"></div>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">字号 <b id="ncr-val-fontsize"></b></span>
            <div class="ncr-step-group">
              <button type="button" class="ncr-step-btn" data-setting="fontSize" data-delta="-1">A-</button>
              <button type="button" class="ncr-step-btn" data-setting="fontSize" data-delta="1">A+</button>
            </div>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">行距 <b id="ncr-val-lineheight"></b></span>
            <div class="ncr-step-group">
              <button type="button" class="ncr-step-btn" data-setting="lineHeight" data-delta="-0.1">收紧</button>
              <button type="button" class="ncr-step-btn" data-setting="lineHeight" data-delta="0.1">加宽</button>
            </div>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">左右边距 <b id="ncr-val-padding"></b></span>
            <div class="ncr-step-group">
              <button type="button" class="ncr-step-btn" data-setting="paddingX" data-delta="-4">更窄</button>
              <button type="button" class="ncr-step-btn" data-setting="paddingX" data-delta="4">更宽</button>
            </div>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">字体</span>
            <div class="ncr-pill-group" id="ncr-font-group">
              <button type="button" class="ncr-pill-btn" data-font="sans">苹方黑</button>
              <button type="button" class="ncr-pill-btn" data-font="serif">宋体</button>
              <button type="button" class="ncr-pill-btn" data-font="kai">楷体</button>
            </div>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">首行缩进 2 字符</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-toggle-indent" data-toggle="indent"></button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">点按上下区平滑翻屏</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-toggle-tap" data-toggle="tapToPage"></button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">后台静默预读下一章</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-toggle-prefetch" data-toggle="prefetchNext"></button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">打开当前域名自动净读</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-toggle-autosite" data-action="toggle-autosite"></button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">同步时备份本章正文</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-toggle-synctext" data-toggle="syncIncludeText"></button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">新书默认自动存到 VPS</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-toggle-defaultautosync" data-toggle="defaultAutoSync"></button>
          </div>

          <div class="ncr-setting-row">
            <span class="ncr-label">自动存囤章策略</span>
            <button type="button" class="ncr-toggle-btn on" id="ncr-btn-cachepolicy" data-action="cycle-cache-policy"></button>
          </div>

          <div class="ncr-setting-row ncr-setting-col">
            <span class="ncr-label">VPS 书架地址（Tailscale 内网）</span>
            <input type="url" class="ncr-input" id="ncr-input-vpsurl" placeholder="http://100.73.31.5:8090">
          </div>
        </section>

        <section class="ncr-sheet" id="ncr-history-sheet" aria-label="本地阅读记录">
          <div class="ncr-sheet-head">
            <span>书架与最近阅读</span>
            <button type="button" class="ncr-close-btn" data-action="close-sheets">关闭</button>
          </div>
          <div class="ncr-setting-row" style="padding-top:0;margin-bottom:10px;">
            <span class="ncr-label" id="ncr-sheet-autosync-label">自动存本书</span>
            <button type="button" class="ncr-toggle-btn" id="ncr-sheet-autosync-btn" data-action="toggle-book-autosync"></button>
          </div>
          <div class="ncr-vps-bar">
            <button type="button" class="ncr-vps-btn ncr-primary" data-action="sync-vps">立即存当前章</button>
            <button type="button" class="ncr-vps-btn" data-action="open-vps">打开 VPS 书架</button>
          </div>
          <div class="ncr-vps-bar">
            <button type="button" class="ncr-vps-btn" id="ncr-btn-cache20" data-action="cache-ahead-20">囤后续 20 章</button>
            <button type="button" class="ncr-vps-btn" id="ncr-btn-cacheall" data-action="cache-ahead-all">囤后续全本</button>
          </div>
          <div class="ncr-history-list" id="ncr-history-list"></div>
        </section>

        <div class="ncr-safe-probe" id="ncr-safe-probe"></div>
        <div class="ncr-toast" id="ncr-toast"></div>
      `;
      shadowRoot.appendChild(container);
      (doc.body || doc.documentElement).appendChild(readerHost);

      bindShadowEvents();
      syncThemeAndTypography();
    }

    function syncThemeAndTypography() {
      if (!shadowRoot) return;
      const t = THEMES[settings.theme] || THEMES.paper;
      const fontCss = FONT_FAMILIES[settings.fontFamily] || FONT_FAMILIES.sans;
      const styleEl = shadowRoot.getElementById('ncr-style');

      styleEl.textContent = `
        * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
        #ncr-root {
          position: relative;
          width: 100%;
          min-height: 100vh;
          background: ${t.bg};
          color: ${t.text};
          font-family: ${fontCss};
          user-select: text;
          -webkit-user-select: text;
        }
        .ncr-scroll {
          width: 100%;
          min-height: 100vh;
        }
        .ncr-article {
          max-width: 740px;
          margin: 0 auto;
          padding: calc(env(safe-area-inset-top, 12px) + 28px) ${settings.paddingX}px calc(env(safe-area-inset-bottom, 16px) + 64px);
        }
        .ncr-book-meta-row {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          margin-bottom: 8px;
        }
        .ncr-book-meta {
          font-size: 13px;
          color: ${t.muted};
          letter-spacing: 0.02em;
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .ncr-autosync-pill {
          flex-shrink: 0;
          border: 1px solid ${t.border};
          background: transparent;
          color: ${t.muted};
          border-radius: 999px;
          padding: 3px 9px;
          font-size: 11px;
          font-weight: 600;
          cursor: pointer;
        }
        .ncr-autosync-pill.on {
          background: ${t.accent};
          color: #ffffff;
          border-color: transparent;
        }
        .ncr-title {
          font-size: ${Math.round(settings.fontSize * 1.32)}px;
          line-height: 1.38;
          font-weight: 700;
          margin: 0 0 22px 0;
          padding-bottom: 14px;
          border-bottom: 1px solid ${t.border};
          color: ${t.text};
        }
        .ncr-body p {
          margin: 0 0 ${settings.paragraphGap}em 0;
          font-size: ${settings.fontSize}px;
          line-height: ${settings.lineHeight};
          text-indent: ${settings.indent ? '2em' : '0'};
          text-align: justify;
          word-break: break-word;
          overflow-wrap: anywhere;
        }
        .ncr-img-wrap {
          margin: 1em 0;
          text-align: center;
        }
        .ncr-img-wrap img {
          max-width: 100%;
          height: auto;
          border-radius: 6px;
        }
        .ncr-inline-nav {
          display: flex;
          gap: 10px;
          margin-top: 36px;
          padding-top: 20px;
          border-top: 1px solid ${t.border};
        }
        .ncr-inline-btn {
          flex: 1;
          min-height: 46px;
          border-radius: 12px;
          border: 1px solid ${t.border};
          background: ${t.btnBg};
          color: ${t.text};
          font-size: 15px;
          font-weight: 600;
          cursor: pointer;
        }
        .ncr-inline-btn.ncr-primary, .ncr-nav-btn.ncr-primary {
          background: ${t.accent};
          color: #ffffff;
          border-color: transparent;
        }
        .ncr-inline-btn:disabled, .ncr-nav-btn:disabled {
          opacity: 0.35;
        }
        .ncr-topbar, .ncr-bottombar {
          position: fixed;
          left: 0;
          right: 0;
          z-index: 2147483640;
          background: ${t.barBg};
          backdrop-filter: blur(12px);
          -webkit-backdrop-filter: blur(12px);
          border-color: ${t.border};
          display: flex;
          align-items: center;
          transition: transform 0.22s ease, opacity 0.22s ease;
        }
        .ncr-topbar {
          top: 0;
          padding: calc(env(safe-area-inset-top, 0px) + 8px) 12px 10px;
          border-bottom: 1px solid ${t.border};
          gap: 8px;
          transform: translateY(-105%);
          opacity: 0;
          pointer-events: none;
        }
        .ncr-topbar.visible {
          transform: translateY(0);
          opacity: 1;
          pointer-events: auto;
        }
        .ncr-bottombar {
          bottom: 0;
          padding: 10px 12px calc(env(safe-area-inset-bottom, 0px) + 10px);
          border-top: 1px solid ${t.border};
          gap: 10px;
          transform: translateY(105%);
          opacity: 0;
          pointer-events: none;
        }
        .ncr-bottombar.visible {
          transform: translateY(0);
          opacity: 1;
          pointer-events: auto;
        }
        .ncr-topbar-title {
          flex: 1;
          min-width: 0;
          font-size: 13px;
          color: ${t.muted};
          text-align: center;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .ncr-topbar-right {
          display: flex;
          gap: 6px;
        }
        .ncr-bar-btn {
          min-height: 36px;
          padding: 0 11px;
          border-radius: 9px;
          border: 1px solid ${t.border};
          background: ${t.cardBg};
          color: ${t.text};
          font-size: 13px;
          font-weight: 500;
          cursor: pointer;
        }
        .ncr-nav-btn {
          flex: 1;
          min-height: 44px;
          border-radius: 11px;
          border: 1px solid ${t.border};
          background: ${t.cardBg};
          color: ${t.text};
          font-size: 15px;
          font-weight: 600;
          cursor: pointer;
        }
        .ncr-sheet-backdrop {
          position: fixed;
          inset: 0;
          z-index: 2147483642;
          background: rgba(0, 0, 0, 0.35);
          display: none;
        }
        .ncr-sheet-backdrop.visible { display: block; }
        .ncr-sheet {
          position: fixed;
          left: 0;
          right: 0;
          bottom: 0;
          z-index: 2147483644;
          max-height: 80vh;
          overflow-y: auto;
          background: ${t.cardBg};
          color: ${t.text};
          border-top-left-radius: 18px;
          border-top-right-radius: 18px;
          border-top: 1px solid ${t.border};
          padding: 16px 18px calc(env(safe-area-inset-bottom, 0px) + 18px);
          transform: translateY(105%);
          transition: transform 0.24s ease;
        }
        .ncr-sheet.visible {
          transform: translateY(0);
        }
        .ncr-sheet-head {
          display: flex;
          justify-content: space-between;
          align-items: center;
          font-size: 16px;
          font-weight: 700;
          margin-bottom: 14px;
        }
        .ncr-close-btn {
          border: none;
          background: ${t.accent};
          color: #fff;
          border-radius: 8px;
          padding: 6px 14px;
          font-size: 13px;
          font-weight: 600;
        }
        .ncr-setting-row {
          display: flex;
          align-items: center;
          justify-content: space-between;
          padding: 10px 0;
          border-bottom: 1px solid ${t.border};
          gap: 10px;
        }
        .ncr-setting-row:last-child { border-bottom: none; }
        .ncr-setting-col { flex-direction: column; align-items: stretch; gap: 8px; }
        .ncr-input {
          width: 100%; height: 38px; padding: 0 10px; border-radius: 9px;
          border: 1px solid ${t.border}; background: ${t.bg}; color: ${t.text};
          font-size: 14px;
        }
        .ncr-vps-bar { display: flex; gap: 8px; margin-bottom: 12px; }
        .ncr-vps-btn {
          flex: 1; min-height: 40px; border-radius: 10px; border: 1px solid ${t.border};
          background: ${t.bg}; color: ${t.text}; font-size: 13px; font-weight: 600; cursor: pointer;
        }
        .ncr-vps-btn.ncr-primary { background: ${t.accent}; color: #fff; border-color: transparent; }
        .ncr-label { font-size: 14px; }
        .ncr-label b { color: ${t.accent}; font-weight: 600; margin-left: 4px; }
        .ncr-theme-grid {
          display: flex;
          gap: 8px;
        }
        .ncr-theme-chip {
          padding: 7px 10px;
          border-radius: 9px;
          font-size: 12px;
          font-weight: 600;
          border: 2px solid transparent;
          cursor: pointer;
        }
        .ncr-theme-chip.active {
          border-color: ${t.accent};
        }
        .ncr-step-group, .ncr-pill-group {
          display: flex;
          gap: 8px;
        }
        .ncr-step-btn, .ncr-pill-btn, .ncr-toggle-btn {
          min-height: 34px;
          padding: 0 12px;
          border-radius: 8px;
          border: 1px solid ${t.border};
          background: ${t.bg};
          color: ${t.text};
          font-size: 13px;
          font-weight: 500;
          cursor: pointer;
        }
        .ncr-pill-btn.active, .ncr-toggle-btn.on {
          background: ${t.accent};
          color: #ffffff;
          border-color: transparent;
        }
        .ncr-history-item {
          display: block;
          padding: 11px 10px;
          margin-bottom: 8px;
          border-radius: 10px;
          background: ${t.bg};
          border: 1px solid ${t.border};
          color: ${t.text};
          text-decoration: none;
        }
        .ncr-history-book { font-size: 14px; font-weight: 600; margin-bottom: 3px; }
        .ncr-history-ch { font-size: 12px; color: ${t.muted}; }
        .ncr-safe-probe {
          position: fixed;
          inset: 0;
          padding-top: env(safe-area-inset-top, 44px);
          padding-bottom: env(safe-area-inset-bottom, 20px);
          pointer-events: none;
          visibility: hidden;
        }
        .ncr-toast {
          position: fixed;
          left: 50%;
          bottom: calc(env(safe-area-inset-bottom, 0px) + 74px);
          transform: translateX(-50%);
          z-index: 2147483645;
          background: rgba(25, 25, 28, 0.88);
          color: #fff;
          padding: 8px 16px;
          border-radius: 20px;
          font-size: 13px;
          opacity: 0;
          pointer-events: none;
          transition: opacity 0.2s ease;
          white-space: nowrap;
        }
        .ncr-toast.visible { opacity: 1; }
      `;

      updateSettingsUIControls();
      if (isReaderActive) {
        applyThemeChrome(t.bg, true);
      }
    }

    function updateSettingsUIControls() {
      if (!shadowRoot) return;
      shadowRoot.getElementById('ncr-val-fontsize').textContent = settings.fontSize + 'px';
      shadowRoot.getElementById('ncr-val-lineheight').textContent =
        settings.lineHeight.toFixed(2);
      shadowRoot.getElementById('ncr-val-padding').textContent = settings.paddingX + 'px';

      const themeGrid = shadowRoot.getElementById('ncr-theme-grid');
      if (themeGrid) {
        themeGrid.innerHTML = '';
        Object.keys(THEMES).forEach((key) => {
          const item = THEMES[key];
          const btn = doc.createElement('button');
          btn.type = 'button';
          btn.className = 'ncr-theme-chip' + (settings.theme === key ? ' active' : '');
          btn.style.background = item.bg;
          btn.style.color = item.text;
          btn.textContent = item.name;
          btn.dataset.theme = key;
          themeGrid.appendChild(btn);
        });
      }

      shadowRoot.querySelectorAll('#ncr-font-group .ncr-pill-btn').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.font === settings.fontFamily);
      });

      const indentBtn = shadowRoot.getElementById('ncr-toggle-indent');
      indentBtn.textContent = settings.indent ? '已开启' : '已关闭';
      indentBtn.classList.toggle('on', settings.indent);

      const tapBtn = shadowRoot.getElementById('ncr-toggle-tap');
      tapBtn.textContent = settings.tapToPage ? '已开启' : '已关闭';
      tapBtn.classList.toggle('on', settings.tapToPage);

      const prefBtn = shadowRoot.getElementById('ncr-toggle-prefetch');
      prefBtn.textContent = settings.prefetchNext ? '已开启' : '已关闭';
      prefBtn.classList.toggle('on', settings.prefetchNext);

      const autoBtn = shadowRoot.getElementById('ncr-toggle-autosite');
      const autoOn = !isAutoDisabledForHost();
      autoBtn.textContent = autoOn ? '自动开启' : '仅手动';
      autoBtn.classList.toggle('on', autoOn);

      const syncTextBtn = shadowRoot.getElementById('ncr-toggle-synctext');
      if (syncTextBtn) {
        syncTextBtn.textContent = settings.syncIncludeText ? '已开启' : '已关闭';
        syncTextBtn.classList.toggle('on', settings.syncIncludeText);
      }
      const defAutoBtn = shadowRoot.getElementById('ncr-toggle-defaultautosync');
      if (defAutoBtn) {
        defAutoBtn.textContent = settings.defaultAutoSync ? '默认开启' : '默认关闭';
        defAutoBtn.classList.toggle('on', settings.defaultAutoSync);
      }
      const policyBtn = shadowRoot.getElementById('ncr-btn-cachepolicy');
      if (policyBtn) {
        const cnt = Number(settings.autoCacheAheadCount ?? -1);
        if (cnt < 0) policyBtn.textContent = '全部囤完';
        else if (cnt === 0) policyBtn.textContent = '仅存已读';
        else policyBtn.textContent = '向后 ' + cnt + ' 章';
        policyBtn.classList.toggle('on', cnt !== 0);
      }
      const vpsInput = shadowRoot.getElementById('ncr-input-vpsurl');
      if (vpsInput && doc.activeElement !== vpsInput) {
        vpsInput.value = settings.vpsUrl || DEFAULT_SETTINGS.vpsUrl;
      }
      updateAutoSyncUI();
    }

    function updateAutoSyncUI() {
      if (!shadowRoot) return;
      const enabled = currentChapter ? isAutoSyncForBook(currentChapter) : false;
      const curKey = currentChapter ? getBookKey(currentChapter) : '';
      const isCrawlingThis = crawlJob.active && crawlJob.bookKey === curKey;
      const pill = shadowRoot.getElementById('ncr-book-autosync-btn');
      const totalSaved = curKey ? Number(bookCachedCountMap.get(curKey) || 0) : 0;
      if (pill) {
        if (isCrawlingThis) {
          pill.textContent = crawlJob.statusNote
            ? '囤章 +' + crawlJob.done + ' (' + crawlJob.statusNote + ')'
            : '囤章 +' +
              crawlJob.done +
              (totalSaved > 0 ? ' (共' + totalSaved + ')' : '');
        } else if (enabled) {
          pill.textContent =
            totalSaved > 0 ? '已囤 ' + totalSaved + ' 章' : '自动存: 开';
        } else {
          pill.textContent = '自动存: 关';
        }
        pill.classList.toggle('on', enabled || isCrawlingThis);
      }
      const sheetBtn = shadowRoot.getElementById('ncr-sheet-autosync-btn');
      if (sheetBtn) {
        sheetBtn.textContent = enabled ? '已开启' : '已关闭';
        sheetBtn.classList.toggle('on', enabled);
      }
      const sheetLabel = shadowRoot.getElementById('ncr-sheet-autosync-label');
      if (sheetLabel && currentChapter) {
        const title = currentChapter.bookTitle || currentChapter.siteName || '本书';
        sheetLabel.textContent = '自动存《' + title + '》';
      }
      const c20Btn = shadowRoot.getElementById('ncr-btn-cache20');
      const callBtn = shadowRoot.getElementById('ncr-btn-cacheall');
      if (c20Btn && callBtn) {
        if (crawlJob.active) {
          c20Btn.textContent = '停止囤章 (' + crawlJob.done + ')';
          c20Btn.dataset.action = 'stop-cache';
          callBtn.disabled = true;
        } else {
          c20Btn.textContent = '囤后续 20 章';
          c20Btn.dataset.action = 'cache-ahead-20';
          callBtn.disabled = false;
        }
      }
    }

    function showToast(msg) {
      if (!shadowRoot) return;
      const el = shadowRoot.getElementById('ncr-toast');
      if (!el) return;
      el.textContent = msg;
      el.classList.add('visible');
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => {
        el.classList.remove('visible');
      }, 2200);
    }

    function setBarsVisible(visible) {
      barsVisible = visible;
      if (visible) {
        barsOpenedScrollY = win.scrollY || 0;
      }
      if (!shadowRoot) return;
      shadowRoot.getElementById('ncr-topbar').classList.toggle('visible', visible);
      shadowRoot.getElementById('ncr-bottombar').classList.toggle('visible', visible);
    }

    function closeAllSheets() {
      settingsOpen = false;
      historyOpen = false;
      if (!shadowRoot) return;
      shadowRoot.getElementById('ncr-sheet-backdrop').classList.remove('visible');
      shadowRoot.getElementById('ncr-settings-sheet').classList.remove('visible');
      shadowRoot.getElementById('ncr-history-sheet').classList.remove('visible');
    }

    function openSheet(which) {
      closeAllSheets();
      if (!shadowRoot) return;
      shadowRoot.getElementById('ncr-sheet-backdrop').classList.add('visible');
      if (which === 'settings') {
        settingsOpen = true;
        updateSettingsUIControls();
        shadowRoot.getElementById('ncr-settings-sheet').classList.add('visible');
      } else if (which === 'history') {
        historyOpen = true;
        updateAutoSyncUI();
        renderHistoryList();
        shadowRoot.getElementById('ncr-history-sheet').classList.add('visible');
      }
    }

    function renderHistoryList() {
      const box = shadowRoot.getElementById('ncr-history-list');
      const list = loadHistory();
      box.innerHTML = '';
      if (!list.length) {
        const empty = doc.createElement('div');
        empty.style.cssText = 'padding:18px 0;text-align:center;opacity:0.65;font-size:13px;';
        empty.textContent = '暂无阅读记录，开始阅读章节后会自动保存。';
        box.appendChild(empty);
        return;
      }
      for (const item of list) {
        const a = doc.createElement('a');
        a.className = 'ncr-history-item';
        a.href = item.url;
        const bDiv = doc.createElement('div');
        bDiv.className = 'ncr-history-book';
        bDiv.textContent = (item.bookTitle || '未命名') + ' · ' + (item.siteName || '');
        const cDiv = doc.createElement('div');
        cDiv.className = 'ncr-history-ch';
        cDiv.textContent = item.chapterTitle || item.url;
        a.appendChild(bDiv);
        a.appendChild(cDiv);
        box.appendChild(a);
      }
    }

    function renderChapter(chapter, options) {
      createShadowUI();
      currentChapter = chapter;
      chapterCache.set(chapter.url, chapter);

      const metaEl = shadowRoot.getElementById('ncr-book-meta');
      metaEl.textContent = [chapter.bookTitle, chapter.siteName]
        .filter(Boolean)
        .join(' · ');

      shadowRoot.getElementById('ncr-title').textContent = chapter.chapterTitle;
      shadowRoot.getElementById('ncr-topbar-title').textContent =
        (chapter.bookTitle ? chapter.bookTitle + ' · ' : '') + chapter.chapterTitle;

      const tailSpacer = shadowRoot.getElementById('ncr-tail-spacer');
      if (tailSpacer) tailSpacer.style.height = '0px';

      const bodyEl = shadowRoot.getElementById('ncr-body');
      bodyEl.innerHTML = '';
      const frag = doc.createDocumentFragment();
      for (const blk of chapter.blocks) {
        if (blk.type === 'image') {
          const wrap = doc.createElement('div');
          wrap.className = 'ncr-img-wrap';
          const img = doc.createElement('img');
          img.src = blk.src;
          if (blk.alt) img.alt = blk.alt;
          img.loading = 'lazy';
          wrap.appendChild(img);
          frag.appendChild(wrap);
        } else {
          const p = doc.createElement('p');
          p.textContent = blk.text;
          frag.appendChild(p);
        }
      }
      bodyEl.appendChild(frag);

      // 更新上下章按钮可用状态
      const updateBtnState = (action, url) => {
        shadowRoot
          .querySelectorAll(`[data-action="${action}"]`)
          .forEach((btn) => {
            btn.disabled = !url;
          });
      };
      updateBtnState('prev', chapter.prevUrl);
      updateBtnState('catalog', chapter.catalogUrl);
      updateBtnState('next', chapter.nextUrl);

      // 打开阅读视图并切换为主页面滚动（触发 Safari 自动收起底部工具栏）
      readerHost.style.setProperty('display', 'block', 'important');
      isReaderActive = true;
      applySafeViewport(true);
      applyThemeChrome((THEMES[settings.theme] || THEMES.paper).bg, true);
      win.scrollTo(0, 0);
      if (floatingPill) floatingPill.style.display = 'none';

      // 更新标题与历史记录
      doc.title =
        chapter.chapterTitle +
        (chapter.bookTitle ? ' - ' + chapter.bookTitle : '');
      saveToHistory(chapter);
      updateAutoSyncUI();

      if (options && options.pushState) {
        try {
          win.history.pushState({ ncrUrl: chapter.url }, doc.title, chapter.url);
        } catch (_) {}
      }

      // 若本书开启了「自动存」，静默同步当前章并按策略向后囤章（默认全部囤完，支持断点续囤）
      if (isAutoSyncForBook(chapter)) {
        setTimeout(async () => {
          if (!currentChapter || currentChapter.url !== chapter.url) return;
          let ok = syncedUrlsThisSession.has(chapter.url);
          if (!ok) {
            ok = await silentSyncChapterToVps(chapter, {
              isAuto: true,
              shouldAbort: () => !currentChapter || currentChapter.url !== chapter.url,
            });
          }
          const policy = Number(settings.autoCacheAheadCount ?? -1);
          const maxAhead = policy < 0 ? 99999 : policy;
          const nextAlreadySynced =
            chapter.nextUrl && syncedUrlsThisSession.has(chapter.nextUrl);
          if (
            ok &&
            maxAhead > 0 &&
            chapter.nextUrl &&
            !chapter.disableSpaSwap &&
            (!crawlJob.active || !nextAlreadySynced)
          ) {
            if (crawlJob.active && !nextAlreadySynced) {
              stopBatchCache();
            }
            startBatchCache(chapter, maxAhead, { silentStart: true });
          }
        }, 600);
      }

      // 后台静默预读下一章
      if (settings.prefetchNext && chapter.nextUrl && !chapter.disableSpaSwap) {
        setTimeout(() => {
          prefetchUrl(chapter.nextUrl);
        }, 450);
      }
    }

    async function fetchAndParseUrl(targetUrl, fetchOpts) {
      const cleanTarget = canonicalizeChapterUrl(targetUrl);
      if (chapterCache.has(cleanTarget)) {
        return chapterCache.get(cleanTarget);
      }
      const targetProfile = matchSiteProfile(cleanTarget) || profile;
      const fallbackCs =
        (targetProfile && targetProfile.defaultCharset) ||
        doc.characterSet ||
        'utf-8';

      const res = await win.fetch(cleanTarget, {
        credentials: 'same-origin',
        cache: (fetchOpts && fetchOpts.cache) || 'default',
        headers: {
          Accept: 'text/html,application/xhtml+xml',
        },
      });
      if (res.status === 403 || res.status === 429 || res.status === 503) {
        return { cfBlocked: true, status: res.status, url: cleanTarget };
      }
      if (!res.ok) {
        throw new Error('HTTP_' + res.status);
      }
      const buf = await res.arrayBuffer();
      const html = decodeHtmlBytes(
        buf,
        res.headers.get('content-type') || '',
        fallbackCs
      );
      const parsedDoc = new win.DOMParser().parseFromString(html, 'text/html');
      const data = extractChapterData(parsedDoc, cleanTarget, targetProfile, true, {
        allowDeScramble99csw: true,
      });
      if (data && !data.cfBlocked) {
        if (chapterCache.size >= 8) {
          const oldestKey = chapterCache.keys().next().value;
          if (oldestKey !== (currentChapter && currentChapter.url)) {
            chapterCache.delete(oldestKey);
          }
        }
        chapterCache.set(cleanTarget, data);
      }
      return data;
    }

    function prefetchUrl(targetUrl) {
      if (!targetUrl || chapterCache.has(targetUrl)) return;
      fetchAndParseUrl(targetUrl).catch(() => {});
    }

    async function navigateToChapter(targetUrl) {
      if (!targetUrl) {
        showToast('已经是最后一页或没有更多章节');
        return;
      }
      if (currentChapter && currentChapter.disableSpaSwap) {
        win.location.href = targetUrl;
        return;
      }

      const cached = chapterCache.get(targetUrl);
      if (cached) {
        if (cached.cfBlocked) {
          showToast('需通过原站验证，正在跳转...');
          setTimeout(() => {
            win.location.href = targetUrl;
          }, 350);
          return;
        }
        if (cached.disableSpaSwap) {
          win.location.href = targetUrl;
          return;
        }
        setBarsVisible(false);
        renderChapter(cached, { pushState: true });
        return;
      }

      showToast('正在加载章节...');
      try {
        const fetched = await fetchAndParseUrl(targetUrl);
        if (!fetched || fetched.cfBlocked || fetched.disableSpaSwap) {
          win.location.href = targetUrl;
          return;
        }
        setBarsVisible(false);
        renderChapter(fetched, { pushState: true });
      } catch (_) {
        win.location.href = targetUrl;
      }
    }

    function exitReaderMode() {
      if (win.location.href !== initialPageUrl) {
        win.location.href = win.location.href;
        return;
      }
      isReaderActive = false;
      setBarsVisible(false);
      closeAllSheets();
      if (readerHost) readerHost.style.setProperty('display', 'none', 'important');
      applySafeViewport(false);
      applyThemeChrome('', false);
      ensureFloatingPill();
    }

    function getNormalizedVpsUrl() {
      const raw = (settings.vpsUrl || DEFAULT_SETTINGS.vpsUrl || '').trim();
      return raw.replace(/\/+$/, '');
    }

    function submitSyncForm(vpsBase, payload) {
      const form = doc.createElement('form');
      form.method = 'POST';
      form.action = vpsBase + '/sync';
      form.acceptCharset = 'UTF-8';
      form.style.display = 'none';

      // 使用纯 ASCII 的 UTF-8 Base64 载荷，彻底免疫 GB18030/GBK 页面表单编码差异
      try {
        const bytes = new win.TextEncoder().encode(JSON.stringify(payload));
        let bin = '';
        for (let i = 0; i < bytes.length; i++) {
          bin += String.fromCharCode(bytes[i]);
        }
        const b64Input = doc.createElement('input');
        b64Input.type = 'hidden';
        b64Input.name = 'payload_b64';
        b64Input.value = win.btoa(bin);
        form.appendChild(b64Input);
      } catch (_) {
        Object.keys(payload).forEach((k) => {
          const input = doc.createElement('input');
          input.type = 'hidden';
          input.name = k;
          input.value = String(payload[k] ?? '');
          form.appendChild(input);
        });
      }

      (doc.body || doc.documentElement).appendChild(form);
      form.submit();
    }

    function buildSyncPayload(chapter, opts) {
      const contentText = settings.syncIncludeText
        ? chapter.blocks
            .filter((b) => b.type === 'text')
            .map((b) => b.text)
            .join('\n')
        : '';
      return {
        book_title: chapter.bookTitle || chapter.siteName || '未命名书籍',
        chapter_title: chapter.chapterTitle || '',
        chapter_url: chapter.url,
        catalog_url: chapter.catalogUrl || '',
        site_name: chapter.siteName || '',
        prev_url: chapter.prevUrl || '',
        next_url: chapter.nextUrl || '',
        cache_only: Boolean(opts && opts.cacheOnly),
        content_text: contentText,
        return: '1',
      };
    }

    function gmRequestJson(method, url, payload) {
      return new Promise((resolve, reject) => {
        const gmXhr =
          (typeof GM !== 'undefined' && typeof GM.xmlHttpRequest === 'function' && GM.xmlHttpRequest) ||
          (typeof GM_xmlhttpRequest === 'function' && GM_xmlhttpRequest);
        if (!gmXhr) {
          reject(new Error('GM_XHR_UNAVAILABLE'));
          return;
        }
        try {
          gmXhr({
            method,
            url,
            headers: payload ? { 'Content-Type': 'application/json' } : {},
            data: payload ? JSON.stringify(payload) : undefined,
            timeout: 20000,
            onload(res) {
              if (res && res.status >= 200 && res.status < 300) {
                try {
                  resolve(res.responseText ? JSON.parse(res.responseText) : {});
                } catch (_) {
                  resolve({});
                }
              } else {
                reject(new Error('HTTP_' + (res ? res.status : 'ERR')));
              }
            },
            onerror(err) {
              reject(err || new Error('GM_XHR_ERR'));
            },
            ontimeout() {
              reject(new Error('GM_XHR_TIMEOUT'));
            },
          });
        } catch (err) {
          reject(err);
        }
      });
    }

    async function trySilentGet(url) {
      if (url.startsWith('https://')) {
        const res = await win.fetch(url);
        if (!res.ok) throw new Error('HTTP_' + res.status);
        return await res.json();
      }
      return await gmRequestJson('GET', url, null);
    }

    async function trySilentPost(vpsBase, payload) {
      if (vpsBase.startsWith('https://')) {
        const res = await win.fetch(vpsBase + '/api/sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error('HTTP_' + res.status);
        try {
          return await res.json();
        } catch (_) {
          return { ok: true };
        }
      }
      return await gmRequestJson('POST', vpsBase + '/api/sync', payload);
    }

    async function silentSyncChapterToVps(chapter, opts) {
      if (!chapter) return false;
      const vpsBase = getNormalizedVpsUrl();
      if (!vpsBase) return false;
      const payload = buildSyncPayload(chapter, opts);
      try {
        const syncRes = await runWithRetry(() => trySilentPost(vpsBase, payload), {
          maxRetries: RETRY_MAX,
          delayMs: RETRY_DELAY_MS,
          shouldAbort: opts && opts.shouldAbort,
          onRetry: opts && opts.onRetry,
        });
        syncedUrlsThisSession.add(chapter.url);
        const curBookKey = getBookKey(chapter);
        if (curBookKey) {
          if (syncRes && typeof syncRes.cache_count === 'number') {
            bookCachedCountMap.set(curBookKey, syncRes.cache_count);
          } else {
            const prev = Number(bookCachedCountMap.get(curBookKey) || 0);
            bookCachedCountMap.set(curBookKey, Math.max(1, prev));
          }
          updateAutoSyncUI();
        }
        if (opts && opts.showSuccessToast !== false) {
          showToast(opts.isAuto ? '已自动同步到 VPS 书架' : '已同步到 VPS 书架');
        }
        return true;
      } catch (err) {
        if (err && err.aborted) return false;
        if (opts && opts.isAuto && !autoSyncHttpBlockedNotified) {
          autoSyncHttpBlockedNotified = true;
          showToast('自动存重试 ' + RETRY_MAX + ' 次后仍失败，可点顶部「存书架」');
        }
        return false;
      }
    }

    function stopBatchCache() {
      if (crawlJob.active) {
        crawlJob.abort = true;
        updateAutoSyncUI();
      }
    }

    async function startBatchCache(startChapter, maxChapters, opts) {
      if (!startChapter) return;
      if (startChapter.disableSpaSwap) {
        showToast('该站为防爬乱序架构，请边看边自动存每章');
        return;
      }
      if (!startChapter.nextUrl) {
        if (!(opts && opts.silentStart)) showToast('当前已是最后一章');
        return;
      }
      if (crawlJob.active) {
        if (opts && opts.silentStart) {
          crawlJob.abort = true;
        } else {
          showToast('正在后台囤章中，可点击停止');
          return;
        }
      }

      const myJobId = nextCrawlJobId++;
      const bookKey = getBookKey(startChapter);
      const isJobAborted = () => crawlJob.id !== myJobId || crawlJob.abort;
      const setJobStatusNote = (note) => {
        if (crawlJob.id === myJobId && !crawlJob.abort) {
          crawlJob.statusNote = note || '';
          updateAutoSyncUI();
        }
      };
      crawlJob = {
        id: myJobId,
        active: true,
        abort: false,
        bookKey,
        done: 0,
        total: maxChapters,
        statusNote: '',
      };
      updateAutoSyncUI();
      if (!(opts && opts.silentStart)) {
        showToast(
          maxChapters >= 9999
            ? '开始后台缓存后续全部章节...'
            : '开始后台缓存后续 ' + maxChapters + ' 章...'
        );
      }

      // 确保起始章本身也先保存好（保持当前进度）
      if (!syncedUrlsThisSession.has(startChapter.url)) {
        await silentSyncChapterToVps(startChapter, {
          cacheOnly: false,
          showSuccessToast: false,
          shouldAbort: isJobAborted,
          onRetry: (retryIdx) => setJobStatusNote('重试' + retryIdx + '/' + RETRY_MAX),
        });
        setJobStatusNote('');
      }

      // 断点续囤 + 中间缺章自动修补：向 VPS 查询本书已缓存章节（使用轻量 lite 接口 + 失败重试，重试后仍失败则中止以防误从头覆写）
      const cachedMap = new Map();
      const cachedRows = [];
      const vpsBase = getNormalizedVpsUrl();
      if (!vpsBase) {
        if (crawlJob.id === myJobId) {
          crawlJob.active = false;
          crawlJob.abort = false;
          crawlJob.statusNote = '';
          updateAutoSyncUI();
        }
        showToast('请先在设置中填写 VPS 书架地址');
        return;
      }
      try {
        const info = await runWithRetry(
          () =>
            trySilentGet(
              vpsBase + '/api/book?key=' + encodeURIComponent(bookKey) + '&lite=1'
            ),
          {
            maxRetries: RETRY_MAX,
            delayMs: RETRY_DELAY_MS,
            shouldAbort: isJobAborted,
            onRetry: (retryIdx) =>
              setJobStatusNote('查询重试' + retryIdx + '/' + RETRY_MAX),
          }
        );
        setJobStatusNote('');
        const pairs =
          info && info.ok === true
            ? Array.isArray(info.links)
              ? info.links
              : Array.isArray(info.chapters)
                ? info.chapters.map((ch) => [ch && ch.chapter_url, (ch && ch.next_url) || ''])
                : null
            : null;
        if (!pairs) {
          throw new Error('INVALID_BOOK_LIST');
        }
        for (const pair of pairs) {
          const u = Array.isArray(pair) ? pair[0] : '';
          const n = Array.isArray(pair) ? pair[1] || '' : '';
          if (u) {
            cachedMap.set(u, n);
            cachedRows.push({ chapter_url: u, next_url: n });
            syncedUrlsThisSession.add(u);
          }
        }
        bookCachedCountMap.set(bookKey, cachedMap.size);
        updateAutoSyncUI();
      } catch (err) {
        if (crawlJob.id === myJobId) {
          crawlJob.active = false;
          crawlJob.abort = false;
          crawlJob.statusNote = '';
          updateAutoSyncUI();
        }
        if (!(err && err.aborted)) {
          showToast('无法读取书架已存列表，已取消本次囤章');
        }
        return;
      }

      // 识别历史缺章或旧版本遗留的空 next_url 断链（如第8章、第10章无 next_url 导致第9章漏存）
      const repairTargets = [];
      const missingGapTargets = [];
      for (let i = 0; i < cachedRows.length; i++) {
        const ch = cachedRows[i];
        const nxt = ch.next_url || '';
        if (!nxt) {
          repairTargets.push(ch.chapter_url);
        } else if (!cachedMap.has(nxt)) {
          missingGapTargets.push(nxt);
        }
      }

      let steps = 0;
      const repairedInJob = new Set();

      async function crawlFromUrl(seedUrl, allowExistingRepair) {
        let cur = seedUrl;
        const localVisited = new Set();
        while (cur && steps < maxChapters && crawlJob.id === myJobId && !crawlJob.abort) {
          if (localVisited.has(cur)) break;
          localVisited.add(cur);

          const alreadyCached = cachedMap.has(cur);
          const knownNext = alreadyCached ? cachedMap.get(cur) || '' : '';

          // 已缓存且 next_url 完整：直接 0ms 跳过
          if (alreadyCached && knownNext) {
            cur = knownNext;
            continue;
          }
          // 已缓存但 next_url 为空（旧版本入库）：仅在需要修补断链且本轮未修补过时拉取一次
          if (alreadyCached && !knownNext && (!allowExistingRepair || repairedInJob.has(cur))) {
            break;
          }
          if (alreadyCached && !knownNext) {
            repairedInJob.add(cur);
          }

          let data = null;
          try {
            data = await runWithRetry(() => fetchAndParseUrl(cur), {
              maxRetries: RETRY_MAX,
              delayMs: RETRY_DELAY_MS,
              shouldAbort: isJobAborted,
              // 403/429/503 或 Cloudflare 验证页直接放行返回给外层立即熔断，绝不反复重试撞风控
              validateResult: (d) => Boolean(d),
              isRetryable: (err) =>
                !/^HTTP_(403|429|503)$/.test(String((err && err.message) || '')),
              onRetry: (retryIdx) =>
                setJobStatusNote('抓章重试' + retryIdx + '/' + RETRY_MAX),
            });
            setJobStatusNote('');
          } catch (err) {
            setJobStatusNote('');
            if (err && err.aborted) break;
            if (err && err.result && err.result.cfBlocked) {
              data = err.result;
            } else {
              const reason = err && err.message ? err.message : 'NET_ERR';
              showToast(
                '抓取中断（' +
                  reason +
                  '，已重试 ' +
                  RETRY_MAX +
                  ' 次），已缓存 ' +
                  crawlJob.done +
                  ' 章'
              );
              return { syncFailed: true, lastNext: '' };
            }
          }
          if (isJobAborted()) break;
          if (!data || data.cfBlocked) {
            const st = data && data.status ? String(data.status) : '';
            if (data && data.status === 429) {
              showToast(
                '已新缓存 ' + crawlJob.done + ' 章（原站限流 429，已立即熔断停止）'
              );
            } else {
              showToast(
                '已新缓存 ' +
                  crawlJob.done +
                  ' 章（遇到原站风控/验证' +
                  (st ? ' ' + st : '') +
                  '，已立即熔断停止）'
              );
            }
            return { hitCf: true, lastNext: '' };
          }
          if (data.disableSpaSwap) {
            showToast('该站不支持后台抓章，已暂停');
            return { hitCf: true, lastNext: '' };
          }

          const wasMissing = !alreadyCached;
          const ok = await silentSyncChapterToVps(data, {
            cacheOnly: true,
            showSuccessToast: false,
            shouldAbort: isJobAborted,
            onRetry: (retryIdx) =>
              setJobStatusNote('同步重试' + retryIdx + '/' + RETRY_MAX),
          });
          setJobStatusNote('');
          if (isJobAborted()) break;
          if (!ok) {
            showToast(
              '同步中断（已重试 ' +
                RETRY_MAX +
                ' 次），已缓存 ' +
                crawlJob.done +
                ' 章'
            );
            return { syncFailed: true, lastNext: '' };
          }
          cachedMap.set(data.url, data.nextUrl || '');
          if (wasMissing) {
            crawlJob.done += 1;
            steps += 1;
            bookCachedCountMap.set(bookKey, cachedMap.size);
            updateAutoSyncUI();
          }

          cur = data.nextUrl;
          // 如果是从断链修补进来的，遇到下一段已连续缓存且 next_url 正常的章就可先结束本段缺口修补
          if (!wasMissing && cur && cachedMap.has(cur) && cachedMap.get(cur)) {
            break;
          }

          if (cur && steps < maxChapters && !isJobAborted()) {
            await sleepWithAbort(
              850 + Math.floor(Math.random() * 200),
              isJobAborted
            );
          }
        }
        return { hitCf: false, syncFailed: false, lastNext: cur };
      }

      try {
        let stopReason = '';
        // 1. 先修补所有历史空 next_url 断链并补抓其后漏掉的中间缺章（如第9章）
        for (const rUrl of repairTargets) {
          if (steps >= maxChapters || isJobAborted()) break;
          if (repairedInJob.has(rUrl)) continue;
          const res = await crawlFromUrl(rUrl, true);
          if (res.hitCf || res.syncFailed) {
            stopReason = res.hitCf ? 'cf' : 'sync';
            break;
          }
        }
        if (!stopReason) {
          for (const gUrl of missingGapTargets) {
            if (steps >= maxChapters || isJobAborted()) break;
            if (cachedMap.has(gUrl)) continue;
            const res = await crawlFromUrl(gUrl, true);
            if (res.hitCf || res.syncFailed) {
              stopReason = res.hitCf ? 'cf' : 'sync';
              break;
            }
          }
        }

        // 2. 从当前章节向后跳过已缓存区，继续囤完所有后续新章节
        if (!stopReason && steps < maxChapters && !isJobAborted() && startChapter.nextUrl) {
          const tailRes = await crawlFromUrl(startChapter.nextUrl, true);
          if (!isJobAborted() && !tailRes.hitCf && !tailRes.syncFailed) {
            if (!tailRes.lastNext) {
              if (crawlJob.done > 0) {
                showToast('全部章节已囤完（本次补存 ' + crawlJob.done + ' 章）');
              } else if (!(opts && opts.silentStart)) {
                showToast('全书后续章节此前已全部囤完');
              }
            } else if (crawlJob.done > 0 && !(opts && opts.silentStart)) {
              showToast('后台囤章完成：本次新存 ' + crawlJob.done + ' 章');
            }
          }
        }
      } catch (_) {
        if (crawlJob.id === myJobId && crawlJob.done > 0) {
          showToast('后台缓存暂停，已保存 ' + crawlJob.done + ' 章');
        }
      } finally {
        if (crawlJob.id === myJobId) {
          crawlJob.active = false;
          crawlJob.abort = false;
          crawlJob.statusNote = '';
          updateAutoSyncUI();
        }
      }
    }

    async function syncCurrentChapterToVps() {
      if (!currentChapter) return;
      const vpsBase = getNormalizedVpsUrl();
      if (!vpsBase) {
        showToast('请先在设置中填写 VPS 书架地址');
        return;
      }
      const payload = buildSyncPayload(currentChapter);
      // 先尝试静默同步，不打断阅读；若被系统 HTTP/Mixed Content 拦截，再回退顶层表单提交
      try {
        await trySilentPost(vpsBase, payload);
        syncedUrlsThisSession.add(currentChapter.url);
        showToast('已同步到 VPS 书架');
        return;
      } catch (_) {}

      showToast('正在同步到 VPS 书架...');
      submitSyncForm(vpsBase, payload);
    }

    function ensureFloatingPill() {
      if (!floatingPill) {
        floatingPill = doc.createElement('button');
        floatingPill.type = 'button';
        floatingPill.id = 'ncr-floating-pill';
        floatingPill.textContent = '净读';
        floatingPill.style.cssText = [
          'position:fixed',
          'right:14px',
          'bottom:calc(env(safe-area-inset-bottom, 0px) + 18px)',
          'z-index:2147483645',
          'padding:9px 15px',
          'border-radius:999px',
          'border:1px solid rgba(0,0,0,0.12)',
          'background:rgba(40,36,31,0.88)',
          'color:#f6f1e7',
          'font-size:14px',
          'font-weight:600',
          'box-shadow:0 4px 14px rgba(0,0,0,0.22)',
          'backdrop-filter:blur(8px)',
          '-webkit-backdrop-filter:blur(8px)',
          'cursor:pointer',
        ].join(';');
        floatingPill.addEventListener('click', () => {
          if (currentChapter) {
            renderChapter(currentChapter, { pushState: false });
          } else {
            const data = extractChapterData(doc, win.location.href, profile, true);
            if (data && !data.cfBlocked) {
              renderChapter(data, { pushState: false });
            } else {
              win.alert('当前页面未检测到小说正文结构，请进入具体章节页后再试。');
            }
          }
        });
        doc.documentElement.appendChild(floatingPill);
      }
      floatingPill.style.display = 'block';
    }

    function getSafeAreaInsetsPx() {
      const probe = shadowRoot && shadowRoot.getElementById('ncr-safe-probe');
      if (!probe) return { top: 44, bottom: 20, height: win.innerHeight || 800 };
      const cs = win.getComputedStyle(probe);
      const rect = probe.getBoundingClientRect();
      return {
        top: parseFloat(cs.paddingTop) || 0,
        bottom: parseFloat(cs.paddingBottom) || 0,
        height: rect.height || (win.innerHeight || 800),
      };
    }

    function collectVisibleLineRects(viewHeight) {
      const bodyEl = shadowRoot && shadowRoot.getElementById('ncr-body');
      if (!bodyEl || typeof doc.createTreeWalker !== 'function') return [];
      const rects = [];
      const children = bodyEl.children;
      for (let i = 0; i < children.length; i++) {
        const el = children[i];
        const box = el.getBoundingClientRect();
        if (box.bottom < -40 || box.top > viewHeight + 40) continue;

        if (el.classList && el.classList.contains('ncr-img-wrap')) {
          if (box.height >= 4) {
            rects.push({ top: box.top, bottom: box.bottom });
          }
          continue;
        }
        const walker = doc.createTreeWalker(el, 4);
        let textNode;
        while ((textNode = walker.nextNode())) {
          if (!textNode.nodeValue || !textNode.nodeValue.trim()) continue;
          const range = doc.createRange();
          range.selectNodeContents(textNode);
          const clientRects = range.getClientRects();
          for (let j = 0; j < clientRects.length; j++) {
            const r = clientRects[j];
            if (r.height >= 4 && r.width >= 1) {
              rects.push({ top: r.top, bottom: r.bottom });
            }
          }
        }
      }
      rects.sort((a, b) => a.top - b.top);
      return rects;
    }

    function smartScrollPage(direction) {
      const insets = getSafeAreaInsetsPx();
      const h = win.innerHeight || insets.height || 800;
      // iOS Safari 网页视口 y=0 本身就在系统状态栏下方（insets.top 为 0），不应硬加 48px，否则会把目标行往下推一行
      const visibleTop = insets.top + 6;
      // 根滚动收起栏状态下，win.innerHeight 底边已贴近底部网址条上沿
      const visibleBottom = h - 10;
      const lines = collectVisibleLineRects(h);

      if (direction === 'down') {
        const nearBottom =
          (win.scrollY || 0) + h >= (doc.documentElement.scrollHeight || 0) - 32;
        if (nearBottom && currentChapter && currentChapter.nextUrl) {
          navigateToChapter(currentChapter.nextUrl);
          return;
        }

        let targetLine = null;
        // 1. 优先寻找底部被工具栏/边缘切到半行的那一行，让它完整出现在下一页第一行
        for (const r of lines) {
          if (r.top >= visibleTop && r.top < visibleBottom && r.bottom > visibleBottom + 2) {
            targetLine = r;
            break;
          }
        }
        // 2. 若没有被截断的行，则把当前屏最后一行完整文字对齐到下一页第一行（保留1行衔接阅读）
        if (!targetLine) {
          for (let i = lines.length - 1; i >= 0; i--) {
            const r = lines[i];
            if (r.top >= visibleTop && r.bottom <= visibleBottom + 2) {
              targetLine = r;
              break;
            }
          }
        }

        const delta = targetLine
          ? Math.round(targetLine.top - visibleTop)
          : Math.round(visibleBottom - visibleTop - 24);

        if (delta <= 12) {
          if (currentChapter && currentChapter.nextUrl && nearBottom) {
            navigateToChapter(currentChapter.nextUrl);
          } else {
            win.scrollBy({
              top: Math.max(60, Math.round(visibleBottom - visibleTop - 24)),
              behavior: 'smooth',
            });
          }
          return;
        }

        // 若最后一页内容不足一屏，自动在正文与底部3按钮之间补齐空白高度，确保最后一行同样能滚到第一行且3个按钮留在屏幕底部
        const tailSpacer = shadowRoot && shadowRoot.getElementById('ncr-tail-spacer');
        const curScroll = win.scrollY || 0;
        const maxScroll = Math.max(0, (doc.documentElement.scrollHeight || 0) - h);
        const neededScroll = curScroll + delta;
        if (tailSpacer && neededScroll > maxScroll) {
          const curSpacerH = parseFloat(tailSpacer.style.height) || 0;
          const shortfall = neededScroll - maxScroll;
          tailSpacer.style.height = Math.ceil(curSpacerH + shortfall) + 'px';
        }

        win.scrollBy({ top: delta, behavior: 'smooth' });
      } else {
        let firstLine = null;
        for (const r of lines) {
          if (r.top >= Math.max(0, visibleTop - 5) && r.bottom <= visibleBottom + 2) {
            firstLine = r;
            break;
          }
        }
        const delta = firstLine
          ? -Math.round(visibleBottom - firstLine.bottom)
          : -Math.round(visibleBottom - visibleTop - 24);
        win.scrollBy({
          top: delta < -12 ? delta : -Math.round(visibleBottom - visibleTop - 24),
          behavior: 'smooth',
        });
      }
    }

    function bindShadowEvents() {
      // 工具栏和面板点击事件委托
      shadowRoot.addEventListener('click', (e) => {
        const target = e.target;
        if (!target || !target.closest) return;

        const actionBtn = target.closest('[data-action]');
        if (actionBtn) {
          const action = actionBtn.dataset.action;
          if (action === 'exit') {
            exitReaderMode();
          } else if (action === 'prev') {
            navigateToChapter(currentChapter && currentChapter.prevUrl);
          } else if (action === 'next') {
            navigateToChapter(currentChapter && currentChapter.nextUrl);
          } else if (action === 'catalog') {
            if (currentChapter && currentChapter.catalogUrl) {
              win.location.href = currentChapter.catalogUrl;
            }
          } else if (action === 'toggle-settings') {
            if (settingsOpen) closeAllSheets();
            else openSheet('settings');
          } else if (action === 'toggle-history') {
            if (historyOpen) closeAllSheets();
            else openSheet('history');
          } else if (action === 'close-sheets') {
            closeAllSheets();
          } else if (action === 'toggle-autosite') {
            const nextDisabled = !isAutoDisabledForHost();
            setAutoDisabledForHost(nextDisabled);
            updateSettingsUIControls();
            showToast(nextDisabled ? '该站已设为手动触发净读' : '该站已恢复自动净读');
          } else if (action === 'sync-vps') {
            syncCurrentChapterToVps();
          } else if (action === 'toggle-book-autosync') {
            if (!currentChapter) return;
            const nextVal = !isAutoSyncForBook(currentChapter);
            setAutoSyncForBook(currentChapter, nextVal);
            if (!nextVal) stopBatchCache();
            updateAutoSyncUI();
            const title = currentChapter.bookTitle || currentChapter.siteName || '本书';
            if (nextVal) {
              showToast(
                currentChapter.disableSpaSwap
                  ? '已开启《' + title + '》自动存（边看边自动存当前章）'
                  : '已开启《' + title + '》自动存'
              );
              (async () => {
                let ok = syncedUrlsThisSession.has(currentChapter.url);
                if (!ok) {
                  ok = await silentSyncChapterToVps(currentChapter, { isAuto: true });
                }
                const policy = Number(settings.autoCacheAheadCount ?? -1);
                const maxAhead = policy < 0 ? 99999 : policy;
                if (ok && maxAhead > 0 && currentChapter.nextUrl && !currentChapter.disableSpaSwap) {
                  startBatchCache(currentChapter, maxAhead, { silentStart: true });
                }
              })();
            } else {
              showToast('已关闭《' + title + '》自动存');
            }
          } else if (action === 'cycle-cache-policy') {
            const cycle = [-1, 20, 50, 0];
            const cur = Number(settings.autoCacheAheadCount ?? -1);
            const idx = cycle.indexOf(cur);
            settings.autoCacheAheadCount = cycle[(idx + 1) % cycle.length];
            saveSettings(settings);
            updateSettingsUIControls();
          } else if (action === 'cache-ahead-20') {
            if (currentChapter) startBatchCache(currentChapter, 20);
          } else if (action === 'cache-ahead-all') {
            if (currentChapter) startBatchCache(currentChapter, 99999);
          } else if (action === 'stop-cache') {
            stopBatchCache();
            showToast('已停止后台囤章');
          } else if (action === 'open-vps') {
            const vpsBase = getNormalizedVpsUrl();
            if (vpsBase) win.location.href = vpsBase + '/';
          }
          return;
        }

        const themeChip = target.closest('[data-theme]');
        if (themeChip) {
          settings.theme = themeChip.dataset.theme;
          saveSettings(settings);
          syncThemeAndTypography();
          return;
        }

        const stepBtn = target.closest('[data-setting]');
        if (stepBtn) {
          const key = stepBtn.dataset.setting;
          const delta = parseFloat(stepBtn.dataset.delta);
          if (key === 'fontSize') {
            settings.fontSize = Math.min(28, Math.max(14, settings.fontSize + delta));
          } else if (key === 'lineHeight') {
            settings.lineHeight = Math.min(
              2.4,
              Math.max(1.4, Math.round((settings.lineHeight + delta) * 10) / 10)
            );
          } else if (key === 'paddingX') {
            settings.paddingX = Math.min(36, Math.max(10, settings.paddingX + delta));
          } else if (key === 'autoCacheAheadCount') {
            settings.autoCacheAheadCount = Math.min(
              100,
              Math.max(0, Number(settings.autoCacheAheadCount ?? 20) + delta)
            );
          }
          saveSettings(settings);
          const sp = shadowRoot && shadowRoot.getElementById('ncr-tail-spacer');
          if (sp) sp.style.height = '0px';
          syncThemeAndTypography();
          return;
        }

        const fontBtn = target.closest('[data-font]');
        if (fontBtn) {
          settings.fontFamily = fontBtn.dataset.font;
          saveSettings(settings);
          const sp = shadowRoot && shadowRoot.getElementById('ncr-tail-spacer');
          if (sp) sp.style.height = '0px';
          syncThemeAndTypography();
          return;
        }

        const toggleBtn = target.closest('[data-toggle]');
        if (toggleBtn) {
          const key = toggleBtn.dataset.toggle;
          settings[key] = !settings[key];
          saveSettings(settings);
          const sp = shadowRoot && shadowRoot.getElementById('ncr-tail-spacer');
          if (sp) sp.style.height = '0px';
          syncThemeAndTypography();
          return;
        }

        if (target.id === 'ncr-sheet-backdrop') {
          closeAllSheets();
          return;
        }
      });

      const vpsInputEl = shadowRoot.getElementById('ncr-input-vpsurl');
      if (vpsInputEl) {
        vpsInputEl.addEventListener('change', () => {
          settings.vpsUrl = vpsInputEl.value.trim() || DEFAULT_SETTINGS.vpsUrl;
          saveSettings(settings);
          showToast('VPS 书架地址已保存');
        });
      }

      // 阅读区域点击：呼出菜单或上下翻屏
      const scrollEl = shadowRoot.getElementById('ncr-scroll');
      let touchMoved = false;
      scrollEl.addEventListener(
        'touchstart',
        () => {
          touchMoved = false;
        },
        { passive: true }
      );
      scrollEl.addEventListener(
        'touchmove',
        () => {
          touchMoved = true;
        },
        { passive: true }
      );

      scrollEl.addEventListener('click', (e) => {
        if (touchMoved) return;
        if (e.target.closest('button, a, .ncr-inline-nav')) return;
        // 若用户正在选中文本复制，不触发翻屏或菜单
        const sel = win.getSelection && win.getSelection();
        if (sel && sel.toString().length > 0) return;

        if (settingsOpen || historyOpen) {
          closeAllSheets();
          return;
        }

        const h = win.innerHeight || 800;
        const yRatio = e.clientY / h;

        // 纵向点按热区：上 30% 上翻页 / 中 20%（30%~50%）唤起菜单 / 下 50%（>50%）下翻页
        if (!settings.tapToPage || (yRatio >= 0.30 && yRatio <= 0.50)) {
          setBarsVisible(!barsVisible);
          return;
        }

        if (yRatio > 0.50) {
          if (barsVisible) {
            setBarsVisible(false);
            return;
          }
          smartScrollPage('down');
        } else if (yRatio < 0.30) {
          if (barsVisible) {
            setBarsVisible(false);
            return;
          }
          smartScrollPage('up');
        }
      });

      // 滑动阅读时自动收起呼出的上下菜单栏
      win.addEventListener(
        'scroll',
        () => {
          if (!isReaderActive || !barsVisible || settingsOpen || historyOpen) return;
          if (Math.abs((win.scrollY || 0) - barsOpenedScrollY) > 45) {
            setBarsVisible(false);
          }
        },
        { passive: true }
      );

      // 支持浏览器前进/后退切换已缓存章节
      win.addEventListener('popstate', () => {
        const href = win.location.href;
        if (chapterCache.has(href)) {
          renderChapter(chapterCache.get(href), { pushState: false });
        } else if (isReaderActive) {
          win.location.reload();
        }
      });

      // 兼顾外接键盘（iPad/Mac）左右方向键翻章
      win.addEventListener('keydown', (e) => {
        if (!isReaderActive || settingsOpen || historyOpen) return;
        const tag = (e.target && e.target.tagName) || '';
        if (tag === 'INPUT' || tag === 'TEXTAREA') return;
        if (e.key === 'ArrowLeft' && currentChapter && currentChapter.prevUrl) {
          navigateToChapter(currentChapter.prevUrl);
        } else if (e.key === 'ArrowRight' && currentChapter && currentChapter.nextUrl) {
          navigateToChapter(currentChapter.nextUrl);
        }
      });
    }

    // 启动判定
    function start() {
      const urlMatchedChapter =
        profile && typeof profile.isChapterUrl === 'function'
          ? profile.isChapterUrl(urlObj, doc)
          : false;
      const fallbackUrlLooksChapter =
        profile &&
        profile.id === 'biquge' &&
        /\/book\/\d+\/\d+(?:_\d+)?\.html$/i.test(urlObj.pathname);

      if (urlMatchedChapter || fallbackUrlLooksChapter) {
        if (isAutoDisabledForHost()) {
          cleanNonChapterAds();
          ensureFloatingPill();
          return;
        }
        // 99csw 乱序站点优先从缓存/原始 HTML 拉取未经页面脚本半截改动的 DOM，自行完成精确解扰以启用全自动连囤
        if (
          profile &&
          profile.id === '99csw' &&
          doc.querySelector('meta[name="client"]')
        ) {
          fetchAndParseUrl(currentUrl, { cache: 'force-cache' })
            .then((rawChapter) => {
              if (rawChapter && !rawChapter.cfBlocked) {
                renderChapter(rawChapter, { pushState: false });
              } else {
                const fallbackData = extractChapterData(doc, currentUrl, profile, false);
                if (fallbackData && !fallbackData.cfBlocked) {
                  renderChapter(fallbackData, { pushState: false });
                } else {
                  ensureFloatingPill();
                }
              }
            })
            .catch(() => {
              const fallbackData = extractChapterData(doc, currentUrl, profile, false);
              if (fallbackData && !fallbackData.cfBlocked) {
                renderChapter(fallbackData, { pushState: false });
              } else {
                ensureFloatingPill();
              }
            });
          return;
        }
        const extracted = extractChapterData(
          doc,
          currentUrl,
          profile,
          !urlMatchedChapter && fallbackUrlLooksChapter
        );
        if (extracted && !extracted.cfBlocked) {
          renderChapter(extracted, { pushState: false });
        } else {
          // 某些站点（如 99csw / 动态模板）onload 延迟填充内容，稍微重试一次并允许兜底解析
          setTimeout(() => {
            const retryData = extractChapterData(doc, currentUrl, profile, true);
            if (retryData && !retryData.cfBlocked) {
              renderChapter(retryData, { pushState: false });
            } else {
              ensureFloatingPill();
            }
          }, 500);
        }
      } else {
        cleanNonChapterAds();
        if (profile) {
          ensureFloatingPill();
        }
      }
    }

    function safeStart() {
      try {
        start();
      } catch (_) {
        try {
          ensureFloatingPill();
        } catch (__) {}
      }
    }

    if (doc.readyState === 'loading') {
      doc.addEventListener('DOMContentLoaded', safeStart, { once: true });
    } else {
      safeStart();
    }
  }

  const NCRCore = {
    SITE_PROFILES,
    THEMES,
    DEFAULT_SETTINGS,
    matchSiteProfile,
    canonicalizeChapterUrl,
    resolveHref,
    normalizeText,
    stripLeadingIndent,
    isNoiseParagraph,
    isCloudflareChallenge,
    detectCharsetFromBytes,
    decodeHtmlBytes,
    extractBlocksFromContainer,
    extractChapterData,
    RETRY_DELAY_MS,
    RETRY_MAX,
    sleepWithAbort,
    runWithRetry,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = NCRCore;
  } else {
    bootBrowserReader();
  }
})(typeof globalThis !== 'undefined' ? globalThis : window);
