import os
import random
import time
import logging
import re
import json
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from common import (
    DATA_DIR,
    DEFAULT_BOARDS,
    EM_ZT_REFERER,
    EM_ZT_UT,
    FALLBACK_SLEEP,
    KIND_LIMIT_UP,
    LHB_WORKERS,
    MAX_PAGES,
    PAGE_SIZE_ZT,
    DataNotReadyError,
    SourceUnavailableError,
    filter_boards,
    filter_st,
    fmt_board_count,
    fmt_time,
    http_get_json,
    load_themes,
    load_trade_calendar,
    meta_path,
    norm_code,
    parse_date,
    prev_trade_date,
    read_json,
    save_excel,
    save_json,
    setup_logger,
)

ZT_URL = "https://push2ex.eastmoney.com/getTopicZTPool"
THS_URL = "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
THS_REFERER = "https://data.10jqka.com.cn/"
BK_URL = "https://push2.eastmoney.com/api/qt/slist/get"
BK_REFERER = "https://quote.eastmoney.com/"
BK_UT = "bd1d9ddb04089700cf9c27f6f7426281"
BK_PAGE_SIZE = 200
BK_MAP_COVERAGE_MIN = 0.80

ZT_WINDOW_DAYS = 15
ZT_COLUMNS = ("板数", "代码", "名称", "时间", "主线板块", "涨停原因")

THS_FIELDS = (
    "199112,10,9001,330323,330324,330325,9002,330329,133971,"
    "133970,1968584,3475914,9003,9004"
)
THS_PAGE_SIZE = 200
THS_MAX_ROUNDS = 5
REASON_COVERAGE_MIN = 0.95
CST = timezone(timedelta(hours=8))

LOGGER_NAME = "market"

SCHEMA_VERSION = "1.0"
THEME_OTHER = "其他概念"
REASON_SEPARATOR = "+"
REASON_UNKNOWN = "未知"
THEME_REASON_SUFFIX = "板块当日涨停"
THEME_TYPE_PREFIX = "event"
THEME_SENTIMENT = "sentiment"

HYBK_MISS_RATIO_WARN = 0.05
HYBK_MISS_COUNT_WARN = 5

_PROBE_THEME_LIMIT = 10


def fetch_zt_pool(date_str):
    params = {
        "ut": EM_ZT_UT,
        "dpt": "wz.ztzt",
        "date": parse_date(date_str).replace("-", ""),
        "Pageindex": 0,
        "pagesize": PAGE_SIZE_ZT,
        "sort": "fbt:asc",
    }
    pool = []
    total = 0
    page = 0
    qdate = None
    while page < MAX_PAGES:
        params["Pageindex"] = page
        data, err = http_get_json(ZT_URL, params, referer=EM_ZT_REFERER)
        if err:
            return pool, err
        node = (data or {}).get("data") or {}
        if qdate is None:
            qdate = node.get("qdate")
        chunk = node.get("pool") or []
        if not chunk:
            break
        pool.extend(chunk)
        total = node.get("tc", 0) or 0
        if total and len(pool) >= total:
            break
        page += 1
    logging.getLogger(LOGGER_NAME).info(
        "涨停池主源: 日期 %s | 页数 %s | 累计 %s 条 | tc %s | qdate %s",
        parse_date(date_str), page + 1, len(pool), total, qdate,
    )
    return pool, ""


def _ths_time(value):
    try:
        stamp = int(str(value).strip())
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    return datetime.fromtimestamp(stamp, tz=CST).strftime("%H:%M:%S")


def _ths_total(node):
    today = (node.get("limit_up_count") or {}).get("today") or {}
    try:
        return int(today.get("num") or 0)
    except (TypeError, ValueError):
        return 0


def _fetch_ths_page(date_compact, page):
    params = {
        "page": page,
        "limit": THS_PAGE_SIZE,
        "field": THS_FIELDS,
        "sort_field": "199112",
        "sort_order": "desc",
        "date": date_compact,
        "keepField": "",
    }
    time.sleep(random.uniform(*FALLBACK_SLEEP))
    data, err = http_get_json(THS_URL, params, referer=THS_REFERER)
    if err:
        return None, err
    if not isinstance(data, dict):
        return None, "同花顺返回非字典结构"
    if data.get("status_code") != 0:
        return None, "同花顺返回错误 {}: {}".format(
            data.get("status_code"), data.get("status_msg") or ""
        ).strip()
    node = data.get("data")
    if not isinstance(node, dict):
        return None, "同花顺返回缺少 data 节点"
    rows = node.get("info")
    if not isinstance(rows, list):
        return None, "同花顺返回 data.info 非列表"
    return node, ""


