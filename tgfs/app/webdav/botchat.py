"""
BotChatFolder / BotChatResource - 虚拟 WebDAV 只读目录 (本部署新增功能)

把任意 Telegram 对话(如搜索 bot 的私聊、别的频道)里的文件消息直接挂载为
WebDAV 只读目录:
  - 目录列表 = 该对话中的 document 消息 (文件名 = <消息ID>-<原始文件名>)
  - 下载 = 用用户账号登录态按需流式拉取, 不落盘、不转存、不占双份流量

配置方式 (二选一, config.yaml 优先):
    1) config.yaml 的 telegram 段 (推荐, 与 private_file_channel 同级):
        botchat:
          - "显示名1:chat_id1"
          - name: 显示名2
            chat_id: 123456
    2) serve.sh 中 export 环境变量 (后备方式):
        TGFS_BOTCHAT="显示名1:chat_id1,显示名2:chat_id2"

chat_id 约定:
    - 正数   -> 频道 (PeerChannel)
    - 负数   -> 用户/bot 私聊 (PeerUser, telethon.py 中按此约定解析)
不设置或为空则不挂载任何虚拟目录。
"""

import asyncio
import logging
import mimetypes
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from asgidav.folder import Folder
from asgidav.resource import Resource as _Resource
from tgfs.reqres import DownloadFileReq, FileContent

logger = logging.getLogger(__name__)

LIST_TTL_SECONDS = 60      # 目录列表缓存时长(秒)
LIST_LIMIT_DEFAULT = 200   # 默认最多列出最近多少条文件消息
DOWNLOAD_CHUNK_KB = 1024   # 下载块大小 (KB), 与默认下载配置一致


def _safe_filename(name: str) -> str:
    """与 scanner.py 相同的文件名清洗规则"""
    name = re.sub(r"[\r\n]+", " ", name).strip()
    name = name.replace("/", "_").replace("\\", "_")
    name = name.lstrip("-").strip()
    return name or "unnamed"


