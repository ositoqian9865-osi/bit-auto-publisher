# -*- coding: utf-8 -*-
"""
uploader.py - 通过比特浏览器本地 API 打开窗口，用 Playwright 接管，
自动完成 TikTok Studio 上传：标题 + 音乐 + 挂车商品 + 发布。
2026-09-20 已按真实页面结构（英/西语双语界面）校准。
"""
import asyncio
import json
import re
import time
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

BASE = Path(__file__).resolve().parent
SEL_FILE = BASE / "selectors.json"


def load_selectors():
    return json.loads(SEL_FILE.read_text(encoding="utf-8"))


def _post_json(url, payload, timeout=15):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# ---- 比特浏览器 API 短缓存（2026-10-30 风控修复）----
# 修复：原先每个任务、每次关窗兜底都会重新探测端口并拉全量窗口列表，
# 多账号并发 + 重试时短时间内密集打 /browser/list，触发比特风控。
# 这里对「可用端口」和「窗口列表」做进程内 TTL 缓存，明显降低 list 调用次数。
_BIT_CACHE = {"base": None, "base_ts": 0.0, "list": None, "list_ts": 0.0}
_BASE_TTL = 120      # 可用端口缓存 2 分钟（端口不会频繁变化）
_LIST_TTL = 60      # 窗口元数据列表缓存 1 分钟


def find_bit_api(settings):
    """自动探测比特浏览器 API 端口（54347/54345 都试），返回可用的 base 地址。
    探测结果在 _BASE_TTL 内复用，避免每个任务都逐个端口打 browser/list。"""
    if _BIT_CACHE["base"] and time.time() - _BIT_CACHE["base_ts"] < _BASE_TTL:
        return _BIT_CACHE["base"]
    tried = []
    configured = settings.get("bit_api", "http://127.0.0.1:54345")
    candidates = [configured, "http://127.0.0.1:54347", "http://127.0.0.1:54345"]
    for base in candidates:
        if base in tried:
            continue
        tried.append(base)
        try:
            r = _post_json(f"{base}/browser/list", {"page": 0, "pageSize": 1}, timeout=6)
            if r.get("success"):
                _BIT_CACHE["base"] = base
                _BIT_CACHE["base_ts"] = time.time()
                return base
        except Exception:
            continue
    # 探测失败：清空缓存，下一轮重新探测
    _BIT_CACHE["base"] = None
    _BIT_CACHE["base_ts"] = 0.0
    return None


def _get_profile_list(base):
    """取窗口列表（带 _LIST_TTL 缓存）。成功返回 list；失败向上抛异常由调用方处理。"""
    if _BIT_CACHE["list"] is not None and time.time() - _BIT_CACHE["list_ts"] < _LIST_TTL:
        return _BIT_CACHE["list"]
    r = _post_json(f"{base}/browser/list", {"page": 0, "pageSize": 200}, timeout=15)
    lst = (r.get("data") or {}).get("list") or []
    _BIT_CACHE["list"] = lst
    _BIT_CACHE["list_ts"] = time.time()
    return lst


def resolve_profile(settings):
    """把窗口ID/窗口名/编号 统一解析成真实窗口ID。返回 (base, real_id, name) 或 (None, None, 错误信息)"""
    base = find_bit_api(settings)
    if not base:
        return None, None, "连不上比特浏览器 API（54345/54347 都试过了），请确认比特浏览器已打开且已登录"
    pid = str(settings.get("profile_id", "")).strip()
    try:
        lst = _get_profile_list(base)
    except Exception as e:
        return None, None, f"读窗口列表失败: {e}"
    for p in lst:
        if pid in (str(p.get("id", "")), str(p.get("name", "")), str(p.get("seq", ""))):
            return base, p.get("id"), p.get("name") or p.get("seq")
    return None, None, f"窗口列表里没找到「{pid}」，请到比特浏览器核对窗口名/ID"


async def _close_editor_tip(page):
    dialogs = page.locator('dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true], [class*="modal-content" i], [class*="popover-content" i]').filter(visible=True)
    if not await dialogs.count():
        return False
    box = dialogs.last
    if await box.locator('textarea, [contenteditable=true], input[type=password]').count():
        return False
    body = await box.inner_text(timeout=1200)
    if re.search(r"publish now|post now|publicar ahora|discard|descartar|delete|eliminar|copyright|derechos de autor|verif|consent|aceptar|agree|发布|删除|丢弃|同意|验证|版权", body, re.I):
        return False
    close = box.get_by_role("button", name=re.compile(r"^(close|cerrar|dismiss|not now|ahora no|关闭|暂不|以后再说|×)$", re.I))
    if await close.count() != 1:
        return False
    try:
        await close.click(timeout=1400)
        await page.wait_for_timeout(350)
        return True
    except PWTimeout:
        return False


async def _fill_caption(page, task, settings):
    title = (task.get("title") or "").strip()
    stage = "定位标题编辑器"
    try:
        selectors = [
            "[data-e2e*='caption' i]:is([contenteditable=true],textarea), [data-e2e*='caption' i] [contenteditable=true], [data-e2e*='caption' i] textarea",
            ".public-DraftEditor-content[contenteditable=true], .ProseMirror[contenteditable=true], textarea[placeholder*='description' i], textarea[placeholder*='descripci' i]",
            "[contenteditable=true][role=textbox], [contenteditable=plaintext-only], div[contenteditable=true]",
        ]
        tips = 0
        for attempt in range(120):
            if tips < 3 and await _close_editor_tip(page):
                tips += 1
            for sel in selectors:
                matches = page.locator(sel).filter(visible=True)
                count = await matches.count()
                if count > 1:
                    raise RuntimeError("发现多个候选输入框，已停止以免误填")
                if count:
                    caption = matches.first
                    break
            else:
                await page.wait_for_timeout(500)
                continue
            break
        else:
            raise RuntimeError("未检测到可见编辑器，请检查上传进度、登录状态和弹窗")
        stage = "聚焦标题框"
        # Wait for the editor to become interactive without clicking through overlays.
        deadline = time.monotonic() + 20
        while True:
            if tips < 3 and await _close_editor_tip(page):
                tips += 1
            blocked = await caption.evaluate("""e => {
                const dialogs = document.querySelectorAll('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]');
                for (const d of dialogs) {
                    if (!d.contains(e) && d.getClientRects().length && getComputedStyle(d).visibility !== 'hidden')
                        return '请先在 TikTok 上传页处理弹窗';
                }
                if (e.closest('[inert],[aria-disabled=true],[aria-busy=true]') || e.disabled || e.readOnly)
                    return '编辑器尚未就绪';
                e.scrollIntoView({block:'center',behavior:'instant'});
                e.focus({preventScroll:true});
                return document.activeElement === e ? '' : '编辑器未获得焦点';
            }""", timeout=3000)
            if not blocked:
                await page.wait_for_timeout(300)
                if await caption.evaluate("e => document.activeElement === e", timeout=3000):
                    break
            if time.monotonic() >= deadline:
                raise RuntimeError(blocked or "页面反复抢占焦点，请检查弹窗")
            await page.wait_for_timeout(400)
        stage = "清空预填文件名"
        async def read():
            return await caption.evaluate("e => e.value ?? e.innerText", timeout=3000)
        def norm(t):
            return " ".join(t.replace("\u200b", "").split())
        await caption.select_text(timeout=3000)
        if not await caption.evaluate("e => document.activeElement === e", timeout=3000):
            raise RuntimeError("焦点已移出标题框，已停止")
        await caption.press("Backspace", timeout=3000)
        await page.wait_for_timeout(250)
        if norm(await read()):
            raise RuntimeError("预填内容仍存在")
        if title:
            stage = "输入标题和话题"
            await caption.press_sequentially(title + (" " if "#" in title else ""),delay=45,timeout=max(12000,len(title)*120))
            stage = "核对标题"
            await page.wait_for_timeout(600)
            if norm(await read()) != norm(title):
                raise RuntimeError("页面实际内容与任务不一致，已停止发布")
        else:
            # 5.0 优先点「Historial」历史话题栏（2026-10-24 用户要求）：
            #    不再手动输入历史标题，改为自动读取 TikTok 上传页自带的「Historial」
            #    （历史话题）栏里当前显示的话题，点击前 N 个（默认6）。这些是 TikTok
            #    记录的该账号真实用过的原生话题，点一下即插入真实可点击话题实体，
            #    发布后必然能点进话题页。栏里读不到可点话题时退回手动逐字输入。
            #    ⚠️ _HISTORIAL_CLICK_JS 必须在本段调用之前定义（Python 顺序执行，
            #    之前把它定义在调用后面导致 NameError → Historial 永远点不上，2026-10-24修复）
            _HISTORIAL_CLICK_JS = """(N) => {
                // 定位栏目标题：Historial / History（span/label/div 等）
                const headers=[...document.querySelectorAll('div,span,h3,h4,p,label,button')].filter(e=>{
                    if(!e.offsetParent) return false;
                    const t=(e.innerText||'').trim();
                    return /^(Historial|History)$/i.test(t) && t.length<20;
                });
                let scope=document;
                if(headers.length){
                    let root=headers[0];
                    for(let i=0;i<8 && root.parentElement;i++){
                        root=root.parentElement;
                        const tags=[...root.querySelectorAll('div,span,a,button,li')]
                            .filter(x=>/^#/.test((x.innerText||'').trim()) && x.offsetParent
                                      && (x.innerText||'').trim().length<50);
                        if(tags.length>=1){ scope=root; break; }
                    }
                }
                // 读取栏内第一个"单话题"元素坐标（叶子节点，innerText 不含多个话题）
                // 点过的话题会被消费、栏会重新排列，所以每次只取当前第一个；
                // 关键：只接受 innerText 里只有一个 #话题（不含换行/空格分隔的父容器）
                const leafs=[...scope.querySelectorAll('div,span,a,button,li')]
                    .filter(e=>{
                        if(!e.offsetParent) return false;
                        const raw=(e.innerText||'').trim();
                        if(!raw.startsWith('#') || raw.length>50) return false;
                        // 必须是单话题：不含换行，且去掉#后不含空格（避免选中含多个话题的容器）
                        if(raw.includes('\\n')) return false;
                        const rest=raw.replace(/^#/,'').trim();
                        if(!rest || /\\s/.test(rest)) return false;
                        let body=rest.replace(/[✓✔✓★☆✓♥]/g,'').trim();
                        if(!body || body.length>40) return false;
                        return true;
                    });
                // 取可见的第一个，返回坐标
                for(const e of leafs){
                    const r=e.getBoundingClientRect();
                    if(r.width>0 && r.height>0){
                        return {x:r.x+r.width/2, y:r.y+r.height/2,
                                body:(e.innerText||'').trim().replace(/^#/,'').replace(/[✓✔✓★☆✓♥]/g,'').slice(0,30)};
                    }
                }
                return null;
            }"""
            _historial_n = int(settings.get("historial_top", 7))
            _historial_ok = False
            _hist_err = ""
            # 循环策略：Historial 栏每次点击后会自动重排，不能一次取全部坐标；
            # 每次重新读当前第一个"单话题"叶子，真实鼠标点它，点完再读下一个。
            # 点完每个后重新读（因为栏会变化），连续点 N 个。
            _clicked_cnt = 0
            _clicked_bodies = []
            for _i in range(_historial_n):
                _first = None
                try:
                    _first = await page.evaluate(_HISTORIAL_CLICK_JS)
                except Exception as _e:
                    _hist_err = f"{type(_e).__name__}: {_e}"
                if not _first:
                    break
                # 聚焦标题框末尾（确保插入点正确）
                try:
                    await caption.click()
                    await page.keyboard.press("End")
                    await page.wait_for_timeout(200)
                except Exception:
                    pass
                try:
                    await page.mouse.click(_first["x"], _first["y"])
                    _clicked_cnt += 1
                    _clicked_bodies.append(_first.get("body"))
                    await page.wait_for_timeout(600)
                except Exception as _e:
                    _hist_err = f"{type(_e).__name__}: {_e}"
                    break
            _historial_ok = _clicked_cnt > 0
            print(f"[title] Historial 循环点击 {_clicked_cnt} 个话题（目标 {_historial_n}）: {_clicked_bodies}")
            if _historial_ok:
                await page.wait_for_timeout(800)
                print(f"[title] 已点击 Historial 历史话题栏（点数={_historial_n}），跳过手动输入")
            else:
                # 没点到话题 → 截图记录现场，供排查 Historial 栏是否存在/布局是否变了
                _note = ""
                try:
                    _note = await _dump_fail(page, "historial")
                except Exception:
                    pass
                print(f"[title] 未点到 Historial 历史话题（{_hist_err}），发布将无话题{_note}")

            # 手动标题始终生效（2026-10-27 用户要求）：Historial 历史话题照常自动点，
            # 手动标题文字作为「前缀」加在这些话题前面；没填标题则为空，跳过手动输入。

            if not _historial_ok:
                raise RuntimeError("任务没有标题，且未找到历史话题")
    except Exception as exc:
        try:
            await page.screenshot(path=str(Path(__file__).parent / "data" / "caption_failure.png"), timeout=3000)
        except Exception:
            pass
        reason = str(exc).splitlines()[0][:130] if str(exc) else type(exc).__name__
        return {"ok": False, "error": f"{stage}失败：{reason}"}
    return None


async def _js_click_button_by_texts(page, texts):
    """用 JS 在页面里找 innerText 精确等于 texts 之一的按钮并点击，返回是否点中"""
    arr = json.dumps(texts, ensure_ascii=False)
    return await page.evaluate(
        """(texts) => {
            const buttons = [...document.querySelectorAll('button, [role=button]')];
            for (const t of texts) {
                const b = buttons.find(x => (x.innerText||'').trim() === t);
                if (b) { b.click(); return true; }
            }
            return false;
        }""",
        texts,
    )


async def _js_click_button_in_dialog(page, texts):
    """在弹窗(dialog/浮层)里按文本找按钮点击"""
    return await page.evaluate(
        """(texts) => {
            const scopes = [...document.querySelectorAll('[role=dialog], [class*=modal], [class*=Modal], [class*=drawer], [class*=Drawer], [data-floating-ui-portal]'), document];
            for (const sc of scopes) {
                const buttons = [...sc.querySelectorAll('button, [role=button]')];
                for (const t of texts) {
                    const b = buttons.find(x => (x.innerText||'').trim() === t);
                    if (b) { b.click(); return true; }
                }
            }
            return false;
        }""",
        texts,
    )


