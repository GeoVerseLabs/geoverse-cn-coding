"""中文地址结构化解析。

输出结构与方案文档一致：
province / city / district / town / community / road / road_no / poi / building / unit / floor / room + 各级 adcode。

流程：归一化 → 行政区链（admin.AdminIndex）→ 对剩余“详细地址”按后缀切分：
乡镇街道 → 社区/村 → 道路 + 门牌（含上海“弄”、北京“甲 1 号”）→ POI → 楼栋/单元/楼层/室。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .admin import LEVEL_CITY, LEVEL_DISTRICT, LEVEL_PROVINCE, LEVEL_TOWN, ZONE_NAME, Admin, AdminChain, AdminIndex
from .normalize import normalize_ex, normalize_numbers

_CJK = "一-龥"

_TOWN_RE = re.compile(rf"^(?P<town>[{_CJK}]{{2,10}}?(?:街道办事处|地区办事处|街道|镇|乡|苏木))(?!路|街|大街|大道|道)")
_COMMUNITY_RE = re.compile(
    rf"^(?P<community>[{_CJK}A-Z0-9]{{2,12}}?(?:社区居民委员会|社区居委会|村民委员会|居委会|村委会|社区|嘎查|村)"
    rf"(?:\d+组)?)(?!大街|大道|路|街|道|巷|口|里|桥|小学|中学|站)"
)
_ROAD_SUFFIX = "大道|大街|公路|胡同|路|街|巷|道"
_ROAD_END = rf"(?:大道[东西南北中](?=$|\d|与|和|交)|{_ROAD_SUFFIX})"  # 广州大道中、苏州大道西
_ROAD_RE = re.compile(
    rf"(?P<road>[{_CJK}A-Z0-9]{{1,18}}?{_ROAD_END}(?:[东西南北中]段|\d+段)?(?:辅路)?)"
    rf"(?![道口里坊村桥心馆])"
)
# 开头的开发区通名（西安高新区科技路、江阴市高新区长山大道）：不是行政区，也不属于后面的路名；“开发区大道”是路名
_ZONE_HEAD_RE = re.compile(rf"^{ZONE_NAME}(?=.{{2}})(?![东西南北中一二三四五六七八九十\d]{{0,2}}(?:{_ROAD_SUFFIX})|街道|地区)")
# 路名里如果夹着这些词，说明前面是 POI/片区，路名从它后面开始
_POI_CUT_RE = re.compile(r"(小区|开发区|高新区|经开区|保税区|大厦|广场|中心|花园|家园|公寓|大楼|商场|医院|学校|大学|学院|公园|酒店|宾馆|园区|期|号院|号楼|栋|座|园)")
# 没有专名的路名（一街、东二路）：可能只是别的路名的后半截，不能据此切开“金融一街”
_BARE_ROAD_RE = re.compile(rf"[东西南北中上下前后一二三四五六七八九十\d]+(?:{_ROAD_SUFFIX})")
_NO_RE = re.compile(r"^(?:(?P<lane>\d+)弄)?(?:(?P<no>[甲乙丙丁]?\d+(?:-\d+)?)(?P<nosuf>号院|号(?!楼|馆|房)))?")
_BARE_NO_RE = re.compile(r"^(?P<no>\d+)$")
_CROSS_RE = re.compile(rf"^(?:与|和|交)(?P<road2>[{_CJK}A-Z0-9]{{1,12}}?{_ROAD_END})(?:交叉路口|交叉口|交汇处|交口|路口)?")
_DASH_TAIL_RE = re.compile(r"(?P<b>\d+)-(?P<u>\d+)-(?P<r>\d+)(?:室|号)?$")
_DASH2_TAIL_RE = re.compile(r"(?P<b>\d+)-(?P<r>\d{3,})(?:室|号)?$")
_TAIL_RE = re.compile(
    r"(?P<building>(?:[A-Z]?\d+[A-Z]?|[A-Z])(?:号楼|栋|幢|座|号馆|塔)|T\d+|塔[A-Z0-9]+|\d+号(?=-?\d+单元))?"
    r"-?(?P<unit>\d+单元)?"
    r"-?(?P<floor>(?:-?\d+|B\d+|[A-Z]\d*)(?:层|F|楼(?![\d栋座])))?"
    r"-?(?P<room>[A-Z]?\d+[A-Z]?(?:室|房间|房|户|号房)?)?$"
)
# 方位描述：位移（往东 500 米）、附近、对面、在内
_BEARING = {"东": 90, "西": 270, "南": 180, "北": 0, "东南": 135, "东北": 45, "西南": 225, "西北": 315}
_OFFSET_RE = re.compile(r"(?:往|向|朝)?(东南|东北|西南|西北|东|西|南|北)(?:方向|侧|边|面)?(?:约|大约|大概)?"
                        r"(\d+(?:\.\d+)?)(米|M|公里|千米|KM)(?:处|左右|的地方)?$")
_RELATION_RES = [
    ("opposite", re.compile(r"(马路对面|斜对面|正对面|对面|对过)$")),
    ("near", re.compile(r"(附近|旁边|边上|旁|周边|周围|一带|那边|这边|那里|这里|隔壁)$")),
    ("at", re.compile(r"(里面|里头|院内|楼下|门口)$")),
]
# “X 对面的 Y”：X 是参照物，Y 是要找的地方
_ANCHOR_TARGET_RE = re.compile(r"^(?P<anchor>.{2,}?)(?P<rel>马路对面|斜对面|对面|附近|旁边|边上|隔壁|楼下|里面|里)的(?P<target>.{2,})$")
_GATE_RE = re.compile(r"([东西南北]门|正门|侧门|后门|\d+号门)$")
_NO_ONLY_RE = re.compile(r"^(?P<no>[甲乙丙丁]?\d+(?:-\d+)?)(?P<nosuf>号院|号)$")


@dataclass
class ParsedAddress:
    raw: str
    normalized: str
    chain: AdminChain | None = None
    zone: str | None = None  # 没有对应编码的开发区通名（西安“高新区”），不参与检索
    town_name: str | None = None
    town_code: str | None = None
    community: str | None = None
    road: str | None = None
    road_no: str | None = None
    poi: str | None = None
    building: str | None = None
    unit: str | None = None
    floor: str | None = None
    room: str | None = None
    extra: list[str] = field(default_factory=list)
    detail: str = ""
    alternatives: list[ParsedAddress] = field(default_factory=list)
    # 非标准输入的结构化信息
    relation: dict | None = None          # {"type": offset|near|opposite|at, "bearing", "distance_m", "text"}
    cross_road: str | None = None         # 交叉口的另一条路
    near_target: str | None = None        # “X 对面的 Y”中的 Y（X 作为 poi/road 参照）
    corrections: list[dict] = field(default_factory=list)
    traditional: bool = False
    removed: list[str] = field(default_factory=list)

    # ----------------------------------------------------------- 行政区便捷属性
    def _admin(self, level: int) -> Admin | None:
        return self.chain.get(level) if self.chain else None

    @property
    def province(self) -> Admin | None:
        return self._admin(LEVEL_PROVINCE)

    @property
    def city(self) -> Admin | None:
        return self._admin(LEVEL_CITY)

    @property
    def district(self) -> Admin | None:
        return self._admin(LEVEL_DISTRICT)

    @property
    def town(self) -> Admin | None:
        return self._admin(LEVEL_TOWN)

    @property
    def admin_score(self) -> float:
        return self.chain.score if self.chain else 0.0

    @property
    def region_code(self) -> str | None:
        """检索时用来过滤的最细行政区编码（区县优先，乡镇只做加分不做过滤）。"""
        for a in (self.district, self.city, self.province):
            if a is not None:
                return a.code
        return None

    @property
    def road_no_num(self) -> int | None:
        if not self.road_no:
            return None
        m = re.search(r"\d+", self.road_no)
        return int(m.group()) if m else None

    @property
    def whole_name(self) -> str | None:
        """行政区之后的整段原文，可能整体就是一个名称。

        名称里带路名、社区（青兰二路南公交站、流塘社区工作站）时会被拆开，带中文数字（爱地花园二期）时会被改写，
        检索和比对时要连同原文一起看。有门牌、楼栋、方位描述的不是名称，返回 None。
        """
        if self.road_no or self.cross_road or self.relation or self.room_part():
            return None
        rest = self.normalized[self.chain.end:] if self.chain and self.chain.matched else self.normalized
        return rest if rest != self.poi and len(rest) <= 30 else None

    @property
    def finest_level(self) -> str:
        if self.room or self.unit or self.building or self.floor:
            return "building"
        return self.target_level

    @property
    def target_level(self) -> str:
        """可定位的最细层级：楼栋/单元/室挂在门牌或 POI 上，坐标只能落到它们。"""
        if self.road and self.cross_road and not self.road_no:
            return "intersection"
        if self.road_no:
            return "door"
        if self.poi:
            return "poi"
        if self.road:
            return "road"
        if self.community:
            return "community"
        if self.town or self.town_name:
            return "town"
        if self.district:
            return "district"
        if self.city:
            return "city"
        if self.province:
            return "province"
        return "none"

    def admin_names(self) -> dict[str, str | None]:
        p, c, d = self.province, self.city, self.district
        city_name = c.name if c else None
        # 直辖市：市一级沿用省名（北京市北京市朝阳区 → city=北京市）
        if c is None and p is not None and p.code in ("11", "12", "31", "50") and d is not None:
            city_name = p.name
        return {
            "province": p.name if p else None,
            "city": city_name,
            "district": d.name if d else None,
            "town": self.town.name if self.town else self.town_name,
        }

    def adcodes(self) -> dict[str, str | None]:
        p, c, d = self.province, self.city, self.district
        city_code = c.adcode if c else None
        if c is None and p is not None and d is not None and p.code in ("11", "12", "31", "50"):
            city_code = d.code[:4] + "00"
        return {
            "province": p.adcode if p else None,
            "city": city_code,
            "district": d.adcode if d else None,
            "town": self.town.adcode if self.town else self.town_code,
        }

    def components(self) -> dict[str, str | None]:
        out = self.admin_names()
        out.update(community=self.community, road=self.road, road_no=self.road_no, poi=self.poi,
                   building=self.building, unit=self.unit, floor=self.floor, room=self.room)
        return out

    def formatted(self, with_detail: bool = True) -> str:
        names = self.admin_names()
        parts: list[str] = []
        for key in ("province", "city", "district", "town"):
            v = names[key]
            if v and (not parts or parts[-1] != v):
                parts.append(v)
        if with_detail:
            if self.community and not self.road:
                parts.append(self.community)
            for v in (self.road, self.road_no, self.poi):
                if v:
                    parts.append(v)
        out = "".join(parts)
        return join_parts([out, self.room_part()]) if with_detail else out

    def room_part(self) -> str:
        """楼栋/单元/楼层/室；字母数字相邻时用“-”隔开（T3-1201室）。"""
        return join_parts([self.building, self.unit, self.floor, self.room])

    def memory_keys(self) -> list[str]:
        """历史确认结果的查询键：归一化原文 + 标准化写法（方位描述单独带上，避免“北京站对面”污染“北京站”）。"""
        suffix = "".join("|" + v for v in ((self.relation or {}).get("text"), self.near_target, self.cross_road) if v)
        keys = [self.normalized, self.formatted() + suffix]
        return [k for k in dict.fromkeys(keys) if k]

    def to_dict(self) -> dict:
        return {
            "normalized": self.normalized,
            "components": self.components(),
            "adcode": self.adcodes(),
            "formatted_address": self.formatted(),
            "level": self.finest_level,
            "admin_score": round(self.admin_score, 3),
            "extra": self.extra,
            "relation": self.relation,
            "cross_road": self.cross_road,
            "near_target": self.near_target,
            "corrections": self.corrections,
            "traditional": self.traditional,
            "removed": self.removed,
        }


def join_parts(parts: list[str | None]) -> str:
    out = ""
    for v in parts:
        if not v:
            continue
        if out and out[-1].isascii() and out[-1].isalnum() and v[0].isascii() and v[0].isalnum():
            out += "-"
        out += v
    return out


class AddressParser:
    def __init__(self, admin: AdminIndex, road_lexicon: set[str] | None = None):
        self.admin = admin
        self.road_lexicon = road_lexicon or set()

    def parse(self, text: str, city: str | None = None, alternatives: int = 2) -> ParsedAddress:
        n = normalize_ex(text)
        norm = n.text
        chains = self.admin.resolve(norm, hint=city, top=1 + alternatives)
        # 行政区错别字：在已识别的上级之下找只差一个字的名称，改正后重新解析（最多两处）
        corrections: list[dict] = []
        for _ in range(2):
            fix = self.admin.correct(norm, chains[0] if chains else None)
            if fix is None:
                break
            norm = norm[: fix.start] + fix.admin.name + norm[fix.end:]
            corrections.append({"from": fix.wrong, "to": fix.admin.name, "adcode": fix.admin.adcode, "weak": fix.weak})
            chains = self.admin.resolve(norm, hint=city, top=1 + alternatives)
        if not chains:
            main = self._parse_detail(text, norm, None, norm)
        else:
            main = self._from_chain(text, norm, chains[0])
            main.alternatives = [self._from_chain(text, norm, c) for c in chains[1:]]
        for p in [main, *main.alternatives]:
            p.corrections, p.traditional, p.removed = corrections, n.traditional, n.removed
            if p.chain is not None and corrections:
                p.chain.score -= sum(0.25 if c["weak"] else 0.1 for c in corrections)
        return main

    def parse_as_name(self, p: ParsedAddress, city: str | None = None) -> ParsedAddress | None:
        """名称开头恰好是某地的简称（“玉龙公园”，云南有玉龙县），或者城市后面的“高新区”指的是下面某个县市的高新区
        （“苏州市高新区复旦科技园”在昆山）：把它也当作名称的一部分重新解析。

        行政区写了全称、写了上下两级（深圳南山…），或者剩余部分不是地点名称的，不会是这种情况，返回 None。
        """
        ch = p.chain
        if ch is None or not p.poi or p.road or ch.start or not ch.matched:
            return None
        *upper, last = ch.matched
        if last.kind == "zone" and last.level == LEVEL_DISTRICT and upper:
            chain, rest = self.admin.chain_for(upper[-1].code), p.normalized[upper[-1].end:]
        elif not upper and last.kind != "full":
            hint = self.admin.resolve_hint(city)
            chain, rest = self.admin.chain_for(hint[0], score=0.5) if hint else None, p.normalized
        else:
            return None
        q = self._parse_detail(p.raw, p.normalized, chain, rest)
        q.corrections, q.traditional, q.removed = p.corrections, p.traditional, p.removed
        return q if q.poi else None

    # ----------------------------------------------------------------- 内部
    def _from_chain(self, raw: str, norm: str, chain: AdminChain) -> ParsedAddress:
        if chain.matched:
            prefix, rest = norm[: chain.start], norm[chain.end:]
        else:  # 只有 city 提示、正文没有行政区
            prefix, rest = "", norm
        p = self._parse_detail(raw, norm, chain, rest)
        if prefix and len(prefix) >= 2:
            # 行政区前面的内容（“望京SOHO，北京市朝阳区”）当作 POI 线索
            if p.poi is None and not p.road:
                p.poi = prefix
            else:
                p.extra.append(prefix)
        return p

    def _resolve_town(self, chain: AdminChain | None, name: str) -> Admin | None:
        if chain is None:
            return None
        district = chain.get(LEVEL_DISTRICT)
        if district is None:
            return None
        for code in self.admin.children.get(district.code, ()):
            a = self.admin.by_code[code]
            if a.name == name or a.name == name + "办事处" or a.name.removesuffix("办事处") == name:
                return a
            if name.endswith("街道") and a.name == name[:-2] + "地区办事处":
                return a
        return None

    def _split_road(self, s: str, m: re.Match[str]) -> tuple[int, str]:
        """处理“POI + 路名”粘连：优先用路名词典，其次按 POI 后缀切开。返回 (路名起点, 路名)。"""
        start, road = m.start("road"), m.group("road")
        if self.road_lexicon:
            for i in range(len(road) - 1):
                if road[i:] in self.road_lexicon and (i == 0 or not _BARE_ROAD_RE.fullmatch(road[i:])):
                    return start + i, road[i:]
        cut = 0
        for pm in _POI_CUT_RE.finditer(road):
            if pm.end() < len(road):
                tail = road[pm.end():]
                # 剩余部分（去掉路名后缀）至少 2 个字才切
                core = re.sub(rf"(?:{_ROAD_SUFFIX})(?:[东西南北中]段|\d+段)?(?:辅路)?$", "", tail)
                if len(core) >= 2:
                    cut = pm.end()
        return start + cut, road[cut:]

    def _parse_detail(self, raw: str, norm: str, chain: AdminChain | None, rest: str) -> ParsedAddress:
        p = ParsedAddress(raw=raw, normalized=norm, chain=chain)
        s = normalize_numbers(rest)
        p.detail = s

        s = self._parse_relation(p, s)
        m = _ZONE_HEAD_RE.match(s)
        if m:
            p.zone = m.group()
            p.extra.append(p.zone)
            s = s[m.end():]

        # 1. 乡镇街道（若行政区链里已有则跳过）
        m = _TOWN_RE.match(s)
        if m and (chain is None or chain.get(LEVEL_TOWN) is None):
            town = self._resolve_town(chain, m.group("town"))
            if town is not None:
                chain.levels[LEVEL_TOWN] = town
            else:
                p.town_name = m.group("town")
            s = s[m.end():]

        # 2. 社区 / 村
        m = _COMMUNITY_RE.match(s)
        if m and self._accept_community(p, chain, m.group("community"), s[m.end():]):
            p.community = m.group("community")
            s = s[m.end():]

        # 3. 楼栋单元室（从尾部剥离）
        s = self._parse_tail(p, s)

        # 4. 道路 + 门牌
        m = self._find_road(p, s)
        pre = ""
        if m:
            rstart, road = self._split_road(s, m)
            pre = s[:rstart]
            p.road = road
            s = s[m.end():]
            cm = _CROSS_RE.match(s)
            if cm:
                p.cross_road = cm.group("road2")
                p.extra.append("与" + cm.group("road2") + "交叉口")
                s = s[cm.end():]
            nm = _NO_RE.match(s)
            if nm and (nm.group("lane") or nm.group("no")):
                if nm.group("lane"):
                    p.road_no = nm.group("lane") + "弄"
                    if nm.group("no") and not p.building:
                        p.building = nm.group("no") + "号"
                else:
                    p.road_no = nm.group("no") + nm.group("nosuf")
                s = s[nm.end():]
            elif _BARE_NO_RE.match(s):
                p.road_no = s + "号"
                s = ""
        else:
            nm = _NO_ONLY_RE.match(s)
            if nm:  # 村里的“15 号”这类没有路名的门牌
                p.road_no = s
                s = ""

        # 5. POI：道路之后的剩余文本；道路之前的片区名作为备选
        poi = s.strip("-的")
        gm = _GATE_RE.search(poi)
        if gm and gm.start() >= 2:
            p.extra.append(gm.group())
            poi = poi[: gm.start()]
        pre = pre.strip("-的")
        if poi:
            p.poi = poi
            if pre:
                p.extra.append(pre)
        elif pre:
            p.poi = pre
        return p

    @staticmethod
    def _parse_relation(p: ParsedAddress, s: str) -> str:
        """剥离方位描述，结构化后放进 p.relation（原文同时留在 extra 里）。"""
        m = _ANCHOR_TARGET_RE.match(s)
        if m and not re.search(rf"(?:{_ROAD_SUFFIX})$", m.group("target")):
            rel = m.group("rel")
            kind = "opposite" if "对" in rel else ("at" if rel in ("楼下", "里面", "里") else "near")
            p.relation = {"type": kind, "text": rel}
            p.near_target = m.group("target")
            p.extra.append(rel + "的" + m.group("target"))
            s = m.group("anchor")
        for _ in range(3):
            m = _OFFSET_RE.search(s)
            if m and m.start() >= 2:
                dist = float(m.group(2)) * (1000 if m.group(3) in ("公里", "千米", "KM") else 1)
                p.relation = {"type": "offset", "bearing": _BEARING[m.group(1)], "distance_m": dist, "text": m.group()}
                p.extra.insert(0, m.group())
                s = s[: m.start()]
                continue
            for kind, rx in _RELATION_RES:
                m = rx.search(s)
                if m and m.start() >= 2:
                    if p.relation is None:
                        p.relation = {"type": kind, "text": m.group()}
                    p.extra.insert(0, m.group())
                    s = s[: m.start()]
                    break
            else:
                break
        return s

    @staticmethod
    def _accept_community(p: ParsedAddress, chain: AdminChain | None, name: str, after: str) -> bool:
        if re.search(rf"(?:{_ROAD_SUFFIX})|\d+号", name):
            return False
        if not re.search(r"村(?:\d+组)?$", name):
            return True  # 社区/居委会/村委会/嘎查
        # 城区里的“XX村”多是地名（中关村、西二旗村），只有乡镇或县域上下文才当行政村
        has_town = p.town_name is not None or (chain is not None and chain.get(LEVEL_TOWN) is not None)
        district = chain.get(LEVEL_DISTRICT) if chain else None
        rural = district is not None and district.name.endswith(("县", "旗"))
        return has_town or rural or not after or after[0].isdigit()

    def _find_road(self, p: ParsedAddress, s: str) -> re.Match[str] | None:
        pos = 0
        while pos < len(s):
            m = _ROAD_RE.search(s, pos)
            if m is None:
                return None
            road = m.group("road")
            if road.endswith("街道") or road.endswith("街道办事处"):
                # 夹在中间的“XX街道”是乡镇级，不是路
                if p.town_name is None and (p.chain is None or p.chain.get(LEVEL_TOWN) is None):
                    p.town_name = road
                pos = m.end()
                continue
            return m
        return None

    def _parse_tail(self, p: ParsedAddress, s: str) -> str:
        m = _DASH_TAIL_RE.search(s)
        if m and m.start() > 0:
            p.building, p.unit, p.room = m.group("b") + "号楼", m.group("u") + "单元", m.group("r") + "室"
            return s[: m.start()].rstrip("-")
        m = _TAIL_RE.search(s)
        if m and m.start() < len(s):
            head = s[: m.start()]
            room = m.group("room")
            # 只有一个裸数字时，它更可能是门牌（“XX路100”），留给道路解析
            only_room = room and not any(m.group(k) for k in ("building", "unit", "floor"))
            if only_room and (not head or re.search(rf"(?:{_ROAD_SUFFIX})$", head) or room.isdigit() and len(room) < 3):
                return s
            if m.group("building"):
                b = m.group("building")
                p.building = b[:-1] + "号楼" if b.endswith("号") else b
            p.unit = m.group("unit")
            p.floor = m.group("floor")
            if room:
                p.room = room
            return head.rstrip("-")
        m = _DASH2_TAIL_RE.search(s)
        if m and m.start() > 0 and not re.search(rf"(?:{_ROAD_SUFFIX})$", s[: m.start()]):
            p.building, p.room = m.group("b") + "号楼", m.group("r") + "室"
            return s[: m.start()].rstrip("-")
        return s
