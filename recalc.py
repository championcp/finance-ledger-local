# -*- coding: utf-8 -*-
"""派生值重算引擎（后端权威实现）。

与前端 web/index.html 的 recompute() 必须逐字同口径：
- 事实层：原始登记 base*、每笔流水（含「本笔份额」）、市场数据（净值 / 汇率）、
  用户从官方渠道登记的人工校正值；
- 派生层：当前市值余额、备注 share / mvAdjust —— 落库值，但每次写入时由本模块
  从事实重新推导后覆盖，绝不在旧派生值上做 ± 滚动。

人工校正的优先级：
- 净值校正按「净值日期」保护：自动净值日期不晚于校正日期时，校正值优先；
  只有日期严格更新的自动净值才允许覆盖。
- 份额 / 当前市值校正生成估值锚点：锚点日及以前的流水效力已包含在校正值里，
  不再重放；只重放交易日严格晚于锚点日的流水。
- 汇率校正按「牌价时间」保护，规则同净值；自动同步只写原始自动值，不覆盖校正值。

历史数据无 base* 留档：以当前落库份额/金额为冻结基准，历史流水不再重放（其效力
已在基准里），只重放带「本笔份额」事实的新流水，保证不迁移、不重复计数。
"""
import re
import json
import datetime
import email.utils

NAV_CATS = {"银行理财", "货币基金", "债券基金", "股票基金", "指数基金",
            "股票", "债券", "保险理财"}
TXN_DIR = {"利息": 1, "分红": 1, "存入": 1, "转入": 1, "买入": 1,
           "卖出": -1, "取出": -1, "转出": -1, "费用": -1}
TXN_SHARE_TYPES = {"买入", "卖出"}


def _num(v):
    try:
        n = float(v)
        return n if n == n else 0.0
    except (TypeError, ValueError):
        return 0.0


def date_key(v):
    """统一归一成 YYYY-MM-DD，兼容 ISO 日期与 RFC1123 牌价时间。"""
    if not v:
        return ""
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    m = re.match(r"^\d{4}-\d{2}-\d{2}", s)
    if m:
        return m.group(0)
    try:
        return email.utils.parsedate_to_datetime(s).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def parse_meta(rec):
    raw = rec.get("备注", "") or ""
    if isinstance(raw, dict):          # 兼容 {text:...} 包裹（前端 probe 传法）
        raw = raw.get("text", "") or raw.get("memo", "")
    try:
        o = json.loads(raw)
        if isinstance(o, dict):
            return o
    except (ValueError, TypeError):
        pass
    return {}


def correction(meta, key):
    """读取一条人工校正事实；无效返回 None。"""
    c = meta.get(key)
    if not isinstance(c, dict):
        return None
    value = c.get("value", "")
    if value in (None, ""):
        return None
    try:
        float(value)
    except (TypeError, ValueError):
        return None
    return {"value": float(value),
            "asOf": date_key(c.get("asOf") or c.get("navDate") or c.get("date")),
            "at": str(c.get("at") or ""),
            "source": str(c.get("source") or ""),
            "note": str(c.get("note") or "")}


def effective_nav(meta):
    """返回当前应使用的 (净值, 净值日期)。校正时点及更早受保护。"""
    nav = meta.get("nav", "")
    nav_date = date_key(meta.get("navDate"))
    c = correction(meta, "navCorrection")
    if not c:
        return _num(nav), nav_date
    auto_raw = meta.get("autoNav", "")
    auto = _num(auto_raw) if auto_raw not in (None, "") else _num(nav)
    auto_date = date_key(meta.get("autoNavDate") or meta.get("navDate"))
    if not auto_date or auto_date <= c["asOf"]:
        return c["value"], c["asOf"] or nav_date
    return _num(auto) if auto > 0 else _num(nav), auto_date


def auto_nav_allowed(meta, auto_date):
    """自动净值日期是否严格晚于人工校正日期。"""
    c = correction(meta, "navCorrection")
    if not c:
        return True
    d = date_key(auto_date)
    return bool(d) and d > c["asOf"]


def effective_rate(rec):
    """汇率表记录的当前有效汇率：校正时点及更早受保护。"""
    cur = _num(rec.get("兑人民币汇率"))
    c_rate = rec.get("校正汇率")
    if c_rate in (None, ""):
        return cur
    c_date = date_key(rec.get("校正牌价时间") or rec.get("校正日期"))
    auto_date = date_key(rec.get("自动牌价时间") or rec.get("牌价时间"))
    if not auto_date or auto_date <= c_date:
        return _num(c_rate)
    return cur


def auto_rate_allowed(rec, auto_date):
    """自动牌价时间是否严格晚于人工校正日期。"""
    c_rate = rec.get("校正汇率")
    if c_rate in (None, ""):
        return True
    d = date_key(auto_date)
    c_date = date_key(rec.get("校正牌价时间") or rec.get("校正日期"))
    return bool(d) and d > c_date


def _txn_date(t):
    for key in ("交易日", "日期", "date"):
        v = t.get(key)
        if isinstance(v, dict):
            v = v.get("date") or v.get("text") or ""
        d = date_key(v)
        if d:
            return d
    return ""


