"""行政区划更新：把数据文件里的区划名录更新到民政部口径。

内置名录来自统计局（2023 版），与民政部名录有三类差别，不能按编码直接覆盖：

- 乡级编码错位：同一个编码在两份名录里常常是相邻的两个街道，所以按“所属区县 + 名称”对应；
- 统计局给开发区、管理区单独编了县级代码（苏州工业园区 320576），民政部没有。这些写法在地址里很常见，
  原样保留，同时按民政部名录在正式的区县下加上同名街道，两种写法都能解析；
- 民政部名录里找不到的乡级单位（刚撤并的，或开发区、农场等）也保留，旧地址仍能定位到原来的位置。

所以更新只会改名、改编码、新增；只有编码被别的乡镇占用，或所属区县已撤销时才移除旧条目，旧名成为上级的别名。
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from ..admin import ETHNIC_GROUPS, LEVEL_CITY, LEVEL_DISTRICT, LEVEL_TOWN, Admin, AdminIndex, native_code, short_names
from ..dataset import CodeMap, read_admins, register, town_key
from ..edit import EditError
from .http import Http, SourceError

URL = "https://raw.githubusercontent.com/nbsetsail/real-china-division/main/"
_ABOLISHED = re.compile(r"[（(].*撤.*[)）]")
_CODE_BY_LEVEL = {1: r"\d{2}", LEVEL_CITY: r"\d{4}", LEVEL_DISTRICT: r"\d{6}", LEVEL_TOWN: r"\d{9}"}  # 各级的原生编码


# ---------------------------------------------------------------------- 获取
def download(http: Http | None = None) -> tuple[list[dict], str]:
    """(名录, 版本)。每行 code（原生编码）、name、level；已撤销的区县另有 successor（并入的区县）。"""
    http = http or Http()

    def table(path: str) -> list[dict]:
        return list(csv.DictReader(io.StringIO(http.get(URL + path).decode("utf-8-sig"))))

    try:
        rows = [{"code": native_code(r["code"]), "name": r["name"].strip(), "level": int(r["level"])}
                for r in table("data/divisions.csv")]
        rows += [{"code": native_code(r["township_code"]), "name": r["township_name"].strip(), "level": LEVEL_TOWN}
                 for r in table("data/townships.csv") if not _ABOLISHED.search(r["township_name"])]
        codes = {r["code"] for r in rows}
        for r in table("data/change_events.csv"):
            if r["type"] == "撤销" and r["level"] == "3" and r["old_code"] and r["new_code"]:
                old, new = native_code(r["old_code"]), native_code(r["new_code"])
                if old not in codes and new in codes:
                    rows.append({"code": old, "name": r["old_name"].strip(), "level": LEVEL_DISTRICT, "successor": new})
    except (KeyError, ValueError) as e:
        raise SourceError(f"行政区划数据的格式变了，无法读取: {e}") from e
    if sum(r["level"] == LEVEL_TOWN for r in rows) < 30000:
        raise SourceError("行政区划数据不完整（乡级条目过少），没有使用")
    m = re.search(r"^## \[([\d.]+)\]\s*-\s*([\d-]+)", http.get(URL + "CHANGELOG.md").decode("utf-8"), re.M)
    return rows, f"{m.group(1)}（{m.group(2)}）" if m else "main"


# ---------------------------------------------------------------------- 对应
_KIND = re.compile(r"(?:街道|街|镇|乡|苏木|地区|区公所)$")
_ETHNIC = "|".join(e + "族" for e in ETHNIC_GROUPS) + "|蒙古|满族|回族"
_ETHNIC_TAIL = re.compile(rf"(?:{_ETHNIC})+$")
_ORIENT = set("东西南北中上下前后左右内外新老大小一二三四五六七八九十")
_RARE = re.compile(r"[^一-龥]")  # 两份名录对生僻字的写法不同，有的拆成两个字（𨟠 → 瞿阝）


def _key(name: str) -> str:
    """名称的比对形式：统一“办事处”、数字和重复后缀的写法，去掉括号里的说明。"""
    s = re.sub(r"^[（(][^）)]*[）)]", "", name).replace("廿", "二十").replace("卅", "三十")
    return town_key(re.sub(r"民族乡$", "族乡", re.sub(r"镇镇$", "镇", s)))


def _stem(name: str) -> str:
    """去掉“街道”“镇”“乡”：镇改街道后词干不变。"""
    return _KIND.sub("", _key(name)) or name


def _core(name: str, county: str) -> str:
    """只留专名：再去掉民族名称、误加的区县前缀和“办事处”（西街办事处街道 → 西街）。"""
    s = _ETHNIC_TAIL.sub("", _stem(name)) or _stem(name)
    i = s.rfind(county) + len(county) if county and county in s[:-1] else 0
    return re.sub(r"(?:街道)?办事处$", "", s[i:]) or s


def _within(a: str, b: str) -> bool:
    """短的一个按顺序包含在长的里（建南 ⊂ 建设南路）。"""
    a, b = sorted((a, b), key=len)
    it = iter(b)
    return all(ch in it for ch in a)


def _alike(a: str, b: str, same_code: bool) -> bool:
    """两个名称是不是同一个乡镇的不同写法。编码相同时放宽到差个别字（孙原镇 / 孙塬镇），方位、数字不同的不算。"""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if not same_code:
        return len(short) > 1 and len(long) - len(short) <= 3 and _within(a, b) and not (set(long) - set(short)) & _ORIENT
    if short in long or (len(long) - len(short) <= 3 and _within(a, b)):
        return True
    rare = _RARE.sub("", short) if _RARE.search(short) else None
    if rare and _within(rare, long):
        return True
    diff = [(x, y) for x, y in zip(a, b, strict=False) if x != y]
    return len(a) == len(b) > 1 and len(diff) <= (2 if len(a) > 4 else 1) and not any({x, y} <= _ORIENT for x, y in diff)


@dataclass
class Plan:
    """更新方案：新的区划名录、旧编码 → 新编码、要补的别名。"""

    admins: list[Admin]
    moved: dict[str, str] = field(default_factory=dict)  # 旧编码 → 新编码，只含有变化的
    aliases: list[tuple[str, str, str]] = field(default_factory=list)
    renamed: list[tuple[str, str, str]] = field(default_factory=list)  # (旧名, 新名, 新编码)
    twins: dict[str, str] = field(default_factory=dict)  # 新编码 → 开发区口径下的同一乡镇（只借用位置）
    added: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    dropped: list[Admin] = field(default_factory=list)

    @property
    def stats(self) -> dict:
        names = {a.code: a.name for a in self.admins}
        towns = [c for c in self.added if len(c) == 9]
        return {"divisions": len(self.admins), "added": len(towns), "renamed": len(self.renamed),
                "recoded": len(self.moved), "kept": len(self.kept), "dropped": len(self.dropped),
                "counties_added": [names[c] for c in self.added if len(c) == 6],
                "counties_abolished": [a.name for a in self.dropped if a.level == LEVEL_DISTRICT]}


def plan(old: Iterable[Admin], rows: Iterable[dict]) -> Plan:
    old = list(old)
    before = {a.code: a for a in old}
    successor = {r["code"]: r["successor"] for r in rows if r.get("successor") and r["code"] in before}
    p = Plan(admins=[])
    after: dict[str, Admin] = {}

    # 县级以上编码稳定，按编码更新；名录里没有的（开发区、“市辖区”占位、港澳台）保留
    listed = {r["code"]: r["name"] for r in rows if not r.get("successor") and r["level"] < LEVEL_TOWN}
    for a in old:
        if a.level < LEVEL_TOWN and a.code not in successor:
            name = listed.get(a.code, a.name)
            after[a.code] = replace(a, name=name)
            if name != a.name:
                p.renamed.append((a.name, name, a.code))
    for code, name in sorted(listed.items(), key=lambda kv: len(kv[0])):
        if code not in after:
            level = {2: 1, 4: LEVEL_CITY, 6: LEVEL_DISTRICT}[len(code)]
            parent = next((code[:n] for n in (4, 2) if n < len(code) and code[:n] in after), None)
            after[code] = Admin(code, name, level, parent)
            p.added.append(code)
    for code, new in successor.items():
        a = before[code]
        p.dropped.append(a)
        p.moved[code] = new
        p.aliases += [(a.name, new, "hist"), *((s, new, "nick") for s in short_names(a.name, a.level))]

    # 乡级：先严后宽，每一轮只在两边都还没有对应的条目里找，并且要求唯一
    zones = {a.code for a in old if a.level == LEVEL_DISTRICT and a.code not in listed and a.code not in successor}
    new_towns = [r for r in rows if r["level"] == LEVEL_TOWN]
    todo_new = {r["code"]: r["name"] for r in new_towns if r["code"][:6] in after}
    todo_old = {a.code: a for a in old if a.level == LEVEL_TOWN and a.parent not in zones}
    pairs: dict[str, str] = {}  # 新编码 → 旧编码

    def county(a: Admin) -> str:
        return successor.get(a.parent or "", a.parent or "")

    def match(new_key: Callable[[str, str], tuple], old_key: Callable[[Admin], tuple]) -> None:
        left, right = defaultdict(list), defaultdict(list)
        for code, name in todo_new.items():
            left[new_key(code, name)].append(code)
        for a in todo_old.values():
            right[old_key(a)].append(a.code)
        for key, news in left.items():
            olds = right.get(key, ())
            if len(news) == 1 and len(olds) == 1 and key[-1]:
                pair(news[0], olds[0])

    def pair(new: str, was: str) -> None:
        pairs[new] = was
        del todo_new[new], todo_old[was]

    match(lambda c, n: (c[:6], _key(n)), lambda a: (county(a), _key(a.name)))
    match(lambda c, n: (c[:6], _stem(n) if len(_stem(n)) > 1 else ""), lambda a: (county(a), _stem(a.name)))
    for loose in (False, True):  # 异写：先看同一编码的，再看同区县里唯一相像的
        by_county = defaultdict(list)
        for a in todo_old.values():
            if _KIND.search(_key(a.name)):
                by_county[county(a)].append(a)
        for code, name in list(todo_new.items()):
            cname = after[code[:6]].name
            hits = [a for a in by_county[code[:6]] if a.code in todo_old and (loose or a.code == code)
                    and _alike(_core(a.name, cname), _core(name, cname), a.code == code)]
            if len(hits) == 1:
                pair(code, hits[0].code)
    match(lambda c, n: (c[:4], _key(n)), lambda a: (a.code[:4], _key(a.name)))  # 在同一地级市内调整隶属

    in_zone = defaultdict(list)
    for a in old:
        if a.level == LEVEL_TOWN and a.parent in zones:
            in_zone[(a.code[:4], _key(a.name))].append(a.code)
    for r in new_towns:
        code, name = r["code"], r["name"]
        was = before.get(pairs.get(code, ""))
        if code[:6] not in after:
            continue
        after[code] = Admin(code, name, LEVEL_TOWN, code[:6], was.lng if was else None, was.lat if was else None)
        if was is None:
            p.added.append(code)
            twin = in_zone.get((code[:4], _key(name)), ())
            if len(twin) == 1:
                p.twins[code] = twin[0]
                after[code].lng, after[code].lat = before[twin[0]].lng, before[twin[0]].lat
            continue
        if was.code != code:
            p.moved[was.code] = code
        if town_key(was.name) != town_key(name):
            p.renamed.append((was.name, name, code))
            p.aliases.append((was.name, code, "hist"))
    for a in old:
        if a.level == LEVEL_TOWN and (a.code in todo_old or a.parent in zones):
            if a.code not in after and a.parent in after:
                after[a.code] = a
                p.kept.append(a.code)
            else:  # 编码已经是别的乡镇，或所属区县已撤销
                p.dropped.append(a)
                p.moved[a.code] = county(a)
                p.aliases.append((a.name, county(a), "hist"))
    p.admins = sorted(after.values(), key=lambda a: (a.level, a.code))
    _fill_centers(p.admins)
    return p


def _fill_centers(admins: list[Admin]) -> None:
    """新设区县没有中心点时，取下属乡镇的平均位置。"""
    kids = defaultdict(list)
    for a in admins:
        if a.level == LEVEL_TOWN and a.lng is not None:
            kids[a.parent].append((a.lng, a.lat))
    for a in admins:
        pts = kids.get(a.code)
        if a.level == LEVEL_DISTRICT and a.lng is None and pts:
            a.lng, a.lat = (round(sum(v) / len(pts), 6) for v in zip(*pts, strict=True))


# ---------------------------------------------------------------------- 写入
def update(db: sqlite3.Connection, rows: list[dict], name: str, info: dict, actor: str | None) -> tuple[CodeMap, dict]:
    """在导入会话的副本上更新区划，并把要素、确认结果、边界、变更日志里的编码一起换掉。

    返回 (编码换算函数, 统计)。调用方之后要重新加载区划词典、重建全文索引。
    """
    if not all(re.fullmatch(_CODE_BY_LEVEL.get(r.get("level"), "-"), str(r.get("code"))) and isinstance(r.get("name"), str)
               for r in rows):
        raise EditError("区划名录内容有误，没有更新")
    old = read_admins(db)
    p = plan(old, rows)
    aliases = [(a, native_code(c), k) for a, c, k in db.execute("SELECT alias, code, kind FROM admin_alias")]
    index = AdminIndex(p.admins)
    cmap = CodeMap(old, index, p.moved)
    aliases = [(a, cmap(c), k) for a, c, k in aliases] + p.aliases

    geoms = dict(db.execute("SELECT code, geom FROM admin WHERE geom IS NOT NULL"))
    back = {new: was for was, new in p.moved.items() if len(new) == len(was) == 9} | p.twins

    def geom(code: str) -> bytes | None:
        if code in back:
            return geoms.get(back[code])
        return None if code in p.added else geoms.get(code)

    db.execute("DELETE FROM admin")
    db.executemany("INSERT INTO admin VALUES (?,?,?,?,?,?,?)",
                   [(a.code, a.name, a.level, a.parent, a.lng, a.lat, geom(a.code)) for a in p.admins])
    db.execute("DELETE FROM admin_alias")
    db.executemany("INSERT INTO admin_alias VALUES (?,?,?)", sorted({a for a in aliases if a[1]}))
    _recode(db, cmap)
    stats = {"rows": len(rows), "written": len(p.admins), **p.stats}
    register(db, name, "divisions", {**info, **stats}, actor)
    return cmap, stats


def _recode(db: sqlite3.Connection, cmap: CodeMap) -> None:
    """换掉各表里的区划编码。新旧编码互有重叠（甲的新编码是乙的旧编码），要一次性对照着换，不能逐个替换。"""
    used = {r[0] for t in ("place", "memory") for r in db.execute(f"SELECT DISTINCT adcode FROM {t}") if r[0]}
    used |= {r[0] for r in db.execute("SELECT key FROM dataset_item WHERE kind = 'boundary'")}
    db.execute("CREATE TEMP TABLE recode (old TEXT PRIMARY KEY, new TEXT)")
    db.executemany("INSERT INTO temp.recode VALUES (?,?)", [(c, cmap(c)) for c in used if cmap(c) != c])
    new = "(SELECT new FROM temp.recode WHERE old = {})"
    db.execute(f"UPDATE place SET adcode = {new.format('adcode')}, district_code = substr({new.format('adcode')}, 1, 6) "
               "WHERE adcode IN (SELECT old FROM temp.recode)")
    db.execute(f"UPDATE memory SET adcode = {new.format('adcode')} WHERE adcode IN (SELECT old FROM temp.recode)")
    items = [(k, cmap(k), d) for k, d in db.execute("SELECT key, dataset FROM dataset_item WHERE kind = 'boundary'")]
    db.execute("DELETE FROM dataset_item WHERE kind = 'boundary'")
    db.executemany("INSERT OR IGNORE INTO dataset_item VALUES ('boundary', ?, ?)", [(k, d) for _, k, d in items if k])
    db.execute("DROP TABLE temp.recode")
    for seq, data, before in db.execute("SELECT seq, data, before FROM change_log WHERE op LIKE 'place.%'").fetchall():
        db.execute("UPDATE change_log SET data = ?, before = ? WHERE seq = ?",
                   (_recode_json(data, cmap), _recode_json(before, cmap), seq))


def _recode_json(text: str | None, cmap: CodeMap) -> str | None:
    rec = json.loads(text) if text else None
    if not isinstance(rec, dict) or not rec.get("adcode"):
        return text
    return json.dumps({**rec, "adcode": cmap(rec["adcode"])}, ensure_ascii=False)
