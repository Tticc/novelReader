# 小说净读器 (Novel Clean Reader)

> **当前版本：v1.4.12（Safari 原生根滚动 + 末页留白 + 30/20/50 热区 + 短章续囤 + biquge.tw 移动版与 CSP 兼容）**  
> 让 iPhone Safari 原生处理网页请求、Cloudflare 人机验证与页面 JS 解码，由用户脚本在本地完成**去广告、正文提纯、护眼重排版与后台无刷新翻章**，并配合 VPS（Tailscale 内网 `100.73.31.5:8090`）实现**统一书架、跨设备进度同步与章节离线缓存**。

---

## 一、核心功能特性

- **原生过盾、免代理冲突**：所有抓取与翻页请求均由 iPhone Safari 在原域名上下文发起，无需依赖服务器转发，天然兼容 `69shuba.com`、`99csw.com`、`biquge.tw` 等带 Cloudflare 防护的站点。
- **精准去广告与正文提纯**：
  - 自动清除页内广告容器、悬浮弹窗、分享模板、`display:none` 隐藏水印，以及常见防盗/求票/网址提示段落。
  - 首段若与章节标题重复会自动去重。
  - 支持文章配图保留（如 `fengmr.com` 缠论配图，并自动解析懒加载 `data-src`）。
- **后台静默预读与无刷新翻章**：
  - 阅读当前章节时自动在后台静默拉取下一章 HTML，按目标站编码（如 `UTF-8`、`GB18030` / `GBK`）准确解码并解析缓存。
  - 点击「下一章」时零白屏秒切，同步通过 `history.pushState` 更新浏览器地址栏与历史记录。
  - 针对 `99csw.com` 的 `meta[name="client"]` 乱序机制会自动安全回退到原生翻页，确保段落顺序 100% 正确；若后台预读遇到 Cloudflare 验证过期，点击下一章时也会自动跳转原页以便手动过盾。
- **专为 iPhone Safari 竖屏触控打造**：
  - 完美适配刘海屏 / 灵动岛与底部 Home Indicator 安全区（`env(safe-area-inset-*)`），自动同步 Safari 顶部状态栏背景色（`theme-color`）与阅读纸色无缝融合。
  - **4 套护眼配色**：羊皮纸（默认）、豆沙绿、纯净白、OLED 纯黑夜间模式。
  - **排版记忆**：支持字号（14–28px）、行距、左右边距、字体（苹方黑/宋体/楷体）、首行缩进、自动净读开关等设置本地持久化保存。
  - **触控交互**：轻点屏幕中间唤出/隐藏工具栏；点按屏幕下/上方平滑翻屏；章末提供「上一章 / 目录 / 下一章」大按钮；内置**最近阅读（本机书架）**。
  - **一键回原网页**：随时切回原始站点页面（右下角保留「净读」悬浮胶囊可一键返回）。

---

## 二、支持站点清单

| 站点 | 匹配域名 | 特性说明 |
|---|---|---|
| **69书吧** | `69shuba.com` / `69shuba.cx` / `69yuedu.net` / `69shu.com` | 适配 `.txtnav` 正文、`GB18030` 编码、`.page1` 翻页及广告清理 |
| **全本小说网** | `quanben.io` | 适配 `#content` 正文、`.list_page` 翻页与后台秒切 |
| **九九藏书网** | `99csw.com` | 等待前端重排完成后提纯 `#content`，自动识别 `meta[name="client"]` 防止乱序 |
| **笔趣阁** | `biquge.tw` | 适配 `#content` / `#chaptercontent` 与 `.bottem` 翻页 |
| **枫之羁绊** | `fengmr.com` | 适配 WordPress 文章页 `.single-content`，去推广并保留文章配图 |
| **通用兜底引擎** | 已匹配域名下未覆盖的页面结构 | 通过正文密度算法自动识别主文章区与上下章链接 |

> 若想在其他任意小说网站使用通用兜底模式，可在脚本头部 `@match` 区域增加对应域名（或添加 `// @match        *://*/*` 后配合设置里的「自动/仅手动」开关使用）。

---

## 三、iPhone Safari 安装步骤（使用开源扩展 Userscripts）

1. **安装 Safari 扩展**：
   - 在 iPhone App Store 搜索并安装免费开源的 **Userscripts**（开发者为 `quoid`，图标为蓝色 `</>`）。
