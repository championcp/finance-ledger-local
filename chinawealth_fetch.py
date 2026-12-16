# -*- coding: utf-8 -*-
"""净值抓取：中国理财网（银行业理财信息登记系统）公开披露接口。

用途：中银理财官网查不到的产品（如浙银理财）走这里。
接口：https://xinxipilu.chinawealth.com.cn/lcxp-platService/product/getNetValueList

接口非明文开放，请求体 AES-256-ECB 加密、附 RSA 签名与时间戳/随机数校验；
握手参数（AES 密钥、签名私钥）由公开接口 /m/n 与 /product/getInitData 自动取得，
无需登录、无凭据。密钥/私钥按进程缓存（TTL 内复用），避免触发限频与验证码。

查询优先用「产品登记编码」直接查（推荐，只需一个标识）：
- prodRegCode：产品登记编码，公募 C+13 位数字（银行资管部产品）或 Z+13 位数字（理财子公司产品），
  共 14 位，登记在备注 JSON 的 regCode。按此码查 getProductList 可直接拿到 subShareValue/subShareDate，
  不依赖份额码。注意部分现金管理类产品虽已登记但净值字段为空，此时无法自动抓取。
- subShareCode：份额代码，仅作为兜底（getNetValueList 需份额码+登记码都精确匹配，很多产品没有份额码）。

只写正数净值；失败返回 (None, None, None) 并可通过 last_error() 取到原因。
"""
import os
import re
import json
import time
import base64
import hashlib
import random
import string
import datetime
import threading
import urllib.request

BASE = "https://xinxipilu.chinawealth.com.cn/lcxp-platService"
TIMEOUT = 25
TTL = 1800          # 握手缓存 30 分钟
CALL_GAP = 6.0      # 业务请求最小间隔（秒）。
# 实测（2026-12-05）：间隔 2.5 秒连续请求约 7 次后接口开始返回 code=-1「验证失败」，
# 一轮 10 个浙银类产品必然撞风控。放大到 6 秒后单轮请求密度降到原来的 42%。
RETRIES = 2

# 风控熔断：一旦接口返回「验证失败」/验证码类拒绝，本进程内后续请求直接短路，
# 不再逐个产品去撞接口。风控是账户级（按来源 IP）而非按产品，继续请求只会延长封禁。
# **熔断有到期时间**：到期后进入「半开」，放行一次试探请求——成功即完全解除，
# 再次撞风控则重新熔断并把时长拉长一档（30 → 60 → 120 分钟封顶）。
# 只在进程内生效，不落盘——重启 App 即立即恢复。
_RISK_GUARD = {"tripped": False, "reason": "", "until": 0.0, "hits": 0,
               "probing": False}
_RISK_STEPS = (1800, 3600, 7200)

# 半开试探令牌按线程记：外层入口（fetch_nav）拿到试探权后，内层嵌套调用
# （fetch_nav_by_reg）必须放行，否则试探永远走不通；其他线程仍被挡住，
# 避免多个产品同时去撞接口。
_TLS = threading.local()

# 这些原因属于「已拿到确定答案」，重试不会有任何不同结果，必须立即返回，
# 否则每个产品白等 CALL_GAP*(1+2) 秒，8 个产品就是一分钟以上。
_DEFINITIVE = ("暂未披露净值", "未查到该登记编码对应的产品", "登记编码格式不对")

_SESSION = {"key": None, "priv": None, "at": 0.0, "err": ""}
_LAST_CALL = [0.0]

# 冷却：接口被拒后进入冷却期，冷却内所有业务请求（含按名称反查）直接短路。
# 冷却时长随连续失败次数递增（30s → 60s → 120s，封顶 300s），成功一次即清零。
# 只在进程内生效，不落盘——重启 App 即恢复尝试。
_COOLDOWN = {"until": 0.0, "fails": 0}
_COOLDOWN_STEPS = (30, 60, 120, 300)