def _fetch_zt_pool_ths_paged(date_str):
    logger = logging.getLogger(LOGGER_NAME)
    date_compact = parse_date(date_str).replace("-", "")
    merged = {}
    total = 0
    pages_last = 0
    rounds = 0
    while rounds < THS_MAX_ROUNDS:
        rounds += 1
        page = 1
        new_in_round = 0
        while page <= MAX_PAGES:
            node, err = _fetch_ths_page(date_compact, page)
            if err:
                if merged:
                    logger.warning(
                        "同花顺翻页中断（第 %s 轮第 %s 页）: %s，已保留 %s 条",
                        rounds, page, err, len(merged),
                    )
                    break
                return [], 0, err
            rows = node.get("info") or []
            if not rows:
                break
            if rounds == 1 and page == 1:
                total = _ths_total(node)
            for item in rows:
                if not isinstance(item, dict):
                    continue
                code = norm_code(item.get("code"))
                if not code or code in merged:
                    continue
                merged[code] = {
                    "c": code,
                    "n": item.get("name"),
                    "zttj": item.get("high_days"),
                    "fbt": _ths_time(item.get("first_limit_up_time")),
                    "hybk": "",
                    "reason": item.get("reason_type"),
                    "order_amount": item.get("order_amount"),
                    "currency_value": item.get("currency_value"),
                }
                new_in_round += 1
            pages_last = page
            if len(rows) < THS_PAGE_SIZE:
                break
            if total and len(merged) >= total:
                break
            page += 1
        if total and len(merged) >= total:
            break
        if not new_in_round:
            break
    logger.info(
        "同花顺涨停池: 日期 %s | 轮数 %s | 末页 %s | 累计 %s 条 | 总量 %s",
        parse_date(date_str), rounds, pages_last, len(merged), total,
    )
    if not merged:
        return [], total, "同花顺 {} 轮均未取到可解析记录".format(rounds)
    return list(merged.values()), total, ""


def fetch_zt_pool_ths(date_str):
    rows, _total, err = _fetch_zt_pool_ths_paged(date_str)
    return rows, err


def fetch_ths_reasons(date_str):
    rows, total, err = _fetch_zt_pool_ths_paged(date_str)
    if err:
        return {}, err
    mapping = {}
    for item in rows:
        code = norm_code(item.get("c"))
        reason = str(item.get("reason") or "").strip()
        if code and reason:
            mapping[code] = reason
    if total and len(mapping) < total:
        logging.getLogger(LOGGER_NAME).warning(
            "同花顺涨停原因仅取到 %s / %s 条（总量口径），可能仍有缺失",
            len(mapping), total,
        )
    return mapping, ""


_BK_NOISE_SUFFIX = ("Ⅱ", "Ⅲ", "II", "III")


def _bk_secid(code):
    code = str(code or "").strip()
    return "1." + code if code.startswith(("6", "9")) else "0." + code


def _bk_name(raw):
    text = str(raw or "").strip()
    for suffix in _BK_NOISE_SUFFIX:
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text.strip()


def _deepest_industry(candidates):
    leaves = [
        name for name in candidates
        if not any(other != name and name in other for other in candidates)
    ]
    pool = leaves or candidates
    return pool[-1]


def fetch_stock_boards(code):
    params = {
        "fltt": "2",
        "invt": "2",
        "secid": _bk_secid(code),
        "fields": "f12,f13,f14",
        "spt": "3",
        "po": "1",
        "pageNumber": "1",
        "pagesize": str(BK_PAGE_SIZE),
        "pn": "1",
        "np": "1",
        "ut": BK_UT,
        "dpt": "wzfltt",
        "issider": "1",
    }
    data, err = http_get_json(BK_URL, params, referer=BK_REFERER)
    if err:
        return [], err
    node = (data or {}).get("data") or {}
    boards = node.get("diff")
    if not isinstance(boards, list):
        return [], "东财板块返回缺少 diff"
    names = []
    for item in boards:
        if not isinstance(item, dict):
            continue
        name = _bk_name(item.get("f14"))
        if name and name not in names:
            names.append(name)
    return names, ""


def fetch_stock_boards_batch(codes):
    logger = logging.getLogger(LOGGER_NAME)
    ordered = [norm_code(c) for c in codes or [] if norm_code(c)]
    ordered = sorted(set(ordered))
    boards = {}
    failed = []
    total = len(ordered)
    if not total:
        return boards, failed
    with ThreadPoolExecutor(max_workers=LHB_WORKERS) as pool:
        futures = {pool.submit(fetch_stock_boards, c): c for c in ordered}
        for index, future in enumerate(as_completed(futures), 1):
            code = futures[future]
            try:
                names, err = future.result()
            except Exception as exc:
                names, err = [], "{}: {}".format(type(exc).__name__, exc)
            boards[code] = names
            if err:
                failed.append({"代码": code, "原因": err})
            if index % 100 == 0 or index == total:
                logger.info(
                    "东财板块状态页进度 %s/%s | 失败 %s", index, total, len(failed)
                )
    return boards, failed


def fill_hybk_by_boards(df, themes):
    logger = logging.getLogger(LOGGER_NAME)
    if df is None or len(df) == 0 or "主线板块" not in df.columns:
        return 0, 0
    if (df["主线板块"].map(lambda v: bool(str(v or "").strip()))).all():
        return 0, 0
    resolver = ThemeResolver(normalize_themes(themes))
    codes = [c for c in df["代码"].tolist() if str(c or "").strip()]
    boards, failed = fetch_stock_boards_batch(codes)
    if failed:
        logger.warning("东财板块查询失败 %s / %s 只", len(failed), len(codes))

    unresolved = []
    filled = 0
    for index, row in df.iterrows():
        if str(row.get("主线板块") or "").strip():
            continue
        names = boards.get(norm_code(row.get("代码"))) or []
        candidates = [n for n in names if resolver.resolve_alias(n)]
        chosen = ""
        for name in candidates:
            if len(resolver.resolve_alias(name)) > 1:
                chosen = name
                break
        if not chosen and candidates:
            chosen = _deepest_industry(candidates)
        if not chosen:
            continue
        df.at[index, "主线板块"] = chosen
        filled += 1
        if len(unresolved) < _PROBE_THEME_LIMIT:
            unresolved.append("{}[{}]".format(row.get("名称"), chosen))

    if filled:
        logger.info("主线板块缺失，已由东财板块回填 %s / %s 条", filled, len(codes))
    else:
        logger.warning(
            "主线板块缺失且东财板块无可映射结果（%s 条待填）", len(codes)
        )
    coverage = filled / float(max(1, len(codes)))
    if coverage < BK_MAP_COVERAGE_MIN:
        logger.warning(
            "主线板块回填覆盖率 %.1f%% 低于阈值 %.0f%%（%s / %s 条）",
            coverage * 100, BK_MAP_COVERAGE_MIN * 100, filled, len(codes),
        )
    return filled


