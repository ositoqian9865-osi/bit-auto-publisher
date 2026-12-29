# -*- coding: utf-8 -*-
"""
BitPublisher - 比特浏览器 TikTok 全自动发布助手（墨西哥站）
本地服务：http://127.0.0.1:8765
"""
import asyncio
import json
import os
import threading
import time
import traceback
import urllib.request
import uuid
from pathlib import Path

# 关键：清掉系统代理环境变量，否则本机连比特浏览器(127.0.0.1:54345)
# 会被代理劫持导致发布失败
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "all_proxy", "ALL_PROXY"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

from fastapi import FastAPI, File, Form, UploadFile, Body
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
VIDEOS = DATA / "videos"
VIDEOS.mkdir(parents=True, exist_ok=True)

STATE_FILE = DATA / "state.json"
PUB_EVENT = threading.Event()
LOCK = threading.Lock()

DEFAULT_STATE = {
    "settings": {
        "bit_api": "http://127.0.0.1:54345",
        "profile_id": "",
        "minimize_window": True,
        "upload_url": "https://www.tiktok.com/tiktokstudio/upload",
        # ---- 飞书表格驱动（可选，留空则不启用）----
        "feishu_app_id": "",
        "feishu_app_secret": "",
        "feishu_base_id": "",
        "feishu_table_id": "",
        "feishu_enabled": False,
        "feishu_interval_sec": 60,   # 飞书轮询间隔
    },
    "products": [],
    "musics": [],   # 收藏夹音乐库（发布时下拉选一个）
    "tags": [],     # 固定话题库（发布时勾选组合进标题）
    "tasks": [],
    "published": [],
}

# 飞书轮询线程句柄 & 状态
FEISHU_THREAD = None
FEISHU_STOP = threading.Event()


def load_state():
    if not STATE_FILE.exists():
        STATE_FILE.write_text(json.dumps(DEFAULT_STATE, ensure_ascii=False, indent=2), encoding="utf-8")
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(st):
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


app = FastAPI(title="BitPublisher")


@app.get("/")
def index():
    return FileResponse(BASE.parent / "web" / "console.html")


@app.get("/console")
def console():
    """多账号发布控制台"""
    return FileResponse(BASE.parent / "web" / "console.html")


@app.get("/api/env")
def env_info():
    """返回本机环境信息，供页面动态填充默认文件夹（不写死某一台电脑的路径）。"""
    import sys as _sys
    home = Path(os.path.expanduser("~"))
    # 桌面可能被重定向（OneDrive / 企业策略），逐个候选挑第一个存在的
    desktop = None
    for cand in (home / "Desktop", home / "OneDrive" / "Desktop",
                 Path(os.environ.get("USERPROFILE", str(home))) / "Desktop"):
        try:
            if cand.is_dir():
                desktop = str(cand)
                break
        except Exception:
            continue
    return {
        "ok": True,
        "home": str(home),
        "desktop": desktop or str(home),
        "root": str(BASE.parent),
        "python": _sys.executable,
    }


@app.get("/api/state")
def get_state():
    st = load_state()
    # 视频文件不回传，只回传文件名
    return JSONResponse(st)


def _no_proxy_urlopen(req, timeout):
    return urllib.request.urlopen(req, timeout=timeout)


@app.post("/api/test")
def test_connection():
    """一键测试：自动探测端口 + 核对窗口ID/名字。只查列表，不开窗口。"""
    from uploader import resolve_profile
    st = load_state()
    base, real_id, name_or_err = resolve_profile(st["settings"])
    if not base:
        return {"ok": False, "msg": name_or_err}
    return {"ok": True, "msg": f"连接正常！窗口「{name_or_err}」(ID:{real_id[:12]}…) 已就绪，可以开始发布"}


FALLBACK_PROFILES = []


