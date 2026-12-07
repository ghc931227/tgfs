"""磁盘字节缓存: 重复拖动进度条时复用已下载的分段, 避免重复回源 Telegram.

按 (message_id, chunk 对齐区间) 存储; 索引持久化到 index.json, 支持 LRU 淘汰,
重启后仍可命中. 仅在 tgfs.download.byte_cache.enabled=true 时启用.

缓存语义:
- 键: (chat_id, message_id, chunk_index); 一个 chunk 默认 chunk_kb KB
- 值: 该 chunk 的原始字节, 文件名 "<chat>/<msg>/<chunk_idx>"
- 淘汰: 超出 size_mb 后按 LRU 顺序删除文件并更新索引
- 一致性: 不做强校验; 命中失败时回源下载, 下载成功后回填
"""

import asyncio
import json
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

INDEX_FILE = "index.json"


@dataclass
class _Entry:
    size: int
    mtime: float


class ByteCache:
    """磁盘 LRU 字节缓存. 线程不安全, 需在 async 环境下串行使用."""

    def __init__(self, directory: str, max_bytes: int, chunk_size: int = 1024 * 1024):
        self._dir = directory
        self._max_bytes = max_bytes
        self._chunk_size = chunk_size  # 分块大小, 与调用方 chunk 对齐最省 IO
        self._entries: "OrderedDict[Tuple[int, int, int], _Entry]" = OrderedDict()
        self._lock = asyncio.Lock()
        self._loaded = False
        os.makedirs(directory, exist_ok=True)

    @property
    def chunk_size(self) -> int:
        return self._chunk_size

    def _path(self, chat: int, message_id: int, chunk_idx: int) -> str:
        return os.path.join(self._dir, str(chat), str(message_id), f"{chunk_idx}.bin")

    def _index_path(self) -> str:
        return os.path.join(self._dir, INDEX_FILE)

    async def _load_index(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self._index_path(), "r") as f:
                raw = json.load(f)
            for key, entry in raw.get("entries", []):
                chat, message_id, chunk_idx = key
                self._entries[(chat, message_id, chunk_idx)] = _Entry(
                    size=entry["size"], mtime=entry["mtime"]
                )
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("ByteCache index load failed, starting empty")
            self._entries.clear()

    def _save_index(self) -> None:
        tmp = self._index_path() + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(
                    {
                        "entries": [
                            (list(k), {"size": v.size, "mtime": v.mtime})
                            for k, v in self._entries.items()
                        ]
                    },
                    f,
                )
            os.replace(tmp, self._index_path())
        except Exception:
            logger.exception("ByteCache index save failed")

    async def _evict_if_needed(self, incoming: int) -> None:
        """确保新增 incoming 字节后总占用不超过上限."""
        total = sum(e.size for e in self._entries.values()) + incoming
        while total > self._max_bytes and self._entries:
            (k, entry) = next(iter(self._entries.items()))
            # 只删除成功移除文件的条目, 文件缺失时仍然移除索引
            try:
                path = self._path(*k)
                if os.path.exists(path):
                    os.remove(path)
                total -= entry.size
            except OSError:
                pass
            self._entries.pop(k)

    async def get_chunk(
        self, chat: int, message_id: int, chunk_idx: int
    ) -> Optional[bytes]:
        """读取一个缓存块; 命中后刷新 LRU 位置."""
        async with self._lock:
            await self._load_index()
            key = (chat, message_id, chunk_idx)
            entry = self._entries.get(key)
            if not entry:
                return None
            path = self._path(*key)
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                self._entries.pop(key, None)
                return None
            entry.mtime = time.time()
            self._entries.move_to_end(key)
            return data

    async def put_chunk(
        self, chat: int, message_id: int, chunk_idx: int, data: bytes
    ) -> None:
        """写入一个缓存块, 超出容量时按 LRU 淘汰."""
        if not data:
            return
        async with self._lock:
            await self._load_index()
            await self._evict_if_needed(len(data))
            key = (chat, message_id, chunk_idx)
            path = self._path(*key)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                with open(path, "wb") as f:
                    f.write(data)
            except OSError:
                return
            self._entries[key] = _Entry(size=len(data), mtime=time.time())
            self._entries.move_to_end(key)
            self._save_index()

    async def clear_message(self, chat: int, message_id: int) -> None:
        """本地部署补丁: 某条消息的内容被就地替换后, 必须丢掉它的字节缓存。

        置顶的 metadata.json 就是通过 edit_message_media 反复替换内容的,
        消息 ID 不变但内容变了。字节缓存按 (chat, message_id, chunk_idx) 存,
        没有版本号, 不清理就会把旧内容的前 2MB 和新内容的后半段拼在一起,
        读出来是损坏的 JSON, 服务直接起不来。
        """
        async with self._lock:
            await self._load_index()
            prefix = (chat, message_id)
            doomed = [k for k in self._entries if k[0] == chat and k[1] == message_id]
            for k in doomed:
                try:
                    os.remove(self._path(*k))
                except OSError:
                    pass
                self._entries.pop(k, None)
            if doomed:
                self._save_index()

    async def clear(self) -> None:
        async with self._lock:
            self._entries.clear()
            try:
                import shutil

                shutil.rmtree(self._dir, ignore_errors=True)
                os.makedirs(self._dir, exist_ok=True)
            except Exception:
                logger.exception("ByteCache clear failed")
            self._save_index()


_cache_instance: Optional[ByteCache] = None


def get_byte_cache() -> Optional[ByteCache]:
    """按配置惰性初始化缓存实例; 未启用时返回 None."""
    global _cache_instance
    if _cache_instance is not None:
        return _cache_instance
    from tgfs.config import get_config

    cfg = get_config().tgfs.download.byte_cache
    if not cfg.enabled:
        return None
    _cache_instance = ByteCache(
        directory=cfg.dir,
        max_bytes=cfg.size_mb * 1024 * 1024,
    )
    return _cache_instance
