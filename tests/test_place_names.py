"""行政区旧名、简称、重名的识别：老地址里的写法要落到现在的区县，不能切错字，也不能落到外省的同名地方。"""

import pytest


def _admin(parser, text):
    p = parser.parse(text)
    return p.chain.finest.code if p.chain else None


@pytest.mark.parametrize(("text", "code"), [
    # 撤县（市）设区、改名：对到同名或承接主体的区县，不是撤销之前先划走一部分的那个
    ("增城市", "440118"), ("嘉定县", "310114"), ("上海市宝山县", "310113"), ("川沙县", "310115"), ("南海市", "440605"),
    ("龙海市", "350604"), ("株洲县", "430212"), ("襄阳县", "420607"), ("绍兴县", "330603"), ("遵义县", "520304"),
    ("庐山区", "360402"), ("松滋县", "421087"), ("思茅市", "5308"),
    # 1997 年划归重庆的，编码后来给了四川眉山
    ("涪陵市", "500102"), ("武隆县", "500156"),
])
def test_old_names(parser, text, code):
    assert _admin(parser, text) == code


@pytest.mark.parametrize(("text", "code", "road", "poi"), [
    ("杭州市萧山市人民路1号", "330109", "人民路", None),
    ("密云县鼓楼东大街", "110118", "鼓楼东大街", None),  # 不是云南的云县
    ("吴忠县利通街", "640302", "利通街", None),
    ("海门市场路", "320614", "市场路", None),
    ("萧山市民中心", "330109", None, "市民中心"),
    ("海南区域中心", "46", None, "区域中心"),
])
def test_region_name_is_not_cut_short(parser, text, code, road, poi):
    p = parser.parse(text)
    assert (p.chain.finest.code, p.road, p.poi) == (code, road, poi)


@pytest.mark.parametrize(("text", "code"), [
    ("密云县城关镇", "110118"), ("萧山市城厢镇人民路", "330109"), ("江宁县东山镇", "320115"),
])
def test_same_named_town_elsewhere_does_not_win(parser, text, code):
    """开头写明了县市，后面的乡镇名全国有很多，不能因为它跳到外省。"""
    assert _admin(parser, text) == code


@pytest.mark.parametrize(("text", "code"), [
    ("南昌八一广场", "3601"), ("长沙五一广场", "4301"), ("海南", "46"), ("中山", "442000"), ("朝阳建国路88号", "110105"),
])
def test_short_name_shared_by_city_and_county(parser, text, code):
    assert _admin(parser, text) == code


@pytest.mark.parametrize(("text", "code", "road", "poi"), [
    # 名录里叫“四季青地区”，地址和地图里多写镇、乡、街道
    ("北京市海淀区四季青镇杏石口路", "110108027", "杏石口路", None), ("朝阳区来广营乡", "110105032", None, None),
    ("北京市朝阳区东坝街道", "110105039", None, None), ("北安市兆麟街道", "231181001", None, None),
    # 本身就以镇、乡结尾的：杨镇地区、良乡地区
    ("北京市顺义区杨镇", "110113006", None, None), ("北京市房山区良乡镇良乡东路", "110111008", "良乡东路", None),
    ("房山良乡", "110111008", None, None), ("北京市房山区良乡东路", "110111", "良乡东路", None),
    ("北京市顺义区杨镇大街", "110113", "杨镇大街", None), ("北京市房山区良乡大学城", "110111", None, "良乡大学城"),
])
def test_town_with_two_names(parser, text, code, road, poi):
    p = parser.parse(text)
    assert (p.chain.finest.code, p.road, p.poi) == (code, road, poi)