# 「该产品暂无净值」记忆：避免每轮同步都为同一批抓不到的产品白打接口。
# **必须有到期时间**：新发产品今天没披露、明天可能就披露了，永久跳过等于永久丢失。
# 两种口径区分对待：
#   - "undisclosed"：接口查得到产品、但净值字段为空（新品未披露 / 现金管理类）
#     → 6 小时后自动重试，尽快接住新品披露。
#   - "structural"：兜底接口有大量净值记录、但 shareNetVal 全为空字符串
#     （美元现金管理类等结构性不披露单位净值）→ 24 小时后重试一次。
# 手动点「立即同步」(force) 与重启 App 都会清空记忆，立刻重试。
_NO_NAV = {}
_NO_NAV_TTL = {"undisclosed": 6 * 3600, "structural": 24 * 3600}
_NO_NAV_LOCK = threading.Lock()

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    "Origin": "https://xinxipilu.chinawealth.com.cn",
    "Referer": "https://xinxipilu.chinawealth.com.cn/",
    "Content-Type": "application/json;charset=UTF-8",
    "Accept": "application/json, text/plain, */*",
}


def _crypto():
    """延迟导入加密库：未安装时不影响其余模块，只让本数据源不可用。"""
    from Crypto.PublicKey import RSA
    from Crypto.Cipher import AES, PKCS1_v1_5
    from Crypto.Util.Padding import pad
    from Crypto.Signature import pkcs1_15
    from Crypto.Hash import SHA256
    return RSA, AES, PKCS1_v1_5, pad, pkcs1_15, SHA256


def last_error():
    return _SESSION.get("err", "")


def cooldown_left():
    """冷却剩余秒数（0 表示未在冷却）。"""
    return max(0.0, _COOLDOWN["until"] - time.time())


def _clear_cooldown():
    _COOLDOWN.update({"until": 0.0, "fails": 0})


def _enter_cooldown():
    """接口被拒后进入冷却，时长随连续失败次数递增。返回本次冷却秒数。"""
    # 试探请求若没撞风控但也没成功（如 503），本次试探结束，允许下次到期再试
    _release_probe()
    n = _COOLDOWN["fails"]
    _COOLDOWN["fails"] = n + 1
    sec = _COOLDOWN_STEPS[min(n, len(_COOLDOWN_STEPS) - 1)]
    _COOLDOWN["until"] = time.time() + sec
    return sec


def _cooldown_block():
    """冷却期内短路。返回 True 表示本次不应发起请求。"""
    left = cooldown_left()
    if left <= 0:
        return False
    _SESSION["err"] = "中国理财网冷却中（还需 %d 秒），上次请求被拒；请稍后再试" % (int(left) + 1)
    return True


def risk_tripped():
    """本进程是否仍处于风控熔断期内（到期后进入半开，会放行一次试探）。"""
    return _RISK_GUARD["tripped"] and time.time() < _RISK_GUARD["until"]


def risk_retry_in():
    """熔断剩余秒数（0 表示未熔断或已到期可试探）。"""
    if not _RISK_GUARD["tripped"]:
        return 0.0
    return max(0.0, _RISK_GUARD["until"] - time.time())


