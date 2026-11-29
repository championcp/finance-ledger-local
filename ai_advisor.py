# -*- coding: utf-8 -*-
"""AI 处置建议（本机调用大模型 API）。

隐私边界：
- 发送给模型的持仓含产品名称、机构等公开信息（用于判断到期处置），以及
  编号、分类、金额、年化、持有期；**绝不含使用者填写的备注**，也不含归属人、
  产品代码。字段白名单 + 纵深校验双重拦截；API key 只存本机 data/ 目录。
- 候选产品全部来自公开披露页面（天天基金），每条带数据日期和原始链接，
  由使用者自行到销售机构核实。模型只能从候选清单里挑，不得编造产品。

对外接口：
- public_config() / save_config()：配置读写（密钥脱敏回传、推荐参数回传）
- advise(payload)：生成建议，返回 dict（含 candidates / ai / prefs / error）
- save_last() / load_last()：最后一次建议的本机缓存（只存结果与标签映射，
  不含备注/持仓原始明细），供页面重开后恢复；文件在 data/ 下已 gitignore

推荐参数：统一放在 PREF_SPEC 规格表里（当前只有 maxRisk）。以后新增参数
只需加一项规格 + 前端加一个控件，配置读写与校验自动覆盖。
"""
import os
import re
import json
import html
import time
import datetime
import urllib.request
import urllib.parse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "ai_config.json")
LAST_PATH = os.path.join(DATA_DIR, "ai_last_advice.json")   # 最后一次建议（本机缓存）

DEFAULT_MODEL = "deepseek-chat"
DEFAULT_ENDPOINT = "https://api.deepseek.com/chat/completions"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"
MONEY_URL = "https://fund.eastmoney.com/HBJJ_pjsyl.html"
BOND_API = "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNRank"
FUND_PAGE = "https://fund.eastmoney.com/%s.html"
CACHE_TTL = 3600          # 候选产品缓存 1 小时，避免频繁请求公开页面
HTTP_TIMEOUT = 20
LLM_TIMEOUT = 90

# 系统提示词默认值：可在「设置 → AI 设置」里改写，调整推荐口径不必改代码。
# {{MAX_RISK}} 是运行时占位符，生成建议时替换为当前选择的风险等级上限；
# 其余规则作为普通文本保存，使用者可按需增删。空配置一律回退到这份默认。
DEFAULT_SYSTEM_PROMPT = (
    "你是谨慎的家庭理财顾问，服务于使用者本人的本地台账。\n"
    "严格规则：\n"
    "1) 只依据给定持仓摘要和候选产品清单分析，禁止编造清单外的产品名称、代码或收益率；\n"
    "2) 候选清单里的收益率是公开页面历史数据，要提醒不代表未来收益；\n"
    "3) 不承诺保本或确定收益，不给具体买入价位；\n"
    "4) 持仓摘要含产品名称和机构等公开信息，但绝不含使用者填写的备注；不要追问身份或索取私人信息；\n"
    "5) 优先推荐可以在银行渠道（手机银行、银行柜台或银行代销）购买的理财产品："
    "在收益和风险相近时优先选择银行系或银行代销的产品，并在理由里点明购买渠道；"
    "无法确认渠道时提醒使用者向销售机构核实，不得编造“银行可买”的结论；\n"
    "6) 只输出 JSON，不要 Markdown 或解释性前后缀；\n"
    "7) 字符串中的英文双引号必须转义，或直接用中文引号，禁止出现未转义的 ASCII 引号；\n"
    "8) 推荐产品风险等级上限：{{MAX_RISK}}；候选清单已按此过滤，禁止推荐超过该等级的产品；"
    "等级是按产品类型保守估算的，必须提醒使用者以销售机构披露为准；\n"
    "9) 对已过期或 30 天内到期的持仓，必须逐笔在 maturityDecisions 中给出明确决策："
    "decision 只能是「续期」「换产品」「赎回」之一；换产品时 alternativeCode 必须从 candidates 里选；"
    "理由要对比当前年化、候选收益、风险等级与到期时间；没有到期日或超过 30 天才到期的不要写进来。"
)

