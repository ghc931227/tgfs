import logging
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Literal, Optional, Self, TypedDict

import yaml

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get("TGFS_DATA_DIR", os.path.expanduser("~/.tgfs"))
CONFIG_FILE = os.environ.get("TGFS_CONFIG_FILE", "config.yaml")


@dataclass
class WebDAVConfig:
    host: str
    port: int
    path: str

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(host=data["host"], port=data["port"], path=data["path"])


@dataclass
class ManagerConfig:
    host: str
    port: int

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(host=data["host"], port=data["port"])


@dataclass
class ByteCacheConfig:
    """磁盘字节缓存 (重复拖动进度条时复用已拉取的分段).

    按消息分块存储在磁盘上, 索引持久化, 重启后仍可命中.
    默认关闭; 开启后 dir 为缓存目录 (相对 DATA_DIR 或绝对路径)."""

    enabled: bool = False
    dir: str = "download-cache"
    size_mb: int = 512

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> Self:
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", False)),
            dir=expand_path(data.get("dir", "download-cache")),
            size_mb=max(1, int(data.get("size_mb", 512))),
        )


@dataclass
class MessageCacheConfig:
    """消息元数据持久缓存 (file_reference/位置信息), 减少重复
    get_messages 往返, 缩短首次播放/拖动的响应时间."""

    enabled: bool = False
    dir: str = "message-cache"

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> Self:
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", False)),
            dir=expand_path(data.get("dir", "message-cache")),
        )


@dataclass
class PrefetchConfig:
    """下载并行分段预取. 默认值兼容原有的环境变量行为."""

    parallel: int = 4
    piece_chunks: int = 8

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> Self:
        if not data:
            return cls()
        return cls(
            parallel=max(1, int(data.get("parallel", 4))),
            piece_chunks=max(1, int(data.get("piece_chunks", 8))),
        )


@dataclass
class DownloadConfig:
    chunk_size_kb: int
    prefetch: PrefetchConfig = field(default_factory=PrefetchConfig)
    byte_cache: ByteCacheConfig = field(default_factory=ByteCacheConfig)
    message_cache: MessageCacheConfig = field(default_factory=MessageCacheConfig)

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(
            chunk_size_kb=data["chunk_size_kb"],
            prefetch=PrefetchConfig.from_dict(data.get("prefetch")),
            byte_cache=ByteCacheConfig.from_dict(data.get("byte_cache")),
            message_cache=MessageCacheConfig.from_dict(data.get("message_cache")),
        )


@dataclass
class ScannerConfig:
    enabled: bool = False
    interval_seconds: int = 60
    limit: int = 100
    target_folder: str = "/"
    state_file: str = "scanner-state.yaml"
    include_mime_prefixes: List[str] = field(default_factory=lambda: ["video/"])
    # 本部署补丁: 元数据批量提交, 每 N 个导入文件才更新一次置顶 metadata.json
    # (导入的文件本身不再发 FD 描述消息, 见 tgfs/core/api/file_desc.py 惰性 FD 补丁)
    # 1 = 每个文件都提交 (上游行为); 值越大扫描越快, 但中断时未提交的进度要重扫
    push_batch_size: int = 100
    # 本部署补丁: 按日期归档。开启后导入的文件不再堆在 target_folder 根目录,
    # 而是放进 "<target_folder>/<YYYY>/<mm>" 两级子目录 (按消息日期, 北京时间)
    archive_by_date: bool = False
    # 归档所用日期的时区 (UTC 偏移小时数), 默认北京时间 UTC+8
    archive_timezone: int = 8

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> Self:
        if not data:
            return cls()
        return cls(
            enabled=data.get("enabled", False),
            interval_seconds=data.get("interval_seconds", 60),
            limit=data.get("limit", 100),
            target_folder=data.get("target_folder", "/"),
            state_file=expand_path(data.get("state_file", "scanner-state.yaml")),
            include_mime_prefixes=data.get("include_mime_prefixes", ["video/"]),
            push_batch_size=max(1, int(data.get("push_batch_size", 100))),
            archive_by_date=bool(data.get("archive_by_date", False)),
            archive_timezone=int(data.get("archive_timezone", 8)),
        )


@dataclass
class UserConfig:
    password: str
    readonly: bool

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(password=data["password"], readonly=data.get("readonly", False))


@dataclass
class JWTConfig:
    secret: str
    algorithm: str
    life: int

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(
            secret=data["secret"], algorithm=data["algorithm"], life=data["life"]
        )


@dataclass
class GithubRepoConfig:
    repo: str
    commit: str
    access_token: str

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(
            repo=data["repo"],
            commit=data["commit"],
            access_token=data["access_token"],
        )


class MetadataType(Enum):
    PINNED_MESSAGE = "pinned_message"
    GITHUB_REPO = "github_repo"


class MetadataConfigDict(TypedDict):
    name: str
    type: str
    github_repo: Optional[Dict]


