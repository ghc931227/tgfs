from collections import defaultdict
from typing import Dict, List, Optional

from asgidav.member import Member

MaybeMember = Optional[Member]


def _invalidate_propfind(path: str) -> None:
    """本地部署补丁: 目录内容变更时, 同步失效 asgidav 的 PROPFIND 渲染缓存。

    path 为 per-client 相对路径 (如 /2022/09), asgidav 侧用后缀匹配
    失效各客户端前缀 (/default/2022/09 等) 的相关条目。
    """
    try:
        from asgidav.app import invalidate_propfind_cache

        invalidate_propfind_cache(path)
    except Exception:
        pass


def _parent_path(path: str) -> str:
    parts = FSCache.split_path(path)
    if len(parts) <= 1:
        return "/"
    return "/" + "/".join(parts[1:-1])


class FSCache:
    def __init__(self, value: MaybeMember = None):
        self._cache: Dict[str, FSCache] = defaultdict(FSCache)
        self._value: MaybeMember = value

    @staticmethod
    def split_path(path: str) -> List[str]:
        path = path.strip("/")
        if path == "":
            return [""]
        return ["", *path.split("/")]

    def __get(self, parts: List[str]) -> "FSCache":
        if not parts:
            return self
        return self._cache[parts[0]].__get(parts[1:])

    def get(self, parts: str) -> MaybeMember:
        return self.__get(self.split_path(parts))._value

    def __set(self, path: List[str], value: MaybeMember):
        if len(path) == 1:
            self._cache[path[0]] = FSCache(value)
        else:
            self._cache[path[0]].__set(path[1:], value)

    def set(self, path: str, value: MaybeMember):
        self.__set(self.split_path(path), value)

    def reset(self, path: str):
        parts = self.split_path(path)
        self.__set(parts, None)
        _invalidate_propfind(path)
        _invalidate_propfind(_parent_path(path))

    def reset_parent(self, path: str):
        parts = self.split_path(path)
        self.__set(parts[:-1], None)
        _invalidate_propfind(_parent_path(path))


gfc: Dict[str, FSCache] = {}
