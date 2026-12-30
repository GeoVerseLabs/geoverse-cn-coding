"""读取用户文件：编码、表头、Excel、JSON、字段识别、坐标写法，以及坏文件的提示。"""

import gzip
import json

import pytest

from cngeocoder import tabular
from cngeocoder.edit import EditError
from cngeocoder.tabular import canonical, guess_kind, guess_mapping, number, open_table, split_location

from .samples import collection, feature, line, point, xlsx

CSV = "店名,地址,经度,纬度\n甲店,测试路1号,116.3,39.9\n乙店,测试路2号,116.4,39.8\n"


def table(tmp_path, name, content, **kw):
    p = tmp_path / name
    p.write_bytes(content if isinstance(content, bytes) else content.encode())
    return open_table(str(p), **kw)


def values(t):
    return [v for _, v, _ in t.rows()]


# ---------------------------------------------------------------------- 表格
@pytest.mark.parametrize("name, data, encoding", [
    ("a.csv", CSV.encode(), "utf-8"),
    ("a.csv", CSV.encode("utf-8-sig"), "utf-8-sig"),
    ("a.csv", CSV.encode("gbk"), "gb18030"),
    ("a.txt", CSV.replace(",", "\t").encode("utf-16"), "utf-16"),
    ("a.csv.gz", gzip.compress(CSV.encode("gbk")), "gb18030"),
    ("a.tsv", CSV.replace(",", "\t").encode(), "utf-8"),
    ("a.csv", CSV.replace(",", ";").encode(), "utf-8"),
    ("a.csv", CSV.replace("\n", "\r\n").encode(), "utf-8"),
])
def test_encodings_and_delimiters(tmp_path, name, data, encoding):
    t = table(tmp_path, name, data)
    assert t.encoding == encoding and t.columns == ["店名", "地址", "经度", "纬度"]
    assert [v["店名"] for v in values(t)] == ["甲店", "乙店"]
    assert values(t)[1] == {"店名": "乙店", "地址": "测试路2号", "经度": "116.4", "纬度": "39.8"}


def test_header_row(tmp_path):
    # 前面有标题行、说明行、注释行；列名有重复的、有空的；数据里有空行
    text = "2026 年门店清单,,,,\n# 导出时间 12-30\n\n店名,经度,纬度,备注,备注,\n甲,116.3,39.9,x,y,z\n,,,,,\n乙,116.4,39.8,,,\n"
    t = table(tmp_path, "a.csv", text)
    assert t.header_row == 4 and t.columns == ["店名", "经度", "纬度", "备注", "备注_2", "第 6 列"]
    assert [(n, v["店名"]) for n, v, _ in t.rows()] == [(5, "甲"), (7, "乙")]  # 行号与文件里一致，便于对照
    assert table(tmp_path, "a.csv", text, header_row=1).columns[0] == "2026 年门店清单"
    with pytest.raises(EditError, match="第 3 行是空的"):
        table(tmp_path, "a.csv", text, header_row=3)
    # 列名一个也认不出时，取第一个像表头的行
    assert table(tmp_path, "b.csv", "清单\nA列,B列\n1,2\n").columns == ["A列", "B列"]


def test_quoted_cells(tmp_path):
    t = table(tmp_path, "a.csv", '店名,地址,经度,纬度\n"甲, 店","第一行\n第二行",116.3,39.9\n乙,"说""好""的",116.4,39.8\n')
    assert [v["店名"] for v in values(t)] == ["甲, 店", "乙"] and values(t)[1]["地址"] == '说"好"的'


def test_xlsx(tmp_path):
    path = xlsx(tmp_path / "book.xlsx", {
        "说明": [["本表由系统导出"]],
        "门店": [["门店清单"], ["编号", "店名", "经度", "纬度", "区划代码"],
               [1001, "甲店", 116.3, 39.9, 110108001000], [1002, None, 116.4, 39.8, 110105], [], ["", "丙店"]],
        "旧数据": [["x"]],
    }, hidden=("旧数据",))
    t = open_table(path)
    assert t.sheets == ["说明", "门店"] and t.sheet == "说明"  # 隐藏的工作表不列出
    t = open_table(path, sheet="门店")
    assert t.header_row == 2 and t.columns == ["编号", "店名", "经度", "纬度", "区划代码"]
    rows = values(t)
    assert rows[0] == {"编号": "1001", "店名": "甲店", "经度": "116.3", "纬度": "39.9", "区划代码": "110108001000"}
    assert rows[1]["店名"] == "" and rows[1]["经度"] == "116.4"  # 缺了单元格也不错位
    assert [n for n, _, _ in t.rows()] == [3, 4, 6]
    with pytest.raises(EditError, match="没有名为 '不存在' 的工作表"):
        open_table(path, sheet="不存在")


