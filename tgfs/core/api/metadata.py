from tgfs.core.model import TGFSDirectory, TGFSMetadata
from tgfs.core.repository.interface import IMetaDataRepository


class MetaDataApi:
    def __init__(self, metadata_repo: IMetaDataRepository):
        self.__metadata_repo = metadata_repo
        # 本部署补丁 (元数据批量提交):
        # _deferred > 0 时 push() 只标记脏位不实际上传, 由 flush() 统一提交。
        # 用途: scanner 批量导入时每 N 个文件才更新一次置顶 metadata.json,
        # 避免每个文件都重新上传一遍整个元数据 (元数据越大开销越大)。
        self._deferred = 0
        self._dirty = False

    async def init(self) -> None:
        await self.__metadata_repo.init()

    def reset(self) -> None:
        self.__metadata_repo.metadata = TGFSMetadata(dir=TGFSDirectory.root_dir())

    def set_push_deferred(self, deferred: bool) -> None:
        """开启/关闭延迟提交 (可嵌套计数); 关闭后如仍有未提交的修改不会自动落盘, 需调 flush()"""
        if deferred:
            self._deferred += 1
        else:
            self._deferred = max(0, self._deferred - 1)

    async def flush(self) -> None:
        """如有未提交的元数据修改, 立即上传更新置顶消息。
        注意: flush 时仍处于 defer 状态, 必须临时解除才能真正落盘 (否则永远只标脏)。"""
        if self._dirty:
            self._dirty = False
            saved = self._deferred
            self._deferred = 0
            try:
                await self.__metadata_repo.push()
            finally:
                self._deferred = saved

    async def push(self) -> None:
        if self._deferred > 0:
            self._dirty = True
            return
        await self.__metadata_repo.push()

    def get_root_directory(self) -> TGFSDirectory:
        return self.__metadata_repo.root()
