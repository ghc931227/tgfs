import os

from collections import defaultdict
from dataclasses import dataclass
from typing import DefaultDict, Generic, Iterable, List, Optional, Tuple, TypeVar

from lru import LRU  # type: ignore

from tgfs.reqres import MessageResp

K = TypeVar("K")
V = TypeVar("V")

# 本地部署补丁: 默认 1024 对几万条消息的频道太小, 大目录的几千个文件会互相冲掉缓存。
# 可用环境变量 TGFS_MESSAGE_CACHE_SIZE 调整。
_MESSAGE_CACHE_SIZE = max(1024, int(os.environ.get("TGFS_MESSAGE_CACHE_SIZE", "65536")))


class MessageCache(Generic[K, V]):
    def __init__(self):
        self._lru = LRU(_MESSAGE_CACHE_SIZE)  # type: LRU[K, V]

    def get(self, key: K) -> Optional[V]:
        return self._lru.get(key)

    def has(self, key: K) -> bool:
        """本地部署补丁: 区分「缓存了 None(消息确实不存在)」与「从未查过」。

        被删除的消息缓存 None 后, has() 为 True, 不再重复发 API 请求。
        """
        return key in self._lru

    def __setitem__(self, key: K, value: V) -> None:
        self._lru[key] = value

    def delete(self, key: K) -> None:
        """本地部署补丁: 彻底移除缓存项 (回填失败时用, 避免残留的 None
        让后续读取把消息误判成不存在)。"""
        try:
            del self._lru[key]
        except KeyError:
            pass

    def __getitem__(self, key: K) -> V:
        return self._lru[key]

    def __contains__(self, key: K) -> bool:
        return key in self._lru

    def gets(self, keys: Iterable[K]) -> List[Optional[V]]:
        return [self.get(key) for key in keys]

    def find_nonexistent(self, keys: Iterable[K]) -> List[K]:
        return [key for key in keys if key not in self._lru]


@dataclass
class ChannelMessageCache:
    id: MessageCache[int, Optional[MessageResp]]
    search: MessageCache[str, Tuple[MessageResp, ...]]


global_message_cache: DefaultDict[int, ChannelMessageCache] = defaultdict(
    lambda: ChannelMessageCache(
        id=MessageCache[int, Optional[MessageResp]](),
        search=MessageCache[str, Tuple[MessageResp, ...]](),
    )
)


def channel_cache(channel_id: int) -> ChannelMessageCache:
    return global_message_cache[channel_id]
