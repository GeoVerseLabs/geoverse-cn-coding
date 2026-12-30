"""开发区写法、同名道路和门牌：全国到处都有的名称不能随便挑一个。用例来自导入多个城市后出现过的误配，坐标是随意给的。"""

import pytest

from cngeocoder.admin import is_zone, zone_names
from cngeocoder.boundary import BoundaryIndex
from cngeocoder.build import read_geometry
from cngeocoder.engine import Engine, Settings

from .conftest import small_db, square


def line(*pts):
    return {"type": "LineString", "coordinates": [list(p) for p in pts]}


def best(engine, q, **kw):
    return engine.geocoder.geocode(q, **kw)["results"][0]


# ---------------------------------------------------------------- 开发区的写法
@pytest.mark.parametrize(("text", "code", "rest"), [
    ("郑州高新区科学大道100号", "410172", "科学大道100号"),
    ("郑州市高新区", "410172", ""),
    ("苏州园区星湖街", "320576", "星湖街"),
    ("苏州工业园区金鸡湖", "320576", "金鸡湖"),
    ("合肥经开区繁华大道", "340177", "繁华大道"),
    ("长春净月开发区", "220172", ""),
    ("巴彦县工业园区", "230126401", ""),  # 真有这个乡级单位
])
def test_zone_names_follow_their_city(admin_index, text, code, rest):
    chain = admin_index.resolve(text)[0]
    assert chain.finest.code == code and text[chain.end:] == rest


@pytest.mark.parametrize("text", ["高新区科技路", "工业园区", "经济开发区创业路", "西安高新区科技路", "开发区"])
def test_bare_zone_name_is_not_a_place(admin_index, text):
    """“高新区”全国有几十个，不能落到恰好登记过这个名称的那一个（兰州城关区、哈尔滨巴彦县）。"""
    assert all(c.finest.level < 4 for c in admin_index.resolve(text))


def test_bare_zone_name_needs_city_hint(admin_index):
    assert admin_index.resolve("高新区科学大道", hint="郑州")[0].finest.code == "410172"


def test_zone_names():
    assert zone_names("郑州高新技术产业开发区", ["河南省", "河南", "郑州市", "郑州"])[-1] == "高新区"
    assert "净月高新区" in zone_names("长春净月高新技术产业开发区", ["吉林省", "吉林", "长春市", "长春"])
    assert is_zone("320576") and is_zone("220172001") and not is_zone("440305") and not is_zone("4403")


@pytest.mark.parametrize(("text", "zone", "road", "poi"), [
    ("西安高新区科技路", "高新区", "科技路", None),
    ("成都市高新区天府大道中段", "高新区", "天府大道中段", None),
    ("武汉市经济技术开发区管委会大楼", "经济技术开发区管委会", None, "大楼"),
    ("广州市开发区大道", None, "开发区大道", None),  # 路名里带“开发区”
    ("无锡市金融一街", None, "金融一街", None),
    ("苏州市苏州大道西", None, "苏州大道西", None),
    ("广州市广州大道中与天河路交叉口", None, "广州大道中", None),
])
def test_zone_and_road_are_split(parser, text, zone, road, poi):
    p = parser.parse(text)
    assert (p.zone, p.road, p.poi) == (zone, road, poi)


def test_cross_road_with_direction(parser):
    assert parser.parse("广州市天河路与广州大道中交叉口").cross_road == "广州大道中"


# ---------------------------------------------------------------- 开发区里的数据
@pytest.fixture(scope="module")
def changchun(tmp_path_factory) -> Engine:
    """净月开发区（220172）在南关区（220102）范围内，地点按南关区编码；开发区外有同名的地点。"""
    places = [
        {"name": "净月潭", "lng": 125.45, "lat": 43.79, "adcode": "220102"},
        {"name": "生态广场", "lng": 125.46, "lat": 43.78, "adcode": "220102"},
        {"name": "生态广场", "lng": 125.30, "lat": 43.88, "adcode": "220103"},
    ]
    bounds = [({"adcode": "220172"}, square(125.45, 43.79, 0.05)), ({"adcode": "220102"}, square(125.42, 43.80, 0.12)),
              ({"adcode": "220103"}, square(125.30, 43.98, 0.05))]
    return Engine(Settings(db_path=small_db(str(tmp_path_factory.mktemp("cc")), places, bounds=bounds)))


def test_place_coded_by_formal_district_is_found_by_zone(changchun):
    r = best(changchun, "长春净月高新技术产业开发区净月潭")
    assert r["matched"]["name"] == "净月潭" and r["confidence"] > 0.9


def test_only_places_inside_the_zone_count(changchun):
    r = best(changchun, "长春净月高新区生态广场")
    assert r["location"]["lng"] == 125.46 and "alternatives" not in r and r["confidence"] > 0.9


def test_zone_without_boundary_keeps_ambiguity(tmp_path):
    """不知道开发区在哪时，城市里的同名地点都可能是，要给出备选。"""
    places = [{"name": "生态广场", "lng": 125.46, "lat": 43.78, "adcode": "220102"},
              {"name": "生态广场", "lng": 125.30, "lat": 43.88, "adcode": "220103"}]
    r = best(Engine(Settings(db_path=small_db(str(tmp_path), places))), "长春净月高新区生态广场")
    assert r["confidence"] < 0.6 and len(r["alternatives"]) == 1


