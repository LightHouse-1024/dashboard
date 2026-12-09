"""本机专属 AI 配置与调用。

配置文件固定在项目目录下的 ai.local.json，不进入 Git 和 Docker 镜像。
接口只允许本机访问，避免公司实例意外暴露个人 Key。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

SETTINGS_PATH = Path(__file__).resolve().parent / "ai.local.json"

DEFAULT_SETTINGS = {
    "enabled": False,
    "base_url": "",
    "api_key": "",
    "model": "",
    "max_tokens": 1500,
    "timeout": 60,
}


class AIError(RuntimeError):
    """AI 调用或配置错误，消息可直接展示给用户。"""


def load_ai_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return settings
    if isinstance(raw, dict):
        for key in settings:
            if key in raw:
                settings[key] = raw[key]
    return settings


def save_ai_settings(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("配置格式不正确")
    settings = load_ai_settings()

    if "base_url" in payload:
        settings["base_url"] = str(payload.get("base_url") or "").strip().rstrip("/")
    if "model" in payload:
        settings["model"] = str(payload.get("model") or "").strip()
    if "enabled" in payload:
        settings["enabled"] = bool(payload.get("enabled"))
    if isinstance(payload.get("api_key"), str) and payload["api_key"].strip():
        settings["api_key"] = payload["api_key"].strip()
    if payload.get("clear_key"):
        settings["api_key"] = ""
    if payload.get("max_tokens") is not None:
        try:
            settings["max_tokens"] = max(256, min(int(payload["max_tokens"]), 4096))
        except (TypeError, ValueError):
            raise ValueError("最大输出 token 需要是数字") from None
    if payload.get("timeout") is not None:
        try:
            settings["timeout"] = max(10, min(int(payload["timeout"]), 180))
        except (TypeError, ValueError):
            raise ValueError("超时时间需要是数字") from None

    if settings["enabled"]:
        if not settings["base_url"].startswith(("http://", "https://")):
            raise ValueError("启用前请填写以 http:// 或 https:// 开头的接口地址")
        if not settings["model"]:
            raise ValueError("启用前请填写模型名称")
        if not settings["api_key"]:
            raise ValueError("启用前请填写 API Key")

    temp_path = SETTINGS_PATH.with_suffix(".tmp")
    try:
        temp_path.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temp_path, SETTINGS_PATH)
        try:
            os.chmod(SETTINGS_PATH, 0o600)
        except OSError:
            pass
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
    return settings


def mask_api_key(api_key: str) -> str:
    if not api_key:
        return ""
    if len(api_key) <= 8:
        return "*" * len(api_key)
    return f"{api_key[:3]}****{api_key[-4:]}"


def settings_for_client(settings: dict) -> dict:
    return {
        "enabled": bool(settings.get("enabled")),
        "configured": bool(settings.get("api_key")),
        "base_url": settings.get("base_url", ""),
        "model": settings.get("model", ""),
        "max_tokens": settings.get("max_tokens", 1500),
        "key_masked": mask_api_key(settings.get("api_key", "")),
    }


def chat_completion(settings: dict, messages: list[dict], max_tokens: int | None = None) -> str:
    if not settings.get("enabled"):
        raise AIError("AI 功能未启用")
    api_key = settings.get("api_key") or ""
    if not api_key:
        raise AIError("还没有配置 API Key")
    base_url = (settings.get("base_url") or "").rstrip("/")
    model = settings.get("model") or ""
    if not base_url.startswith(("http://", "https://")):
        raise AIError("接口地址无效")
    if not model:
        raise AIError("还没有配置模型名称")

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": max_tokens or int(settings.get("max_tokens") or 1500),
        "stream": False,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=int(settings.get("timeout") or 60)) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(detail)
            detail = (parsed.get("error") or {}).get("message") or detail
        except (ValueError, AttributeError):
            pass
        raise AIError(f"AI 接口返回 {exc.code}：{str(detail)[:300]}") from exc
    except urllib.error.URLError as exc:
        raise AIError(f"无法连接 AI 接口：{exc.reason}") from exc
    except TimeoutError as exc:
        raise AIError("AI 接口请求超时") from exc

    try:
        data = json.loads(body)
        content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    except (ValueError, AttributeError, IndexError):
        raise AIError("AI 返回格式无法解析") from None
    if not content.strip():
        raise AIError("AI 返回内容为空")
    return content.strip()
