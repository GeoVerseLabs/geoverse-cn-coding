"""读取用户自己的数据文件，统一成“字段 → 值”的行。

支持 CSV / TSV（UTF-8、GB18030、UTF-16 自动识别）、Excel（.xlsx）、JSON、JSONL、GeoJSON，前后者都可以是 .gz。
表头不要求改名：按常见的中英文写法自动对应到字段，对不上的可以手动指定；没有对应到字段的列一律不导入。

全部用标准库实现，不引入 pandas / openpyxl。逐行读取，大文件不会整个装进内存；
对压缩文件限制解压后的大小，避免恶意文件耗尽内存或磁盘。
"""

from __future__ import annotations

import codecs
import contextlib
import csv
import gzip
import io
import json
import math
import os
import re
import unicodedata
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

from .edit import EditError

MAX_UNPACKED = 2 << 30  # 压缩文件解压后的上限
MAX_RECORD = 64 << 20  # 单条记录的上限（很大的边界面也够用）
_HEADER_SCAN = 10  # 在前几行里找表头（Excel 表常有标题行）
_SAMPLE = 200
csv.field_size_limit(MAX_RECORD)

Row = tuple[int, dict[str, Any], "dict | None"]  # (行号, 列 → 值, GeoJSON 几何)


# ---------------------------------------------------------------------- 字段
@dataclass(frozen=True)
class Field:
    key: str
    label: str
    names: tuple[str, ...]  # 自动识别用的列名（比对前去掉空格、下划线、括号，不分大小写）


FIELDS: dict[str, Field] = {f.key: f for f in (
    Field("name", "名称", ("name", "名称", "店名", "门店", "门店名称", "店铺名称", "网点名称", "单位名称", "企业名称", "公司名称",
                         "机构名称", "小区名称", "楼盘名称", "学校名称", "医院名称", "项目名称", "站点名称", "标题", "title", "poi",
                         "poiname", "地点", "地点名称", "地名", "标准名称", "中文名", "中文名称", "namezh", "道路名称", "nameprimary")),
    Field("alias", "别名", ("alias", "aliases", "别名", "简称", "曾用名", "又名", "俗称", "其他名称", "shortname", "altname")),
    Field("address", "地址", ("address", "地址", "详细地址", "门店地址", "店铺地址", "联系地址", "经营地址", "单位地址", "所在地址",
                            "标准地址", "具体地址", "addr", "fulladdress", "formattedaddress", "坐落", "收货地址", "addrfull")),
    Field("province", "省", ("province", "省", "省份", "所在省", "所在省份", "省级", "省市", "pname", "addrprovince")),
    Field("city", "市", ("city", "市", "城市", "地市", "地级市", "所在市", "所在城市", "cityname", "addrcity")),
    Field("district", "区县", ("district", "区县", "区", "县", "县区", "行政区", "所在区", "所在区县", "adname", "county",
                             "addrdistrict")),
    Field("road", "路名", ("road", "street", "路名", "道路", "街路", "街路巷", "addrstreet")),
    Field("road_no", "门牌号", ("roadno", "housenumber", "houseno", "门牌", "门牌号", "门牌号码", "addrhousenumber")),
    Field("lng", "经度", ("lng", "lon", "long", "longitude", "经度", "x", "坐标x", "x坐标", "point_x", "locationlng",
                        "locationlon")),
    Field("lat", "纬度", ("lat", "latitude", "纬度", "y", "坐标y", "y坐标", "point_y", "locationlat")),
    Field("location", "经纬度（合在一列）", ("location", "坐标", "经纬度", "坐标点", "经纬度坐标", "位置坐标", "地理坐标", "lnglat",
                                      "lonlat", "latlng", "coordinate", "coordinates", "point", "gps")),
    Field("coordsys", "坐标系（逐行）", ("coordsys", "坐标系", "坐标系统", "坐标类型", "crs", "coordtype")),
    Field("adcode", "区划编码", ("adcode", "区划编码", "区划代码", "行政区划编码", "行政区划代码", "行政区编码", "行政区代码",
                             "区县编码", "区县代码", "区域编码", "divisioncode", "gb", "xzqdm")),
    Field("uid", "编号（更新时用来对应）", ("id", "uid", "编号", "序列号", "门店编号", "门店编码", "店铺编号", "网点编号", "机构编码",
                                     "单位编码", "唯一标识", "主键", "poiid", "gid", "fid", "objectid", "osmid")),
    Field("kind", "类型（poi / address）", ("kind", "要素类型")),
    Field("weight", "权重", ("weight", "权重", "热度", "importance")),
    Field("count", "确认次数", ("count", "n", "次数", "确认次数", "签收次数")),
    Field("geometry", "几何（WKT 或 GeoJSON）", ("geometry", "geom", "wkt", "几何", "geojson", "thegeom")),
)}
# 各类数据用到的字段与必需条件
KIND_FIELDS = {
    "places": ("name", "alias", "address", "province", "city", "district", "road", "road_no", "lng", "lat", "location",
               "coordsys", "adcode", "uid", "kind", "weight", "geometry"),
    "roads": ("name", "adcode", "uid", "coordsys", "weight", "geometry"),
    "boundaries": ("name", "adcode", "province", "city", "district", "coordsys", "geometry"),
    "memory": ("address", "province", "city", "district", "lng", "lat", "location", "coordsys", "count"),
}
# 列名含糊（可能是业务编号也可能是区划编码），看内容决定
_AMBIGUOUS_CODE = {"code", "编码", "代码"}
_COORDSYS_HINTS = (("gcj02", re.compile(r"gcj|火星|高德|腾讯|amap", re.I)), ("bd09", re.compile(r"bd-?0?9|百度|baidu", re.I)),
                   ("cgcs2000", re.compile(r"cgcs|2000", re.I)), ("wgs84", re.compile(r"wgs|gps", re.I)))


