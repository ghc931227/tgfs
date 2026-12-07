import asyncio
import collections
import logging
import math
import os
from typing import List, Optional, Sequence

from telethon import TelegramClient
from telethon import functions as tlf
from telethon import types as tlt
from telethon.errors import SessionPasswordNeededError
from telethon.helpers import TotalList
from telethon.sessions import StringSession
from telethon.tl.types import InputDocumentFileLocation, PeerChannel, PeerUser

from tgfs.config import Config
from tgfs.errors import TechnicalError, UnDownloadableMessage

logger = logging.getLogger(__name__)


def _proxy_from_env() -> Optional[tuple]:
    """Build a Telethon proxy tuple from the TGFS_PROXY env var.

    Supported formats: socks5://[user:pass@]host:port, http://[user:pass@]host:port.
    Returns None when TGFS_PROXY is unset (direct connection).
    """
    url = os.environ.get("TGFS_PROXY", "").strip()
    if not url:
        return None

    from urllib.parse import urlparse

    parsed = urlparse(url)
    scheme = parsed.scheme.lower() or "socks5"
    if scheme not in ("socks5", "socks4", "http"):
        raise ValueError(f"Unsupported proxy scheme: {scheme}")
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Invalid proxy URL: {url}")
    proxy = (
        scheme,
        parsed.hostname,
        parsed.port,
        True,
        parsed.username,
        parsed.password,
    )
    logger.info(f"Using proxy {scheme}://{parsed.hostname}:{parsed.port}")
    return proxy


PROXY = _proxy_from_env()
from tgfs.reqres import (
    Document,
    DownloadFileReq,
    DownloadFileResp,
    EditMessageMediaReq,
    EditMessageTextReq,
    GetMeResp,
    GetHistoryReq,
    GetMessagesReq,
    GetMessagesResp,
    GetMessagesRespNoNone,
    GetPinnedMessageReq,
    Message,
    MessageResp,
    PinMessageReq,
    SaveBigFilePartReq,
    SaveFilePartReq,
    SaveFilePartResp,
    SearchMessageReq,
    SendFileReq,
    SendMessageResp,
    SendTextReq,
)
from tgfs.telegram.interface import ITDLibClient
from tgfs.utils.message_cache import channel_cache
from tgfs.utils.others import exclude_none


def _document_filename(doc: tlt.Document) -> Optional[str]:
    for attr in doc.attributes:
        if isinstance(attr, tlt.DocumentAttributeFilename):
            return attr.file_name
    return None


