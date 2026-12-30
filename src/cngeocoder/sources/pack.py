"""数据包：获取公开数据的结果，一个 zip 文件，可以拷到没有外网的机器上导入。

- ``manifest.json``：格式版本、生成时间、各数据集的名称、类型、来源、许可、署名、地区、版本、行数；
- ``<序号>.jsonl``：每个数据集一个文件，每行一条记录，坐标一律 WGS84。
"""

from __future__ import annotations

import json
import os
import re
import time
import zipfile
from collections.abc import Iterable, Iterator

from ..edit import EditError
from ..tabular import MAX_RECORD, MAX_UNPACKED

FORMAT, VERSION = "cngeocoder-pack", 1
KINDS = ("places", "roads", "boundaries", "divisions")
_NAME = re.compile(r"[\w.\-]{1,80}")


class PackWriter:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path, self.tmp = path, path + ".tmp"
        self.zip = zipfile.ZipFile(self.tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6)
        self.manifest: dict = {"format": FORMAT, "version": VERSION, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                               "datasets": []}
        self._done = False

    def __enter__(self) -> PackWriter:
        return self

    def __exit__(self, *_exc) -> None:
        if not self._done:  # 中途失败或取消
            self.zip.close()
            os.remove(self.tmp)

    def add(self, name: str, kind: str, rows: Iterable[dict], info: dict) -> None:
        file, n = f"{len(self.manifest['datasets']) + 1}.jsonl", 0
        with self.zip.open(file, "w", force_zip64=True) as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
                n += 1
        self.manifest["datasets"].append({"name": name, "kind": kind, "file": file, "rows": n, **info})

    def finish(self) -> dict:
        self.zip.writestr("manifest.json", json.dumps(self.manifest, ensure_ascii=False, indent=1))
        self.zip.close()
        os.replace(self.tmp, self.path)
        self._done = True
        return self.manifest


class Pack:
    """读取数据包。内容按不可信输入处理：校验清单、限制解压大小。"""

    def __init__(self, path: str):
        try:
            self.zip = zipfile.ZipFile(path)
            if sum(i.file_size for i in self.zip.infolist()) > MAX_UNPACKED:
                raise EditError(f"数据包解压后超过 {MAX_UNPACKED >> 30} GB，请分地区生成")
            manifest = json.loads(self.zip.open("manifest.json").read(MAX_RECORD))
        except EditError:
            raise
        except (zipfile.BadZipFile, KeyError, ValueError, OSError, RecursionError) as e:
            raise EditError("不是有效的数据包（应为 cngeocoder fetch 生成的 .zip 文件）") from e
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise EditError("不是 cngeocoder 数据包")
        if manifest.get("version") != VERSION:
            raise EditError(f"数据包格式版本是 {manifest.get('version')}，当前程序支持 {VERSION}，请用相同版本的程序生成")
        self.manifest = manifest
        self.datasets: list[dict] = manifest.get("datasets") or []
        files = set(self.zip.namelist())
        if not isinstance(self.datasets, list) or not all(_valid(d) and d["file"] in files for d in self.datasets):
            raise EditError("数据包清单有误，请用 cngeocoder fetch 重新生成")
        if not self.datasets:
            raise EditError("数据包里没有数据")

    def __enter__(self) -> Pack:
        return self

    def __exit__(self, *_exc) -> None:
        self.zip.close()

    def rows(self, dataset: dict) -> Iterator[dict]:
        with self.zip.open(dataset["file"]) as f:
            while line := f.readline(MAX_RECORD):
                if line.strip():
                    try:
                        row = json.loads(line)
                    except (ValueError, RecursionError):
                        row = None
                    if not isinstance(row, dict):
                        raise EditError(f"数据包内容损坏: {dataset['name']}")
                    yield row


def _valid(d) -> bool:
    """清单里一个数据集的必要信息是否齐全。"""
    if not isinstance(d, dict):
        return False
    box = d.get("bbox")
    return (d.get("kind") in KINDS and _NAME.fullmatch(str(d.get("name"))) is not None
            and isinstance(d.get("file"), str) and isinstance(d.get("rows"), int) and isinstance(d.get("region") or {}, dict)
            and (box is None or isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box)))


def is_pack(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return "manifest.json" in z.namelist()
    except (zipfile.BadZipFile, OSError):
        return False