@app.get("/api/profiles")
def list_profiles():
    """读取比特浏览器里现有的全部窗口，给控制台「发布账号」下拉用。只读列表，不开窗口。"""
    from uploader import find_bit_api, _get_profile_list
    st = load_state()
    fallback = [{"id": "", "seq": 0, "name": n, "value": n, "host": ""} for n in FALLBACK_PROFILES]
    base = find_bit_api(st["settings"])
    if not base:
        return {"ok": False, "list": fallback,
                "error": "连不上比特浏览器（54345/54347 都试过了），请确认比特浏览器已打开并登录"}
    try:
        # 复用 60 秒窗口列表缓存，避免前端反复刷新下拉时高频打 browser/list（2026-10-30 风控修复）
        lst = _get_profile_list(base)
    except Exception as e:
        return {"ok": False, "list": fallback, "error": f"读窗口列表失败：{e}"}
    out, cnt = [], {}
    for p in lst:
        name = (p.get("name") or "").strip() or str(p.get("seq") or "")
        cnt[name] = cnt.get(name, 0) + 1
        out.append({
            "id": p.get("id") or "",
            "seq": p.get("seq") or 0,
            "name": name,
            "host": p.get("host") or "",
            "country": p.get("lastCountry") or "",
        })
    for it in out:   # 重名窗口用窗口ID当值，避免选错
        it["value"] = it["id"] if (cnt.get(it["name"], 0) > 1 and it["id"]) else it["name"]
    out.sort(key=lambda x: -(x.get("seq") or 0))
    if not out:
        return {"ok": False, "list": fallback, "error": "比特浏览器里一个窗口都没有"}
    return {"ok": True, "base": base, "count": len(out), "list": out}


@app.post("/api/settings")
def set_settings(bit_api: str = Form("http://127.0.0.1:54345"), profile_id: str = Form(""), minimize_window: str = Form("true")):
    st = load_state()
    st["settings"]["bit_api"] = bit_api.strip()
    st["settings"]["profile_id"] = profile_id.strip()
    st["settings"]["minimize_window"] = minimize_window == "true"
    save_state(st)
    return {"ok": True}


@app.post("/api/feishu/config")
def feishu_config(
    app_id: str = Form(""), app_secret: str = Form(""),
    base_id: str = Form(""), table_id: str = Form(""),
    enabled: str = Form("false"), interval_sec: str = Form("60"),
):
    """保存飞书表格驱动配置。保存后重启飞书轮询线程。"""
    st = load_state()
    st["settings"]["feishu_app_id"] = app_id.strip()
    st["settings"]["feishu_app_secret"] = app_secret.strip()
    st["settings"]["feishu_base_id"] = base_id.strip()
    st["settings"]["feishu_table_id"] = table_id.strip()
    st["settings"]["feishu_enabled"] = enabled == "true"
    try:
        st["settings"]["feishu_interval_sec"] = max(15, int(interval_sec))
    except (TypeError, ValueError):
        st["settings"]["feishu_interval_sec"] = 60
    save_state(st)
    restart_feishu_thread()
    return {"ok": True}


@app.get("/api/feishu/status")
def feishu_status():
    """返回飞书驱动的当前配置与运行状态"""
    st = load_state()
    s = st["settings"]
    ok_cfg = bool(s.get("feishu_app_id") and s.get("feishu_app_secret")
                  and s.get("feishu_base_id") and s.get("feishu_table_id"))
    return {
        "configured": ok_cfg,
        "enabled": bool(s.get("feishu_enabled")),
        "running": bool(FEISHU_THREAD and FEISHU_THREAD.is_alive()),
        "interval_sec": s.get("feishu_interval_sec", 60),
        "last_sync": s.get("feishu_last_sync", ""),
        "last_count": s.get("feishu_last_count", 0),
        "last_error": s.get("feishu_last_error", ""),
    }


@app.post("/api/products")
def add_product(name: str = Form(...), product_id: str = Form("")):
    st = load_state()
    st["products"].append({"id": uuid.uuid4().hex[:8], "name": name.strip(), "product_id": product_id.strip()})
    save_state(st)
    return {"ok": True}


