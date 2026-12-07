"""消息元数据持久缓存: 保存消息的 Document 位置信息 (file_reference 等),
跳过重复的 get_messages 往返, 缩短首次播放/拖动进度条的响应时间.

仅在 tgfs.download.message_cache.enabled=true 时启用.
键: (chat_id, message_id) -> 一个 JSON 文件; 内容随消息删除自动失效.
"""

import json
import logging
import os
from dataclasses import asdict
from typing import Optional

from tgfs.reqres import Document, MessageResp

logger = logging.getLogger(__name__)


class MessageMetaStore:
    """按 (chat, message_id) 存储消息元数据到磁盘的简单 KV."""

    def __init__(self, directory: str):
        self._dir = directory
        os.makedirs(directory, exist_ok=True)

    def _path(self, chat: int, message_id: int) -> str:
        return os.path.join(self._dir, str(chat), f"{message_id}.json")

    def _missing_path(self, chat: int, message_id: int) -> str:
        return os.path.join(self._dir, str(chat), f"{message_id}.missing")

    @staticmethod
    def _serialize(message: MessageResp) -> dict:
        return {
            "message_id": message.message_id,
            "text": message.text,
            "date": message.date.isoformat() if message.date else None,
            "document": (
                asdict(message.document) if message.document else None
            ),
        }

    @staticmethod
    def _deserialize(raw: dict) -> MessageResp:
        import datetime

        doc = None
        if d := raw.get("document"):
            doc = Document(
                size=d["size"],
                id=d["id"],
                access_hash=d["access_hash"],
                file_reference=bytes.fromhex(d["file_reference"])
                if isinstance(d["file_reference"], str)
                else d["file_reference"],
                mime_type=d.get("mime_type"),
                file_name=d.get("file_name"),
            )
        date = None
        if raw.get("date"):
            date = datetime.datetime.fromisoformat(raw["date"])
        return MessageResp(
            message_id=raw["message_id"],
            text=raw.get("text", ""),
            document=doc,
            date=date,
        )

    def get(self, chat: int, message_id: int) -> Optional[MessageResp]:
        path = self._path(chat, message_id)
        try:
            with open(path, "r") as f:
                raw = json.load(f)
            return self._deserialize(raw)
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            return None

    def put(self, chat: int, message: MessageResp) -> None:
        path = self._path(chat, message.message_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            raw = self._serialize(message)
            # bytes 不能走 JSON, 提前转成 hex
            if raw.get("document") and isinstance(
                raw["document"].get("file_reference"), (bytes, bytearray)
            ):
                raw["document"]["file_reference"] = bytes(
                    raw["document"]["file_reference"]
                ).hex()
            with open(path, "w") as f:
                json.dump(raw, f)
        except Exception:
            logger.exception("MessageMetaStore put failed")

    def invalidate(self, chat: int, message_id: int) -> None:
        try:
            os.remove(self._path(chat, message_id))
        except OSError:
            pass
        self.clear_missing(chat, message_id)

    # ---- 本地部署补丁: 「消息已不存在」的持久化标记 ----
    # 频道里被删掉的消息, Telegram 永远返回空。原先只在内存里缓存 None,
    # 一重启就全部失效, 大目录里只要有几个这种文件, 每次列表都要为它们
    # 重新发 API 请求并触发限流。落盘成 .missing 标记后重启也不再重试。
    def is_missing(self, chat: int, message_id: int) -> bool:
        return os.path.exists(self._missing_path(chat, message_id))

    def put_missing(self, chat: int, message_id: int) -> None:
        path = self._missing_path(chat, message_id)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("1")
        except OSError:
            pass

    def clear_missing(self, chat: int, message_id: int) -> None:
        try:
            os.remove(self._missing_path(chat, message_id))
        except OSError:
            pass


_store_instance: Optional[MessageMetaStore] = None


def get_message_meta_store() -> Optional[MessageMetaStore]:
    """按配置惰性初始化; 未启用时返回 None."""
    global _store_instance
    if _store_instance is not None:
        return _store_instance
    from tgfs.config import get_config

    cfg = get_config().tgfs.download.message_cache
    if not cfg.enabled:
        return None
    _store_instance = MessageMetaStore(directory=cfg.dir)
    return _store_instance
