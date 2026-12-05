# -*- coding: utf-8 -*-
"""净值抓取：按资产台账登记的跟踪代码，逐个抓取最新净值。

数据源按产品自动路由（看备注 JSON 的 src「产品来源」字段，前端下拉写入）：
- src="汇丰基金" → 汇丰投资单公开报价接口（代销基金，见 hsbc_fund_fetch.py）；
- src="浙银等其他银行理财" → 中国理财网（需 regCode，见 chinawealth_fetch.py）；
- src="中银理财" → 中银理财官网；
- 旧数据无 src 时按 regCode 是否 C/Z 开头兼容推断。
中银官网：https://www.bocwm.cn/webApi/cms/productNetWorth/getNetWorthByCode
（该接口按日期升序返回，取最后一条才是最新净值）。

中国理财网按产品登记编码直查，**不需要份额代码 / 销售代码**：因此登记了合法登记编码
（C 或 Z 开头 + 13 位数字）的产品，净值代码为空也照常抓取，不会被「未登记净值代码」拦下。

抓到的净值写回「备注」JSON 的 autoNav / autoNavDate（自动原始值），
再按人工校正优先级决定生效净值 nav / navDate：校正日期及更早的自动净值不得覆盖，
只有净值日期严格晚于校正日期的自动数据才生效。随后把生效净值喂给 recalc.recompute()
从事实重新推导当前市值（派生值重算，不在旧值上滚动）；份额与买入日原始登记值一律不动。
不写市值快照、不生成历史曲线；每次成功更新或受保护跳过都写操作留痕。
"""
import os
import json
import time
import datetime
import urllib.request

import storage
import recalc

API = "https://www.bocwm.cn/webApi/cms/productNetWorth/getNetWorthByCode"
TIMEOUT = 20
DEFAULT_ALIAS = {"ZYD3202A": "QQGPJUSDRKI"}

# 单轮同步总时长上限（秒）。中国理财网串行 + 6s 保守间隔 + 重试，产品多时一轮可能
# 超过两分钟，前端会一直等。超限后剩余产品本轮不再抓取，标为「本轮超时」，
# 不计入失败——下次同步继续。
BUDGET_SEC = 240

# 产品之间的固定间隔（秒）。实测（2026-12-05）中国理财网在 2.5s 间隔下连续约 7 次请求
# 就开始返回 code=-1「验证失败」；单靠 chinawealth_fetch 内部的 CALL_GAP 不够，
# 因为中银/汇丰等其他来源的产品不经过它。这里统一在产品之间留出保守间隔，
# 宁可一轮慢一点，也不要把来源撞进风控。
PRODUCT_GAP = 6.0

# 只有净值型产品才做净值抓取；存款/存单/房产/负债等余额固定类没有净值，
# 即使历史数据里误填了代码或份额，也必须跳过，避免前端一直显示「待更新」。
NAV_CATS = {"银行理财", "货币基金", "债券基金", "股票基金", "指数基金",
            "股票", "债券", "保险理财"}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAPPING_FILE = os.path.join(BASE_DIR, "mapping.json")


def load_alias():
    alias = dict(DEFAULT_ALIAS)
    if os.path.exists(MAPPING_FILE):
        try:
            with open(MAPPING_FILE, encoding="utf-8") as f:
                alias.update(json.load(f))
        except Exception:
            pass
    return alias


