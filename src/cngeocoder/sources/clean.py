"""公开地图数据的名称清洗：从多语言、多写法的标注里取出能用来匹配中文地址的名称。

原则是宁缺毋滥：公开数据里大量名称离开上下文就没有意义（“9 号楼”“北门”“食堂”“小学操场”），
留在库里只会误配，全部去掉；军事设施一类不适合公开表示的也去掉。
"""

from __future__ import annotations

import re
import unicodedata

from ..colloquial import is_generic, to_simplified

CJK = re.compile(r"[㐀-鿿]")
_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
_PIECE = re.compile(r"[(（\[【][^)）\]】]*[)）\]】]|[^\s()（）\[\]【】]+")
_BRACKETS = "()（）[]【】"
# 中日韩文字、字母数字和常见标点之外的文字（藏文、维吾尔文、蒙古文等双语标注）
_OTHER_SCRIPT = re.compile(r"[^\u0000-\u024f㐀-鿿\u3000-\u303f\uff00-\uffef·•—–―‘’“”…〇々\s]+")


def clean_name(raw: str | None) -> str | None:
    """取出中文名称（简体），去掉外文对照：“Beijing Zoo 北京动物园”→“北京动物园”，“北京动物园(Beijing Zoo)”同理。

    字母是名称一部分时保留：“望京SOHO”“万达广场 B座”“MARELLA(金源燕莎友谊商场店)”“OPPO 体验店”。
    没有中文的返回 None。
    """
    if not raw or not CJK.search(raw):
        return None
    s = to_simplified(_OTHER_SCRIPT.sub(" ", unicodedata.normalize("NFKC", raw)))
    pieces = list(dict.fromkeys(_PIECE.findall(s)))  # 去重：简体、繁体各写一遍的
    keep, dropped, branch = [], [], False
    for i, p in enumerate(pieces):
        core = p.strip(_BRACKETS)
        foreign = _LATIN.search(core) and not CJK.search(core)
        if foreign and (len(core) > 2 or _neighbour_foreign(pieces, i)):
            dropped.append(core)
        elif core and not re.fullmatch(r"[\W_]+", core):
            keep.append(p)
            branch = branch or (p[0] in _BRACKETS and core.endswith("店"))
    name = "".join(keep)
    if dropped:
        core = re.sub(r"[()（）\[\]【】\s]", "", name)
        # 剩下的只是类别、分店或所在道路时，品牌名不能去
        if branch or len(core) < 2 or is_generic(core) or _STORE_WORDS.fullmatch(core):
            name = "".join(pieces)
    name = name.strip(" -_/\\|,，.。;；:：、·")
    if name[:1] in _BRACKETS and name[-1:] in _BRACKETS and not re.search(r"[)）\]】].*[(（\[【]", name):
        name = name[1:-1]
    return name if CJK.search(name) else None


_STORE_WORDS = re.compile(r".{0,2}(?:体验店|专卖店|旗舰店|便利店|授权店|专营店|咖啡厅?|酒吧|餐厅|超市|健身|美容|公司|服务中心|工作室)|.*(?:路|街|大道)")


def _neighbour_foreign(pieces: list[str], i: int) -> bool:
    """短的字母串（“T3”“B”“of”）只有挨着外文单词时才算外文对照的一部分。"""
    for j in (i - 1, i + 1):
        if 0 <= j < len(pieces):
            c = pieces[j].strip(_BRACKETS)
            if len(c) > 2 and _LATIN.search(c) and not CJK.search(c):
                return True
    return False


# 只有这些字词组成的名称没有辨识度：“教学一号楼”“学生宿舍10号楼”“TA栋”“东南门”
_MODIFIERS = ("学生", "教师", "教工", "职工", "员工", "男生", "女生", "教学", "办公", "实验", "综合", "行政", "科研", "住院", "门诊",
              "急诊", "医技", "医疗", "信息", "科技", "地下", "地上", "临时", "公共", "社区", "小学", "中学", "初中", "高中", "幼儿园", "规划",
              "待建", "在建", "停用", "废弃", "已", "原", "第", "号", "新", "旧", "老", "大", "小", "东", "西", "南", "北", "中", "前", "后",
              "上", "下", "左", "右", "内", "外", "正", "侧", "旁", "部", "区", "院", "段", "排", "期", "层", "半", "一", "二", "三", "四",
              "五", "六", "七", "八", "九", "十", "百", "甲", "乙", "丙", "丁", "戊", "的", "和", "及", "与")
