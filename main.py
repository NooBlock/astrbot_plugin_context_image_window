"""上下文图片窗口插件。

多模态直传时，group_chat_plus 只把当前消息自带的图片送进请求，历史消息里的
图片在上下文里只剩 [图片] / [图片(未识别)] 占位。用户用关键词/@ 追问
“上面那张图”时，回复模型其实拿不到任何像素。

本插件独立记录每个会话最近出现的图片引用（只记引用，不下载、不调模型），
在 on_llm_request 阶段（group_chat_plus 的 priority=-1 钩子之后执行）判断：
  - 本轮请求没有图片（当前消息没图、也没引用图）；
  - 当前文本命中指代词（图/图片/上面/那张/看看/评价…）；
  - 窗口里有未过期的图片；
就把最近 N 张解析成本地路径补进 req.image_urls，并加一句系统提示。
图片压缩与动图 3×3 拼图仍由核心的 prepare_request_images 处理。

不修改 group_chat_plus，因此群聊插件升级不会覆盖本插件。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Reply
from astrbot.api.star import Context, Star

DEFAULT_TRIGGER_REGEX = r"图|图片|上图|上面那张|那张图|这张图|截图|看看|评价|发的图"
HINT = (
    "\n\n[系统提示：本轮附图来自最近消息，是对用户“上面那张图/截图”指代的补充，"
    "不是本条消息自带的图片；如果图片内容与当前问题无关，忽略即可。]"
)
VISION_STATE_NOTE = (
    "\n\n【图片状态】本轮请求确实附带图片，你能直接看到。不要声称自己“没有识图功能/看不到图”；"
    "认不出具体角色或出处时，可以如实说认不出或搜不到，但不要否认能看到图片。"
)
REQUEST_MARKER = "_group_chat_plus_request"


def _cfg(config: Any, key: str, default: Any = None) -> Any:
    """读取插件配置，兼容 dict 与 AstrBotConfig。"""
    if config is None:
        return default
    try:
        value = config.get(key, default)
    except Exception:
        value = getattr(config, key, default)
    return default if value is None else value


class ContextImageWindowPlugin(Star):
    """记录最近图片并在指代追问时补进 LLM 请求。"""

    def __init__(self, context: Context, config: Any = None):
        super().__init__(context)
        self.config = config
        # chat_key -> [{ref: Image, ts: float, message_id: str, sender: str}]
        self._windows: dict[str, list[dict[str, Any]]] = {}

    @staticmethod
    def _chat_key(event: AstrMessageEvent) -> str:
        """返回会话唯一键（platform:type:session）。"""
        try:
            key = event.unified_msg_origin
            if key:
                return str(key)
        except Exception:
            pass
        return f"{event.get_platform_name()}:{event.get_session_id()}"

    @staticmethod
    def _sender_id(event: AstrMessageEvent) -> str:
        """安全获取发送者 ID。"""
        try:
            return str(event.get_sender_id())
        except Exception:
            return ""

    def _enabled_for(self, event: AstrMessageEvent) -> bool:
        """判断当前会话类型是否启用本插件。"""
        if not _cfg(self.config, "enabled", True):
            return False
        try:
            if event.is_private_chat():
                return bool(_cfg(self.config, "enable_private", True))
        except Exception:
            pass
        return bool(_cfg(self.config, "enable_group", True))

    def _prune(self, key: str, now: float) -> None:
        """清理过期引用，避免内存一直涨。"""
        ttl = max(1, int(_cfg(self.config, "ttl_seconds", 300)))
        window = self._windows.get(key)
        if not window:
            return
        self._windows[key] = [item for item in window if now - item["ts"] <= ttl]
        if not self._windows[key]:
            self._windows.pop(key, None)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize)
    async def record_recent_images(self, event: AstrMessageEvent) -> None:
        """记录图片引用，并在纯文本追问时把最近图片注入当前消息。

        图片消息：只保存组件引用与时间戳，不下载、不调用视觉模型。
        纯文本消息：命中“图/上面/那张/看看/评价”等指代时，把窗口里最近的
        N 张图片作为 Image 组件挂到当前消息链上。这样 group_chat_plus 的
        图处理、决策 AI、回复 AI 都能拿到图，不依赖 on_llm_request 钩子。

        Args:
            event: 当前消息事件。
        """
        if not self._enabled_for(event):
            return
        msg_obj = getattr(event, "message_obj", None)
        chain = getattr(msg_obj, "message", None)
        if not chain:
            return
        # 跳过机器人自己发出的消息，避免把机器人配图当成用户上下文
        sender_id = self._sender_id(event)
        try:
            self_id = str(event.get_self_id())
        except Exception:
            self_id = ""
        if sender_id and sender_id == self_id:
            return

        now = time.time()
        key = self._chat_key(event)
        self._prune(key, now)

        images = [comp for comp in chain if isinstance(comp, Image)]
        max_keep = max(1, int(_cfg(self.config, "max_keep", 8)))
        window = self._windows.setdefault(key, [])
        if images:
            for image in images:
                window.append(
                    {
                        "ref": image,
                        "ts": now,
                        "message_id": str(getattr(msg_obj, "message_id", "")),
                        "sender": self._sender_id(event),
                    }
                )
            if len(window) > max_keep:
                del window[: len(window) - max_keep]
            logger.debug(
                f"[上下文图片窗口] 记录 {len(images)} 张图片引用"
                f"（会话 {key}，窗口 {len(window)} 张）"
            )
            return

        # 纯文本消息：命中指代时把最近图片注入当前消息链。
        # 决策 AI 直接调 provider.text_chat，不经过 on_llm_request 钩子；
        # 只有把图挂到当前消息上，决策阶段才看得到图、不会因为“没图”而拒回。
        if self._chain_has_image(chain):
            return
        text = self._text_of(event)
        if not text or not self._matches_reference(text):
            return
        if not window:
            return
        max_attach = max(1, int(_cfg(self.config, "max_attach", 2)))
        injected = 0
        for item in window[-max_attach:]:
            chain.append(self._clone_image(item["ref"]))
            injected += 1
        if injected:
            event.set_extra("_context_image_window_injected", True)
            logger.info(
                f"[上下文图片窗口] 向当前消息注入 {injected} 张最近图片"
                f"（会话 {key}，文本：{text[:20]}…）"
            )

    @staticmethod
    def _clone_image(image: Image) -> Image:
        """复制一个图片组件，避免多条消息共用同一个可变对象。"""
        return Image(
            file=getattr(image, "file", "") or "",
            url=getattr(image, "url", "") or "",
            path=getattr(image, "path", "") or "",
        )

    @staticmethod
    def _chain_has_image(chain: list[Any]) -> bool:
        """消息链（含引用链）里是否已经有图。"""
        for comp in chain:
            if isinstance(comp, Image):
                return True
            if isinstance(comp, Reply):
                for sub in getattr(comp, "chain", None) or []:
                    if isinstance(sub, Image):
                        return True
        return False

    @staticmethod
    def _text_of(event: AstrMessageEvent) -> str:
        """安全获取当前消息文本。"""
        try:
            return event.get_message_str() or ""
        except Exception:
            return ""

    def _matches_reference(self, text: str) -> bool:
        """文本是否命中图片指代替换词。"""
        pattern = str(_cfg(self.config, "trigger_regex", DEFAULT_TRIGGER_REGEX) or "")
        try:
            return bool(re.search(pattern, text))
        except re.error:
            return False

    @staticmethod
    def _append_note(req: Any, note: str) -> None:
        """向请求 prompt 追加提示，已存在则跳过，避免重复注入。"""
        prompt = getattr(req, "prompt", "") or ""
        if note.strip() and note.strip() in prompt:
            return
        req.prompt = prompt + note

    @filter.on_llm_request(priority=-1000)
    async def attach_recent_images(self, event: AstrMessageEvent, req: Any) -> None:
        """命中指代且本轮没有图片时，把最近图片补进请求。

        本轮已经有图片（当前消息自带/引用图）时，只补一句“图片状态”提示，
        避免模型明明看到了图却声称自己没有识图功能。

        Args:
            event: 当前消息事件。
            req: 即将发送的 ProviderRequest（只改 image_urls / prompt）。
        """
        if not self._enabled_for(event):
            return
        if _cfg(self.config, "require_group_chat_plugin", True) and not event.get_extra(
            REQUEST_MARKER, False
        ):
            logger.debug("[上下文图片窗口] 跳过：请求不带 group_chat_plus 标记")
            return
        existing_images = list(getattr(req, "image_urls", None) or [])
        # 当前消息/引用图已经有图时不再补旧图，但要纠正“看不到图”的错误自我描述
        if existing_images:
            self._append_note(req, VISION_STATE_NOTE)
            logger.debug(
                f"[上下文图片窗口] 本轮已有 {len(existing_images)} 张图，仅追加图片状态提示"
            )
            return

        text = ""
        try:
            text = event.get_message_str() or ""
        except Exception:
            text = ""
        if not text:
            logger.debug("[上下文图片窗口] 跳过：当前消息文本为空")
            return

        pattern = str(_cfg(self.config, "trigger_regex", DEFAULT_TRIGGER_REGEX) or "")
        try:
            if not re.search(pattern, text):
                logger.debug(f"[上下文图片窗口] 跳过：文本未命中指代（{text[:20]}…）")
                return
        except re.error:
            return

        now = time.time()
        key = self._chat_key(event)
        self._prune(key, now)
        window = self._windows.get(key) or []
        if not window:
            logger.info(
                f"[上下文图片窗口] {key} 命中指代但窗口为空，无法补图"
                f"（文本：{text[:20]}…）"
            )
            return

        max_attach = max(1, int(_cfg(self.config, "max_attach", 2)))
        paths: list[str] = []
        for item in window[-max_attach:]:
            try:
                path = await asyncio.wait_for(
                    item["ref"].convert_to_file_path(), timeout=4
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[上下文图片窗口] 解析图片失败，跳过: {exc}")
                continue
            if path and os.path.isfile(path) and path not in paths:
                paths.append(path)

        if not paths:
            logger.warning(
                f"[上下文图片窗口] {key} 命中指代但图片解析失败/文件过期"
                f"（窗口 {len(window)} 张）"
            )
            return

        req.image_urls = existing_images + paths
        self._append_note(req, VISION_STATE_NOTE + HINT)
        logger.info(
            f"[上下文图片窗口] 为 {key} 补 {len(paths)} 张最近图片"
            f"（触发文本：{text[:20]}…）"
        )