def _norm(header: Any) -> str:
    h = unicodedata.normalize("NFKC", str(header)).lower()
    return re.sub(r"\([^)]*\)|\[[^\]]*\]|【[^】]*】", "", h).translate(_DROP).strip()


_DROP = {ord(c): None for c in " \t\r\n_-:：/.*'\"“”"}
_BY_NAME = {_norm(n): f.key for f in FIELDS.values() for n in f.names}


def guess_mapping(columns: list[str], samples: list[dict]) -> dict[str, str]:
    """按列名（必要时看内容）推断“字段 → 列名”。"""
    out: dict[str, str] = {}
    for c in columns:
        key = _BY_NAME.get(_norm(c))
        if key and key not in out:
            out[key] = c
    used = set(out.values())
    rest = [c for c in columns if c not in used]
    for c in rest:
        n = _norm(c)
        key = None
        if "经度" in n or re.search(r"(^|[^a-z])(lng|lon|longitude)$|^(lng|lon)[^a-z]", n) or n.endswith(("lng", "longitude")):
            key = "lng"
        elif "纬度" in n or re.search(r"(^|[^a-z])(lat|latitude)$|^lat[^a-z]", n) or n.endswith(("lat", "latitude")):
            key = "lat"
        elif n in _AMBIGUOUS_CODE:
            values = [str(s.get(c) or "").strip() for s in samples if s.get(c)]
            key = "adcode" if values and all(v.isdigit() and len(v) in (6, 9, 12) for v in values) else "uid"
        elif n.endswith("地址"):
            key = "address"
        elif n.endswith("名称") and "类" not in n:
            key = "name"
        elif n.endswith("坐标"):
            key = "location"
        if key and key not in out:
            out[key] = c
    if "lng" in out and "lat" in out:
        out.pop("location", None)
    return out


def guess_coordsys(columns: list[str], mapping: dict[str, str]) -> str | None:
    """列名里写明的坐标系，如“经度(GCJ02)”“高德经度”“bd_lng”。"""
    text = " ".join(mapping[k] for k in ("lng", "lat", "location") if k in mapping)
    return coordsys_in(text)


