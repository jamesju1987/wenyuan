"""用独立浏览器登录 SmartWork，读取当前账号有权查看的项目。"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import config, crm_cleanup, projects

ORIGIN = "https://s.moule.cn"
MAX_ROWS = 20000
DAILY = 86400
READ = """async scope => {
    if (location.origin !== "https://s.moule.cn") return {code: 401};
    const token = localStorage.getItem("smartwork_token");
    if (!token || !localStorage.getItem("smartwork_user")) return {code: 401};
    const user = JSON.parse(localStorage.getItem("smartwork_user"));
    if (!user || (user.id == null && !user.name)) return {code: 401};
    const paths = ["/api/crm/merged-projects", ...(scope === "all" ? ["/api/crm/projects"] : [])];
    for (const path of paths) {
        const response = await fetch(path, {headers: {Authorization: "Bearer " + token},
            cache: "no-store", redirect: "error", signal: AbortSignal.timeout(25000)});
        if (response.status === 403 && path === paths[0]) continue;
        if (!response.ok) return {code: response.status};
        const body = await response.json();
        if (body.code === 403 && path === paths[0]) continue;
        if (body.code !== 200) return {code: body.code};
        if (!Array.isArray(body.data?.items) || body.data.items.length > 20000) return {code: 422};
        const names = value => (typeof value === "string" ? value.split(/[,，、;；]/).map(s => s.trim()) : []);
        const deliveryNames = [...(body.data.userDelivererShortNames || []), ...(body.data.userTeacherNames || [])];
        const roles = user?.roles || [];
        const mine = row => {
            if (scope === "all") return true;
            const display = typeof user?.name === "string" ? user.name.trim() : "";
            return row.participants?.some(p => (user.id != null && String(p.user_id) === String(user.id)) ||
                      (display && p.user_name === display)) ||
                (display && [row.owner_name, row.manager_name, row.association?.presales_user,
                             row.association?.pm_user, row.association?.delivery_user].some(value => names(value).includes(display))) ||
                (roles.includes("DELIVERY_STAFF") && !roles.includes("DELIVERY_MANAGER") &&
                    names(row.association?.delivery_user).some(value => deliveryNames.includes(value)));
        };
        const contracts = body.data.items.filter(row => row && (path === paths[1] || row.type === "PROJECT"));
        const items = contracts.filter(mine)
            .map(row => ({project_code: row.project_code, name: row.name,
                customer: row.customer_name || row.customer?.name, category: row.category_name,
                stage: row.stage}));
        return {code: 200, items, all_codes: contracts.map(row => row.project_code),
            account: user.name || "", count: body.data.items.length, total: body.data.total};
    }
    return {code: 403};
}"""


class LoginRequired(Exception):
    pass


def user_directory():
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path.home() / "Library" / "Application Support"
    return base / "文渊"


def profile_path():
    return user_directory() / "SmartWork 浏览器"


def fetch_projects(profile, interactive, progress, scope="mine"):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ValueError("缺少 CRM 浏览器组件，请用新版启动脚本重新启动安装") from None

    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    with sync_playwright() as playwright:
        context = None
        for channel in ("msedge", "chrome"):
            try:
                context = playwright.chromium.launch_persistent_context(
                    str(profile), channel=channel, headless=not interactive, timeout=15000,
                    args=["--no-first-run", "--disable-sync", "--disable-extensions"],
                    accept_downloads=False)
                break
            except Error:
                continue
        if context is None:
            raise ValueError("无法启动 Edge 或 Chrome。请检查浏览器安装，关闭上次的 CRM 登录窗口后重试")
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(ORIGIN + "/login", wait_until="domcontentloaded", timeout=25000)
            deadline = time.monotonic() + (180 if interactive else 8)
            while time.monotonic() < deadline:
                if page.is_closed():
                    raise LoginRequired("登录窗口已关闭。需要时可以再次同步")
                url = urlsplit(page.url)
                if (url.scheme, url.netloc) == ("https", "s.moule.cn"):
                    try:
                        result = page.evaluate(READ, scope)
                    except Error:
                        if page.is_closed():
                            raise LoginRequired("登录窗口已关闭") from None
                        if page.url == ORIGIN + "/login":
                            page.wait_for_timeout(800)
                            continue
                        raise
                    if result["code"] == 200:
                        if result.get("total") is not None and int(result["total"]) > result["count"]:
                            raise ValueError("CRM 只返回了部分项目，本次未写入。请联系 CRM 管理员确认列表接口")
                        return result
                    if result["code"] == 403:
                        raise ValueError("当前钉钉账号没有 CRM 项目列表权限")
                    if result["code"] != 401:
                        raise ValueError("CRM 项目列表暂不可读，请稍后重试")
                    if url.path != "/login":
                        page.evaluate("""() => {
                            localStorage.removeItem("smartwork_token");
                            localStorage.removeItem("smartwork_user");
                        }""")
                        page.goto(ORIGIN + "/login", wait_until="domcontentloaded", timeout=25000)
                if interactive:
                    progress("login", "请在打开的 SmartWork 窗口使用钉钉扫码")
                page.wait_for_timeout(1000)
            raise LoginRequired("CRM 登录已过期或未完成，请点同步项目重新扫码")
        except Error:
            if page.is_closed():
                raise LoginRequired("登录窗口已关闭") from None
            raise ValueError("CRM 页面未能读完，请检查网络后重试") from None
        finally:
            context.close()


def import_missing(db, items, preview=False):
    if not isinstance(items, list) or len(items) > MAX_ROWS:
        raise ValueError("CRM 项目数量或格式异常")
    report = {"received": len(items), "created": 0, "new": 0, "skipped": 0, "failed": 0, "errors": []}
    with db.writes:
        known = {p["project_no"].strip().casefold() for p in db.q("SELECT project_no FROM projects")}
        for i, row in enumerate(items, 1):
            fields = {k: str(row.get(k) or "").strip() for k in ("project_code", "name", "customer", "category", "stage")}
            no = fields["project_code"]
            if no.casefold() in known:
                report["skipped"] += 1
                continue
            try:
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,79}", no):
                    raise ValueError("项目编号无效")
                if not fields["name"] or not fields["customer"]:
                    raise ValueError("缺少项目名称或客户")
                report["new"] += 1
                if preview:
                    known.add(no.casefold())
                    continue
                with db.atomic():
                    projects.save_project(db, {"project_no": no, "name": fields["name"],
                        "customer_full": fields["customer"], "biz_line": fields["category"],
                        "status": "已结项" if fields["stage"] in ("结项", "已结项", "已完成", "已归档") else "进行中"})
            except (ValueError, OSError) as exc:
                report["failed"] += 1
                if len(report["errors"]) < 12:
                    reason = str(exc) if isinstance(exc, ValueError) else "无法创建项目目录"
                    report["errors"].append(f"第 {i} 条 · {reason}")
                continue
            known.add(no.casefold())
            report["created"] += 1
    return report


class Sync:
    def __init__(self, db, profile=None):
        self.db = db
        self.profile = profile or profile_path()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.state = {"phase": "idle", "message": "", "result": None}
        self.busy = False
        self.pending = None

    def info(self):
        with self.lock:
            if self.pending and time.monotonic() - self.pending[1] > 600:
                self.pending = None
                self.state = {"phase": "idle", "message": "同步预览已过期，请重新读取", "result": None}
            return {**self.state, "scope": config.get("crm_scope"), "busy": self.busy, "auto": bool(config.get("crm_auto")),
                    "last": config.get("crm_last_sync")}

    def _progress(self, phase, message):
        with self.lock:
            self.state.update(phase=phase, message=message)

    def launch(self, interactive, scope):
        with self.lock:
            if self.busy:
                return False
            self.busy = True
            self.pending = None
            self.state = {"phase": "reading", "message": "正在连接公司 CRM", "result": None}
        threading.Thread(target=self._run, args=(interactive, scope), name="crm-sync", daemon=True).start()
        return True

    def _run(self, interactive, scope):
        try:
            snapshot = fetch_projects(self.profile, interactive, self._progress, scope)
            items = snapshot["items"]
            self._progress("reading", "正在按项目编号检查项目")
            if interactive:
                result = import_missing(self.db, items, preview=True)
                candidates = []
                if scope == "mine":
                    try:
                        candidates = crm_cleanup.plan(self.db, items, snapshot["all_codes"])
                    except ValueError as error:
                        result["cleanup_error"] = str(error)
                result["candidates"] = candidates
                result["account"] = snapshot.get("account", "")
                token = secrets.token_urlsafe(18)
                with self.lock:
                    self.pending = (token, time.monotonic(), scope, snapshot, candidates)
                    self.state.update(phase="preview", message="", result=result, token=token,
                                      preview_scope=scope)
            else:
                self._apply(items, scope)
        except LoginRequired as exc:
            self._progress("login_required", str(exc))
        except ValueError as exc:
            self._progress("error", str(exc))
        except Exception:
            self._progress("error", "读取 CRM 未完成，请重新同步")
        finally:
            with self.lock:
                self.busy = False

    def apply(self, token, cleanup=False, with_data=False):
        with self.lock:
            if self.busy or not self.pending or token != self.pending[0] or time.monotonic() - self.pending[1] > 600:
                raise ValueError("同步预览已变化或过期，请重新读取")
            _, _, scope, snapshot, candidates = self.pending
            if cleanup and scope != "mine":
                raise ValueError("请先读取我的项目再清理")
            self.pending = None
            self.busy = True
            self.state = {"phase": "writing", "message": "正在新增项目", "result": None}
        try:
            self._apply(snapshot["items"], scope, snapshot if cleanup else None, candidates, with_data)
        except ValueError as error:
            self._progress("error", str(error))
            raise
        except Exception:
            self._progress("error", "同步未全部完成。已写入的项目会在重试时跳过")
            raise ValueError("同步未全部完成，请重新读取项目") from None
        finally:
            with self.lock:
                self.busy = False

    def _apply(self, items, scope, cleanup_snapshot=None, candidates=(), with_data=False):
        result = import_missing(self.db, items)
        if cleanup_snapshot:
            result["cleanup"] = crm_cleanup.remove(
                self.db, candidates, items, cleanup_snapshot["all_codes"], with_data)
        config.update({"crm_last_sync": time.time(), "crm_scope": "mine"})
        with self.lock:
            self.state.update(phase="done", message="", result=result)

    def schedule(self):
        self.stop_event.clear()
        threading.Thread(target=self._schedule, name="crm-schedule", daemon=True).start()

    def _schedule(self):
        # 仅在曾经手动成功且勾选自动同步时使用已有会话。登录到期后等待手动重连。
        last_attempt = 0
        while not self.stop_event.wait(45):
            last = config.get("crm_last_sync") or 0
            if config.get("crm_auto") and last and time.time() - max(last, last_attempt) >= DAILY:
                if self.launch(False, "mine"):
                    last_attempt = time.time()
