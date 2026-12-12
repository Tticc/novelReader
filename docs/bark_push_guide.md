# Bark 实时通知配置与使用说明

本服务支持通过 **Bark**（App Store 正式版 `https://api.day.app`）向 iPhone 锁屏发送实时通知，并支持点击通知后通过 `novelreader://` URL Scheme 直接跳回侧载版「小说净读」App。

> 无需在 VPS 上自建 `bark-server`，直接复用官方通道 `https://api.day.app` 即可。

---

## 一、从手机端 Bark 获取参数

1. 在 iPhone App Store 安装 **Bark - 给你的手机发推送** 并开启通知权限。
2. 打开 Bark 首页，复制示例链接（如 `https://api.day.app/<你的DeviceKey>/title/body`）中的 **`DeviceKey`**。

---

## 二、配置到 VPS（任选一种方式）

### 方式 1：在「小说净读」iOS App 内直接配置（最方便）
打开 App → **设置 → Bark 实时推送（VPS）**，填入你的 `Bark Key`，点击 **保存配置** 与 **发送 Bark 测试通知**（配置会安全保存在 VPS 的 SQLite 数据库 `app_settings` 表中，不会写入 Git 仓库）。

### 方式 2：通过 Tailscale 接口写入 VPS 数据库
```bash
curl -X POST 'https://dedirock-1027226087.tail4aa29a.ts.net/api/bark/config' \
  -H 'Content-Type: application/json' \
  -d '{"bark_server":"https://api.day.app","bark_key":"<你的DeviceKey>","enabled":true}'
```

### 方式 3：通过 VPS 环境变量配置
在启动服务（如 systemd service）时注入环境变量：
```bash
export NCR_BARK_SERVER="https://api.day.app"
export NCR_BARK_KEY="<你的DeviceKey>"
```

---

## 三、支持的 URL Scheme 跳转路由

- `novelreader://vocab?id=<word_id>`：切到「词本」Tab 并自动定位展开对应单词
- `novelreader://vocab?id=<word_id>&mode=review`：同上，并标记为复习模式定位
- `novelreader://bookshelf`：跳回「书架」Tab 首页
- `novelreader://settings`：跳到「设置」Tab

---

## 四、其他 VPS 任务如何复用 Bark 推送

### 1. 通过本地 HTTP 接口调用（推荐给任意定时任务 / 脚本）
```bash
curl -X POST 'http://100.73.31.5:8090/api/notify/bark' \
  -H 'Content-Type: application/json' \
  -d '{
    "title": "任务通知",
    "body": "书架后台任务已完成",
    "url": "novelreader://bookshelf",
    "group": "NovelReader",
    "ttl": 600
  }'
```

### 2. 在 Python 脚本中直接引入 `bark_notifier.py`
```python
from server.bark_notifier import send_bark_notification

send_bark_notification(
    title="词库更新完成",
    body="点击查看今日词本",
    url="novelreader://vocab?id=12",
    device_key="<你的DeviceKey>",
)
```
