import datetime
import json
import logging
from itertools import chain
from typing import Optional
from uuid import uuid4

from tgfs.core.api import MessageApi
from tgfs.core.model import TGFSFileDesc, TGFSFileRef, TGFSFileVersion
from tgfs.core.repository.interface import (
    FDRepositoryResp,
    IFDRepository,
)
from tgfs.errors import MessageNotFound
from tgfs.reqres import SentFileMessage

logger = logging.getLogger(__name__)


class TGMsgFDRepository(IFDRepository):
    def __init__(self, message_api: MessageApi):
        self._message_api = message_api

    async def save(
        self, fd: TGFSFileDesc, fr: Optional[TGFSFileRef] = None
    ) -> FDRepositoryResp:
        # If file_content referer is None, create a new file_content descriptor message.
        if fr is None:
            return FDRepositoryResp(
                message_id=await self._message_api.send_text(fd.to_json()),
                fd=fd,
            )

        # If file_content referer is provided, try to update the existing file_content descriptor.
        # But if the message is not found (probably got deleted manually), a new file_content descriptor will be created.
        try:
            # 本部署补丁: 内联模式的 fr 直接指向文件内容消息(document)而非 FD 文本消息。
            # document 消息不能就地改成 FD 文本 (会破坏文件内容消息),
            # 此时退回经典模式: 新建一条专用 FD 消息, 由调用方更新引用的 message_id。
            target = (await self._message_api.get_messages([fr.message_id]))[0]
            if target is None or target.document:
                return await self.save(fd)

            return FDRepositoryResp(
                message_id=await self._message_api.edit_message_text(
                    message_id=fr.message_id, message=fd.to_json()
                ),
                fd=fd,
            )
        except MessageNotFound:
            return await self.save(fd)

    async def _validate_fv(
        self, fd: TGFSFileDesc, include_all_versions: bool
    ) -> TGFSFileDesc:
        versions = fd.get_versions(exclude_invalid=True)

        # Files in the channel may be deleted manually, so we need to check if the messages for the versions exist.

        file_messages = await self._message_api.get_messages(
            list(chain(*(version.message_ids for version in versions)))
        )

        message_map = {msg.message_id: msg for msg in file_messages if msg}

        has_valid_version = False

        for i, version in enumerate(versions):
            for j, message_id in enumerate(version.message_ids):
                if (
                    not (file_message := message_map.get(message_id, None))
                    or not file_message.document
                ):
                    logger.warning(
                        f"File message {message_id} for part {j + 1} of {fd.name}@{version.id} not found"
                    )
                    version.set_invalid()
                    break
                version.part_sizes.append(file_message.document.size)
            if version.is_valid():
                has_valid_version = True
                if not include_all_versions:
                    # Found a valid version, no need to check further
                    return fd

        return fd if has_valid_version else TGFSFileDesc.empty(fd.name)

    async def get(
        self, fr: TGFSFileRef, include_all_versions: bool = False
    ) -> TGFSFileDesc:
        message = (await self._message_api.get_messages([fr.message_id]))[0]

        if not message:
            logging.error(
                f"File descriptor (message_id: {fr.message_id}) for {fr.name} not found"
            )
            return TGFSFileDesc.empty(fr.name)

        # 本部署补丁 (惰性 FD / 内联模式): scanner 导入的文件不发送 FD 描述消息,
        # 元数据里的引用直接指向文件内容消息本身 (document)。
        # 读取时从文件消息现场合成描述符, 与经典模式 (FD JSON 文本消息) 完全兼容。
        text = (message.text or "").strip()
        if message.document and not text.startswith("{"):
            fd = TGFSFileDesc(name=fr.name)
            # part_sizes 留空, 由 _validate_fv 从实际消息补齐 (与经典路径一致)
            # 注意: telethon 的 message.date 带时区, 模型内部统一用 naive datetime, 需去掉 tzinfo
            msg_date = message.date.replace(tzinfo=None) if message.date else None
            fv = TGFSFileVersion(
                id=str(uuid4()),
                updated_at=msg_date or datetime.datetime.now(),
                message_ids=[fr.message_id],
                _size=message.document.size,
                part_sizes=[],
            )
            fd.add_version(fv)
        else:
            try:
                fd = TGFSFileDesc.from_dict(json.loads(text), name=fr.name)
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                # FD 描述消息内容损坏 (截断/篡改/非 JSON), 不要让整条读取路径崩溃,
                # 降级为空描述符并记录明确日志
                logger.exception(
                    "Corrupted file descriptor (message_id: %s) for %s",
                    fr.message_id,
                    fr.name,
                )
                return TGFSFileDesc.empty(fr.name)
        return await self._validate_fv(fd, include_all_versions)
