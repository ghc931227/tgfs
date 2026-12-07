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

    只预热树里真正用到的消息 (FR 指向的消息 + 经典 FD 里的内层文件消息),
    走 get_messages -> 先读磁盘 message_cache, 命中就不请求 Telegram。
    所以第二次以后的启动几乎不发 API 请求, 预热从几分钟降到几秒;
    首次启动才需要按 90 条一批向 Telegram 拉取。
    """
    import json

    logger = logging.getLogger(__name__)

    def collect_fr_ids(node, out: list) -> None:
        out.extend(f.message_id for f in node.find_files())
        for child in node.children:
            collect_fr_ids(child, out)

    async def fetch_chunks(client, ids: list) -> None:
        for i in range(0, len(ids), 90):
            await client.message_api.get_messages(ids[i : i + 90])

    for channel_id in config.telegram.private_file_channel:
        metadata_cfg = config.tgfs.metadata[channel_id]
        client = clients[metadata_cfg.name]
        try:
            fr_ids: list = []
            collect_fr_ids(client.dir_api.root, fr_ids)
            fr_ids = list(dict.fromkeys(fr_ids))
            await fetch_chunks(client, fr_ids)

            # 经典模式: FD 描述消息是 JSON 文本, 解析出内层真实文件消息再预热一轮
            inner: list = []
            for i in range(0, len(fr_ids), 90):
                batch = fr_ids[i : i + 90]
                msgs = await client.message_api.get_messages(batch)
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
            if inner:
                await fetch_chunks(client, inner)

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
