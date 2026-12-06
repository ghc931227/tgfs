from typing import List, Optional

from tgfs.core.model import TGFSFileDesc, TGFSFileRef, TGFSFileVersion
from tgfs.core.repository.interface import (
    FDRepositoryResp,
    IFDRepository,
    IFileContentRepository,
)
from tgfs.reqres import (
    FileContent,
    FileMessage,
    FileMessageImported,
    SentFileMessage,
    UploadableFileMessage,
)


class FileDescApi:
    def __init__(self, fd_repo: IFDRepository, fc_repo: IFileContentRepository):
        self.__fd_repo = fd_repo
        self.__fc_repo = fc_repo

    async def create_file_desc(self, file_msg: FileMessage) -> FDRepositoryResp:
        return await self.append_file_version(file_msg, fr=None)

    async def get_file_desc(self, fr: TGFSFileRef) -> TGFSFileDesc:
        return await self.__fd_repo.get(fr)

    async def download_file_at_version(
        self, fv: TGFSFileVersion, begin: int, end: int, as_name: str
    ) -> FileContent:
        return await self.__fc_repo.get(
            fv=fv,
            begin=begin,
            end=end,
            name=as_name,
        )

    async def get_sent_file_message(
        self, file_msg: UploadableFileMessage | FileMessageImported
    ) -> List[SentFileMessage]:
        if isinstance(file_msg, FileMessageImported):
            return [SentFileMessage(file_msg.message_id, file_msg.size)]
        return await self.__fc_repo.save(file_msg)

    async def append_file_version(
        self, file_msg: FileMessage, fr: Optional[TGFSFileRef] = None
    ) -> FDRepositoryResp:
        # 本部署补丁 (惰性 FD / 内联模式):
        # 导入频道里已存在的文件消息时, 不再为它发送一条新的 FD 描述消息,
        # 而是让元数据里的引用直接指向文件内容消息本身。
        # 描述符在读取时由 tg_msg.py 的 get() 从文件消息现场合成。
        # 好处: 批量导入(如 scanner 初扫)不再向频道灌入大量 JSON 文本消息。
        if fr is None and isinstance(file_msg, FileMessageImported):
            fd = TGFSFileDesc(name=file_msg.name)
            fd.add_version_from_sent_file_message(
                SentFileMessage(file_msg.message_id, file_msg.size)
            )
            return FDRepositoryResp(message_id=file_msg.message_id, fd=fd)

        # 本部署补丁 (重导入幂等): 该文件消息已经是此文件的某个版本时直接跳过,
        # 不追加重复版本、不写 FD 消息 (全量重扫时防止对已导入文件产生垃圾消息)
        if fr is not None and isinstance(file_msg, FileMessageImported):
            existing = await self.get_file_desc(fr)
            if any(
                file_msg.message_id in v.message_ids
                for v in existing.versions.values()
            ):
                return FDRepositoryResp(message_id=fr.message_id, fd=existing)

        fd = await self.get_file_desc(fr) if fr else TGFSFileDesc(name=file_msg.name)

        if isinstance(file_msg, UploadableFileMessage | FileMessageImported):
            sent_file_msg = await self.get_sent_file_message(file_msg)
            fd.add_version_from_sent_file_message(*sent_file_msg)
        else:
            fd.add_empty_version()

        return await self.__fd_repo.save(fd, fr)

    async def update_file_version(
        self, fr: TGFSFileRef, file_msg: FileMessage, version_id: str
    ) -> FDRepositoryResp:
        fd = await self.get_file_desc(fr)
        if isinstance(file_msg, UploadableFileMessage | FileMessageImported):
            sent_file_msg = await self.get_sent_file_message(file_msg)
            fv = TGFSFileVersion.from_sent_file_message(*sent_file_msg)
            fv.id = version_id
            fd.update_version(version_id, fv)
        else:
            fv = fd.get_version(version_id)
            fv.set_invalid()
            fd.update_version(version_id, fv)

        return await self.__fd_repo.save(fd, fr)

    async def delete_file_version(
        self, fr: TGFSFileRef, version_id: str
    ) -> FDRepositoryResp:
        fd = await self.get_file_desc(fr)
        fd.delete_version(version_id)
        return await self.__fd_repo.save(fd, fr)
