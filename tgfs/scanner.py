import asyncio
import datetime
import json
import logging
import mimetypes
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

import yaml

from tgfs.app.fs_cache import gfc
from tgfs.config import Config
from tgfs.core import Clients, Ops
from tgfs.errors import FileOrDirectoryDoesNotExist
from tgfs.reqres import MessageResp, MessageRespWithDocument

logger = logging.getLogger(__name__)
VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".flv", ".webm"}
)


@dataclass
class ScannerState:
    last_message_ids: Dict[str, int] = field(default_factory=dict)
    # 已成功导入的消息 ID (按元数据名分组), 用于幂等:
    # 服务重启/扫描轮次中断后重扫同一区间时, 跳过已导入的消息, 避免产生重复文件
    imported_message_ids: Dict[str, set] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str) -> "ScannerState":
        if not path or not os.path.exists(path):
            return cls()
        with open(path, "r") as f:
            data = yaml.safe_load(f) or {}
        return cls(
            last_message_ids=data.get("last_message_ids", {}),
            imported_message_ids={
                k: set(v)
                for k, v in (data.get("imported_message_ids") or {}).items()
            },
        )

    def save(self, path: str) -> None:
        if not path:
            return
        if directory := os.path.dirname(path):
            os.makedirs(directory, exist_ok=True)
        # 原子写入: 先写临时文件再 os.replace, 避免进程中断留下截断的状态文件
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w") as f:
            yaml.safe_dump(
                {
                    "last_message_ids": self.last_message_ids,
                    "imported_message_ids": {
                        k: sorted(v)
                        for k, v in self.imported_message_ids.items()
                    },
                },
                f,
            )
        os.replace(tmp_path, path)


def _safe_filename(name: str) -> str:
    name = re.sub(r"[\r\n]+", " ", name).strip()
    name = name.replace("/", "_").replace("\\", "_")
    name = name.lstrip("-").strip()
    return name or "unnamed"


def _extension_from_mime(mime_type: str | None) -> str:
    if not mime_type:
        return ""
    return mimetypes.guess_extension(mime_type) or ""