def _parse_botchat_env() -> List[Tuple[str, int]]:
    """解析 TGFS_BOTCHAT 环境变量 -> [(显示名, chat_id), ...]"""
    raw = os.environ.get("TGFS_BOTCHAT", "").strip()
    if not raw:
        return []
    result: List[Tuple[str, int]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item or ":" not in item:
            logger.warning(f"Ignoring invalid TGFS_BOTCHAT item: {item!r}")
            continue
        name, _, chat_id = item.rpartition(":")
        try:
            result.append((name.strip(), int(chat_id.strip())))
        except ValueError:
            logger.warning(f"Ignoring invalid TGFS_BOTCHAT chat id: {item!r}")
    return result


def _parse_botchat_config() -> List[Tuple[str, int]]:
    """从 config.yaml (telegram.botchat) 读取虚拟目录配置, 优先于环境变量"""
    try:
        from tgfs.config import get_config

        return [(item.name, item.chat_id) for item in get_config().telegram.botchat]
    except Exception as e:
        logger.debug(f"Read botchat from config.yaml failed: {e}")
        return []


class _Entry:
    """对话中的一条文件消息"""

    __slots__ = ("message_id", "name", "webdav_name", "size", "mime", "date_ms")

    def __init__(self, message_id: int, raw_name: str, size: int, mime: Optional[str], date_ms: int):
        self.message_id = message_id
        self.name = raw_name
        # 消息 ID 前缀保证唯一性 (对话里可能存在同名文件)
        self.webdav_name = f"{message_id}-{_safe_filename(raw_name)}"
        self.size = size
        self.mime = mime
        self.date_ms = date_ms


class BotChatResource(_Resource):
    """虚拟目录下的文件: 只读, 按需流式下载"""

    def __init__(self, folder: "BotChatFolder", entry: _Entry):
        super().__init__(f"/{folder.name}/{entry.webdav_name}")
        self._folder = folder
        self._entry = entry

    async def content_type(self) -> str:
        if self._entry.mime:
            return self._entry.mime
        if guessed := mimetypes.guess_type(self._entry.name)[0]:
            return guessed
        return "application/octet-stream"

    async def content_length(self) -> int:
        return self._entry.size

    async def display_name(self) -> str:
        return self._entry.webdav_name

    async def creation_date(self) -> int:
        return self._entry.date_ms

    async def last_modified(self) -> int:
        return self._entry.date_ms

    async def get_content(self, begin: int = 0, end: int = -1) -> FileContent:
        size = self._entry.size
        # 上层约定: end 为排他边界; -1 表示到文件末尾
        if end < 0 or end > size:
            end = size
        begin = max(0, begin)

        if begin >= end or size <= 0:
            async def empty() -> FileContent:
                yield b""

            return empty()

        # 走 telethon.py 的 download_file (负数 chat -> PeerUser),
        # 每次都重新拉取消息, 天然规避 file_reference 过期问题,
        # 且自带并行分段预取补丁
        await self._folder.ensure_peer()  # 确保 session 缓存里有该对话实体
        resp = await self._folder.api.download_file(
            DownloadFileReq(
                chat=self._folder.chat_id,
                message_id=self._entry.message_id,
                begin=begin,
                end=end - 1,  # DownloadFileReq 的 end 是闭区间
                chunk_size=DOWNLOAD_CHUNK_KB,
            )
        )
        return resp.chunks

    async def overwrite(self, content: FileContent, size: int) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")

    async def remove(self) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")

    async def copy_to(self, destination: str) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")

    async def move_to(self, destination: str) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")


class BotChatFolder(Folder):
    """虚拟目录: 列表来自对话中的文件消息"""

    def __init__(self, name: str, chat_id: int, account_api, limit: int):
        super().__init__(f"/{name}")
        self.name = name
        self.chat_id = chat_id
        self.api = account_api          # TelethonAPI (用户账号)
        self._limit = limit
        self._list_lock = asyncio.Lock()
        self._cache: Optional[Tuple[float, List[_Entry]]] = None
        self._peer = None               # 解析后的 input entity (含 access_hash)

    async def ensure_peer(self):
        """
        解析对话实体。PeerUser 需要 access_hash, 只给裸 id 时 Telethon
        查不到缓存会报错 —— 首次遍历对话列表补缓存并记住 input entity。
        """
        if self._peer is not None:
            return self._peer
        from telethon.tl.types import PeerUser

        client = self.api._client
        peer = PeerUser(user_id=abs(self.chat_id))
        try:
            await client.get_input_entity(peer)
            self._peer = peer
            return peer
        except ValueError:
            target = abs(self.chat_id)
            async for d in client.iter_dialogs():
                if getattr(d.entity, "id", None) == target:
                    self._peer = d.input_entity
                    break
            if self._peer is None:
                raise RuntimeError(
                    f"chat {self.chat_id} not found in account dialogs"
                )
            return self._peer

    async def _entries(self) -> List[_Entry]:
        async with self._list_lock:
            now = time.time()
            if self._cache and now - self._cache[0] < LIST_TTL_SECONDS:
                return self._cache[1]

            entries: List[_Entry] = []
            client = self.api._client  # 底层 Telethon 客户端
            peer = await self.ensure_peer()

            async for m in client.iter_messages(peer, limit=self._limit):
                doc = m.document
                if not doc:
                    continue
                raw_name = None
                for attr in doc.attributes:
                    if hasattr(attr, "file_name") and attr.file_name:
                        raw_name = attr.file_name
                        break
                if not raw_name:
                    raw_name = f"file-{m.id}"
                date_ms = int(m.date.timestamp() * 1000) if m.date else int(now * 1000)
                entries.append(_Entry(m.id, raw_name, doc.size, doc.mime_type, date_ms))

            self._cache = (now, entries)
            return entries

    async def _find(self, entry_name: str) -> Optional[_Entry]:
        for entry in await self._entries():
            if entry.webdav_name == entry_name:
                return entry
        return None

    async def member_names(self) -> Tuple[str, ...]:
        return tuple(entry.webdav_name for entry in await self._entries())

    async def member(self, path: str):
        if path == "":
            return self
        first, _, rest = path.partition("/")
        if rest:
            return None  # 虚拟目录没有子目录
        entry = await self._find(first)
        if entry is None:
            return None
        return BotChatResource(self, entry)

    async def content_type(self) -> str:
        return "httpd/unix-directory"

    async def content_length(self) -> int:
        return 0

    async def display_name(self) -> str:
        return self.name

    async def creation_date(self) -> int:
        return int(time.time() * 1000)

    async def last_modified(self) -> int:
        return int(time.time() * 1000)

    async def create_empty_resource(self, path: str):
        raise NotImplementedError("BotChat virtual folder is read-only")

    async def remove(self) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")

    async def copy_to(self, destination: str) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")

    async def move_to(self, destination: str) -> None:
        raise NotImplementedError("BotChat virtual folder is read-only")


def create_botchat_folders(clients) -> Dict[str, BotChatFolder]:
    """
    构造虚拟对话目录。配置来源 (config.yaml 的 tgfs.botchat 优先):
      1) config.yaml -> tgfs.botchat (推荐)
      2) TGFS_BOTCHAT 环境变量 (后备)
    需要 account (用户账号) 已配置 —— bot 无法读取用户私聊。
    返回 {显示名: BotChatFolder}; 未配置返回空 dict。
    """
    pairs = _parse_botchat_config() or _parse_botchat_env()
    if not pairs:
        return {}

    account = None
    for client in clients.values():
        account = getattr(client.message_api.tdlib, "account", None)
        if account is not None:
            break
    if account is None:
        logger.warning(
            "TGFS_BOTCHAT configured but no account session available; "
            "bot cannot read user chats. Virtual folders disabled."
        )
        return {}

    limit = max(1, int(os.environ.get("TGFS_BOTCHAT_LIST_LIMIT", str(LIST_LIMIT_DEFAULT))))

    folders = {}
    for name, chat_id in pairs:
        folders[name] = BotChatFolder(name, chat_id, account, limit)
        logger.info(f"Virtual botchat folder mounted: /{name} (chat {chat_id})")
    return folders