def _board_text(item, stats):
    zttj = item.get("zttj")
    if isinstance(zttj, dict):
        text = fmt_board_count(zttj.get("days"), zttj.get("ct"))
        if text:
            return text
    elif isinstance(zttj, str) and zttj.strip():
        text = zttj.strip()
        if text == "首板":
            return fmt_board_count(1, 1)
        if re.search(r"\d+天\d+板", text):
            return text
    try:
        value = int(item.get("lbc"))
    except (TypeError, ValueError):
        value = 0
    if value > 0:
        stats["board_fallback"] += 1
        return "{}板".format(value)
    return ""


def normalize_zt(raw):
    stats = {"board_fallback": 0, "duplicated": 0, "dropped": 0}
    seen = set()
    rows = []
    for item in raw or []:
        if not isinstance(item, dict):
            stats["dropped"] += 1
            continue
        code = norm_code(item.get("c"))
        if not code:
            stats["dropped"] += 1
            continue
        if code in seen:
            stats["duplicated"] += 1
            continue
        seen.add(code)
        rows.append({
            "板数": _board_text(item, stats),
            "代码": code,
            "名称": str(item.get("n") or "").strip(),
            "时间": fmt_time(item.get("fbt")),
            "主线板块": str(item.get("hybk") or "").strip(),
            "涨停原因": str(item.get("reason") or "").strip(),
            "_seal_amount": item.get("fund") or item.get("order_amount"),
            "_float_market_cap": item.get("ltsz") or item.get("currency_value"),
        })
    return pd.DataFrame(
        rows, columns=list(ZT_COLUMNS) + ["_seal_amount", "_float_market_cap"]
    ), stats


def _count_reason(df):
    if df is None or len(df) == 0 or "涨停原因" not in df.columns:
        return 0
    return int(sum(
        1 for v in df["涨停原因"].tolist() if str(v or "").strip()
    ))


def _m_of(text):
    matched = re.search(r"(\d+)天(\d+)板", str(text or ""))
    return int(matched.group(2)) if matched else 0


def sort_pool(df):
    if df is None or len(df) == 0:
        return df
    ordered = df.copy()
    ordered["_m"] = ordered["板数"].map(_m_of)
    ordered["_t"] = ordered["时间"].map(lambda v: v or "99:99:99")
    ordered = ordered.sort_values(
        ["_m", "_t"], ascending=[False, True], kind="mergesort"
    )
    ordered = ordered.drop(columns=["_m", "_t"]).reset_index(drop=True)
    return ordered[list(ZT_COLUMNS) + ["_seal_amount", "_float_market_cap"]]


def _clean_reason_text(text):
    value = str(text or "")
    for token in ("、", "，", ","):
        value = value.replace(token, REASON_SEPARATOR)
    parts = [p.strip() for p in value.split(REASON_SEPARATOR)]
    return REASON_SEPARATOR.join([p for p in parts if p])


def split_tags(reason):
    return [p for p in _clean_reason_text(reason).split(REASON_SEPARATOR) if p]


def _theme_type(name, themes):
    for word in themes.get("event") or []:
        if name == str(word).strip():
            return THEME_TYPE_PREFIX
    return "sector"


def normalize_themes(themes):
    canonical = {}
    raw_canonical = themes.get("canonical") or {}
    for key, value in raw_canonical.items():
        name = str(key).strip()
        if not name:
            continue
        if isinstance(value, (list, tuple)):
            canonical[name] = [str(v).strip() for v in value if str(v).strip()]
        else:
            alias = str(value).strip() or name
            canonical.setdefault(alias, []).append(name)
            if alias == name:
                canonical.setdefault(name, [])
            if name not in canonical[alias]:
                canonical[alias].append(name)
    sentiment = {}
    raw_sentiment = themes.get("sentiment") or {}
    if isinstance(raw_sentiment, dict):
        for key, value in raw_sentiment.items():
            name = str(key).strip()
            if not name:
                continue
            words = value if isinstance(value, (list, tuple)) else [value]
            sentiment[name] = [str(w).strip() for w in words if str(w).strip()]
    event, ignore, reasons = [], [], {}
    for item in themes.get("event") or []:
        text = str(item).strip()
        if text and text not in event:
            event.append(text)
    for item in themes.get("ignore") or []:
        text = str(item).strip()
        if text and text not in ignore:
            ignore.append(text)
    for key, value in (themes.get("reasons") or {}).items():
        text = str(key).strip()
        if text:
            reasons[text] = str(value).strip()
    priority = {}
    for key, value in (themes.get("priority") or {}).items():
        text = str(key).strip()
        if not text:
            continue
        try:
            priority[text] = int(value)
        except (TypeError, ValueError):
            continue
    return {
        "canonical": canonical,
        "event": event,
        "ignore": ignore,
        "reasons": reasons,
        "sentiment": sentiment,
        "priority": priority,
    }