async def _visible_text_count(page, kw, max_len=80):
    """统计页面上包含关键词的可见短文本元素数量（用来验证音乐/商品真的挂上了）"""
    if not kw:
        return 0
    try:
        return await page.evaluate(
            """([kw, maxLen]) => {
                return [...document.querySelectorAll('*')].filter(e => {
                    const t = (e.innerText||'').trim();
                    return t.includes(kw) && t.length <= maxLen && e.offsetParent;
                }).length;
            }""",
            [kw, max_len],
        )
    except Exception:
        return 0


async def _anchor_text(page):
    """读编辑器挂车区域(anchor_container)的当前文字"""
    try:
        return await page.evaluate(
            """() => {
                const c = document.querySelector("div[data-e2e='anchor_container']");
                return c ? (c.innerText||'').trim() : null;
            }"""
        )
    except Exception:
        return None


async def _dump_fail(page, tag):
    """失败现场：截图 + 弹窗文字，存到 data 目录方便排查"""
    try:
        BASE.joinpath("data").mkdir(exist_ok=True)
        shot = BASE / "data" / f"fail_{tag}_{int(time.time())}.png"
        await page.screenshot(path=str(shot), timeout=15000)
        snap = await page.evaluate(
            """() => {
                const dss=[...document.querySelectorAll('[role=dialog],[class*=modal],[class*=Modal],[class*=drawer],[class*=Drawer]')];
                let best='';
                for(const d of dss){ if(d.innerText && d.innerText.length>best.length) best=d.innerText; }
                return best.slice(0,300);
            }"""
        )
        return f"（截图: {shot.name}；弹窗: {snap[:120]}）"
    except Exception:
        return ""


async def _close_quiet(page, browser):
    try:
        await page.close()
    except Exception:
        pass
    try:
        await browser.close()
    except Exception:
        pass


async def _click_step_button(page, texts, dialog_only=False):
    """按精确文本点按钮（可见+未禁用）。dialog_only=True 时优先点弹窗里的，
    避开编辑器工具栏的同名按钮（比如工具栏也有个 Agregar）。
    用真实鼠标点坐标（351 窗口 JS click 经常不生效，实证过），
    拿不到坐标再退回 JS 点。"""
    rect = await page.evaluate(
        """([texts, dialogOnly]) => {
            const cands=[...document.querySelectorAll('button, [role=button]')].filter(b=>{
                const t=(b.innerText||'').trim();
                if(!texts.includes(t) || b.disabled) return false;
                const r=b.getBoundingClientRect();
                return r.width>0 && r.height>0;
            });
            if(!cands.length) return null;
            let b=cands[cands.length-1];
            if(dialogOnly){
                const dlg=cands.filter(x=>x.closest('[role=dialog],[class*=modal],[class*=Modal],[class*=Drawer],[class*=drawer],[data-floating-ui-portal]'));
                if(dlg.length) b=dlg[dlg.length-1];
            }
            const r=b.getBoundingClientRect();
            return {x:r.x+r.width/2, y:r.y+r.height/2};
        }""",
        [texts, dialog_only],
    )
    if rect:
        await page.mouse.click(rect["x"], rect["y"])
        return True
    return await page.evaluate(
        """([texts, dialogOnly]) => {
            const cands=[...document.querySelectorAll('button, [role=button]')].filter(b=>{
                const t=(b.innerText||'').trim();
                if(!texts.includes(t) || b.disabled) return false;
                const r=b.getBoundingClientRect();
                return r.width>0 && r.height>0;
            });
            if(!cands.length) return false;
            cands[cands.length-1].click();
            return true;
        }""",
        [texts, dialog_only],
    )


async def _dialog_label_visible(page, anchor_text):
    """弹窗特征文字（如 Nombre del producto）是否还可见 → 用来判断弹窗关没关"""
    try:
        return await page.evaluate(
            """(anchor) => {
                const vis=[...document.querySelectorAll('div,span,h1,h2,h3,p,label,b')].filter(e=>{
                    const t=(e.innerText||'').trim();
                    return t===anchor && e.offsetParent;
                });
                return vis.length>0;
            }""", anchor_text)
    except Exception:
        return False


async def _click_dialog_button(page, anchor_text, texts, js_click=False):
    """在包含 anchor_text 精确文字的最小可见容器里点 texts 中的按钮。
    0(121) 实证：全局找 Agregar 会点到编辑器工具栏的同名按钮，弹窗根本关不上；
    必须以"Nombre del producto"所在容器为界。默认真实鼠标点坐标。"""
    info = await page.evaluate(
        """([anchor, btns, jsClick]) => {
            const vis=[...document.querySelectorAll('div,span,h1,h2,h3,p,label,b')].filter(e=>{
                const t=(e.innerText||'').trim();
                return t===anchor && e.offsetParent && e.querySelectorAll('*').length<=3;
            });
            if(!vis.length) return null;
            let root=vis[0];
            for(let i=0;i<10 && root && root!==document.body;i++){
                root=root.parentElement;
                if(!root) break;
                const bs=[...root.querySelectorAll('button,[role=button]')].filter(b=>{
                    const t=(b.innerText||'').trim();
                    return btns.includes(t) && !b.disabled;
                });
                if(bs.length){
                    const b=bs[bs.length-1];
                    const r=b.getBoundingClientRect();
                    if(r.width>0 && r.height>0){
                        if(jsClick){ b.click(); return {js:true}; }
                        return {x:r.x+r.width/2, y:r.y+r.height/2};
                    }
                }
            }
            return null;
        }""", [anchor_text, texts, js_click])
    if not info:
        return False
    if info.get("js"):
        return True
    await page.mouse.click(info["x"], info["y"])
    return True


async def _post_button_alive(page):
    """发布按钮现状：gone=不存在（说明页面已走/已发布） disabled=灰的（视频还在处理） alive=可点
    注意必须包含 'Programar'：预约模式主按钮叫 Programar，2026-09-29 实证漏了它
    导致预约模式永远判 gone → 假成功（3 批 18 条预约全部假成功的根因）"""
    try:
        return await page.evaluate(
            """() => {
                const names=['Post','Publicar','Publish','发布','Programar','Schedule'];
                const btns=[...document.querySelectorAll("button, [role=button]")];
                const hit=btns.find(b=>{
                    const t=(b.innerText||'').trim();
                    return names.includes(t) && b.offsetParent;
                });
                if(!hit) return 'gone';
                if(hit.disabled || hit.getAttribute('aria-disabled')==='true') return 'disabled';
                if(/disabled|disable/i.test(String(hit.className||''))) return 'disabled';
                return 'alive';
            }"""
        )
    except Exception:
        return "gone"


async def _wait_check_done(page, max_sec=8):
    """等视频检查完成（页面出现/消失 'Verificación en curso' 提示）。
    2026-09-29 试预约实证：检查未完成时点 Programar 会被 TikTok 静默拒绝
    （点了没反应）。用户要求（2026-10-24）：简化审核检测缩短到 5-8 秒，
    不等太久。检测完成或超时返回。"""
    t0 = time.time()
    while time.time() - t0 < max_sec:
        try:
            txt = await page.evaluate("() => document.body.innerText || ''")
            if not re.search(r"Verificación en curso", txt or ""):
                return True
        except Exception:
            return False
        await page.wait_for_timeout(2000)
        # 等待视频检查完成（Verificación en curso）
    return False


async def _click_programar_button(page):
    """预约模式点主按钮 Programar：按钮常在视口外（9/29 实证 y=813 而视口高 625，
    视口外真实鼠标点击打不中），必须先 scrollIntoView 滚进视口，取坐标做命中
    自检（elementFromPoint 必须是按钮本身），再真实鼠标点。返回是否点中。"""
    hit = await page.evaluate(
        """() => {
            for (const b of document.querySelectorAll('button,[role=button]')) {
                if (!b.offsetParent || (b.innerText||'').trim() !== 'Programar') continue;
                b.scrollIntoView({block: 'center'});
                return true;
            }
            return false;
        }""")
    if not hit:
        return False
    await page.wait_for_timeout(1200)
    rc = await page.evaluate(
        """() => {
            for (const b of document.querySelectorAll('button,[role=button]')) {
                if (!b.offsetParent || (b.innerText||'').trim() !== 'Programar') continue;
                const r = b.getBoundingClientRect();
                const cx = r.x + r.width/2, cy = r.y + r.height/2;
                const hitEl = document.elementFromPoint(cx, cy);
                if (!hitEl || !(hitEl === b || b.contains(hitEl))) return null;
                return {x: cx, y: cy};
            }
            return null;
        }""")
    if not rc:
        return False
    await page.mouse.click(rc["x"], rc["y"])
    return True


async def _content_count(page):
    """内容管理页的发布总数（Publicaciones: N）。取不到返回 None。"""
    try:
        txt = await page.evaluate("() => document.body.innerText || ''")
        m = re.search(r"Publicaciones[:：]\s*(\d+)", txt)
        return int(m.group(1)) if m else None
    except Exception:
        return None


_TS_ROW_JS = r"""() => {
    const re=/^\d{1,2}\s*(sept|oct|nov|dic|ene|feb|mar|abr|may|jun|jul|ago),\s*\d{1,2}:\d{2}\s*(a\.\s*m\.|p\.\s*m\.)$/i;
    const els=[...document.querySelectorAll('span,div')]
        .filter(e=>e.offsetParent && re.test((e.innerText||'').trim()));
    return els.length ? els[0].innerText.trim() : null;
}"""


async def _content_probe(page):
    """抓 {cnt, top_ts, in_review}：
    cnt=Publicaciones 总数（抓不到为 None）；
    top_ts=内容列表最新公开条目的时间戳文本（如 '29 sept, 4:17 a. m.'）；
    in_review=页面是否出现 'Contenido en revisión'（新发条目审核中时不显示时间戳，靠这个兜底）"""
    cnt, top_ts, in_review = None, None, False
    try:
        txt = await page.evaluate("() => document.body.innerText || ''")
        m = re.search(r"Publicaciones[:：]\s*(\d+)", txt)
        if m:
            cnt = int(m.group(1))
        in_review = "Contenido en revisión" in (txt or "")
    except Exception:
        pass
    try:
        top_ts = await page.evaluate(_TS_ROW_JS)
    except Exception:
        top_ts = None
    return {"cnt": cnt, "top_ts": top_ts, "in_review": in_review}


async def _content_probe_loop(page, tries=6, gap_ms=5000):
    """轮询抓内容页：cnt 和 top_ts 都抓到才提前返回；一直抓不全就返回最后一轮结果。
    并行跑时页面加载慢（2026-09-29 实证固定等 8s 会抓空 → 假阴性误报），这里每轮 reload 重试。"""
    last = {"cnt": None, "top_ts": None, "in_review": False}
    for _i in range(tries):
        try:
            last = await _content_probe(page)
        except Exception:
            last = {"cnt": None, "top_ts": None, "in_review": False}
        if last.get("cnt") is not None and last.get("top_ts"):
            return last
        try:
            await page.reload(timeout=60000, wait_until="domcontentloaded")
        except Exception:
            pass
        await page.wait_for_timeout(gap_ms)
    return last


async def _post_dialog_visible(page):
    """发布确认弹窗是否还在（TikTok 会问：视频还在检查，要现在发吗）"""
    try:
        txt = await page.evaluate("() => document.body.innerText || ''")
        return "Seguir con la publicación" in txt
    except Exception:
        return False


async def _click_publish_now(page):
    """点弹窗里的「Publicar ahora」确认发布。返回是否点到。"""
    try:
        btn = page.get_by_text("Publicar ahora", exact=True).first
        box = await btn.bounding_box()
        if not box:
            return False
        await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        return True
    except Exception:
        return False


async def _dismiss_check_problems(page):
    """发布前检测(Comprobaciones)面板处理：用户要求（2026-10-24）检测环节不卡发布——
    检测转圈缓慢 / 显示检测有问题 / 显示检测不能发布，都直接放行继续点发布按钮。
    返回 True=检测环节已放行。"""
    try:
        sel = load_selectors()
        title_kw = sel.get("check_panel_title", ["Comprobaciones"])
        problem_kw = sel.get("check_problem_mark", ["Se han detectado problemas"])
        ok_kw = sel.get("check_ok_mark", ["No se han detectado problemas"])
        cont_kw = sel.get("check_continue_btn", ["Continuar"])
        # 检测"进行中/转圈/不能发布"的提示（放行条件，不只等明确问题）
        busy_kw = ["Verificación en curso", "verificando", "checking", "comprobando",
                   "comprobaciones en curso", "in progress", "cargando",
                   "no puede publicar", "no se puede publicar", "no puede publicarse",
                   "cannot publish", "can't post", "cannot be published"]
        txt = await page.evaluate("() => document.body.innerText || ''")
        tl = txt.lower()
        # 面板必须在场（有 Comprobaciones / 检测标题）
        if not any(k.lower() in tl for k in title_kw):
            return False
        # 明确"未检测到问题" → 无需处理
        if any(k.lower() in tl for k in ok_kw):
            return False
        # 检测有问题 或 检测进行中/转圈/不能发布 → 视为需要放行
        has_problem = any(k.lower() in tl for k in problem_kw)
        is_busy = any(k.lower() in tl for k in busy_kw)
        if not has_problem and not is_busy:
            # 面板在场但既没"问题"也没"进行中"，可能是正常已通过，放行
            return True
        # 点「继续发布/仍要发布」确认按钮（如有）
        clicked = False
        for c in cont_kw:
            try:
                btn = page.get_by_text(c, exact=True).first
                box = await btn.bounding_box()
                if box:
                    await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    clicked = True
                    print(f"[check] 检测{'有问题' if has_problem else '进行中/转圈'}，已点「{c}」继续发布（关掉照发）")
                    break
            except Exception:
                continue
        if not clicked:
            reason = "检测有问题" if has_problem else "检测进行中/转圈"
            print(f"[check] {reason}，未找到继续按钮，直接放行继续点发布（用户要求不卡检测）")
        await page.wait_for_timeout(800)
        return True
    except Exception:
        return False



async def _minimize(browser):
    try:
        session = await browser.new_browser_cdp_session()
        info = await session.send("Browser.getWindowForTarget")
        await session.send(
            "Browser.setWindowBounds",
            {"windowId": info["windowId"], "bounds": {"windowState": "minimized"}},
        )
    except Exception:
        pass