def coordsys_in(text: str) -> str | None:
    """文字里提到的坐标系：“GCJ-02”“火星坐标”“高德”“百度”“GPS”等。"""
    return next((cs for cs, rx in _COORDSYS_HINTS if rx.search(text)), None)


# ---------------------------------------------------------------------- 值
_DMS = re.compile(r"^\s*(?:[NSEW]|[东西南北][经纬]?)?\s*(\d+(?:\.\d+)?)\s*[°度]\s*(?:(\d+(?:\.\d+)?)\s*[′'分])?"
                  r"\s*(?:(\d+(?:\.\d+)?)\s*[″\"秒])?")
_SPLIT = re.compile(r"[,，;；|、\s]+")


def number(v: Any) -> float | None:
    """坐标数值：接受全角数字、度分秒写法。不是数、无穷大的返回 None。"""
    plain = isinstance(v, (int, float)) and not isinstance(v, bool)
    try:
        x = float(v if plain else unicodedata.normalize("NFKC", str(v)).strip())
        return x if math.isfinite(x) else None
    except (ValueError, OverflowError):
        pass
    m = _DMS.match(str(v))
    if not m:
        return None
    d, mi, sec = (float(x or 0) for x in m.groups())
    return d + mi / 60 + sec / 3600


def split_location(v: Any) -> tuple[float, float] | None:
    """“116.3,39.9”“POINT(116.3 39.9)”“39.9，116.3” → (经度, 纬度)。中国的经度都大于纬度，写反了可以认出来。"""
    if isinstance(v, dict):
        parts = [v.get("lng", v.get("lon")), v.get("lat")]
    elif isinstance(v, (list, tuple)):
        parts = list(v)
    else:
        parts = [p for p in _SPLIT.split(re.sub(r"(?i)point\s*z?|[()\[\]]", " ", str(v or ""))) if p]
    nums = [number(p) for p in parts[:2]]
    if len(nums) < 2 or None in nums:
        return None
    a, b = nums
    return (b, a) if a < 60 < b else (a, b)


_NOT_TEXT = ("lng", "lat", "location", "weight", "count", "geometry")  # 其余字段都按文字处理


def _text(v: Any) -> str | None:
    """文字字段的值。JSON 里可能写成数字（编号、区划编码）；对象、列表、布尔值当成没有。"""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip() if isinstance(v, (str, int, float)) and not isinstance(v, bool) else None


def canonical(values: dict, mapping: dict[str, str]) -> dict:
    """按映射取出字段；没有映射到的列丢弃。经纬度统一成 lng / lat 两个数值，写反了的对调过来。"""
    row = {}
    for key, col in mapping.items():
        v = values.get(col)
        if key == "alias" and isinstance(v, list):
            v = "|".join(filter(None, map(_text, v)))
        elif key not in _NOT_TEXT:
            v = _text(v)
        elif isinstance(v, str):
            v = v.strip()
        if v not in (None, ""):
            row[key] = v
    if "location" in row:
        loc = split_location(row.pop("location"))
        if loc and "lng" not in row:
            row["lng"], row["lat"] = loc
    for k in ("lng", "lat"):
        if k in row:
            row[k] = number(row[k])
    lng, lat = row.get("lng"), row.get("lat")
    if lng is not None and lat is not None and 3 < lng < 54 and 73 < lat < 136:
        row["lng"], row["lat"] = lat, lng
    return row


# ---------------------------------------------------------------------- 文件
class _Limited(io.RawIOBase):
    """限制读取总量的包装，防止压缩炸弹。"""

    def __init__(self, f, limit: int):
        self.f, self.left = f, limit

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        try:
            data = self.f.read(len(b))
        except (EOFError, OSError, zlib.error) as e:
            raise EditError("压缩文件（.gz）损坏或不完整") from e
        self.left -= len(data)
        if self.left < 0:
            raise EditError(f"文件解压后超过 {MAX_UNPACKED >> 30} GB，请拆分后导入")
        b[: len(data)] = data
        return len(data)

    def close(self) -> None:
        self.f.close()
        super().close()


