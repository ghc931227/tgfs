"""
BotChatFolder / BotChatResource - 虚拟 WebDAV 目录 (本部署新增功能)

把任意 Telegram 对话(如搜索 bot 的私聊、别的频道)里的文件消息直接挂载为
WebDAV 目录:
  - 目录列表 = 该对话中的 document 消息 (文件名 = <消息ID>-<原始文件名>)
  - 下载 = 用用户账号登录态按需流式拉取, 不落盘、不转存、不占双份流量

本地视图层 (删除/移动只影响 WebDAV 视图, 不动 Telegram 消息):
  - DELETE  -> 把消息 ID 记入隐藏列表, WebDAV 里不再显示, Telegram 消息本体保留
  - MOVE    -> 改名 / 移入虚拟子目录 (仅记录映射), 同样不碰 Telegram
  - 视图状态持久化在 <数据目录>/botchat-view.json, 手动编辑即可还原:
        {
          "影视搜索": {
            "hidden": [123, 456],                  // 隐藏的消息 ID
            "names":  {"123": "新名字.mp4"},        // 自定义显示名
            "paths":  {"123": "剧集/2022"}          // 虚拟子目录
          }
        }
  - 注意: 移出虚拟目录 (如 MOVE 到 /default/) 会被拒绝 —— 那意味着转存,
    与本目录"不落盘、不转存"的设计冲突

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
import json
import logging
import mimetypes
import os
import re
import time
from typing import Dict, List, Optional, Tuple, Union

from asgidav.folder import Folder
from asgidav.member import Member
from asgidav.resource import Resource as _Resource
from tgfs.reqres import DownloadFileReq, FileContent

logger = logging.getLogger(__name__)

LIST_TTL_SECONDS = 60      # 目录列表缓存时长(秒)
LIST_LIMIT_DEFAULT = 200   # 默认最多列出最近多少条文件消息
DOWNLOAD_CHUNK_KB = 1024   # 下载块大小 (KB), 与默认下载配置一致
VIEW_FILE_NAME = "botchat-view.json"   # 本地视图状态文件 (数据目录下)

_TreeNode = Dict[str, Union["_Entry", dict]]


def _safe_filename(name: str) -> str:
    """与 scanner.py 相同的文件名清洗规则"""
    name = re.sub(r"[\r\n]+", " ", name).strip()
    name = name.replace("/", "_").replace("\\", "_")
    name = name.lstrip("-").strip()
    return name or "unnamed"


def _view_file_path() -> str:
    try:
        from tgfs.config import DATA_DIR

        base = DATA_DIR
    except Exception:
        base = os.environ.get("TGFS_DATA_DIR", os.path.expanduser("~/.tgfs"))
    return os.path.join(base, VIEW_FILE_NAME)


def _load_view(folder_name: str) -> dict:
    """读取本地视图状态 (每次调用都读文件, 目录对象是每请求新建的, 无需失效逻辑)"""
    try:
        with open(_view_file_path(), encoding="utf-8") as f:
            return json.load(f).get(folder_name) or {}
    except FileNotFoundError:
        return {}
    except Exception:
        logger.exception("Load botchat view file failed")
        return {}


def _mutate_view(folder_name: str, mutate) -> None:
    """原子更新本地视图状态"""
    path = _view_file_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    view = data.get(folder_name) or {}
    mutate(view)
    if view.get("hidden") or view.get("names") or view.get("paths"):
        data[folder_name] = view
    else:
        data.pop(folder_name, None)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        logger.exception("Save botchat view file failed")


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
    """对话中的一条文件消息 (原始数据, 显示名/路径由视图层决定)"""

    __slots__ = ("message_id", "name", "size", "mime", "date_ms")

    def __init__(self, message_id: int, raw_name: str, size: int, mime: Optional[str], date_ms: int):
        self.message_id = message_id
        self.name = raw_name
        self.size = size
        self.mime = mime
        self.date_ms = date_ms

    @property
    def default_name(self) -> str:
        # 消息 ID 前缀保证唯一性 (对话里可能存在同名文件)
        return f"{self.message_id}-{_safe_filename(self.name)}"


class BotChatResource(_Resource):
    """虚拟目录下的文件: 按需流式下载; 删除/移动只改本地视图"""

    def __init__(self, folder: "BotChatFolder", entry: _Entry, display_name: str, full_path: str):
        super().__init__(full_path)
        self._folder = folder
        self._entry = entry
        self._display_name = display_name

    async def content_type(self) -> str:
        if self._entry.mime:
            return self._entry.mime
        if guessed := mimetypes.guess_type(self._entry.name)[0]:
            return guessed
        return "application/octet-stream"

    async def content_length(self) -> int:
        return self._entry.size

    async def display_name(self) -> str:
        return self._display_name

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
        raise NotImplementedError(
            "BotChat virtual folder cannot store files (no-transfer design)"
        )

    async def remove(self) -> None:
        # 本地视图删除: 隐藏该消息, Telegram 消息本体不动
        _mutate_view(
            self._folder.name,
            lambda v: v.setdefault("hidden", []).append(self._entry.message_id),
        )
        logger.info(
            "BotChat %s: message %s hidden from view (Telegram message untouched)",
            self._folder.name,
            self._entry.message_id,
        )

    async def copy_to(self, destination: str) -> None:
        raise NotImplementedError(
            "BotChat virtual folder cannot copy files (no-transfer design)"
        )

    async def move_to(self, destination: str) -> None:
        # 本地视图移动: 改名 / 移入虚拟子目录; 移出虚拟目录 = 转存, 拒绝
        # destination 可能带全局前缀 (/webdav) 也可能不带, 统一剥离
        dest = re.sub(r"^/webdav(?=/|$)", "", destination.strip())
        prefix = f"/{self._folder.name}/"
        if not dest.startswith(prefix):
            raise NotImplementedError(
                "Moving out of a botchat virtual folder is not supported "
                "(it would require transferring the file)"
            )
        rest = dest[len(prefix):].strip("/")
        if not rest or rest == self._display_name:
            return
        new_dir, _, new_name = rest.rpartition("/")
        mid = str(self._entry.message_id)

        def mutate(v: dict) -> None:
            paths = v.setdefault("paths", {})
            names = v.setdefault("names", {})
            if new_dir:
                paths[mid] = new_dir
            else:
                paths.pop(mid, None)
            names[mid] = _safe_filename(new_name)

        _mutate_view(self._folder.name, mutate)
        logger.info(
            "BotChat %s: message %s moved to %s (view only)",
            self._folder.name,
            self._entry.message_id,
            rest,
        )


def _resolve_tree_member(root: "BotChatFolder", tree: _TreeNode, parts: List[str]) -> Optional[Member]:
    """在视图树里按路径段解析成员; parts 为空返回 None (由调用方处理)"""
    node: Union[_Entry, dict, None] = tree
    for i, part in enumerate(parts):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
        if node is None:
            return None
        if isinstance(node, _Entry):
            if i == len(parts) - 1:
                full = f"/{root.name}/{'/'.join(parts)}"
                return BotChatResource(root, node, part, full)
            return None  # 文件路径中间还有段
    # 走完整段都是目录
    full = f"/{root.name}/{'/'.join(parts)}"
    return BotChatSubFolder(root, node, parts[-1], full)


class BotChatSubFolder(Folder):
    """虚拟子目录 (由 MOVE 创建的视图结构, Telegram 里没有对应实体)"""

    def __init__(self, root: "BotChatFolder", subtree: _TreeNode, name: str, full_path: str):
        super().__init__(full_path)
        self._root = root
        self._subtree = subtree
        self._full_path = full_path

    async def display_name(self) -> str:
        return self._full_path.rstrip("/").rpartition("/")[2] or self._full_path

    async def creation_date(self) -> int:
        return int(time.time() * 1000)

    async def last_modified(self) -> int:
        return int(time.time() * 1000)

    async def member_names(self) -> Tuple[str, ...]:
        return tuple(self._subtree.keys())

    async def member(self, path: str):
        parts = [p for p in path.split("/") if p]
        if not parts:
            return self
        return _resolve_tree_member(self._root, self._subtree, parts)

    async def create_empty_resource(self, path: str):
        raise NotImplementedError(
            "BotChat virtual folder cannot store files (no-transfer design)"
        )

    async def create_folder(self, name: str) -> Folder:
        raise NotImplementedError(
            "Subfolders appear automatically when files are moved into them"
        )

    async def remove(self) -> None:
        # 本地视图删除整个子目录: 隐藏其中所有文件
        ids: List[int] = []

        def collect(node: dict) -> None:
            for value in node.values():
                if isinstance(value, _Entry):
                    ids.append(value.message_id)
                elif isinstance(value, dict):
                    collect(value)

        collect(self._subtree)

        def mutate(v: dict) -> None:
            hidden = v.setdefault("hidden", [])
            hidden.extend(i for i in ids if i not in hidden)

        _mutate_view(self._root.name, mutate)
        logger.info(
            "BotChat %s: %s messages hidden (subfolder %s removed from view)",
            self._root.name,
            len(ids),
            self._full_path,
        )

    async def copy_to(self, destination: str) -> None:
        raise NotImplementedError(
            "BotChat virtual folder cannot copy files (no-transfer design)"
        )

    async def move_to(self, destination: str) -> None:
        raise NotImplementedError(
            "Moving a botchat virtual subfolder is not supported; move its files instead"
        )


class BotChatFolder(Folder):
    """虚拟目录: 列表来自对话中的文件消息 + 本地视图层 (隐藏/改名/子目录)"""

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

    async def _tree(self) -> _TreeNode:
        """对话消息 + 本地视图 (隐藏/改名/虚拟子目录) -> 嵌套目录树"""
        view = _load_view(self.name)
        hidden = set(view.get("hidden") or [])
        names = view.get("names") or {}
        paths = view.get("paths") or {}

        tree: _TreeNode = {}
        for e in await self._entries():
            if e.message_id in hidden:
                continue
            display = names.get(str(e.message_id)) or e.default_name
            node = tree
            for part in filter(None, str(paths.get(str(e.message_id)) or "").split("/")):
                nxt = node.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    node[part] = nxt
                node = nxt
            node[display] = e
        return tree

    async def member_names(self) -> Tuple[str, ...]:
        return tuple((await self._tree()).keys())

    async def member(self, path: str):
        parts = [p for p in path.split("/") if p]
        if not parts:
            return self
        return _resolve_tree_member(self, await self._tree(), parts)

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
        raise NotImplementedError(
            "BotChat virtual folder cannot store files (no-transfer design)"
        )

    async def create_folder(self, name: str) -> Folder:
        raise NotImplementedError(
            "Subfolders appear automatically when files are moved into them"
        )

    async def remove(self) -> None:
        raise NotImplementedError(
            "Cannot remove the whole botchat virtual folder; delete its files instead"
        )

    async def copy_to(self, destination: str) -> None:
        raise NotImplementedError(
            "BotChat virtual folder cannot copy files (no-transfer design)"
        )

    async def move_to(self, destination: str) -> None:
        raise NotImplementedError(
            "Moving the botchat virtual folder itself is not supported"
        )


def create_botchat_folders(clients) -> Dict[str, BotChatFolder]:
    """
    构造虚拟对话目录。配置来源 (优先级从高到低):
      1) config.yaml -> telegram.botchat (推荐)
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
            "Botchat configured but no account session available; "
            "bot cannot read user chats. Virtual folders disabled."
        )
        return {}

    limit = max(1, int(os.environ.get("TGFS_BOTCHAT_LIST_LIMIT", str(LIST_LIMIT_DEFAULT))))

    folders = {}
    for name, chat_id in pairs:
        folders[name] = BotChatFolder(name, chat_id, account, limit)
        logger.info(f"Virtual botchat folder mounted: /{name} (chat {chat_id})")
    return folders