# 推荐参数规格：新增参数只在这里加一项，前端加一个控件即可；
# 配置的默认、校验、回传都会自动覆盖，不必再改 advise() 的骨架。
PREF_SPEC = {
    "maxRisk": {
        "label": "推荐产品最高风险等级",
        "default": "R5",                       # R5 = 不限，保持原有行为
        "options": ["R1", "R2", "R3", "R4", "R5"],
        "hint": "R5 为不限；风险等级是按产品类型的保守估算，以销售机构披露为准。",
    },
}
DEFAULT_PREFS = {k: v["default"] for k, v in PREF_SPEC.items()}
RISK_ORDER = {"R1": 1, "R2": 2, "R3": 3, "R4": 4, "R5": 5}

# 持仓字段白名单：只有这些键允许出本机。备注、归属人、产品代码等一律不在其中。
_ALLOWED_HOLDING_KEYS = {"key", "name", "org", "category", "amountCny",
                         "annualPct", "holdingDays", "dueInDays"}

_CACHE = {"at": 0.0, "items": [], "errors": []}


# ---------------------------------------------------------------- 配置
def _normalize_prefs(raw):
    """只接受规格表内的参数与合法取值，避免脏配置影响筛选。"""
    out = dict(DEFAULT_PREFS)
    if isinstance(raw, dict):
        for k, spec in PREF_SPEC.items():
            if raw.get(k) in spec["options"]:
                out[k] = raw[k]
    return out