@dataclass
class Table:
    """一个数据文件。``rows()`` 每次从头逐行读取。"""

    path: str
    filename: str
    format: str  # csv | xlsx | json | jsonl | geojson
    encoding: str | None = None
    delimiter: str | None = None
    sheet: str | None = None
    sheets: list[str] = field(default_factory=list)
    header_row: int = 1  # 表头在第几行（1 起）
    columns: list[str] = field(default_factory=list)
    geometry_types: list[str] = field(default_factory=list)

    @property
    def tabular(self) -> bool:
        return self.format in ("csv", "xlsx")

    def rows(self) -> Iterator[Row]:
        if self.tabular:
            cols = self.columns
            for line, cells in self._records():
                if line <= self.header_row or not any(c != "" for c in cells):
                    continue
                yield line, dict(zip(cols, cells, strict=False)), None
            return
        for i, obj in enumerate(self._objects(), 1):
            if not isinstance(obj, dict):
                raise EditError(f"第 {i} 条不是对象：每条记录应是 {{列名: 值}}")
            if obj.get("type") == "Feature":
                g, props = (v if isinstance(v, dict) else {} for v in (obj.get("geometry"), obj.get("properties")))
                props = _flatten(props)
                if g.get("type") == "Point":
                    xy = g.get("coordinates")
                    if isinstance(xy, list) and len(xy) >= 2:
                        props["lng"], props["lat"] = xy[:2]
                    g = None
                yield i, props, g or None
            else:
                yield i, _flatten(obj), None

    def sample(self, n: int = _SAMPLE) -> list[Row]:
        out = []
        for r in self.rows():
            out.append(r)
            if len(out) >= n:
                break
        return out

    # ------------------------------------------------------------ 表格类
    def _records(self) -> Iterator[tuple[int, list[str]]]:
        if self.format == "xlsx":
            yield from _xlsx_rows(self.path, self.sheet)
            return
        with io.TextIOWrapper(_open(self.path), encoding=self.encoding, errors="replace", newline="") as f:
            reader = csv.reader(f, delimiter=self.delimiter or ",")
            try:
                for cells in reader:
                    yield reader.line_num, [c.strip() for c in cells]
            except csv.Error as e:
                raise EditError(f"第 {reader.line_num} 行格式有误: {e}") from e

    # ------------------------------------------------------------ JSON 类
    def _objects(self) -> Iterator[Any]:
        with io.TextIOWrapper(_open(self.path), encoding=self.encoding, errors="replace") as f:
            if self.format == "jsonl":
                for i, line in enumerate(f, 1):
                    line = line.strip()
                    if line:
                        try:
                            yield json.loads(line)
                        except (json.JSONDecodeError, RecursionError) as e:
                            raise EditError(f"第 {i} 行不是合法的 JSON") from e
            else:
                yield from _iter_json(f)


def _open(path: str) -> io.BufferedReader:
    if path.endswith(".gz"):
        return io.BufferedReader(_Limited(gzip.open(path, "rb"), MAX_UNPACKED), 1 << 20)  # type: ignore[arg-type]
    return open(path, "rb")


def _flatten(obj: dict) -> dict:
    """嵌套一层的对象展开：{"location": {"lng": 1}} → {"location.lng": 1}。"""
    out = {}
    for k, v in obj.items():
        if isinstance(v, dict) and "coordinates" not in v:
            out.update({f"{k}.{k2}": v2 for k2, v2 in v.items()})
        else:
            out[k] = v
    return out


