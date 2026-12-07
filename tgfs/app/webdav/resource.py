import asyncio
import mimetypes
import os.path
from typing import Optional

from asgidav.resource import Resource as _Resource
from tgfs.app.fs_cache import gfc
from tgfs.core import Client, Ops
from tgfs.core.model import TGFSFileDesc, TGFSFileRef
from tgfs.errors import TechnicalError
from tgfs.reqres import FileContent


class Resource(_Resource):
    def __init__(
        self,
        path: str,
        client: Client,
        file_ref: Optional[TGFSFileRef] = None,
    ):
        super().__init__(f"/{client.name}{path}")

        self.__relative_path = path
        self.__client = client
        self.__fs_cache = gfc[client.name]
        self.__ops = Ops(client)

        # 本地部署补丁: 列目录时 Folder 已经持有 TGFSFileRef, 直接传进来,
        # 省掉 stat_file() 里对整个目录的线性扫描。
        # 原来每个文件都要 O(n) 扫一遍所在目录, n 个文件就是 O(n^2):
        # 上万文件的月份目录一次 PROPFIND 要一两分钟。传入 ref 后为 O(1)。
        if file_ref is not None:
            fr: Optional[TGFSFileRef] = file_ref
        else:
            fr = self.__ops.stat_file(path)
        if not fr:
            raise TechnicalError(f"Resource {path} does not exist")

        self.__fr: TGFSFileRef = fr
        self.__fd_value: Optional[TGFSFileDesc] = None
        self.__lock = asyncio.Lock()

    async def __fd(self) -> TGFSFileDesc:
        async with self.__lock:
            if self.__fd_value is None:
                # 直接用已解析的 ref 取描述符, 不再按路径重新查一遍目录
                self.__fd_value = await self.__client.file_api.desc(self.__fr)
        return self.__fd_value

    async def creation_date(self) -> int:
        return int((await self.__fd()).created_at.timestamp())

    async def last_modified(self) -> int:
        return int((await self.__fd()).get_latest_version().updated_at_timestamp)

    async def content_length(self):
        return (await self.__fd()).get_latest_version().size

    async def content_type(self):
        fd = await self.__fd()
        fv = fd.get_latest_version()
        if fv.message_ids:
            message = (await self.__client.message_api.get_messages([fv.message_ids[0]]))[0]
            if message and message.document and message.document.mime_type:
                return message.document.mime_type
        if guessed := mimetypes.guess_type(self.__relative_path)[0]:
            return guessed
        return "application/octet-stream"

    async def display_name(self) -> str:
        return self.__fr.name

    async def get_content(self, begin: int = 0, end: int = -1) -> FileContent:
        # 直接用已解析的 ref, 避免 download() 再按路径扫一遍目录
        return await self.__client.file_api.retrieve(
            self.__fr,
            begin,
            end,
            os.path.basename(self.__relative_path),
        )

    async def overwrite(self, content: FileContent, size: int) -> None:
        self.__fs_cache.reset(self.__relative_path)
        await self.__ops.upload_from_stream(content, size, self.__relative_path)

    async def remove(self) -> None:
        self.__fs_cache.reset_parent(self.__relative_path)
        await self.__ops.rm_file(self.__relative_path)

    def _remove_prefix(self, destination: str) -> str:
        prefix = f"/webdav/{self.__client.name}"
        if destination.startswith(prefix):
            return destination[len(prefix) :]
        return destination

    async def copy_to(self, destination: str) -> None:
        destination = self._remove_prefix(destination)
        self.__fs_cache.reset_parent(destination)
        await self.__ops.cp_file(self.__relative_path, destination)

    async def move_to(self, destination: str) -> None:
        destination = self._remove_prefix(destination)
        self.__fs_cache.reset_parent(self.__relative_path)
        self.__fs_cache.reset_parent(destination)
        await self.__ops.mv_file(self.__relative_path, destination)