def test_builtin_data_never_answers_with_another_province(engine):
    """只有内置区划时，开发区里的地址退到开发区或城市中心，不能给出别的省的同名“工业园区”。"""
    for q in ("苏州工业园区星湖街328号", "西安高新区科技路", "石家庄高新区长江大道"):
        r = engine.geocoder.geocode(q)
        assert all(x["confidence"] < 0.6 for x in r["results"])
        assert r["parsed"]["adcode"]["province"] in ("320000", "610000", "130000")


def test_zone_has_its_own_center(engine, engine_no_boundary):
    r = engine.geocoder.geocode("长春净月高新技术产业开发区")["results"][0]
    assert r["precision"] == "district" and r["confidence"] >= 0.8
    assert r["location"]["lng"] == pytest.approx(125.45, abs=0.1) and r["location"]["lat"] == pytest.approx(43.78, abs=0.1)
    # 逆地理编码按最近的中心点判断行政区时只看正式区县
    assert not is_zone(engine_no_boundary.reverse.reverse(125.417268, 43.779539)["adcode"]["district"])


@pytest.mark.parametrize(("text", "code"), [
    ("苏州市高新区", "320505"), ("苏州高新区狮山街道", "320505"), ("青岛市开发区", "370211"), ("青岛西海岸新区", "370211"),
    ("无锡市高新区", "320214"), ("常州市高新区", "320411"), ("天津开发区", "120116"), ("杭州经开区", "330114"),
    ("大连市金普新区", "210213"), ("广州市开发区", "440112"),
])
def test_zone_run_by_a_district(admin_index, text, code):
    """与正式区县合署办公的开发区对到那个区县；市里的高新区优先于某个区下面叫“高新区”的乡级单位。"""
    assert admin_index.resolve(text)[0].levels[3].code == code


def test_formal_district_wins_over_zone():
    """开发区与正式区县重叠的地方归正式区县，只有开发区覆盖到的地方才归开发区。"""
    shapes = [("220172", 3, square(125.45, 43.79, 0.05)), ("220102", 3, square(125.42, 43.80, 0.05)),
              ("220172001", 4, square(125.45, 43.79, 0.01)), ("2201", 2, square(125.4, 43.8, 0.5))]
    b = BoundaryIndex([(c, lv, read_geometry(g, "wgs84")) for c, lv, g in shapes])
    assert b.locate(125.45, 43.79) == "220102"
    assert b.locate(125.49, 43.79) == "220172"
    assert b.locate(125.60, 43.79) == "2201"
    assert b.locate(120.0, 30.0) is None
    assert b.distance("220172", 125.45, 43.79) == 0 and b.distance("220172", 125.51, 43.79) == pytest.approx(0.01)
    assert b.distance("110101", 116.4, 39.9) is None


# ---------------------------------------------------------------- 同名道路、门牌、交叉口
@pytest.fixture(scope="module")
def cities(tmp_path_factory) -> Engine:
    """人民路：苏州姑苏区（长）、常熟市（短）、宜兴市；都与各自的解放路相交。"""
    places = [
        {"name": "姑苏书店", "address": "江苏省苏州市姑苏区人民路100号", "lng": 120.61, "lat": 31.30, "adcode": "320508"},
        {"name": "常熟药房", "address": "江苏省苏州市常熟市人民路100号", "lng": 120.75, "lat": 31.65, "adcode": "320581"},
        {"name": "姑苏茶馆", "address": "江苏省苏州市姑苏区平江路10号", "lng": 120.63, "lat": 31.31, "adcode": "320508"},
        {"name": "姑苏酒楼", "address": "江苏省苏州市姑苏区平江路20号", "lng": 120.63, "lat": 31.32, "adcode": "320508"},
    ]
    roads = [
        ({"name": "人民路", "adcode": "320508"}, line((120.61, 31.28), (120.61, 31.34))),
        ({"name": "人民路", "adcode": "320581"}, line((120.75, 31.64), (120.75, 31.66))),
        ({"name": "人民路", "adcode": "320282"}, line((119.82, 31.36), (119.82, 31.37))),
        ({"name": "解放路", "adcode": "320508"}, line((120.60, 31.31), (120.62, 31.31))),
        ({"name": "解放路", "adcode": "320282"}, line((119.81, 31.365), (119.83, 31.365))),
        # 同一条路跨两个区，各有一条，首尾相接
        ({"name": "长江路", "adcode": "320508"}, line((120.55, 31.30), (120.56, 31.30))),
        ({"name": "长江路", "adcode": "320505"}, line((120.52, 31.30), (120.55, 31.30))),
    ]
    return Engine(Settings(db_path=small_db(str(tmp_path_factory.mktemp("cities")), places, roads)))


