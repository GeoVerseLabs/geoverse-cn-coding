"""正向地理编码：地址 → 坐标。

对解析出的每种行政区解释（通常 1 个，同名区县时 2~3 个）生成候选：
历史确认结果 → 门牌精确 → 门牌插值 / 交叉口 → POI → 道路 → 乡镇/区县/城市/省中心点，
统一打分后取最高者；置信度不足时走兜底服务（天地图等），并把兜底结果记入待审核日志。

口语化、非标准输入的处理（与 colloquial.py、parser.py 配合）：
- POI 名称比对时生成查询变体（去掉“南广场”“A口”等子位置）和名称变体（去掉用户已写出的城市前缀、
  数据别名、建库生成的简称），按序省略的写法（腾讯大厦 → 腾讯滨海大厦）也能匹配；
- “X 对面的 Y”先定位 X，再在 X 周边 2 km 找 Y；“往东 500 米”按方位距离位移；
- 名称只对上一部分（深圳湾一号 / 深圳湾）时结果照给，但限制在“需确认”，开头就不同的视为另一个地方；
- 同名的地点、道路、门牌、交叉口分布在多处，又没有写明区县或位置时，降低置信度并返回备选；
- 开发区（苏州工业园区）与正式区县重叠，数据多按正式区县编码，所以在整个城市里找，再看是否落在开发区范围内；
- 每个结果带 signals，说明置信度从哪里来（纠错、繁体、去掉的口语、相似度、备选数）。
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import shapely
from shapely import STRtree

from .admin import (
    LEVEL_CITY,
    LEVEL_DISTRICT,
    LEVEL_PROVINCE,
    LEVEL_TOWN,
    AdminChain,
    AdminIndex,
    is_zone,
    native_code,
    short_names,
)
from .boundary import BoundaryIndex
from .cache import LRUCache
from .colloquial import is_generic
from .geo import destination, haversine
from .normalize import normalize_numbers
from .parser import AddressParser, ParsedAddress, join_parts
from .store import Place, Store
from .tokenizer import DIFFERENT, SAME, match_expr, name_agreement, name_similarity

log = logging.getLogger(__name__)

# 精度等级，越靠前越精细
PRECISION_RANK = {"door": 0, "interpolated": 1, "intersection": 1, "poi": 2, "road": 3, "community": 4, "town": 5,
                  "district": 6, "city": 7, "province": 8, "none": 9}
_REQUESTED_RANK = {"building": 0, "door": 0, "intersection": 1, "poi": 2, "road": 3, "community": 4, "town": 5,
                   "district": 6, "city": 7, "province": 8, "none": 9}
_ADMIN_PRECISION = {LEVEL_TOWN: "town", LEVEL_DISTRICT: "district", LEVEL_CITY: "city", LEVEL_PROVINCE: "province"}
_NO_CORE = re.compile(r"(号院|号|弄)$")
# POI 的子位置：车站广场、出入口、方位门/区（“火车站南广场出口”→“火车站”）；单独的“广场”不去掉（万达广场）
_SUBLOC_RE = re.compile(r"(?:[东西南北](?:广场|门|区|侧|口|楼)|出口|入口|进站口|出站口|停车场|地下车库|候车室|售票处"
                        r"|[A-Z]\d*口|\d+号口|[A-Z]\d*出口)$")
# 具名的门（故宫东华门、颐和园北宫门）：可能不在同一侧，折扣大一些；排除“厦门”这类地名
_GATE_NAME_RE = re.compile(r"(?!厦门|澳门|江门|荆门|海门|天门)[\u4e00-\u9fff]{1,2}门$")
_TOWN_SUFFIX = re.compile(r"(?:街道办事处|地区办事处|街道|地区|镇|乡)$")
_CN_NUM = re.compile(r"[一二三四五六七八九十]")
_CONTEXT_RADIUS = 2000  # 名称前多写的片区名（车公庙天安数码城），附近这么远以内确有同名地点才算印证（米）
_SAME_PLACE = 2000  # 同名结果相距这么远以上，视为不同的地方（米）
_ZONE_MARGIN = 0.02  # 开发区边界画得不准，外扩约 2 公里（度）
_FAR_TOWN = 10000  # 离所写乡镇的中心超过这么远，又在别的乡镇，视为矛盾（米）。真实数据里 98% 的地点离自己的乡镇中心更近
# 互为备选的精度：同名的地点、同名同号的门牌、同名的道路、同名道路的交叉口
_RIVALS = {"poi": ("poi", "door", "community"), "community": ("poi", "door", "community"),
           "door": ("door", "interpolated", "poi"), "interpolated": ("door", "interpolated"),
           "intersection": ("intersection",), "road": ("road",)}
# 方位关系对置信度的影响与大致范围（米）
_RELATION_EFFECT = {"near": (0.92, 300), "opposite": (0.92, 100), "at": (1.0, 0)}


def query_variants(*texts: str) -> list[tuple[str, float]]:
    """各种查询写法及去掉子位置后的变体，附带折扣。"""
    out: dict[str, float] = {}
    for text in texts:
        out[text] = 1.0
        s = text
        for _ in range(2):
            m, factor = _SUBLOC_RE.search(s), 0.97
            if m is None and s is text:
                m, factor = _GATE_NAME_RE.search(s), 0.8
            if m is None or m.start() < 2:
                break
            s = s[: m.start()]
            out[s] = max(out.get(s, 0.0), factor)
    return list(out.items())


def _connected(geoms: list, gap: float = 0.01) -> list[list[int]]:
    """相距 gap 度（约 1 公里）以内的归为一组，返回各组的下标。"""
    root = list(range(len(geoms)))

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    if len(geoms) > 1:
        for i, j in STRtree(geoms).query(geoms, predicate="dwithin", distance=gap).T:
            root[find(int(i))] = find(int(j))
    groups: dict[int, list[int]] = {}
    for i in range(len(geoms)):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _no_core(no: str | None) -> str | None:
    return _NO_CORE.sub("", no) if no else None


@dataclass
class Candidate:
    lng: float
    lat: float
    precision: str
    score: float
    parsed: ParsedAddress
    place: Place | None = None
    source: str = "local"
    detail: dict = field(default_factory=dict)
    partial: str | None = None  # 名称只对上一部分：查询在匹配到的名称之前多写的内容（可能是空串）


class Geocoder:
    def __init__(self, store: Store, admin: AdminIndex, parser: AddressParser, fallback=None,
                 cache_size: int = 20000, min_confidence: float = 0.6, review_log: str | None = None,
                 boundaries: BoundaryIndex | None = None):
        self.store, self.admin, self.parser, self.boundaries = store, admin, parser, boundaries
        self.fallback = fallback
        self.min_confidence = min_confidence
        self.cache = LRUCache(cache_size)
        self.review_log = review_log
        self._review_lock = threading.Lock()
        self.common = store.common_tokens()
        self._forms: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}

    # ------------------------------------------------------------------ 入口
    def geocode(self, address: str, city: str | None = None, focus: tuple[float, float] | None = None,
                limit: int = 1, use_fallback: bool = True) -> dict:
        key = (address, city, focus and (round(focus[0], 3), round(focus[1], 3)), limit, use_fallback)
        gen = self.cache.generation
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        res = self._geocode(address, city, focus, limit, use_fallback)
        self.cache.put(key, res, gen)
        return res

    def _geocode(self, address, city, focus, limit, use_fallback) -> dict:
        parsed = self.parser.parse(address, city=city, alternatives=4)
        interps = [parsed] + parsed.alternatives
        cands: list[Candidate] = []
        mem = self._memory(parsed)
        if mem is not None:
            cands.append(mem)
        own = 0.2  # 首选解释的行政区中心点得分
        for i, p in enumerate(interps):
            for c in self._candidates(p, focus):
                center = c.precision in _ADMIN_PRECISION.values() and c.place is None
                if i == 0:
                    own = c.score if center else own
                else:
                    # 非首选解释略降权，只有数据明显更匹配时才翻盘；只有行政区中心点的不能翻盘
                    c.score = (min(c.score, own) if center else c.score) - 0.05
                cands.append(c)
        if not any(PRECISION_RANK[c.precision] <= PRECISION_RANK["community"] for c in cands):
            name = self.parser.parse_as_name(parsed, city)
            for c in self._poi(name, name.poi, name.region_code, focus) if name else []:
                c.score -= 0.05
                cands.append(c)
        # 精确候选都没有时，才做代价更高的模糊路名检索
        if not any(PRECISION_RANK[c.precision] <= PRECISION_RANK["road"] for c in cands):
            for i, p in enumerate(interps):
                if p.road:
                    cands.extend(self._road_fuzzy(p, p.region_code, penalty=0.05 if i else 0.0))
        cands.sort(key=lambda c: c.score, reverse=True)
        cands = self._dedupe(cands)
        if parsed.near_target and cands:
            cands = self._near_target(parsed, cands) + cands

        requested = parsed.target_level
        competitors = self._competitors(cands, parsed, focus)
        results = [self._result(c, requested, admin_ambiguous=len(interps) > 1,
                                competitors=competitors if i == 0 else [])
                   for i, c in enumerate(cands[:max(limit, 1)])]
        best = results[0] if results else None

        if use_fallback and self.fallback is not None and (best is None or best["confidence"] < self.min_confidence) \
                and _REQUESTED_RANK[requested] < PRECISION_RANK.get(best["precision"] if best else "none", 9):
            fb = self._fallback(address, parsed)
            if fb is not None:
                results.insert(0, fb)
                results = results[:max(limit, 1)]

        return {
            "status": "ok" if results else "not_found",
            "query": address,
            "parsed": parsed.to_dict(),
            "results": results,
        }

    # -------------------------------------------------------------- 候选生成
    def _candidates(self, p: ParsedAddress, focus) -> list[Candidate]:
        out: list[Candidate] = []
        zone = p.region_code if is_zone(p.region_code) else None
        region = zone[:4] if zone else p.region_code
        if p.road and p.cross_road:
            out.extend(self._intersection(p, region, focus))
        if p.road and p.road_no_num is not None:
            out.extend(self._door(p, region, focus))
        if p.poi:
            out.extend(self._poi(p, p.poi, region, focus))
        if p.road:
            out.extend(self._road(p, region, focus))
        if not p.poi and not p.road and p.community:
            out.extend(self._poi(p, p.community, region, focus, precision="community", base=0.75))
        if not p.poi and not p.road and not p.community and p.town_name and p.town is None:
            out.extend(self._poi(p, p.town_name, region, focus, precision="town", base=0.6))
        if zone:
            out = [c for c in out if self._in_zone(zone, c)]
        adm = self._admin_centroid(p)
        if adm is not None:
            out.append(adm)
        return out

    def _in_zone(self, zone: str, c: Candidate) -> bool:
        """候选是否在开发区里。没有开发区的边界时无法判断，留给后面按同名歧义处理。"""
        if c.place is not None and (c.place.adcode or "").startswith(zone):
            c.score += 0.02
            return True
        off = self.boundaries.distance(zone, c.lng, c.lat) if self.boundaries else None
        return off is None or off <= _ZONE_MARGIN

    @staticmethod
    def _focus_bonus(focus, lng: float, lat: float) -> float:
        return 0.08 * math.exp(-haversine(focus[0], focus[1], lng, lat) / 20000) if focus is not None else 0.0

    def _door(self, p: ParsedAddress, region: str | None, focus) -> list[Candidate]:
        """门牌。同名道路可能在好几个区县（各地都有的“人民路 100 号”），每个区县各算一个候选。"""
        rows: dict[str | None, list[Place]] = {}
        for r in self.store.by_road(p.road, region):
            if r.road_no_num is not None:
                rows.setdefault(r.district_code, []).append(r)
        out = [c for g in rows.values() for c in self._door_among(p, g)]
        if not out and len(rows) > 1:  # 目标两侧的门牌分属相邻的两个区县
            out = self._door_among(p, [r for g in rows.values() for r in g])
        # 还写了地点名称的（人民路 100 号常熟药房），以名称对得上的那个区县为准
        named = [c for c in out if p.poi and c.place and any(name_similarity(p.poi, n) >= 0.5 for n in c.place.names)]
        for c in out:
            c.score += self._focus_bonus(focus, c.lng, c.lat) - (0.1 if named and c not in named else 0)
        return out

    def _door_among(self, p: ParsedAddress, rows: list[Place]) -> list[Candidate]:
        target, core = p.road_no_num, _no_core(p.road_no)
        exact = [r for r in rows if _no_core(r.road_no) == core]
        if exact:
            # 同一门牌下有多个要素时，优先名称与 POI 一致的，其次纯门牌点
            def key(r: Place) -> float:
                s = max((name_similarity(p.poi, n) for n in r.names), default=0.0) if p.poi else 0.0
                return s + (0.05 if r.kind == "address" else 0) + self._town_bonus(p, r)

            r = max(exact, key=key)
            return [Candidate(r.lng, r.lat, "door", 0.98 + self._town_bonus(p, r), p, r)]

        # 门牌插值：同侧（同奇偶）优先，取目标两侧最近的已知门牌按号码线性插值
        same = [r for r in rows if r.road_no_num % 2 == target % 2] or rows
        lower = max((r for r in same if r.road_no_num < target), key=lambda r: r.road_no_num, default=None)
        upper = min((r for r in same if r.road_no_num > target), key=lambda r: r.road_no_num, default=None)
        if lower is not None and upper is not None:
            span = upper.road_no_num - lower.road_no_num
            if haversine(lower.lng, lower.lat, upper.lng, upper.lat) > 3000:
                return []
            t = (target - lower.road_no_num) / span
            lng = lower.lng + (upper.lng - lower.lng) * t
            lat = lower.lat + (upper.lat - lower.lat) * t
            score = 0.86 - 0.1 * min(1.0, span / 100)
            return [Candidate(lng, lat, "interpolated", score, p, None,
                              detail={"between": [lower.road_no, upper.road_no], "adcode": lower.adcode})]
        near = lower or upper
        if near is not None and abs(near.road_no_num - target) <= 10:
            return [Candidate(near.lng, near.lat, "interpolated", 0.7, p, None,
                              detail={"nearest": near.road_no, "adcode": near.adcode})]
        return []

    def _poi(self, p: ParsedAddress, text: str, region: str | None, focus, precision: str = "poi",
             base: float = 0.85) -> list[Candidate]:
        texts = [text]
        if p.whole_name and p.whole_name != text:
            texts.append(p.whole_name)
        wanted = ["|".join(reversed(texts))]
        if p.whole_name and p.whole_name.startswith(text):
            # “工体北门”放在一起查，几十个“某某北门公交站”会把只对上“工体”的体育场挤出前 40，去掉子位置再查一次
            wanted.append(text)
        hits: dict[int, Place] = {}
        for expr in filter(None, (match_expr(t, drop=self.common) for t in wanted)):
            for r, _bm25 in self.store.search(expr, region=region, limit=40):
                hits.setdefault(r.id, r)
        if not hits:
            return []
        if p.chain is not None and p.chain.matched and p.chain.end + len(text) <= len(p.normalized) + 2:
            # 行政区简称可能是 POI 名称的一部分（“上海中心大厦”被切成 上海 + 中心大厦，“深圳市民中心”被切成
            # 深圳市 + 民中心），把它接回去再比一次
            form = p.chain.matched[-1].form
            texts.append(form + texts[-1])
            if form[-1] in "市区县":
                texts.append(form[-1] + texts[-2])
        names = self._name_matcher(texts, p)
        given = tuple(x for x in (p.road, p.community) if x)
        out = []
        for r in hits.values():
            if r.kind == "road" or not r.name:
                continue
            sim, how, partial = names(r)
            if sim < 0.5:
                continue
            score = base * sim
            if sim > 0.9 and any(n.startswith(given) for n in r.names):
                score += 0.03  # 名称里就带着写明的路名（长安路红旗小区），比只有后半截相同的（别处的红旗小区）可信
            if p.road and r.road == p.road:
                score += 0.05
                if p.road_no and _no_core(r.road_no) == _no_core(p.road_no):
                    score += 0.08
            score += self._town_bonus(p, r) + min(0.03, max(r.weight, 0) * 0.003) + self._focus_bonus(focus, r.lng, r.lat)
            out.append(Candidate(r.lng, r.lat, precision, score, p, r,
                                 detail={"similarity": round(sim, 3), "matched_by": how}, partial=partial))
        return out

    def _region_forms(self, code: str | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """要素所在行政区的名称及简称，长的在前：(省市区县, 连同乡镇)。"""
        if not code:
            return (), ()
        out = self._forms.get(code)
        if out is None:
            upper, town = set(), set()
            for level, a in self.admin.lineage(code).items():
                if level == LEVEL_TOWN:
                    town = {a.name, _TOWN_SUFFIX.sub("", a.name)}
                else:
                    upper.update((a.name, *short_names(a.name, level)))
            sets = ({f for f in forms if len(f) >= 2} for forms in (upper, upper | town))
            out = self._forms[code] = tuple(tuple(sorted(x, key=len, reverse=True)) for x in sets)
        return out

    def _name_matcher(self, texts: list[str], p: ParsedAddress) -> Callable[[Place], tuple[float, str, str | None]]:
        """返回比对函数：要素 → (相似度, 命中方式, 名称只对上一部分时查询在它前面多写的内容)。

        在“查询写法 × 名称写法”里取相似度最高的一对。查询写法：去掉子位置、去掉候选所在行政区（粤海科技大厦 → 科技大厦）；
        名称写法：名称、数据别名、生成的简称、改写中文数字（二期 → 2期）、去掉开头的行政区或用户已写出的路名。
        去掉后只剩类别词的不用。最后一项为 None 表示名称可信；开头就对不上的相似度打 6 折。
        """
        qvars = query_variants(*texts)
        given = tuple(x for x in (p.road, p.community, p.town_name) if x)
        zone = (p.zone,) if p.zone else ()
        by_region: dict[str | None, list[tuple[str, float]]] = {}

        def queries(code: str | None, regions: tuple[str, ...]) -> list[tuple[str, float]]:
            if code not in by_region:
                local = [(q[len(f):], qf * 0.97) for q, qf in qvars for f in regions
                         if q.startswith(f) and len(q) - len(f) >= 3 and not is_generic(q[len(f):])]
                by_region[code] = qvars + [(q, qf) for q, qf in dict(local).items() if q not in texts]
            return by_region[code]

        def match(r: Place) -> tuple[float, str, str | None]:
            upper, regions = self._region_forms(r.adcode)
            names: list[tuple[str, float, str]] = []
            for i, n in enumerate(r.names):
                kind = "name" if i == 0 else "alias"
                names.append((n, 1.0, kind))
                if _CN_NUM.search(n):
                    names.append((normalize_numbers(n), 1.0, kind))
                for pre in upper + given:
                    if n.startswith(pre) and len(n) - len(pre) >= 3 and not is_generic(n[len(pre):]):
                        names.append((n[len(pre):], 0.97, "name_without_city"))
            names.extend((a, 0.9, "abbreviation") for a in r.abbrs)
            best, how, q, n = 0.0, "name", "", ""
            for text, qf in queries(r.adcode, regions):
                for name, nf, kind in names:
                    s = name_similarity(text, name) * qf * nf
                    if s > best:
                        best, how, q, n = s, kind if text in texts else kind + "+sublocation", text, name
            if best < 0.5 or q.upper() == n.upper():
                return best, how, None
            same = name_agreement(q, n, zone + regions)
            if same == DIFFERENT:
                best *= 0.6
            return best, how, None if same == SAME else q[: max(q.upper().find(n.upper()), 0)]

        return match

    def _intersection(self, p: ParsedAddress, region: str | None, focus) -> list[Candidate]:
        """“A 路与 B 路交叉口”：两条道路几何求交；没有相交但相距 150 m 内时取最近点中点。

        没写城市时各地都可能有同名的两条路，相距较远的交点各算一个候选。
        """
        a = [r for r in self.store.roads_named(p.road, region) if r.geom]
        b = [r for r in self.store.roads_named(p.cross_road, region) if r.geom]
        if not a or not b:
            return []
        ga, gb = (shapely.from_wkb([r.geom for r in rows]) for rows in (a, b))
        tree = STRtree(gb)
        found = []  # (坐标, 间隙, 道路 A 的要素)
        for i, j in tree.query(ga, predicate="intersects").T:
            x, y = shapely.get_coordinates(shapely.intersection(ga[i], gb[j]))[0]
            found.append((float(x), float(y), 0.0, a[i]))
        if not found:
            for i, j in tree.query(ga, predicate="dwithin", distance=0.002).T:
                (x1, y1), (x2, y2) = shapely.get_coordinates(shapely.shortest_line(ga[i], gb[j]))
                gap = haversine(x1, y1, x2, y2)
                if gap <= 150:
                    found.append((float(x1 + x2) / 2, float(y1 + y2) / 2, gap, a[i]))
        out: list[Candidate] = []
        for x, y, gap, road in sorted(found, key=lambda f: f[2]):
            if any(haversine(x, y, c.lng, c.lat) <= _SAME_PLACE for c in out):
                continue
            detail = {"roads": [p.road, p.cross_road], **({"gap_m": round(gap, 1)} if gap else {})}
            score = (0.85 if gap else 0.95) + self._town_bonus(p, road) + self._focus_bonus(focus, x, y)
            out.append(Candidate(x, y, "intersection", score, p, road, detail=detail))
        return out

    def _near_target(self, p: ParsedAddress, anchors: list[Candidate]) -> list[Candidate]:
        """“X 对面的 Y”：以 X 的最佳候选为参照，在 2 km 内找名称匹配 Y 的 POI，越近越优先。"""
        anchor = anchors[0]
        if anchor.place is None and anchor.precision in _ADMIN_PRECISION.values():
            return []
        expr = match_expr(p.near_target, drop=self.common)
        if not expr:
            return []
        out = []
        names = self._name_matcher([p.near_target], p)
        for r, _ in self.store.search(expr, region=p.region_code, limit=60):
            if r.kind == "road" or not r.name or (anchor.place is not None and r.id == anchor.place.id):
                continue
            d = haversine(anchor.lng, anchor.lat, r.lng, r.lat)
            if d > 2000:
                continue
            sim, how, _ = names(r)
            if sim < 0.5:
                continue
            score = 0.85 * sim + 0.1 * math.exp(-d / 500)
            anchor_name = anchor.place.name if anchor.place is not None else p.poi
            out.append(Candidate(r.lng, r.lat, "poi", score, p, r,
                                 detail={"similarity": round(sim, 3), "matched_by": how,
                                         "anchor": anchor_name, "distance_to_anchor_m": round(d)}))
        out.sort(key=lambda c: c.score, reverse=True)
        return out[:3]

    def _memory(self, p: ParsedAddress) -> Candidate | None:
        """历史确认结果：同一写法被多次确认过的坐标，离散度越小、次数越多越可信。"""
        row = self.store.memory(p.memory_keys())
        if not row:
            return None
        lng, lat, n, spread, adcode, key = row
        if spread > 300:
            return None
        prec = "door" if spread <= 30 else ("poi" if spread <= 150 else "road")
        score = min(0.99, 0.88 + 0.05 * math.log10(max(n, 1) + 1) - spread / 3000)
        return Candidate(lng, lat, prec, score, p, None, source="memory",
                         detail={"confirmations": n, "spread_m": spread, "adcode": adcode, "key": key})

    def _competitors(self, cands: list[Candidate], p: ParsedAddress, focus) -> list[Candidate]:
        """分数接近、相距 2 km 以上的其他同类结果：无法判断是哪一个，视为同名歧义。

        给了位置（focus）就按远近选，不算歧义；写了区县的，只有名称、道路、门牌同样匹配的才算。
        """
        if not cands or cands[0].source != "local" or focus is not None:
            return []
        best = cands[0]
        zone = p.region_code if is_zone(p.region_code) else None
        known = p.district is not None and not (zone and self._zone_unknown(zone))
        out = []
        for c in cands[1:]:
            if c.score < best.score - (0.015 if known else 0.06):
                break
            if c.precision not in _RIVALS.get(best.precision, ()) or c.source != "local":
                continue
            if c.partial is not None and best.detail.get("similarity", 1.0) >= 1.0:
                continue  # 名称完全一致的不受只对上一部分的影响；本身也只是相似时，别的相似名称同样可能
            if p.road and best.place is not None and best.place.road == p.road and \
                    (c.place is None or c.place.road != p.road):
                continue  # 地址里写了路名，只有最佳结果在这条路上
            if haversine(best.lng, best.lat, c.lng, c.lat) > _SAME_PLACE:
                out.append(c)
        return out[:3]

    def _zone_unknown(self, zone: str) -> bool:
        return self.boundaries is None or self.boundaries.distance(zone, 0, 0) is None

    def _road(self, p: ParsedAddress, region: str | None, focus) -> list[Candidate]:
        """道路取中间位置。同名道路不相连、又隔得远的，各算一个候选，长的在前。"""
        roads = self.store.roads_named(p.road, region)
        if roads:
            geoms = [shapely.from_wkb(r.geom) if r.geom else shapely.Point(r.lng, r.lat) for r in roads]
            out = []
            for group in _connected(geoms):
                length = sum(geoms[i].length for i in group)
                r = roads[max(group, key=lambda i: geoms[i].length)]  # 跨区县的路在每个区县各有一条，取最长的
                score = 0.66 + self._town_bonus(p, r) + self._focus_bonus(focus, r.lng, r.lat)
                out.append((score, length, Candidate(r.lng, r.lat, "road", score, p, r)))
            out.sort(key=lambda o: (-o[0], -o[1]))
            return [c for _, _, c in out[:4]]
        pts = self.store.by_road(p.road, region)
        if pts:
            pts.sort(key=lambda r: (r.road_no_num or 0))
            mid = pts[len(pts) // 2]
            return [Candidate(mid.lng, mid.lat, "road", 0.6, p, None, detail={"from": "address_points"})]
        return []

    def _road_fuzzy(self, p: ParsedAddress, region: str | None, penalty: float = 0.0) -> list[Candidate]:
        """路名写法不一致（“中关村大街” vs “中关村南大街”）时模糊找道路，只在区域内查。"""
        if region is None:
            return []
        expr = match_expr(p.road, drop=self.common)
        out = []
        for r, _ in self.store.search(expr, region=region, limit=20) if expr else []:
            if r.kind != "road":
                continue
            sim = name_similarity(p.road, r.name or "")
            if sim >= 0.75:
                out.append(Candidate(r.lng, r.lat, "road", 0.55 * sim - penalty, p, r,
                                     detail={"similarity": round(sim, 3)}))
        return out

    def _admin_centroid(self, p: ParsedAddress) -> Candidate | None:
        if p.chain is None:
            return None
        for level in (LEVEL_TOWN, LEVEL_DISTRICT, LEVEL_CITY, LEVEL_PROVINCE):
            a = p.chain.get(level)
            if a is not None and a.lng is not None:
                base = {LEVEL_TOWN: 0.5, LEVEL_DISTRICT: 0.42, LEVEL_CITY: 0.32, LEVEL_PROVINCE: 0.22}[level]
                return Candidate(a.lng, a.lat, _ADMIN_PRECISION[level], base, p, None, detail={"adcode": a.adcode})
        return None

    @staticmethod
    def _town_bonus(p: ParsedAddress, r: Place) -> float:
        """写明了乡镇街道的：就在其中的加一点分；在别的乡镇而且离得很远的，多半只是重名，降到需要确认。

        离得近的不扣分，乡镇街道常有写错和调整；道路会跨好几个乡镇，也不扣。
        """
        t = p.town
        if t is None or not r.adcode:
            return 0.0
        if r.adcode.startswith(t.code):
            return 0.02
        elsewhere = r.kind != "road" and len(r.adcode) > 6 and t.lng is not None
        return -0.4 if elsewhere and haversine(t.lng, t.lat, r.lng, r.lat) > _FAR_TOWN else 0.0

    @staticmethod
    def _dedupe(cands: list[Candidate]) -> list[Candidate]:
        """同一要素的多个候选合并：保留最高分，精度取其中最细的（门牌命中的 POI 记为门牌级）。"""
        out: list[Candidate] = []
        index: dict[tuple, int] = {}
        for c in cands:
            k = (c.place.id if c.place else None, round(c.lng, 5), round(c.lat, 5))
            if k in index:
                kept = out[index[k]]
                if PRECISION_RANK[c.precision] < PRECISION_RANK[kept.precision]:
                    kept.precision = c.precision
                continue
            index[k] = len(out)
            out.append(c)
        return out

    def _context_nearby(self, c: Candidate) -> bool:
        """名称前多写的内容（“车公庙”天安数码城）是不是候选附近的地名：是的话说明没有找错地方。"""
        if len(c.partial or "") < 2:
            return False
        expr = match_expr(c.partial, drop=self.common)
        hits = self.store.search(expr, region=c.parsed.region_code, limit=40) if expr else []
        return any(r.name and r.name.startswith(c.partial) and haversine(r.lng, r.lat, c.lng, c.lat) <= _CONTEXT_RADIUS
                   for r, _ in hits)

    # ------------------------------------------------------------------ 结果
    def _located(self, c: Candidate) -> tuple[dict, dict, str | None, bool]:
        """(地址各部分, 各级编码, 命中数据的区划编码, 行政区是否由数据补全)。

        命中要素带有更细的区划编码时，用它补全、校正行政区（“望京SOHO” → 北京市朝阳区）。
        """
        p = c.parsed
        chain_levels = dict(p.chain.levels) if p.chain else {}
        data_code = c.place.adcode if c.place is not None else \
            c.detail.get("adcode") if c.source == "memory" or c.precision == "interpolated" else None
        from_data = False
        if data_code and (p.region_code is None or data_code.startswith(p.region_code)):
            from_data = p.district is None
            chain_levels = self.admin.lineage(data_code)
        comps, adcodes = p.components(), p.adcodes()
        if chain_levels and (p.chain is None or chain_levels != p.chain.levels):
            view = replace(p, chain=AdminChain(levels=chain_levels, score=p.admin_score), alternatives=[])
            comps.update(view.admin_names())
            adcodes = view.adcodes()
        return comps, adcodes, data_code, from_data

    def _result(self, c: Candidate, requested: str, admin_ambiguous: bool,
                competitors: list[Candidate] | None = None) -> dict:
        p = c.parsed
        competitors = competitors or []
        comps, adcodes, data_code, admin_from_data = self._located(c)
        formatted = self._format(comps, c)
        conf = self._confidence(c, requested, admin_ambiguous)
        signals: dict = {}
        # 行政区纠错：命中数据落在纠正后的区县内，说明纠错被数据证实，不扣分
        if p.corrections:
            confirmed = data_code is not None and all(
                data_code.startswith(native_code(x["adcode"])) for x in p.corrections)
            if not confirmed:
                conf *= 0.85 if any(x["weak"] for x in p.corrections) else 0.95
            signals["corrections"] = p.corrections
        if competitors:
            # 多地同名、无法判断是哪一个：降到“需确认”区间，并在 alternatives 里给出备选
            conf = min(conf * 0.7, 0.55)
            signals["competitors"] = len(competitors)
        lng, lat = c.lng, c.lat
        relation = None
        if p.relation and c.source == "local" and not c.detail.get("anchor"):
            relation = dict(p.relation)
            relation["anchor"] = c.place.name if c.place is not None and c.place.name else formatted
            if p.relation["type"] == "offset":
                lng, lat = destination(c.lng, c.lat, p.relation["bearing"], p.relation["distance_m"])
                relation["anchor_location"] = {"lng": round(c.lng, 7), "lat": round(c.lat, 7)}
                conf *= 0.9 if p.relation["distance_m"] <= 1000 else 0.8
            else:
                factor, radius = _RELATION_EFFECT[p.relation["type"]]
                conf *= factor
                if radius:
                    relation["radius_m"] = radius
        elif c.detail.get("anchor"):
            relation = {"type": p.relation["type"] if p.relation else "near", "anchor": c.detail["anchor"],
                        "distance_to_anchor_m": c.detail.get("distance_to_anchor_m")}
        if c.partial is not None and not self._context_nearby(c):
            conf = min(conf, 0.55)  # 名称只对上一部分，可能是另一个地方
            signals["partial_match"] = True
        if p.near_target and not c.detail.get("anchor") and c.source == "local":
            conf = min(conf, 0.55)  # 只找到了参照物，没找到要找的地方
            signals["target_not_found"] = p.near_target
        for k, v in (("traditional", p.traditional), ("removed", p.removed), ("admin_from_data", admin_from_data),
                     ("similarity", c.detail.get("similarity")), ("matched_by", c.detail.get("matched_by"))):
            if v:
                signals[k] = v
        matched = None
        if c.place is not None:
            matched = {"id": c.place.id, "kind": c.place.kind, "name": c.place.name,
                       "road": c.place.road, "road_no": c.place.road_no, "address": c.place.address}
        out = {
            "location": {"lng": round(lng, 7), "lat": round(lat, 7)},
            "precision": c.precision,
            "confidence": round(max(0.0, min(1.0, conf)), 3),
            "source": c.source,
            "formatted_address": formatted,
            "components": comps,
            "adcode": adcodes,
            "matched": matched,
            "detail": c.detail or None,
            "signals": signals or None,
        }
        if relation:
            out["relation"] = relation
        if competitors:
            out["alternatives"] = [
                {"name": x.place.name if x.place else None, "location": {"lng": round(x.lng, 7), "lat": round(x.lat, 7)},
                 "adcode": x.place.adcode if x.place else x.detail.get("adcode"),
                 "address": (x.place.address if x.place else None) or self._format(self._located(x)[0], x)}
                for x in competitors]
        return out

    @staticmethod
    def _format(comps: dict, c: Candidate) -> str:
        parts: list[str] = []
        for k in ("province", "city", "district", "town"):
            v = comps.get(k)
            if v and (not parts or parts[-1] != v):
                parts.append(v)
        if c.precision == "intersection":
            parts.append(f"{comps.get('road') or ''}与{c.detail.get('roads', ['', ''])[1]}交叉口")
            return "".join(parts)
        if c.precision in ("door", "interpolated", "poi", "road", "community"):
            road, road_no = comps.get("road"), comps.get("road_no")
            if c.place is not None and c.place.kind != "road":
                road, road_no = road or c.place.road, road_no or c.place.road_no
            detail = (road or "") + (road_no or "")
            name = None
            if c.place is not None and c.place.name and c.place.kind != "road" and c.precision in ("poi", "door"):
                name = c.place.name
            elif comps.get("poi") and c.precision in ("door", "interpolated"):
                name = comps["poi"]
            if name:
                detail = name if road and name.startswith(road) and not road_no else detail + name
            if c.precision in ("door", "interpolated", "poi"):
                detail = join_parts([detail, comps.get("building"), comps.get("unit"), comps.get("floor"),
                                     comps.get("room")])
            parts.append(detail)
        return "".join(parts)

    @staticmethod
    def _confidence(c: Candidate, requested: str, ambiguous: bool) -> float:
        got = PRECISION_RANK[c.precision]
        want = _REQUESTED_RANK[requested]
        if c.source == "memory":
            return min(1.0, c.score + 0.05)  # 同一写法被确认过，精度以确认点为准
        if c.precision == "interpolated" and want == PRECISION_RANK["door"]:
            conf = c.score  # 门牌插值视为达到门牌级请求，分数本身已体现跨度
        elif got <= want:
            # 达到了请求的精度：行政区级结果本身就是正确答案
            conf = max(c.score, 0.9) if c.precision in _ADMIN_PRECISION.values() else min(1.0, c.score + 0.1)
        else:
            conf = min(c.score, 0.55 - 0.05 * (got - want - 1))
        if ambiguous and c.place is None:
            conf *= 0.85  # 同名区县未被数据消歧
        return round(max(0.0, min(1.0, conf)), 3)

    # ------------------------------------------------------------------ 兜底
    def _fallback(self, address: str, parsed: ParsedAddress) -> dict | None:
        try:
            r = self.fallback.geocode(address)
        except Exception as e:  # noqa: BLE001 兜底失败不影响主链路
            log.warning("fallback failed: %s", e)
            return None
        if r is None:
            return None
        comps = parsed.components()
        res = {
            "location": {"lng": round(r.lng, 7), "lat": round(r.lat, 7)},
            "precision": r.precision,
            "confidence": r.confidence,
            "source": r.source,
            "formatted_address": parsed.formatted(),
            "components": comps,
            "adcode": parsed.adcodes(),
            "matched": None,
            "detail": r.raw,
        }
        self._log_review(address, res)
        return res

    def _log_review(self, address: str, res: dict) -> None:
        """兜底结果写入待审核文件，人工确认后可作为 places 数据回流建库。"""
        if not self.review_log:
            return
        line = json.dumps({"address": address, "lng": res["location"]["lng"], "lat": res["location"]["lat"],
                           "precision": res["precision"], "source": res["source"],
                           "adcode": res["adcode"].get("district")}, ensure_ascii=False)
        with self._review_lock, open(self.review_log, "a", encoding="utf-8") as f:
            f.write(line + "\n")
