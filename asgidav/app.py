import asyncio
import email.utils
import logging
from collections.abc import Awaitable
from http import HTTPStatus
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse

from .folder import Folder
from .member import Member
from .reqres import PropfindRequest, propfind
from .resource import Resource

logger = logging.getLogger(__name__)

# 本地部署补丁: PROPFIND 渲染结果缓存。
# 大目录 (如上万个文件的月份目录) 每次请求都重新渲染 XML, 要几十秒甚至超时。
# 缓存按 (路径, 深度, 属性集) 键控, 目录内容变更时由 tgfs 的 FSCache.reset
# 通过 invalidate_propfind_cache() 失效。botchat 等虚拟目录由调用方过滤排除。
_propfind_cache: dict[str, str] = {}


def _propfind_related(entry_path: str, reset_path: str) -> bool:
    """判断缓存条目路径是否与被变更的路径相关 (条目路径含客户端名前缀)。"""
    if entry_path == reset_path or entry_path.endswith(reset_path):
        return True
    # reset_path 是 entry_path 的某一段路径 (条目为 reset_path 的后代目录/文件)
    idx = entry_path.find(reset_path)
    return (
        idx > 0
        and entry_path[idx - 1] == "/"
        and (
            len(entry_path) == idx + len(reset_path)
            or entry_path[idx + len(reset_path)] == "/"
        )
    )


async def prime_propfind_cache(member: Member, depth: int, props, base_path: str) -> None:
    """本地部署补丁: 预渲染某目录的 PROPFIND 响应并存入缓存。

    启动预热阶段调用, 让重启后用户第一次列表也能秒开。
    member.path 即请求路径 (含客户端名前缀), 与 handle_propfind 的键一致。
    """
    key_path = "/" + member.path.strip("/") if member.path.strip("/") else "/"
    key = f"{key_path}|{depth}"
    if key in _propfind_cache:
        return
    try:
        _propfind_cache[key] = await propfind((member,), depth, props, base_path)
    except Exception:
        logger.exception("prime_propfind_cache failed for %s", member.path)


def invalidate_propfind_cache(path: str = "") -> None:
    """目录内容变更时失效相关缓存。path 为相对路径 (不含客户端名前缀),
    采用后缀匹配以命中各客户端前缀下的同路径条目; path 为根时全部清空。"""
    if not _propfind_cache:
        return
    p = "/" + path.strip("/") if path.strip("/") else "/"
    if p == "/":
        _propfind_cache.clear()
        return
    doomed = [k for k in _propfind_cache if _propfind_related(k.split("|", 1)[0], p)]
    for k in doomed:
        _propfind_cache.pop(k, None)


def split_path(path: str) -> tuple[str, str]:
    path = path.strip("/")
    parts = path.rsplit("/", 1)
    if len(parts) == 1:
        return "/", parts[0]
    return parts[0], parts[1]


def extract_path_from_destination(destination: str) -> str:
    if destination.startswith(("http://", "https://")):
        parsed = urlparse(destination)
        path = parsed.path
    else:
        path = destination
    return unquote(path)


METHODS = frozenset(
    {
        "GET",
        "HEAD",
        "POST",
        "PUT",
        "DELETE",
        "OPTIONS",
        "PROPFIND",
        "COPY",
        "MOVE",
        "MKCOL",
        "LOCK",
        "UNLOCK",
    }
)


def unix_ms_to_http_date(t: int) -> str:
    return email.utils.formatdate(t / 1000, usegmt=True)


def parse_range_header(
    range_header: str, content_length: int
) -> Optional[tuple[int, int]]:
    """Parse a Range header.

    Returns:
        (begin, end_exclusive) for a valid, satisfiable range.
        None when the header is malformed or unsupported, in which case the
        Range header should be ignored and the full content served (RFC 9110).
    Raises:
        ValueError when the range is syntactically valid but unsatisfiable,
        which should be answered with 416.
    """
    if not range_header.startswith("bytes="):
        return None

    range_value = range_header[len("bytes=") :].strip()
    if "," in range_value:
        # multiple ranges are not supported -> ignore the header
        return None
    if "-" not in range_value:
        return None

    begin_str, end_str = range_value.split("-", 1)

    try:
        if not begin_str:
            suffix_length = int(end_str)
            if suffix_length <= 0:
                return None
            begin = max(content_length - suffix_length, 0)
            end_exclusive = content_length
        else:
            begin = int(begin_str)
            end_exclusive = int(end_str) + 1 if end_str else content_length
    except ValueError:
        # non-integer offsets -> malformed header, ignore it
        return None

    if begin < 0 or begin >= content_length or end_exclusive <= begin:
        raise ValueError("Unsatisfiable range")
    return begin, min(end_exclusive, content_length)


