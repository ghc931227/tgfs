import asyncio
import datetime
import logging
import mimetypes
import os
import re
from dataclasses import dataclass, field
from typing import Dict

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

    @classmethod
    def load(cls, path: str) -> "ScannerState":
        if not path or not os.path.exists(path):
            return cls()
        with open(path, "r") as f:
            data = yaml.safe_load(f) or {}
        return cls(last_message_ids=data.get("last_message_ids", {}))

    def save(self, path: str) -> None:
        if not path:
            return
        if directory := os.path.dirname(path):
            os.makedirs(directory, exist_ok=True)
        with open(path, "w") as f:
            yaml.safe_dump({"last_message_ids": self.last_message_ids}, f)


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


async def _ensure_folder(ops: Ops, folder: str) -> None:
    if folder == "/":
        return
    try:
        ops.cd(folder)
    except FileOrDirectoryDoesNotExist:
        await ops.mkdir(folder.rstrip("/"), parents=True)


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

        for message in messages:
            state.last_message_ids[state_key] = max(
                state.last_message_ids.get(state_key, 0),
                message.message_id,
            )

            if not _message_matches(message, scanner_config.include_mime_prefixes):
                continue

            if not message.document:
                continue

            filename = _unique_name(
                ops,
                folder,
                _name_from_message(message),
                message.message_id,
            )
            remote = os.path.join(folder, filename).replace("\\", "/")
            logger.info(
                "Importing Telegram message %s from channel %s as %s",
                message.message_id,
                channel_id,
                remote,
            )
            await ops.import_from_existing_file_message(
                MessageRespWithDocument(
                    message_id=message.message_id,
                    document=message.document,
                    text=message.text,
                ),
                remote,
            )
            if client.name in gfc:
                gfc[client.name].reset(folder)
            changed = True

    return changed


async def run_scanner(clients: Clients, config: Config) -> None:
    scanner_config = config.tgfs.scanner
    if not scanner_config.enabled:
        return

    logger.info("Starting Telegram channel scanner")
    state = ScannerState.load(scanner_config.state_file)
    while True:
        try:
            if await scan_once(clients, config, state):
                state.save(scanner_config.state_file)
            else:
                state.save(scanner_config.state_file)
        except Exception:
            logger.exception("Telegram channel scanner failed")
        await asyncio.sleep(scanner_config.interval_seconds)
