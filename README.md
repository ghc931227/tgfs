<p align="center">
  <img src="https://raw.githubusercontent.com/TheodoreKrypton/tgfs/master/tgfs.png" alt="logo" width="100"/>
</p>

[![Docker](https://img.shields.io/badge/docker-%230db7ed.svg?style=for-the-badge&logo=docker&logoColor=white)](https://hub.docker.com/r/wheatcarrier/tgfs)
[![Telegram Group](https://img.shields.io/badge/telegram-group-blue?style=for-the-badge&logo=telegram)](https://theodorekrypton.github.io/tgfs/join-group)
[![Telegram Mini App](https://img.shields.io/badge/telegram-miniapp-blue?style=for-the-badge&logo=telegram)](https://theodorekrypton.github.io/tgfs/telegram-mini-app)
[![Codecov](https://img.shields.io/codecov/c/github/TheodoreKrypton/tgfs?style=for-the-badge)](https://codecov.io/gh/TheodoreKrypton/tgfs)

# tgfs

# 本 Fork 与上游 (TheodoreKrypton/tgfs) 的区别

> 基于 zhimian/_tgfs 分支扩展。以下为本仓库全部增量改动，按功能分组。

## 1. 网络与下载
- **`TGFS_PROXY` 代理支持**：Telethon 客户端可配置 socks5 代理（如 `socks5://127.0.0.1:1085`），解决无法直连 Telegram DC 的部署环境
- **并行分段下载**：大文件下载拆为多段并发拉取，显著提升流媒体播放体验
  - `TGFS_DOWNLOAD_PARALLEL`：并发段数（默认 4，本部署用 8）
  - `TGFS_DOWNLOAD_PIECE_CHUNKS`：每段块数（默认 8，本部署用 2，即 2MB/段，首字节更快）
  - 同时修复了生产者协程未真正并发执行的问题

## 2. 稳定性修复（上游 bug）
- **重启后文件大小丢失**：`TGFSFileVersion.from_dict` 未读取 `size` 与 `message_ids` 字段（上游 `to_dict` 写了但 `from_dict` 没读），导致重启后所有文件显示 0 字节
- **bot 无法读取用户发布的频道消息**：文件描述符被误判无效；现改为优先使用用户账号（account）读取消息
- **`Ops.mkdir(parents=True)` 多级目录创建必失败**：上游先 `cd(父目录)` 再建父目录，父目录不存在时直接抛异常；改为逐级创建
- **未知路径段导致 500**：WebDAV 请求不存在的路径段（如 `/.screenshot` 探测）触发 `KeyError` 500，改为返回 404

## 3. 频道扫描器（scanner）增强
- **幂等导入**：状态文件记录已导入的消息 ID（`imported_message_ids`），每条导入即落盘，重启/中断后重扫不会产生重复文件
- **按日期归档（新增功能）**：`archive_by_date: true` 时，导入的文件自动按消息日期落入 `YYYY/mm` 两级目录（如 `2022/08/xxx.mp4`）；`archive_timezone` 指定时区（默认北京时间）
  - 已索引的散落文件也会自动原地归档——纯内存元数据树移动 + 一次置顶消息提交，不产生任何额外 Telegram 消息
  - 附带日期持久缓存（`archive-date-cache.json`），重启/重试无需重新抓取
- **批量元数据提交**：`push_batch_size`（默认 100）——导入 N 个文件才提交一次置顶元数据，避免逐文件编辑置顶消息

## 4. 导入零消息（惰性文件描述符）
- **导入不再为每个文件发送 FD 描述消息**：扫描导入的文件直接引用频道里已有的文件消息，WebDAV 读取时从文件消息现场合成描述符
- 效果：索引一个 1.2 万文件的频道，频道里**一条多余消息都不会产生**（上游每文件发一条 JSON 文本消息）
- 配合批量提交，重导入也完全幂等（同名同消息直接跳过）

## 5. botchat：把任意 Telegram 对话挂载为 WebDAV 目录（新增功能）
- 在 `config.yaml` 的 `telegram.botchat` 段配置（支持字符串 `显示名:chat_id` 或字典写法；环境变量 `TGFS_BOTCHAT` 作为后备）
- 目录列表 = 该对话中的文件消息（文件名 = `消息ID-原始文件名`）；下载用用户账号按需流式拉取，**不落盘、不转存**
- **视图层删除/移动**：DELETE = 本地隐藏该消息；MOVE = 改名/移入虚拟子目录（自动创建）；Telegram 消息本体不受影响，随时可通过编辑 `botchat-view.json` 还原
- 移出虚拟目录（= 转存）仍被拒绝，保持只读直通语义
- 注意：读取私聊必须配置 `account`（bot 读不了用户私聊）

## 6. 大目录列表性能（新增）
- **消除 PROPFIND 的 O(n²) 查找**：上游每列一个文件都要 `stat_file()` 线性扫一遍所在目录，上万个文件的月份目录一次列表要一两分钟；现在 `Folder` 一次性建好「名字 → 文件引用」映射并直接传给 `Resource`，冷渲染从 ~160s 降到 ~10s
- **PROPFIND 渲染结果缓存**：按 `(路径, 深度)` 缓存整段 XML，目录内容变更时自动失效；统一返回全属性响应，rclone / openlist / Windows 资源管理器等属性集各不相同的客户端都能命中
- **启动预热 + 预渲染**：先把元数据树引用到的消息从磁盘 `message-cache` 灌进内存（不发 API 请求），再预渲染所有目录的列表响应；服务启动约 30 秒后全部目录秒开
- **消息元数据持久化**：`tgfs.download.message_cache` 把消息位置信息落盘，重启后无需重新拉取整个频道历史（原本要 8 分钟并触发限流）
- **修复 `MessageApi._size()` 减反**（`begin - end + 1` 恒为负），大文件并行下载此前从未生效

## 7. 稳定性修复（第二批，均为上游 / fork 遗留 bug）
- **下载随机返回 0 字节并断连**：下载轮换池里混入的 bot 读不到「用户账号发的消息」，`download_file` 重新取消息时拿到空描述符；异常发生在 `StreamingResponse` 迭代阶段，表现为 206 之后 0 字节、h11 报 `Too little data for declared Content-Length`。现在下载固定走用户账号
- **元数据提交死循环**：置顶 `metadata.json` 只能由作者本人编辑，而 `next_bot` 在 bot 与账号间轮换，轮到非作者就报 `Message author required` 并用同一个客户端无限重试，把 scanner 和所有 WebDAV 写操作一起卡死；改为逐个尝试池中所有客户端
- **字节缓存污染**：`metadata.json` 通过 `edit_message_media` 反复替换内容，消息 ID 不变；磁盘字节缓存没有版本号，会把旧内容的前 2MB 与新内容的后半段拼成损坏的 JSON（服务直接起不来）。现在替换内容时自动清掉该消息的字节缓存
- **编辑消息后缓存不回填**：上游编辑前把缓存项置 `None` 却不回填，导致「PUT 之后立刻 GET」返回 404；现在编辑后立即回填，失败则删除该缓存项
- **文件在 Telegram 里已被删除时 HEAD/GET 崩溃**：`size` 为 `-1` 被写进 `Content-Length`，h11 抛 `LocalProtocolError` 直接断连；改为返回 404

## 8. 其他
- 元数据备份脚本 `backup_metadata.py` + cron（每日 04:00 备份置顶元数据 JSON，保留 14 份）
- `serve.sh` 启动/重启脚本（环境变量集中管理，可挂入 crontab `@reboot`）

---



Telegram becomes a WebDAV server.

Refer to [getting started](https://theodorekrypton.github.io/tgfs/) for installation and usage. (Docker or other container engine is required)

Refer to the [wiki page](https://github.com/TheodoreKrypton/tgfs/wiki/TGFS-Wiki) for technical detail.

## Tested Clients
* [rclone](https://rclone.org/)
* [Cyberduck](https://cyberduck.io/)
* [WinSCP](https://winscp.net/)
* [Documents](https://readdle.com/documents) by Readdle
* [VidHub](https://okaapps.com/product/1659622164)

## Features
* Upload and download files to/from a private Telegram channel via WebDAV
* Group files on Telegram channels into folders
* Infinite versioning of files and folders (Folder versioning is only available when Metadata is maintained on Github repository)
* Importing files that are already on Telegram (Only via the Telegram Mini App)
* File size is unlimited (larger files are chunked into parts but appear as a single file to the user)
* Live streaming of videos

## Read-only Channel Scanner

TGFS can periodically index existing Telegram file messages into WebDAV without
uploading through WebDAV. Enable the scanner to import new matching messages
from configured `private_file_channel` entries:

```yaml
tgfs:
  users:
    webdav:
      password: your_password
      readonly: true
  scanner:
    enabled: true
    interval_seconds: 60
    limit: 100
    target_folder: /
    state_file: scanner-state.yaml
    include_mime_prefixes:
      - video/
```

The scanner reuses TGFS' existing import flow, so it creates TGFS file
descriptor messages in the backing Telegram channel. Use `readonly: true` for
WebDAV users when the endpoint should not allow uploads, deletes, moves, or
directory changes.


## Demo Server
* WebDAV URL: `https://tgfs-demo.wheatcarrier.site/webdav`
* `username` and `password` can be any
* File channel on Telegram: [@tgfsdemo](https://t.me/tgfsdemo)
* Github repository for metadata: [https://github.com/tgfs-demo/tgfs-demo](https://github.com/tgfs-demo/tgfs-demo)
* Config file: [config.yaml](https://github.com/TheodoreKrypton/tgfs/blob/master/demo-config.yaml)

## Development

Install the dependencies:
```bash
poetry install
```

Run the app:
```bash
poetry run python main.py
```

Typecheck && lint:
```bash
make mypy
make ruff
```

Before committing and pushing, run the following command to install git hooks:
```bash
pre-commit install
```