def _name_from_message(message: MessageResp) -> str:
    if message.document and message.document.file_name:
        name = _safe_filename(message.document.file_name)
    else:
        caption = (message.text or "").strip().splitlines()
        if caption and caption[0].strip():
            name = _safe_filename(caption[0])
        else:
            name = str(message.message_id)

    root, ext = os.path.splitext(name)
    if not ext:
        name = f"{root}{_extension_from_mime(message.document.mime_type if message.document else None)}"
    name = _safe_filename(name)

    timestamp = message.date or datetime.datetime.now(datetime.timezone.utc)
    prefix = timestamp.astimezone(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    if name.startswith(f"{prefix}-"):
        return name
    return f"{prefix}-{name}"


def _message_matches(message: MessageResp, prefixes: list[str]) -> bool:
    if not message.document:
        return False
    mime_type = message.document.mime_type or ""
    if any(mime_type.startswith(prefix) for prefix in prefixes):
        return True
    _, ext = os.path.splitext(message.document.file_name or "")
    return ext.lower() in VIDEO_EXTENSIONS


def _unique_name(ops: Ops, folder: str, name: str, message_id: int) -> str:
    directory = ops.cd(folder)
    try:
        existing = directory.find_file(name)
        if existing.message_id == message_id:
            return name
    except FileOrDirectoryDoesNotExist:
        return name

    root, ext = os.path.splitext(name)
    return _safe_filename(f"{root}-{message_id}{ext}")


async def _mkdirs(ops: Ops, path: str, client_name: str = None) -> None:
    """逐级创建目录。
    注: 上游 Ops.mkdir(parents=True) 有 bug —— 它先 cd(dirname) 再建父目录,
    多级父目录不存在时直接抛异常, 因此这里一级一级建。"""
    parts = [p for p in path.split("/") if p]
    for i in range(1, len(parts) + 1):
        partial = "/" + "/".join(parts[:i])
        try:
            ops.cd(partial)
        except FileOrDirectoryDoesNotExist:
            await ops.mkdir(partial, parents=False)
            if client_name and client_name in gfc:
                gfc[client_name].reset(os.path.dirname(partial) or "/")


async def _ensure_folder(ops: Ops, folder: str, client_name: str = None) -> None:
    """确保目录存在; 若新建了目录, 同步失效 WebDAV 目录缓存(父级两级)"""
    if folder == "/":
        return
    try:
        ops.cd(folder)
    except FileOrDirectoryDoesNotExist:
        await _mkdirs(ops, folder, client_name)


def _archive_subdir(
    message_date: datetime.datetime, tz_offset_hours: int, base_folder: str
) -> str:
    """按消息日期 (换算到指定时区) 计算归档子目录 <base>/YYYY/mm"""
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    local = (message_date or datetime.datetime.now(datetime.timezone.utc)).astimezone(
        tz
    )
    return f"{base_folder.rstrip('/')}/{local.strftime('%Y')}/{local.strftime('%m')}"


async def scan_once(clients: Clients, config: Config, state: ScannerState) -> bool:
    scanner_config = config.tgfs.scanner
    changed = False
    folder = scanner_config.target_folder
    if not folder.startswith("/"):
        folder = f"/{folder}"
    folder = folder.rstrip("/") or "/"

    for channel_id in config.telegram.private_file_channel:
        metadata_cfg = config.tgfs.metadata[channel_id]
        client = clients[metadata_cfg.name]
        ops = Ops(client)
        await _ensure_folder(ops, folder)

        state_key = metadata_cfg.name
        last_id = state.last_message_ids.get(state_key, 0)
        messages = await client.message_api.get_history(last_id, scanner_config.limit)

        # -------------------------------------------------------------
        # 本部署补丁: 元数据批量提交 + 惰性 FD
        #   - 惰性 FD: 导入不再往频道发 FD 描述消息 (见 file_desc.py 补丁)
        #   - 批量提交: 每 push_batch_size 个文件才更新一次置顶 metadata.json
        # 进度 (last_message_ids / imported_message_ids) 只在元数据成功提交后
        # 才落盘; 中断时未提交的文件下轮重扫, 且惰性 FD 模式下重扫不产生垃圾消息
        # -------------------------------------------------------------
        push_batch = max(1, scanner_config.push_batch_size)
        pending_ids: list[int] = []       # 已导入但尚未提交的消息 ID
        batch_max_id = 0                  # 本批已处理到的最大消息 ID
        flushed_max_id = last_id          # 已成功提交到的消息 ID

        async def _commit() -> None:
            """提交元数据 (如有脏数据), 成功后推进并落盘扫描进度"""
            nonlocal pending_ids, batch_max_id, flushed_max_id, changed
            await client.metadata_api.flush()
            flushed_max_id = max(flushed_max_id, batch_max_id)
            state.last_message_ids[state_key] = max(
                state.last_message_ids.get(state_key, 0), flushed_max_id
            )
            if pending_ids:
                state.imported_message_ids.setdefault(state_key, set()).update(
                    pending_ids
                )
                pending_ids = []
                changed = True
            state.save(scanner_config.state_file)

        client.metadata_api.set_push_deferred(True)
        try:
            for message in messages:
                mid = message.message_id

                # 幂等保护: 该消息已导入过则跳过 (重启/中断后重扫时防重复)
                if mid in state.imported_message_ids.get(state_key, set()):
                    batch_max_id = max(batch_max_id, mid)
                    continue

                if not _message_matches(message, scanner_config.include_mime_prefixes):
                    batch_max_id = max(batch_max_id, mid)
                    continue

                if not message.document:
                    batch_max_id = max(batch_max_id, mid)
                    continue

                # 日期归档: 文件落到 <target>/<YYYY>/<mm> (按消息日期)
                if scanner_config.archive_by_date:
                    dest_folder = _archive_subdir(
                        message.date, scanner_config.archive_timezone, folder
                    )
                    await _ensure_folder(ops, dest_folder, client.name)
                else:
                    dest_folder = folder

                filename = _unique_name(
                    ops,
                    dest_folder,
                    _name_from_message(message),
                    mid,
                )
                remote = os.path.join(dest_folder, filename).replace("\\", "/")
                logger.info(
                    "Importing Telegram message %s from channel %s as %s",
                    mid,
                    channel_id,
                    remote,
                )
                # 注意: batch_max_id 只在该消息导入成功后推进。
                # 若导入抛异常, finally 里的 _commit 不会越过失败的消息,
                # 下一轮会从失败消息处重扫 (幂等保护避免重复导入)。
                await ops.import_from_existing_file_message(
                    MessageRespWithDocument(
                        message_id=mid,
                        document=message.document,
                        text=message.text,
                    ),
                    remote,
                )
                if client.name in gfc:
                    gfc[client.name].reset(dest_folder)
                batch_max_id = max(batch_max_id, mid)
                pending_ids.append(mid)
                if len(pending_ids) >= push_batch:
                    await _commit()
        finally:
            try:
                await _commit()  # 收尾: 提交剩余未提交的导入 (若有)
            finally:
                client.metadata_api.set_push_deferred(False)

    return changed


def _load_date_cache(path: str) -> Dict[int, str]:
    try:
        with open(path, "r") as f:
            return {int(k): v for k, v in json.load(f).items()}
    except Exception:
        return {}


def _save_date_cache(cache: Dict[int, str], path: str) -> None:
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({str(k): v for k, v in cache.items()}, f)
        os.replace(tmp, path)
    except Exception:
        logger.exception("Save archive date cache failed")


async def _fetch_message_dates(
    client,
    ids: List[int],
    cache: Dict[int, str] = None,
    cache_path: str = None,
) -> Dict[int, datetime.datetime]:
    """批量获取消息日期 (每批 100 个, 防 flood)。
    经典模式导入的文件其 message_id 指向 FD 描述消息 (JSON 文本),
    会解析出内层真实文件消息 ID, 追溯其真实日期。
    cache/cache_path: 本地日期缓存 (JSON), 避免重启后重复拉取。"""
    dates: Dict[int, datetime.datetime] = {}
    todo: List[int] = []
    for mid in ids:
        if cache is not None and mid in cache:
            try:
                dates[mid] = datetime.datetime.fromisoformat(cache[mid])
                continue
            except Exception:
                pass
        todo.append(mid)

    inner_ids: Dict[int, int] = {}  # FD 消息 ID -> 内层文件消息 ID
    for i in range(0, len(todo), 100):
        batch = todo[i : i + 100]
        try:
            msgs = await client.message_api.get_messages(batch)
        except Exception:
            logger.exception("Fetch message dates failed for batch %s..%s", batch[0], batch[-1])
            continue
        for mid, m in zip(batch, msgs or []):
            if not m:
                continue
            if m.date:
                dates[mid] = m.date
                if cache is not None:
                    cache[mid] = m.date.isoformat()
            text = (m.text or "").lstrip()
            if text.startswith("{"):
                try:
                    data = json.loads(text)
                    fids = (data.get("versions") or [{}])[0].get("message_ids") or []
                    if fids:
                        inner_ids[mid] = int(fids[0])
                except Exception:
                    pass
        if cache is not None and cache_path:
            _save_date_cache(cache, cache_path)
    if inner_ids:
        unique_inner = list(set(inner_ids.values()))
        inner_dates: Dict[int, datetime.datetime] = {}
        for i in range(0, len(unique_inner), 100):
            batch = unique_inner[i : i + 100]
            try:
                msgs = await client.message_api.get_messages(batch)
            except Exception:
                continue
            for mid, m in zip(batch, msgs or []):
                if m and m.date:
                    inner_dates[mid] = m.date
        for fd_id, file_id in inner_ids.items():
            if inner_dates.get(file_id):
                dates[fd_id] = inner_dates[file_id]
                if cache is not None:
                    cache[fd_id] = inner_dates[file_id].isoformat()
        if cache is not None and cache_path:
            _save_date_cache(cache, cache_path)
    return dates


async def archive_existing_by_date(clients: Clients, config: Config) -> int:
    """本部署补丁: 日期归档迁移。
    把 target_folder 根目录下散落的已索引文件移动到 <YYYY>/<mm> 子目录
    (按消息日期)。只改本地内存元数据树 + 一次置顶 metadata.json 提交,
    不产生任何 Telegram 消息、不重新上传文件。
    幂等: 根目录没有散落文件时零开销直接跳过, 因此每轮扫描都执行也安全。"""
    scanner_config = config.tgfs.scanner
    if not scanner_config.archive_by_date:
        return 0
    total = 0
    for channel_id in config.telegram.private_file_channel:
        metadata_cfg = config.tgfs.metadata[channel_id]
        client = clients[metadata_cfg.name]
        ops = Ops(client)
        folder = scanner_config.target_folder
        if not folder.startswith("/"):
            folder = f"/{folder}"
        folder = folder.rstrip("/") or "/"

        root_dir = ops.cd(folder)
        if not root_dir.files:
            continue

        items = [(fr, fr.message_id) for fr in list(root_dir.files)]
        logger.info(
            "Date archive: migrating %s loose files under %s (%s)",
            len(items), folder, channel_id,
        )
        cache_path = os.path.join(
            os.path.dirname(scanner_config.state_file) or ".",
            "archive-date-cache.json",
        )
        dates = await _fetch_message_dates(
            client, [mid for _, mid in items], _load_date_cache(cache_path), cache_path
        )

        moved = 0
        moved_dirs = set()
        client.metadata_api.set_push_deferred(True)
        try:
            for fr, mid in items:
                dt = dates.get(mid)
                if not dt:
                    continue
                dest_path = _archive_subdir(
                    dt, scanner_config.archive_timezone, folder
                )
                try:
                    dest = ops.cd(dest_path)
                except FileOrDirectoryDoesNotExist:
                    await _mkdirs(ops, dest_path, client.name)
                    dest = ops.cd(dest_path)
                # 重名保护: 目标目录已有同名文件时追加消息 ID 后缀
                name = fr.name
                if any(f.name == name for f in dest.files):
                    root_, ext = os.path.splitext(name)
                    name = f"{root_}-{mid}{ext}"
                root_dir.files.remove(fr)
                fr.name = name
                fr.location = dest
                dest.files.append(fr)
                moved += 1
                moved_dirs.add(dest_path)
            if moved:
                await client.metadata_api.flush()  # 强制真实提交到置顶消息
        finally:
            client.metadata_api.set_push_deferred(False)

        if moved:
            total += moved
            logger.info("Date archive: moved %s files under %s", moved, folder)
            if client.name in gfc:
                gfc[client.name].reset(folder)
                for d in moved_dirs:
                    gfc[client.name].reset(d)
                    parent = os.path.dirname(d.rstrip("/")) or "/"
                    gfc[client.name].reset(parent)
    return total


async def run_scanner(clients: Clients, config: Config) -> None:
    scanner_config = config.tgfs.scanner
    if not scanner_config.enabled:
        return

    logger.info("Starting Telegram channel scanner")
    state = ScannerState.load(scanner_config.state_file)
    while True:
        try:
            # 日期归档迁移: 把根目录散落的已索引文件移入 YYYY/mm (幂等, 每轮检查)
            try:
                moved = await archive_existing_by_date(clients, config)
                if moved:
                    logger.info("Date archive moved %s files in this round", moved)
            except Exception:
                logger.exception("Date archive migration failed")
            await scan_once(clients, config, state)
        except Exception:
            logger.exception("Telegram channel scanner failed")
            # 异常时也保存进度, 避免下一轮从旧位置重扫
            # (已导入的消息 ID 也在 state 里, 重扫也不会产生重复)
            state.save(scanner_config.state_file)
        await asyncio.sleep(scanner_config.interval_seconds)