def create_app(
    get_member: Callable[[str], Awaitable[Optional[Member]]],
    base_path: str = "",
    propfind_cacheable: Optional[Callable[[str], bool]] = None,
) -> FastAPI:
    async def root() -> Folder:
        res = await get_member("/")
        if not res or not isinstance(res, Folder):
            raise ValueError("/ is not a Folder")
        return res

    common_headers = {
        "DAV": "1, 2",
        "MS-Author-Via": "DAV",
    }

    NOT_FOUND = Response(status_code=HTTPStatus.NOT_FOUND, headers=common_headers)
    CREATED = Response(status_code=HTTPStatus.CREATED.value, headers=common_headers)
    NO_CONTENT = Response(status_code=HTTPStatus.NO_CONTENT, headers=common_headers)
    METHOD_NOT_ALLOWED = Response(
        status_code=HTTPStatus.METHOD_NOT_ALLOWED,
        headers=common_headers,
    )

    def CONFLICT(detail: str) -> Response:
        return Response(status_code=HTTPStatus.CONFLICT, content=detail)

    def BAD_REQUEST(detail: str) -> Response:
        return Response(status_code=HTTPStatus.BAD_REQUEST, content=detail)

    def RANGE_NOT_SATISFIABLE(content_length: int) -> Response:
        return Response(
            status_code=HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
            headers=common_headers | {"Content-Range": f"bytes */{content_length}"},
        )

    app = FastAPI()

    @app.options(path="/{path:path}")
    async def options():
        return Response(
            status_code=HTTPStatus.OK,
            headers=common_headers
            | {
                "Allow": ", ".join(METHODS),
                "Cache-Control": "no-cache",
            },
        )

    @app.api_route("/{path:path}", methods=["PROPFIND"])
    async def handle_propfind(request: Request, path: str):
        r = await PropfindRequest.from_request(request)
        cache_key = None
        if propfind_cacheable is not None and propfind_cacheable(path):
            key_path = "/" + path.strip("/") if path.strip("/") else "/"
            # 本地部署补丁: 缓存键只按 (路径, 深度), 不再区分客户端请求的属性集。
            # 不同客户端 (rclone / openlist / Windows 资源管理器) 请求的属性集各不
            # 相同, 按属性集分键会让预渲染的缓存几乎全部落空, 上万文件的目录
            # 每次都要重新渲染 (十几秒)。统一返回全属性响应, 多余属性客户端会
            # 自行忽略, 实测各客户端均正常。
            cache_key = f"{key_path}|{r.depth}"
            if (cached := _propfind_cache.get(cache_key)) is not None:
                return Response(
                    cached,
                    status_code=HTTPStatus.MULTI_STATUS,
                    media_type="application/xml; charset=utf-8",
                    headers=common_headers
                    | {"Content-Type": "application/xml; charset=utf-8"},
                )
        if member := await get_member(path):
            resp = await propfind(
                (member,), r.depth, PropfindRequest.props, base_path
            )
            if cache_key is not None:
                _propfind_cache[cache_key] = resp
            return Response(
                resp,
                status_code=HTTPStatus.MULTI_STATUS,
                media_type="application/xml; charset=utf-8",
                headers=common_headers
                | {"Content-Type": "application/xml; charset=utf-8"},
            )
        return NOT_FOUND

    @app.head("/{path:path}")
    async def head(request: Request, path: str):
        if member := await get_member(path):
            if isinstance(member, Folder):
                return Response(
                    status_code=HTTPStatus.OK,
                    headers=common_headers
                    | {
                        "Content-Type": "httpd/unix-directory",
                        "Last-Modified": unix_ms_to_http_date(
                            await member.last_modified()
                        ),
                        "Accept-Ranges": "none",
                    },
                )
            content_length, content_type, last_modified = await asyncio.gather(
                member.content_length(),
                member.content_type(),
                member.last_modified(),
            )
            # 本地部署补丁: 文件在 Telegram 里的消息已被删除时, 描述符为空、
            # size 为 -1。直接写进 Content-Length 会让 h11 抛 LocalProtocolError,
            # 整个连接被断掉 (客户端表现为随机失败)。按 404 处理。
            if content_length is None or content_length < 0:
                return NOT_FOUND
            return Response(
                status_code=HTTPStatus.OK,
                headers=common_headers
                | {
                    "Content-Type": content_type,
                    "Content-Length": str(content_length),
                    "Last-Modified": unix_ms_to_http_date(last_modified),
                    "Accept-Ranges": "bytes",
                },
            )
        return NOT_FOUND

    @app.get("/{path:path}")
    async def get(request: Request, path: str):
        begin, end = 0, -1
        is_range_request = False

        if member := await get_member(path):
            if isinstance(member, Resource):
                media_type, last_modified, content_length = await asyncio.gather(
                    member.content_type(),
                    member.last_modified(),
                    member.content_length(),
                )
                # 本地部署补丁: 见 HEAD 处的说明, 长度非法时返回 404
                if content_length is None or content_length < 0:
                    return NOT_FOUND
                if "Range" in request.headers:
                    parsed_range = None
                    try:
                        parsed_range = parse_range_header(
                            request.headers["Range"], content_length
                        )
                    except ValueError:
                        return RANGE_NOT_SATISFIABLE(content_length)
                    if parsed_range is None:
                        # malformed/unsupported Range header -> serve full content
                        end = content_length
                    else:
                        is_range_request = True
                        begin, end = parsed_range
                else:
                    end = content_length

                content = await member.get_content(begin, end)

                headers = {
                    "Last-Modified": unix_ms_to_http_date(last_modified),
                    "Accept-Ranges": "bytes",
                }

                if is_range_request:
                    actual_end = end - 1
                    headers["Content-Range"] = (
                        f"bytes {begin}-{actual_end}/{content_length}"
                    )
                    headers["Content-Length"] = str(end - begin)
                    status_code = HTTPStatus.PARTIAL_CONTENT
                else:
                    headers["Content-Length"] = str(content_length)
                    status_code = HTTPStatus.OK

                return StreamingResponse(
                    content=content,
                    status_code=status_code,
                    media_type=media_type,
                    headers=headers,
                )

            return METHOD_NOT_ALLOWED

        return NOT_FOUND

    @app.put("/{path:path}")
    async def put(request: Request, path: str):
        content_length = request.headers.get("Content-Length", "0")
        size = int(content_length)
        if not (member := await get_member(path)):
            member = await (await root()).create_empty_resource(path)
        if isinstance(member, Resource):
            if size > 0:
                await member.overwrite(request.stream(), size=size)
            return CREATED
        return CONFLICT("Cannot PUT to a directory")

    @app.delete("/{path:path}")
    async def delete(request: Request, path: str):
        if member := await get_member(path):
            await member.remove()
            return NO_CONTENT
        return NOT_FOUND

    @app.api_route("/{path:path}", methods=["MKCOL"])
    async def mkcol(request: Request, path: str):
        parent_path, folder_name = split_path(path)
        if parent := await get_member(parent_path):
            if not isinstance(parent, Folder):
                return CONFLICT(f"Parent {parent_path} is not a folder.")
            if member := await parent.member(folder_name):
                if isinstance(member, Folder):
                    return CREATED
                return CONFLICT(f"Resource {path} is a file.")
            await parent.create_folder(folder_name)
            return CREATED
        return CONFLICT(f"Parent folder {parent_path} does not exist.")

    @app.api_route("/{path:path}", methods=["COPY"])
    async def copy(request: Request, path: str):
        destination = request.headers.get("Destination")
        if not destination:
            return BAD_REQUEST("Destination header is required for COPY.")
        if member := await get_member(path):
            dest_path = extract_path_from_destination(destination)
            await member.copy_to(dest_path)
            return CREATED
        return NOT_FOUND

    @app.api_route("/{path:path}", methods=["MOVE"])
    async def move(request: Request, path: str):
        destination = request.headers.get("Destination")
        if not destination:
            return BAD_REQUEST("Destination header is required for MOVE.")
        if member := await get_member(path):
            dest_path = extract_path_from_destination(destination)
            await member.move_to(dest_path)
            return CREATED
        return NOT_FOUND

    @app.api_route("/{full_path:path}", methods=["LOCK"])
    async def lock_handler(full_path: str):
        LOCK_TOKEN = "opaquelocktoken:dummy-lock-id"  # noqa: S105

        return Response(
            status_code=200,
            headers={
                "Content-Type": "application/xml",
                "Lock-Token": f"<{LOCK_TOKEN}>",
            },
            content=f"""
            <D:prop xmlns:D="DAV:">
                <D:lockdiscovery>
                    <D:activelock>
                        <D:locktype><D:write/></D:locktype>
                        <D:lockscope><D:exclusive/></D:lockscope>
                        <D:depth>Infinity</D:depth>
                        <D:owner><D:href>/</D:href></D:owner>
                        <D:timeout>Second-3600</D:timeout>
                        <D:locktoken><D:href>{LOCK_TOKEN}</D:href></D:locktoken>
                    </D:activelock>
                </D:lockdiscovery>
            </D:prop>
            """.strip(),
        )

    @app.api_route("/{full_path:path}", methods=["UNLOCK"])
    async def unlock_handler(full_path: str):
        return Response(status_code=204)

    return app
