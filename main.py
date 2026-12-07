import asyncio
import logging

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)

try:
    import uvloop  # type: ignore[import]

    uvloop.install()
except ImportError:
    logging.warning("uvloop is not installed, using default event loop")

from uvicorn.config import Config as UvicornConfig
from uvicorn.server import Server

from tgfs.app import create_app
from tgfs.config import Config, get_config
from tgfs.core import Client, Clients
from tgfs.scanner import run_scanner
from tgfs.telegram import PyrogramAPI, TDLibApi, TelethonAPI, pyrogram, telethon


async def create_clients(config: Config) -> Clients:
    if config.telegram.lib == "pyrogram":
        tdlib_api = TDLibApi(
            account=(
                PyrogramAPI(await pyrogram.login_as_account(config))
                if config.telegram.account
                else None
            ),
            bots=[PyrogramAPI(bot) for bot in await pyrogram.login_as_bots(config)],
        )
    else:
        tdlib_api = TDLibApi(
            account=(
                TelethonAPI(await telethon.login_as_account(config))
                if config.telegram.account
                else None
            ),
            bots=[TelethonAPI(bot) for bot in await telethon.login_as_bots(config)],
        )

    clients: Clients = {}

    for channel_id in config.telegram.private_file_channel:
        metadata_cfg = config.tgfs.metadata[channel_id]
        clients[metadata_cfg.name] = await Client.create(
            channel_id,
            metadata_cfg,
            tdlib_api,
            (
                config.telegram.account.used_to_upload
                if config.telegram.account
                else False
            ),
        )
    return clients


async def run_server(app, host: str, port: int, name: str):
    """Run a server with proper configuration"""
    logger = logging.getLogger(__name__)
    logger.info(f"Starting {name} server on {host}:{port}")

    server_config = UvicornConfig(
        app,
        host=host,
        port=port,
        loop="none",
        log_level="info",
    )
    server = Server(config=server_config)
    await server.serve()


async def warm_message_cache(clients: Clients, config: Config) -> None:
    """本地部署补丁: 启动后在后台把元数据树引用到的消息预热进内存缓存。

    策略 (磁盘优先, 尽量不碰 Telegram):
      1. 遍历元数据树收集所有 FR 指向的消息 ID, 先看磁盘 message_cache;
         命中就直接进内存, 不发任何 API 请求。
      2. 只有磁盘里缺的那部分, 才用 get_history 整段拉频道历史补齐
         (按 ID 批量 get_messages 会被 GetMessagesRequest 限流到 ~28s/批,
         2 万多条要跑几个小时; get_history 整段拉只要几分钟),
         并且拉到的消息会落盘, 下次启动第 1 步就能全部命中。
    """
    import json

    logger = logging.getLogger(__name__)

    def collect_fr_ids(node, out: list) -> None:
        out.extend(f.message_id for f in node.find_files())
        for child in node.children:
            collect_fr_ids(child, out)

    async def sweep_history(client) -> int:
        min_id = 0
        total = 0
        while True:
            msgs = await client.message_api.get_history(min_id, 200)
            if not msgs:
                break
            total += len(msgs)
            min_id = max(m.message_id for m in msgs)
            if len(msgs) < 200:
                break
            await asyncio.sleep(0.2)
        return total

    for channel_id in config.telegram.private_file_channel:
        metadata_cfg = config.tgfs.metadata[channel_id]
        client = clients[metadata_cfg.name]
        try:
            fr_ids: list = []
            collect_fr_ids(client.dir_api.root, fr_ids)
            fr_ids = list(dict.fromkeys(fr_ids))

            meta_store = None
            try:
                from tgfs.utils.message_meta_store import get_message_meta_store

                meta_store = get_message_meta_store()
            except Exception:
                pass

            chat_id = client.message_api.private_file_channel
            need_api: list = []
            if meta_store is not None:
                # 直接把磁盘上的消息元数据灌进内存缓存, 不经过 message broker
                # (broker 每批要 sleep 0.5s 合并请求, 2 万多条要多花两分钟)。
                from tgfs.utils.message_cache import channel_cache

                id_cache = channel_cache(chat_id).id
                for mid in fr_ids:
                    if id_cache.has(mid):
                        continue
                    if meta_store.is_missing(chat_id, mid):
                        id_cache[mid] = None
                        continue
                    stored = meta_store.get(chat_id, mid)
                    if stored is not None:
                        id_cache[mid] = stored
                    else:
                        need_api.append(mid)
            else:
                need_api = list(fr_ids)

            logger.info(
                "Warm-up %s: %s refs, %s need Telegram",
                metadata_cfg.name,
                len(fr_ids),
                len(need_api),
            )

            if need_api:
                swept = await sweep_history(client)
                logger.info("History sweep for %s: %s messages", metadata_cfg.name, swept)

            # 经典模式: FD 描述消息是 JSON 文本, 解析出内层真实文件消息再补一轮
            inner: list = []
            for i in range(0, len(fr_ids), 90):
                msgs = await client.message_api.get_messages(fr_ids[i : i + 90])
                for msg in msgs:
                    if not msg:
                        continue
                    text = (getattr(msg, "text", "") or "").lstrip()
                    if not text.startswith("{"):
                        continue
                    try:
                        for v in json.loads(text).get("versions") or []:
                            inner.extend((v.get("message_ids") or [])[:1])
                    except Exception:
                        pass
            inner = list(dict.fromkeys(inner))
            for i in range(0, len(inner), 90):
                await client.message_api.get_messages(inner[i : i + 90])

            logger.info(
                "Message cache warm-up done for %s: %s refs + %s inner messages",
                metadata_cfg.name,
                len(fr_ids),
                len(inner),
            )
        except Exception:
            logger.exception("Message cache warm-up failed for %s", metadata_cfg.name)

    # 预渲染各目录的 PROPFIND 响应缓存, 重启后首次列表也秒开。
    # 放在消息预热之后, 渲染全程命中消息缓存, 不再产生 API 请求。
    try:
        from asgidav.app import prime_propfind_cache
        from asgidav.reqres import PropfindRequest
        from tgfs.app.webdav.folder import Folder

        default_props = PropfindRequest.props
        base_path = "/webdav"

        async def prerender(client, dir_node, rel: str) -> None:
            # 注意: Folder 的路径必须以 "/" 结尾, 否则子目录拼接会丢分隔符
            # (曾导致 "/2026" + "10" -> "/202610" 的预渲染失败)
            member = Folder(rel, client)
            await prime_propfind_cache(member, 1, default_props, base_path)
            for child in dir_node.children:
                await prerender(client, child, f"{rel.rstrip('/')}/{child.name}/")

        for channel_id in config.telegram.private_file_channel:
            metadata_cfg = config.tgfs.metadata[channel_id]
            client = clients[metadata_cfg.name]
            root_node = client.dir_api.root
            # client 的树根即 WebDAV 的 /<metadata_name>/, 子目录相对它展开
            await prerender(client, root_node, "/")
            logger.info("Propfind cache prerender done for %s", metadata_cfg.name)
    except Exception:
        logger.exception("Propfind cache prerender failed")


async def main():
    config = get_config()

    clients = await create_clients(config)

    app = create_app(clients, config)
    asyncio.create_task(run_scanner(clients, config))
    asyncio.create_task(warm_message_cache(clients, config))
    await run_server(app, config.tgfs.server.host, config.tgfs.server.port, "TGFS")


if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(main())