class ThemeResolver(object):
    def __init__(self, themes):
        self.themes = themes
        self.sentiment = themes.get("sentiment") or {}
        self.sentiment_index = {}
        for name, words in self.sentiment.items():
            target = str(name).strip()
            for word in words:
                text = str(word).strip()
                if text:
                    self.sentiment_index.setdefault(text, target)
        self.event = [str(w).strip() for w in (themes.get("event") or [])]
        self.event_set = set(self.event)
        self.priority = {}
        for key, value in (themes.get("priority") or {}).items():
            target = str(key).strip()
            if not target:
                continue
            try:
                self.priority[target] = int(value)
            except (TypeError, ValueError):
                continue
        self.alias_index = {}
        for name, aliases in (themes.get("canonical") or {}).items():
            target = str(name).strip()
            if not target:
                continue
            if isinstance(aliases, (list, tuple)):
                words = aliases
            else:
                words = [str(aliases).strip() or target]
            for word in words:
                text = str(word).strip()
                if not text:
                    continue
                owners = self.alias_index.setdefault(text, [])
                if target not in owners:
                    owners.append(target)

    def resolve_alias(self, word):
        return self.alias_index.get(str(word or "").strip())

    def resolve_sentiment_word(self, word):
        return self.sentiment_index.get(str(word or "").strip())

    def _explicit_priority(self, name):
        return int(self.priority.get(str(name or "").strip(), 0))

    def _collect_candidates(self, tags, hybk):
        candidates = []
        ambiguous = False
        for index, tag in enumerate(tags or []):
            owners = self.resolve_alias(tag)
            if not owners:
                continue
            if len(owners) > 1:
                ambiguous = True
                arbitrated = self._arbitrate(owners, hybk)
                candidates.append((arbitrated or owners[0], index))
                continue
            candidates.append((owners[0], index))
        return candidates, ambiguous

    def _pick_by_priority(self, candidates):
        explicit = [c for c in candidates if self._explicit_priority(c[0]) > 0]
        if not explicit:
            return candidates[0][0]
        ranked = [(self._explicit_priority(name), -index, name) for name, index in explicit]
        return max(ranked)[2]

    def classify(self, tags, hybk, reason):
        candidates, alias_ambiguous = self._collect_candidates(tags, hybk)
        if candidates:
            return self._pick_by_priority(candidates), "sector"
        for tag in tags or []:
            hit = self.resolve_sentiment_word(tag)
            if hit:
                return hit, THEME_SENTIMENT
        text = str(reason or "")
        for name, words in self.sentiment.items():
            for word in words:
                text_word = str(word).strip()
                if text_word and text_word in text:
                    return str(name).strip(), THEME_SENTIMENT
        fallback = self._arbitrate([], hybk)
        if fallback:
            return fallback, "sector"
        for tag in tags or []:
            if tag in self.event_set:
                return THEME_OTHER, "other"
        if str(hybk or "").strip() in self.event_set:
            return THEME_OTHER, "other"
        if alias_ambiguous:
            return THEME_OTHER, "other"
        return THEME_OTHER, "other"

    def _arbitrate(self, owners, hybk):
        hbk = str(hybk or "").strip()
        if not hbk:
            return None
        mapped = self.resolve_alias(hbk)
        if not mapped:
            return None
        if not owners:
            return mapped[0]
        for candidate in mapped:
            if candidate in owners:
                return candidate
        return None


def resolve_theme(row, themes):
    resolver = ThemeResolver(themes)
    hybk = str(row.get("主线板块") or "").strip()
    reason = _clean_reason_text(row.get("涨停原因"))
    return resolver.classify(split_tags(reason), hybk, reason)


def _hybk_known(hybk, themes):
    owners = ThemeResolver(themes).resolve_alias(hybk)
    return bool(owners)


def strip_ignore(text, ignore):
    value = _clean_reason_text(text)
    words = set()
    for word in ignore or []:
        word = str(word).strip()
        if word:
            words.add(word)
    if not words:
        return value
    tags = split_tags(value)
    kept = [t for t in tags if t not in words]
    return REASON_SEPARATOR.join(kept)


def _board_count(text):
    matched = re.search(r"(\d+)天(\d+)板", str(text or ""))
    if matched:
        value = int(matched.group(2))
        if value >= 1:
            return value
    matched = re.search(r"(\d+)板", str(text or ""))
    if matched:
        value = int(matched.group(1))
        if value >= 1:
            return value
    return 1


def _transition(text):
    value = str(text or "").strip().replace(",", "").replace("，", "").replace("元", "")
    factor = 1.0
    if value.endswith("亿"):
        factor = 1e8
        value = value[:-1]
    elif value.endswith("万"):
        factor = 1e4
        value = value[:-1]
    if not value:
        return 0
    try:
        result = int(round(float(value) * factor))
    except (TypeError, ValueError, OverflowError):
        return 0
    return result if result > 0 else 0


