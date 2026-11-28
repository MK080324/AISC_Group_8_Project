"""手写 multipart/form-data 组装（纯标准库）。

要点：
1. boundary 自己生成，body 自己拼，不依赖任何第三方库。
2. 大文件**按块读**：body 是一个流式对象（实现 read()），由 http.client 按块
   读取发送，不把整个文件读进内存。Content-Length 提前算好（文件大小已知），
   所以走普通 POST 而不是 chunked 编码。
3. 字段名支持两种传法：
   - 直接字段：字段名就是参数名（sendDocument 的 document）
   - attach:// 引用：普通字段的值写成 "attach://<file_attach_name>"，
     真正的文件部分用 <file_attach_name> 作为字段名上传
     （官方 sendDocument/sendPhoto 等 InputFile 参数都认这个写法）

body 的物理布局（顺序即 HTTP 里出现的顺序）：

    --BOUNDARY\\r\\n
    Content-Disposition: form-data; name="chat_id"\\r\\n
    \\r\\n
    12345\\r\\n
    --BOUNDARY\\r\\n
    Content-Disposition: form-data; name="document"; filename="a.pdf"\\r\\n
    Content-Type: application/octet-stream\\r\\n
    \\r\\n
    <文件原始字节>\\r\\n
    --BOUNDARY--\\r\\n
"""

import os
import uuid
from typing import List, Optional, Tuple

CHUNK_SIZE = 64 * 1024

# 一个 part 的定义：
#   ("field", name, value)          普通字段
#   ("file", name, filename, path)  文件字段
Part = Tuple


def gen_boundary() -> str:
    """生成 boundary。uuid 保证不会撞。"""
    return "----AISCFormBoundary" + uuid.uuid4().hex


def _escape(value: str) -> str:
    """Content-Disposition 里的引号/换行会让 header 解析错，统一清掉。"""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


class MultipartBody(object):
    """流式的 multipart body。

    用法：
        body = MultipartBody(parts)
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": body.content_type,
                     "Content-Length": str(body.length)})
    urllib -> http.client 会不断调用 body.read(size) 取数据，
    所以文件内容是分块流过去的，峰值内存只有一个 chunk。
    """

    def __init__(self, parts: List[Part], boundary: Optional[str] = None) -> None:
        self.boundary = boundary or gen_boundary()
        self._parts = parts
        # segments: bytes 段直接给；file 段按块读
        self._segments = self._build_segments()
        # 文件段在 segments 里只有 header，文件内容长度要单独加进来
        self._length = sum(len(b) for b, _f in self._segments)
        for _data, path in self._segments:
            if path is not None:
                self._length += os.path.getsize(path)
        self._index = 0
        self._handle = None
        self._done = False

    def _build_segments(self) -> List[Tuple[bytes, Optional[str]]]:
        """把 parts 摊平成一串 segment。

        每个 segment 是 (字节内容, 文件路径)：
          - 文件路径为 None -> 直接输出字节内容
          - 文件路径非 None -> 这段字节是文件内容的替代，实际从文件里按块读
        """
        segments: List[Tuple[bytes, Optional[str]]] = []
        for part in self._parts:
            if part[0] == "field":
                _, name, value = part
                head = ("--%s\r\n" % self.boundary).encode("utf-8")
                head += (
                    'Content-Disposition: form-data; name="%s"\r\n\r\n' % _escape(name)
                ).encode("utf-8")
                head += str(value).encode("utf-8")
                head += b"\r\n"
                segments.append((head, None))
            elif part[0] == "file":
                _, name, filename, path = part
                head = ("--%s\r\n" % self.boundary).encode("utf-8")
                head += (
                    'Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                    % (_escape(name), _escape(filename))
                ).encode("utf-8")
                head += b"Content-Type: application/octet-stream\r\n\r\n"
                segments.append((head, None))
                segments.append((b"", path))   # 文件内容：按块读
                segments.append((b"\r\n", None))
        segments.append((("--%s--\r\n" % self.boundary).encode("utf-8"), None))
        return segments

    @property
    def content_type(self) -> str:
        return "multipart/form-data; boundary=%s" % self.boundary

    @property
    def length(self) -> int:
        return self._length

    def __len__(self) -> int:
        # urllib/http.client 可能调用 len(data)，必须支持
        return self._length

    # ---- 流式读取 ----
    def _open_current(self) -> None:
        _data, path = self._segments[self._index]
        if path is not None and self._handle is None:
            self._handle = open(path, "rb")

    def _close_current(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def read(self, size: int = -1) -> bytes:
        """按 http.client 的约定返回至多 size 字节；size<0 表示读到结束。"""
        out = bytearray()
        while not self._done:
            if size >= 0 and len(out) >= size:
                break
            if self._index >= len(self._segments):
                self._done = True
                break
            data, path = self._segments[self._index]
            if path is None:
                out.extend(data)
                self._index += 1
                continue
            # 文件段：按块读
            if self._handle is None:
                self._open_current()
            want = CHUNK_SIZE
            if size >= 0:
                want = min(want, size - len(out))
            chunk = self._handle.read(want)
            if not chunk:
                self._close_current()
                self._index += 1
                continue
            out.extend(chunk)
        return bytes(out)

    def close(self) -> None:
        self._close_current()

    def __enter__(self) -> "MultipartBody":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def build_multipart(
    fields: List[Tuple[str, str]],
    files: List[Tuple[str, str, str]],
    boundary: Optional[str] = None,
) -> MultipartBody:
    """fields: [(name, value), ...]；files: [(field_name, filename, path), ...]"""
    parts: List[Part] = []
    for name, value in fields:
        parts.append(("field", name, value))
    for name, filename, path in files:
        parts.append(("file", name, filename, path))
    return MultipartBody(parts, boundary=boundary)


def attach_refs(file_attach_name: str) -> str:
    """生成 attach:// 引用值。"""
    return "attach://%s" % file_attach_name
