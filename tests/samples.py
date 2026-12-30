"""测试用的数据文件：最小的 .xlsx、GeoJSON 要素。"""

from __future__ import annotations

import zipfile
from xml.sax.saxutils import escape

_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_MAIN = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def xlsx(path, sheets: dict[str, list[list]], hidden: tuple[str, ...] = (), extra: dict[str, str] | None = None) -> str:
    """写一个 Excel 文件。文字放共享字符串表（带格式的分段写法和拼音标注），数字直接写，None 不写出单元格。

    extra 替换压缩包里的某个部件，值为 None 时去掉它，用来造坏文件。
    """
    shared: dict[str, int] = {}

    def cell(row: int, col: int, v) -> str:
        ref = f"{chr(65 + col)}{row}"
        if v is None:
            return ""
        if isinstance(v, (int, float)):
            return f'<c r="{ref}"><v>{f"{v:.15E}" if v > 1e11 else v}</v></c>'  # 很大的数，Excel 用科学计数法存
        return f'<c r="{ref}" t="s"><v>{shared.setdefault(v, len(shared))}</v></c>'

    parts = {}
    for i, rows in enumerate(sheets.values(), 1):
        body = "".join(f'<row r="{n}">{"".join(cell(n, c, v) for c, v in enumerate(r))}</row>' for n, r in enumerate(rows, 1))
        parts[f"xl/worksheets/sheet{i}.xml"] = f"{_XML}<worksheet {_MAIN}><sheetData>{body}</sheetData></worksheet>"
    parts["xl/sharedStrings.xml"] = f"{_XML}<sst {_MAIN}>" + "".join(
        f"<si><r><t>{escape(s[:1])}</t></r><r><t>{escape(s[1:])}</t></r><rPh sb='0' eb='1'><t>pinyin</t></rPh></si>"
        for s in shared) + "</sst>"
    parts["xl/workbook.xml"] = f'{_XML}<workbook {_MAIN} xmlns:r="{_R}"><sheets>' + "".join(
        f'<sheet name="{escape(n)}" sheetId="{i}" r:id="rId{i}"{" state=" + chr(34) + "hidden" + chr(34) if n in hidden else ""}/>'
        for i, n in enumerate(sheets, 1)) + "</sheets></workbook>"
    parts["xl/_rels/workbook.xml.rels"] = (
        f'{_XML}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
            f'<Relationship Id="rId{i}" Type="{_R}/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)) + "</Relationships>")
    parts.update(extra or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            if text is not None:
                z.writestr(name, text)
    return str(path)


def feature(geometry, **props) -> dict:
    return {"type": "Feature", "properties": props, "geometry": geometry}


def collection(*features) -> dict:
    return {"type": "FeatureCollection", "features": list(features)}


def point(lng, lat) -> dict:
    return {"type": "Point", "coordinates": [lng, lat]}


def line(*coords) -> dict:
    return {"type": "LineString", "coordinates": [list(c) for c in coords]}