class TelethonAPI(ITDLibClient):
    def __init__(self, client: TelegramClient):
        super().__init__()
        self._client = client

    async def __get_messages(self, *args, **kwargs) -> Sequence[tlt.Message]:
        messages = await self._client.get_messages(*args, **kwargs)
        if not isinstance(messages, TotalList):
            raise TechnicalError("Unexpected response type from get_messages")
        return messages

    @staticmethod
    def _transform_messages(
        messages: Sequence[Optional[tlt.Message]],
    ) -> GetMessagesResp:
        res = GetMessagesResp()

        for m in messages:
            if not m:
                res.append(None)
                continue

            obj = MessageResp(
                message_id=m.id,
                text="",
                document=None,
                date=m.date,
            )

            if m.message:
                obj.text = m.message

            if (
                isinstance(m.media, tlt.MessageMediaDocument)
                and (doc := m.media.document)
                and not isinstance(doc, tlt.DocumentEmpty)
            ):
                obj.document = Document(
                    size=doc.size,
                    id=doc.id,
                    access_hash=doc.access_hash,
                    file_reference=doc.file_reference,
                    mime_type=doc.mime_type,
                    file_name=_document_filename(doc),
                )

            res.append(obj)
        return res

    async def get_messages(self, req: GetMessagesReq) -> GetMessagesResp:
        cache = channel_cache(req.chat).id
        if message_id_to_fetch := cache.find_nonexistent(req.message_ids):
            # 消息元数据持久缓存 (可选, tgfs.download.message_cache.enabled):
            # 先从磁盘恢复已缓存的位置信息, 减少对 Telegram 的重复请求。
            meta_store = None
            try:
                from tgfs.utils.message_meta_store import get_message_meta_store

                meta_store = get_message_meta_store()
            except Exception:
                pass

            still_missing: List[int] = []
            if meta_store:
                for mid in message_id_to_fetch:
                    if cached := meta_store.get(req.chat, mid):
                        cache[mid] = cached
                    else:
                        still_missing.append(mid)
            else:
                still_missing = list(message_id_to_fetch)

            if still_missing:
                fetched_messages = await self.__get_messages(
                    entity=PeerChannel(channel_id=req.chat), ids=still_missing
                )
                transformed = list(
                    exclude_none(self._transform_messages(fetched_messages))
                )
                fetched_ids = {m.message_id for m in transformed}
                for message in transformed:
                    cache[message.message_id] = message
                    if meta_store:
                        meta_store.put(req.chat, message)
                # 本地部署补丁: 频道中已被删除/不存在的消息也缓存为 None。
                # 否则这些 id 永远是缓存 miss, 每次列表都重新发起 API 请求,
                # 大目录里只要有一个这种文件就会拖垮整个 PROPFIND。
                for mid in still_missing:
                    if mid not in fetched_ids:
                        cache[mid] = None

        return GetMessagesResp(cache.gets(req.message_ids))

    async def get_history(self, req: GetHistoryReq) -> GetMessagesRespNoNone:
        messages = await self.__get_messages(
            entity=PeerChannel(channel_id=req.chat),
            min_id=req.min_id,
            limit=req.limit,
            reverse=True,
        )
        transformed = list(exclude_none(self._transform_messages(messages)))
        cache = channel_cache(req.chat).id
        # 本地部署补丁: 历史消息同样落盘到 message_cache。
        # 否则重启后要重新拉一遍整个频道历史(几万条, 受限流要好几分钟),
        # 期间所有目录列表都是冷的。
        meta_store = None
        try:
            from tgfs.utils.message_meta_store import get_message_meta_store

            meta_store = get_message_meta_store()
        except Exception:
            pass
        for message in transformed:
            cache[message.message_id] = message
            if meta_store:
                meta_store.put(req.chat, message)
        return GetMessagesRespNoNone(transformed)

    async def send_text(self, req: SendTextReq) -> SendMessageResp:
        message = await self._client.send_message(
            entity=PeerChannel(channel_id=req.chat), message=req.text
        )
        return SendMessageResp(message_id=message.id)

    async def _drop_byte_cache(self, chat: int, message_id: int) -> None:
        """消息内容被就地替换后, 清掉它的磁盘字节缓存 (否则会读到新旧拼接的坏数据)。"""
        try:
            from tgfs.utils.byte_cache import get_byte_cache

            cache = get_byte_cache()
            if cache:
                await cache.clear_message(chat, message_id)
        except Exception:
            logger.exception(
                "Failed to clear byte cache for message %s", message_id
            )

    async def _refresh_cache(self, chat: int, message_id: int) -> None:
        """本地部署补丁: 编辑消息后立刻回填缓存。

        上游在编辑前把缓存项置为 None, 编辑后却不回填, 于是紧接着的读取
        (例如 WebDAV PUT 之后立刻 GET) 会命中这条 None, 把文件判成
        "描述符不存在" -> 404 / size -1。
        """
        try:
            fetched = await self.__get_messages(
                entity=PeerChannel(channel_id=chat), ids=[message_id]
            )
            for m in self._transform_messages(fetched):
                if m:
                    channel_cache(chat).id[m.message_id] = m
        except Exception:
            logger.exception(
                "Failed to refresh message cache after editing message %s", message_id
            )
            # 回填失败就把这条缓存项彻底删掉, 让下次读取重新走 API
            channel_cache(chat).id.delete(message_id)

    async def edit_message_text(self, req: EditMessageTextReq) -> SendMessageResp:
        channel_cache(req.chat).id[req.message_id] = None
        message = await self._client.edit_message(
            entity=PeerChannel(channel_id=req.chat),
            message=req.message_id,
            text=req.message,
        )
        await self._drop_byte_cache(req.chat, req.message_id)
        await self._refresh_cache(req.chat, req.message_id)
        return SendMessageResp(message_id=message.id)

    async def edit_message_media(self, req: EditMessageMediaReq) -> Message:
        channel_cache(req.chat).id[req.message_id] = None
        message = await self._client.edit_message(
            entity=PeerChannel(channel_id=req.chat),
            message=req.message_id,
            file=tlt.InputFile(
                id=req.file.id,
                parts=req.file.parts,
                name=req.file.name,
                md5_checksum="",
            ),
        )
        await self._drop_byte_cache(req.chat, req.message_id)
        await self._refresh_cache(req.chat, req.message_id)
        return Message(message_id=message.id)

    async def search_messages(self, req: SearchMessageReq) -> GetMessagesRespNoNone:
        cache = channel_cache(req.chat).search
        if req.search not in cache:
            messages = await self.__get_messages(
                entity=PeerChannel(channel_id=req.chat), search=req.search
            )
            cache[req.search] = tuple(exclude_none(self._transform_messages(messages)))
        return GetMessagesRespNoNone(cache[req.search])

    async def get_pinned_messages(
        self, req: GetPinnedMessageReq
    ) -> GetMessagesRespNoNone:
        return GetMessagesRespNoNone(
            list(
                exclude_none(
                    self._transform_messages(
                        await self.__get_messages(
                            entity=PeerChannel(channel_id=req.chat),
                            filter=tlt.InputMessagesFilterPinned(),
                        )
                    )
                )
            )
        )

    async def pin_message(self, req: PinMessageReq) -> None:
        await self._client.pin_message(
            entity=PeerChannel(channel_id=req.chat),
            message=req.message_id,
            notify=False,
        )

    async def save_big_file_part(self, req: SaveBigFilePartReq) -> SaveFilePartResp:
        success = await self._client(
            tlf.upload.SaveBigFilePartRequest(
                file_id=req.file_id,
                file_part=req.file_part,
                bytes=req.bytes,
                file_total_parts=req.file_total_parts,
            )
        )
        return SaveFilePartResp(success=success)

    async def save_file_part(self, req: SaveFilePartReq) -> SaveFilePartResp:
        success = await self._client(
            tlf.upload.SaveFilePartRequest(
                file_id=req.file_id,
                file_part=req.file_part,
                bytes=req.bytes,
            )
        )
        return SaveFilePartResp(success=success)

    async def send_big_file(self, req: SendFileReq) -> SendMessageResp:
        file = tlt.InputFileBig(
            id=req.file.id,
            parts=req.file.parts,
            name=req.file.name,
        )
        message = await self._client.send_file(
            entity=PeerChannel(channel_id=req.chat),
            file=file,
            caption=req.caption,
            force_document=True,
        )
        if not isinstance(message, tlt.Message):
            raise TechnicalError("Unexpected response type from send_file")
        return SendMessageResp(message_id=message.id)

    async def send_small_file(self, req: SendFileReq) -> SendMessageResp:
        file = tlt.InputFile(
            id=req.file.id,
            parts=req.file.parts,
            name=req.file.name,
            md5_checksum="",
        )
        message = await self._client.send_file(
            entity=PeerChannel(channel_id=req.chat),
            file=file,
            caption=req.caption,
            force_document=True,
        )
        if not isinstance(message, tlt.Message):
            raise TechnicalError("Unexpected response type from send_file")
        return SendMessageResp(message_id=message.id)

    async def download_file(self, req: DownloadFileReq) -> DownloadFileResp:
        # 虚拟目录约定: chat id 为负数时表示用户/bot 私聊 (PeerUser),
        # 正数仍为频道 (PeerChannel)。供 TGFS_BOTCHAT 虚拟目录使用。
        if req.chat < 0:
            entity = PeerUser(user_id=-req.chat)
        else:
            entity = PeerChannel(channel_id=req.chat)
        messages = await self.__get_messages(entity=entity, ids=[req.message_id])
        message = self._transform_messages([messages[0]])[0]

        if not message or not (document := message.document):
            raise UnDownloadableMessage(messages[0].id)

        chunk_size = req.chunk_size * 1024

        bytes_to_read = req.end - req.begin + 1

        if req.end < req.begin:
            raise TechnicalError(
                f"Invalid range: end must be greater than or equal to begin, got begin={req.begin} end={req.end}"
            )

        file_loc = InputDocumentFileLocation(
            id=document.id,
            access_hash=document.access_hash,
            file_reference=document.file_reference,
            thumb_size="",
        )

        # ---- 并行分段预取 (本地部署补丁, 参考 Xyvran fork 思路) ----
        # 把整个 [begin, end] 范围切成 piece_size 大小的分段,
        # 最多 parallel 个分段同时从 Telegram 拉取, 按序流式输出。
        # 播放器顺序读流时相当于流水线预读, 显著降低卡顿。
        # 配置: tgfs.download.prefetch.{parallel,piece_chunks} (默认 4 和 8)
        from tgfs.config import get_config
        from tgfs.utils.byte_cache import get_byte_cache

        prefetch = get_config().tgfs.download.prefetch
        parallel = prefetch.parallel
        piece_chunks = prefetch.piece_chunks
        piece_size = chunk_size * piece_chunks
        total_pieces = math.ceil(bytes_to_read / piece_size)

        # ---- 磁盘字节缓存 (可选, tgfs.download.byte_cache.enabled) ----
        # 按消息对齐到 piece 分块缓存; 命中时跳过 Telegram 拉取,
        # 重复拖动进度条时复用已下载片段。chunk_idx 以文件绝对 offset 对齐。
        # 任意 begin 都会先对齐到 piece 边界再缓存, 避免非对齐区间错位覆盖,
        # 提高缓存命中率。
        byte_cache = get_byte_cache()
        aligned_begin = (req.begin // piece_size) * piece_size
        first_chunk_idx = aligned_begin // piece_size
        first_chunk_offset = req.begin - aligned_begin


        async def download_piece(piece_index: int) -> list:
            """Download one contiguous piece of the range, verify length."""
            start = req.begin + piece_index * piece_size
            remaining = bytes_to_read - piece_index * piece_size
            n_chunks = min(piece_chunks, math.ceil(remaining / chunk_size))
            expected = min(piece_size, remaining)

            if byte_cache:
                chunk_idx = first_chunk_idx + piece_index
                cached = await byte_cache.get_chunk(req.chat, req.message_id, chunk_idx)
                if cached is not None:
                    # 首块只需裁掉 piece 内的偏移, 其余块完整使用
                    offset = first_chunk_offset if piece_index == 0 else 0
                    slice_ = cached[offset:offset + expected]
                    if len(slice_) == expected:
                        return [slice_]

            buf = []
            got = 0
            async for chunk in self._client.iter_download(
                file=file_loc,
                offset=start,
                chunk_size=chunk_size,
                request_size=chunk_size,
                limit=n_chunks,
            ):
                data = bytes(chunk)
                buf.append(data)
                got += len(data)
            if got < expected:
                raise TechnicalError(
                    f"Short read on piece {piece_index}: got {got}/{expected} bytes"
                )

            if byte_cache:
                chunk_idx = first_chunk_idx + piece_index
                merged = b"".join(buf)
                # 首块: 只有该 piece 的尾部 (从 offset 到 piece 末尾) 有完整数据;
                # 补齐头部为 0 会浪费磁盘, 也毫无意义, 只缓存尾部即可
                # 后续块完整缓存
                if piece_index == 0:
                    payload = merged[first_chunk_offset:]
                else:
                    payload = merged
                await byte_cache.put_chunk(req.chat, req.message_id, chunk_idx, payload)
            return buf

        async def chunks():
            queue: asyncio.Queue = asyncio.Queue(maxsize=parallel + 2)

            async def producer():
                try:
                    # 保持至多 parallel 个分段同时在下载, 但按序投递结果
                    inflight = collections.deque()
                    for i in range(total_pieces):
                        inflight.append(asyncio.ensure_future(download_piece(i)))
                        while len(inflight) >= parallel:
                            await queue.put(await inflight.popleft())
                    while inflight:
                        await queue.put(await inflight.popleft())
                    await queue.put(None)
                except Exception as e:
                    await queue.put(e)

            task = asyncio.create_task(producer())
            emitted = 0
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    if isinstance(item, Exception):
                        raise item
                    for chunk in item:
                        rest = bytes_to_read - emitted
                        if rest <= 0:
                            break
                        if len(chunk) > rest:
                            chunk = chunk[:rest]
                        yield chunk
                        emitted += len(chunk)
            finally:
                task.cancel()

        return DownloadFileResp(chunks=chunks(), size=bytes_to_read)

    async def resolve_channel_id(self, channel_id: str) -> int:
        try:
            return int(channel_id)
        except ValueError:
            entity = await self._client.get_entity(f"@{channel_id}")
            if not isinstance(entity, tlt.Channel):
                raise TechnicalError("Expected a Telegram channel")
            return entity.id

    async def _get_me(self) -> GetMeResp:
        me = await self._client.get_me()
        if not isinstance(me, tlt.User):
            raise TechnicalError("Expected a Telegram user")
        return GetMeResp(
            name=(
                f"@{me.username}"
                if me.username
                else f"{me.first_name} {me.last_name or ''}".strip()
            ),
            is_premium=bool(me.premium),
        )


class Session:
    def __init__(self, session_file: str):
        self.session_file = session_file

    def get(self) -> Optional[StringSession]:
        if os.path.exists(self.session_file):
            with open(self.session_file, "r") as f:
                return StringSession(f.read().strip())
        return None

    def save_multibot(self, session_string: str):
        dir_ = os.path.dirname(self.session_file)
        if os.path.isfile(dir_):
            raise Exception(
                f"{dir_} is a session file which only supports one bot session. "
                f"Please remove the file to upgrade to multi-bot version."
            )
        os.makedirs(dir_, exist_ok=True)
        with open(self.session_file, "w") as f:
            f.write(session_string)

    def save(self, session_string: str):
        if not os.path.exists(self.session_file):
            dir_ = os.path.dirname(self.session_file)
            os.makedirs(dir_, exist_ok=True)
        with open(self.session_file, "w") as f:
            f.write(session_string)


async def login_as_account(config: Config) -> TelegramClient:
    if not config.telegram.account:
        raise TechnicalError("Account configuration is missing")

    api_id = config.telegram.api_id
    api_hash = config.telegram.api_hash

    session = Session(config.telegram.account.session_file)
    if sess := session.get():
        client = TelegramClient(sess, api_id, api_hash, proxy=PROXY)
        await client.connect()
    else:
        client = TelegramClient(StringSession(), api_id, api_hash, proxy=PROXY)
        await client.connect()

        phone_number = input("Phone number (with country code): ")
        sms_req = await client.send_code_request(phone_number, force_sms=False)
        code = input("Enter the code you received: ")

        try:
            await client.sign_in(
                phone=phone_number, code=code, phone_code_hash=sms_req.phone_code_hash
            )
        except SessionPasswordNeededError:
            password = input("Enter the 2FA password: ")
            await client.sign_in(password=password)
        except Exception as e:
            logger.error(f"Failed to sign in: {e}")
            raise
        session.save(client.session.save())  # type: ignore

    if (me := await client.get_me()) and isinstance(me, tlt.User) and me.username:
        logger.info(f"logged in as @{me.username}")
    else:
        logger.warning("logged in as account, but no username found")

    return client


async def login_as_bots(config: Config) -> List[TelegramClient]:
    api_id = config.telegram.api_id
    api_hash = config.telegram.api_hash

    bot_tokens = config.telegram.bot.tokens or [config.telegram.bot.token]

    async def login(token: str) -> TelegramClient:
        bot_id, _ = token.split(":")

        session = Session(
            os.path.join(config.telegram.bot.session_file, f"{bot_id}.session")
        )

        if sess := session.get():
            client = TelegramClient(sess, api_id, api_hash, proxy=PROXY)
            await client.connect()
        else:
            client = TelegramClient(StringSession(), api_id, api_hash, proxy=PROXY)
            await client.connect()
            await client.start(bot_token=token)  # type: ignore
            session.save_multibot(client.session.save())  # type: ignore

        if (me := await client.get_me()) and isinstance(me, tlt.User) and me.username:
            logger.info(f"logged in as @{me.username}")
        else:
            logger.warning("logged in as bot, but no username found")

        return client

    return await asyncio.gather(*(login(token) for token in bot_tokens))