_WORDS = ("楼", "栋", "幢", "座", "门", "单元", "主楼", "副楼", "裙楼", "大楼", "塔楼", "连廊", "走廊", "宿舍", "公寓", "住宅", "食堂", "餐厅",
          "饭堂", "礼堂", "操场", "球场", "篮球场", "足球场", "网球场", "排球场", "羽毛球场", "羽毛球馆", "篮球馆", "运动场", "田径场", "游泳馆",
          "游泳池", "泳池", "健身房", "校医院", "医务室", "停车场", "停车楼", "停车库", "车库", "车棚", "自行车棚", "自行车", "锅炉房", "配电室",
          "配电房", "变电室", "变电站", "换热站", "泵房", "水泵房", "水房", "机房", "开水房", "浴室", "澡堂", "门卫", "门卫室", "传达室", "值班室",
          "保安室", "保安亭", "警卫室", "岗亭", "公厕", "厕所", "卫生间", "洗手间", "垃圾站", "垃圾房", "垃圾桶", "仓库", "库房", "厂房", "车间",
          "大堂", "大厅", "看台", "主席台", "站台", "出口", "入口", "出入口", "通道", "电梯", "楼梯", "草坪", "绿地", "空地", "工地", "用地",
          "喷泉", "雕塑", "假山", "凉亭", "亭子", "亭", "池塘", "水池", "鱼塘", "物业", "售楼处", "接待中心", "温室", "大棚", "帐篷", "雨棚",
          "快递柜", "快递点", "收发室", "会所", "教室", "办公室", "会议室", "活动室", "排练厅", "多功能厅", "报告厅", "集体", "超市", "商店", "小卖部", "便利店", "商铺", "底商", "店铺", "游乐场", "儿童乐园", "滑梯", "沙坑", "跑道")
# 单独出现、或只带一个修饰字时没有辨识度的类别词：“图书馆”“大操场”“北区图书馆”
_BARE = ("图书馆", "体育馆", "体育场", "体育中心", "博物馆", "幼儿园", "小学", "中学", "初中", "高中", "大学", "学院", "学校", "医院", "公园", "广场",
         "花园", "大厦", "小区", "社区", "中心", "市场", "菜市场", "酒店", "宾馆", "银行", "商场", "购物中心", "活动中心", "文化中心", "服务中心",
         "会议中心", "展厅", "教堂", "寺庙", "祠堂", "派出所", "居委会", "村委会", "加油站", "充电站", "火车站", "汽车站", "公交站", "地铁站",
         "游客中心", "咖啡厅", "咖啡", "药店", "书店", "茶楼", "码头", "渡口", "商业街", "步行街", "工业区", "工业园")
_ALONE = {"中国", "水库", "景区", "风景区", "村", "家", "公司"}


def _any(*groups: tuple[str, ...]) -> str:
    return "|".join(sorted({w for g in groups for w in g}, key=len, reverse=True))


_GENERIC_RE = re.compile(rf"(?:{_any(_MODIFIERS, _WORDS)}|[0-9A-Za-z#＃\-—－_.,、\s])+")
_BARE_RE = re.compile(rf"(?:{_any(_MODIFIERS)}|[0-9A-Za-z])?(?:{_any(_BARE)})")
_UNIVERSITY = re.compile(r"[东西南北中上]大")  # “北大”“中大”不是修饰词的堆叠


def is_generic_name(name: str) -> bool:
    """名称离开上下文就无法定位：楼号、门、附属设施、单独的类别词。"""
    core = re.sub(r"[()（）\[\]【】\s]", "", name)
    if len(core) < 2 or core in _ALONE:
        return True
    return not _UNIVERSITY.fullmatch(core) and bool(_GENERIC_RE.fullmatch(core) or _BARE_RE.fullmatch(core))


# 楼栋名里的楼号：“庄维花园7号楼”“通用时代中心B座”“锦绣花园-3栋”“京西宾馆东楼”。
# “东风六楼”“逸夫楼”这类整体是楼名的不动
_BUILDING_NO = re.compile(r"[\s\-—_,，(（]*(?:第?[0-9A-Za-z]+(?:[\-—～~、和及][0-9A-Za-z]+)*\s*(?:号|#|＃)?\s*(?:楼|栋|幢|座|塔楼?|单元)"
                          r"|第?[一二三四五六七八九十]+(?:号楼|号?[栋幢座])|[甲乙丙丁]座|(?<=[^\s]{3})[东西南北中](?:楼|座|塔楼?))[)）]?$")


def building_base(name: str) -> str | None:
    """去掉楼号后的名称（小区、写字楼本身的名称）；没有楼号时返回 None。"""
    m = _BUILDING_NO.search(name)
    base = name[: m.start()].rstrip(" -—_,，(（") if m else ""
    return base if len(base) >= 2 else None


# 军事设施、涉密单位，以及电力、油气等重要基础设施，不宜在公开地图上表示；部队医院、纪念馆等对社会开放，保留
_SENSITIVE = re.compile(r"部队|军区|军委|司令部|参谋部|军事|军用|弹药|导弹|雷达|哨所|武警|预备役|干休所|军营|营房|兵营|靶场|警卫局|后勤部|装备部"
                        r"|海军|空军|火箭军|陆军|解放军|变电站|变电所|发电厂|热电厂|核电|油库|气库|储备库")
_PUBLIC = re.compile(r"医院|医学中心|门诊部|博物馆|纪念馆|公园|地铁站|公交站|路$|街$|桥$")


def is_sensitive(name: str) -> bool:
    return bool(_SENSITIVE.search(name)) and not _PUBLIC.search(name)


def usable(name: str | None) -> bool:
    return bool(name) and not is_generic_name(name) and not is_sensitive(name)


def split_alternatives(value: str | None) -> list[str]:
    """别名字段里常把几个写法用分号隔开。"""
    return [p for p in re.split(r"[;；/|]", value or "") if p.strip()]
