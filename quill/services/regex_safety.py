# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Safe regex subset (M5.3).

Python's re has no per-match timeout; asyncio cannot kill a backtracking
thread. This module statically validates a conservative subset using the
regex parse tree (re._parser / sre_parse), rejecting nested quantifiers,
branches under quantified repeats, backreferences, lookaround, atomic groups
and too many risky repeats in one branch. Large bounded repeats and adjacent
overlapping repeats are treated as backtracking hazards too. Non-nested lazy
quantifiers such as .*?  a+?  a{1,3}? and one-shot ? groups are allowed. This
is intentionally conservative, but mutually exclusive top-level branches must
not consume each other's quantifier budget.
"""

from __future__ import annotations

import re

try:
    from re import _parser as _sre_parse
except ImportError:
    try:
        import sre_parse as _sre_parse
    except ImportError:
        _sre_parse = None


MAX_PATTERN_CHARS = 500
MAX_SCAN_CHARS = 20000
MAX_TOP_LEVEL_UNBOUNDED = 2
_RISKY_REPEAT_HI = 20
_RISKY_REPEAT_SPAN = 10
_MAX_VARIABLE_REPEAT_PRODUCT = 65536

_FORBIDDEN_GROUPS = (
    "(?=", "(?!", "(?<=", "(?<!", "(?>", "(?#",
    "(?(", "(?P=", "(?P>", "(?<",
)
_BACKREF_RE = re.compile(r"\\[1-9]")


def _fold_codepoint(codepoint):
    """大小写折叠；单码点 casefold 才可映射，多字符展开保留原值。"""
    value = int(codepoint)
    folded = chr(value).casefold()
    if len(folded) == 1:
        return ord(folded)
    return value


_SAMPLE_CODEPOINTS = frozenset(
    _fold_codepoint(ord(char))
    for char in (
        "".join(chr(code) for code in range(128))
        + "你好中文测试αβγδεζηθАБВабв"
        + "٠١٢٣٤٥٦٧٨٩éÉñÑßÜüĀāĂăĄą日本語한국어😀"
        + "\u00a0\u2003\u3000"
    )
)
_EMPTY_CHARS = ((), frozenset())
_ALL_CHARS = (((0, 0x10FFFF),), _SAMPLE_CODEPOINTS)


def _find_forbidden_group(pattern):
    """返回真正的禁用组前缀；字符类和转义文本里的 ``(?=`` 等不算。

    P2-11：此前用裸子串扫描，`[(?=]` 这类合法字符类会被误杀。这里只在
    组起始位置识别，并跳过字符类与反斜杠转义。
    """
    index = 0
    in_class = False
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if in_class:
            if char == "]":
                in_class = False
            index += 1
            continue
        if char == "[":
            in_class = True
            index += 1
            # Python 允许 `[]]` 用首位的 ] 表示字面量。
            if index < length and pattern[index] == "^":
                index += 1
            if index < length and pattern[index] == "]":
                index += 1
            continue
        if char == "(":
            for token in _FORBIDDEN_GROUPS:
                if pattern.startswith(token, index):
                    return token
        index += 1
    return ""


def _fold_interval(span):
    """把区间中的 ASCII 大写折叠为小写，供 IGNORECASE 首字符比较。"""
    low, high = int(span[0]), int(span[1])
    # 小跨度区间逐码点折叠，覆盖 É/é 这类非 ASCII 大小写；大区间
    # 仍按 ASCII 三段处理，避免为每个字符类付出全量扫描成本。
    if high - low <= 256:
        return _merge_intervals(
            (_fold_codepoint(codepoint), _fold_codepoint(codepoint))
            for codepoint in range(low, high + 1)
        )
    pieces = []
    if low < 65:
        pieces.append((low, min(high, 64)))
    if low <= 90 and high >= 65:
        pieces.append((max(low, 65) + 32, min(high, 90) + 32))
    if high > 90:
        pieces.append((max(low, 91), high))
    return pieces


def _merge_intervals(intervals):
    cleaned = []
    for low, high in intervals:
        if low <= high:
            cleaned.append((int(low), int(high)))
    if not cleaned:
        return ()
    cleaned.sort()
    merged = [cleaned[0]]
    for low, high in cleaned[1:]:
        prev_low, prev_high = merged[-1]
        if low <= prev_high + 1:
            merged[-1] = (prev_low, max(prev_high, high))
        else:
            merged.append((low, high))
    return tuple(merged)


def _chars_union(left, right):
    """首字符集合：(显式区间, 常见字符样本) 的并集。"""
    return (
        _merge_intervals(tuple(left[0]) + tuple(right[0])),
        frozenset(left[1]) | frozenset(right[1]),
    )


def _chars_intersect(left, right):
    left_intervals, left_samples = left
    right_intervals, right_samples = right
    left_index = right_index = 0
    while left_index < len(left_intervals) and right_index < len(right_intervals):
        left_low, left_high = left_intervals[left_index]
        right_low, right_high = right_intervals[right_index]
        if left_high < right_low:
            left_index += 1
        elif right_high < left_low:
            right_index += 1
        else:
            return True
    if left_samples & right_samples:
        return True
    for codepoint in left_samples:
        for low, high in right_intervals:
            if low <= codepoint <= high:
                return True
    for codepoint in right_samples:
        for low, high in left_intervals:
            if low <= codepoint <= high:
                return True
    return False


def _fallback_validate(pattern):
    if _BACKREF_RE.search(pattern):
        return "regex_backreference"
    if re.search(r"\)[+*{]", pattern) and re.search(r"[+*}]", pattern[:pattern.rfind(")")]):
        return "regex_nested_quantifier"
    if len(re.findall(r"(?<!\\)[+*]", pattern)) > MAX_TOP_LEVEL_UNBOUNDED:
        return "regex_unbounded_quantifier_limit"
    return None


def _ast_validate(pattern):
    if _sre_parse is None:
        return _fallback_validate(pattern)
    parser = getattr(_sre_parse, "parse")
    try:
        parsed = parser(pattern, re.IGNORECASE)
    except Exception:
        return "regex_syntax"

    forbidden = {
        getattr(_sre_parse, name)
        for name in ("ASSERT", "ASSERT_NOT", "GROUPREF", "GROUPREF_EXISTS", "ATOMIC_GROUP")
        if hasattr(_sre_parse, name)
    }
    repeat_ops = {
        getattr(_sre_parse, name)
        for name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT")
        if hasattr(_sre_parse, name)
    }
    branch_op = getattr(_sre_parse, "BRANCH", None)
    subpattern_op = getattr(_sre_parse, "SUBPATTERN", None)
    maxrepeat = getattr(_sre_parse, "MAXREPEAT", None)
    literal_op = getattr(_sre_parse, "LITERAL", None)
    in_op = getattr(_sre_parse, "IN", None)
    negate_op = getattr(_sre_parse, "NEGATE", None)
    range_op = getattr(_sre_parse, "RANGE", None)
    category_op = getattr(_sre_parse, "CATEGORY", None)
    any_op = getattr(_sre_parse, "ANY", None)
    any_all_op = getattr(_sre_parse, "ANY_ALL", None)
    not_literal_op = getattr(_sre_parse, "NOT_LITERAL", None)
    at_op = getattr(_sre_parse, "AT", None)
    category_word = getattr(_sre_parse, "CATEGORY_WORD", None)
    category_not_word = getattr(_sre_parse, "CATEGORY_NOT_WORD", None)
    category_digit = getattr(_sre_parse, "CATEGORY_DIGIT", None)
    category_not_digit = getattr(_sre_parse, "CATEGORY_NOT_DIGIT", None)
    category_space = getattr(_sre_parse, "CATEGORY_SPACE", None)
    category_not_space = getattr(_sre_parse, "CATEGORY_NOT_SPACE", None)

    def is_unbounded(hi):
        return maxrepeat is not None and hi == maxrepeat

    def repeat_can_loop(hi):
        if is_unbounded(hi):
            return True
        try:
            return int(hi) > 1
        except (TypeError, ValueError):
            return True

    def is_expensive_repeat(lo, hi):
        if is_unbounded(hi):
            return True
        try:
            low, high = int(lo), int(hi)
        except (TypeError, ValueError):
            return True
        return high > _RISKY_REPEAT_HI or (high - low) > _RISKY_REPEAT_SPAN

    def is_variable_repeat(lo, hi):
        """hi>1 且可取多个长度；用于相邻重叠检测。

        `a?` 只贡献组合预算（repeat_choices=2），不作为独立风险量词，
        避免把 `a?a?` 这类两次尝试的安全写法误判为指数回溯。
        """
        if is_unbounded(hi):
            return True
        try:
            low, high = int(lo), int(hi)
        except (TypeError, ValueError):
            return True
        return high > 1 and high > low

    def repeat_choices(lo, hi):
        """有界可变重复的长度选择数；无界重复交给独立的风险预算。"""
        if is_unbounded(hi):
            return 1
        try:
            low, high = int(lo), int(hi)
        except (TypeError, ValueError):
            return _MAX_VARIABLE_REPEAT_PRODUCT + 1
        if high <= low:
            return 1
        return high - low + 1

    def capped_product(*values):
        product = 1
        for value in values:
            value = max(1, int(value or 1))
            if product > _MAX_VARIABLE_REPEAT_PRODUCT // value:
                return _MAX_VARIABLE_REPEAT_PRODUCT + 1
            product *= value
        return product

    def variable_repeat_product(tokens):
        """单条执行路径上有界可变重复的组合乘积。

        互斥分支取最大者；空分支或首字符重叠的分支可能匹配同一段文本，
        必须按求和估算，否则 `(?:a|)` 连写会被严重低估。
        """
        product = 1
        for op, av in tokens:
            if op in repeat_ops:
                low, hi, body = av
                product = capped_product(
                    product, repeat_choices(low, hi),
                    variable_repeat_product(body),
                )
            elif subpattern_op is not None and op is subpattern_op:
                product = capped_product(product, variable_repeat_product(av[-1]))
            elif branch_op is not None and op is branch_op:
                branches = list(av[1])
                values = [variable_repeat_product(branch) for branch in branches]
                firsts = [sequence_first(branch) for branch in branches]
                ambiguous = any(nullable for _chars, nullable in firsts)
                if not ambiguous:
                    for index, (chars, _nullable) in enumerate(firsts):
                        if any(
                            _chars_intersect(chars, other)
                            for other, _ in firsts[:index]
                        ):
                            ambiguous = True
                            break
                if ambiguous:
                    branch_product = 0
                    for value in values:
                        branch_product = min(
                            _MAX_VARIABLE_REPEAT_PRODUCT + 1,
                            branch_product + value,
                        )
                else:
                    branch_product = max(values, default=1)
                product = capped_product(product, branch_product)
            if product > _MAX_VARIABLE_REPEAT_PRODUCT:
                return product
        return product

    def contains_unbounded(tokens):
        """是否含有无界量词；仅用于决定可空分隔符是否保留尾部风险。"""
        for op, av in tokens:
            if op in repeat_ops:
                _low, hi, body = av
                if is_unbounded(hi) or contains_unbounded(body):
                    return True
            elif subpattern_op is not None and op is subpattern_op:
                if contains_unbounded(av[-1]):
                    return True
            elif branch_op is not None and op is branch_op:
                if any(contains_unbounded(branch) for branch in av[1]):
                    return True
        return False

    def category_matches(category, codepoint):
        char = chr(codepoint)
        if category is category_word:
            return char.isalnum() or char == "_"
        if category is category_not_word:
            return not (char.isalnum() or char == "_")
        if category is category_digit:
            return char.isdecimal()
        if category is category_not_digit:
            return not char.isdecimal()
        if category is category_space:
            return char.isspace()
        if category is category_not_space:
            return not char.isspace()
        # 未知类别保守视为任意字符，避免静默漏掉新的 Python 类别。
        return True

    def category_chars(category):
        return (
            (),
            frozenset(
                codepoint for codepoint in _SAMPLE_CODEPOINTS
                if category_matches(category, codepoint)
            ),
        )

    def item_matches(item_op, item_av, codepoint):
        if literal_op is not None and item_op is literal_op:
            return _fold_codepoint(item_av) == codepoint
        if range_op is not None and item_op is range_op:
            low, high = item_av
            return any(
                low_fold <= codepoint <= high_fold
                for low_fold, high_fold in _fold_interval((low, high))
            )
        if category_op is not None and item_op is category_op:
            return category_matches(item_av, codepoint)
        return True

    def item_intervals(item_op, item_av):
        if literal_op is not None and item_op is literal_op:
            codepoint = _fold_codepoint(item_av)
            return [(codepoint, codepoint)]
        if range_op is not None and item_op is range_op:
            return list(_fold_interval(item_av))
        return []

    def token_chars(op, av, last=False):
        """返回 ((显式区间, 常见字符样本), 是否可匹配空串)。

        last=True 时取序列末字符，用于识别 `(?:ab)` 这类以 b 结尾、
        不能与后续 a 开头量词重叠的组。
        """
        if literal_op is not None and op is literal_op:
            codepoint = _fold_codepoint(av)
            return (((codepoint, codepoint),), frozenset((codepoint,))), False
        if in_op is not None and op is in_op:
            negated = any(
                negate_op is not None and item_op is negate_op
                for item_op, _ in av
            )
            intervals = []
            matched = set()
            unknown_item = False
            for item_op, item_av in av:
                if negate_op is not None and item_op is negate_op:
                    continue
                if not (
                    (literal_op is not None and item_op is literal_op)
                    or (range_op is not None and item_op is range_op)
                    or (category_op is not None and item_op is category_op)
                ):
                    unknown_item = True
                    continue
                intervals.extend(item_intervals(item_op, item_av))
                matched.update(
                    codepoint for codepoint in _SAMPLE_CODEPOINTS
                    if item_matches(item_op, item_av, codepoint)
                )
            if unknown_item:
                return _ALL_CHARS, False
            if negated:
                return (
                    (),
                    frozenset(_SAMPLE_CODEPOINTS - matched),
                ), False
            return (_merge_intervals(intervals), frozenset(matched)), False
        if (
            (any_op is not None and op is any_op)
            or (any_all_op is not None and op is any_all_op)
        ):
            return _ALL_CHARS, False
        if category_op is not None and op is category_op:
            return category_chars(av), False
        if not_literal_op is not None and op is not_literal_op:
            excluded = _fold_codepoint(av)
            return (
                (),
                frozenset(cp for cp in _SAMPLE_CODEPOINTS if cp != excluded),
            ), False
        if op in repeat_ops:
            _lo, _hi, body = av
            chars, body_nullable = sequence_chars(body, last)
            return chars, int(_lo) == 0 or body_nullable
        if subpattern_op is not None and op is subpattern_op:
            return sequence_chars(av[-1], last)
        if branch_op is not None and op is branch_op:
            chars = _EMPTY_CHARS
            nullable = False
            for branch in av[1]:
                branch_chars, branch_nullable = sequence_chars(branch, last)
                chars = _chars_union(chars, branch_chars)
                nullable = nullable or branch_nullable
            return chars, nullable
        if at_op is not None and op is at_op:
            return _EMPTY_CHARS, True
        # 未知/零宽操作按可消费处理，交给 forbidden 检查兜底。
        return _ALL_CHARS, False

    def sequence_chars(tokens, last=False):
        chars = _EMPTY_CHARS
        iterable = reversed(tokens) if last else tokens
        for op, av in iterable:
            token_chars_result, nullable = token_chars(op, av, last)
            chars = _chars_union(chars, token_chars_result)
            if not nullable:
                return chars, False
        return chars, True

    def sequence_first(tokens):
        return sequence_chars(tokens, False)

    def repeat_descriptor(body, last=False):
        chars, _nullable = sequence_chars(body, last)
        return (chars,)

    def descriptors_overlap(left, right):
        for left_desc in left:
            for right_desc in right:
                if _chars_intersect(left_desc[0], right_desc[0]):
                    return True
        return False

    def sequence_edges(tokens):
        """返回首尾风险量词，用于识别相邻/可重叠的回溯源。

        量词或组之间允许存在零宽/可空节点：只要中间部分能被跳过，左右两个
        风险量词就仍可能落在同一段文本上，因此保留左侧 tail 继续比较。
        """
        lead = []
        trail = []
        has_content = False
        opening = True
        nullable = True
        hazard = False
        for op, av in tokens:
            token_lead, token_trail, token_content, token_nullable, token_hazard = (
                token_edges(op, av)
            )
            hazard = hazard or token_hazard
            if token_content:
                has_content = True
                if opening:
                    # 可空前缀不影响「下一个风险量词能否落在组首」，
                    # 例如 `(?:b?a+)` 的前导 b? 可跳过，a+ 仍可能贴住组前。
                    lead.extend(token_lead)
                if trail and token_lead and descriptors_overlap(trail, token_lead):
                    hazard = True
                if token_nullable:
                    # 有界可选分隔符（如 [-/ ]?）本身不制造指数回溯；当
                    # 左右都不是无界量词时，可把它当作边界，组合预算会
                    # 统计“分隔符出现/省略”这两条路径。含无界量词时仍
                    # 保留 tail，防止 `a+\s?a+` 省略分隔符后退化成 a+a+。
                    if strict_nullable or (
                        token_lead and descriptors_overlap(trail, token_lead)
                    ):
                        trail = list(trail) + list(token_trail)
                    else:
                        trail = list(token_trail)
                else:
                    trail = list(token_trail)
                    opening = False
            nullable = nullable and token_nullable
        return lead, trail, has_content, nullable, hazard

    def token_edges(op, av):
        if op in repeat_ops:
            low, hi, body = av
            body_lead, body_trail, body_content, body_nullable, body_hazard = (
                sequence_edges(body)
            )
            nullable = int(low) == 0 or body_nullable
            # 小跨度可变重复（a{1,11}）本身不触发大跨度预算，但与同类
            # 量词相邻时同样可指数回溯；必须参与尾部重叠检测。
            if is_expensive_repeat(low, hi) or is_variable_repeat(low, hi):
                lead_descriptor = repeat_descriptor(body, False)
                trail_descriptor = repeat_descriptor(body, True)
                return (
                    [lead_descriptor],
                    [trail_descriptor],
                    body_content,
                    nullable,
                    body_hazard,
                )
            if not repeat_can_loop(hi):
                # `?` 只执行一次，组内风险量词仍可能与组外量词相连，但
                # 不应把组本身再算作一个可重复回溯源。
                return body_lead, body_trail, body_content, nullable, body_hazard
            return [], [], body_content, nullable, body_hazard
        if subpattern_op is not None and op is subpattern_op:
            return sequence_edges(av[-1])
        if branch_op is not None and op is branch_op:
            lead = []
            trail = []
            has_content = False
            nullable = False
            hazard = False
            for branch in av[1]:
                branch_lead, branch_trail, branch_content, branch_nullable, branch_hazard = (
                    sequence_edges(branch)
                )
                lead.extend(branch_lead)
                trail.extend(branch_trail)
                has_content = has_content or branch_content
                nullable = nullable or branch_nullable
                hazard = hazard or branch_hazard
            return lead, trail, has_content, nullable, hazard
        if at_op is not None and op is at_op:
            return [], [], False, True, False
        return [], [], True, False, False

    def walk(tokens, in_repeat, risk_count):
        _lead, _trail, _content, _nullable, hazard = sequence_edges(tokens)
        if hazard:
            return "regex_unbounded_quantifier_limit", risk_count
        for op, av in tokens:
            if op in forbidden:
                return "regex_forbidden_construct", risk_count
            if op in repeat_ops:
                if in_repeat:
                    return "regex_nested_quantifier", risk_count
                low, hi, body = av
                if is_expensive_repeat(low, hi):
                    risk_count += 1
                    if risk_count > MAX_TOP_LEVEL_UNBOUNDED:
                        return "regex_unbounded_quantifier_limit", risk_count
                reason, risk_count = walk(
                    body, repeat_can_loop(hi), risk_count
                )
                if reason:
                    return reason, risk_count
            elif subpattern_op is not None and op is subpattern_op:
                reason, risk_count = walk(av[-1], in_repeat, risk_count)
                if reason:
                    return reason, risk_count
            elif branch_op is not None and op is branch_op:
                # 量词内部出现分支（含被 SUBPATTERN 包裹的分支）会产生
                # 多项式回溯，例如 `(a|a)+` / `(?:x|y)+`。顶层分支彼此
                # 互斥，必须各自独立计数，不能共享预算误杀。
                if in_repeat:
                    return "regex_nested_quantifier", risk_count
                branch_count = risk_count
                for branch in av[1]:
                    reason, current_count = walk(branch, in_repeat, risk_count)
                    if reason:
                        return reason, current_count
                    branch_count = max(branch_count, current_count)
                risk_count = branch_count
        return None, risk_count

    strict_nullable = contains_unbounded(parsed)
    if variable_repeat_product(parsed) > _MAX_VARIABLE_REPEAT_PRODUCT:
        return "regex_unbounded_quantifier_limit"
    reason, _risk_count = walk(parsed, False, 0)
    return reason


def validate_pattern(pattern):
    if not isinstance(pattern, str):
        return "regex_not_string"
    if not pattern:
        return "regex_empty"
    if len(pattern) > MAX_PATTERN_CHARS:
        return f"regex_too_long({len(pattern)}>{MAX_PATTERN_CHARS})"
    token = _find_forbidden_group(pattern)
    if token:
        return f"regex_forbidden_construct({token})"
    reason = _ast_validate(pattern)
    if reason:
        return reason
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        return f"regex_syntax({exc.msg})"
    return None


def search(pattern, text):
    reason = validate_pattern(pattern)
    if reason:
        return False, reason
    try:
        return bool(re.search(pattern, (text or "")[:MAX_SCAN_CHARS], re.IGNORECASE)), None
    except re.error as exc:
        return False, f"regex_syntax({exc.msg})"