def _seal_amount(value):
    amount = _transition(value)
    return amount if amount > 0 else 0


def _float_market_cap(value):
    try:
        cap = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    if cap != cap or cap <= 0:
        return None
    return cap


def _theme_reason(name, themes, theme_reasons):
    reason = str(theme_reasons.get(name) or "").strip()
    if reason:
        return reason, False
    return "{}{}".format(name, THEME_REASON_SUFFIX), True


def _lit_theme(name):
    return {"name": name, "type": "sector", "reason": "{}{}".format(
        name, THEME_REASON_SUFFIX)}


def _probe_missing_themes(df, themes, theme_reasons):
    canonical = themes.get("canonical") or {}
    used = set()
    if df is not None:
        for row in df.to_dict("records"):
            source = str(row.get("主线板块") or "").strip()
            if not source:
                continue
            for key, aliases in canonical.items():
                target = str(key).strip()
                if isinstance(aliases, (list, tuple)):
                    if source in [str(a).strip() for a in aliases]:
                        used.add(target)
                        break
                elif source == target:
                    used.add(target)
                    break
    missing = []
    for key in canonical:
        name = str(key).strip()
        if not name or name in used:
            continue
        reason = str(theme_reasons.get(name) or "").strip()
        if not reason:
            continue
        missing.append(_lit_theme(name))
        if len(missing) >= _PROBE_THEME_LIMIT:
            break
    return missing


def build_json_payload(df, target, themes, theme_reasons, seal_source="fund"):
    logger = logging.getLogger(LOGGER_NAME)
    themes = normalize_themes(themes)
    theme_order = []
    theme_type = {}

    def add_theme(name, kind):
        if name in theme_type:
            return
        theme_order.append(name)
        theme_type[name] = kind

    stocks = []
    stats = {
        "stocks": 0,
        "missing_seal": 0,
        "missing_cap": 0,
        "cap_dropped": 0,
        "reason_unknown": 0,
        "theme_other": 0,
        "theme_sentiment": 0,
        "ignore_hits": 0,
        "theme_unmapped": [],
        "hybk_seen": 0,
        "hybk_miss": 0,
        "hybk_unmapped": [],
        "is_delisting": 0,
    }

    if df is not None:
        for row in df.to_dict("records"):
            code = norm_code(row.get("代码"))
            if not code:
                continue
            name = str(row.get("名称") or "").strip()
            if not name:
                continue
            theme, kind = resolve_theme(row, themes)
            add_theme(theme, kind)
            if kind == "other":
                stats["theme_other"] += 1
            if kind == THEME_SENTIMENT:
                stats["theme_sentiment"] += 1
            if theme == THEME_OTHER:
                raw = str(row.get("主线板块") or "").strip()
                if raw and raw not in stats["theme_unmapped"]:
                    stats["theme_unmapped"].append(raw)
            hybk_raw = str(row.get("主线板块") or "").strip()
            if hybk_raw:
                stats["hybk_seen"] += 1
                if not _hybk_known(hybk_raw, themes):
                    stats["hybk_miss"] += 1
                    if hybk_raw not in stats["hybk_unmapped"]:
                        stats["hybk_unmapped"].append(hybk_raw)

            amount = _seal_amount(row.get("_seal_amount"))
            seal_fallback = amount <= 0
            if seal_fallback:
                stats["missing_seal"] += 1
                amount = 1

            cap = _float_market_cap(row.get("_float_market_cap"))
            if cap is None:
                stats["missing_cap"] += 1
            elif seal_fallback:
                cap = None
                stats["cap_dropped"] += 1

            reason = strip_ignore(row.get("涨停原因"), themes.get("ignore"))
            if reason != _clean_reason_text(row.get("涨停原因")):
                stats["ignore_hits"] += 1
            if not reason:
                reason = REASON_UNKNOWN
                stats["reason_unknown"] += 1
            tags = split_tags(reason) or [reason]

            is_delisting = "退" in name
            if is_delisting:
                stats["is_delisting"] += 1

            stock = {
                "code": code,
                "name": name,
                "board_count": _board_count(row.get("板数")),
                "seal_time": str(row.get("时间") or "").strip(),
                "seal_amount": amount,
                "float_market_cap": cap,
                "theme": theme,
                "reason": reason,
                "tags": tags,
                "is_delisting": is_delisting,
                "hybk": str(row.get("主线板块") or "").strip(),
                "theme_source": kind,
            }
            stocks.append(stock)

    if any(s["theme"] == THEME_OTHER for s in stocks):
        add_theme(THEME_OTHER, "other")

    prefix = {"sector": 0, THEME_SENTIMENT: 1, THEME_TYPE_PREFIX: 2, "other": 3}
    ordered = sorted(theme_order, key=lambda n: (prefix[theme_type[n]],))
    themes_out = []
    pending = 0
    for name in ordered:
        reason, is_placeholder = _theme_reason(name, themes, theme_reasons)
        pending += 1 if is_placeholder else 0
        themes_out.append({
            "name": name,
            "type": theme_type[name],
            "reason": reason,
        })
    stats["theme_reason_pending"] = pending
    stats["themes"] = len(themes_out)
    stats["stocks"] = len(stocks)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "trade_date": parse_date(target),
        "themes": themes_out,
        "stocks": stocks,
    }

    if stats["missing_seal"]:
        logger.warning(
            "封板资金字段 %s 缺失或非正，已按 1 兜底 %s 条（占比 %.1f%%）",
            seal_source, stats["missing_seal"],
            stats["missing_seal"] * 100.0 / max(1, stats["stocks"]),
        )
    if stats["missing_cap"]:
        logger.warning(
            "流通市值字段缺失 %s 条（占比 %.1f%%），对应封流比留空",
            stats["missing_cap"],
            stats["missing_cap"] * 100.0 / max(1, stats["stocks"]),
        )
    if stats["cap_dropped"]:
        logger.warning(
            "封板资金兜底为 1 的 %s 条记录，流通市值已同步置空以避免算出假封流比",
            stats["cap_dropped"],
        )
    if stats["reason_unknown"]:
        logger.warning("涨停原因为空，已填 %s 的条数: %s",
                       REASON_UNKNOWN, stats["reason_unknown"])
    if stats["theme_unmapped"]:
        logger.warning("题材未命中字典（已归入 %s）共 %s 个: %s",
                       THEME_OTHER, len(stats["theme_unmapped"]),
                       "、".join(stats["theme_unmapped"]))
    if stats["hybk_miss"]:
        ratio = stats["hybk_miss"] * 100.0 / max(1, stats["hybk_seen"])
        detail = "hybk 行业名未命中字典 %s / %s 只（%.1f%%），涉及 %s 个词: %s" % (
            stats["hybk_miss"], stats["hybk_seen"], ratio,
            len(stats["hybk_unmapped"]), "、".join(stats["hybk_unmapped"]))
        if (ratio >= HYBK_MISS_RATIO_WARN * 100.0
                or stats["hybk_miss"] >= HYBK_MISS_COUNT_WARN):
            logger.warning("字典覆盖告警: %s", detail)
        else:
            logger.info("字典覆盖: %s", detail)
    if stats["theme_sentiment"]:
        logger.info("情绪题材关键词命中 %s 条", stats["theme_sentiment"])
    if stats["ignore_hits"]:
        logger.info("噪声词已从涨停原因中剔除 %s 条", stats["ignore_hits"])
    if pending:
        logger.warning(
            "题材驱动逻辑未审校 %s 个，已用占位文本，待补 themes.json 的 reasons 段",
            pending,
        )
    return payload, stats