def load_config():
    cfg = {"api_key": "", "model": DEFAULT_MODEL, "endpoint": DEFAULT_ENDPOINT,
           "prefs": dict(DEFAULT_PREFS), "systemPrompt": DEFAULT_SYSTEM_PROMPT}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            obj = json.load(f)
        for k in ("api_key", "model", "endpoint"):
            if obj.get(k):
                cfg[k] = str(obj[k]).strip()
        cfg["prefs"] = _normalize_prefs(obj.get("prefs"))
        cfg["systemPrompt"] = str(obj.get("systemPrompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    except (OSError, ValueError, TypeError):
        pass
    # 环境变量优先级更高，便于不把密钥写进文件
    env = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env:
        cfg["api_key"] = env
    return cfg


def public_config():
    cfg = load_config()
    key = cfg["api_key"]
    masked = (key[:4] + "*" * max(0, len(key) - 8) + key[-4:]) if len(key) > 10 else ("*" * len(key))
    return {"configured": bool(key), "model": cfg["model"], "endpoint": cfg["endpoint"],
            "maskedKey": masked, "prefs": cfg["prefs"], "prefSpec": PREF_SPEC,
            "systemPrompt": cfg["systemPrompt"], "defaultSystemPrompt": DEFAULT_SYSTEM_PROMPT}


def save_config(api_key=None, model="", endpoint="", prefs=None, system_prompt=None):
    """api_key=None 表示不改动密钥；空字符串表示清除；'****' 视为未修改。
    prefs 支持部分更新，未提供的参数沿用原值。
    system_prompt=None 表示不改动；空字符串表示恢复默认；其余为自定义文本。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    cfg = load_config()
    model = str(model or "").strip() or DEFAULT_MODEL
    endpoint = str(endpoint or "").strip() or DEFAULT_ENDPOINT
    if api_key is not None:
        key = str(api_key).strip()
        if key and set(key) != {"*"}:
            cfg["api_key"] = key
        elif key == "":
            cfg["api_key"] = ""
    cfg["model"] = model
    cfg["endpoint"] = endpoint
    if isinstance(prefs, dict):
        merged = dict(cfg["prefs"])
        for k, spec in PREF_SPEC.items():
            if prefs.get(k) in spec["options"]:
                merged[k] = prefs[k]
        cfg["prefs"] = merged
    if system_prompt is not None:
        # 空文本回退默认，避免提示词被清空后模型失去约束
        cfg["systemPrompt"] = str(system_prompt).strip()[:8000] or DEFAULT_SYSTEM_PROMPT
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    return public_config()


# ---------------------------------------------------------------- 建议缓存
# 只落盘渲染所需的结果与"编号→产品名"映射，不写备注、不写原始持仓明细。
# 即使文件被误读，也不会泄露使用者填写的私人备注。
_LAST_SAFE_KEYS = ("summary", "findings", "actions", "maturityDecisions",
                   "alternatives", "risks")


def save_last(payload):
    """保存最后一次建议。payload = {res, labels, owner, at}，仅保留白名单字段。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    res = payload.get("res") if isinstance(payload, dict) else None
    res = res if isinstance(res, dict) else {}
    ai = res.get("ai") if isinstance(res.get("ai"), dict) else {}
    clean_ai = {}
    for k in _LAST_SAFE_KEYS:
        if k in ai:
            clean_ai[k] = ai[k]
    labels = payload.get("labels") if isinstance(payload.get("labels"), dict) else {}
    # 标签只保留 "H编号 -> 产品名" 的字符串，杜绝夹带备注等复杂结构
    clean_labels = {}
    for k, v in labels.items():
        if re.match(r"^H\d{1,3}$", str(k)) and isinstance(v, str):
            clean_labels[str(k)] = v[:120]
    obj = {
        "at": str(payload.get("at") or res.get("at") or "")[:32],
        "owner": str(payload.get("owner") or "汇总")[:60],
        "ok": bool(res.get("ok")),
        "prefs": res.get("prefs") if isinstance(res.get("prefs"), dict) else {},
        "errors": [str(x) for x in (res.get("errors") or [])][:10],
        "dataAt": str(res.get("dataAt") or "")[:32],
        "candidates": [{k: x.get(k) for k in
                        ("code", "name", "type", "risk", "riskNote", "yieldLabel",
                         "date", "source", "sourceName") if k in x}
                       for x in (res.get("candidates") or [])
                       if isinstance(x, dict)][:20],
        "ai": clean_ai,
        "labels": clean_labels,
    }
    with open(LAST_PATH, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(LAST_PATH, 0o600)
    except OSError:
        pass
    return {"saved": True, "at": obj["at"]}


def load_last():
    """读取本机缓存的最后一次建议；损坏或不存在时返回 {"last": None}。"""
    try:
        with open(LAST_PATH, encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and obj.get("at"):
            return {"last": obj}
    except (OSError, ValueError, TypeError):
        pass
    return {"last": None}


# ---------------------------------------------------------------- 抓候选产品
def _get(url, encoding="utf-8", headers=None):
    h = {"User-Agent": UA, "Accept": "*/*"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, method="GET")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read().decode(encoding, "ignore")


def _text(cell):
    """表格单元格可能带 <span>/<a> 标签，先还原成纯文本再解析。"""
    return html.unescape(re.sub(r"<[^>]+>", "", str(cell or ""))).strip()


def _num(v):
    try:
        s = _text(v).replace("%", "").replace(",", "").strip()
        return float(s) if s not in ("", "--", "-") else None
    except (TypeError, ValueError):
        return None


def _recent(date_str, days=12):
    if not date_str or len(date_str) < 10:
        return False
    try:
        d = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d")
    except ValueError:
        return False
    return 0 <= (datetime.datetime.now() - d).days <= days


def _risk_estimate(item):
    """公开数据里没有官方风险评级，这里按产品类型做保守估算，仅用于筛选。

    债券基金可能含权益/可转债仓位，按 R3（中风险）保守处理；这样设成 R2 时
    不会被误当成低风险推荐。页面同时标注"以销售机构披露为准"。
    """
    t = str(item.get("type") or "")
    if t.startswith("货币基金"):
        return "R1", "按货币基金类型估算（通常低风险），以销售机构披露为准"
    if t.startswith("债券基金"):
        return "R3", "债券基金可能含权益/转债仓位，按较高等级保守估算，以销售机构披露为准"
    return "R4", "未能识别产品类型，按较高等级保守估算，以销售机构披露为准"


def _within_risk(items, max_risk):
    limit = RISK_ORDER.get(max_risk, 5)
    return [x for x in items if RISK_ORDER.get(x.get("risk"), 5) <= limit]


def fetch_money_funds():
    """货币基金：天天基金公开每日收益表，取 7 日年化较高者。"""
    raw = _get(MONEY_URL, encoding="gbk")
    m = re.search(r"数据日期\s*<br\s*/?>\s*(\d{4}-\d{2}-\d{2})", raw, re.I)
    data_date = m.group(1) if m else datetime.date.today().isoformat()
    out = []
    for code, row in re.findall(r'<tr[^>]*id="tr(\d{6})"[^>]*>(.*?)</tr>', raw, re.S | re.I):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
        if len(cells) < 13:
            continue
        name_m = re.search(r'<a[^>]*href="[^"]*?/%s\.html"[^>]*>(.*?)</a>' % code, row, re.S | re.I)
        name = html.unescape(re.sub(r"<[^>]+>", "", name_m.group(1))).strip() if name_m else ""
        if not name:
            continue
        y7 = _num(cells[6])
        setup = _text(cells[12])
        # 万份收益、7日年化都要有；年化异常高（>5%）或成立不足 90 天的不推荐
        if y7 is None or not (0 < y7 <= 5):
            continue
        if _num(cells[5]) is None:
            continue
        try:
            if setup and (datetime.date.fromisoformat(data_date) - datetime.date.fromisoformat(setup)).days < 90:
                continue
        except ValueError:
            pass
        item = {
            "code": code, "name": name, "type": "货币基金（非存款，7日年化为滚动短窗数据）",
            "yield": round(y7, 4), "yieldLabel": "7日年化 %.4f%%" % y7,
            "date": data_date, "source": FUND_PAGE % code, "sourceName": "天天基金·货币基金每日收益",
        }
        item["risk"], item["riskNote"] = _risk_estimate(item)
        out.append(item)
    out.sort(key=lambda x: -x["yield"])
    return out[:10], data_date


def fetch_bond_funds():
    """债券基金：天天基金公开排行接口，取近一年收益合理、规模不过低者。"""
    qs = urllib.parse.urlencode({
        "FundType": "31", "SortColumn": "SYL_1N", "Sort": "desc",
        "pageIndex": "1", "pageSize": "30", "plat": "Android",
        "appType": "ttjj", "product": "EFund", "Version": "1",
        "deviceid": "finance-ledger-local",
    })
    obj = json.loads(_get(BOND_API + "?" + qs, headers={"Referer": "https://fund.eastmoney.com/"}))
    out = []
    for x in (obj.get("Datas") or []):
        code = str(x.get("FCODE") or "")
        name = str(x.get("SHORTNAME") or "").strip()
        date = str(x.get("FSRQ") or "")
        y1 = _num(x.get("SYL_1N"))
        scale = _num(x.get("ENDNAV")) or 0
        if not code or not name or not _recent(date):
            continue
        if y1 is None or not (0 < y1 < 15):        # 债券基金近一年 >15% 极可能是数据异常
            continue
        if "可转债" in name or scale < 2e8:
            continue
        item = {
            "code": code, "name": name, "type": "债券基金（风险高于货币基金，部分含转债/股票仓位，需核实风险等级）",
            "yield": round(y1, 2), "yieldLabel": "近1年 %.2f%%" % y1,
            "date": date, "scale": scale,
            "source": FUND_PAGE % code, "sourceName": "天天基金·债券基金排行",
        }
        item["risk"], item["riskNote"] = _risk_estimate(item)
        out.append(item)
    out.sort(key=lambda x: -x["yield"])
    return out[:8]


def candidates(force=False):
    """带 1 小时缓存的候选池；单个来源失败不影响另一个。"""
    now = time.time()
    if not force and _CACHE["at"] and now - _CACHE["at"] < CACHE_TTL and _CACHE["items"]:
        return _CACHE["items"], _CACHE["errors"], _CACHE["at"]
    items, errors = [], []
    for fn in (fetch_money_funds, fetch_bond_funds):
        try:
            res = fn()
            rows = res[0] if isinstance(res, tuple) else res   # 货币源额外返回数据日期
            items.extend(rows)
        except Exception as e:
            errors.append("%s：%s（%s）" % (fn.__name__, type(e).__name__, e))
    if not items:
        return [], errors, now
    _CACHE.update({"at": now, "items": items, "errors": errors})
    return items, errors, now


# ---------------------------------------------------------------- 模型调用
def _clean_json(text):
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    first, last = s.find("{"), s.rfind("}")
    if first >= 0 and last > first:
        s = s[first:last + 1]
    return s


def _repair_json(text):
    """修复模型常见的 JSON 小错误：字符串里未转义的英文引号/控制字符、末尾多余逗号。"""
    s = _clean_json(text)
    out, in_str, esc = [], False, False
    i = 0
    while i < len(s):
        ch = s[i]
        if in_str:
            if esc:
                out.append(ch); esc = False; i += 1; continue
            if ch == "\\":
                out.append(ch); esc = True; i += 1; continue
            if ch == '"':
                k = i + 1
                while k < len(s) and s[k] in " \t\r\n":
                    k += 1
                # 后面是 JSON 结构符才认为是字符串结束，否则是值里面的引号
                if k < len(s) and s[k] in ',:}]':
                    in_str = False; out.append('"')
                else:
                    out.append('\\"')
                i += 1; continue
            if ch in "\r\n\t":
                out.append("\\n" if ch == "\n" else "\\t" if ch == "\t" else "")
            else:
                out.append(ch)
            i += 1; continue
        if ch == '"':
            in_str = True; out.append(ch)
        elif ch in "\r\n\t":
            out.append(" ")
        else:
            out.append(ch)
        i += 1
    return re.sub(r",\s*([}\]])", r"\1", "".join(out))


def _parse_model(text):
    """先严格解析，失败后用修复版再试，仍失败才报错。"""
    last = None
    for candidate in (_clean_json(text), _repair_json(text)):
        try:
            return json.loads(candidate)
        except Exception as e:
            last = e
    raise ValueError("模型返回内容不是合法 JSON（%s）" % last)


def _save_bad_response(text):
    """解析失败时留一份原始返回在本机，便于定位模型输出问题（只含匿名内容）。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, "ai_last_response.txt"), "w", encoding="utf-8") as f:
            f.write((text or "")[:20000])
    except OSError:
        pass


def _local_ai(holdings, items):
    """模型反复返回坏格式时的本机兜底：结构化规则建议 + 真实候选产品，不假装是 AI 写的。"""
    idle = [h for h in holdings if h["category"] == "活期"]
    idle_sum = sum(h["amountCny"] for h in idle)
    low = [h for h in holdings if h["annualPct"] is not None and 0 <= h["annualPct"] < 0.015]
    # 与页面「到期提醒」同口径：已过期（负数）+ 30 天内到期
    due = [h for h in holdings if h["dueInDays"] is not None and h["dueInDays"] <= 30]
    findings = []
    if idle_sum:
        findings.append("活期约 ¥%.2f，按持有期看收益偏低，可先留出应急额度再考虑闲置部分。" % idle_sum)
    if low:
        findings.append("有 %d 笔年化低于 1.5%%，编号：%s。" % (len(low), "、".join(x["key"] for x in low[:8])))
    if due:
        findings.append("有 %d 笔已过期或 30 天内到期，需先定续期 / 换产品 / 赎回（编号：%s）。" %
                        (len(due), "、".join(x["key"] for x in due[:8])))
    pool = due[:2] + low[:3] + idle[:1]
    seen, actions = set(), []
    for h in pool:
        if h["key"] in seen:
            continue
        seen.add(h["key"])
        if h["category"] == "活期":
            action = "留出应急金后，分批比较现金管理类产品"
        elif h["dueInDays"] is not None and h["dueInDays"] <= 30:
            action = "到期前按续期 / 换产品 / 赎回三个方向逐一比较"
        else:
            action = "核对费后收益，必要时用候选清单做同类比较"
        actions.append({"key": h["key"], "action": action,
                        "reason": "金额 ¥%.2f，年化 %s，距到期 %s 天" %
                                  (h["amountCny"],
                                   ("%.2f%%" % (h["annualPct"] * 100)) if h["annualPct"] is not None else "未填",
                                   h["dueInDays"] if h["dueInDays"] is not None else "未填"),
                        "priority": 1 if h["dueInDays"] is not None and h["dueInDays"] <= 30 else 2})
    # 到期决策：兜底也给出明确的三选一，避免降级后只剩"去比较"的提醒
    maturity = []
    for h in due[:6]:
        days, ann = h["dueInDays"], h["annualPct"]
        alt = items[0] if items else None
        if days < 0:
            decision = "赎回"
            reason = "已过到期日 %d 天，先确认资金到账与实际金额，再决定去向。" % abs(days)
        elif ann is not None and ann < 0.015 and alt:
            decision = "换产品"
            reason = "当前年化 %.2f%% 偏低，公开候选清单中收益更高；请核实风险等级、起购门槛与到账时间。" % (ann * 100)
        else:
            decision = "续期"
            reason = "当前收益尚可，续作前核实续期条款与到账安排。"
        alt_code = alt["code"] if (decision == "换产品" and alt) else ""
        maturity.append({"key": h["key"], "decision": decision, "reason": reason,
                         "alternativeCode": alt_code,
                         "alternativeName": alt["name"] if alt_code else ""})
    return {
        "summary": "模型返回格式异常，以下为本机规则给出的检查方向（可稍后重试获得完整分析）。",
        "findings": findings[:4] or ["持仓信息不足，建议先补齐购买日和年化数据。"],
        "actions": actions[:6],
        "maturityDecisions": maturity,
        "alternatives": [{"code": x["code"],
                          "why": "公开候选清单中收益较高，风险等级按类型估算为 %s，请以销售机构披露为准；还需核实起购门槛和到账时间" % x.get("risk", "未标注")}
                         for x in items[:3]],
        "risks": ["候选收益率为公开页面历史数据，不代表未来，也不保本。",
                  "兜底建议未考虑你的风险偏好和应急金需求，请自行判断。"],
    }


def _assert_no_private_fields(payload):
    """纵深防御：持仓白名单外的字段（尤其备注）绝不允许出本机。"""
    for h in (payload.get("holdings") or []):
        if isinstance(h, dict) and set(h.keys()) - _ALLOWED_HOLDING_KEYS:
            raise ValueError("检测到不允许外传的私人字段，已中止请求")


def _render_system_prompt(cfg, payload):
    """渲染系统提示词：配置文本原样使用，只替换内置占位符。
    {{MAX_RISK}} 与推荐参数联动，改提示词时不必手动同步风险等级。"""
    tpl = str((cfg or {}).get("systemPrompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    max_risk = str(((payload or {}).get("prefs") or {}).get("maxRisk") or "R5")
    return tpl.replace("{{MAX_RISK}}", max_risk)


def _call_llm(payload, cfg):
    _assert_no_private_fields(payload)
    system = _render_system_prompt(cfg, payload)
    user = json.dumps({
        "说明": "持仓编号对应使用者自己的资产；alternatives 必须从 candidates 中选取，code 必须原样返回；"
             "maturityDecisions 只列已过期或 30 天内到期的持仓，其余不要写。",
        "持仓": payload.get("holdings", []),
        "活期占比": payload.get("cashRatio"),
        "推荐参数": {"最高风险等级": (payload.get("prefs") or {}).get("maxRisk", "R5"),
                 "说明": "候选清单已按此过滤，风险等级为按类型估算，以销售机构披露为准"},
        "候选产品": payload.get("candidates", []),
        "输出结构": {
            "summary": "一句话结论",
            "findings": ["结构性问题，最多4条"],
            "actions": [{"key": "持仓编号", "action": "处置方向", "reason": "理由", "priority": 1}],
            "maturityDecisions": [{"key": "持仓编号", "decision": "续期|换产品|赎回",
                                   "reason": "决策依据", "alternativeCode": "换产品时的候选代码，其余留空"}],
            "alternatives": [{"code": "候选产品代码", "why": "为什么更合适，含风险提醒"}],
            "risks": ["必须提醒的风险，最多3条"],
        },
    }, ensure_ascii=False)
    body = json.dumps({
        "model": cfg["model"], "temperature": 0.2, "stream": False,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(cfg["endpoint"], data=body, method="POST", headers={
        "Authorization": "Bearer " + cfg["api_key"], "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
        obj = json.loads(resp.read().decode("utf-8", "ignore"))
    return obj["choices"][0]["message"]["content"]


def _sanitize_ai(ai, candidates, max_risk="R5", holding_keys=None):
    """把模型输出收敛到结构化白名单，剔除清单外或超风险上限的产品（防编造、防越界）。"""
    allowed = {x["code"]: x for x in candidates}
    risk_limit = RISK_ORDER.get(max_risk, 5)
    known_keys = set(holding_keys or [])
    if not isinstance(ai, dict):
        ai = {}

    def lines(key, n=6):
        v = ai.get(key) or []
        if isinstance(v, str):
            v = [v]
        return [str(x).strip() for x in v if str(x).strip()][:n]

    actions = []
    for a in (ai.get("actions") or []):
        if not isinstance(a, dict):
            continue
        key = str(a.get("key") or "").strip()
        if not key:
            continue
        actions.append({
            "key": key[:8], "action": str(a.get("action") or "").strip()[:200],
            "reason": str(a.get("reason") or "").strip()[:300],
            "priority": int(a.get("priority") or 3) if str(a.get("priority") or "3").isdigit() else 3,
        })
    alts = []
    for a in (ai.get("alternatives") or []):
        if not isinstance(a, dict):
            continue
        code = str(a.get("code") or "").strip()
        hit = allowed.get(code)
        if not hit:
            continue     # 模型编造的候选直接丢弃
        if RISK_ORDER.get(hit.get("risk"), 5) > risk_limit:
            continue     # 超过使用者设定的风险上限，同样丢弃
        alts.append({"code": code, "name": hit["name"], "type": hit["type"],
                     "risk": hit.get("risk", ""), "riskNote": hit.get("riskNote", ""),
                     "yieldLabel": hit["yieldLabel"], "date": hit["date"],
                     "source": hit["source"], "sourceName": hit["sourceName"],
                     "why": str(a.get("why") or "").strip()[:300]})
    maturity = []
    for m in (ai.get("maturityDecisions") or []):
        if not isinstance(m, dict):
            continue
        key = str(m.get("key") or "").strip()[:8]
        decision = str(m.get("decision") or "").strip()
        if key not in known_keys or decision not in ("续期", "换产品", "赎回"):
            continue
        hit = allowed.get(str(m.get("alternativeCode") or "").strip())
        if hit and RISK_ORDER.get(hit.get("risk"), 5) > risk_limit:
            hit = None
        if decision == "换产品":
            if not hit:
                continue     # 没有合法候选支撑的换产品建议直接丢弃
            alt_code = hit["code"]
        else:
            alt_code = ""
        maturity.append({"key": key, "decision": decision,
                         "reason": str(m.get("reason") or "").strip()[:300],
                         "alternativeCode": alt_code,
                         "alternativeName": hit["name"] if hit else ""})
    return {
        "summary": str(ai.get("summary") or "").strip()[:300],
        "findings": lines("findings", 4),
        "actions": sorted(actions, key=lambda x: x["priority"])[:8],
        "maturityDecisions": maturity[:10],
        "alternatives": alts[:6],
        "risks": lines("risks", 3),
    }


# ---------------------------------------------------------------- 主流程
def advise(payload):
    payload = payload or {}
    holdings = []
    for h in (payload.get("holdings") or [])[:60]:
        if not isinstance(h, dict):
            continue
        # 白名单：产品名/机构等公开信息允许发出；备注、归属人、代码、私人标记
        # 一律不在名单内，前端即使传了也会被丢弃。
        holdings.append({
            "key": str(h.get("key") or "")[:8],
            "name": str(h.get("name") or "")[:60],
            "org": str(h.get("org") or "")[:60],
            "category": str(h.get("category") or "")[:20],
            "amountCny": round(float(h.get("amountCny") or 0), 2),
            "annualPct": (round(float(h.get("annualPct")), 3)
                          if h.get("annualPct") is not None else None),
            "holdingDays": int(h.get("holdingDays") or 0),
            "dueInDays": (int(h.get("dueInDays"))
                          if h.get("dueInDays") is not None else None),
        })
    try:
        ratio = round(float(payload.get("cashRatio") or 0), 4)
    except (TypeError, ValueError):
        ratio = 0.0

    items, fetch_errors, at = candidates()
    cfg = load_config()
    prefs = cfg["prefs"]
    max_risk = prefs["maxRisk"]
    all_items = items
    items = _within_risk(items, max_risk)     # 按推荐参数过滤真实候选池
    safe_payload = {"holdings": holdings, "cashRatio": ratio, "prefs": prefs,
                    "candidates": [{k: x[k] for k in ("code", "name", "type", "yieldLabel",
                                                      "date", "source", "risk", "riskNote")}
                                   for x in items]}
    out = {"ok": False, "ai": None, "candidates": items, "prefs": prefs, "errors": [],
           "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "dataAt": datetime.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M:%S")}
    out["errors"].extend(fetch_errors)
    if not all_items:
        out["errors"].append("公开产品数据暂时抓不到，请稍后重试")
    elif not items:
        out["errors"].append("当前「最高风险等级 %s」下没有候选产品，可在「⚙ 设置 → AI 设置」调整后重试。" % max_risk)
    if not cfg["api_key"]:
        out["errors"].append("还没有配置大模型 API key，请在「⚙ 设置 → AI 设置」里填写")
        return out
    ai, last_raw = None, ""
    for attempt in range(3):
        try:
            last_raw = _call_llm(safe_payload, cfg)
        except Exception as e:
            out["errors"].append("AI 调用失败：%s: %s（请核对密钥、模型名与额度）" % (type(e).__name__, e))
            break
        try:
            ai = _parse_model(last_raw)
            break
        except Exception as e:
            if attempt == 2:
                _save_bad_response(last_raw)
                out["fallback"] = True
                out["errors"].append("模型连续 3 次返回格式异常（%s），已改用本机规则生成建议；原始返回已存到 data/ai_last_response.txt。" % e)
                ai = _local_ai(holdings, items)
    if ai is None:
        if not out["errors"]:
            out["errors"].append("AI 未返回可用建议，请稍后重试")
        return out
    # 只允许对与页面同口径的临期持仓做到期决策，非临期的即使模型写了也丢弃
    due_keys = {h["key"] for h in holdings
                if h["dueInDays"] is not None and h["dueInDays"] <= 30}
    out["ai"] = _sanitize_ai(ai, items, max_risk, due_keys)
    out["ok"] = bool(out["ai"]["summary"] or out["ai"]["actions"] or out["ai"]["alternatives"])
    if not out["ok"]:
        out["errors"].append("模型返回内容为空或格式不符，请稍后重试")
    return out
