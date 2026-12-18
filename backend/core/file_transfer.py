"""项目对话文件传输：上传落盘、附件校验与下载辅助。

上传文件统一进入项目工作区的 uploads/ 目录；对话附件只允许引用工作区内现存文件，
用户消息进一步限制为 uploads/ 目录。所有路径在解析后都要确认仍在工作区内。
"""

import mimetypes
import re
import urllib.parse
import uuid
from pathlib import Path
from typing import AsyncIterator, Iterable, Optional

MAX_FILE_BYTES = 100 * 1024 * 1024
UPLOAD_DIRNAME = "uploads"
CHUNK_SIZE = 1024 * 1024


class FileTooLarge(Exception):
    """文件超过单文件大小限制。"""


class InvalidFilePath(Exception):
    """文件路径为空、越界或不属于允许的目录。"""


def clean_display_name(raw: str) -> str:
    """把上传时给的文件名收敛成纯文件名，去掉路径分隔符与控制字符。"""
    name = urllib.parse.unquote(str(raw or "")).strip()
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f").strip()
    name = name.strip(". ")
    if not name:
        name = "文件"
    return name[:200]


def unique_upload_path(workspace: Path, display_name: str) -> Path:
    """为上传文件生成不冲突的落盘路径（保留原文件名便于 Agent 识别）。"""
    uploads = Path(workspace) / UPLOAD_DIRNAME
    uploads.mkdir(parents=True, exist_ok=True)
    safe = clean_display_name(display_name)
    return uploads / f"{uuid.uuid4().hex[:8]}-{safe}"


async def write_stream(target: Path, chunks: Iterable) -> int:
    """把异步块流写入目标文件；超过限制时删除半成品并抛出 FileTooLarge。"""
    total = 0
    try:
        with target.open("wb") as stream:
            async for chunk in chunks:
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise FileTooLarge(
                        f"单个文件不能超过 100MB：{target.name}"
                    )
                stream.write(chunk)
    except FileTooLarge:
        target.unlink(missing_ok=True)
        raise
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return total


def resolve_within(root: Path, rel: str) -> Path:
    """把工作区相对路径解析为绝对路径，越界时抛 InvalidFilePath。"""
    if not isinstance(rel, str) or not rel.strip():
        raise InvalidFilePath("缺少文件路径")
    root_resolved = Path(root).resolve()
    candidate = (root_resolved / rel).resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise InvalidFilePath("文件路径越界")
    return candidate


def is_within(directory: Path, path: Path) -> bool:
    directory = Path(directory).resolve()
    path = Path(path).resolve()
    return path == directory or directory in path.parents


_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{8}-(.+)$")


def attachment_meta(
    workspace: Path, path: Path, display_name: Optional[str] = None,
) -> dict:
    """把工作区内的文件整理成对话附件元数据。

    上传文件在磁盘上带 8 位随机前缀避免重名；展示时还原为原始文件名。
    """
    workspace = Path(workspace).resolve()
    path = Path(path).resolve()
    rel = path.relative_to(workspace).as_posix()
    default_name = path.name
    if path.parent == workspace / UPLOAD_DIRNAME:
        matched = _UPLOAD_PREFIX_RE.match(default_name)
        if matched:
            default_name = matched.group(1)
    return {
        "name": clean_display_name(display_name or default_name),
        "size": path.stat().st_size,
        "path": rel,
        "mime": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
    }


def normalize_attachments(
    workspace: Path,
    attachments: Optional[list],
    *,
    user_upload_only: bool = False,
) -> list[dict]:
    """校验并规范化对话附件列表。

    用户消息的附件（user_upload_only=True）必须位于工作区 uploads/ 目录；
    智能体回传的附件可以是工作区内任意现存文件。
    """
    result: list[dict] = []
    for item in attachments or []:
        if not isinstance(item, dict):
            raise InvalidFilePath("附件格式不正确")
        rel = str(item.get("path") or "")
        path = resolve_within(workspace, rel)
        if user_upload_only and not is_within(Path(workspace) / UPLOAD_DIRNAME, path):
            raise InvalidFilePath("只能发送上传目录中的文件")
        if not path.is_file():
            raise FileNotFoundError(rel)
        result.append(
            attachment_meta(workspace, path, display_name=item.get("name"))
        )
    return result


async def iter_file(path: Path) -> AsyncIterator[bytes]:
    """按块读取磁盘文件，供下载响应流式输出。"""
    with Path(path).open("rb") as stream:
        while True:
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                return
            yield chunk