@app.delete("/api/products/{pid}")
def del_product(pid: str):
    st = load_state()
    st["products"] = [p for p in st["products"] if p["id"] != pid]
    save_state(st)
    return {"ok": True}


# ---------- 收藏夹音乐库（下拉选一个）----------
@app.get("/api/musics")
def list_musics():
    st = load_state()
    return {"ok": True, "list": st.get("musics", [])}


@app.post("/api/musics")
def add_music(name: str = Form("")):
    st = load_state()
    name = name.strip()
    if not name:
        return {"ok": False, "error": "音乐名不能为空"}
    mus = st.get("musics", [])
    if any(m.get("name") == name for m in mus):
        return {"ok": True, "msg": "已存在"}
    mus.append({"id": uuid.uuid4().hex[:8], "name": name})
    st["musics"] = mus
    save_state(st)
    return {"ok": True}


@app.delete("/api/musics/{mid}")
def del_music(mid: str):
    st = load_state()
    st["musics"] = [m for m in st.get("musics", []) if m["id"] != mid]
    save_state(st)
    return {"ok": True}


# ---------- 固定话题库（发布时勾选组合进标题）----------
@app.get("/api/tags")
def list_tags():
    st = load_state()
    return {"ok": True, "list": st.get("tags", [])}


@app.post("/api/tags")
def add_tag(name: str = Form("")):
    st = load_state()
    name = name.strip()
    if not name:
        return {"ok": False, "error": "话题不能为空"}
    tags = st.get("tags", [])
    if any(t.get("name") == name for t in tags):
        return {"ok": True, "msg": "已存在"}
    tags.append({"id": uuid.uuid4().hex[:8], "name": name})
    st["tags"] = tags
    save_state(st)
    return {"ok": True}


@app.delete("/api/tags/{tid}")
def del_tag(tid: str):
    st = load_state()
    st["tags"] = [t for t in st.get("tags", []) if t["id"] != tid]
    save_state(st)
    return {"ok": True}