async def _fullscreen_upload(page):
    await page.bring_to_front()
    session = await page.context.new_cdp_session(page)
    try:
        info = await session.send("Browser.getWindowForTarget")
        wid = {"windowId": info["windowId"]}
        async def state():
            return (await session.send("Browser.getWindowBounds", wid))["bounds"]["windowState"]
        async def switch(target):
            await session.send("Browser.setWindowBounds", {**wid, "bounds":{"windowState":target}})
            for _ in range(16):
                await asyncio.sleep(.25)
                if await state() == target:
                    await asyncio.sleep(.6)
                    return True
            return False
        for target in ("fullscreen", "maximized"):
            try:
                current = await state()
                if current == "fullscreen":
                    return current
                if current != "normal" and not await switch("normal"):
                    continue
                if await switch(target):
                    return target
            except Exception as exc:
                print("[window]", target, exc)
        return "unchanged"
    finally:
        await session.detach()


# ---------- 预约发布（Ajustes → Cuándo publicar → Programación） ----------
_SCHED_TZ_OFFSET = -6  # 账号时区：墨西哥城 UTC-6（2022年起无夏令时，实证：北京17:14时页面显示03:30）

_MONTH_MAP = {"ene":"01","feb":"02","mar":"03","abr":"04","may":"05","jun":"06",
              "jul":"07","ago":"08","sep":"09","oct":"10","nov":"11","dic":"12",
              "jan":"01","apr":"04","aug":"08","sep":"09","oct":"10","dec":"12"}


def _norm_date(s):
    """把日期文本统一成 'YYYY-MM-DD'。支持 '2026-10-24' 和西语 '24 oct 2026'。
    解析不了返回 None"""
    if not s:
        return None
    s = (s or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{1,2})\s+([a-z]{3,9})\s+(\d{4})$", s, re.I)
    if m:
        day, mon, year = m.group(1), m.group(2).lower(), m.group(3)
        mm = _MONTH_MAP.get(mon[:3])
        if mm:
            return f"{year}-{mm}-{int(day):02d}"
    return None



async def _sched_boxes(page):
    """在"Cuándo publicar"区域找时间/日期两个下拉框，返回 [{'kind','tag','value','x','y'}]"""
    return await page.evaluate(
        r"""() => {
            const tRe=/^\d{1,2}:\d{2}$/;
            // 日期支持两种格式：'2026-10-24' 或西语 '24 oct 2026'（TikTok 按账号语言本地化）
            const dRe1=/^\d{4}-\d{2}-\d{2}$/;
            const dRe2=/^\d{1,2}\s+[a-z]{3,9}\s+\d{4}$/i;
            const isDate=t=>dRe1.test(t)||dRe2.test(t);
            const labels=[...document.querySelectorAll('div,span,h2,h3,p,label,b')]
                .filter(e=>e.offsetParent && (e.innerText||'').trim().startsWith('Cuándo publicar'));
            if(!labels.length) return null;
            let root=labels[labels.length-1];
            for(let i=0;i<10 && root && root!==document.body;i++){
                root=root.parentElement;
                if(!root) continue;
                const got={};
                for(const e of root.querySelectorAll('input,select,div,span')){
                    if(!e.offsetParent) continue;
                    const t=(e.tagName==='INPUT'||e.tagName==='SELECT')?(e.value||''):(e.innerText||'').trim();
                    const kind=tRe.test(t)?'time':(isDate(t)?'date':null);
                    if(!kind||got[kind]) continue;
                    const r=e.getBoundingClientRect();
                    if(r.width<40||r.width>420||r.height<18||r.height>80) continue;
                    got[kind]={kind:kind,tag:e.tagName,value:t,
                               ro:(e.tagName==='INPUT'&&!!e.readOnly),
                               w:r.width, x:r.x+r.width/2, y:r.y+r.height/2};
                }
                if(got.time&&got.date) return [got.time,got.date];
            }
            return null;
        }"""
    )


# 时间选项扫描：找所有可见的 HH:MM 叶子 → 锁定"包含最多时间条目的容器"（即打开的
# 时间下拉面板）→ 在面板内选 want..+90分钟 里最近一档；排除时间框自身（坐标接近框中心）
_TIME_SCAN_JS = r"""([want, bx, by]) => {
    const isT=/^\d{1,2}:\d{2}$/;
    const toMin=s=>{const m=s.match(/^(\d{1,2}):(\d{2})$/); return m?(+m[1])*60+(+m[2]):null;};
    const wm=toMin(want);
    const leaves=[];
    for(const e of document.querySelectorAll('div,span,li,button,td,[role=option]')){
        if(!e.offsetParent) continue;
        if(e.children.length>0) continue;
        const t=(e.innerText||'').trim();
        if(!isT.test(t)) continue;
        const r=e.getBoundingClientRect();
        if(r.width<20||r.height<10) continue;
        leaves.push({t:t, m:toMin(t), x:r.x+r.width/2, y:r.y+r.height/2, el:e});
    }
    if(!leaves.length) return null;
    const counts=new Map();
    for(const lf of leaves){
        let p=lf.el.parentElement;
        while(p && p!==document.body){ counts.set(p,(counts.get(p)||0)+1); p=p.parentElement; }
    }
    let bestCnt=0, bestEl=null;
    for(const [el,c] of counts){
        if(c>bestCnt || (c===bestCnt && bestEl && el.contains(bestEl))){ bestCnt=c; bestEl=el; }
    }
    const inPanel = bestCnt>=3 ? leaves.filter(lf=>bestEl.contains(lf.el)) : leaves;
    const byT={};
    for(const lf of inPanel){ if(!byT[lf.t]) byT[lf.t]=lf; }
    const list=Object.values(byT).filter(o=>o.m>=wm && o.m-wm<=90).sort((a,b)=>a.m-b.m);
    if(!list.length) return null;
    const cand=list.find(o=>!(Math.abs(o.x-bx)<45 && Math.abs(o.y-by)<28));
    return cand ? {t:cand.t, x:cand.x, y:cand.y} : null;
}"""


async def _read_sched_box(page, kind):
    """读时间/日期框当前显示的值（kind: 'time'|'date'），失败 None"""
    try:
        bs = await _sched_boxes(page)
        for b in (bs or []):
            if b["kind"] == kind:
                return b["value"]
    except Exception:
        pass
    return None


def _to_min(s):
    m = re.match(r"^(\d{1,2}):(\d{2})$", (s or "").strip())
    return (int(m.group(1)) * 60 + int(m.group(2))) if m else None


# 时间双列选择器扫描（带诊断）：面板结构是「小时列 : 分钟列」。注意面板平时藏在
# DOM 里不显示（9/23 实证：点框中心不展开），要返回 spread（数字y散布）判断是否真展开
_TIME_COLS_JS = r"""([hh, mm]) => {
    let panel=null, colonX=null;
    for(const e of document.querySelectorAll('div,span')){
        if(!e.offsetParent || e.children.length>0) continue;
        if((e.innerText||'').trim()!==':') continue;
        const r=e.getBoundingClientRect();
        let p=e.parentElement;
        for(let i=0;i<8 && p && p!==document.body;i++){
            const nums=[...p.querySelectorAll('div,span,li,button')].filter(x=>{
                if(!x.offsetParent||x.children.length>0) return false;
                return /^\d{1,2}$/.test((x.innerText||'').trim());
            });
            if(nums.length>=20){ panel=p; colonX=r.x+r.width/2; break; }
            p=p.parentElement;
        }
        if(panel) break;
    }
    if(!panel) return {found:false};
    const pr=panel.getBoundingClientRect();
    const items=[...panel.querySelectorAll('div,span,li,button')].filter(x=>{
        if(!x.offsetParent||x.children.length>0) return false;
        return /^\d{1,2}$/.test((x.innerText||'').trim());
    }).map(x=>{const r=x.getBoundingClientRect();
        return {t:(x.innerText||'').trim(), x:r.x+r.width/2, y:r.y+r.height/2};});
    const ys=items.map(i=>i.y);
    const spread=Math.max(...ys)-Math.min(...ys);
    const hours=items.filter(i=>i.x<colonX), mins=items.filter(i=>i.x>=colonX);
    const nearest=(arr,val)=>arr.length?arr.reduce((a,b)=>
        Math.abs(parseInt(b.t)-val)<Math.abs(parseInt(a.t)-val)?b:a):null;
    const h=nearest(hours,parseInt(hh)), m=nearest(mins,parseInt(mm));
    return {found:true, spread:spread, n:items.length,
            panel:{x:pr.x,y:pr.y,w:pr.width,h:pr.height},
            hs:hours, ms:mins,
            h: h?{x:h.x,y:h.y,t:h.t}:null, m: m?{x:m.x,y:m.y,t:m.t}:null};
}"""


# 把目标小时/分钟"滚到列中间"的脚本：JS 里直接改列内层容器的 scrollTop，
# 只动那一列、不动整页（9/23 实证：用鼠标滚轮滚不稳，会出现项滚不出可视区）
_SCROLL_ITEM_JS = r"""([val, side]) => {
    let panel=null, colonX=null;
    for(const e of document.querySelectorAll('div,span')){
        if(!e.offsetParent || e.children.length>0) continue;
        if((e.innerText||'').trim()!==':') continue;
        const r=e.getBoundingClientRect();
        let p=e.parentElement;
        for(let i=0;i<8 && p && p!==document.body;i++){
            const nums=[...p.querySelectorAll('div,span,li,button')].filter(x=>{
                if(!x.offsetParent||x.children.length>0) return false;
                return /^\d{1,2}$/.test((x.innerText||'').trim());});
            if(nums.length>=20){ panel=p; colonX=r.x+r.width/2; break; }
            p=p.parentElement;
        }
        if(panel) break;
    }
    if(!panel) return {ok:false, why:'noPanel'};
    const pr=panel.getBoundingClientRect();
    const items=[...panel.querySelectorAll('div,span,li,button')].filter(x=>{
        if(!x.offsetParent||x.children.length>0) return false;
        return /^\d{1,2}$/.test((x.innerText||'').trim());});
    const cands=items.filter(x=>{
        const r=x.getBoundingClientRect();
        const isHour=(r.x+r.width/2) < colonX;
        const v=parseInt((x.innerText||'').trim(),10);
        return v===val && (side==='h' ? isHour : !isHour);
    });
    if(!cands.length) return {ok:false, why:'noItem'};
    const el=cands[0];
    let sc=el.parentElement, g=0, boxEl=null;
    while(sc && sc!==document.body && g++<10){
        if(sc.scrollHeight > sc.clientHeight+6){ boxEl=sc; break; }
        sc=sc.parentElement;
    }
    if(boxEl){
        const tr=el.getBoundingClientRect(), cr=boxEl.getBoundingClientRect();
        boxEl.scrollTop += (tr.y+tr.height/2) - (cr.y+cr.height/2);
    }
    const r2=el.getBoundingClientRect();
    return {ok:true, x:r2.x+r2.width/2, y:r2.y+r2.height/2,
            py:pr.y, ph:pr.height, scrolled: !!boxEl, t:(el.innerText||'').trim()};
}"""


async def _pick_sched_time(page, box, want):
    """时间双列滚动选择器。probe 实证机制：点框中心=开/关面板（切换式）、
    点某项=选中且框值即时更新、点面板外空白=收起并保留。
    每步截图+写日志到 app/data/sched_log.txt，复核以页面显示值为准。"""
    def _log(msg):
        try:
            with open("app/data/sched_log.txt", "a", encoding="utf-8") as f:
                f.write(time.strftime("[%H:%M:%S] ") + msg + "\n")
        except Exception:
            pass

    async def _shot(tag):
        try:
            await page.screenshot(path=f"app/data/sched_{tag}_{int(time.time())}.png")
        except Exception:
            pass

    async def _spread():
        """返回 (info, spread)；info=None/spread=-1 表示页面里找不到面板元素"""
        try:
            info = await page.evaluate(_TIME_COLS_JS, [str(int(hh)), str(int(mm))])
        except Exception:
            return None, -1
        if info and info.get("found"):
            return info, info.get("spread", 0)
        return None, -1

    async def _panel_ok(timeout_s=3.0):
        """轮询到"连续两次 spread>60"才算真展开（躲开展开动画的中间态）"""
        t0 = time.time()
        good = 0
        last = None
        while time.time() - t0 < timeout_s:
            info, sp = await _spread()
            if sp > 60:
                good += 1
                last = info
                if good >= 2:
                    return last
            else:
                good = 0
            await page.wait_for_timeout(320)
        return None

    async def _open_panel():
        """确保时间面板展开（切换式：点框中心 开/关）"""
        if await _panel_ok(1.3):
            return True
        for t in range(3):
            await page.mouse.click(box["x"], box["y"])
            info = await _panel_ok(4.0)
            _log(f"  open_panel try{t}: {'开' if info else '没开'}")
            if info:
                return True
        return False

    async def _click_col(side, val):
        """点目标小时/分钟：用 JS 把目标项滚到列中间，再用真实鼠标点"""
        for _t in range(3):
            info = await _panel_ok(3.0)
            if not info:
                return False
            try:
                hit = await page.evaluate(_SCROLL_ITEM_JS, [int(val), side])
            except Exception as e:
                _log(f"  click_col {side}{val} JS异常 {type(e).__name__}")
                return False
            if not hit or not hit.get("ok"):
                _log(f"  click_col {side}{val} 找不到项 {hit}")
                await page.wait_for_timeout(400)
                continue
            pr = info["panel"]
            if not (pr["y"] + 6 <= hit["y"] <= pr["y"] + pr["h"] - 6):
                _log(f"  click_col {side}{val} 滚后 y={hit['y']:.0f} "
                     f"不在 {pr['y']:.0f}~{pr['y'] + pr['h']:.0f}")
                await page.wait_for_timeout(500)
                continue
            await page.mouse.click(hit["x"], hit["y"])
            await page.wait_for_timeout(850)
            _log(f"  click_col {side}{val} 点@({hit['x']:.0f},{hit['y']:.0f})"
                 f"{'' if hit.get('scrolled') else ' (列内没找到滚动容器)'}")
            return True
        return False

    async def _set_col(key, side, val):
        """设一列并立刻用框值复核，最多 3 次"""
        for _t in range(3):
            if not await _open_panel():
                _log(f"{key}: 面板打不开")
                return False
            if not await _click_col(side, val):
                continue
            cur = await _read_sched_box(page, "time")
            if not cur or ":" not in cur:
                continue
            try:
                ch, cmv = int(cur.split(":")[0]), int(cur.split(":")[1])
            except Exception:
                continue
            if (key == "h" and ch == int(val)) or (key == "m" and cmv == int(val)):
                return True
            _log(f"{key}: 点完框值={cur} 不符（要{val}），重试")
        return False

    # 分钟列只有 00~55 每 5 分钟一档：把目标时间对齐到最近的 5 分钟档（39→40、42→40、43→45）
    wm = _to_min(want)
    wm = (wm + 2) // 5 * 5
    if wm >= 24 * 60:
        wm -= 24 * 60
    want = f"{wm // 60:02d}:{wm % 60:02d}"
    hh, mm = want.split(":")
    close_x, close_y = box["x"] + 320, box["y"]  # Ajustes 卡片右侧空白（面板外、惰性）
    _log(f"want={want} box=({box['x']:.0f},{box['y']:.0f})")
    for attempt in range(2):
        info, sp = await _spread()
        if sp > 60:
            _log(f"attempt{attempt}: 面板原本开着(spread={sp})，先收起")
            await page.mouse.click(close_x, close_y)
            await page.wait_for_timeout(800)
        await _open_panel()
        await _shot(f"open{attempt}")
        okh = await _set_col("h", "h", int(hh))
        okm = await _set_col("m", "m", int(mm))
        cur = await _read_sched_box(page, "time")
        cm = _to_min(cur)
        _log(f"attempt{attempt}: 小时{'OK' if okh else 'NG'} 分钟{'OK' if okm else 'NG'} "
             f"框值={cur} (want={want})")
        if cur and cm is not None and wm <= cm <= wm + 90:
            # 收面板（点卡片右侧空白），收完再复核一次
            await page.mouse.click(close_x, close_y)
            await page.wait_for_timeout(900)
            cur2 = await _read_sched_box(page, "time")
            cm2 = _to_min(cur2)
            _log(f"attempt{attempt}: 收起后框值={cur2}")
            if cur2 and cm2 is not None and wm <= cm2 <= wm + 90:
                return cur2
        await _shot(f"fail{attempt}")
    return None


