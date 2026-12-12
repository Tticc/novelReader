#!/usr/bin/env python3
"""
通用 Bark 推送通知模块（仅依赖 Python 标准库）。
支持从环境变量或 SQLite app_settings 读取 Bark Server / Device Key，
可用于四六级每日单词推送以及后续任意 VPS 定时/后台任务通知，
并支持传入 url（如 novelreader://vocab?id=123）实现点击通知直接跳回 iOS App。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

DEFAULT_BARK_SERVER = "https://api.day.app"
DEFAULT_BARK_GROUP = "NovelReader"


def normalize_bark_server(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return DEFAULT_BARK_SERVER
    if not val.startswith("http://") and not val.startswith("https://"):
        val = "https://" + val
    return val.rstrip("/")


def mask_bark_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return k[:2] + "*" * max(2, len(k) - 2)
    return f"{k[:4]}****{k[-4:]}"


def parse_bark_endpoint(raw: str) -> tuple[str, str]:
    """兼容传入完整 Bark 推送链接或纯 Device Key，返回 (server_url, device_key)。"""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_BARK_SERVER, ""
    if text.startswith("http://") or text.startswith("https://"):
        import urllib.parse

        parsed = urllib.parse.urlsplit(text)
        server = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
        parts = [p for p in parsed.path.split("/") if p]
        key = parts[0] if parts else ""
        return normalize_bark_server(server), key
    return DEFAULT_BARK_SERVER, text.strip("/")


class BarkNotifier:
    """线程安全的通用 Bark 推送客户端，支持运行时配置持久化与单测注入 sender。"""

    SETTING_SERVER = "bark_server"
    SETTING_KEY = "bark_key"
    SETTING_ENABLED = "bark_enabled"
    SETTING_GROUP = "bark_group"

    def __init__(
        self,
        store=None,
        server_url: str = "",
        device_key: str = "",
        default_group: str = "",
        enabled: bool | None = None,
        sender=None,
    ):
        self._store = store
        self._sender = sender
        self._lock = threading.Lock()
        self._mem_server = (server_url or "").strip()
        self._mem_key = (device_key or "").strip()
        self._mem_group = (default_group or "").strip()
        self._mem_enabled = enabled

    def _read_setting(self, key: str, default: str = "") -> str:
        if self._store is not None and hasattr(self._store, "get_setting"):
            try:
                val = self._store.get_setting(key, "")
                if val != "":
                    return val
            except Exception:
                pass
        return default

    def _raw_config(self) -> dict:
        with self._lock:
            srv = (
                self._mem_server
                or self._read_setting(self.SETTING_SERVER)
                or os.environ.get("NCR_BARK_SERVER", "")
                or DEFAULT_BARK_SERVER
            )
            key = (
                self._mem_key
                or self._read_setting(self.SETTING_KEY)
                or os.environ.get("NCR_BARK_KEY", "")
            )
            # 兼容直接传入完整 https://api.day.app/<key>/... 的情况
            if key and (key.startswith("http://") or key.startswith("https://")):
                parsed_srv, parsed_key = parse_bark_endpoint(key)
                if not self._mem_server and not self._read_setting(self.SETTING_SERVER):
                    srv = parsed_srv
                key = parsed_key

            grp = (
                self._mem_group
                or self._read_setting(self.SETTING_GROUP)
                or os.environ.get("NCR_BARK_GROUP", "")
                or DEFAULT_BARK_GROUP
            )
            if self._mem_enabled is not None:
                enabled = bool(self._mem_enabled)
            else:
                en_raw = self._read_setting(self.SETTING_ENABLED) or os.environ.get(
                    "NCR_BARK_ENABLED", ""
                )
                if en_raw == "":
                    enabled = bool(key.strip())
                else:
                    enabled = en_raw.strip().lower() not in ("0", "false", "no", "off")
            return {
                "bark_server": normalize_bark_server(srv),
                "bark_key": key.strip(),
                "default_group": grp.strip() or DEFAULT_BARK_GROUP,
                "enabled": enabled,
            }

    @property
    def is_configured(self) -> bool:
        return bool(self._raw_config()["bark_key"])

    @property
    def is_active(self) -> bool:
        cfg = self._raw_config()
        return bool(cfg["enabled"] and cfg["bark_key"])

    def get_public_config(self) -> dict:
        cfg = self._raw_config()
        return {
            "configured": bool(cfg["bark_key"]),
            "enabled": bool(cfg["enabled"]),
            "active": bool(cfg["enabled"] and cfg["bark_key"]),
            "bark_server": cfg["bark_server"],
            "bark_key_masked": mask_bark_key(cfg["bark_key"]),
            "default_group": cfg["default_group"],
        }

    def save_config(
        self,
        *,
        bark_server: str | None = None,
        bark_key: str | None = None,
        enabled: bool | None = None,
        default_group: str | None = None,
    ) -> dict:
        cur = self._raw_config()
        new_server = cur["bark_server"]
        new_key = cur["bark_key"]
        new_group = cur["default_group"]
        new_enabled = cur["enabled"]

        if bark_server is not None and bark_server.strip():
            new_server = normalize_bark_server(bark_server)
        if bark_key is not None:
            raw_k = bark_key.strip()
            if raw_k.startswith("http://") or raw_k.startswith("https://"):
                parsed_srv, parsed_key = parse_bark_endpoint(raw_k)
                if bark_server is None or not bark_server.strip():
                    new_server = parsed_srv
                new_key = parsed_key
            else:
                new_key = raw_k.strip("/")
        if default_group is not None and default_group.strip():
            new_group = default_group.strip()
        if enabled is not None:
            new_enabled = bool(enabled)
        elif bark_key is not None and new_key:
            new_enabled = True

        with self._lock:
            if self._store is not None and hasattr(self._store, "set_setting"):
                self._store.set_setting(self.SETTING_SERVER, new_server)
                self._store.set_setting(self.SETTING_KEY, new_key)
                self._store.set_setting(self.SETTING_GROUP, new_group)
                self._store.set_setting(self.SETTING_ENABLED, "1" if new_enabled else "0")
                self._mem_server = ""
                self._mem_key = ""
                self._mem_group = ""
                self._mem_enabled = None
            else:
                self._mem_server = new_server
                self._mem_key = new_key
                self._mem_group = new_group
                self._mem_enabled = new_enabled

        return self.get_public_config()

    def send(
        self,
        title: str,
        body: str = "",
        *,
        url: str = "",
        group: str = "",
        icon: str = "",
        sound: str = "",
        level: str = "",
        badge: int | None = None,
        is_archive: bool | None = None,
        ttl: int | None = None,
        copy_text: str = "",
        automatically_copy: bool = False,
        timeout: float = 10.0,
    ) -> dict:
        cfg = self._raw_config()
        if not cfg["bark_key"]:
            return {"ok": False, "error": "Bark Key 未配置"}
        if not cfg["enabled"]:
            return {"ok": False, "error": "Bark 推送已关闭"}

        clean_title = (title or "").strip()
        clean_body = (body or "").strip() or " "
        if not clean_title and clean_body == " ":
            return {"ok": False, "error": "通知标题和正文不能同时为空"}

        payload: dict = {
            "body": clean_body,
            "group": (group or "").strip() or cfg["default_group"],
        }
        if clean_title:
            payload["title"] = clean_title
        if url and url.strip():
            payload["url"] = url.strip()
        if icon and icon.strip():
            payload["icon"] = icon.strip()
        if sound and sound.strip():
            payload["sound"] = sound.strip()
        if level and level.strip():
            payload["level"] = level.strip()
        if badge is not None:
            payload["badge"] = int(badge)
        if is_archive is not None:
            payload["isArchive"] = "1" if is_archive else "0"
        if ttl is not None and int(ttl) > 0:
            payload["ttl"] = int(ttl)
        if copy_text and copy_text.strip():
            payload["copy"] = copy_text.strip()
        if automatically_copy:
            payload["automaticallyCopy"] = "1"

        endpoint = f"{cfg['bark_server']}/{cfg['bark_key']}"

        try:
            if self._sender is not None:
                resp_obj = self._sender(endpoint, payload, timeout)
                if isinstance(resp_obj, dict):
                    code = int(resp_obj.get("code", 200))
                    ok = 200 <= code < 300
                    return {
                        "ok": ok,
                        "code": code,
                        "message": resp_obj.get("message", "success" if ok else "failed"),
                        "url": payload.get("url", ""),
                    }
                return {"ok": True, "code": 200, "message": "success", "url": payload.get("url", "")}

            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "NovelReader-VPS/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = int(getattr(resp, "status", 200))
                try:
                    parsed = json.loads(raw) if raw else {}
                except Exception:
                    parsed = {}
                code = int(parsed.get("code", status))
                ok = 200 <= code < 300
                return {
                    "ok": ok,
                    "code": code,
                    "message": str(parsed.get("message") or ("success" if ok else raw)),
                    "url": payload.get("url", ""),
                }
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
            return {
                "ok": False,
                "code": int(exc.code),
                "error": f"Bark HTTP {exc.code}: {err_body or exc.reason}",
            }
        except Exception as exc:
            return {"ok": False, "error": f"Bark 请求失败: {exc}"}


def send_bark_notification(
    title: str,
    body: str = "",
    *,
    url: str = "",
    group: str = DEFAULT_BARK_GROUP,
    server_url: str = "",
    device_key: str = "",
    ttl: int | None = None,
) -> dict:
    """供任意外部 VPS 脚本/定时任务直接复用的便捷 Bark 推送函数。"""
    notifier = BarkNotifier(server_url=server_url, device_key=device_key, default_group=group)
    return notifier.send(title=title, body=body, url=url, group=group, ttl=ttl)