def _window_anchor():
    calendar = load_trade_calendar()
    ordered = sorted(calendar)
    if not ordered:
        return ordered, -1
    today = date.today().strftime("%Y-%m-%d")
    ref = prev_trade_date(today)
    pos = bisect_left(ordered, ref)
    if pos >= len(ordered) or ordered[pos] != ref:
        return ordered, len(ordered) - 1
    return ordered, pos


def window_bounds():
    ordered, ref_pos = _window_anchor()
    if ref_pos < 0:
        return "", ""
    start = max(0, ref_pos - ZT_WINDOW_DAYS + 1)
    return ordered[start], ordered[ref_pos]


def assert_in_window(date_str):
    target = parse_date(date_str)
    ordered, ref_pos = _window_anchor()
    if ref_pos < 0:
        raise DataNotReadyError("交易日历为空，无法判断东财保留窗口")
    pos = bisect_left(ordered, target)
    if pos >= len(ordered) or ordered[pos] != target:
        if target > ordered[-1]:
            logging.getLogger(LOGGER_NAME).warning(
                "交易日历仅覆盖至 %s，%s 超出日历范围，跳过窗口校验",
                ordered[-1], target,
            )
            return target
        raise DataNotReadyError(
            "{} 不在交易日历内，无法判断是否超出东财保留窗口".format(target)
        )
    offset = ref_pos - pos + 1
    if offset <= 0:
        raise DataNotReadyError(
            "{} 晚于当前交易日 {}，数据尚未发布".format(target, ordered[ref_pos])
        )
    if offset > ZT_WINDOW_DAYS:
        earliest, last = window_bounds()
        raise DataNotReadyError(
            "{} 超出东财涨停池保留窗口：仅支持最近约 {} 个交易日"
            "（当前可用 {} ~ {}）".format(
                target, ZT_WINDOW_DAYS, earliest, last
            )
        )
    return target