# ---------------------------------------------------------------------- JSON
def test_json_shapes(tmp_path):
    rows = [{"name": "甲", "location": {"lng": 116.3, "lat": 39.9}}, {"name": "乙", "tel": 1}]
    for name, content in (("a.json", json.dumps(rows)), ("b.json", json.dumps({"code": 0, "data": rows})),
                          ("c.jsonl", "\n".join(map(json.dumps, rows)) + "\n\n"),
                          ("d.json", "\ufeff" + json.dumps(rows, indent=2, ensure_ascii=False))):
        t = table(tmp_path, name, content)
        assert t.columns == ["name", "location.lng", "location.lat", "tel"], name
        assert values(t)[0] == {"name": "甲", "location.lng": 116.3, "location.lat": 39.9}
    one = table(tmp_path, "e.json", json.dumps(rows[0]))
    assert len(values(one)) == 1


def test_geojson(tmp_path):
    road = line((116.3, 39.9), (116.4, 39.9))
    for name, content in (
            ("a.geojson", json.dumps(collection(feature(point(116.3, 39.9), name="甲"), feature(road, name="乙路")))),
            ("a.geojsonl", "\n".join(json.dumps(f) for f in (feature(point(116.3, 39.9), name="甲"), feature(road, name="乙路"))))):
        t = table(tmp_path, name, content)
        rows = list(t.rows())
        assert rows[0][1] == {"name": "甲", "lng": 116.3, "lat": 39.9} and rows[0][2] is None
        assert rows[1][2] == road and t.geometry_types == ["LineString"]
    single = table(tmp_path, "b.json", json.dumps(feature(point(116.3, 39.9), name="甲")))
    assert single.format == "geojson" and values(single)[0]["name"] == "甲"


def test_large_json_is_streamed(tmp_path):
    """分块读取时，记录、数字、汉字恰好落在块的边界上也不能读错。"""
    rows = [{"id": i, "name": f"第{i}家店" * (i % 7 + 1), "v": i * 1.5} for i in range(30000)]
    text = json.dumps(rows, ensure_ascii=False)
    assert len(text) > 1 << 20
    t = table(tmp_path, "big.json", text)
    assert values(t) == rows
    numbers = table(tmp_path, "n.json", '{"data": [' + ",".join(['{"a": 1}'] * 3) + "]}")
    assert len(values(numbers)) == 3


# ---------------------------------------------------------------------- 字段识别
@pytest.mark.parametrize("columns, expect", [
    (["门店名称", "详细地址", "经度", "纬度", "门店编号"],
     {"name": "门店名称", "address": "详细地址", "lng": "经度", "lat": "纬度", "uid": "门店编号"}),
    (["name", "addr", "LON", "LAT", "ad_code"], {"name": "name", "address": "addr", "lng": "LON", "lat": "LAT", "adcode": "ad_code"}),
    (["标题", "经度(GCJ02)", "纬度(GCJ02)"], {"name": "标题", "lng": "经度(GCJ02)", "lat": "纬度(GCJ02)"}),
    (["gcj_lng", "gcj_lat", "名称"], {"lng": "gcj_lng", "lat": "gcj_lat", "name": "名称"}),
    (["名称", "坐标"], {"name": "名称", "location": "坐标"}),
    (["名称", "坐标", "lng", "lat"], {"name": "名称", "lng": "lng", "lat": "lat"}),  # 已有经纬度两列，合并的那列不用
    (["名称", "类别名称", "电话"], {"name": "名称"}),
    (["省份", "城市", "区县", "地址", "x", "y"],
     {"province": "省份", "city": "城市", "district": "区县", "address": "地址", "lng": "x", "lat": "y"}),
])
def test_guess_mapping(columns, expect):
    assert guess_mapping(columns, []) == expect


def test_ambiguous_code_column():
    assert guess_mapping(["编码"], [{"编码": "110108"}, {"编码": "440305"}]) == {"adcode": "编码"}
    assert guess_mapping(["编码"], [{"编码": "S001"}, {"编码": "S002"}]) == {"uid": "编码"}


def test_guess_kind(tmp_path):
    square = {"type": "Polygon", "coordinates": [[[116, 39], [117, 39], [117, 40], [116, 39]]]}

    def kind(*features, is_region=lambda n: n.endswith("区")):
        t = table(tmp_path, "k.geojson", json.dumps(collection(*features)))
        return guess_kind(t, guess_mapping(t.columns, values(t)), is_region)

    assert kind(feature(line((116, 39), (117, 40)), name="甲路")) == "roads"
    assert kind(feature(square, adcode="110108")) == "boundaries"
    assert kind(feature(square, name="海淀区")) == "boundaries"
    assert kind(feature(square, name="甲花园")) == "places"  # 小区、园区的面，不是行政区
    assert kind(feature(point(116, 39), name="甲")) == "places"
    wkt = table(tmp_path, "w.csv", '名称,wkt\n甲路,"SRID=4326;LINESTRING(116 39,117 40)"\n')
    assert guess_kind(wkt, guess_mapping(wkt.columns, [])) == "roads"
    memory = table(tmp_path, "m.csv", "地址,经度,纬度,确认次数\n甲,116,39,3\n")
    assert guess_kind(memory, guess_mapping(memory.columns, [])) == "memory"