def _iter_json(f: io.TextIOBase) -> Iterator[Any]:
    """逐个取出 JSON 数组里的对象，不把整个文件装进内存。

    接受顶层数组、GeoJSON 的 features，以及 {"data": [...]} 这类包了一层的写法；单个 Feature 也可以。
    """
    dec, buf, pos = json.JSONDecoder(), f.read(1 << 20), 0
    buf = buf.lstrip("\ufeff \t\r\n")
    if buf.startswith("{"):
        m = None
        while m is None:
            m = re.search(r'"(?:features|data|items|rows|records|list|results|pois)"\s*:\s*\[', buf)
            more = "" if m else f.read(1 << 20)
            if m is None and not more:
                try:
                    yield json.loads(buf)  # 单个对象
                except json.JSONDecodeError as e:
                    raise EditError(f"不是合法的 JSON：第 {e.lineno} 行第 {e.colno} 个字符附近有语法错误") from e
                except RecursionError as e:
                    raise EditError("不是合法的 JSON：嵌套过深") from e
                return
            buf += more
            if len(buf) > MAX_RECORD:
                raise EditError("JSON 里没有找到数据数组（features / data / items 等）")
        pos = m.end()
    elif buf.startswith("["):
        pos = 1
    else:
        raise EditError("不是合法的 JSON：应为数组或对象")
    step, n = 1 << 20, 1
    while True:
        while True:  # 跳过分隔符，必要时续读
            m = re.compile(r"[\s,]*").match(buf, pos)
            pos = m.end()
            if pos < len(buf):
                break
            buf, pos = f.read(step), 0
            if not buf:
                raise EditError("JSON 不完整：数组没有结束")
        if buf[pos] == "]":
            return
        try:
            obj, end = dec.raw_decode(buf, pos)
            if end >= len(buf) - 1 and (more := f.read(step)):  # 数字、字面量可能被截断，确认后面还有内容再算完整
                buf, pos = buf[pos:] + more, 0
                continue
        except json.JSONDecodeError as e:
            more = f.read(step)
            if not more:
                raise EditError(f"第 {n} 条记录不是合法的 JSON，文件可能不完整") from e
            buf, pos = buf[pos:] + more, 0
            if len(buf) > MAX_RECORD:
                raise EditError(f"第 {n} 条记录过大，或者格式有误") from e
            step = min(step * 2, 16 << 20)  # 单条很大时成倍续读，避免反复解析
            continue
        except RecursionError as e:
            raise EditError(f"第 {n} 条记录嵌套过深") from e
        yield obj
        pos, step, n = end, 1 << 20, n + 1


# ---------------------------------------------------------------------- Excel
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


@contextlib.contextmanager
def _xlsx(path: str) -> Iterator[zipfile.ZipFile]:
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise EditError("不是合法的 .xlsx 文件（老格式 .xls、加了密码的文件，请先在 Excel 里另存为普通的 .xlsx 或 CSV）") from e
    with z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
            raise EditError(f"文件解压后超过 {MAX_UNPACKED >> 30} GB，请拆分后导入")
        if "xl/workbook.xml" not in z.namelist():
            raise EditError("不是 Excel 工作簿（.xlsx）")
        try:
            yield z
        except (KeyError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, ElementTree.ParseError) as e:
            raise EditError("Excel 文件损坏或不完整，请在 Excel 里打开后另存一份再试") from e