@app.get("/api/titles/history")
def list_title_history():
    """历史标题：取最近发布过的完整标题，去重后返回前 N 个（默认 5）。
    来源是 st['published']（按时间倒序插入）。"""
    st = load_state()
    n = 5
    seen = set()
    out = []
    for rec in st.get("published", []):
        t = (rec.get("title") or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= n:
            break
    return {"ok": True, "list": out}


@app.post("/api/tasks")
async def create_task(
    video: UploadFile = File(...),
    title: str = Form(...),
    sound: str = Form(""),
    product: str = Form(""),
):
    if not title.strip():
        return JSONResponse({"ok": False, "error": "标题不能为空"}, status_code=400)
    fn = f"{int(time.time() * 1000)}_{video.filename}"
    vp = VIDEOS / fn
    with open(vp, "wb") as f:
        while chunk := await video.read(1024 * 1024):
            f.write(chunk)
    st = load_state()
    task = {
        "id": uuid.uuid4().hex[:8],
        "video_path": str(vp),
        "video_name": video.filename,
        "title": title.strip(),
        "sound": sound.strip(),
        "product": product.strip(),
        "status": "queued",  # queued / running / done / failed
        "message": "",
        "link": "",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    st["tasks"].insert(0, task)
    save_state(st)
    PUB_EVENT.set()
    return {"ok": True, "task": task}


@app.delete("/api/tasks/{tid}")
def del_task(tid: str):
    st = load_state()
    st["tasks"] = [t for t in st["tasks"] if t["id"] != tid]
    save_state(st)
    return {"ok": True}


@app.post("/api/tasks/{tid}/retry")
def retry_task(tid: str):
    """失败任务重新排队"""
    st = load_state()
    hit = False
    for t in st["tasks"]:
        if t["id"] == tid:
            t["status"] = "queued"
            t["message"] = "手动重试"
            t["link"] = ""
            hit = True
            break
    if hit:
        save_state(st)
        PUB_EVENT.set()
    return {"ok": hit}


@app.post("/api/queue/retry-failed")
def retry_failed():
    """全部失败任务重新排队"""
    st = load_state()
    n = 0
    for t in st["tasks"]:
        if t.get("status") == "failed":
            t["status"] = "queued"
            t["message"] = "手动重试"
            t["link"] = ""
            n += 1
    save_state(st)
    if n:
        PUB_EVENT.set()
    return {"ok": True, "count": n}


@app.get("/api/folder")
def list_folder(path: str, recursive: str = "1"):
    """列出文件夹里的 mp4 视频（默认递归子目录）。返回每条带相对路径(rel)，方便看是哪个账号/日期目录。"""
    import re as _re
    p = Path(path.strip().strip('"'))
    if not p.is_dir():
        return {"ok": False, "error": f"文件夹不存在：{p}"}
    def _key(name):
        return [int(x) if x.isdigit() else x for x in _re.split(r"(\d+)", name)]
    rec = str(recursive).lower() not in ("0", "false", "no")
    it = p.rglob("*.mp4") if rec else p.glob("*.mp4")
    files = []
    for f in it:
        if not f.is_file():
            continue
        if f.suffix.lower() != ".mp4":
            continue
        rel = str(f.relative_to(p))
        files.append({"name": f.name, "rel": rel, "path": str(f)})
    # 按相对路径自然排序
    files.sort(key=lambda x: _key(x["rel"]))
    return {"ok": True, "path": str(p), "recursive": rec, "files": files}


@app.get("/api/video")
def stream_video(path: str):
    """返回指定视频文件的流，供控制台点「预览」播放（支持 Range 拖动）。"""
    p = Path(path.strip().strip('"'))
    if not p.is_file() or p.suffix.lower() != ".mp4":
        return JSONResponse({"ok": False, "error": "视频文件不存在"}, status_code=404)
    return FileResponse(str(p), media_type="video/mp4")


@app.post("/api/tasks/batch")
def batch_tasks(payload: dict = Body(...)):
    """控制台批量建任务：items 里每条 = {video_path, video_name, product, schedule_at}"""
    profile = str(payload.get("profile", "")).strip()
    title = str(payload.get("title", "")).strip()
    sound = str(payload.get("sound", "")).strip()
    items = payload.get("items") or []
    # 标题可留空：留空时发布引擎会自动点 TikTok 上传页「Historial」历史话题前 6 个；
    # 不为空时发布引擎仍优先点 Historial，读不到可点话题才用手动标题兜底。
    if not items:
        return JSONResponse({"ok": False, "error": "没有选择视频"}, status_code=400)
    st = load_state()
    now = time.time()
    # interval_min：立即发布模式下每条间隔多少分钟（按 not_before 错开，默认 20 分钟）
    try:
        interval_min = float(payload.get("interval_min") or 0)
    except (TypeError, ValueError):
        interval_min = 0.0
    import math
    def invalid(msg):
        return JSONResponse({"ok":False, "error":msg},status_code=400)
    try:
        start = float(payload.get("schedule_start", 0))
        times = [float(it.get("schedule_at", 0)) for it in items]
    except (TypeError, ValueError):
        return invalid("预约时间格式错误")
    scheduled = payload.get("mode") == "sched" or start != 0 or any(times)
    if scheduled:
        if payload.get("mode") == "now" or not math.isfinite(start) or start < 0:
            return invalid("预约模式和时间冲突")
        if start and start != times[0]:
            return invalid("首条预约时间不一致")
        if any(not math.isfinite(t) or t <= now+960 or t > 253402300799 for t in times):
            return invalid("每条预约时间都必须晚于当前时间 16 分钟")
        times = [math.ceil(t/300)*300 for t in times]
        if any(y <= x for x,y in zip(times,times[1:])):
            return invalid("预约时间须递增，至少间隔 5 分钟")
    created = []
    for idx, it in enumerate(items):
        vp = str(it.get("video_path", "")).strip()
        name = str(it.get("video_name", "")).strip() or os.path.basename(vp)
        if not vp or not Path(vp).is_file():
            return invalid("找不到视频：" + name)
        immediate = not scheduled and idx == 0
        if scheduled:
            sa_final = times[idx]
        elif immediate:
            sa_final = 0
        else:
            sa_final = math.ceil(max(now+idx*int(interval_min or 20)*60, now+960)/300)*300
        nb = 0
        task = {
            "id": uuid.uuid4().hex[:8],
            "video_path": vp,
            "video_name": name,
            "title": title,
            "sound": sound,
            "product": str(it.get("product", "")).strip(),
            "profile": profile,
            "ai_generated": bool(payload.get("ai_generated", True)),
            # 2026-10-29 用户要求：每条间隔（分钟）可随时在控制台调整（15/20/25…），
            # 存到任务上，uploader 顺延预约时按此间隔排，不再写死 20 分钟
            "interval_min": interval_min,
            "immediate": immediate,
            "explicit_schedule": scheduled,
            "schedule_at": sa_final,
            "not_before": nb,
            "status": "queued",
            "message": "",
            "link": "",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        st["tasks"].insert(0, task)
        created.append(task)
    save_state(st)
    PUB_EVENT.set()
    return {"ok": True, "count": len(created)}


def update_task(task_id, **kw):
    with LOCK:
        st = load_state()
        for t in st["tasks"]:
            if t["id"] == task_id:
                t.update(kw)
                break
        save_state(st)


def _close_window_if_account_done(task):
    """账号发完自动关比特窗口（2026-10-27 用户要求）：该账号已无 queued/running
    未完成任务 → 关闭它的比特浏览器窗口，避免窗口越积越多导致卡顿。
    成功路径 run_publish 内也做了，这里统一兜底失败/重试路径。"""
    try:
        import json as _json
        from uploader import resolve_profile, _post_json
        # 改用模块绝对路径，不再依赖进程工作目录（换目录/换电脑启动也不会读不到状态）
        _stp = str(DATA / "state.json")
        if not os.path.exists(_stp):
            return
        _st_all = _json.load(open(_stp, encoding="utf-8")).get("tasks", [])
        _pf = task.get("profile") or ""
        _pending = [t for t in _st_all
                    if (t.get("profile") or "") == _pf and t.get("status") in ("queued", "running")]
        if _pending:
            return
        _settings = load_state().get("settings", {})
        _eff = dict(_settings)
        if _pf:
            _eff["profile_id"] = _pf
        _base, _pid, _pname = resolve_profile(_eff)
        if _base and _pid:
            _post_json(f"{_base}/browser/close", {"id": _pid}, timeout=60)
    except Exception:
        pass


def _run_with_stuck_timeout(run_publish, task, settings, progress, stuck_sec=10 * 60):
    """给单条发布加总超时：超过 stuck_sec 未完成判定卡死，自动关窗口+重置重试
    （2026-10-28 自动恢复；阈值用户要求 10 分钟，避免 15 分钟等太久）。"""
    async def _wrap():
        return await asyncio.wait_for(
            run_publish(task, settings, progress=progress), timeout=stuck_sec)
    return asyncio.run(_wrap())


def _force_close_window(task, settings):
    """强制关闭某个账号的比特窗口，释放账号供自动重试（不管该账号还有没有其他任务）。"""
    try:
        from uploader import resolve_profile, _post_json
        _eff = dict(settings or {})
        _pf = task.get("profile") or ""
        if _pf:
            _eff["profile_id"] = _pf
        _base, _pid, _pname = resolve_profile(_eff)
        if _base and _pid:
            _post_json(f"{_base}/browser/close", {"id": _pid}, timeout=60)
    except Exception:
        pass


def _publish_one(task, settings):
    """跑一条任务并落状态。返回 True 表示成功。"""
    from uploader import run_publish

    def _progress(msg):
        # 实时进度：刷新任务消息，让控制台显示当前在哪个步骤
        update_task(task["id"], status="running", message=msg)

    update_task(task["id"], status="running", message="正在打开比特浏览器窗口…")
    try:
        st = load_state()
        try:
            result = _run_with_stuck_timeout(run_publish, task, st["settings"], _progress)
        except asyncio.TimeoutError:
            # 2026-10-28 用户要求：卡一次就直接跳过该视频，去发下一个，不耽误后续发布
            _force_close_window(task, st.get("settings", {}))
            update_task(task["id"], status="failed",
                        message="卡死，已跳过该视频（不耽误后续发布）")
            return False
        if result.get("ok"):
            _se = result.get("sched_epoch")
            if _se:
                # 预约任务：把实际预约时间写回 schedule_at，前端「预约（墨）」列同步显示
                update_task(task["id"], schedule_at=_se)
            elif task.get("immediate") and not float(task.get("schedule_at") or 0):
                # 立即发布：记录发布时间作为后续 +20 预约的锚点（2026-10-28）
                update_task(task["id"], schedule_at=time.time())
            update_task(task["id"], status="done", message="预约已提交，请在 TikTok Studio 核对" if _se else "发布成功",
                        link=result.get("link", ""))
            with LOCK:
                st = load_state()
                prod = next((p["name"] for p in st["products"]
                             if p["name"] == task.get("product")), task.get("product", ""))
                st["published"].insert(0, {
                    "id": task["id"],
                    "title": task["title"],
                    "link": result.get("link", ""),
                    "product": prod,
                    "sound": task.get("sound", ""),
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
                save_state(st)
            _write_feishu_result(task, ok=True, link=result.get("link", ""))
            _close_window_if_account_done(task)
            return True
        elif result.get("retry"):
            # 比特浏览器没开：回到队列，稍后再试，不算失败
            update_task(task["id"], status="queued",
                        message="等待比特浏览器打开…自动重试")
            return False
        else:
            update_task(task["id"], status="failed", message=result.get("error", "未知错误"))
            _write_feishu_result(task, ok=False, err=result.get("error", "未知错误"))
            _close_window_if_account_done(task)
            return False
    except Exception as e:
        update_task(task["id"], status="failed",
                    message=f"{e}"[:300] + " | " + traceback.format_exc()[-300:])
        _write_feishu_result(task, ok=False, err=f"{e}"[:300])
        _close_window_if_account_done(task)
        return False


def _write_feishu_result(task, ok, link="", err=""):
    """发布结果写回飞书表格（仅对来自飞书的任务）"""
    if not task.get("from_feishu") or not task.get("record_id"):
        return
    try:
        from feishu import (FeishuClient, FN_STATUS, ST_DONE, ST_FAIL,
                            FN_LINK, FN_REMARK)
        st = load_state()
        s = st["settings"]
        if not (s.get("feishu_app_id") and s.get("feishu_base_id")):
            return
        cli = FeishuClient(s.get("feishu_app_id", ""), s.get("feishu_app_secret", ""),
                           s.get("feishu_base_id", ""), s.get("feishu_table_id", ""))
        if ok:
            cli.mark_done(task["record_id"], link=link)
        else:
            cli.mark_fail(task["record_id"], err=err)
    except Exception as e:
        print(f"[feishu] 写回失败: {e}")


def worker_loop():
    """多账号并行：每个账号（profile）同时只跑 1 条，账号之间互不阻塞。
    这样 315 和 484 可以同时发（各自独立时间轴，2026-09-29 用户要求）。
    全局并发上限 CONCURRENCY_LIMIT：同一时间最多开这么多个窗口（账号），
    其余账号的任务保持排队，等已开的账号跑完再依次启动（2026-10-26 用户要求）。"""
    import threading

    # 提速（2026-10-28）：5 → 8 个账号并行。比特浏览器有 10 个窗口，8 并行够用；
    # 若发现失败率上升或机器变卡，改回 5 即可
    CONCURRENCY_LIMIT = 8
    running_profiles = {}   # profile -> thread
    while True:
        PUB_EVENT.wait()
        st = load_state()
        now = time.time()

        # 清掉已结束的线程；并做卡死检测（2026-10-28）：线程运行超 10 分钟还没结束
        # → 强制关该账号窗口 + 重置其 running 任务（attempts+1，≥3 标 failed）。
        # asyncio.wait_for 对"正在上传"这类同步阻塞打断不了，所以必须线程级 wall-clock 监控。
        for pf in list(running_profiles.keys()):
            rec = running_profiles[pf]
            th = rec["th"]
            if not th.is_alive():
                del running_profiles[pf]
                continue
            if time.time() - rec["start"] > 10 * 60:
                # 卡死检测（2026-10-28）：线程超 10 分钟未结束 → 关该账号窗口 + 跳过该条，
                # 立即释放账号去发下一个，不重试卡住的视频（用户要求：卡一次直接跳过）。
                try:
                    _force_close_window({"profile": pf}, st["settings"])
                except Exception:
                    pass
                for t in st["tasks"]:
                    if (t.get("profile") or "default") == pf and t.get("status") == "running":
                        update_task(t["id"], status="failed",
                                    message="卡死，已跳过该视频（不耽误后续发布）")
                del running_profiles[pf]

        # 找所有"到点且该账号没有在跑任务"的任务，每个账号起一个线程。
        # 注意：必须按 schedule_at 从早到晚取任务（batch 用 insert(0) 会倒序），
        # 否则最早预约的视频会被拖到最后处理，等轮到它时时间已过 → 误判"立即发布"。
        # （2026-10-25 实证：09:35→06:55 倒序处理，最后两条 07:15/06:55 被立即发布）
        # 并发修复（2026-10-27）：之前只靠内存 running_profiles 计数，重启即清空、
        # 且同账号历史 running 不在里面 → 上限失效（738 同账号 3 条同时跑，实测）。
        # 现在额外叠加 state.json 里持久化的 running 账号数，二者并集才算并发占用，
        # 让"同一时间最多 3 个账号各 1 窗口"真正卡死，重启后也依然生效。
        running_now = set(t.get("profile") or "default"
                          for t in st["tasks"] if t.get("status") == "running")
        started = False
        for task in sorted(list(st["tasks"]),
                           key=lambda t: float(t.get("schedule_at") or 0)):
            if task["status"] != "queued":
                continue
            pf = task.get("profile") or "default"
            if pf in running_profiles or pf in running_now:
                continue
            # 并发上限：同一时间最多开 CONCURRENCY_LIMIT 个窗口（账号），其余排队等
            if len(running_profiles) + len(running_now) >= CONCURRENCY_LIMIT:
                break
            update_task(task["id"], status="running", message="正在打开比特浏览器窗口…")
            th = threading.Thread(target=_publish_one, args=(task, st["settings"]), daemon=True)
            running_profiles[pf] = {"th": th, "start": time.time()}
            th.start()
            started = True

        if not started and not running_profiles:
            PUB_EVENT.clear()
        time.sleep(2)


def ticker_loop():
    """每10秒唤醒一次 worker：让"预约到点"的定时任务能自动开跑
    （PUB_EVENT 平时只在有新任务时被设置，没有它定时任务会一直睡）
    提速（2026-10-28）：原 30 秒 → 10 秒，定时任务的启动延迟最多减少 20 秒"""
    while True:
        time.sleep(10)
        PUB_EVENT.set()


def _enqueue_feishu_task(t, settings):
    """把一条飞书任务转成内部 task 插入队列。返回 True 表示已入队。"""
    if not t.get("video_path") or not Path(t["video_path"]).is_file():
        try:
            from feishu import FeishuClient, FN_STATUS, ST_FAIL, FN_REMARK, FN_LINK
            cli = FeishuClient(
                settings.get("feishu_app_id", ""), settings.get("feishu_app_secret", ""),
                settings.get("feishu_base_id", ""), settings.get("feishu_table_id", ""))
            cli.update_record_fields(t["record_id"], {
                FN_STATUS: ST_FAIL, FN_REMARK: "视频文件不存在：%s" % t["video_path"], FN_LINK: "",
            })
        except Exception:
            pass
        return False
    st = load_state()
    try:
        sa = float(t.get("schedule_at") or 0)
    except (TypeError, ValueError):
        sa = 0
    task = {
        "id": uuid.uuid4().hex[:8],
        "video_path": t["video_path"],
        "video_name": os.path.basename(t["video_path"]),
        "title": t.get("title", "").strip(),
        "sound": t.get("sound", "").strip(),
        "product": t.get("product", "").strip(),
        "profile": str(settings.get("profile_id", "")).strip(),
        "ai_generated": True,
        "schedule_at": sa if sa > time.time() + 15 * 60 else 0,
        "not_before": 0,
        "from_feishu": True,
        "record_id": t.get("record_id", ""),
        "status": "queued",
        "message": "来自飞书表格（已人工确认）",
        "link": "",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    st["tasks"].insert(0, task)
    save_state(st)
    PUB_EVENT.set()
    return True


def feishu_loop():
    """飞书轮询线程：每隔 interval 秒
    1) 把状态=待提交 的标记为待审核（脚本接管，等待运营确认）
    2) 把状态=确认发布 的投进发布队列，完成后写回飞书状态/链接/备注。
    """
    while not FEISHU_STOP.is_set():
        st = load_state()
        s = st["settings"]
        if not (s.get("feishu_enabled") and s.get("feishu_app_id")):
            FEISHU_STOP.wait(5)
            continue
        try:
            from feishu import FeishuClient, FN_STATUS, ST_CONFIRM, ST_DONE, FN_LINK, FN_REMARK
            cli = FeishuClient(s.get("feishu_app_id", ""), s.get("feishu_app_secret", ""),
                               s.get("feishu_base_id", ""), s.get("feishu_table_id", ""))
            # 1. 待提交 -> 待审核（脚本接管，等待运营在飞书确认）
            try:
                pending = cli.claim_and_list_pending()
                for pt in pending:
                    print(f"[feishu] 已接管待审核任务: {pt.get('record_id')} {pt.get('video_path')}")
            except Exception as e:
                print(f"[feishu] 接管待提交失败: {e}")
            # 2. 确认发布 -> 入队发布
            confirms = cli.get_confirm_tasks()
            pushed = 0
            for ct in confirms:
                if _enqueue_feishu_task(ct, s):
                    pushed += 1
            s["feishu_last_sync"] = time.strftime("%Y-%m-%d %H:%M:%S")
            s["feishu_last_count"] = pushed
            s["feishu_last_error"] = ""
            save_state(st)
            if pushed:
                print(f"[feishu] 本轮回传来 {pushed} 条确认发布任务")
        except Exception as e:
            st = load_state()
            st["settings"]["feishu_last_error"] = str(e)[:200]
            st["settings"]["feishu_last_sync"] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_state(st)
            print(f"[feishu] 轮询异常: {e}")
        try:
            FEISHU_STOP.wait(max(15, int(s.get("feishu_interval_sec", 60))))
        except Exception:
            FEISHU_STOP.wait(60)


def restart_feishu_thread():
    """重启飞书轮询线程（配置变更时调用）"""
    global FEISHU_THREAD, FEISHU_STOP
    FEISHU_STOP.set()
    if FEISHU_THREAD and FEISHU_THREAD.is_alive():
        FEISHU_THREAD.join(timeout=8)
    FEISHU_STOP = threading.Event()
    st = load_state()
    s = st["settings"]
    if s.get("feishu_enabled") and s.get("feishu_app_id"):
        FEISHU_THREAD = threading.Thread(target=feishu_loop, daemon=True)
        FEISHU_THREAD.start()


@app.on_event("startup")
def start_worker():
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=ticker_loop, daemon=True).start()
    restart_feishu_thread()  # 启动时按配置恢复飞书轮询
    PUB_EVENT.set()  # 服务重启后自动继续处理队列里剩下的任务


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