def _get(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_nav(code, retries=2):
    """走中银理财官网抓取。返回 (净值, 日期, 币种)；失败返回 (None, None, None)。"""
    url = "%s?productCode=%s&pageNo=1&pageSize=10" % (API, code)
    for attempt in range(retries + 1):
        try:
            d = _get(url)
            data = d.get("data") or []
            if not data:
                return None, None, None
            latest = data[-1]  # 升序：最后一条才是最新
            nv = latest.get("shareNetWorth")
            return (float(nv) if nv not in (None, "") else None,
                    latest.get("releaseDate"),
                    latest.get("currency"))
        except Exception:
            if attempt < retries:
                time.sleep(1.5)
            else:
                return None, None, None
    return None, None, None


def fetch_for(rec, code, meta):
    """按产品登记的来源路由数据源。

    按备注 JSON 的 src（产品来源）显式路由：汇丰基金 / 浙银等其他银行理财 /
    中银理财。旧数据无 src 时按 regCode 是否 Z 开头兼容推断。
    返回 (净值, 日期, 币种, 错误原因)。
    """
    src = str(meta.get("src", "") or "").strip()
    reg_code = str(meta.get("regCode", "") or "").strip()

    # 1) 显式来源优先（前端「产品来源」下拉写入）。
    if src == "汇丰基金":
        try:
            import hsbc_fund_fetch
        except Exception as e:
            return None, None, None, "汇丰基金模块不可用：%s" % e
        nv, d, cur = hsbc_fund_fetch.fetch_nav(code)
        return nv, d, cur, ("" if nv is not None else hsbc_fund_fetch.last_error())
    if src == "浙银等其他银行理财":
        if not reg_code:
            return None, None, None, "浙银等其他银行理财缺少产品登记编码（C 或 Z 开头）"
        try:
            import chinawealth_fetch
        except Exception as e:
            return None, None, None, "中国理财网模块不可用：%s" % e
        nv, d, cur = chinawealth_fetch.fetch_nav(code, reg_code)
        return nv, d, cur, ("" if nv is not None else chinawealth_fetch.last_error())
    if src == "中银理财":
        nv, d, cur = fetch_nav(code)
        return nv, d, cur, ("" if nv is not None else "中银理财官网未查到该产品净值")

    # 2) 兼容旧数据（无 src）：C/Z 开头的合法登记编码走中国理财网。
    #    误填成销售代码/份额代码（非 C/Z 开头）时回退中银官网，避免刷新失败。
    if reg_code and reg_code.upper().startswith(("Z", "C")):
        try:
            import chinawealth_fetch
        except Exception as e:
            return None, None, None, "中国理财网模块不可用：%s" % e
        nv, d, cur = chinawealth_fetch.fetch_nav(code, reg_code)
        return nv, d, cur, ("" if nv is not None else chinawealth_fetch.last_error())
    nv, d, cur = fetch_nav(code)
    return nv, d, cur, ("" if nv is not None else "中银理财官网未查到该产品净值")


def parse_meta(raw):
    return recalc.parse_meta({"备注": raw})


def track_code(rec, alias):
    """确定用于抓取的官网份额代码。

    优先级与前端 navTrack 保持一致：销售代码命中别名映射时优先用官网代码，
    否则才用备注里手填的 track，最后回退销售代码本身。
    """
    meta = parse_meta(rec.get("备注", ""))
    sale = rec.get("产品代码型号", "") or ""
    return alias.get(sale) or meta.get("track") or sale


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return datetime.date.today().strftime("%Y-%m-%d")


def run(verbose=True, budget_sec=BUDGET_SEC, on_progress=None, gap=PRODUCT_GAP):
    """跑一轮净值同步。

    on_progress(event)：可选回调，每步推送进度，供前端做逐行「更新中」动画。
      event = {"phase": "plan"|"item", "index": i, "total": n, "name": ...,
               "status": "pending"|"fetching"|"ok"|"fail"|"skip", "msg": ...}
      plan 事件先给出全部待处理产品（status=pending），之后每个产品先发
      status=fetching，抓完再发最终状态。
    gap：产品之间的固定间隔（秒），保守值，避免把来源撞进风控。
    """
    storage.init_db()
    alias = load_alias()
    assets = storage.query("assets")
    results = []
    started = time.time()
    total = len(assets)

    def _emit(phase, idx, name, status, msg=""):
        if on_progress:
            try:
                on_progress({"phase": phase, "index": idx, "total": total,
                             "name": name, "status": status, "msg": msg})
            except Exception:
                pass  # 进度回调绝不能影响抓取主流程

    # 先把整轮计划推给前端，让每行立刻进入「等待中」而不是空白
    _emit("plan", 0, "", "pending")
    for idx, rec in enumerate(assets):
        name = rec.get("名称", "")
        status = str(rec.get("状态", "") or "").strip()
        if status in ("已结清", "已赎回"):
            results.append({"name": name, "status": "skip",
                            "msg": "历史期次（%s）已归档，跳过净值刷新" % status})
            _emit("item", idx, name, "skip", results[-1]["msg"])
            continue
        cat = str(rec.get("分类", "") or "").strip()
        if cat not in NAV_CATS:
            results.append({"name": name, "status": "skip",
                            "msg": "余额固定类（%s）无净值，已跳过" % (cat or "未分类")})
            _emit("item", idx, name, "skip", results[-1]["msg"])
            continue
        # 总时长上限：本轮已超时就不再发起新的外网请求，剩余产品留待下次同步。
        # 不计入失败——这不是产品本身的问题。
        elapsed = time.time() - started
        if budget_sec and elapsed > budget_sec:
            results.append({"name": name, "status": "skip",
                            "msg": "本轮同步已用时 %d 秒，超出上限 %d 秒，未抓取；下次同步继续"
                                   % (elapsed, budget_sec)})
            _emit("item", idx, name, "skip", results[-1]["msg"])
            continue
        code = track_code(rec, alias)
        meta = parse_meta(rec.get("备注", ""))
        share = meta.get("share", "")
        # 手工维护净值模式：其他银行理财且无有效登记编码（C/Z + 13 位数字）→ 不自动抓取、不计失败。
        # 这类产品净值由用户在「改」里按银行 App 填，市值=份额×净值，保存时已算好。
        src = str(meta.get("src", "") or "").strip()
        reg = str(meta.get("regCode", "") or "").strip()
        try:
            import chinawealth_fetch as _cw
            has_reg = _cw.is_valid_reg(reg)
        except Exception:
            has_reg = reg.upper().startswith(("Z", "C"))
        if src == "浙银等其他银行理财" and not has_reg:
            results.append({"name": name, "status": "skip",
                            "msg": "其他银行理财手工维护净值，跳过自动抓取"})
            _emit("item", idx, name, "skip", results[-1]["msg"])
            continue
        # 中国理财网按登记编码直查不依赖份额代码 / 销售代码（见 fetch_nav_by_reg）。
        # 因此有合法登记编码时，即使净值代码为空也必须放行——否则「只填了登记编码」
        # 的产品会永远停在「未登记净值代码」，永远抓不到净值。
        # 仅对确实会路由到中国理财网的来源放行：中银理财 / 汇丰基金仍必须有净值代码。
        reg_only = has_reg and src in ("浙银等其他银行理财", "")
        if not code and not reg_only:
            results.append({"name": name, "status": "skip", "msg": "未登记净值代码"})
            _emit("item", idx, name, "skip", "未登记净值代码")
            continue

        # 即将真正发起外网请求：先告诉前端这一行「更新中」，再留出产品间间隔
        _emit("item", idx, name, "fetching", "")
        if gap and idx:
            time.sleep(gap)

        nv, nvdate, cur, err = fetch_for(rec, code, meta)
        if nv is None:
            # 「暂无净值（上次确认）」是中国理财网记忆期内的零请求短路，
            # 不是本轮失败——归为 skip，避免列表上出现红色报错。
            remembered = "暂无净值（上次确认）" in (err or "")
            results.append({"name": name, "status": "skip" if remembered else "fail",
                            "code": code,
                            "msg": ("未取到净值：" + err) if err else "未取到净值"})
            _emit("item", idx, name, "skip" if remembered else "fail", err or "")
            continue

        # 自动抓到的值先存原始字段；只有净值日期严格晚于人工校正日期，才允许成为生效净值
        old_nav = meta.get("nav", "") or "未登记"
        allowed = recalc.auto_nav_allowed(meta, nvdate)
        meta["autoNav"] = str(nv)
        if nvdate:
            meta["autoNavDate"] = str(nvdate)[:10]
        protected = False
        if allowed:
            meta["nav"] = str(nv)
            if nvdate:
                meta["navDate"] = str(nvdate)[:10]
        else:
            c = recalc.correction(meta, "navCorrection") or {}
            protected = True
        note = json.dumps(meta, ensure_ascii=False)

        old_mv = float(rec.get("当前市值余额", 0) or 0)
        share_f = float(share) if str(share).strip() not in ("", "None") else 0
        # 派生值重算：按生效净值从事实重新推导市值/份额/调整，不在旧市值上做 ± 滚动。
        # 份额归零、人工校正锚点都由同一引擎处理。
        rec_with_nav = dict(rec)
        rec_with_nav["备注"] = note
        new_mv, new_share, new_adjust = recalc.recompute(rec_with_nav, storage.query("txn"))
        updates = {"备注": note, "更新日期": today(), "当前市值余额": new_mv}
        storage.update("assets", rec["record_id"], updates)

        detail = ("自动净值 %s（日期 %s）未覆盖人工校正 %s（日期 %s），保持生效净值 %s"
                  % (nv, nvdate or "未给出", c.get("source") or "人工登记",
                     c.get("asOf") or "未给出", old_nav)) if protected else (
                  "净值 %s → %s（净值日期 %s），市值 %s → %s（份额 %s，含资金调整 %s）"
                  % (old_nav, nv, nvdate or "未给出", old_mv, new_mv, share_f, new_adjust))
        storage.add("audit", {
            "时间": {"text": now_str()},
            "操作对象": {"text": "资产/" + name},
            "动作": {"select": "净值更新" if not protected else "人工校正保护"},
            "变更详情": {"text": detail},
            "操作人": {"text": "自动抓取"},
        })
        results.append({
            "name": name, "status": "skip" if protected else "ok", "code": code,
            "nav": nv, "date": nvdate, "currency": cur, "share": share_f,
            "old_mv": old_mv, "new_mv": new_mv,
            "msg": ("净值日期未晚于人工校正日期，已保留校正值" if protected else ""),
        })
        _emit("item", idx, name, "skip" if protected else "ok",
              results[-1]["msg"] or ("净值 %s（%s）" % (nv, nvdate or "")))
        if verbose:
            prefix = "[PROTECTED]" if protected else "[OK]"
            print("%s %s | %s | 净值 %s → %s (%s) | 市值 %.2f -> %.2f" %
                  (prefix, name, code, old_nav, nv, nvdate, old_mv, new_mv))
    return results


if __name__ == "__main__":
    rs = run()
    ok = sum(1 for r in rs if r["status"] == "ok")
    print("\n完成：成功 %d / 共 %d 条" % (ok, len(rs)))
