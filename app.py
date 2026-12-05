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


@app.route("/api/sync-all", methods=["POST"])
def api_sync_all():
    """一键同步：抓取所有产品的净值 + 最新汇率。
    复用各自的锁防止并发冲突；某一项失败不影响另一项。"""
    now = datetime.datetime.now()
    if (force := (request.json or {}).get("force", False)) is False and _last_sync["payload"]:
        try:
            age = (now - datetime.datetime.strptime(_last_sync["at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
            if 0 <= age < SYNC_CACHE_SEC:
                return jsonify({"ok": True, **_last_sync["payload"], "cached": True})
        except Exception:
            pass

    out = {"at": now.strftime("%Y-%m-%d %H:%M:%S")}

    # 用户手动点「立即同步」= 明确要求再试一次：解除熔断与冷却。
    # 安全性：解除后若仍被风控，第一个产品撞上会立即重新熔断，后续产品零请求短路，
    # 不会变成 8 个产品逐个去撞接口。
    if force:
        try:
            import chinawealth_fetch
            chinawealth_fetch.reset_risk_guard()
        except Exception:
            pass

    # 净值：全部产品（内部按来源路由，能抓的抓、手工维护的跳过）
    if not _refresh_lock.acquire(blocking=False):
        out["nav"] = {"ok": False, "msg": "正在抓取中"}
    else:
        try:
            import nav_fetch
            rs = nav_fetch.run(verbose=False)
            ok = sum(1 for r in (rs or []) if r.get("status") == "ok")
            fail = sum(1 for r in (rs or []) if r.get("status") == "fail")
            skip = sum(1 for r in (rs or []) if r.get("status") == "skip")
            out["nav"] = {"ok": True, "success": ok, "fail": fail, "skip": skip,
                          "total": len(rs or []), "results": rs}
        except Exception as e:
            out["nav"] = {"ok": False, "msg": str(e)}
        finally:
            _refresh_lock.release()

    # 汇率
    if not _rate_lock.acquire(blocking=False):
        out["rate"] = {"ok": False, "msg": "正在抓取中"}
    else:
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
        finally:
            _rate_lock.release()

    payload = dict(out)
    _last_sync["at"] = out["at"]
    _last_sync["payload"] = payload
    return jsonify({"ok": True, **out})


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
