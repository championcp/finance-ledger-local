# -*- coding: utf-8 -*-
"""家庭理财台账 · 本地版服务
只监听 127.0.0.1，手机/局域网/外网均无法访问，数据仅存本机 SQLite。
"""
import os
import threading
import datetime
import io
from flask import Flask, request, jsonify, send_from_directory, send_file

import storage
import config

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")

app = Flask(__name__, static_folder=None)

storage.init_db()


@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.route("/api/query", methods=["POST"])
def api_query():
    dbid = request.json.get("databaseId", "")
    table = storage.ID_TO_TABLE.get(dbid)
    if not table:
        return jsonify({"results": [], "hasMore": False, "nextCursor": ""})
    return jsonify({"results": storage.query(table), "hasMore": False, "nextCursor": ""})


@app.route("/api/add", methods=["POST"])
def api_add():
    dbid = request.json.get("databaseId", "")
    table = storage.ID_TO_TABLE.get(dbid)
    if not table:
        return jsonify({"_id": ""}), 400
    rid = storage.add(table, request.json.get("properties", {}))
    return jsonify({"_id": rid})


@app.route("/api/update", methods=["POST"])
def api_update():
    dbid = request.json.get("databaseId", "")
    rid = request.json.get("recordId", "")
    table = storage.ID_TO_TABLE.get(dbid)
    if not table:
        return jsonify({"ok": False}), 400
    storage.update(table, rid, request.json.get("properties", {}))
    return jsonify({"ok": True})


@app.route("/api/delete", methods=["POST"])
def api_delete():
    dbid = request.json.get("databaseId", "")
    rid = request.json.get("recordId", "")
    table = storage.ID_TO_TABLE.get(dbid)
    if not table:
        return jsonify({"ok": False}), 400
    storage.delete(table, rid)
    return jsonify({"ok": True})


@app.route("/api/version")
def api_version():
    return jsonify({"v": storage.data_version()})


_refresh_lock = threading.Lock()


