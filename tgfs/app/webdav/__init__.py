from typing import Optional

from asgidav.app import METHODS, create_app
from asgidav.member import Member
from tgfs.app.fs_cache import FSCache, gfc
from tgfs.app.utils import split_global_path
from tgfs.core import Clients

from .botchat import create_botchat_folders
from .folder import Folder, RootFolder

# botchat 虚拟目录在进程生命周期内静态 (配置启动时读取), 只构建一次
_botchat_folders_cache = None


def _botchat_folders(clients: Clients):
    global _botchat_folders_cache
    if _botchat_folders_cache is None:
        _botchat_folders_cache = create_botchat_folders(clients)
    return _botchat_folders_cache


async def _get_member(path: str, clients: Clients) -> Optional[Member]:
    if path == "" or path == "/":
        folders = {
            client_name: (gfc[client_name].get("/") or Folder("/", clients[client_name]))
            for client_name in clients.keys()
        }
        for client_name, folder in folders.items():
            gfc[client_name].set("/", folder)
        # 虚拟目录 (TGFS_BOTCHAT): 挂在根目录下, 与各频道目录并列
        folders.update(_botchat_folders(clients))
        return RootFolder(folders)

    # 虚拟目录路由: 第一段路径命中虚拟目录名时, 走虚拟目录解析 (只读, 不走元数据)
    botchat_folders = _botchat_folders(clients)
    first_segment = path.strip("/").split("/", 1)[0]
    if first_segment in botchat_folders:
        folder = botchat_folders[first_segment]
        sub_path = path.strip("/")[len(first_segment):].lstrip("/")
        if not sub_path:
            return folder
        return await folder.member(sub_path)

    client_name, sub_path = split_global_path(path)
    # 本部署补丁: 未知的首段路径 (如客户端探测的 /.screenshot 等隐藏文件)
    # 返回 404 而不是抛 KeyError 500
    if client_name not in gfc:
        return None
    cache = gfc[client_name]
    normalized_sub_path = f"/{sub_path.lstrip('/')}" if sub_path else "/"

    if cached := cache.get(normalized_sub_path):
        return cached

    root = cache.get("/") or Folder("/", clients[client_name])
    cache.set("/", root)

    if res := await root.member(sub_path.lstrip("/")):
        cache.set(normalized_sub_path, res)
        return res
    return None


def create_webdav_app(clients: Clients, base_path: str = ""):
    for name, client in clients.items():
        cache = FSCache()
        cache.set("/", Folder("/", client))
        gfc[name] = cache

    # 本地部署补丁: PROPFIND 渲染缓存只作用于元数据目录;
    # botchat 虚拟目录内容动态 (新消息/视图编辑), 排除在缓存外
    botchat_names = set(_botchat_folders(clients).keys())

    def propfind_cacheable(path: str) -> bool:
        first = path.strip("/").split("/", 1)[0]
        return first not in botchat_names

    return create_app(
        get_member=lambda path: _get_member(path, clients),
        base_path=base_path,
        propfind_cacheable=propfind_cacheable,
    )


__all__ = [
    "create_webdav_app",
    "METHODS",
]
