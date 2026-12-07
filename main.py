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
    """本地部署补丁: 启动后在后台把频道消息历史预热进消息缓存。

    消息缓存 (TGFS_MESSAGE_CACHE_SIZE) 足够大时, 重启后所有目录列表的
    desc/mime 查询全部命中缓存, 首次列表也能秒开, 不用等逐目录冷预取。
    分块拉取(200/批) + 小间隔, 避免触发 Telegram 限流。
    """
    logger = logging.getLogger(__name__)
    for channel_id in config.telegram.private_file_channel:
        metadata_cfg = config.tgfs.metadata[channel_id]
        client = clients[metadata_cfg.name]
        try:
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
            logger.info(
                "Message cache warm-up done for %s: %s messages",
                metadata_cfg.name,
                total,
            )
        except Exception:
            logger.exception("Message cache warm-up failed for %s", metadata_cfg.name)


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