@app.route("/api/refresh-nav", methods=["POST"])
def api_refresh_nav():
    if not _refresh_lock.acquire(blocking=False):
        return jsonify({"ok": False, "msg": "正在抓取中，请稍候"})
    try:
        # 延迟导入：抓取模块尚未部署时不影响其余接口
        import nav_fetch
        rs = nav_fetch.run(verbose=True)
        return jsonify({
            "ok": True,
            "results": rs,
            "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    finally:
        _refresh_lock.release()


_rate_lock = threading.Lock()


@app.route("/api/refresh-rate", methods=["POST"])
def api_refresh_rate():
    """自动抓取最新汇率（招行现汇买入价优先）并写回汇率表。"""
    if not _rate_lock.acquire(blocking=False):
        return jsonify({"ok": False, "msg": "正在抓取中，请稍候"})
    try:
        import rate_fetch
        rs = rate_fetch.run(verbose=True)
        rates = {r["currency"]: r["rate"] for r in rs["results"] if r["status"] == "ok"}
        protected = [r["currency"] + "：" + r["msg"] for r in rs["results"]
                     if r.get("status") == "skip" and r.get("msg")]
        return jsonify({
            "ok": bool(rates) or bool(protected),
            "rates": rates,
            "source": rs["source"],
            "time": rs["time"],
            "msg": rs["fallback"],
            "protected": protected,
            "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    finally:
        _rate_lock.release()


_last_sync = {"at": None, "payload": None}
SYNC_CACHE_SEC = 10  # 10 秒内重复调用直接复用，避免打开网页与手动点击重复抓外网

# 同步进度：给前端做逐行「等待中 / 更新中 / 已更新」动画用。
# 同步本身放后台线程跑，接口立即返回，前端轮询 /api/sync-progress 取状态。
_sync_state = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "phase": "",          # nav / rate / done
    "total": 0,
    "done": 0,
    "items": [],          # [{"name","status","msg"}]
}
_sync_lock = threading.Lock()
_sync_thread = {"t": None}


def _progress_reset():
    with _sync_lock:
        _sync_state.update({"running": True, "finished_at": "", "phase": "nav",
                            "total": 0, "done": 0, "items": []})
        _sync_state["started_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _progress_plan(names):
    with _sync_lock:
        _sync_state["total"] = len(names)
        _sync_state["items"] = [{"name": n, "status": "pending", "msg": ""} for n in names]


def _progress_item(ev):
    """nav_fetch 的进度回调：按产品名更新对应行状态。"""
    with _sync_lock:
        idx = ev.get("index", 0)
        items = _sync_state["items"]
        if ev.get("phase") == "plan":
            return  # plan 事件只带总数，行清单由调用方预先写入
        if 0 <= idx < len(items):
            items[idx]["status"] = ev.get("status", "pending")
            items[idx]["msg"] = ev.get("msg", "") or ""
        if ev.get("status") in ("ok", "fail", "skip"):
            _sync_state["done"] = sum(
                1 for x in items if x["status"] in ("ok", "fail", "skip"))


def _run_sync(force):
    """后台线程：抓净值 + 汇率，全程更新 _sync_state。"""
    out = {"at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        # 用户手动点「立即同步」= 明确要求再试一次：解除熔断、冷却与「暂无净值」记忆。
        # 安全性：解除后若仍被风控，第一个产品撞上会立即重新熔断，后续产品零请求短路，
        # 不会变成 8 个产品逐个去撞接口。
        if force:
            try:
                import chinawealth_fetch
                chinawealth_fetch.reset_risk_guard()
                chinawealth_fetch.forget_no_nav()
            except Exception:
                pass

        # 净值：全部产品（内部按来源路由，能抓的抓、手工维护的跳过）
        try:
            import nav_fetch
            import storage as _st
            _progress_plan([r.get("名称", "") for r in _st.query("assets")])
            rs = nav_fetch.run(verbose=False, on_progress=_progress_item)
            ok = sum(1 for r in (rs or []) if r.get("status") == "ok")
            fail = sum(1 for r in (rs or []) if r.get("status") == "fail")
            skip = sum(1 for r in (rs or []) if r.get("status") == "skip")
            out["nav"] = {"ok": True, "success": ok, "fail": fail, "skip": skip,
                          "total": len(rs or []), "results": rs}
        except Exception as e:
            out["nav"] = {"ok": False, "msg": str(e)}

        with _sync_lock:
            _sync_state["phase"] = "rate"

        # 汇率
        try:
            import rate_fetch
            rs = rate_fetch.run(verbose=False)
            rates = {r["currency"]: r["rate"] for r in rs["results"] if r["status"] == "ok"}
            protected = [r["currency"] + "：" + r["msg"] for r in rs["results"]
                         if r.get("status") == "skip" and r.get("msg")]
            out["rate"] = {"ok": bool(rates) or bool(protected), "rates": rates,
                           "source": rs.get("source", ""), "time": rs.get("time", ""),
                           "protected": protected}
        except Exception as e:
            out["rate"] = {"ok": False, "msg": str(e)}

        _last_sync["at"] = out["at"]
        _last_sync["payload"] = dict(out)
    finally:
        with _sync_lock:
            _sync_state["running"] = False
            _sync_state["phase"] = "done"
            _sync_state["finished_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@app.route("/api/sync-all", methods=["POST"])
def api_sync_all():
    """一键同步：抓取所有产品的净值 + 最新汇率。

    **立即返回**：真正的抓取放后台线程跑，前端轮询 /api/sync-progress 看逐行进度。
    保守间隔下一轮可能要一两分钟，同步阻塞会让页面一直转圈。
    """
    now = datetime.datetime.now()
    force = bool((request.json or {}).get("force", False))

    # 已有同步在跑：不重复发起（撞锁），直接告诉前端「进行中，去看进度」
    with _sync_lock:
        if _sync_state["running"]:
            return jsonify({"ok": True, "running": True, "started": False,
                            "msg": "正在抓取中"})
    if not force and _last_sync["payload"]:
        try:
            age = (now - datetime.datetime.strptime(
                _last_sync["at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
            if 0 <= age < SYNC_CACHE_SEC:
                return jsonify({"ok": True, **_last_sync["payload"],
                                "cached": True, "running": False, "started": False})
        except Exception:
            pass

    _progress_reset()
    t = threading.Thread(target=_run_sync, args=(force,), daemon=True)
    _sync_thread["t"] = t
    t.start()
    return jsonify({"ok": True, "running": True, "started": True})


@app.route("/api/sync-progress")
def api_sync_progress():
    """同步进度（只读，不触发任何抓取）。前端轮询用。"""
    with _sync_lock:
        st = dict(_sync_state)
        st["items"] = [dict(x) for x in _sync_state["items"]]
    # 跑完后把最终结果一并带上，前端不必再打一次 sync-all
    st["result"] = _last_sync["payload"] if not st["running"] else None
    st["at"] = _last_sync["at"]
    return jsonify(st)


@app.route("/api/lookup-regcode", methods=["POST"])
def api_lookup_regcode():
    """按产品名称反查产品登记编码（中国理财网公开披露信息，无需登录）。

    只读接口：不写库、不改任何资产。用户常只知道产品名不知道 14 位登记编码，
    靠手查官网很费劲，这里用 getProductList 的 prodName 模糊搜索代查。
    """
    keyword = str((request.json or {}).get("keyword", "") or "").strip()
    if len(keyword) < 2:
        return jsonify({"ok": False, "msg": "请输入至少 2 个字的产品名称", "items": []})
    try:
        import chinawealth_fetch
    except Exception as e:
        return jsonify({"ok": False, "msg": "中国理财网模块不可用：%s" % e, "items": []})
    items = chinawealth_fetch.search_by_name(keyword)
    msg = "" if items else (chinawealth_fetch.last_error() or "未查到匹配的产品")
    return jsonify({"ok": bool(items), "msg": msg, "items": items})


@app.route("/api/export")
def api_export():
    """导出登记的资产明细为 Excel（只读，不改数据）。"""
    try:
        import exporter
        data = exporter.build_bytes()
        return send_file(
            io.BytesIO(data),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=exporter.filename(),
        )
    except Exception as e:
        return jsonify({"ok": False, "msg": "导出失败：%s" % e}), 500


@app.route("/api/ai/config")
def api_ai_config():
    """AI 设置：只回传脱敏后的密钥尾号，绝不把完整密钥发给页面。"""
    import ai_advisor
    return jsonify(ai_advisor.public_config())


@app.route("/api/ai/config", methods=["POST"])
def api_ai_save_config():
    import ai_advisor
    body = request.json or {}
    return jsonify(ai_advisor.save_config(
        body.get("apiKey"), body.get("model", ""), body.get("endpoint", ""),
        body.get("prefs"), body.get("systemPrompt")))


@app.route("/api/ai/last")
def api_ai_last():
    """读取本机缓存的最后一次 AI 建议（页面重开后恢复用）。"""
    import ai_advisor
    return jsonify(ai_advisor.load_last())


@app.route("/api/ai/last", methods=["POST"])
def api_ai_save_last():
    """保存最后一次 AI 建议到本机；只落盘结果与标签映射，不含备注。"""
    import ai_advisor
    try:
        return jsonify(ai_advisor.save_last(request.json or {}))
    except Exception as e:
        return jsonify({"saved": False, "error": "%s: %s" % (type(e).__name__, e)}), 500


@app.route("/api/ai/advice", methods=["POST"])
def api_ai_advice():
    """本机调用大模型生成处置建议；持仓字段在后端做匿名化白名单后再送出。"""
    import ai_advisor
    try:
        return jsonify(ai_advisor.advise(request.json or {}))
    except Exception as e:
        return jsonify({"ok": False, "ai": None, "candidates": [],
                        "errors": ["生成失败：%s: %s" % (type(e).__name__, e)]}), 500


@app.route("/api/status")
def api_status():
    return jsonify({
        "ok": True,
        "db": storage.DB_PATH,
        "counts": {t: len(storage.query(t)) for t in storage.ID_TO_TABLE.values()},
        "version": storage.data_version(),
    })


if __name__ == "__main__":
    port = config.PORT
    print("=" * 56)
    print("  家庭理财台账 · 本地版已启动")
    print("  打开浏览器访问： http://127.0.0.1:%d" % port)
    print("  数据文件： %s" % storage.DB_PATH)
    print("  仅本机可访问，按 Ctrl+C 停止")
    print("=" * 56)
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True, use_reloader=False)
