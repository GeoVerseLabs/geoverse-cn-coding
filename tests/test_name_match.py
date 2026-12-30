"""名称相似但不是同一处时，不能给出高置信度。用例取自导入真实数据后出现过的误配，坐标是随意给的。"""

import pytest

from cngeocoder.engine import Engine, Settings
from cngeocoder.tokenizer import DIFFERENT, PARTIAL, SAME, name_agreement

from .conftest import small_db

NANSHAN, FUTIAN, YUEHAI = "440305", "440304", "440305007"


@pytest.fixture(scope="module")
def shenzhen(tmp_path_factory) -> Engine:
    def poi(name, lng, lat, adcode=NANSHAN, **kw):
        return {"name": name, "lng": lng, "lat": lat, "adcode": adcode, **kw}

    places = [
        poi("森瑞工业园", 113.95, 22.55), poi("时代广场", 113.94, 22.52), poi("深圳湾", 113.95, 22.50),
        poi("福保地铁站", 114.05, 22.51, "440304010"), poi("天安数码城", 114.024, 22.535, FUTIAN),
        poi("车公庙地铁站", 114.026, 22.536, FUTIAN), poi("科技大厦", 113.943, 22.541, YUEHAI),
        poi("市民中心地铁站", 114.057, 22.543, FUTIAN), poi("爱地花园一期", 114.06, 22.55, FUTIAN),
        poi("爱地花园二期", 114.065, 22.552, FUTIAN), poi("梓祥路南公交站", 113.96, 22.56),
        poi("青兰二路南公交站", 113.97, 22.57), poi("流塘社区工作站", 113.93, 22.53), poi("新生公园", 113.92, 22.54),
        poi("樟树布社区公园", 113.98, 22.58), poi("百仕达第二幼儿园", 113.91, 22.55), poi("南山公园", 113.90, 22.50),
        poi("世界之窗", 113.97, 22.535), poi("沃尔玛购物广场", 113.94, 22.51), poi("东华大厦", 113.95, 22.53),
        poi("深圳市聚龙山湿地公园", 113.99, 22.59), poi("海上世界", 113.91, 22.48, alias="海世"),
    ]
    return Engine(Settings(db_path=small_db(str(tmp_path_factory.mktemp("sz")), places)))


def best(engine, q, **kw):
    return engine.geocoder.geocode(q, **kw)["results"][0]


@pytest.mark.parametrize("q", [
    "深圳市天瑞工业园",  # 开头不同
    "深圳市南湖时代广场",  # 前面多了附近并不存在的地名
    "深圳市福田地铁站",  # “福田”“福保”都是地名，不能互相顶替
    "深圳市第二幼儿园",  # 只是某个幼儿园名称的一部分
    "深圳市南山医院",  # 只有行政区相同
    "深圳湾一号", "深圳市东华大楼", "深圳市梓祥路北公交站西侧小区",
])
def test_similar_names_are_not_confident(shenzhen, q):
    r = best(shenzhen, q)
    assert r["confidence"] < 0.6, r["matched"]


def test_partial_match_is_returned_with_reason(shenzhen):
    r = best(shenzhen, "深圳湾一号")
    assert r["matched"]["name"] == "深圳湾" and r["confidence"] == 0.55
    assert r["signals"]["partial_match"] is True


@pytest.mark.parametrize(("q", "name"), [
    ("深圳市南山区青兰二路南公交站", "青兰二路南公交站"),  # 名称里的路名会被当成道路拆走
    ("深圳市南山区流塘社区工作站", "流塘社区工作站"),  # 社区名同理
    ("南山区樟树布社区公园", "樟树布社区公园"),
    ("深圳市爱地花园二期", "爱地花园二期"),  # 中文数字会被改写
    ("深圳市爱地花园2期", "爱地花园二期"),
    ("深圳市民中心地铁站", "市民中心地铁站"),  # “市”被并进了“深圳市”
    ("深圳市粤海科技大厦", "科技大厦"),  # 前面是所在街道的简称
    ("聚龙山湿地公园", "深圳市聚龙山湿地公园"),  # 用户省略了城市名
    ("深圳市福田区车公庙天安数码城", "天安数码城"),  # 前面的片区名在附近确有其地
    ("深圳市沃尔马购物广场", "沃尔玛购物广场"),  # 长名称里的一个错字
    ("深圳世界之窗正门", "世界之窗"), ("深圳市海世东门", "海上世界"), ("深圳市世界之窗南广场出口", "世界之窗"),
])
def test_real_variants_stay_confident(shenzhen, q, name):
    r = best(shenzhen, q)
    assert r["matched"]["name"] == name and r["confidence"] >= 0.6, r


def test_name_agreement():
    regions = ("深圳市", "南山区", "深圳", "南山")
    assert name_agreement("南山公园", "南山医院", regions) == DIFFERENT
    assert name_agreement("天瑞工业园", "森瑞工业园") == DIFFERENT
    assert name_agreement("时代广场", "星河时代广场") == PARTIAL
    assert name_agreement("腾讯大厦", "腾讯滨海大厦") == PARTIAL
    assert name_agreement("城市明珠公交站", "城市明珠") == SAME
    assert name_agreement("海岸城", "海岸城购物中心") == SAME
    # 只差一个字：长名称当笔误，差在数字、方位上的不算
    assert name_agreement("沃尔马购物广场", "沃尔玛购物广场") == SAME
    assert name_agreement("福海西公交站", "福海公交站") == PARTIAL
    assert name_agreement("后瑞第三工业区", "后瑞第四工业区") == PARTIAL