def run(date_str, boards=DEFAULT_BOARDS, drop_st=True, fallback=True,
        fill_reason=True, outdir=DATA_DIR, json_out=False):
    logger = setup_logger(LOGGER_NAME)
    started = time.time()
    target = parse_date(date_str)

    raw, err = fetch_zt_pool(target)
    if err:
        logger.warning("涨停池主源失败: %s", err)

    fallback_used = False
    if err or not raw:
        assert_in_window(target)
        if fallback:
            logger.info("涨停池主源为空，尝试同花顺兜底")
            ths_rows, ths_err = fetch_zt_pool_ths(target)
            if ths_rows:
                raw, err = ths_rows, ""
                fallback_used = True
                logger.warning("涨停池使用同花顺兜底，共 %s 条", len(ths_rows))
            else:
                logger.warning("涨停池兜底不可用: %s", ths_err or "返回 0 条")

    if not raw:
        raise SourceUnavailableError(
            "{} 涨停池无数据（主源与兜底均不可用）".format(target)
        )

    df, norm_stats = normalize_zt(raw)
    if norm_stats["duplicated"]:
        logger.info("涨停池按代码去重，丢弃重复 %s 条", norm_stats["duplicated"])
    if norm_stats["board_fallback"]:
        logger.info("板数字段降级使用 lbc 的条数: %s", norm_stats["board_fallback"])
    if norm_stats["dropped"]:
        logger.warning("涨停池丢弃无法解析的记录 %s 条", norm_stats["dropped"])

    raw_count = len(df)
    hybk_filled = 0
    if fallback_used:
        hybk_filled = fill_hybk_by_boards(df, load_themes(outdir=outdir))
    df = filter_boards(df, boards, "代码")
    board_filtered = len(df)
    if drop_st:
        df = filter_st(df, "名称")
    st_filtered = len(df)

    reason_filled = 0
    if fill_reason and fallback:
        if fallback_used:
            reason_filled = _count_reason(df)
            logger.info(
                "涨停原因来自同花顺兜底自带: 已填充 %s 条", reason_filled
            )
        else:
            mapping, reason_err = fetch_ths_reasons(target)
            if mapping:
                df["涨停原因"] = df["代码"].map(lambda c: mapping.get(c, ""))
                df["涨停原因"] = df["涨停原因"].fillna("")
                reason_filled = _count_reason(df)
                logger.info(
                    "涨停原因由同花顺补充 %s / %s 条（口径=同花顺涨停原因）",
                    reason_filled, len(df),
                )
            else:
                logger.warning(
                    "涨停原因补充不可用，第 6 列保持空串: %s",
                    reason_err or "无可用数据",
                )
        if len(df):
            coverage = reason_filled / len(df)
            if coverage < REASON_COVERAGE_MIN:
                logger.warning(
                    "涨停原因覆盖率 %.1f%% 低于阈值 %.0f%%（%s / %s 条），"
                    "第 6 列存在空白，请检查同花顺数据是否完整",
                    coverage * 100, REASON_COVERAGE_MIN * 100,
                    reason_filled, len(df),
                )

    df = sort_pool(df)
    final_count = len(df)

    excel_df = df[list(ZT_COLUMNS)]
    path = save_excel(excel_df, KIND_LIMIT_UP, target, outdir=outdir)

    json_path = ""
    json_stats = {}
    if json_out:
        themes = load_themes(outdir=outdir)
        theme_reasons = themes.get("reasons") or {}
        payload, json_stats = build_json_payload(df, target, themes, theme_reasons)
        json_path = save_json(payload, KIND_LIMIT_UP, target, outdir=outdir)
        logger.info(
            "涨停池 JSON 已写入 %s（题材 %s / 个股 %s / 缺失封单 %s / 待审题材 %s）",
            json_path, json_stats.get("themes"), json_stats.get("stocks"),
            json_stats.get("missing_seal"),
            json_stats.get("theme_reason_pending"),
        )

    elapsed = round(time.time() - started, 2)

    logger.info(
        "涨停池完成: 原始 %s → 板块 %s → 剔除ST %s → 涨停原因 %s → 主线板块回填 %s"
        " → 输出 %s | %s | %.2fs",
        raw_count, board_filtered, st_filtered, reason_filled, hybk_filled,
        final_count, path, elapsed,
    )

    return {
        "kind": KIND_LIMIT_UP,
        "date": target,
        "raw_count": raw_count,
        "board_filtered": board_filtered,
        "st_filtered": st_filtered,
        "final_count": final_count,
        "fallback_used": fallback_used,
        "fallback_supplement": reason_filled,
        "reason_filled": reason_filled,
        "hybk_filled": hybk_filled,
        "failed_count": 0,
        "board_fallback": norm_stats["board_fallback"],
        "duplicated": norm_stats["duplicated"],
        "path": path,
        "json_path": json_path,
        "json_stats": json_stats,
        "elapsed": elapsed,
    }


def load_local_excel(target, outdir=DATA_DIR):
    path = os.path.join(outdir, KIND_LIMIT_UP, "excel",
                        "{}.xlsx".format(parse_date(target)))
    if not os.path.exists(path):
        return None, path
    df = pd.read_excel(path, dtype=str)
    df = df.fillna("")
    return df, path


def rebuild_from_json(target, outdir=DATA_DIR):
    json_path = os.path.join(outdir, KIND_LIMIT_UP, "{}.json".format(target))
    if not os.path.exists(json_path):
        raise FileNotFoundError("本地 JSON 不存在: {}".format(json_path))
    with open(json_path, encoding="utf-8") as handle:
        doc = json.load(handle)
    rows = []
    for s in doc.get("stocks") or []:
        rows.append({
            "代码": s.get("code"),
            "名称": s.get("name"),
            "板数": "{}板".format(s.get("board_count") or 1),
            "时间": s.get("seal_time") or "",
            "主线板块": s.get("hybk") or "",
            "涨停原因": s.get("reason") or "",
            "_float_market_cap": s.get("float_market_cap"),
        })
    if not rows:
        raise ValueError("JSON 无个股记录，无法重算")
    df = pd.DataFrame(rows, dtype=str).fillna("")
    return df, json_path


_STOCK_ORDER = (
    "code", "name", "board_count", "seal_time", "seal_amount",
    "float_market_cap", "theme", "reason", "tags", "is_delisting",
    "hybk", "theme_source",
)