def test_same_road_name_in_several_places(cities):
    r = best(cities, "人民路")
    assert r["confidence"] < 0.6 and {a["adcode"] for a in r["alternatives"]} == {"320581", "320282"}
    assert "苏州市姑苏区" in r["formatted_address"]  # 最长的一条在前
    r = best(cities, "苏州市人民路")
    assert r["confidence"] < 0.6 and [a["adcode"] for a in r["alternatives"]] == ["320581"]


def test_road_is_confident_when_district_or_location_is_known(cities):
    assert best(cities, "常熟市人民路")["confidence"] > 0.7
    r = best(cities, "人民路", focus=(120.76, 31.66))
    assert r["confidence"] > 0.7 and r["adcode"]["district"] == "320581"


def test_road_crossing_districts_is_one_road(cities):
    r = best(cities, "苏州市长江路")
    assert r["confidence"] > 0.7 and "alternatives" not in r and r["adcode"]["district"] == "320505"


def test_same_door_number_in_several_districts(cities):
    r = best(cities, "苏州市人民路100号")
    assert r["confidence"] < 0.6 and [a["name"] for a in r["alternatives"]] == ["常熟药房"]
    r = best(cities, "常熟市人民路100号")
    assert r["confidence"] > 0.9 and r["matched"]["name"] == "常熟药房"
    # 写了地点名称的，以名称对得上的为准
    r = best(cities, "苏州市人民路100号常熟药房")
    assert r["matched"]["name"] == "常熟药房" and r["confidence"] > 0.9


def test_same_crossing_in_several_cities(cities):
    r = best(cities, "人民路与解放路交叉口")
    assert r["precision"] == "intersection" and r["confidence"] < 0.6 and len(r["alternatives"]) == 1
    r = best(cities, "宜兴市人民路与解放路交叉口")
    assert r["confidence"] > 0.9 and r["location"]["lng"] == pytest.approx(119.82)


# ---------------------------------------------------------------- 其他
def test_name_starting_with_a_region(tmp_path):
    """“玉龙公园”开头恰好是云南玉龙县的简称，库里有这个公园时应当找到它。"""
    e = Engine(Settings(db_path=small_db(str(tmp_path), [{"name": "玉龙公园", "lng": 114.03, "lat": 22.67, "adcode": "440309"}])))
    r = best(e, "玉龙公园")
    assert r["matched"]["name"] == "玉龙公园" and r["confidence"] > 0.8


def test_city_without_districts_has_center(engine):
    r = best(engine, "广东省东莞市")
    assert r["precision"] in ("city", "district") and r["confidence"] > 0.8


def test_place_far_from_the_written_town(tmp_path_factory):
    """地址写了温泉镇，同名的店却在 17 公里外的永定路街道：不能当作确定的结果；写错成相邻街道的不受影响。"""
    e = Engine(Settings(db_path=small_db(str(tmp_path_factory.mktemp("town")), [
        {"name": "云帆咖啡", "kind": "poi", "lng": 116.267, "lat": 39.912, "adcode": "110108002"},
        {"name": "星光书店", "kind": "poi", "lng": 116.298, "lat": 39.960, "adcode": "110108012"},
        {"name": "晨曦大厦", "kind": "poi", "lng": 116.267, "lat": 39.912, "adcode": "110108"}])))
    assert best(e, "北京市海淀区永定路街道云帆咖啡")["confidence"] > 0.8
    assert best(e, "北京市海淀区温泉镇云帆咖啡")["confidence"] < 0.6
    assert best(e, "北京市海淀区中关村街道星光书店")["confidence"] > 0.8
    assert best(e, "北京市海淀区温泉镇晨曦大厦")["confidence"] > 0.8  # 不知道它在哪个乡镇，不好判断


def test_sublocation_does_not_crowd_out_the_place(tmp_path):
    """“工体北门”：几十个“北门××店”“工体北路××号院”都比别名是“工体”的体育场多对上几个字，不能把它挤出候选。"""
    stadium = {"name": "晨光体育场", "alias": "工体", "lng": 116.44, "lat": 39.93, "adcode": "110105"}
    names = [f"北门{i}店" for i in range(25)] + [f"工体北路{i}号院" for i in range(30)] + [f"晴空{i}书屋" for i in range(100)]
    others = [{"name": n, "lng": 116.43, "lat": 39.90 + i * 0.0005, "adcode": "110105"} for i, n in enumerate(names)]
    e = Engine(Settings(db_path=small_db(str(tmp_path), [*others, stadium])))
    r = best(e, "北京市朝阳区工体北门")
    assert r["matched"]["name"] == "晨光体育场" and r["confidence"] > 0.8


def test_name_carrying_the_written_road_wins(tmp_path):
    """写了“长安路红旗小区”，名称里带着这个路名的，比别处只有后半截相同的“红旗小区”可信。"""
    e = Engine(Settings(db_path=small_db(str(tmp_path), [
        {"name": "红旗小区", "lng": 116.455, "lat": 39.92, "adcode": "110105", "weight": 2},
        {"name": "长安路红旗小区", "lng": 116.44, "lat": 39.92, "adcode": "110105"}])))
    r = best(e, "北京市朝阳区长安路红旗小区")
    assert r["matched"]["name"] == "长安路红旗小区" and r["confidence"] > 0.8 and "alternatives" not in r