# ---------------------------------------------------------------------- 值
@pytest.mark.parametrize("text, expect", [
    ("116.3", 116.3), (116, 116.0), ("１１６．３", 116.3), (" 39.9 ", 39.9), ("116°18′30″", 116.30833333), ("东经116度18分", 116.3),
    ("E116°18'", 116.3), ("", None), (None, None), ("无", None), ("NaN", None), ("inf", None), (float("nan"), None), (True, None),
    ([1], None), ("1e400", None), (10 ** 400, None),
])
def test_number(text, expect):
    assert number(text) == (pytest.approx(expect) if expect is not None else None)


@pytest.mark.parametrize("value, expect", [
    ("116.3,39.9", (116.3, 39.9)), ("39.9，116.3", (116.3, 39.9)), ("POINT(116.3 39.9)", (116.3, 39.9)),
    ("[116.3, 39.9]", (116.3, 39.9)), ([116.3, 39.9], (116.3, 39.9)), ({"lng": 116.3, "lat": 39.9}, (116.3, 39.9)),
    ({"lon": 116.3, "lat": 39.9}, (116.3, 39.9)), ("116.3", None), ("无", None), (None, None), ([None, None], None),
])
def test_split_location(value, expect):
    assert split_location(value) == expect


def test_canonical():
    mapping = {"name": "n", "lng": "x", "lat": "y", "adcode": "c", "alias": "a", "address": "d"}
    row = canonical({"n": " 甲 ", "x": "39.9", "y": "116.3", "c": 110108.0, "a": ["乙", 3, None], "d": {"k": 1}, "其他": 1}, mapping)
    assert row == {"name": "甲", "lng": 116.3, "lat": 39.9, "adcode": "110108", "alias": "乙|3"}  # 写反的对调；认不出的不要
    assert canonical({"n": "甲", "x": "", "y": None}, mapping) == {"name": "甲"}
    assert canonical({"p": "116.3 39.9"}, {"location": "p"}) == {"lng": 116.3, "lat": 39.9}
    assert canonical({"x": "无", "y": "39.9"}, mapping) == {"lng": None, "lat": 39.9}


# ---------------------------------------------------------------------- 坏文件：说清原因，不能抛出别的异常
@pytest.mark.parametrize("name, data, message", [
    ("a.xls", b"\xd0\xcf\x11\xe0", "老格式 .xls"),
    ("a.pdf", b"%PDF", "不支持的文件类型"),
    ("a", b"x", "不支持的文件类型"),
    ("a.xlsx", b"not a zip", "不是合法的 .xlsx"),
    ("a.csv", b"", "文件是空的"),
    ("a.csv", b"\n\n,,\n", "文件是空的"),
    ("a.csv.gz", b"plain text", "损坏或不完整"),
    ("a.csv.gz", gzip.compress(CSV.encode() * 1000)[:-30], "损坏或不完整"),
    ("a.json", b"", "应为数组或对象"),
    ("a.json", b"[]", "没有数据"),
    ("a.json", b"[1, 2]", "第 1 条不是对象"),
    ("a.json", b'[{"a": 1}', "不完整"),
    ("a.json", b'[{"a": 1}, {"a": ]', "第 2 条记录不是合法的 JSON"),
    ("a.json", b'{"a": 1', "语法错误"),
    ("a.json", b"[" * 100000, "嵌套过深"),
    ("a.json", b'{"a":' * 100000, "嵌套过深"),
    ("a.jsonl", b'{"a": 1}\n{oops\n', "第 2 行不是合法的 JSON"),
])
def test_bad_files(tmp_path, name, data, message):
    with pytest.raises(EditError, match=message):
        values(table(tmp_path, name, data))


@pytest.mark.parametrize("extra, message", [
    ({"xl/workbook.xml": None}, "不是 Excel 工作簿"),
    ({"xl/_rels/workbook.xml.rels": None}, "损坏"),
    ({"xl/workbook.xml": "<oops"}, "损坏"),
    ({"xl/worksheets/sheet1.xml": "<worksheet><sheetData><row>"}, "没有|损坏|空的"),
    # XML 炸弹：标准库的解析器会拒绝过度展开的实体
    ({"xl/sharedStrings.xml": '<!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">' + "".join(
        f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(9)) + "]><l>&j;</l>"}, "损坏"),
])
def test_bad_xlsx(tmp_path, extra, message):
    path = xlsx(tmp_path / "a.xlsx", {"表": [["名称", "经度"], ["甲", 116]]}, extra=extra)
    with pytest.raises(EditError, match=message):
        values(open_table(path))


def test_size_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(tabular, "MAX_UNPACKED", 10_000)
    with pytest.raises(EditError, match="解压后超过"):
        values(table(tmp_path, "a.csv.gz", gzip.compress(CSV.encode() * 1000)))
    with pytest.raises(EditError, match="解压后超过"):
        open_table(xlsx(tmp_path / "a.xlsx", {"表": [["名称"]] + [[f"第{i}行"] for i in range(2000)]}))
    monkeypatch.setattr(tabular, "MAX_RECORD", 1 << 20)
    with pytest.raises(EditError, match="过大"):
        values(table(tmp_path, "a.json", '[{"a": "' + "x" * (3 << 20) + '"}]'))
