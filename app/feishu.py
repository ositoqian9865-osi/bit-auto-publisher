# -*- coding: utf-8 -*-
"""
feishu.py - 飞书多维表格 API 封装（BitPublisher 飞书驱动）
零新增依赖：只用标准库 urllib 调飞书开放 API，保证离线 wheels 打包可运行。

职责：
  - 获取 tenant_access_token
  - 读取多维表格记录（按状态筛选）
  - 更新单条记录字段（状态/链接/备注）
  - 供 server.py 的飞书轮询线程调用

配置（state.json -> settings）：
  feishu_app_id     飞书自建应用 App ID
  feishu_app_secret 飞书自建应用 App Secret
  feishu_base_id    多维表格 app token（URL 里 /base/<base_id>）
  feishu_table_id   多维表格数据表 table id（URL 里 /table/<table_id>）
"""
import json
import time
import urllib.request
import urllib.error

# 字段名（与 docs/飞书表格字段方案.md 一致，中文）
FN_VIDEO = "视频路径"
FN_TITLE = "标题"
FN_AUDIO = "音频"
FN_PRODUCT = "商品ID"
FN_SCHED = "预约时间"
FN_STATUS = "状态"
FN_LINK = "发布链接"
FN_REMARK = "备注"

# 状态取值
ST_SUBMIT = "待提交"
ST_AUDIT = "待审核"
ST_CONFIRM = "确认发布"
ST_DONE = "已发布"
ST_FAIL = "失败"

_API = "https://open.feishu.cn/open-apis"
_TOKEN_TTL = 5400  # 提前 600s 刷新


class FeishuClient:
    def __init__(self, app_id, app_secret, base_id, table_id):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_id = base_id
        self.table_id = table_id
        self._token = None
        self._token_expire = 0

    # ---------- token ----------
    def _post(self, path, payload):
        req = urllib.request.Request(
            _API + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())

    def _get_token(self):
        if self._token and time.time() < self._token_expire:
            return self._token
        data = self._post(
            "/auth/v3/tenant_access_token/internal",
            {"app_id": self.app_id, "app_secret": self.app_secret},
        )
        if data.get("code") != 0:
            raise RuntimeError(f"获取飞书token失败: {data.get('code')} {data.get('msg')}")
        self._token = data["tenant_access_token"]
        self._token_expire = time.time() + _TOKEN_TTL
        return self._token

    def _api(self, method, path, payload=None):
        token = self._get_token()
        url = _API + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            try:
                j = json.loads(body)
            except Exception:
                raise RuntimeError(f"飞书API HTTP {e.code}: {body[:200]}")
            if j.get("code") == 99991663:  # token 过期，强制刷新重试一次
                self._token = None
                return self._api(method, path, payload)
            raise RuntimeError(f"飞书API {e.code}: {body[:200]}")

    # ---------- 记录读取 ----------
    def _record_to_task(self, rec):
        """把飞书一条记录转成发布任务字典。附件字段直接取 url；文本取 [0]"""
        f = rec.get("fields") or {}
        def _txt(name):
            v = f.get(name)
            if isinstance(v, list):
                v = v[0] if v else ""
            return str(v or "").strip()
        task = {
            "record_id": rec.get("record_id", ""),
            "video_path": _txt(FN_VIDEO),
            "title": _txt(FN_TITLE),
            "sound": _txt(FN_AUDIO),
            "product": _txt(FN_PRODUCT),
            "schedule_at": _txt(FN_SCHED),
            "status": _txt(FN_STATUS),
        }
        return task

    def list_records_by_status(self, status):
        """读取指定状态的所有记录。返回任务列表（record_id/视频路径/标题/音频/商品/预约时间）"""
        # 先搜有没有 filter 满足，若接口异常则退回全量读+本地过滤
        try:
            resp = self._api(
                "POST",
                f"/bitable/v1/apps/{self.base_id}/tables/{self.table_id}/records/search",
                {"filter": {"conjunction": "and", "conditions": [
                    {"field_name": FN_STATUS, "operator": "is", "value": [status]}]},
                 "page_size": 100},
            )
            items = (resp.get("data") or {}).get("items") or []
            return [self._record_to_task(it) for it in items]
        except Exception:
            pass
        # 兜底：全量读 + 本地过滤
        out = []
        page_token = ""
        while True:
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            qs = "&".join(f"{k}={v}" for k, v in params.items())
            resp = self._api("GET", f"/bitable/v1/apps/{self.base_id}/tables/{self.table_id}/records?{qs}")
            data = resp.get("data") or {}
            items = data.get("items") or []
            for it in items:
                t = self._record_to_task(it)
                if t["status"] == status:
                    out.append(t)
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                break
        return out

    def update_record_fields(self, record_id, fields):
        """更新单条记录指定字段（如 status/link/remark）"""
        return self._api(
            "PUT",
            f"/bitable/v1/apps/{self.base_id}/tables/{self.table_id}/records/{record_id}",
            {"fields": fields},
        )

    def mark_audit(self, record_id):
        """待提交 -> 待审核（脚本接管）"""
        self.update_record_fields(record_id, {FN_STATUS: ST_AUDIT})

    def mark_done(self, record_id, link=""):
        self.update_record_fields(record_id, {
            FN_STATUS: ST_DONE, FN_LINK: link,
        })

    def mark_fail(self, record_id, err=""):
        self.update_record_fields(record_id, {
            FN_STATUS: ST_FAIL, FN_REMARK: str(err)[:200],
        })

    def get_confirm_tasks(self):
        """读取所有状态=确认发布 的任务（运营已人工放行的）"""
        return self.list_records_by_status(ST_CONFIRM)

    def claim_and_list_pending(self):
        """把状态=待提交 的记录批量置为待审核，并返回这些任务（脚本接管排队）"""
        tasks = self.list_records_by_status(ST_SUBMIT)
        claimed = []
        for t in tasks:
            try:
                self.mark_audit(t["record_id"])
                t["status"] = ST_AUDIT
                claimed.append(t)
            except Exception:
                pass
        return claimed