def _order_stock(stock):
    ordered = {}
    for key in _STOCK_ORDER:
        if key in stock:
            ordered[key] = stock[key]
    for key, value in stock.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def backfill_float_market_cap(target, outdir=DATA_DIR, dry_run=False):
    logger = setup_logger(LOGGER_NAME)
    date_str = parse_date(target)
    json_path = os.path.join(outdir, KIND_LIMIT_UP, "{}.json".format(date_str))
    if not os.path.exists(json_path):
        raise FileNotFoundError("本地 JSON 不存在: {}".format(json_path))
    with open(json_path, encoding="utf-8") as handle:
        doc = json.load(handle)
    stocks = doc.get("stocks") or []
    if not stocks:
        raise ValueError("{} 无个股记录，无法回填流通市值".format(date_str))

    rows, err = fetch_zt_pool_ths(date_str)
    if err:
        raise SourceUnavailableError("同花顺涨停池不可用: {}".format(err))

    cap_map = {}
    for item in rows:
        code = norm_code(item.get("c"))
        cap = _float_market_cap(item.get("currency_value"))
        if code and cap is not None:
            cap_map[code] = cap

    filled = skipped = dropped = 0
    missing = []
    for stock in stocks:
        code = norm_code(stock.get("code"))
        if stock.get("float_market_cap") is not None:
            skipped += 1
            continue
        if stock.get("seal_amount") == 1:
            stock["float_market_cap"] = None
            dropped += 1
            continue
        cap = cap_map.get(code)
        if cap is None:
            missing.append(code)
            stock["float_market_cap"] = None
            continue
        stock["float_market_cap"] = cap
        filled += 1

    doc["stocks"] = [_order_stock(s) for s in stocks]

    ratio = filled * 100.0 / len(stocks)
    if missing:
        logger.warning(
            "%s 同花顺未覆盖 %s / %s 只（占比 %.1f%%），对应封流比留空: %s",
            date_str, len(missing), len(stocks),
            len(missing) * 100.0 / len(stocks), "、".join(missing[:20]),
        )

    if not dry_run:
        save_json(doc, KIND_LIMIT_UP, date_str, outdir=outdir)

    logger.info(
        "流通市值回填 %s: 填充 %s / %s（%.1f%%）| 已存在跳过 %s | 兜底置空 %s | 未覆盖 %s%s",
        date_str, filled, len(stocks), ratio, skipped, dropped, len(missing),
        " [预演未写盘]" if dry_run else "",
    )
    return {
        "date": date_str,
        "stocks": len(stocks),
        "filled": filled,
        "skipped": skipped,
        "dropped": dropped,
        "missing": missing,
        "json": json_path,
    }


def rebuild_local(target, outdir=DATA_DIR, dry_run=False):
    logger = setup_logger(LOGGER_NAME)
    date_str = parse_date(target)
    json_path = os.path.join(outdir, KIND_LIMIT_UP, "{}.json".format(date_str))

    df, excel_path = load_local_excel(date_str, outdir=outdir)
    if df is not None:
        source = "xlsx"
    else:
        df, json_path = rebuild_from_json(date_str, outdir=outdir)
        source = "json"
        logger.info("%s 无 xlsx，改用 JSON 快照重算（依赖 hybk 字段）", date_str)

    previous = None
    if os.path.exists(json_path):
        with open(json_path, encoding="utf-8") as handle:
            previous = json.load(handle)
    prev_map = {}
    if previous:
        for s in previous.get("stocks") or []:
            prev_map[str(s.get("code"))] = s

    themes = load_themes(outdir=outdir)
    theme_reasons = themes.get("reasons") or {}
    payload, stats = build_json_payload(df, date_str, themes, theme_reasons)

    restored = 0
    cap_restored = 0
    for stock in payload["stocks"]:
        old = prev_map.get(stock["code"])
        if not old:
            continue
        amt = old.get("seal_amount")
        if isinstance(amt, (int, float)) and amt > 0:
            stock["seal_amount"] = amt
            restored += 1
        cap = old.get("float_market_cap")
        if isinstance(cap, (int, float)) and cap > 0:
            stock["float_market_cap"] = cap
            cap_restored += 1

    prev_other = sum(1 for s in (previous or {}).get("stocks") or []
                     if s.get("theme") == THEME_OTHER)
    new_other = stats["theme_other"]
    result = {
        "date": date_str,
        "stocks": stats["stocks"],
        "other_before": prev_other,
        "other_after": new_other,
        "seal_restored": restored,
        "cap_restored": cap_restored,
        "excel": excel_path if source == "xlsx" else "",
        "json": json_path,
        "source": source,
        "hybk_seen": stats["hybk_seen"],
        "hybk_miss": stats["hybk_miss"],
        "hybk_unmapped": stats["hybk_unmapped"],
    }

    if dry_run:
        logger.info(
            "重算预演 %s(%s): 兜底 %s -> %s | 封单保留 %s | 市值保留 %s | 未写盘",
            date_str, source, prev_other, new_other, restored, cap_restored,
        )
        return result, payload

    save_json(payload, KIND_LIMIT_UP, date_str, outdir=outdir)
    logger.info(
        "重算完成 %s(%s): 兜底 %s -> %s | 封单保留 %s | 市值保留 %s | 题材 %s / 个股 %s",
        date_str, source, prev_other, new_other, restored, cap_restored,
        stats["themes"], stats["stocks"],
    )
    return result, payload