2. **在系统设置中开启 Safari 扩展权限**：
   - 打开 iPhone **设置 → App → Safari 浏览器 → 扩展 → Userscripts**。
   - 打开扩展开关，并在权限设置中对需要阅读的网站（或「所有网站」）选择 **允许**。
3. **导入本脚本**：
   - 打开 **Userscripts** App，查看它设置的脚本存放目录（通常建议在 **文件 App → iCloud 云盘** 下新建一个 `Userscripts` 文件夹，并在 App 内选择该目录）。
   - 将本仓库的 [novel-clean-reader.user.js](novel-clean-reader.user.js) 放入该目录（可通过隔空投送 AirDrop、iCloud 同步或任意方式保存到该文件夹，确保文件名以 `.user.js` 结尾）。
4. **验证生效**：
   - 用 iPhone Safari 打开任意一篇支持的章节页（例如 `https://www.quanben.io/n/aoshidanshen/1.html` 或 `https://www.69shuba.com/...`）。
   - 若页面先出现 Cloudflare「Just a moment...」，请正常完成一次人机验证；进入正文页后脚本会自动展开全屏护眼净读界面。
   - 若未自动进入，可点击 Safari 地址栏左侧扩展图标 → **Userscripts** 确认脚本已勾选启用。

---

## 四、使用小贴士

- **唤出设置与书架**：阅读时轻点屏幕**中间区域**即可显示/隐藏顶部与底部工具栏；点击右上角 **「设置」** 可调节主题、字号、字体、边距等。
- **目录页与详情页**：进入非章节页时脚本不会强行接管，仅轻量隐藏常见横幅广告，并在右下角保留一个小的 **「净读」** 按钮（需要时可手动触发）。
- **关闭某站自动净读**：在设置面板底部可切换「打开当前域名自动净读 → 仅手动」，以后访问该站点将只在点击右下角「净读」按钮时才开启阅读界面。

---

## 五、文件结构与本地测试

- [novel-clean-reader.user.js](novel-clean-reader.user.js)：Safari 用户脚本主文件（零外部依赖，浏览器与 Node 兼容）。
- [server/bookshelf_server.py](server/bookshelf_server.py)：VPS 轻量书架与进度同步服务端（纯 Python 标准库 + SQLite）。
- [tests/test-parser.mjs](tests/test-parser.mjs)：JS 端解析与编码解码单元测试套件。
- [tests/test_bookshelf_server.py](tests/test_bookshelf_server.py)：VPS 书架服务端单元测试套件。

本地运行 JS 语法校验与单元测试（需 Node.js）：

```powershell
node --check novel-clean-reader.user.js
node tests/test-parser.mjs
```

---

## 六、VPS 书架与进度同步（第二步）

- **书架首页（仅限 Tailscale 内网访问）**：`http://100.73.31.5:8090/`
- **一键下载/更新最新版脚本**：`http://100.73.31.5:8090/script`
- **用法说明**：
  1. **开启自动存即全部囤完（支持断点续囤）**：每本书正文页书名右侧自带 **「自动存: 关/开」** 开关（也可以在「书架」抽屉顶部切换）。开启后默认自动把后续**全部章节**按温柔限速（~0.9 秒/章）一直囤到全书末尾（不覆盖当前阅读进度）；下次重新打开本书会自动向 VPS 查询已缓存列表并从断点继续囤，绝不重复抓已存章节。可在「设置 → 自动存囤章策略」切换为 `全部囤完 / 向后 20 章 / 向后 50 章 / 仅存已读`。
  2. **一键批量囤后续全本**：点「书架」抽屉里的 **「囤后续 20 章」** 或 **「囤后续全本」**（每章间隔约 1 秒防原站限流，遇到 Cloudflare 质检会自动暂停并提示）。
  3. **多章离线阅读器**：在任意设备通过 Tailscale 打开 `http://100.73.31.5:8090/`，每本书显示 **「已离线 X 章」**，点击 **「离线目录」** 或 **「离线续读」** 即可像本地电子书一样 **「上一章 / 目录 / 下一章」** 连续离线阅读。
- **VPS 运维常用命令**（服务名：`novel-bookshelf.service`，内存上限 `100M`）：

```powershell
ssh dedirock "systemctl status novel-bookshelf.service"
ssh dedirock "systemctl restart novel-bookshelf.service"
```
