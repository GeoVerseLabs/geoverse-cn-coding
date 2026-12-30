"""下载公开数据：标准库实现，走系统代理设置，失败自动重试。"""

from __future__ import annotations

import http.client
import time
import urllib.error
import urllib.request

from ..edit import EditError


class SourceError(EditError):
    """数据源访问失败或内容不符合预期（HTTP 502）。"""

    status = 502


class Http:
    def __init__(self, timeout: float = 60, tries: int = 4):
        self.timeout, self.tries = timeout, tries
        self.bytes = 0  # 累计下载量，用于进度显示

    def get(self, url: str, start: int | None = None, end: int | None = None) -> bytes:
        return self.fetch(url, start, end)[0]

    def fetch(self, url: str, start: int | None = None, end: int | None = None) -> tuple[bytes, int]:
        """读取 [start, end) 字节；start 为负表示末尾若干字节。返回 (内容, 文件总大小)。"""
        headers = {}
        if start is not None:
            headers["Range"] = f"bytes={start}" if start < 0 else f"bytes={start}-{end - 1}"
        for attempt in range(self.tries):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=self.timeout) as r:
                    data = r.read()
                    total = r.headers.get("Content-Range", "").rpartition("/")[2]
                    self.bytes += len(data)
                    return data, int(total) if total.isdigit() else len(data)
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429:
                    raise SourceError(f"下载失败（HTTP {e.code}）: {url}") from e
                err: Exception = e
            except (OSError, http.client.HTTPException) as e:  # 超时、断连、代理拒绝、读到一半断开
                err = e
            if attempt + 1 < self.tries:
                time.sleep(1 + attempt * 2)
        raise SourceError(f"无法访问 {url.split('/')[2]}: {err}。请确认本机网络（或 HTTPS_PROXY 代理）能访问该地址；"
                          "内网环境可以在能上网的机器上用 cngeocoder fetch 生成数据包，再拷进来导入") from err
