import asyncio
import logging
from dataclasses import dataclass
from functools import reduce
from typing import List, Optional, Set

from tgfs.config import get_config
from tgfs.reqres import GetMessagesReq, GetMessagesResp, MessageResp
from tgfs.telegram.interface import ITDLibClient, TDLibApi
from tgfs.utils.message_cache import channel_cache

DELAY = 0.5
BOTS_COUNT = len(get_config().telegram.bot.tokens)


logger = logging.getLogger(__name__)


@dataclass
class Request:
    ids: list[int]
    future: asyncio.Future[GetMessagesResp]


class MessageBroker:
    def __init__(self, tdlib: TDLibApi, private_file_channel: int):
        self.tdlib = tdlib
        self.__requests: List[Request] = []
        self.__lock = asyncio.Lock()
        self.__task: Optional[asyncio.Task] = None
        self.private_file_channel = private_file_channel

    async def get_messages(self, ids: list[int]) -> list[Optional[MessageResp]]:
        cache = channel_cache(self.private_file_channel).id
        # 本地部署补丁: 只要所有 id 都有缓存条目(含已删除消息的 None)就直接返回。
        # 原判断 (all not None) 会让"频道里已删除的消息"永远缓存 miss,
        # 导致含这种文件的目录每次 PROPFIND 都重新发起大量 API 请求。
        if all(cache.has(i) for i in ids):
            return cache.gets(ids)

        loop = asyncio.get_running_loop()
        future = loop.create_future()

        async with self.__lock:
            self.__requests.append(Request(ids, future))
            if self.__task and not self.__task.done():
                self.__task.cancel()
            self.__task = loop.create_task(self.process_requests())
        return await future

    async def process_requests(self):
        await asyncio.sleep(DELAY)
        async with self.__lock:
            requests, self.__requests = self.__requests, []

        if not requests:
            return

        ids: Set[int] = reduce(lambda full, req: full.union(req.ids), requests, set())

        # 本地部署补丁: bot 无法读取频道中"用户账号发的消息"(Telegram API 限制,
        # 只能读 bot 自己发的)。配置了 account 时优先用账号拉消息,
        # 否则 _validate_fv 会把所有用户上传文件的版本误判为无效 (size 变 -1)。
        clients: List[ITDLibClient] = []
        if self.tdlib.account is not None:
            clients.append(self.tdlib.account)
        clients.extend(self.tdlib.bots)

        e: Optional[Exception] = None
        for client in clients:
            try:

                messages = await client.get_messages(
                    GetMessagesReq(
                        chat=self.private_file_channel, message_ids=tuple(ids)
                    )
                )

                messages_map = {
                    msg.message_id: msg for msg in messages if msg is not None
                }

                for r in requests:
                    if not r.future.done():
                        r.future.set_result(
                            [messages_map.get(msg_id) for msg_id in r.ids]
                        )
                return
            except asyncio.CancelledError:
                pass
            except Exception as ex:
                e = ex
                me = await client.get_me()
                logger.error(
                    f"{me.name} failed to get messages: {ex}, retrying with next client..."
                )
        if not e:
            return

        logger.error(
            "All clients failed to get messages, propagating exception to all requests."
        )
        for request in requests:
            if e and not request.future.done():
                request.future.set_exception(e)
