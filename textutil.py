"""提交信息乱码修复。

部分 SVN 客户端会把 GBK/UTF-8 提交说明按 Latin-1 或 CP1252 存储，
展示出来就是 “ÖÐÎÄ” 这类字符。这里用编码回退的方式尽量还原。
"""

from __future__ import annotations

import re

_CJK = re.compile(r"[\u3400-\u9fff]")
_REPLACEMENT = "\ufffd"


def _score(text: str) -> int:
    """中文越多分越高，Latin-1 残留和替换符扣分。"""
    cjk = len(_CJK.findall(text))
    bad = text.count(_REPLACEMENT)
    bad += sum(1 for ch in text if "\u0080" <= ch <= "\u009f")
    bad += sum(1 for ch in text if "\u00a0" <= ch <= "\u00ff")
    return cjk * 3 - bad


def _decode_candidates(text: str) -> list[str]:
    results: list[str] = []
    for source in ("latin-1", "cp1252"):
        try:
            raw = text.encode(source)
        except UnicodeEncodeError:
            continue
        for target in ("gb18030", "big5"):
            try:
                results.append(raw.decode(target))
            except UnicodeDecodeError:
                continue
    return results


def _repair_segment(segment: str) -> str:
    ascii_ratio = sum(1 for ch in segment if ord(ch) < 128) / max(len(segment), 1)
    if ascii_ratio > 0.8:
        return segment
    best = segment
    best_score = _score(segment)
    for source in ("latin-1", "cp1252"):
        try:
            raw = segment.encode(source)
        except UnicodeEncodeError:
            continue
        # 能按 UTF-8 成功解码时优先采用，避免被 GB18030 过度解码
        try:
            utf8 = raw.decode("utf-8")
        except UnicodeDecodeError:
            utf8 = None
        if utf8 and _CJK.search(utf8) and _score(utf8) > best_score:
            return utf8
    for candidate in _decode_candidates(segment):
        score = _score(candidate)
        if _CJK.search(candidate) and score > best_score:
            best, best_score = candidate, score
    return best


def repair_mojibake(text: str | None) -> str:
    """修复被错误解码的中文提交信息；无法判断时原样返回。"""
    if not isinstance(text, str) or not text:
        return text or ""
    if _CJK.search(text) and _REPLACEMENT not in text:
        return text
    if _REPLACEMENT in text:
        return "".join(_repair_segment(part) for part in text.split(_REPLACEMENT))
    return _repair_segment(text)