@dataclass
class MetadataConfig:
    name: str
    type: MetadataType
    github_repo: Optional[GithubRepoConfig]

    @classmethod
    def from_dict(cls, data: MetadataConfigDict) -> Self:
        if (
            data.get("type", MetadataType.PINNED_MESSAGE.value)
            == MetadataType.PINNED_MESSAGE.value
        ):
            return cls(
                name=data.get("name", "default"),
                type=MetadataType.PINNED_MESSAGE,
                github_repo=None,
            )
        if data["type"] == MetadataType.GITHUB_REPO.value:
            if not (gh_repo_config := data.get("github_repo")):
                raise ValueError(
                    "GitHub repo configuration is required for GITHUB_REPO type"
                )
            return cls(
                name=data.get("name", "default"),
                type=MetadataType.GITHUB_REPO,
                github_repo=GithubRepoConfig.from_dict(gh_repo_config),
            )
        raise ValueError(
            f"Unknown metadata type: {data['type']}, available options: {', '.join(e.value for e in MetadataType)}"
        )


@dataclass
class ServerConfig:
    host: str
    port: int

    @classmethod
    def from_dict(cls, data: Dict) -> "ServerConfig":
        return cls(host=data["host"], port=data["port"])


@dataclass
class BotChatItemConfig:
    """虚拟对话目录配置 (本部署新增): 把一个 Telegram 对话挂载为 WebDAV 只读目录

    YAML 中支持两种写法:
      字符串: "显示名:chat_id"      (与 TGFS_BOTCHAT 环境变量格式一致)
      字典:   {name: 显示名, chat_id: 数字}
    chat_id 约定: 正数 = 频道(PeerChannel); 负数 = 用户/bot 私聊(PeerUser)
    """

    name: str
    chat_id: int

    @classmethod
    def from_dict(cls, data) -> Self:
        if isinstance(data, str):
            name, _, chat_id = data.rpartition(":")
            if not name or not chat_id.lstrip("-"):
                raise ValueError(f"Invalid botchat item: {data!r}")
            return cls(name=name.strip(), chat_id=int(chat_id.strip()))
        return cls(name=data["name"], chat_id=int(data["chat_id"]))


@dataclass
class TGFSConfig:
    users: dict[str, UserConfig]
    download: DownloadConfig
    scanner: ScannerConfig
    jwt: JWTConfig
    metadata: Dict[str, MetadataConfig]
    server: ServerConfig

    @classmethod
    def from_dict(cls, data: Dict) -> Self:
        metadata_config: Dict[str, MetadataConfigDict] = data.get("metadata", {})

        return cls(
            users=(
                {
                    username: UserConfig.from_dict(user)
                    for username, user in data["users"].items()
                }
                if data["users"]
                else {}
            ),
            download=DownloadConfig.from_dict(data["download"]),
            scanner=ScannerConfig.from_dict(data.get("scanner")),
            jwt=JWTConfig.from_dict(data["jwt"]),
            metadata={
                k: MetadataConfig.from_dict(v) for k, v in metadata_config.items()
            },
            server=ServerConfig.from_dict(data["server"]),
        )


def expand_path(path: str) -> str:
    return os.path.expanduser(os.path.join(DATA_DIR, path)).replace("/", os.path.sep)


@dataclass
class BotConfig:
    token: str
    session_file: str
    tokens: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "BotConfig":
        return cls(
            token=data.get("token", ""),
            tokens=data.get("tokens", []),
            session_file=expand_path(data["session_file"]),
        )


@dataclass
class AccountConfig:
    session_file: str
    used_to_upload: bool
    used_to_download: bool

    @classmethod
    def from_dict(cls, data: dict) -> "AccountConfig":
        return cls(
            session_file=expand_path(data["session_file"]),
            used_to_upload=data.get("used_to_upload", False),
            used_to_download=data.get("used_to_download", False),
        )


@dataclass
class TelegramConfig:
    api_id: int
    api_hash: str
    account: Optional[AccountConfig]
    bot: BotConfig
    private_file_channel: List[str]
    lib: Literal["pyrogram", "telethon"]
    botchat: List[BotChatItemConfig] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "TelegramConfig":
        return cls(
            api_id=data["api_id"],
            api_hash=data["api_hash"],
            account=(
                AccountConfig.from_dict(data["account"]) if "account" in data else None
            ),
            bot=BotConfig.from_dict(data["bot"]),
            private_file_channel=data["private_file_channel"],
            lib=data.get("lib") or "telethon",
            # 虚拟对话目录 (与 private_file_channel 同级: 都是"要访问哪些对话")
            botchat=[
                BotChatItemConfig.from_dict(item)
                for item in data.get("botchat", [])
            ],
        )


@dataclass
class Config:
    telegram: TelegramConfig
    tgfs: TGFSConfig

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        return cls(
            telegram=TelegramConfig.from_dict(data["telegram"]),
            tgfs=TGFSConfig.from_dict(data["tgfs"]),
        )


__config_file_path = expand_path(os.path.join(DATA_DIR, CONFIG_FILE))
__config: Config | None = None


def _load_config(file_path: str) -> Config:
    with open(file_path, "r") as file:
        data = yaml.safe_load(file)
        return Config.from_dict(data)


def get_config() -> Config:
    global __config
    if __config is None:
        logger.info(f"Using configuration file: {__config_file_path}")
        __config = _load_config(__config_file_path)
    return __config