def _xlsx_sheets(z: zipfile.ZipFile) -> dict[str, str]:
    """可见工作表：名称 → 压缩包内路径。"""
    rels = {r.get("Id"): r.get("Target", "") for r in ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    out = {}
    for s in ElementTree.fromstring(z.read("xl/workbook.xml")).iter(_NS + "sheet"):
        target = rels.get(s.get(_REL), "")
        path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        if s.get("state", "visible") == "visible" and path in z.namelist():
            out[s.get("name")] = path
    if not out:
        raise EditError("Excel 里没有可见的工作表")
    return out


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + ord(ch.upper()) - 64
    return n - 1


def _xlsx_text(el) -> str:
    """单元格或共享字符串里的文字；拼音标注（rPh）不要。"""
    return "".join(t.text or "" for r in ([el] + el.findall(_NS + "r")) for t in r.findall(_NS + "t"))


def _xlsx_rows(path: str, sheet: str | None) -> Iterator[tuple[int, list[str]]]:
    with _xlsx(path) as z:
        sheets = _xlsx_sheets(z)
        target = sheets.get(sheet) if sheet else next(iter(sheets.values()))
        if target is None:
            raise EditError(f"没有名为 {sheet!r} 的工作表，可选：{'、'.join(sheets)}")
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            with z.open("xl/sharedStrings.xml") as f:
                for _, el in ElementTree.iterparse(f):
                    if el.tag == _NS + "si":
                        shared.append(_xlsx_text(el))
                        el.clear()
        with z.open(target) as f:
            line, parent = 0, None
            for event, el in ElementTree.iterparse(f, events=("start", "end")):
                if event == "start":
                    if el.tag == _NS + "sheetData":
                        parent = el
                    continue
                if el.tag != _NS + "row":
                    continue
                r = el.get("r") or ""
                line = int(r) if r.isdecimal() else line + 1
                cells: list[str] = []
                for c in el.findall(_NS + "c"):
                    i = _col_index(c.get("r")) if c.get("r") else len(cells)
                    v, t = c.find(_NS + "v"), c.get("t")
                    if t == "inlineStr":
                        node = c.find(_NS + "is")
                        text = _xlsx_text(node) if node is not None else ""
                    elif v is None or v.text is None or t == "e":
                        text = ""
                    elif t == "s":
                        text = shared[int(v.text)] if v.text.isdecimal() and int(v.text) < len(shared) else ""
                    else:
                        text = _plain_number(v.text) if t in (None, "n") else v.text
                    if i > 16384:
                        continue
                    cells.extend([""] * (i - len(cells)))
                    cells.append(text.strip())
                yield line, cells
                if parent is not None:
                    parent.clear()  # 读完的行立即释放


def _plain_number(s: str) -> str:
    """Excel 对很大或很小的数用科学计数法存（1.1010800100000001E11），还原成平常写法；其余原样保留。"""
    x = number(s) if "E" in s or "e" in s else None
    return s if x is None else str(int(round(x))) if abs(x) >= 1e6 else repr(x)


# ---------------------------------------------------------------------- 打开
def _detect_encoding(path: str) -> str:
    """整个文件按 UTF-8 检查一遍；不是 UTF-8 时按 GB18030（兼容 GBK、GB2312）。"""
    with _open(path) as f:
        head = f.read(4096)
        if head.startswith(codecs.BOM_UTF8):
            return "utf-8-sig"
        if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return "utf-16"
        if b"\0" in head:  # 图片、压缩包、改了扩展名的 Excel
            raise EditError("文件内容不是文本，可能改过扩展名。Excel 文件请用 .xlsx 扩展名")
        dec = codecs.getincrementaldecoder("utf-8")()
        try:
            dec.decode(head)
            while chunk := f.read(1 << 20):
                dec.decode(chunk)
            dec.decode(b"", final=True)
            return "utf-8"
        except UnicodeDecodeError:
            return "gb18030"


def _pick_header(rows: list[tuple[int, list[str]]]) -> tuple[int, list[str]]:
    """表头行：前几行里能认出字段最多的一行；都认不出时取第一个至少有两列非空的行。"""
    best, score = None, 0
    for line, cells in rows:
        n = sum(1 for c in cells if c and _BY_NAME.get(_norm(c)))
        if n > score:
            best, score = (line, cells), n
    if best is None:
        best = next(((ln, c) for ln, c in rows if sum(1 for x in c if x) >= 2), rows[0] if rows else None)
    if best is None:
        raise EditError("文件是空的")
    return best


def _columns(cells: list[str]) -> list[str]:
    """列名：空表头叫“第 N 列”，重名的加序号。"""
    out, seen = [], Counter()
    for i, c in enumerate(cells, 1):
        name = c or f"第 {i} 列"
        seen[name] += 1
        out.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    return out


def open_table(path: str, filename: str | None = None, sheet: str | None = None,
               header_row: int | None = None) -> Table:
    """识别文件格式、编码、表头。filename 是用户上传时的原名（落盘文件名可能不同）。"""
    filename = filename or os.path.basename(path)
    base = filename.lower().removesuffix(".gz")
    ext = os.path.splitext(base)[1]
    if ext == ".xls":
        raise EditError("不支持老格式 .xls，请先在 Excel 里另存为 .xlsx 或 CSV")
    if ext in (".xlsx", ".xlsm"):
        with _xlsx(path) as z:
            sheets = list(_xlsx_sheets(z))
        t = Table(path, filename, "xlsx", sheet=sheet or sheets[0], sheets=sheets)
    elif ext in (".csv", ".tsv", ".txt", ".jsonl", ".ndjson", ".json", ".geojson", ".geojsonl"):
        enc = _detect_encoding(path)
        fmt = "csv" if ext in (".csv", ".tsv", ".txt") else "jsonl" if ext in (".jsonl", ".ndjson", ".geojsonl") else "json"
        t = Table(path, filename, fmt, encoding=enc)
    else:
        raise EditError(f"不支持的文件类型 {ext or filename}：可用 CSV、TSV、Excel（.xlsx）、JSON、JSONL、GeoJSON，"
                        "Shapefile / KML 请先用 QGIS 或 ogr2ogr 转成 GeoJSON")
    if t.format == "csv":
        with io.TextIOWrapper(_open(path), encoding=t.encoding, errors="replace") as f:
            head = [ln for ln in (f.readline() for _ in range(_HEADER_SCAN + 20)) if ln.strip() and not ln.startswith("#")]
        t.delimiter = max(("\t", ",", ";", "|"), key=lambda d: sum(ln.count(d) for ln in head[:_HEADER_SCAN]))
    if t.tabular:
        head_rows = []
        for line, cells in t._records():
            if any(cells) and not cells[0].startswith("#"):
                head_rows.append((line, cells))
            if header_row and line >= header_row or not header_row and len(head_rows) >= _HEADER_SCAN:
                break
        if header_row:
            found = next((r for r in head_rows if r[0] == header_row), None)
            if found is None:
                raise EditError(f"第 {header_row} 行是空的，不能当表头")
        else:
            found = _pick_header(head_rows)
        t.header_row, t.columns = found[0], _columns(found[1])
        return t
    cols: dict[str, None] = {}
    types: Counter[str] = Counter()
    feature = False
    for _, values, g in t.sample():
        cols.update(dict.fromkeys(values))
        if g:
            types[str(g.get("type") or "")] += 1
    if t.format in ("json", "jsonl"):
        first = next(iter(t._objects()), None)
        feature = isinstance(first, dict) and first.get("type") == "Feature"
    if feature:
        t.format = t.format if t.format == "jsonl" else "geojson"
    t.columns, t.geometry_types = list(cols), [k for k, _ in types.most_common()]
    if not t.columns and not types:
        raise EditError("文件里没有数据")
    return t


_WKT_TYPE = re.compile(r"(?:SRID=\d+;)?\s*(?:MULTI)?(POINT|LINESTRING|POLYGON)|\"type\"\s*:\s*\"(?:Multi)?(Point|LineString|Polygon)", re.I)


def guess_kind(t: Table, mapping: dict[str, str], is_region: Callable[[str], bool] = lambda _: False) -> str:
    """数据类型：线 → 道路；面带区划编码、或名称多半是行政区的 → 边界，否则是小区、园区这类面状地点。

    几何可以来自 GeoJSON，也可以是表格里的一列 WKT / GeoJSON 文本。
    """
    kinds, sample = " ".join(t.geometry_types).upper(), t.sample(50)
    if not kinds and "geometry" in mapping:
        found = (_WKT_TYPE.match(str(v.get(mapping["geometry"]) or "").lstrip(" {")) for _, v, _ in sample)
        kinds = " ".join((m.group(1) or m.group(2)).upper() for m in found if m)
    if "POLYGON" in kinds:
        names = [str(v[mapping["name"]]) for _, v, _ in sample if v.get(mapping.get("name", ""))]
        return "boundaries" if "adcode" in mapping or sum(map(is_region, names)) * 2 > len(names) else "places"
    if "LINESTRING" in kinds:
        return "roads"
    if "count" in mapping and "address" in mapping and "name" not in mapping:
        return "memory"
    return "places"
