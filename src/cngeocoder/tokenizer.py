"""中文 n-gram 切分与相似度。

SQLite FTS5 自带分词器不切中文，这里在入库和查询两侧都把中文串切成二元组（bigram），
英文数字按整词处理，再交给 FTS5 的 unicode61 分词器按空格建倒排。
相比 IK 词典分词，bigram 不依赖词典、不怕新词和简称，召回稳定，排序交给后面的重打分。
"""

from __future__ import annotations

import re
from functools import lru_cache

_TOKEN_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]+|[A-Za-z0-9]+")


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF


def ngrams(text: str) -> list[str]:
    out: list[str] = []
    if not text:
        return out
    for m in _TOKEN_RE.finditer(text):
        t = m.group()
        if _is_cjk(t[0]):
            if len(t) == 1:
                out.append(t)
            else:
                out.extend(t[i:i + 2] for i in range(len(t) - 1))
        else:
            out.append(t.lower())
    return out


@lru_cache(maxsize=8192)
def _grams(text: str) -> tuple[str, ...]:
    """比对名称时，一次查询的几种写法要和上百个候选逐一比较，切分结果留着复用。"""
    return tuple(ngrams(text))


def index_text(*parts: str | None) -> str:
    """生成写入 FTS5 的文本（空格分隔的 token）。"""
    toks: list[str] = []
    for p in parts:
        if p:
            toks.extend(ngrams(p))
    return " ".join(toks)


def match_expr(text: str, max_terms: int = 24, drop: frozenset[str] | set[str] = frozenset()) -> str | None:
    """生成 FTS5 MATCH 表达式：token 之间取 OR，排序交给 bm25 + 重打分。

    drop 是高频 token（“大厦”“小区”等），剔除后能显著缩短倒排扫描；若全部被剔除则保留原样。
    """
    seen: list[str] = []
    for t in ngrams(text):
        if t not in seen:
            seen.append(t)
        if len(seen) >= max_terms:
            break
    if not seen:
        return None
    if drop:
        kept = [t for t in seen if t not in drop]
        seen = kept or seen
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in seen)


def dice(a: str, b: str) -> float:
    """bigram Dice 相似度，取值 0~1。"""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 0.0
    sb = list(gb)
    inter = 0
    for g in ga:
        if g in sb:
            sb.remove(g)
            inter += 1
    return 2.0 * inter / (len(ga) + len(gb))


def is_subsequence(short: str, long: str) -> bool:
    i = 0
    for ch in short:
        i = long.find(ch, i) + 1
        if not i:
            return False
    return True


def name_similarity(query: str, name: str) -> float:
    """POI/道路名相似度：Dice 为主，包含关系、按序省略（腾讯大厦 ⊂ 腾讯滨海大厦）给加分。"""
    if not query or not name:
        return 0.0
    q, n = query.upper(), name.upper()
    if q == n:
        return 1.0
    s = dice(q, n)
    if q in n or n in q:
        shorter, longer = (q, n) if len(q) <= len(n) else (n, q)
        s = max(s, 0.6 + 0.35 * len(shorter) / len(longer))
    elif len(q) >= 4 and len(q) < len(n) and is_subsequence(q, n):
        # 口语里常省略中间的字；只认 4 字以上、全部按序出现的情况（“北京南站”不会匹配“北京西站”）
        s = max(s, 0.45 + 0.3 * len(q) / len(n))
    return min(s, 0.99)


# 名称的可信程度：同一处 / 只对上一部分，需要确认 / 另一个地方
SAME, PARTIAL, DIFFERENT = 2, 1, 0
_WORD_RE = re.compile(r"[A-Z0-9]+")
# 只差一个字时，差在数字、方位、新旧大小上的不是笔误（第三工业区 / 第四工业区，福海西 / 福海）
_TELLING = frozenset("0123456789一二三四五六七八九十东西南北中上下前后内外新老旧大小")


def name_agreement(query: str, name: str, regions: tuple[str, ...] = ()) -> int:
    """名称相似但不相同时，判断是不是同一处。

    中文名称专名在前、类别在后，所以看开头连续相同的部分有几个字，行政区名（regions，长的在前）不算：
    南山公园 / 南山医院 只有行政区相同。阈值由真实数据的留出评测得出（见 docs/colloquial.md）：
    开头 4 个字以上相同时八成多是对的，2~3 个字时约一半，开头就不同的（天瑞工业园 / 森瑞工业园）几乎都是错的。
    """
    q, n = query.upper(), name.upper()
    k = 0
    for a, b in zip(q, n, strict=False):
        if a != b:
            break
        k += 1
    head, i = q[:k], 0
    while i < len(regions):
        if head.startswith(regions[i]):
            head, i = head[len(regions[i]):], 0
        else:
            i += 1
    size = len(_WORD_RE.sub("##", head))  # 一串字母数字按 2 个字算
    if size >= 4 or (size == 3 and k == len(q)):
        return SAME
    if size >= 2 and len(q) >= 5:
        rest_q, rest_n = q[k:], n[k:]
        while rest_q and rest_n and rest_q[-1] == rest_n[-1]:
            rest_q, rest_n = rest_q[:-1], rest_n[:-1]
        if len(rest_q) <= 1 and len(rest_n) <= 1 and not _TELLING & {rest_q, rest_n}:
            return SAME
    return PARTIAL if size >= 2 or q in n or n in q else DIFFERENT