def _belongs(t, rid, name):
    note = t.get("备注", "") or ""
    try:
        o = json.loads(note) if isinstance(note, str) else note
        if isinstance(o, dict) and o.get("orphan"):
            return False
    except (ValueError, TypeError):
        pass
    pid = t.get("期次ID") or ""
    if isinstance(pid, dict):
        pid = pid.get("text") or ""
    if pid:
        return pid == rid
    return (t.get("关联资产") or "") == name


def _apply(mine, predicate):
    """返回 (份额变化, 资金调整变化)；predicate 决定重放哪些流水。"""
    ds = da = 0.0
    for t in mine:
        if not predicate(_txn_date(t)):
            continue
        ty = str(t.get("类型", "") or "")
        if isinstance(ty, dict):
            ty = ty.get("select") or ""
        d = TXN_DIR.get(ty, 0)
        if ty in TXN_SHARE_TYPES:
            raw = t.get("本笔份额")
            if isinstance(raw, dict):
                raw = raw.get("number") or raw.get("text")
            if raw not in (None, ""):
                ds += d * _num(raw)
        else:
            da += d * _num(t.get("金额"))
    return ds, da


def recompute(rec, txn, nav=None):
    """从事实重算派生值。txn 为全部流水列表；nav 为空时取生效净值。
    返回 (最新金额, 最新份额字符串, 资金调整)。"""
    rid = rec.get("record_id") or rec.get("_id") or ""
    name = rec.get("名称", "") or ""
    cat = str(rec.get("分类", "") or "").strip()
    meta = parse_meta(rec)
    if nav is None:
        nav, _ = effective_nav(meta)
    mine = [t for t in txn if _belongs(t, rid, name)]

    # 历史数据（无 base* 留档）：落库份额/金额即冻结基准，已含老流水效力，
    # 不再整段重放；只重放「带结算键且尚未结算」的新流水。结算后键写入资产
    # 备注 appliedTxns，后续重算不再重复计入，保证幂等。新数据沿用买入日基准。
    is_legacy = meta.get("baseShare", "") == "" or (
        cat not in NAV_CATS and meta.get("baseAmount", "") == "")
    applied = meta.get("appliedTxns") or []
    def _key(t):
        k = t.get("结算键", "")
        if isinstance(k, dict):
            k = k.get("text") or ""
        return k
    replay = [t for t in mine if _key(t) and _key(t) not in applied] if is_legacy else mine

    share_c = correction(meta, "shareCorrection")
    value_c = correction(meta, "valueCorrection")
    anchors = [c["asOf"] for c in (share_c, value_c) if c and c["asOf"]]
    anchor = max(anchors) if anchors else ""

    # 余额固定型：没有份额/净值，市值锚点直接作为基准
    if cat not in NAV_CATS:
        if value_c:
            amt = value_c["value"]
            if anchor:
                ds, da = _apply(replay, lambda d: bool(d) and d > anchor)
                # 余额型无份额变化，只认资金流水
                amt += da
        else:
            base = _num(meta["baseAmount"]) if meta.get("baseAmount", "") != "" else _num(rec.get("当前市值余额"))
            amt = base
            for t in replay:
                ty = t.get("类型", "") or ""
                if isinstance(ty, dict):
                    ty = ty.get("select") or ""
                amt += TXN_DIR.get(str(ty), 0) * _num(t.get("金额"))
        return round(max(0.0, amt), 2), "", 0.0

    # 净值型：无锚点时从冻结基准 + 未结算新流水起算；有锚点时从锚点重新起算
    base_share = _num(meta.get("share")) if is_legacy else _num(meta.get("baseShare"))

    if not anchor:
        share = base_share
        adjust = _num(meta.get("mvAdjust")) if is_legacy else 0.0
        ds, da = _apply(replay, lambda d: True)
        share += ds
        adjust += da
        share = max(0.0, share)
        amt = max(0.0, share * nav + adjust) if share > 0 else 0.0
        return round(amt, 2), ("%g" % share), round(adjust, 6)

    # 锚点日及以前：流水效力已包含在人工校正值里；只重放之后的日子
    if is_legacy:
        before_share = base_share
        before_adj = _num(meta.get("mvAdjust"))
    else:
        ds_before, da_before = _apply(replay, lambda d: bool(d) and d <= anchor)
        before_share = base_share + ds_before
        before_adj = da_before
    share = share_c["value"] if share_c else before_share
    if value_c:
        nav_c = correction(meta, "navCorrection")
        nav_at_anchor = nav_c["value"] if nav_c and nav_c["asOf"] and nav_c["asOf"] <= anchor else nav
        adjust = value_c["value"] - share * nav_at_anchor
    else:
        adjust = before_adj

    ds_after, da_after = _apply(replay, lambda d: bool(d) and d > anchor)
    share = max(0.0, share + ds_after)
    adjust += da_after
    amt = max(0.0, share * nav + adjust) if share > 0 else 0.0
    return round(amt, 2), ("%g" % share), round(adjust, 6)