async def _pick_sched_date(page, box, date_str):
    """选日期：下拉是日历格子（9/23 实证），点开日历后点目标"日"格子。
    本批目标日期都在当月（今天或明天），不需要翻月。成功 True"""
    def _log(msg):
        try:
            with open("app/data/sched_log.txt", "a", encoding="utf-8") as f:
                f.write(time.strftime("[%H:%M:%S] ") + "[date] " + msg + "\n")
        except Exception:
            pass

    target_day = str(int(date_str[8:10]))
    _log(f"want={date_str} day={target_day} box=({box['x']:.0f},{box['y']:.0f})")
    await page.mouse.click(box["x"], box["y"])  # 打开日历
    await page.wait_for_timeout(1000)
    hit = await page.evaluate(
        r"""([day]) => {
            const leaves=[];
            for(const e of document.querySelectorAll('div,span,button,td')){
                if(!e.offsetParent) continue;
                if((e.innerText||'').trim()!==day) continue;
                if(e.children.length>0) continue;
                const r=e.getBoundingClientRect();
                if(r.width<10||r.height<10) continue;
                // 9/29 实证：当月可用格子 class 带 valid（"day valid"），跨月补位格子
                // 只有 "day" 且点了无效——9/29 的 0(11)/0(12) 两次失败都是点到上月尾巴
                // 的灰色 30。优先级：valid > 非禁用 > 文字颜色深（当月）> 最靠上
                const cls=' '+(e.className||'')+' ';
                const valid=/\bvalid\b/.test(cls) || !!e.closest('.valid');
                const disabled=!!e.disabled || e.getAttribute('aria-disabled')==='true'
                    || !!e.closest('[disabled],[aria-disabled="true"]');
                let lum=255;
                const m=getComputedStyle(e).color.match(/\d+/g);
                if(m&&m.length>=3) lum=0.299*m[0]+0.587*m[1]+0.114*m[2];
                leaves.push({el:e, x:r.x+r.width/2, y:r.y+r.height/2,
                             valid:valid, disabled:disabled, lum:lum});
            }
            if(!leaves.length) return null;
            let pool=leaves.filter(l=>l.valid&&!l.disabled);
            if(!pool.length) pool=leaves.filter(l=>!l.disabled);
            if(!pool.length) pool=leaves;
            if(pool.length>1){
                const minL=Math.min.apply(null,pool.map(l=>l.lum));
                const deep=pool.filter(l=>l.lum<=minL+40);
                if(deep.length) pool=deep;
            }
            let pick=pool[0];
            for(const lf of pool){ if(lf.y<pick.y) pick=lf; }
            return {x:pick.x, y:pick.y, n:pool.length, nAll:leaves.length};
        }""", [target_day])
    if not hit:
        _log("没找到目标格子（日历里没有匹配文本）")
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(400)
        return None
    _log(f"候选{hit.get('nAll')}个→pool{hit.get('n')}个，点@({hit['x']:.0f},{hit['y']:.0f})")
    await page.mouse.click(hit["x"], hit["y"])
    await page.wait_for_timeout(900)
    cur = await _read_sched_box(page, "date")
    _log(f"点击后框值={cur} (want={date_str})")
    if _norm_date(cur) == _norm_date(date_str):
        return date_str
    # 没生效就再点一次（有的日历要点两下：先选中再确认）
    await page.mouse.click(hit["x"], hit["y"])
    await page.wait_for_timeout(900)
    cur = await _read_sched_box(page, "date")
    _log(f"二击后框值={cur} (want={date_str})")
    return date_str if _norm_date(cur) == _norm_date(date_str) else None


async def _pick_sched_option(page, box, want):
    """按框类型分派：时间用 _pick_sched_time，日期用 _pick_sched_date。
    返回实际选中的文本，失败返回 None"""
    if box["tag"] == "SELECT":
        ok = await page.evaluate(
            """(want) => {
                for (const s of document.querySelectorAll('select')) {
                    if (!s.offsetParent) continue;
                    const opt=[...s.options].find(o=>o.text.trim()===want);
                    if(opt){ s.value=opt.value;
                        s.dispatchEvent(new Event('change',{bubbles:true})); return true; }
                }
                return false;
            }""", want)
        return want if ok else None
    if len(want) == 5:  # HH:MM
        return await _pick_sched_time(page, box, want)
    ok = await _pick_sched_date(page, box, want)
    return want if ok else None


# TikTok 选 Programación 后会弹"允许保存用于定时发布"确认框（2026-10-27 实证：
# 弹窗不关掉就找不到时间/日期框，导致"选了 Programación 但没找到时间/日期框"）。
# 这里定位问题文本所在的对话框，再点其中的 Permitir 按钮（返回坐标）
_SCHED_PERMIT_JS = r"""() => {
    const isPermitir = e => {
        if(!e.offsetParent) return false;
        const t=(e.innerText||'').trim();
        return t==='Permitir' && e.children.length===0;
    };
    const btns=[...document.querySelectorAll('button,div,span')].filter(isPermitir);
    if(!btns.length) return null;
    let target=btns[0];
    // 优先选"publicación programada"确认弹窗里的 Permitir（弹窗文字为 se guarde para una publicación programada）
    for(const b of btns){
        let p=b, inDialog=false;
        for(let i=0;i<8 && p && p!==document.body;i++){
            p=p.parentElement; if(!p) break;
            const txt=p.innerText||'';
            if(/para una publicaci[oó]n programada/i.test(txt) || /[¿?][Qq]uieres permitir/i.test(txt)){
                inDialog=true; break;
            }
        }
        if(inDialog){ target=b; break; }
    }
    const r=target.getBoundingClientRect();
    return {x:r.x+r.width/2, y:r.y+r.height/2};
}"""


async def _submit_schedule_only(page, note, epoch):
    vals = {b["kind"]: b["value"] for b in (await _sched_boxes(page) or [])}
    if not epoch or epoch <= time.time()+900 or not note.startswith(
            time.strftime("%Y-%m-%d %H:%M",time.gmtime(epoch-6*3600))):
        return False
    if _norm_date(vals.get("date")) != note[:10] or vals.get("time") != note[11:16]:
        return False
    button = page.locator("button,[role=button]").filter(
        has_text=re.compile(r"^\s*(Programar|Schedule)\s*$",re.I),visible=True)
    if await button.count() != 1:
        return False
    await button.click(timeout=5000)
    return True


async def _set_schedule(page, epoch):
    """选 Programación 并设置预约时间（epoch 按账号时区 UTC-6 换算）。
    返回 (True, 'YYYY-MM-DD HH:MM') 或 (False, 原因)"""
    import datetime as _dt
    # 注意：offset 是 -6（UTC-6），要用"加"号；写减号会变成 UTC+6（9/23 实锤：想要 MX 05:20
    # 结果算成 17:20，页面明明已选对却被判失败）
    local = _dt.datetime.utcfromtimestamp(epoch) + _dt.timedelta(hours=_SCHED_TZ_OFFSET)
    # TikTok 预约时间选择器分钟只有 5 分钟一档（05/10/.../55），分钟向上取整到 5 的倍数，
    # 保证算出的时间一定能选中（2026-10-28 用户提示；自动处理跨小时/跨天进位）
    local = local.replace(second=0, microsecond=0)
    _rem = local.minute % 5
    if _rem:
        local = local + _dt.timedelta(minutes=5 - _rem)
    date_str = local.strftime("%Y-%m-%d")
    time_str = local.strftime("%H:%M")
    try:
        await page.evaluate(
            """() => {
                const lab=[...document.querySelectorAll('div,span,h2,h3')].find(e=>
                    e.offsetParent && (e.innerText||'').trim().startsWith('Cuándo publicar'));
                if(lab) lab.scrollIntoView({block:'center'});
            }"""
        )
        await page.wait_for_timeout(800)
    except Exception:
        pass
    # 点 Programación 单选（真实鼠标点）
    rc = await page.evaluate(
        """() => {
            const els=[...document.querySelectorAll('label,div,span')].filter(e=>{
                const t=(e.innerText||'').trim();
                return t==='Programación' && e.offsetParent;
            });
            if(!els.length) return null;
            let best=els[0];
            for(const e of els){ if((e.innerText||'').length<(best.innerText||'').length) best=e; }
            const r=best.getBoundingClientRect();
            return {x:r.x+r.width/2, y:r.y+r.height/2};
        }"""
    )
    if not rc:
        return False, "找不到 Programación 选项"
    await page.mouse.click(rc["x"], rc["y"])
    await page.wait_for_timeout(1200)
    # 处理"是否允许保存用于定时发布"确认弹窗：选 Programación 后 TikTok 会弹出，
    # 不点掉就找不到时间/日期框。循环检测几次，出现就点 Permitir（真实鼠标点）
    for _mi in range(8):
        perm = await page.evaluate(_SCHED_PERMIT_JS)
        if perm:
            await page.mouse.click(perm["x"], perm["y"])
            await page.wait_for_timeout(900)
            break
        await page.wait_for_timeout(700)
    await page.wait_for_timeout(500)
    # 选 Programación 后时间/日期选择器可能还没渲染好，轮询等它出现（每次隔 700ms，最多 8 次）
    boxes = None
    for _bi in range(8):
        boxes = await _sched_boxes(page)
        if boxes:
            break
        await page.wait_for_timeout(700)
    if not boxes:
        return False, "选了 Programación 但没找到时间/日期框"
    t_pick, d_pick = None, None
    for b in boxes:
        want = time_str if b["kind"] == "time" else date_str
        got = await _pick_sched_option(page, b, want)
        if b["kind"] == "time":
            t_pick = got
        else:
            d_pick = got
    if not t_pick or not d_pick:
        return False, f"时间/日期没选上（时间={t_pick} 日期={d_pick}）"
    await page.wait_for_timeout(600)
    boxes2 = await _sched_boxes(page)
    if boxes2:
        vals = {b["kind"]: b["value"] for b in boxes2}
        t_ok = vals.get("time") == t_pick
        d_ok = _norm_date(vals.get("date")) == _norm_date(d_pick)
        if not t_ok or not d_ok:
            return False, f"复核失败：页面显示 {vals.get('date')} {vals.get('time')}，应为 {d_pick} {t_pick}"
    return True, f"{d_pick} {t_pick}"