def _risk_block():
    """入口熔断检查。返回 True 表示本次不该发起请求（原因已写入 _SESSION['err']）。

    熔断期内零请求短路；到期后放行**一次**试探（probing），试探撞风控会重新熔断并
    把时长拉长一档，试探成功则完全解除。这样既不会让 8 个产品逐个去撞接口，
    也不会因为进程一直开着就永远不再尝试——服务常驻时熔断必须能自己恢复。
    """
    if not _RISK_GUARD["tripped"]:
        return False
    if getattr(_TLS, "probing", False):
        return False  # 本线程已持有试探令牌（外层入口已放行），嵌套调用直接放行
    left = risk_retry_in()
    if left > 0:
        _SESSION["err"] = ("中国理财网风控未解除（%s），约 %d 分钟后自动重试；"
                           "重启 App 可立即恢复" % (_RISK_GUARD["reason"],
                                              int(left // 60) + 1))
        return True
    if _RISK_GUARD["probing"]:
        _SESSION["err"] = "中国理财网风控试探中，请稍后再试"
        return True
    _RISK_GUARD["probing"] = True
    _TLS.probing = True
    return False


def _release_probe():
    """本次试探结束（无论结果），释放线程令牌。"""
    _RISK_GUARD["probing"] = False
    _TLS.probing = False


def _clear_risk():
    _release_probe()
    _RISK_GUARD.update({"tripped": False, "reason": "", "until": 0.0, "hits": 0})


def reset_risk_guard():
    """手动解除风控熔断与冷却（一般不需要：熔断会到期自动试探，重启 App 即恢复）。"""
    _clear_risk()
    _clear_cooldown()


def remember_no_nav(reg, kind="undisclosed"):
    """记住「该登记编码暂无净值」，到期自动重试。kind: undisclosed / structural。"""
    code = str(reg or "").strip().upper()
    if not code:
        return 0
    ttl = _NO_NAV_TTL.get(kind, _NO_NAV_TTL["undisclosed"])
    with _NO_NAV_LOCK:
        _NO_NAV[code] = {"until": time.time() + ttl, "kind": kind}
    return ttl


def no_nav_left(reg):
    """该登记编码的「暂无净值」记忆剩余秒数；0 表示没记住或已到期（可重试）。"""
    code = str(reg or "").strip().upper()
    with _NO_NAV_LOCK:
        e = _NO_NAV.get(code)
        if not e:
            return 0.0
        left = e["until"] - time.time()
        if left <= 0:
            _NO_NAV.pop(code, None)
            return 0.0
        return left


def forget_no_nav(reg=None):
    """清空记忆（reg 为空则全清）。手动「立即同步」与成功抓到净值时调用。"""
    with _NO_NAV_LOCK:
        if reg is None:
            _NO_NAV.clear()
        else:
            _NO_NAV.pop(str(reg or "").strip().upper(), None)


def _is_risk_control(out):
    """接口是否返回了风控/验证码类拒绝。"""
    msg = str((out or {}).get("msg", "") or "")
    return any(k in msg for k in ("验证失败", "验证码", "频繁", "拒绝访问"))


def _trip_risk(reason):
    hits = _RISK_GUARD["hits"] + 1
    sec = _RISK_STEPS[min(hits - 1, len(_RISK_STEPS) - 1)]
    _release_probe()
    _RISK_GUARD.update({"tripped": True, "reason": reason,
                        "until": time.time() + sec, "hits": hits})


def _post(path, body, headers=None):
    req = urllib.request.Request(
        BASE + path, data=body.encode(), headers={**_HEADERS, **(headers or {})},
        method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def _encrypt(plain, aes_key):
    """AES-256-ECB 加密 + 时间戳/随机数/签名头。返回 (密文, 请求头)。"""
    RSA, AES, _PKCS, pad, _SIG, _SHA = _crypto()
    ct = base64.b64encode(
        AES.new(aes_key, AES.MODE_ECB).encrypt(pad(plain.encode("utf-8"), 16))
    ).decode()
    ts = str(int(time.time() * 1000))
    nonce = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(10))
    sign = hashlib.sha256(
        ("data=%s&nonce=%s&timestamp=%s&signKey=hold?fish:palm" % (ct, nonce, ts)).encode()
    ).hexdigest()
    return ct, {"X-Nonce": nonce, "X-Timestamp": ts, "X-Sign": sign}


def _handshake(force=False):
    """取 AES 密钥与签名私钥，TTL 内复用。"""
    now = time.time()
    if not force and _SESSION["key"] and now - _SESSION["at"] < TTL:
        return _SESSION["key"], _SESSION["priv"]
    RSA, _AES, PKCS1_v1_5, _pad, _SIG, _SHA = _crypto()
    # 1) 客户端生成 RSA 公私钥，服务端用公钥加密 AES 密钥后回传
    k = RSA.generate(1024)
    pub = base64.b64encode(k.publickey().export_key(format="DER")).decode()
    wrapped = base64.b64decode(_post("/m/n", pub).strip())
    aes_key = base64.b64decode(PKCS1_v1_5.new(k).decrypt(wrapped, None))
    # 2) getInitData 返回签名私钥（PEM 文本用空格代替换行）
    ct, h = _encrypt("{}", aes_key)
    init = json.loads(_post("/product/getInitData", ct, h))
    pem = "".join(re.findall(r"[A-Za-z0-9+/=]{20,}", init.get("data", "")))
    priv = RSA.import_key(base64.b64decode(pem))
    _SESSION.update({"key": aes_key, "priv": priv, "at": now})
    return aes_key, priv


def _call(path, params, sign=True):
    """发起一次业务请求（加密 body + 可选 RSA 签名），返回 dict。"""
    RSA, _AES, _PKCS, _pad, pkcs1_15, SHA256 = _crypto()
    aes_key, priv = _handshake()
    plain = json.dumps(params, separators=(",", ":"), ensure_ascii=False)
    ct, h = _encrypt(plain, aes_key)
    if sign:
        h["signature"] = base64.b64encode(
            pkcs1_15.new(priv).sign(SHA256.new(plain.encode("utf-8")))
        ).decode()
    gap = CALL_GAP - (time.time() - _LAST_CALL[0])
    if gap > 0:
        time.sleep(gap)
    out = json.loads(_post(path, ct, h))
    _LAST_CALL[0] = time.time()
    return out


def is_valid_reg(code):
    """产品登记编码是否合法：C/Z + 13 位数字，共 14 位（不区分大小写）。"""
    return bool(re.match(r"^[CZ]\d{13}$", str(code or "").strip(), re.I))


def fetch_nav_by_reg(prod_reg_code, retries=RETRIES):
    """按产品登记编码查询净值（推荐路径，只需一个标识，不依赖份额码）。

    用 getProductList 以 prodRegCode 精确查询，直接返回 subShareValue/subShareDate。
    公募产品登记码 C+13 位（银行资管部）或 Z+13 位（理财子公司）均可。
    返回 (净值float, 日期str, 币种str)；失败返回 (None, None, None)。
    """
    _SESSION["err"] = ""
    reg = str(prod_reg_code or "").strip()
    if not is_valid_reg(reg):
        _SESSION["err"] = "产品登记编码格式不对（应为 C 或 Z 开头 + 13 位数字）"
        return None, None, None
    # 「暂无净值」记忆期内：零请求短路。到期自动重试，新品披露后能自己接上。
    left = no_nav_left(reg)
    if left > 0:
        _SESSION["err"] = ("该产品暂无净值（上次确认），约 %d 小时后自动重试；"
                           "点「立即同步」可立刻重试" % (int(left // 3600) + 1))
        return None, None, None
    # 风控熔断：本进程仍在熔断期内则不再逐个产品去撞接口，避免延长封禁；
    # 熔断到期后放行一次试探，成功即解除。
    if _risk_block():
        return None, None, None
    # 冷却：上一次请求被拒，冷却期内不发起新请求（同一轮同步里后续产品直接短路）
    if _cooldown_block():
        return None, None, None
    params = {"prodRegCode": reg, "pageNum": 1, "pageSize": 10}
    last = ""
    for attempt in range(retries + 1):
        try:
            out = _call("/product/getProductList", params)
            if out.get("code") != 200:
                last = "接口返回 %s：%s" % (out.get("code"), out.get("msg"))
                if _is_risk_control(out):
                    _trip_risk(str(out.get("msg") or "验证失败"))
                    _SESSION["err"] = "接口返回 %s：%s" % (out.get("code"), out.get("msg"))
                    return None, None, None
                _enter_cooldown()
            else:
                data = out.get("data") or {}
                lst = data.get("list") or []
                # 精确匹配登记码，避免同名产品串味
                hit = None
                for r in lst:
                    if str(r.get("prodRegCode", "")).strip().upper() == reg.upper():
                        hit = r
                        break
                if not hit:
                    last = "未查到该登记编码对应的产品"
                else:
                    nv = hit.get("subShareValue")
                    try:
                        val = float(nv) if nv not in (None, "") else None
                    except (TypeError, ValueError):
                        val = None
                    if val is None or val <= 0:
                        last = "该产品暂未披露净值（现金管理类等产品常见）"
                        remember_no_nav(reg, "undisclosed")
                    else:
                        _clear_risk()
                        _clear_cooldown()
                        forget_no_nav(reg)
                        return (val, hit.get("subShareDate") or "",
                                hit.get("currency") or "人民币")
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
            _SESSION.update({"key": None, "priv": None})
            _enter_cooldown()
        # 已有确定答案（未披露 / 查不到该编码）时重试毫无意义，立即返回
        if any(k in last for k in _DEFINITIVE):
            break
        if attempt < retries:
            time.sleep(CALL_GAP * (attempt + 1))
    _SESSION["err"] = last
    return None, None, None


def fetch_nav(sub_share_code, prod_reg_code, retries=RETRIES):
    """返回 (净值float, 日期str, 币种str)；失败返回 (None, None, None)。

    优先按登记编码查（fetch_nav_by_reg，不依赖份额码）；失败再用份额码+登记码兜底。
    sub_share_code：份额/销售代码；prod_reg_code：产品登记编码。

    **兜底不得掩盖直查的真实原因**：直查撞风控 / 进入冷却 / 已确认暂未披露净值时，
    兜底接口拿不到更多信息，只会多撞一次接口（延长封禁）并把原因覆盖成
    「无净值记录」——用户会误以为登记编码填错而去反复改。
    """
    _SESSION["err"] = ""
    # 「暂无净值」记忆期内：直查与兜底都不发请求，避免每轮白打两次接口。
    left = no_nav_left(prod_reg_code)
    if left > 0:
        _SESSION["err"] = ("该产品暂无净值（上次确认），约 %d 小时后自动重试；"
                           "点「立即同步」可立刻重试" % (int(left // 3600) + 1))
        return None, None, None
    # 风控熔断：熔断期内不再走兜底接口，避免多撞一次延长封禁；到期后放行一次试探
    if _risk_block():
        return None, None, None
    if _cooldown_block():
        return None, None, None
    direct_err = ""
    # 1) 优先按登记编码直接查（最稳，只需一个标识）
    if is_valid_reg(prod_reg_code):
        nv, d, cur = fetch_nav_by_reg(prod_reg_code, retries=retries)
        if nv is not None:
            return nv, d, cur
        direct_err = _SESSION.get("err", "") or ""
        # 直查失败后先判断还该不该兜底：
        # 熔断期内 / 冷却中 / 已确认暂未披露净值 → 兜底无意义且有害，直接保留真实原因返回。
        if risk_tripped():
            _SESSION["err"] = direct_err or (
                "中国理财网风控未解除（%s），约 %d 分钟后自动重试；重启 App 可立即恢复"
                % (_RISK_GUARD["reason"], int(risk_retry_in() // 60) + 1))
            return None, None, None
        if cooldown_left() > 0:
            _SESSION["err"] = direct_err or (
                "中国理财网冷却中（还需 %d 秒），上次请求被拒；请稍后再试"
                % (int(cooldown_left()) + 1))
            return None, None, None
        # 登记码已确认匹配到产品、只是净值没披露，兜底接口也拿不到，
        # 直接保留准确原因，避免多撞一次接口、把原因覆盖成"净值无效"。
        if "暂未披露净值" in direct_err:
            return None, None, None
    # 2) 兜底：份额码 + 登记码走净值接口
    if not prod_reg_code:
        _SESSION["err"] = "缺少产品登记编码"
        return None, None, None
    if not sub_share_code:
        # 只有登记编码、没有份额代码时无法走兜底接口。必须保留按登记编码查询得到的
        # 真实原因（如「暂未披露净值」），不能覆盖成「缺少份额代码」，
        # 否则用户会以为登记编码填错了而去反复改。
        if not _SESSION.get("err"):
            _SESSION["err"] = "缺少份额代码，无法按份额代码兜底查询"
        return None, None, None
    params = {
        "subShareCode": str(sub_share_code).strip(),
        "timeType": "1",
        "prodRegCode": str(prod_reg_code).strip(),
        "pageNum": 1,
        "pageSize": 10,
    }
    last = ""
    for attempt in range(retries + 1):
        # 兜底过程中若已熔断，不再发下一次请求
        if _risk_block():
            return None, None, None
        try:
            out = _call("/product/getNetValueList", params)
            if out.get("code") != 200:
                last = "接口返回 %s：%s" % (out.get("code"), out.get("msg"))
                if _is_risk_control(out):
                    _trip_risk(str(out.get("msg") or "验证失败"))
                    _SESSION["err"] = "接口返回 %s：%s" % (out.get("code"), out.get("msg"))
                    return None, None, None
                _enter_cooldown()
            else:
                data = out.get("data") or {}
                lst = data.get("list") or []
                if not lst:
                    last = "无净值记录"
                else:
                    # 接口按日期降序，第一条即最新
                    latest = lst[0]
                    nv = latest.get("shareNetVal")
                    try:
                        val = float(nv) if nv not in (None, "") else None
                    except (TypeError, ValueError):
                        val = None
                    if val is None or val <= 0:
                        last = "净值无效"
                        # 有净值记录但净值为空：结构性不披露（如美元现金管理类），
                        # 记住 24 小时，别每轮都来白打两次接口。
                        remember_no_nav(prod_reg_code, "structural")
                    else:
                        _clear_risk()
                        _clear_cooldown()
                        forget_no_nav(prod_reg_code)
                        return (val, latest.get("netValueDate"),
                                latest.get("currency") or "人民币")
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
            # 握手可能过期或服务端换了密钥，强制重建一次
            _SESSION.update({"key": None, "priv": None})
            _enter_cooldown()
        if any(k in last for k in _DEFINITIVE):
            break
        if attempt < retries:
            time.sleep(CALL_GAP * (attempt + 1))
    # 兜底失败时的笼统原因（无净值记录 / 净值无效）不得覆盖直查已拿到的真实原因：
    # 直查说「未查到该登记编码对应的产品」才是问题所在，兜底的空列表只是果不是因。
    if direct_err and last in ("无净值记录", "净值无效"):
        _SESSION["err"] = direct_err
    else:
        _SESSION["err"] = last
    return None, None, None


def search_by_name(keyword, page_size=20):
    """按产品名称模糊反查产品登记编码（公开披露信息，无需登录）。

    用户往往只知道产品名（如「XX理财XX号」），不知道 14 位登记编码。
    getProductList 支持 prodName 模糊搜索，返回 prodRegCode / prodName /
    subShareCode / subShareValue / subShareDate 等字段。
    返回候选列表 [{"regCode","name","shareCode","nav","navDate","issuer","startDate","endDate"}]；
    失败返回 []，原因见 last_error()。
    """
    _SESSION["err"] = ""
    kw = str(keyword or "").strip()
    if len(kw) < 2:
        _SESSION["err"] = "请输入至少 2 个字的产品名称"
        return []
    if _risk_block():
        return []
    if _cooldown_block():
        return []
    params = {"prodName": kw, "pageNum": 1, "pageSize": page_size}
    try:
        out = _call("/product/getProductList", params)
    except Exception as e:
        _SESSION["err"] = "%s: %s" % (type(e).__name__, e)
        _SESSION.update({"key": None, "priv": None})
        _enter_cooldown()
        return []
    if out.get("code") != 200:
        _SESSION["err"] = "接口返回 %s：%s" % (out.get("code"), out.get("msg"))
        if _is_risk_control(out):
            _trip_risk(str(out.get("msg") or "验证失败"))
        else:
            _enter_cooldown()
        return []
    _clear_risk()
    _clear_cooldown()
    lst = (out.get("data") or {}).get("list") or []
    items = []
    for r in lst:
        reg = str(r.get("prodRegCode", "") or "").strip()
        if not is_valid_reg(reg):
            continue  # 没有合法登记编码的条目对用户无意义
        nv = r.get("subShareValue")
        items.append({
            "regCode": reg,
            "name": r.get("prodName") or "",
            "shareCode": r.get("subShareCode") or "",
            "nav": ("" if nv in (None, "") else str(nv)),
            "navDate": (r.get("subShareDate") or "")[:10],
            "issuer": r.get("prodIssuerName") or r.get("issuerName") or "",
            "startDate": (r.get("prodStartDate") or "")[:10],
            "endDate": (r.get("prodEndDate") or "")[:10],
        })
    if not items:
        _SESSION["err"] = "未查到名称含「%s」的产品" % kw
    return items


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("用法: python chinawealth_fetch.py <份额代码> <登记编码>")
        print("例:   python chinawealth_fetch.py ZYJXG0006A Z7000000000000")
    else:
        nv, d, cur = fetch_nav(sys.argv[1], sys.argv[2])
        if nv is None:
            print("抓取失败：%s" % last_error())
        else:
            print("[OK] 净值 %s · 日期 %s · 币种 %s" % (nv, d, cur))