async def run_publish(task, settings, progress=None):
    sel = load_selectors()

    def _prog(msg):
        # 实时进度：每到一个节点刷新控制台任务消息，让用户看到在哪个步骤
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    # 1. 探测 API 并解析窗口（支持填窗口名/编号，自动转成真实ID）
    #    支持任务级窗口：task 里带 profile 字段就优先用它（不同批次发不同窗口）
    eff_settings = dict(settings)
    if task.get("profile"):
        eff_settings["profile_id"] = task["profile"]
    base, profile_id, pname = resolve_profile(eff_settings)
    if not base:
        return {"ok": False, "error": pname}

    # 2. 请求比特浏览器打开窗口
    try:
        r = _post_json(f"{base}/browser/open", {"id": profile_id}, timeout=90)
    except Exception as e:
        return {"ok": False, "retry": True,
                "error": f"连不上比特浏览器（请先把比特浏览器软件打开）: {e}"}
    if not r.get("success"):
        msg = str(r.get("msg", ""))
        if "内存" in msg:
            return {"ok": False, "retry": True,
                    "error": "电脑内存不够（>95%），关掉一些程序后会自动重试"}
        return {"ok": False, "error": f"比特浏览器打开窗口失败: {r}"}
    ws = r["data"]["ws"]

    async with async_playwright() as pw:
        browser = None
        for _cdp_try in range(2):
            try:
                # 9/23 实证：窗口 status=1 但 CDP 通道卡死（connect 一直挂），
                # 必须关窗口重开才能恢复；所以这里失败就重启窗口再连一次
                browser = await pw.chromium.connect_over_cdp(ws, timeout=25000)
                break
            except Exception as _e:
                if _cdp_try == 1:
                    return {"ok": False, "retry": True,
                            "error": f"连不上浏览器调试通道（{type(_e).__name__}），稍后自动重试"}
                try:
                    _post_json(f"{base}/browser/close", {"id": profile_id}, timeout=60)
                except Exception:
                    pass
                await asyncio.sleep(7)
                try:
                    r2 = _post_json(f"{base}/browser/open", {"id": profile_id}, timeout=120)
                    ws = ((r2.get("data") or {}).get("ws")) or ws
                except Exception:
                    pass
                await asyncio.sleep(4)
        context = browser.contexts[0]
        # 先清掉遗留的编辑页（失败中断会留下页，攒多了窗口变卡、挂车/音频容易失败）
        _stale = 0
        for _pg in list(context.pages):
            try:
                if "tiktokstudio/upload" in (_pg.url or ""):
                    await _pg.close()
                    _stale += 1
            except Exception:
                pass
        if _stale:
            await asyncio.sleep(1.5)
        page = await context.new_page()
        page.set_default_timeout(45000)

        _prog("正在全屏显示上传窗口…")
        try:
            mode = await asyncio.wait_for(_fullscreen_upload(page), timeout=16)
            print("[window] upload:", mode, flush=True)
        except Exception as exc:
            print("[window] failed:", exc, flush=True)

        # 3. 打开上传页（冷启动/网络慢时 30 秒不够，给 90 秒并重试一次）
        upload_url = settings.get("upload_url", "https://www.tiktok.com/tiktokstudio/upload")
        opened = False
        for nav_try in range(2):
            try:
                await page.goto(upload_url, timeout=90000, wait_until="domcontentloaded")
                opened = True
                break
            except Exception:
                await page.wait_for_timeout(2000)
        if not opened:
            note = await _dump_fail(page, "goto")
            await _close_quiet(page, browser)
            return {"ok": False, "retry": True,
                    "error": f"上传页 90 秒没打开（网络慢或窗口刚启动），30秒后自动重试{note}"}
        try:
            await page.locator("input[type='file']").first.wait_for(
                state="attached", timeout=40000)
        except PWTimeout:
            await _close_quiet(page, browser)
            return {"ok": False, "retry": True,
                    "error": "上传页打不开：窗口可能没登录 TikTok，或页面加载慢，30秒后自动重试"}

        # 4. 传视频，等编辑器出来（上传+处理可能要几分钟）
        _prog("已进入上传页，正在上传视频…")
        await page.set_input_files("input[type='file']", task["video_path"])
        _prog("正在填写并核对标题…")
        failure = await _fill_caption(page, task, settings)
        if failure:
            return failure

        # 6. 加音乐：Sonidos → Favoritos → 点歌名行最右边的红色+号（真实鼠标点）
        #    硬性验证：屏幕下方时间轴出现歌名音轨才算挂上（2026-09-21 用户截图+实测确认）
        sound_ok = False
        if task.get("sound"):
            for attempt in range(3):
                # 优先点编辑器工具栏里的按钮，避免误点左侧导航栏的同名菜单跳走页面
                opened = await page.evaluate(
                    """() => {
                        const names=['Sounds','Sonidos','Add sound','Añadir sonido'];
                        const btns=[...document.querySelectorAll('button, [role=button], div[data-e2e]')];
                        for(const t of names){
                            const hit=btns.find(b => (b.innerText||'').trim()===t
                                && /editor-entrance|toolbar|music/i.test(String(b.className)+' '+(b.parentElement?String(b.parentElement.className):'')));
                            if(hit){hit.click();return 'editor:'+t;}
                        }
                        for(const t of names){
                            const hit=btns.find(b => (b.innerText||'').trim()===t);
                            if(hit){hit.click();return 'any:'+t;}
                        }
                        return null;
                    }"""
                )
                if not opened:
                    await page.wait_for_timeout(2000)
                    continue
                # 轮询等 Favoritos 标签出现（音乐库抽屉可能加载很慢，315 实测 >5s；
                # 批量反复打开时更慢，固定 2.5s 会整个漏掉 → 最多等 30s）
                fav_tab = False
                for _ in range(12):
                    await page.wait_for_timeout(2500)
                    try:
                        fav_tab = await page.evaluate(
                            """() => {
                                const all=[...document.querySelectorAll('*')].filter(e=>
                                    ['Favoritos','Favorites'].includes((e.innerText||'').trim()));
                                return all.length > 0;
                            }"""
                        )
                    except Exception:
                        fav_tab = False
                    if fav_tab:
                        break
                if not fav_tab:
                    continue
                try:
                    fav = await page.evaluate(
                        """() => {
                            const all=[...document.querySelectorAll('*')].filter(e=>
                                ['Favoritos','Favorites'].includes((e.innerText||'').trim()));
                            if(!all.length) return false;
                            let leaf=all[0];
                            for(const e of all){ if(e.innerText.length<=leaf.innerText.length) leaf=e; }
                            leaf.click(); return true;
                        }"""
                    )
                    if fav:
                        await page.wait_for_timeout(2000)
                except Exception:
                    pass
                # 轮询等目标歌名行（最多30s）：行可能在可视区外，等不到就滚一下收藏夹列表
                btns = []
                for _ in range(12):
                    await page.wait_for_timeout(2500)
                    btns = await page.evaluate(
                        """(kw) => {
                            const k = kw.toLowerCase();
                            // 先精确开头匹配；否则退回大小写不敏感的包含匹配（收藏夹显示名可能带前缀/后缀，
                            // 如 "DC-11 - Lupita reyes" 也能被 "lupita reyes" 匹配到）
                            const els=[...document.querySelectorAll('*')].filter(e=>{
                                const t=(e.innerText||'').trim();
                                if(!t || t.length>=40 || !e.offsetParent) return false;
                                const tl = t.toLowerCase();
                                return tl.startsWith(k) || tl.includes(k);
                            });
                            if(!els.length) return [];
                            let leaf=els[0];
                            for(const e of els){ if(e.innerText.length<=leaf.innerText.length) leaf=e; }
                            let row=leaf;
                            for(let i=0;i<6 && row.parentElement;i++){
                                row=row.parentElement;
                                const bs=[...row.querySelectorAll('button, [role=button]')]
                                  .filter(b=>b.getBoundingClientRect().width>0);
                                if(bs.length){
                                    return bs.map(b=>{
                                        const r=b.getBoundingClientRect();
                                        return {x:r.x+r.width/2, y:r.y+r.height/2};
                                    });
                                }
                            }
                            return [];
                        }""",
                        task["sound"],
                    )
                    if btns:
                        break
                    await page.mouse.move(230, 350)
                    await page.mouse.wheel(0, 260)
                if not btns:
                    continue
                plus_btn = max(btns, key=lambda b: b["x"])
                await page.mouse.click(plus_btn["x"], plus_btn["y"])
                await page.wait_for_timeout(2000)
                # 硬性验证：不能只看"屏幕下方有没有出现音频名"——因为视频自带的原声标签
                # 本来就叫 "sonido original"，永远都在，会误判。
                # 真正挂上收藏音频后：
                #   1) 右侧 Audio 面板的 Volume 滑块从禁用变可用
                #   2) 时间轴区域出现独立的音频轨道元素（区别于视频轨）
                #   3) 时间轴里出现音频名（且不是视频原声标签那个位置）
                sound_ok = await page.evaluate(
                    """(kw) => {
                        const vh = window.innerHeight;
                        const vw = window.innerWidth;
                        // 1. 右侧 Volume 滑块是否可用（挂了音频才激活）
                        //    放宽 rightSide：诊断发现 Audio 面板滑块约在 vw*0.48 处，旧的 >0.6 会漏判
                        const sliders = [...document.querySelectorAll('input[type=range], [role=slider], [class*="slider" i]')];
                        const volumeActive = sliders.some(s => {
                            const r = s.getBoundingClientRect();
                            if (!s.offsetParent || r.width <= 0) return false;
                            const rightSide = r.left > vw * 0.4;
                            const notDisabled = !s.disabled && !s.getAttribute('disabled')
                                && !/disabled|grey|gray/i.test(String(s.className));
                            return rightSide && notDisabled;
                        });
                        // 2. 时间轴区域是否有音频轨道类元素（波形/音轨容器）
                        //    放宽选择器（加 data-e2e*="audio"）和高度/位置阈值，避免细音轨漏判
                        const trackEls = [...document.querySelectorAll(
                            '[class*="audio-track" i], [class*="sound-track" i], [class*="waveform" i], [class*="timeline-audio" i], [data-e2e*="audio" i], [data-e2e*="sound" i]'
                        )].filter(e => {
                            const r = e.getBoundingClientRect();
                            return e.offsetParent && r.width > 0 && r.top > vh * 0.5 && r.height > 2;
                        });
                        // 3. 时间轴里出现音频名（但排除视频原声标签——它通常在视频预览正下方、时间轴上方）
                        const nameOnTimeline = [...document.querySelectorAll('*')].some(e => {
                            const t = (e.innerText || '').trim();
                            if (!t.includes(kw) || t.length > 60) return false;
                            const r = e.getBoundingClientRect();
                            if (!e.offsetParent || r.width <= 0) return false;
                            // 必须在时间轴区域（屏幕下方 65% 以下）
                            if (r.top < vh * 0.65) return false;
                            // 排除视频原声标签（通常包含 "original" 且高度很小、紧贴视频预览）
                            const isOriginalTag = /original|原声|origenal/i.test(t) && e.children.length === 0;
                            return !isOriginalTag;
                        });
                        return volumeActive || trackEls.length > 0 || nameOnTimeline;
                    }""",
                    task["sound"],
                )
                # 不管成功失败，都存一张挂完后的截图，方便排查
                try:
                    import os as _os, time as _time
                    _shot = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                          "data", f"debug_sound_after_{int(_time.time())}.png")
                    await page.screenshot(path=_shot, full_page=False)
                    print(f"[sound] 挂完后截图: {_shot} (ok={sound_ok})")
                except Exception as _e:
                    print(f"[sound] 截图失败: {_e}")
                if sound_ok:
                    break
            if not sound_ok:
                note = await _dump_fail(page, "sound")
                await _close_quiet(page, browser)
                return {"ok": False,
                        "error": f"音频「{task['sound']}」重试3次都没验证挂上（时间轴没出现音轨），已取消发布（视频没有发出去），不会缺音频{note}"}

        # 7. 挂车商品——硬性条件：必须验证真的挂上
        product_ok = False
        if task.get("product"):
            _prog("正在挂橱窗商品链接…")
            for attempt in range(3):
                print(f"[product] attempt{attempt}: 开始")
                # 9/30 684 0(15) 实证：上一轮失败会残留商品名弹窗（Agregar 关不上），
                # 弹窗不关后续尝试连商品搜索都做不了（attempt1/2 秒死）→ 先关残留弹窗。
                try:
                    if await _dialog_label_visible(page, "Nombre del producto"):
                        await _click_dialog_button(
                            page, "Nombre del producto",
                            ["Cancelar", "Cancel", "取消"])
                        await page.wait_for_timeout(1200)
                        print(f"[product] attempt{attempt}: 已关闭残留商品名弹窗")
                except Exception:
                    pass
                # 入口按钮：先JS点，确认弹窗没打开再用真实鼠标点坐标
                # （351窗口实证：JS点击在这个页面不生效，必须真实鼠标点）
                try:
                    btn = page.locator("div[data-e2e='anchor_container'] button").first
                    await btn.wait_for(state="visible", timeout=120000)
                except Exception:
                    await _close_quiet(page, browser)
                    return {"ok": False, "error": "找不到挂车入口（Add link），确认账号有挂车权限"}
                dialog_open = False
                # 入口按钮是"开关"：弹窗已开时再点会关掉。所以先数一遍弹窗数量，
                # 点完对比数量，弹开了就绝不再点
                overlays_before = await page.evaluate(
                    """() => [...document.querySelectorAll(
                        '[role=dialog],[class*=drawer],[class*=Drawer],[class*=modal],[class*=Modal],[data-floating-ui-portal]')]
                        .filter(e=>e.offsetParent !== null || e.children.length).length"""
                )
                for open_try in range(3):
                    rect = await page.evaluate(
                        """() => {
                            const b=document.querySelector("div[data-e2e='anchor_container'] button");
                            if(!b) return null;
                            const r=b.getBoundingClientRect();
                            return {x:r.x+r.width/2, y:r.y+r.height/2};
                        }"""
                    )
                    if open_try == 0:
                        await page.evaluate(
                            "() => { const b=document.querySelector(\"div[data-e2e='anchor_container'] button\"); if(b) b.click(); }"
                        )
                    elif rect:
                        await page.mouse.click(rect["x"], rect["y"])
                    await page.wait_for_timeout(2000)
                    # 弹窗打开的标志：浮层数量变多，或出现商品搜索框
                    has_box = await page.evaluate(
                        """() => [...document.querySelectorAll('input')]
                            .some(i=>i.offsetParent && /buscar productos|search products/i.test(i.placeholder||''))"""
                    )
                    if has_box:
                        dialog_open = True
                        break
                    overlays_now = await page.evaluate(
                        """() => [...document.querySelectorAll(
                            '[role=dialog],[class*=drawer],[class*=Drawer],[class*=modal],[class*=Modal],[data-floating-ui-portal]')]
                            .filter(e=>e.offsetParent !== null || e.children.length).length"""
                    )
                    if overlays_now > overlays_before:
                        dialog_open = True
                        break
                if not dialog_open:
                    continue  # 重试下一轮 attempt

                # 找商品搜索框（弹窗可能直接在商品列表页，也可能要先选 Productos -> Siguiente）
                filled = False
                for sub in range(3):
                    # 2026-10-29 提速：先推进两级弹窗（若当前是「Agregar enlace」类型弹窗），
                    # 再探测搜索框——避免先白等 4s×2 探测（搜索框在推进前根本不会出现）。
                    # ①「Agregar enlace」弹窗（Tipo de enlace / Productos / Siguiente）：
                    #   选中 Productos 类型并点 Siguiente，才进入第 2 步商品选择弹窗
                    is_type_modal = await page.evaluate(
                        """() => [...document.querySelectorAll('*')].some(e =>
                            (e.innerText||'').trim()==='Tipo de enlace' && e.offsetParent)"""
                    )
                    if is_type_modal:
                        # ① 选中 Productos 类型 -> 点 Siguiente
                        await page.evaluate(
                            """() => {
                                const vis=[...document.querySelectorAll('*')].filter(e=>{
                                    const t=(e.innerText||'').trim();
                                    return t==='Productos' && e.children.length===0 && e.offsetParent;
                                });
                                if(vis.length){ vis[0].click(); vis[0].parentElement && vis[0].parentElement.click(); }
                            }"""
                        )
                        await page.wait_for_timeout(500)
                        await _js_click_button_in_dialog(page, ["Siguiente", "Next", "下一步"])
                        await page.wait_for_timeout(1200)
                    # ② 点「Productos del escaparate」标签（若已在该弹窗则直接点）
                    await page.evaluate(
                        """() => {
                            const vis=[...document.querySelectorAll('*')].filter(e=>{
                                const t=(e.innerText||'').replace(/\\s+/g,' ').trim();
                                return /Productos del escaparate/i.test(t)
                                    && e.children.length===0 && e.offsetParent;
                            });
                            if(vis.length){ vis[0].click(); vis[0].parentElement && vis[0].parentElement.click(); }
                        }"""
                    )
                    await page.wait_for_timeout(1200)
                    # 推进后再找搜索框（全页面找，弹窗容器class不固定，加作用域反而漏）
                    for ph in ["Buscar productos", "Search products"]:
                        try:
                            box = page.locator(f"input[placeholder*='{ph}']").first
                            await box.wait_for(state="attached", timeout=4000)
                            await box.click(force=True)
                            await box.fill("")
                            await box.press_sequentially(task["product"], delay=6)
                            await box.press("Enter")
                            filled = True
                            break
                        except Exception:
                            continue
                    if filled:
                        break
                if not filled:
                    note = await _dump_fail(page, "product_box")
                    await _close_quiet(page, browser)
                    return {"ok": False,
                            "error": f"商品弹窗里没找到搜索框（已重试2次），已取消发布（视频没有发出去）{note}"}
                # Enter 后轮询等搜索结果再点选（2026-09-29 实证：结果加载可能 6~10s，
                # 固定等 4.5s 会漏——截 fail 图时结果已显示但没点上，误报"没搜到"）。
                # 每轮：找含 ID 的行→真实鼠标点行首 radio→验证 Siguiente 已亮。
                _FIND_RADIO_JS = """(kw) => {
                    const sel='input[type=radio], [role=radio], [class*=radio] input, [class*=Radio]';
                    const rows=[...document.querySelectorAll('tr, [role=row], li, div')].filter(e=>{
                        const t=(e.innerText||'');
                        return t.includes(kw) && t.length<500 && e.offsetParent && e.querySelector(sel);
                    });
                    if(!rows.length) return null;
                    let leaf=rows[0];
                    for(const e of rows){ if(e.innerText.length<=leaf.innerText.length) leaf=e; }
                    let el=leaf.querySelector(sel);
                    let b=el.getBoundingClientRect();
                    if(!b.width && !b.height) b=el.parentElement.getBoundingClientRect();
                    if(!b.width && !b.height) return null;
                    return {x:b.x+b.width/2, y:b.y+b.height/2};
                }"""
                _VERIFY_SEL_JS = """(kw) => {
                    const sel='input[type=radio], [role=radio], [class*=radio] input, [class*=Radio]';
                    const rows=[...document.querySelectorAll('tr, [role=row], li, div')].filter(e=>{
                        const t=(e.innerText||'');
                        return t.includes(kw) && t.length<500 && e.offsetParent && e.querySelector(sel);
                    });
                    if(rows.length){
                        let leaf=rows[0];
                        for(const e of rows){ if(e.innerText.length<=leaf.innerText.length) leaf=e; }
                        const r=leaf.querySelector(sel);
                        if(r && (r.checked || r.getAttribute('aria-checked')==='true')) return true;
                    }
                    const btns=[...document.querySelectorAll('button')].filter(
                        b=>b.offsetParent && /siguiente|next/i.test(b.innerText||''));
                    return btns.some(b=>!b.disabled && b.getAttribute('aria-disabled')!=='true');
                }"""
                selected = False
                for wait_round in range(16):  # 最多约 60s（含重搜，提速：24→16 轮）
                    # 9/30 684 0(15) 实证：同 ID 时而搜到、时而空白（坑11 接口抽风）
                    # → 中途清空重输关键词再 Enter，触发重新请求
                    if wait_round in (5, 10):
                        try:
                            box2 = page.locator(
                                "input[placeholder*='Buscar productos'], "
                                "input[placeholder*='Search products']").first
                            await box2.click(force=True)
                            await box2.fill("")
                            await box2.press_sequentially(task["product"], delay=6)
                            await box2.press("Enter")
                            print(f"[product] attempt{attempt}: "
                                  f"第{wait_round}轮无结果，重打搜索关键词")
                        except Exception:
                            pass
                    await page.wait_for_timeout(1000)
                    rect = await page.evaluate(_FIND_RADIO_JS, task["product"])
                    clicked_r = False
                    if rect:
                        await page.mouse.click(rect["x"], rect["y"])
                        clicked_r = True
                        await page.wait_for_timeout(1200)
                    else:
                        # 兜底：点包含商品ID的可见文字条目（JS点可见节点，避免抽到隐藏重复节点）
                        clicked_r = await page.evaluate(
                            """(kw) => {
                                const vis=[...document.querySelectorAll('*')].filter(e=>{
                                    const t=(e.innerText||'');
                                    return t.includes(kw) && t.length<800 && e.offsetParent;
                                });
                                if(!vis.length) return false;
                                // 点最小的可见节点（最接近文字本身的）
                                let leaf=vis[0];
                                for(const e of vis){ if(e.innerText.length<=leaf.innerText.length) leaf=e; }
                                leaf.click();
                                return true;
                            }""",
                            task["product"],
                        )
                        await page.wait_for_timeout(1000)
                    if clicked_r and await page.evaluate(_VERIFY_SEL_JS, task["product"]):
                        selected = True
                        break
                if not selected:
                    note = await _dump_fail(page, "product_item")
                    await _close_quiet(page, browser)
                    return {"ok": False,
                            "error": f"商品「{task['product']}」搜索超时或没点上（已轮询约90秒+2次重搜），已取消发布（视频没有发出去）。按ID搜不到就发我商品名字{note}"}
                # 记下商品名（挂上后锚点区显示的是商品名，不一定显示ID）
                print(f"[product] attempt{attempt}: 商品行已选中")
                row_text = await page.evaluate(
                    """(kw) => {
                        const sel='input[type=radio], [role=radio], [class*=radio] input, [class*=Radio]';
                        const rows=[...document.querySelectorAll('tr, [role=row], li, div')].filter(e=>{
                            const t=(e.innerText||'');
                            return t.includes(kw) && t.length<500 && e.offsetParent && e.querySelector(sel);
                        });
                        if(!rows.length) return '';
                        let leaf=rows[0];
                        for(const e of rows){ if(e.innerText.length<=leaf.innerText.length) leaf=e; }
                        return leaf.innerText||'';
                    }""",
                    task["product"],
                )
                name_line = ""
                for line in (row_text or "").split("\n"):
                    l = line.strip()
                    if not l or task["product"] in l:
                        continue
                    if re.fullmatch(r"[$\d.,\s]+", l):
                        continue
                    if l.lower() in ("activo", "agotado"):
                        continue
                    if len(l) > len(name_line):
                        name_line = l
                await page.wait_for_timeout(600)
                # 两步确认，必须按顺序、精确点：
                # 第1步：点 Siguiente（进入确认页）——精确匹配，编辑器里没有同名按钮
                await _click_step_button(page, ["Siguiente", "Next"])
                await page.wait_for_timeout(1500)
                # 确认页"Nombre del producto"会预填商品原名，含非法字符会挡住 Agregar。
                # 已知被拒字符：| % （实证 "Remove invalid characters: %"）、– ¡
                # （实证 "Remove invalid characters: –, ¡"，148 的商品名 "Toyocare – ¡Nuevo…"）。
                # 西语重音字母（á é í ó ú ñ）TikTok 是收的，不要清。
                # 双重清洗：①静态黑名单先扫；②弹窗只点名一个字符，所以读提示里点名的字符
                # 再精确清一遍，最多 4 轮，直到页面不再报非法字符。
                # React 受控输入：必须用键盘清空+输入，JS 直接改 value 不生效。
                clean = ""
                BAD = (r"[|\[\]{}<>\"'`~^\\*/%#&+=@$!?;:"
                       r"–—―‒−¡¿«»“”‘’…•·°™®©±×÷§]")
                # 兜底扫描 JS：按 isContentEditable **属性**（而非属性值）找可编辑元素，
                # 覆盖 contenteditable="plaintext-only" 这类非常规输入框；返回中心坐标+当前值
                _SCAN_JS = r"""([probeStr]) => {
                    const norm = s => (s||'').toLowerCase().replace(/[^0-9a-z]/g,'');
                    const cands = [];
                    const candsSoft = [];
                    for (const e of document.querySelectorAll('*')) {
                        if (!e.offsetParent) continue;
                        const isIn = e.tagName==='INPUT'||e.tagName==='TEXTAREA';
                        if (!isIn && !e.isContentEditable) continue;
                        const val = isIn ? (e.value||'') : (e.innerText||'');
                        if (!val || val.trim().length < 4) continue;
                        if (probeStr && !norm(val).includes(probeStr)) continue;
                        // 弹窗归属是软条件（2026-09-29 实证：Nombre del producto 弹窗
                        // 容器类名可能匹配不上，强制 closest 会全漏 → | 没清掉）。
                        // probe（商品名前8位）已是强过滤，标题不含商品名不会误伤。
                        const inDlg = !!e.closest('[role=dialog],[class*=modal],[class*=Modal],[class*=Drawer],[class*=drawer],[data-floating-ui-portal]');
                        if (inDlg) cands.push(e); else candsSoft.push(e);
                    }
                    const pick = (arr) => {
                        if (!arr.length) return null;
                        let best = arr[0];
                        for (const e of arr) {
                            const t = (e.tagName==='INPUT'||e.tagName==='TEXTAREA') ? e.value : e.innerText;
                            const b = (best.tagName==='INPUT'||best.tagName==='TEXTAREA') ? best.value : best.innerText;
                            if ((t||'').length > (b||'').length) best = e;
                        }
                        return best;
                    };
                    const best = pick(cands) || pick(candsSoft);
                    if (!best) return null;
                    const r = best.getBoundingClientRect();
                    return {x: r.x+r.width/2, y: r.y+r.height/2,
                            val: ((best.tagName==='INPUT'||best.tagName==='TEXTAREA') ? best.value : best.innerText).trim()};
                }"""

                for fill_round in range(6):
                    # 读弹窗里 "Remove invalid characters: X" 点名的字符
                    hint = await page.evaluate(
                        r"""() => {
                            const re = /invalid characters?\s*[:：]?\s*([^\n]+)/i;
                            for (const e of document.querySelectorAll('div,span,p,label')) {
                                if (!e.offsetParent) continue;
                                const t = (e.innerText || '').trim();
                                if (!t || t.length > 200) continue;
                                const m = t.match(re);
                                if (m) return m[1].trim();
                            }
                            return '';
                        }"""
                    )
                    extra = "".join(sorted(set(re.findall(r"[^\w\s]", hint or ""))))
                    print(f"[product] attempt{attempt} round{fill_round}: "
                          f"hint={hint!r} extra={extra!r}")
                    if fill_round > 0 and not extra:
                        # 前几轮已处理过，页面也不再点名 → 收工
                        break
                    # 找到值里带非法字符的那个输入框。
                    # 0(131) 实证：商品名字段不是普通 <input>（input_value() 抛错、扫
                    # input/textarea 扫不到它），而是 contenteditable 之类 → 把这类也扫进来，
                    # 值统一用 evaluate 读。防误伤：只动「弹窗容器内 + 值像商品名」的框，
                    # 绝不碰标题编辑器（标题带 # 等合法字符，不能被清洗）。
                    probe = re.sub(r"[^0-9a-zA-Z]", "", (name_line or ""))[:8].lower()
                    target = None
                    c2 = ""
                    try:
                        fields = page.locator(
                            "input:visible, textarea:visible, "
                            "[contenteditable=true]:visible, [contenteditable='']:visible, "
                            "[contenteditable=plaintext-only]:visible")
                        fb_el, fb_c2 = None, ""
                        for i in range(await fields.count()):
                            el = fields.nth(i)
                            try:
                                v = (await el.evaluate(
                                    "el => el.tagName==='INPUT'||el.tagName==='TEXTAREA'"
                                    " ? (el.value||'') : (el.innerText||'')") or "").strip()
                            except Exception:
                                continue
                            if not v or len(v) < 4:
                                continue
                            # 值必须像商品名（含商品名前8位字母数字），防误改其他输入框
                            if probe and probe not in re.sub(r"[^0-9a-zA-Z]", "", v).lower():
                                continue
                            t2 = re.sub(BAD, " ", v)
                            if extra:
                                t2 = re.sub("[" + re.escape(extra) + "]", " ", t2)
                            t2 = re.sub(r"\s+", " ", t2).strip()[:30].strip()
                            if not t2 or t2 == v:
                                continue
                            # 弹窗归属优先但不强制（2026-09-29 实证：Nombre del producto
                            # 弹窗容器类名可能匹配不上 → 全漏 → | 没清掉）。
                            # probe 已是强过滤（标题不含商品名），不在弹窗里的降级为兜底。
                            try:
                                in_dlg = await el.evaluate(
                                    "el => !!el.closest('[role=dialog],[class*=modal],[class*=Modal],"
                                    "[class*=Drawer],[class*=drawer],[data-floating-ui-portal]')")
                            except Exception:
                                in_dlg = False
                            if in_dlg:
                                target, c2 = el, t2
                                break
                            if fb_el is None:
                                fb_el, fb_c2 = el, t2
                        if target is None and fb_el is not None:
                            target, c2 = fb_el, fb_c2
                    except Exception:
                        pass
                    if target is not None:
                        print(f"[product] attempt{attempt} round{fill_round}: "
                              f"目标框已锁定 c2={c2!r}")
                    if target is None:
                        # 兜底：JS 全页扫描（isContentEditable 属性级判断），找到后
                        # 用真实鼠标点坐标 + 键盘清空重输（0(131) 两次实证扫不到该框）
                        hit = None
                        if probe:
                            try:
                                hit = await page.evaluate(_SCAN_JS, [probe])
                            except Exception:
                                hit = None
                        if hit:
                            v2 = hit["val"]
                            t2 = re.sub(BAD, " ", v2)
                            if extra:
                                t2 = re.sub("[" + re.escape(extra) + "]", " ", t2)
                            t2 = re.sub(r"\s+", " ", t2).strip()[:30].strip()
                            if t2 and t2 != v2:
                                try:
                                    await page.mouse.click(hit["x"], hit["y"])
                                    await page.wait_for_timeout(250)
                                    await page.keyboard.press("Control+a")
                                    await page.keyboard.press("Delete")
                                    await page.keyboard.insert_text(t2)
                                    await page.wait_for_timeout(600)
                                    chk = await page.evaluate(_SCAN_JS, [probe])
                                    print(f"[product] attempt{attempt} round{fill_round}: "
                                          f"兜底扫描填后框值={(chk or {}).get('val')!r}")
                                    if chk and chk["val"] == t2:
                                        clean = t2
                                        await page.wait_for_timeout(800)
                                except Exception:
                                    pass
                        continue

                    async def _read_val(el):
                        try:
                            return (await el.evaluate(
                                "el => el.tagName==='INPUT'||el.tagName==='TEXTAREA'"
                                " ? (el.value||'') : (el.innerText||'')") or "").strip()
                        except Exception:
                            return None

                    # 三重保险，每种填法都验证值真的变了。
                    # 9/29 实证（0(12) 两次卡 "–"、3 轮补清都失败）：fill() 直接改 DOM，
                    # 能骗过"读 DOM 验证"但不触发 TikTok 弹窗内部 onChange → 页面内部
                    # state 还是原始名 → 点 Agregar 永远报 "Remove invalid characters"。
                    # 9/30 再实证（684 0(16) 商品名带 "–¡"）：键盘路径一旦抛异常，
                    # 回落 fill() 就是"假清洗"（DOM 值对了但 Agregar 仍报错）。
                    # 所以键盘路径要换姿势重试多次（真实点击 / JS 聚焦 + 真实按键），
                    # fill / 原生 setter 只当最后的兜底，并把异常打出来方便定位。
                    filled = False
                    how = ""
                    kerr = ""
                    for _k in range(2):
                        for _mode in ("click", "jsfocus", "coord"):
                            try:
                                if _mode == "click":
                                    await target.click()
                                elif _mode == "jsfocus":
                                    await target.evaluate(
                                        "el => { el.focus();"
                                        " if (el.click) el.click(); }")
                                else:
                                    # 9/30 684 实证（0(15) 商品名 …10.000）：locator 的
                                    # click 和 evaluate 连续 45s 超时（:visible 定位器
                                    # 解析不到元素），但弹窗明明开着 → 用全新 JS 扫描
                                    # 拿坐标 + 真实鼠标点（绕过 actionability 检查）。
                                    hit2 = await page.evaluate(_SCAN_JS, [probe])
                                    if not hit2:
                                        kerr = "coord:页面扫不到商品名输入框"
                                        continue
                                    await page.mouse.click(
                                        hit2["x"], hit2["y"])
                                await page.wait_for_timeout(200)
                                await page.keyboard.press("Control+a")
                                await page.keyboard.press("Delete")
                                await page.keyboard.insert_text(c2)
                                await page.wait_for_timeout(300)
                                if _mode == "coord":
                                    hit3 = await page.evaluate(
                                        _SCAN_JS, [probe])
                                    cur = (hit3 or {}).get("val")
                                else:
                                    cur = await _read_val(target)
                                if cur == c2:
                                    filled = True
                                    how = "keyboard-" + _mode
                                    break
                            except Exception as _e:
                                kerr = (f"{_mode}:{type(_e).__name__}:"
                                        f"{str(_e)[:70]}")
                        if filled:
                            break
                    if not filled:
                        try:
                            await target.click()
                            await target.fill(c2)
                            await page.wait_for_timeout(300)
                            filled = ((await _read_val(target)) == c2)
                            how = "fill"
                        except Exception as _e:
                            kerr += f" | fill:{type(_e).__name__}:{str(_e)[:60]}"
                    if not filled:
                        # React 受控输入兜底：原生 setter + input 事件（仅对 input/textarea 有意义）
                        try:
                            await target.evaluate(
                                """(el, val) => {
                                    const proto = el instanceof HTMLTextAreaElement
                                        ? window.HTMLTextAreaElement.prototype
                                        : window.HTMLInputElement.prototype;
                                    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                                    setter.call(el, val);
                                    el.dispatchEvent(new Event('input', {bubbles: true}));
                                    el.dispatchEvent(new Event('change', {bubbles: true}));
                                }""", c2)
                            await page.wait_for_timeout(300)
                            filled = ((await _read_val(target)) == c2)
                            how = "native"
                        except Exception:
                            pass
                    print(f"[product] attempt{attempt} round{fill_round}: "
                          f"填写结果 filled={filled} how={how!r} kerr={kerr!r} "
                          f"框值={(await _read_val(target)) if target is not None else None!r}")
                    if filled:
                        clean = c2
                        await page.wait_for_timeout(800)
                # 第2步：点 Agregar/Confirmar——锁定"Nombre del producto"所在弹窗容器。
                # 0(121) 实证：全局点 Agregar 会点到工具栏同名按钮（弹窗关不上）。
                # 点完必须验证弹窗真关了；没关就换 JS 直点再试，最多 3 次
                ADD_TXTS = ["Añadir", "Anadir", "Agregar", "Add", "Confirmar", "Confirm", "Listo", "Done"]
                add_closed = False
                for add_try in range(3):
                    await _click_dialog_button(
                        page, "Nombre del producto", ADD_TXTS, js_click=(add_try == 1))
                    await page.wait_for_timeout(1000)
                    if not await _dialog_label_visible(page, "Nombre del producto"):
                        add_closed = True
                        break
                print(f"[product] attempt{attempt}: Agregar点击后弹窗关闭={add_closed} "
                      f"clean={clean!r}")
                await page.wait_for_timeout(1200)
                # 硬性验证：锚点区出现商品ID或商品名才算挂上。
                # 注意：新版编辑器挂上后仍保留"Agregar enlace"按钮字样，不能拿它当失败依据
                anchor_now = await _anchor_text(page)
                if anchor_now is None:
                    # 容器没了就全页找商品ID
                    if await _visible_text_count(page, task["product"], max_len=800):
                        product_ok = True
                        break
                else:
                    norm = re.sub(r"\s+", " ", anchor_now)
                    has_id = task["product"] in anchor_now
                    # 名字比对去标点后按前 12 个字母数字比对，
                    # 避免"清洗后的名字"和"锚点区显示的名字"标点不同造成误判失败
                    def _alnum(s):
                        return re.sub(r"[^0-9a-z\u00c0-\u024f]", "", s.lower())
                    name_probe = _alnum(clean or name_line or "")[:12]
                    has_name = len(name_probe) >= 6 and name_probe in _alnum(norm)
                    print(f"[product] attempt{attempt}: 锚点验证 has_id={has_id} "
                          f"has_name={has_name} 锚点文本={norm[:70]!r}")
                    if has_id or has_name:
                        product_ok = True
                        break
            if not product_ok:
                anchor_dbg = (await _anchor_text(page) or "")[:80]
                # 顺带记录商品名输入框当时的值，方便诊断清洗为什么没生效
                try:
                    vals = []
                    flds = page.locator(
                        "input:visible, textarea:visible, "
                        "[contenteditable=true]:visible, [contenteditable='']:visible, "
                        "[contenteditable=plaintext-only]:visible")
                    for i in range(await flds.count()):
                        try:
                            vv = (await flds.nth(i).evaluate(
                                "el => el.tagName==='INPUT'||el.tagName==='TEXTAREA'"
                                " ? (el.value||'') : (el.innerText||'')") or "").strip()
                        except Exception:
                            continue
                        if len(vv) >= 4:
                            vals.append(vv[:40])
                    if vals:
                        anchor_dbg += " | 输入框值: " + " ; ".join(vals)
                except Exception:
                    pass
                note = await _dump_fail(page, "product")
                await _close_quiet(page, browser)
                return {"ok": False,
                        "error": (f"商品「{task['product']}」重试3次都没验证挂上，已取消发布"
                                  f"（视频没有发出去），不会缺挂车（锚点区: {anchor_dbg}）{note}")}

        # 7.5 保存编辑：只有"加了音频"时脚本才进入视频编辑器，右上角才有 Guardar，
        #     必须点它才让音频编辑生效（精确匹配，不能点到"Guardar borrador"存草稿）。
        #     只挂商品（不加音频）时脚本停在详情页，详情页没有 Guardar，商品在点发布
        #     (Publicar) 时自然保存——所以此步只对带音频的任务执行。
        #     （2026-10-25 实证：只挂商品的批次在这里误判"找不到保存按钮(Guardar)"而取消发布）
        if task.get("sound"):
            saved = await _click_step_button(page, ["Guardar", "Save"])
            await page.wait_for_timeout(2000)
            if not saved:
                note = await _dump_fail(page, "save")
                await _close_quiet(page, browser)
                return {"ok": False,
                        "error": f"找不到保存按钮（Guardar），已取消发布（视频没有发出去）{note}"}

        # 7.7 预约发布：任务带 schedule_at 且距现在 >15 分钟 → 选 Programación 设定时间；
        #     不足 15 分钟 → 自动顺延到「现在 + 15 分钟」继续预约（2026-10-27 用户要求：
        #     预约时间过了不再立即发布，而是按实时时间自动顺延，保持预约节奏）
        sched_note = ""
        _final_sched_epoch = None
        if task.get("immediate") and not task.get("explicit_schedule") and not task.get("schedule_at"):
            _prog("立即发布…")
        else:
            sa = task.get("schedule_at")
            if sa:
                try:
                    sa = float(sa)
                except Exception:
                    sa = 0
            if task.get("explicit_schedule") and not (sa and sa > time.time()+900):
                return {"ok":False,"error":"预约剩余时间不足，请重新选时间，未发布"}
            if sa and sa > time.time() + 15 * 60:
                _prog("正在设置预约时间…")
                ok_s, info_s = await _set_schedule(page, sa)
                if not ok_s:
                    note = await _dump_fail(page, "schedule")
                    await _close_quiet(page, browser)
                    return {"ok": False,
                            "error": f"预约发布设置失败（{info_s}），已取消：视频没有发出去、也不会到点自动发{note}"}
                sched_note = info_s
                _final_sched_epoch = ((int(sa)//60+4)//5)*300
            else:
                # 顺延预约：预约到「该账号上一预约 + interval」，严格保持相邻稳定间隔，
                # 不与 worker 实际处理时刻耦合（2026-10-28 修复 783 间隔漂移成 10 分钟的问题）
                # 2026-10-29 用户要求：间隔可在控制台「每条间隔（分钟）」调整，默认 20 分钟
                interval = (int(float(task.get("interval_min") or 0)) or 20) * 60
                last_sched = 0.0
                try:
                    _st = json.load(open(str(BASE / "data" / "state.json"), encoding="utf-8"))
                    _me = task.get("profile")
                    # 防重复（2026-10-28）：取该账号所有"已预约"任务（done/running/queued 且已设
                    # schedule_at）的最大预约时间 +20，确保同一账号预约时间绝不撞车。
                    _done = [float(t.get("schedule_at")) for t in _st.get("tasks", [])
                             if str(t.get("profile")) == str(_me)
                             and t.get("schedule_at") and t.get("status") != "failed"
                             and float(t.get("schedule_at")) > 0]
                    if _done:
                        last_sched = max(_done)
                except Exception:
                    last_sched = 0.0
                sa2 = max(last_sched + interval, time.time() + interval)
                _prog("顺延预约：按该账号上一预约 +20 分钟…")
                ok_s, info_s = await _set_schedule(page, sa2)
                if not ok_s:
                    note = await _dump_fail(page, "schedule")
                    await _close_quiet(page, browser)
                    return {"ok": False,
                            "error": f"预约顺延设置失败（{info_s}），已取消：视频没有发出去、也不会到点自动发{note}"}
                sched_note = info_s + "（顺延）"
                _final_sched_epoch = ((int(sa2)//60+4)//5)*300

        # 7.8 AI 生成内容标记（Ajustes → "Contenido generado por IA"）：默认打开；
        #     找到开关且当前是关的 → 真实鼠标点一下；找不到/状态未知只记日志不拦发布
        if task.get("ai_generated", True):
            try:
                # 1) 展开高级设置（Ajustes/More）：点"Mostrar más"/"Show more"/"Ver más"等
                await page.evaluate(
                    """() => {
                        const texts=['Mostrar más','Show more','Ver más','View more'];
                        const more=[...document.querySelectorAll('button,div[role=button],span,div')].find(e=>{
                            const t=(e.innerText||'').trim();
                            return texts.includes(t) && e.offsetParent &&
                                   e.getBoundingClientRect().height<80;
                        });
                        if(more) more.click();
                    }"""
                )
                await page.wait_for_timeout(700)
                # 2) 找 AI 生成声明行（支持多语言文案），定位其开关
                sw = await page.evaluate(
                    """() => {
                        const labelKws=['Contenido generado por IA','AI generated','AI-generated content',
                                         'Generated with AI','AI 生成内容'];
                        const els=[...document.querySelectorAll('*')].filter(e=>{
                            if(!e.offsetParent) return false;
                            const t=(e.innerText||'').trim();
                            return labelKws.some(k=>t.includes(k)) && t.length<120;
                        });
                        if(!els.length) return {found:false};
                        let leaf=els[0];
                        for(const e of els){ if((e.innerText||'').length<leaf.innerText.length) leaf=e; }
                        let row=leaf;
                        for(let i=0;i<14 && row;i++){
                            const cands=[...row.querySelectorAll(
                                '[role=switch],[aria-checked],input[type=checkbox],[class*=switch i],[class*=Switch],[class*=toggle i],[class*=Toggle]')];
                            const swt=cands.find(s=>{
                                const r=s.getBoundingClientRect();
                                return r.width>0 && r.width<90 && r.height>0 && r.height<60;
                            });
                            if(swt){
                                // 先滚动到开关位置（开关常在页面底部，不滚动真实鼠标点不中）
                                try{ swt.scrollIntoView({block:'center', inline:'center'}); }catch(e){}
                                const r=swt.getBoundingClientRect();
                                let on=null;
                                const ac=swt.getAttribute('aria-checked');
                                if(ac!==null) on=(ac==='true'||ac==='checked');
                                const inp=swt.matches('input[type=checkbox]')?swt:swt.querySelector('input[type=checkbox]');
                                if(inp) on=inp.checked;
                                return {found:true, on,
                                        x:r.x+r.width/2, y:r.y+r.height/2,
                                        tag:swt.tagName, cls:(swt.className||'').toString().slice(0,70)};
                            }
                            row=row.parentElement;
                        }
                        // 找到标签行但没定位到开关 → 尝试点标签行本身（很多开关点整行即可切换）
                        try{ leaf.scrollIntoView({block:'center', inline:'center'}); }catch(e){}
                        const lr=leaf.getBoundingClientRect();
                        return {found:true, on:null, x:lr.x+lr.width/2, y:lr.y+lr.height/2,
                                rowHtml:(leaf.parentElement?leaf.parentElement.outerHTML:'').slice(0,400)};
                    }"""
                )
                if sw.get("found") and sw.get("on") is False and sw.get("x"):
                    await page.mouse.click(sw["x"], sw["y"])
                    await page.wait_for_timeout(900)
                    print(f"[ai_generated] 已点开 Contenido generado por IA @({sw['x']:.0f},{sw['y']:.0f}) tag={sw.get('tag')} cls={sw.get('cls')}")
                elif sw.get("found") and sw.get("on"):
                    print(f"[ai_generated] 开关已是开(on={sw.get('on')})，不动")
                elif sw.get("found") and sw.get("x"):
                    # 状态未知但定位到了 → 点击切换（若没开则打开；已开则可能关掉→不理想）
                    await page.mouse.click(sw["x"], sw["y"])
                    await page.wait_for_timeout(900)
                    print(f"[ai_generated] 状态未知，已点击开关切换（应打开）")
                elif sw.get("found"):
                    print(f"[ai_generated] 找到标签但没定位到开关控件，行HTML: {sw.get('rowHtml','')[:300]}")
                else:
                    print("[ai_generated] 页面上没找到 Contenido generado por IA，跳过")
            except Exception as e:
                print(f"[ai_generated] 处理异常（不拦发布）: {e}")

        # 8. 发布（Post/Publicar）
        #    规则：按钮不在（页面已跳走）= 发出去了；按钮灰着 = 视频还在上传/处理，
        #         一直等到变可点（最多10分钟）；可点 = 点一次，最多等60秒看它消不消失，
        #         没消失才再点（最多点3次）。不会漏发，也不会重复发
        #    先记下发布前的总数，发布后必须"总数 +1"才算真成功（标题都一样，按标题会误判）
        _prog("已设置完成，正在点击发布…")
        baseline = {"cnt": None, "top_ts": None}
        try:
            baseline = await _content_probe(page)
        except Exception:
            pass
        if baseline.get("cnt") is None:
            try:
                _p = await page.context.new_page()
                await _p.goto("https://www.tiktok.com/tiktokstudio/content?tabType=videos",
                              timeout=60000, wait_until="domcontentloaded")
                # 提速：12s → 3.5s
                await _p.wait_for_timeout(3500)
                # 提速：粒度 6s → 2.5s，轮数 8 → 18，总窗口从 48s 略增到 45s 左右，响应更快
                baseline = await _content_probe_loop(_p, tries=18, gap_ms=2500)
                await _p.close()
            except Exception:
                pass
        baseline_cnt = baseline.get("cnt")
        baseline_top = baseline.get("top_ts")
        baseline_review = baseline.get("in_review", False)
        print(f"[publish] 发布前内容总数 baseline={baseline_cnt} 最新条目时间戳={baseline_top!r} 审核中={baseline_review}")
        posted_clicked = False
        clicks_done = 0
        wait_deadline = time.time() + 600
        while time.time() < wait_deadline:
            st = await _post_button_alive(page)
            if st == "gone":
                if sched_note and not clicks_done:
                    return {"ok":False,"error":"未找到预约按钮，已停止"}
                posted_clicked = True
                break
            if st == "disabled":
                # 提速：轮询粒度 15s → 3s（总 10 分钟等待窗口不变，只在按钮可点时更早发现）
                await page.wait_for_timeout(3000)
                continue
            if clicks_done >= 3:
                break
            # "内容可能受限"警告弹窗会挡住发布按钮：有就先点 ✕ 关掉（0(111) 实证）
            try:
                await page.evaluate(
                    """() => {
                        const marks=[...document.querySelectorAll('*')].filter(e=>{
                            const t=(e.innerText||'');
                            return t.includes('restricciones en tu contenido') && t.length<300 && e.offsetParent;
                        });
                        if(!marks.length) return false;
                        let root=marks[0];
                        for(let k=0;k<8 && root.parentElement;k++){
                            root=root.parentElement;
                            if(root.querySelector('button[aria-label]') || root.querySelector('[role=dialog]')) break;
                        }
                        const closes=[...root.querySelectorAll('button')]
                            .filter(b=>/close|cerrar/i.test(b.getAttribute('aria-label')||'')
                                     || (b.querySelector('svg') && !(b.innerText||'').trim()));
                        if(closes.length){ closes[closes.length-1].click(); return true; }
                        return false;
                    }"""
                )
                await page.wait_for_timeout(800)
            except Exception:
                pass
            if sched_note:
                if clicks_done:
                    return {"ok":False,"error":"预约结果待核实，请先检查 TikTok Studio，勿重复提交"}
                if not await _wait_check_done(page):
                    continue
                if not await _submit_schedule_only(page, sched_note, _final_sched_epoch):
                    return {"ok":False,"error":"无法确认预约时间或预约按钮，已停止，请检查 TikTok Studio"}
                clicked = True
            else:
                # 检测面板(Comprobaciones)有问题 → 自动点「继续发布」关掉照发（用户 2026-10-07 要求）
                try:
                    await _dismiss_check_problems(page)
                except Exception:
                    pass
                clicked = await _js_click_button_by_texts(page, ["Post", "Publicar", "Publish", "发布", "Programar", "Schedule"])
                if not clicked:
                    try:
                        await page.locator("div[data-e2e='post_video_button'] button, "
                                           "button[data-e2e='post_video_button']").first.click(timeout=8000)
                        clicked = True
                    except Exception:
                        pass
            if not clicked:
                # 提速：10s → 4s
                await page.wait_for_timeout(4000)
                continue
            clicks_done += 1
            gone_now = False
            # 提速：原来每 5s 才检查一次、共 60s；改为每 2s 检查一次、共 60s。
            # 总窗口不变，但发布成功的反馈能早 3~4s 收到
            for _ in range(30):
                await page.wait_for_timeout(2000)
                # TikTok 复核弹窗：「还在检查视频，要现在就发吗」→ 必须点 Publicar ahora，
                # 不点的话发布不会生效（0(167) 实证）；点完要确认弹窗真的消失
                if await _post_dialog_visible(page):
                    if sched_note:
                        return {"ok":False,"error":"出现立即发布确认，已停止，请检查预约状态"}
                    await _click_publish_now(page)
                    # 提速：4s → 1.5s
                    await page.wait_for_timeout(1500)
                    for _k in range(8):
                        if not await _post_dialog_visible(page):
                            break
                        await _click_publish_now(page)
                        await page.wait_for_timeout(1500)
                if await _post_button_alive(page) == "gone":
                    gone_now = True
                    break
            if gone_now:
                posted_clicked = True
                break
        if not posted_clicked:
            note = await _dump_fail(page, "post")
            await _close_quiet(page, browser)
            return {"ok": False,
                    "error": f"发布按钮点了没生效（可能视频还在处理，或按钮是灰的），视频没有发出去，请人工确认后重新排队{note}"}
        await page.wait_for_timeout(8000)

        # 8.5 预约发布最终核验（2026-09-29 实证）：提交成功 = 按钮消失/跳转内容页 +
        #     toast "Video publicado" + 内容列表顶部出现带预约时间的条目（"30 sept, 8:00 a. m."，
        #     月缩写西语、12 小时制、U+202F 窄空格）。预约期间发布总数不变，所以搜条目文本。
        if sched_note:
            hint_ok = False
            for _ in range(10):
                await page.wait_for_timeout(4000)
                try:
                    txt = await page.evaluate("() => document.body.innerText || ''")
                except Exception:
                    continue
                if "Video publicado" in txt or re.search(r"tiktokstudio/content", page.url or ""):
                    hint_ok = True
                    break
            # 把预约时间转成页面显示格式去列表里搜条目
            mdt = re.match(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})", sched_note or "")
            probe_date = probe_time = ""
            if mdt:
                _MON = {1: "ene", 2: "feb", 3: "mar", 4: "abr", 5: "may", 6: "jun",
                        7: "jul", 8: "ago", 9: "sept", 10: "oct", 11: "nov", 12: "dic"}
                probe_date = f"{int(mdt.group(3))} {_MON[int(mdt.group(2))]}"
                _h12 = int(mdt.group(4)) % 12 or 12
                probe_time = f"{_h12}:{mdt.group(5)}"
            entry_ok = False
            if hint_ok:
                for _ in range(6):
                    try:
                        txt = await page.evaluate("() => document.body.innerText || ''")
                    except Exception:
                        txt = ""
                    if probe_date and probe_date in txt and probe_time in txt:
                        entry_ok = True
                        break
                    await page.wait_for_timeout(4000)
            if hint_ok:
                # 预约时间在将来（>5 分钟后）：视频还没到点，已发布列表自然没有它，
                # 预约设置成功 + 提交成功提示即预约成功，不再用已发布列表核实
                # （否则所有未来预约都被误标 failed，2026-10-28 修正）
                _is_future = bool(_final_sched_epoch) and _final_sched_epoch > time.time() + 300
                if _is_future:
                    link = (f"（预约已提交：墨西哥时间 {sched_note}，请在 TikTok Studio 核对）")
                    return {"ok": True, "link": link, "sched_epoch": _final_sched_epoch}
            if entry_ok:
                link = (f"（已预约：墨西哥时间 {sched_note} 到点自动发布；"
                        f"内容列表已核实到 {probe_date} 预约条目）")
                return {"ok": True, "link": link, "sched_epoch": _final_sched_epoch}
            if hint_ok:
                # 2026-10-28 修复漏发：发布提示已出现但内容列表没核实到该条目，
                # 一律不判成功，改为需人工确认，避免把没真正排上的视频当成功漏掉。
                await _close_quiet(page, browser)
                return {"ok": False, "retry": False, "needs_review": True,
                        "error": (f"预约已提交（{sched_note}）但内容列表暂未核实到该条目，"
                                  f"未确认发布成功，请到内容管理页人工确认是否漏发")}
            return {"ok": False, "retry": False,
                    "error": (f"预约时间设好了，但点发布后没出现提交成功的提示（视频检查未完成或"
                              f"点击未生效），预约大概率没排上；视频没有发出去，也不会到点自动发。"
                              f"建议改立即发布或人工确认")}

        # 9. 确认发布结果：以内容管理页「发布总数」是否比发布前多为准
        #    （标题全都一样，靠标题匹配会匹配到旧条目 → 假成功，2026-09-29 实证）
        link = ""
        vstem = re.sub(r"\.mp4$", "", task.get("video_name", ""), flags=re.I)
        title_head = re.sub(r"\s+", " ", (task.get("title") or "").strip())[:18]
        def _norm(s):
            return re.sub(r"\s+", " ", s or "")
        posted_ok = False
        verify_top = None
        try:
            await page.goto("https://www.tiktok.com/tiktokstudio/content?tabType=videos", timeout=60000)
            # 提速：9s → 3s（后面还有 8 轮 probe 兜底，命中更快）
            await page.wait_for_timeout(3000)
            ref_cnt, ref_top, probed_once = None, None, False
            # 提速：轮数 6 → 8，每轮等待缩短，容错次数更多但总时长更短
            for _ in range(8):
                probe = await _content_probe(page)
                now_cnt = probe.get("cnt")
                now_top = probe.get("top_ts")
                verify_top = now_top or verify_top
                body = _norm(await page.evaluate("() => document.body.innerText || ''"))
                # 主判据：发布总数比发布前多
                if now_cnt is not None and baseline_cnt is not None and now_cnt > baseline_cnt:
                    posted_ok = True
                    break
                # 基线计数没抓到（并行加载慢）时：以验证窗口内首次探测为参照，
                # 后续只要计数增加或顶部条目时间戳变新 → 视为已发布（不再盲报失败）
                if baseline_cnt is None:
                    if not probed_once:
                        ref_cnt, ref_top, probed_once = now_cnt, now_top, True
                    else:
                        if (ref_cnt is not None and now_cnt is not None and now_cnt > ref_cnt):
                            posted_ok = True
                            break
                        if (ref_top and now_top and now_top != ref_top):
                            posted_ok = True
                            break
                # 兜底：发布前页面没有"审核中"、发布后出现了（新条目在审核中不显示时间戳）
                if baseline_cnt is None and title_head and title_head in body:
                    new_review = bool(probe.get("in_review")) and not baseline_review
                    if new_review:
                        posted_ok = True
                        break
                # 兜底：文件名带编号前缀的老条目仍可按文件名匹配
                if vstem and vstem in body and baseline_cnt is None:
                    posted_ok = True
                    break
                # 提速：10s → 4s
                await page.wait_for_timeout(4000)
                await page.reload(timeout=60000)
                # 提速：8s → 3s
                await page.wait_for_timeout(3000)
        except Exception:
            pass
        if not posted_ok:
            probe = await _content_probe(page)
            now_cnt = probe.get("cnt")
            verify_top = probe.get("top_ts") or verify_top
            if now_cnt is not None and baseline_cnt is not None and now_cnt > baseline_cnt:
                posted_ok = True
        if not posted_ok:
            note = await _dump_fail(page, "confirm")
            await _close_quiet(page, browser)
            if baseline_cnt is None:
                return {"ok": False,
                        "error": f"发布前基线计数没抓到（并行时页面加载慢），无法自动判定；"
                                 f"发布后计数/最新条目时间戳={now_cnt if now_cnt is not None else verify_top}。"
                                 f"请先到创作后台人工确认，确认没发出去再重新排队（别重复发）{note}"}
            return {"ok": False,
                    "error": f"点了发布但内容列表条数没增加（发布总数 {baseline_cnt}→{now_cnt}），视频很可能没发出去。"
                             f"已记录截图，请人工到创作后台确认后重新排队{note}"}
        if not link:
            try:
                content = await page.content()
                m = re.search(r"https://www\.tiktok\.com/@[\w\.\-]+/video/\d+", content)
                if m:
                    link = m.group(0)
            except Exception:
                pass
        if not link:
            link = "（已发布，审核中：链接生成后可在创作后台看到）"

        await page.close()
        try:
            await browser.close()
        except Exception:
            pass

        # 账号发完自动关比特窗口（2026-10-27 用户要求：发布完把该账号窗口关掉，避免窗口越积越多）
        # 该账号若已没有 queued / running 的未完成任务 → 关闭它的比特浏览器窗口，释放资源
        try:
            import json as _json, os as _os
            _stp = _os.path.join("app", "data", "state.json")
            if _os.path.exists(_stp):
                _st_all = _json.load(open(_stp, encoding="utf-8")).get("tasks", [])
                _pf = task.get("profile") or ""
                _pending = [t for t in _st_all
                            if (t.get("profile") or "") == _pf and t.get("status") in ("queued", "running")]
                if not _pending and base and profile_id:
                    try:
                        _post_json(f"{base}/browser/close", {"id": profile_id}, timeout=60)
                    except Exception:
                        pass
        except Exception:
            pass

        return {"ok": True, "link": link or "（已点发布，链接待核：去 TikTok Studio 内容页查看）"}
