"""汇报官 Web 版：FastAPI + Jinja2 服务端模板 + 原生 JS。

与 Streamlit 版并存，复用 core/ 下的业务能力，不修改 core/ 任何文件。
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import secrets
import time
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

import markdown as md
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from core import extract as extractor
from core import llm, payments, push, store
from core.config import ROOT_DIR, get_settings
from core.db import connection
from core.exporter import ensure_title, md_to_docx
from core.llm import LLMError
from core.payments import PLANS, yuan
from core.prompts import (
    AUDIENCES,
    LENGTHS,
    POSITIONS,
    QUICK_ACTIONS,
    REPORT_TYPES,
    build_aggregate_prompt,
    build_generation_prompt,
    build_organize_prompt,
    build_summarize_prompt,
    plan_section_of,
    build_refine_prompt,
)

BASE_DIR = Path(__file__).resolve().parent
MARKETING_DIR = ROOT_DIR / "docs"
COOKIE_NAME = "k"
VISITOR_COOKIE = "vid"
COOKIE_MAX_AGE = 60 * 60 * 24 * 60  # 60 天
DEFAULT_LENGTH = "标准（约450-550字）"

# 简单的单 IP 生成限流：防止清 cookie 刷免费试用把大模型额度刷爆
_GEN_WINDOW = 3600
_GEN_LIMIT = 30
_GEN_HITS: dict[str, list[float]] = {}
_IMPORT_WINDOW = 600
_IMPORT_LIMIT = 40
_IMPORT_HITS: dict[str, list[float]] = {}

# 语音转写单 IP 限流：防止刷转写接口烧 ASR 额度
_ASR_WINDOW = 3600
_ASR_LIMIT = 60
_ASR_HITS: dict[str, list[float]] = {}

# 登录失败限流：同一 IP 10 分钟内最多 5 次失败
_LOGIN_WINDOW = 600
_LOGIN_LIMIT = 5
_LOGIN_HITS: dict[str, list[float]] = {}

store.init_db()
store.seed_products()

app = FastAPI(title="智报", docs_url=None, redoc_url=None, openapi_url=None)

_assets_dir = ROOT_DIR / "assets"
if _assets_dir.is_dir():
    app.mount("/static/assets", StaticFiles(directory=str(_assets_dir)), name="assets")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
settings = get_settings()

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


# ------------------------------------------------------------------ 通用工具
@app.middleware("http")
async def ensure_visitor(request: Request, call_next):
    """给每个浏览器发一个访客标识，用于统计免费试用次数。"""
    visitor = request.cookies.get(VISITOR_COOKIE) or ""
    is_new = not visitor
    if is_new:
        visitor = secrets.token_hex(16)
    request.state.visitor = visitor

    # 全站免费：没有会话 cookie 的访客直接用浏览器标识开一个无限次账号
    # 登录/注册页不自动发访客会话，否则会覆盖刚下发的账号 cookie
    free_token = ""
    skip_free = request.url.path in ("/register", "/login")
    if (
        settings.free_mode
        and not skip_free
        and not request.cookies.get(COOKIE_NAME)
        and not _admin_authed(request)
    ):
        code = "FREE-" + visitor[:10].upper()
        token = "free_" + visitor
        try:
            store.ensure_code(code, -1, "免费模式（按浏览器自动创建）")
            if store.activate(code, token).ok:
                request.state.free_token = token
                free_token = token
        except Exception:
            free_token = ""

    response = await call_next(request)
    if is_new:
        response.set_cookie(
            VISITOR_COOKIE,
            visitor,
            max_age=COOKIE_MAX_AGE * 3,
            httponly=True,
            samesite="lax",
            path="/",
        )
    if free_token:
        response.set_cookie(
            COOKIE_NAME,
            free_token,
            max_age=COOKIE_MAX_AGE,
            httponly=True,
            samesite="lax",
            path="/",
        )
    return response


def _visitor(request: Request) -> str:
    return getattr(request.state, "visitor", "") or request.cookies.get(VISITOR_COOKIE, "")


def _account_code(info: dict | None) -> str:
    """登录账号的 code 形如 U-<user_id>；免费访客（FREE-）返回空串。"""
    code = (info or {}).get("code") or ""
    return code if code.startswith("U-") else ""


def _account_of(info: dict | None) -> dict | None:
    """当前登录账号的公开信息（不含密码哈希与盐），供模板显示用户名。"""
    code = _account_code(info)
    if not code:
        return None
    try:
        uid = int(code[2:])
    except ValueError:
        return None
    user = store.get_user(uid)
    if not user:
        return None
    return {"id": int(user["id"]), "username": user["username"]}


def _session(request: Request) -> tuple[dict | None, str | None]:
    token = request.cookies.get(COOKIE_NAME) or getattr(request.state, "free_token", "")
    if not token:
        return None, None
    return store.session_info(token), token


def _page_auth(request: Request) -> tuple[dict | None, str | None, RedirectResponse | None]:
    info, token = _session(request)
    if not info:
        info, token = _admin_owner(request)
    if not info:
        return None, None, RedirectResponse("/activate", status_code=303)
    return info, token, None


def _api_auth(request: Request) -> tuple[dict, str]:
    info, token = _session(request)
    if not info:
        info, token = _admin_owner(request)
    if not info or not token:
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新激活兑换码")
    return info, token


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _page(info: dict, request: Request, active: str, template: str, context: dict | None = None, **kwargs):
    data = {
        "request": request,
        "info": info,
        "account": _account_of(info),
        "active": active,
        "settings": settings,
        "site_url": (settings.site_url or "").rstrip("/"),
    }
    if context:
        data.update(context)
    return templates.TemplateResponse(request, template, data, **kwargs)


def default_period(report_type: str) -> str:
    today = datetime.now()
    if report_type == "日报":
        week = "一二三四五六日"[today.weekday()]
        return f"{today:%Y-%m-%d}（周{week}）"
    if report_type == "周报":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=4)
        return f"{start:%Y.%m.%d} - {end:%m.%d}"
    if report_type == "月报":
        return f"{today.year}年{today.month}月"
    quarter = (today.month - 1) // 3 + 1
    return f"{today.year}年 Q{quarter}"


def _period_defaults() -> dict[str, str]:
    return {t: default_period(t) for t in REPORT_TYPES}


def _load_versions(record: dict) -> list[dict]:
    try:
        versions = json.loads(record.get("versions") or "[]")
    except (TypeError, ValueError):
        versions = []
    if not isinstance(versions, list) or not versions:
        versions = [{"label": "初稿", "text": record.get("content", "")}]
    return [v for v in versions if isinstance(v, dict)]


def _render_markdown(text: str) -> str:
    # 先转义 HTML，避免模型输出里的原始标签被浏览器执行
    return md.markdown(html.escape(text or "", quote=False), extensions=["extra", "sane_lists"])


def _title_of(record: dict) -> str:
    return f"{record.get('position', '')}{record.get('report_type', '')}（{record.get('period', '')}）".strip()


# ------------------------------------------------------------------ 管理后台（人工确认到账）
ADMIN_COOKIE = "zb_adm"
ADMIN_BASE = "/zb-manage-2026"
ADMIN_MAX_AGE = 60 * 60 * 12


def _admin_sig(user: str, ts: str) -> str:
    key = (settings.admin_password or "zhibao").encode("utf-8")
    return hmac.new(key, f"{user}|{ts}".encode("utf-8"), hashlib.sha256).hexdigest()


def _admin_authed(request: Request) -> bool:
    parts = (request.cookies.get(ADMIN_COOKIE) or "").split("|")
    if len(parts) != 3:
        return False
    user, ts, sig = parts
    if not hmac.compare_digest(user, settings.admin_user):
        return False
    if not hmac.compare_digest(sig, _admin_sig(user, ts)):
        return False
    try:
        issued = int(ts)
    except ValueError:
        return False
    return time.time() - issued <= ADMIN_MAX_AGE


def _admin_owner(request: Request) -> tuple[dict | None, str | None]:
    """管理员登录后台后，自动映射到固定测试账号，不限次数、报告可正常保存与查看。"""
    if not _admin_authed(request) or not settings.test_code:
        return None, None
    parts = (request.cookies.get(ADMIN_COOKIE) or "").split("|")
    token = "adm_" + _admin_sig(settings.admin_user, parts[1])[:24]
    info = store.session_info(token)
    if not info:
        result = store.activate(settings.test_code, token)
        if not result.ok:
            return None, None
        info = store.session_info(token)
    return info, token


def _orders_snapshot(limit: int = 80) -> tuple[list[dict], dict]:
    conn = connection()
    with conn:
        rows = conn.execute(
            "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        stats = conn.execute(
            "SELECT status, COUNT(*) AS c, COALESCE(SUM(amount), 0) AS total FROM orders GROUP BY status"
        ).fetchall()
    summary = {"pending": 0, "paid": 0, "pending_amount": 0, "paid_amount": 0}
    for row in stats:
        key = "paid" if row["status"] == "paid" else "pending"
        summary[key] += int(row["c"] or 0)
        summary[key + "_amount"] += int(row["total"] or 0)
    orders = []
    for row in rows:
        item = dict(row)
        item["amount_label"] = yuan(item["amount"])
        item["channel_label"] = payments.CHANNELS.get(item.get("channel") or "", "扫码支付")
        item["status_text"] = "已到账" if item["status"] == "paid" else "待确认"
        item["claimed"] = (item.get("remark") or "").startswith("用户已点付款")
        orders.append(item)
    return orders, summary


# ------------------------------------------------------------------ 首页 / 认证
_MARKETING_EXT = (".html", ".css", ".js", ".svg", ".png", ".jpg", ".ico", ".xml", ".txt")


def _marketing_file(name: str) -> Path | None:
    """把 docs/ 里的静态营销页映射成站点根路径，防止目录穿越。"""
    if not name:
        name = "index.html"
    if not name.endswith(_MARKETING_EXT):
        return None
    base = MARKETING_DIR.resolve()
    path = (base / name).resolve()
    if path != base and base not in path.parents:
        return None
    return path if path.is_file() else None


_MARKETING_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate"}


@app.api_route("/", methods=["GET", "HEAD"])
def index():
    page = _marketing_file("index.html")
    if page:
        return FileResponse(page, headers=_MARKETING_HEADERS)
    return RedirectResponse("/write", status_code=302)


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    base = (settings.site_url or "").rstrip("/")
    return f"User-agent: *\nAllow: /\nDisallow: /admin\nSitemap: {base}/sitemap.xml\n"


@app.get("/sitemap.xml")
def sitemap_xml():
    """动态生成 sitemap：营销长尾页按文件改动时间给 lastmod，商店与商品页自动带上。"""
    base = (settings.site_url or "").rstrip("/") or "https://zhibaozb.top"
    today = datetime.now().strftime("%Y-%m-%d")
    entries: list[tuple[str, str, str, str]] = [("/", today, "1.0", "weekly")]

    try:
        slugs = [row["slug"] for row in store.list_products()]
    except Exception:
        slugs = []
    if slugs:
        entries.append(("/store", today, "0.9", "weekly"))
        for slug in slugs:
            entries.append((f"/store/{slug}", today, "0.8", "monthly"))

    for path in sorted(MARKETING_DIR.glob("*.html")):
        if path.name == "index.html":
            continue
        stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
        entries.append((f"/{path.name}", stamp, "0.8", "monthly"))

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc, lastmod, priority, freq in entries:
        parts.append(
            f"  <url><loc>{base}{loc}</loc><lastmod>{lastmod}</lastmod>"
            f"<changefreq>{freq}</changefreq><priority>{priority}</priority></url>"
        )
    parts.append("</urlset>")
    return Response(
        content="\n".join(parts) + "\n",
        media_type="application/xml",
        headers={"Cache-Control": "no-cache, max-age=0, must-revalidate"},
    )


@app.get("/guide", response_class=HTMLResponse)
def guide_page(request: Request):
    info, _ = _session(request)
    return _page(info, request, "guide", "guide.html")



@app.get("/activate", response_class=HTMLResponse)
def activate_page():
    """全站免费：不再提供兑换码激活页，直接回到写汇报。"""
    return RedirectResponse("/write", status_code=303)


@app.post("/activate", response_class=HTMLResponse)
def activate_submit():
    return RedirectResponse("/write", status_code=303)


@app.get("/logout")
def logout():
    response = RedirectResponse("/activate", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


# ------------------------------------------------------------------ 账号：注册 / 登录 / 退出
def _account_code_of(uid: int) -> str:
    return f"U-{int(uid)}"


def _login_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token, max_age=COOKIE_MAX_AGE, httponly=True, samesite="lax", path="/"
    )


def _login_fail_hits(ip: str) -> list[float]:
    now_ts = time.time()
    hits = [t for t in _LOGIN_HITS.get(ip, []) if now_ts - t < _LOGIN_WINDOW]
    if hits:
        _LOGIN_HITS[ip] = hits
    else:
        _LOGIN_HITS.pop(ip, None)
    return hits


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    info, _token = _session(request)
    if _account_code(info):
        return RedirectResponse("/reports", status_code=303)
    return _page(info, request, "", "register.html", {"username": ""})


@app.post("/register", response_class=HTMLResponse)
def register_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
):
    info, token = _session(request)
    if _account_code(info):
        return RedirectResponse("/reports", status_code=303)

    entered = (username or "").strip()
    if password != password2:
        return _page(
            info, request, "", "register.html",
            {"username": entered, "err": "两次输入的密码不一致"}, status_code=200,
        )

    ok, msg, user = store.create_user(entered, password or "")
    if not ok or not user:
        return _page(
            info, request, "", "register.html", {"username": entered, "err": msg}, status_code=200
        )

    code = _account_code_of(user["id"])
    store.ensure_code(code, -1, "注册账号")
    new_token = secrets.token_urlsafe(18)
    if not store.activate(code, new_token).ok:
        return _page(
            info, request, "", "register.html",
            {"username": entered, "err": "账号已创建，但登录状态初始化失败，请直接登录"}, status_code=200,
        )

    # 把当前浏览器已有的访客报告并入新账号：报告只改归属，不复制不覆盖
    guest = store.session_info(token) if token else None
    if guest:
        store.migrate_reports(guest["code"], code)

    response = RedirectResponse("/reports", status_code=303)
    _login_cookie(response, new_token)
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    info, _token = _session(request)
    if _account_code(info):
        return RedirectResponse("/reports", status_code=303)
    return _page(info, request, "", "login.html", {"username": ""})


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    info, _token = _session(request)
    if _account_code(info):
        return RedirectResponse("/reports", status_code=303)

    ip = _client_ip(request)
    entered = (username or "").strip()
    hits = _login_fail_hits(ip)
    if len(hits) >= _LOGIN_LIMIT:
        return _page(
            info, request, "", "login.html",
            {"username": entered, "err": "尝试次数过多，请 10 分钟后再试"}, status_code=429,
        )

    user = store.verify_user(entered, password or "")
    if not user:
        # 失败文案统一，不区分用户名不存在还是密码错
        hits.append(time.time())
        _LOGIN_HITS[ip] = hits
        return _page(
            info, request, "", "login.html",
            {"username": entered, "err": "用户名或密码不正确"}, status_code=200,
        )

    _LOGIN_HITS.pop(ip, None)
    code = _account_code_of(user["id"])
    store.ensure_code(code, -1, "注册账号")
    token = secrets.token_urlsafe(18)
    if not store.activate(code, token).ok:
        return _page(
            info, request, "", "login.html",
            {"username": entered, "err": "登录状态初始化失败，请稍后再试"}, status_code=200,
        )

    response = RedirectResponse("/reports", status_code=303)
    _login_cookie(response, token)
    return response


@app.post("/logout")
def logout_submit():
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


# ------------------------------------------------------------------ 写汇报
@app.get("/write", response_class=HTMLResponse)
def write_page(request: Request):
    info, _token = _session(request)
    if not info:
        info, _token = _admin_owner(request)
    trial_left = store.trial_left(_visitor(request), settings.trial_uses)
    if not info and trial_left <= 0:
        return RedirectResponse("/activate", status_code=303)
    return _page(
        info,
        request,
        "write",
        "write.html",
        {
            "positions": list(POSITIONS),
            "report_types": REPORT_TYPES,
            "audiences": AUDIENCES,
            "lengths": list(LENGTHS),
            "default_length": DEFAULT_LENGTH,
            "period_defaults": _period_defaults(),
            "trial_mode": not info,
            "trial_left": trial_left,
        },
    )


def _client_ip(request: Request) -> str:
    """取真实客户端 IP：Cloudflare / 反代头优先，最后退回连接地址。"""
    for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
        value = (request.headers.get(header) or "").strip()
        if value:
            return value.split(",")[0].strip()
    return (request.client.host if request.client else "") or "anonymous"


def _import_rate_limit(request: Request) -> None:
    """素材导入按 IP 限流：试用用户也能用，但防止匿名刷解析/视觉额度。"""
    ip = _client_ip(request)
    now_ts = time.time()
    hits = [t for t in _IMPORT_HITS.get(ip, []) if now_ts - t < _IMPORT_WINDOW]
    if len(hits) >= _IMPORT_LIMIT:
        raise HTTPException(status_code=429, detail="导入太频繁，请稍后再试")
    hits.append(now_ts)
    _IMPORT_HITS[ip] = hits


@app.post("/api/generate")
async def api_generate(request: Request):
    info, token = _session(request)
    if not info:
        info, token = _admin_owner(request)
    trial_mode = not info
    visitor = _visitor(request)

    ip = _client_ip(request)
    now_ts = time.time()
    hits = [t for t in _GEN_HITS.get(ip, []) if now_ts - t < _GEN_WINDOW]
    if len(hits) >= _GEN_LIMIT:
        raise HTTPException(status_code=429, detail="生成太频繁，请稍后再试")
    hits.append(now_ts)
    _GEN_HITS[ip] = hits

    if trial_mode and store.trial_left(visitor, settings.trial_uses) <= 0:
        raise HTTPException(status_code=402, detail="免费试用已用完，激活兑换码后可继续使用")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")

    brief = str(body.get("brief") or "").strip()[: settings.max_input_chars]
    position = str(body.get("position") or "")
    report_type = str(body.get("report_type") or "")
    audience = str(body.get("audience") or "")
    length_key = str(body.get("length_key") or DEFAULT_LENGTH)
    period = str(body.get("period") or "").strip()
    extra = str(body.get("extra") or "")

    if not brief:
        raise HTTPException(status_code=400, detail="请先粘贴你的工作碎片")
    if position not in POSITIONS:
        raise HTTPException(status_code=400, detail="请选择有效的岗位")
    if report_type not in REPORT_TYPES:
        raise HTTPException(status_code=400, detail="请选择有效的汇报类型")
    if audience not in AUDIENCES:
        audience = AUDIENCES[0]
    if length_key not in LENGTHS:
        length_key = DEFAULT_LENGTH
    if not period:
        period = default_period(report_type)
    if not trial_mode and info["remaining"] == 0:
        raise HTTPException(status_code=400, detail="可用次数已用完，请激活新的兑换码")

    code = info["code"] if info else ""

    # 自动衔接上一期计划：同类型最近一份报告里的「计划」模块
    prev_plan = ""
    if body.get("link_prev", True) and not trial_mode:
        try:
            prev = store.latest_report(code, report_type)
            if prev:
                prev_plan = plan_section_of(prev["content"], report_type)
        except Exception:
            prev_plan = ""

    messages = build_generation_prompt(
        report_type=report_type,
        position=position,
        audience=audience,
        length_key=length_key,
        period=period,
        brief=brief,
        extra=extra,
        prev_plan=prev_plan,
    )

    def stream():
        chunks: list[str] = []
        try:
            for chunk in llm.stream_chat(messages):
                if chunk:
                    chunks.append(chunk)
                    yield _sse({"type": "chunk", "text": chunk})
        except LLMError as exc:
            yield _sse({"type": "error", "message": str(exc)})
            return
        except Exception:
            yield _sse({"type": "error", "message": "生成失败，请稍后重试"})
            return

        content = "".join(chunks).strip()
        if not content:
            yield _sse({"type": "error", "message": "模型没有返回内容，请调整输入后重试"})
            return

        guess = f"{position}{report_type}（{period}）"
        title = ensure_title(content, guess).splitlines()[0].lstrip("# ").strip() or guess

        if trial_mode:
            ok, left = store.consume_trial(visitor, settings.trial_uses)
            if not ok:
                yield _sse({"type": "error", "message": "免费试用已用完，激活兑换码后可继续使用"})
                return
            yield _sse(
                {
                    "type": "done",
                    "trial": True,
                    "report_id": None,
                    "title": title,
                    "remaining": left,
                    "code": "",
                }
            )
            return

        try:
            report_id = store.save_report(
                code,
                title=title,
                position=position,
                report_type=report_type,
                period=period,
                content=content,
                versions=[{"label": "初稿", "text": content}],
            )
        except Exception:
            yield _sse({"type": "error", "message": "报告保存失败，请稍后重试"})
            return

        ok, left = store.consume(token)
        yield _sse(
            {
                "type": "done",
                "report_id": report_id,
                "title": title,
                "remaining": left if ok else info["remaining"],
                "code": code,
            }
        )

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/api/transcribe")
async def api_transcribe(request: Request, file: UploadFile = File(...)):
    """语音转文字：前端按住说话录音上传，返回识别文本，供填入输入框后生成。"""
    ip = _client_ip(request)
    now_ts = time.time()
    hits = [t for t in _ASR_HITS.get(ip, []) if now_ts - t < _ASR_WINDOW]
    if len(hits) >= _ASR_LIMIT:
        raise HTTPException(status_code=429, detail="语音转写太频繁，请稍后再试")
    hits.append(now_ts)
    _ASR_HITS[ip] = hits

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="没有收到音频")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="音频过大（限 25MB）")

    try:
        text = llm.transcribe(data, (file.filename or "audio.wav"))
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="没有识别到内容，请重新说一次")
    return {"text": text}


def _cut_text(text: str, limit: int) -> str:
    """按行/句截断到 limit 字以内，避免模型超字数。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    clipped = text[:limit]
    for sep in ("\n", "。", "；"):
        idx = clipped.rfind(sep)
        if idx >= int(limit * 0.6):
            return clipped[: idx + 1].rstrip()
    return clipped.rstrip("，、；;")


def _split_bullets(text: str) -> str:
    """把「- 」条目里被合并的多件事拆开：按句号/分号切分，一条一件事。"""
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- "):
            out.append(line)
            continue
        body = stripped[2:].strip()
        parts = [p.strip() for p in re.split(r"(?<=[。；])", body)]
        parts = [p for p in parts if p and p.strip("。；; ")]
        for part in parts:
            part = part.rstrip("；;").strip()
            if len(part) < 6 and out and out[-1].startswith("- "):
                out[-1] = out[-1] + part
                continue
            if not part.endswith(("。", "！", "？")):
                part += "。"
            out.append("- " + part)
    return "\n".join(out)


def _summarize_material(text: str, limit: int, position: str, report_type: str) -> tuple[str, bool, str]:
    """把素材提炼成 limit 字以内的要点，返回 (正文, 是否已提炼, 失败原因)。"""
    limit = max(0, min(1200, int(limit or 0)))
    if limit <= 0:
        return text, False, ""
    try:
        messages = build_summarize_prompt(text=text, limit=limit, position=position, report_type=report_type)
        out = "".join(llm.stream_chat(messages, temperature=0.3)).strip()
    except LLMError as exc:
        return text, False, str(exc)
    if out.startswith("```"):
        out = out.split("\n", 1)[-1]
    if out.endswith("```"):
        out = out[:-3]
    out = out.strip()
    if not out:
        return text, False, "模型没有返回内容"
    # 去掉模型偶尔加的 Markdown 标题符号，并清掉被截断后留下的空段落标题
    out = "\n".join(re.sub(r"^#{1,6}\s*", "", line).replace("**", "") for line in out.splitlines())
    final = _cut_text(out, limit)
    final = re.sub(r"(\n|^)[-【][^\n]{0,40}[:：]\s*$", "", final).strip()
    return final, True, ""


@app.post("/api/extract")
async def api_extract(
    request: Request,
    file: UploadFile = File(...),
    limit: int = Form(0),
    position: str = Form(""),
    report_type: str = Form("周报"),
):
    """上传 Word/Excel/PPT/PDF/图片/文本，提炼后返回纯文本。"""
    _import_rate_limit(request)
    raw = await file.read()
    try:
        text = await run_in_threadpool(extractor.extract_file, raw, file.filename or "")
    except extractor.ExtractError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    final, summarized, err = await run_in_threadpool(_summarize_material, text, limit, position, report_type)
    return {
        "text": final,
        "raw_text": text,
        "chars": len(final),
        "raw_chars": len(text),
        "summarized": summarized,
        "limit": limit,
        "summary_error": err,
        "filename": file.filename or "",
    }


@app.post("/api/extract-url")
async def api_extract_url(request: Request):
    """抓取网页链接正文，提炼后返回纯文本。"""
    _import_rate_limit(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")
    url = str(body.get("url") or "").strip()
    limit = int(body.get("limit") or 0)
    position = str(body.get("position") or "")
    report_type = str(body.get("report_type") or "周报")
    try:
        text = await run_in_threadpool(extractor.extract_link, url)
    except extractor.ExtractError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    final, summarized, err = await run_in_threadpool(_summarize_material, text, limit, position, report_type)
    return {
        "text": final,
        "raw_text": text,
        "chars": len(final),
        "raw_chars": len(text),
        "summarized": summarized,
        "limit": limit,
        "summary_error": err,
    }


@app.post("/api/summarize")
async def api_summarize(request: Request):
    """对已解析的素材重新提炼，供预览时更换字数重试。"""
    _import_rate_limit(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="素材内容为空，请重新导入")
    limit = int(body.get("limit") or 0)
    position = str(body.get("position") or "")
    report_type = str(body.get("report_type") or "周报")
    final, summarized, err = await run_in_threadpool(_summarize_material, text, limit, position, report_type)
    return {
        "text": final,
        "raw_text": text,
        "chars": len(final),
        "raw_chars": len(text),
        "summarized": summarized,
        "limit": limit,
        "summary_error": err,
    }


@app.post("/api/organize")
async def api_organize(request: Request):
    """把粘贴的杂乱内容整理成四段式素材稿（归类、去噪、合并同主题）。"""
    _import_rate_limit(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="没有可整理的内容")
    messages = build_organize_prompt(text)

    def _run() -> str:
        return "".join(llm.stream_chat(messages, temperature=0.3)).strip()

    try:
        out = await run_in_threadpool(_run)
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if out.startswith("```"):
        out = out.split("\n", 1)[-1]
    if out.endswith("```"):
        out = out[:-3]
    out = "\n".join(re.sub(r"^#{1,6}\s*", "", line).replace("**", "") for line in out.strip().splitlines())
    out = _split_bullets(out)
    if not out:
        raise HTTPException(status_code=502, detail="模型没有返回内容，请稍后重试")
    return {"text": out, "chars": len(out)}


@app.post("/api/push")
async def api_push(request: Request):
    """把报告推送到飞书 / 钉钉 / 企业微信群机器人。"""
    info, _token = _api_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")
    try:
        report_id = int(body.get("report_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="报告编号不正确")
    record = store.get_report(report_id, info["code"])
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在或已删除")
    try:
        label = await run_in_threadpool(
            push.push,
            str(body.get("channel") or ""),
            str(body.get("webhook") or ""),
            record.get("title") or "工作汇报",
            record.get("content") or "",
            str(body.get("secret") or ""),
        )
    except push.PushError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "channel": body.get("channel"), "channel_label": label}


@app.post("/api/aggregate")
async def api_aggregate(request: Request):
    """一键汇总：把本周期内的多份汇报提炼成月报或季度总结。"""
    info, token = _api_auth(request)

    ip = _client_ip(request)
    now_ts = time.time()
    hits = [t for t in _GEN_HITS.get(ip, []) if now_ts - t < _GEN_WINDOW]
    if len(hits) >= _GEN_LIMIT:
        raise HTTPException(status_code=429, detail="操作太频繁，请稍后再试")
    hits.append(now_ts)
    _GEN_HITS[ip] = hits

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")

    target_type = str(body.get("target_type") or "月报")
    if target_type not in ("月报", "季度总结"):
        raise HTTPException(status_code=400, detail="只支持汇总为月报或季度总结")

    today = datetime.now().date()
    start = str(body.get("start") or "").strip()
    end = str(body.get("end") or "").strip() or today.isoformat()
    if target_type == "月报":
        start = start or today.replace(day=1).isoformat()
        period = f"{today.year}年{today.month}月"
    else:
        quarter = (today.month - 1) // 3 + 1
        start = start or today.replace(month=3 * (quarter - 1) + 1, day=1).isoformat()
        period = f"{today.year}年 Q{quarter}"

    records = store.reports_between(info["code"], start, end, exclude_type=target_type)
    if len(records) < 2:
        raise HTTPException(
            status_code=400,
            detail=f"{start} 到 {end} 只有 {len(records)} 份汇报，至少需要 2 份才能汇总",
        )
    if info["remaining"] == 0:
        raise HTTPException(status_code=400, detail="可用次数已用完，请激活新的兑换码")

    position = str(body.get("position") or "").strip()
    if position not in POSITIONS:
        position = records[-1].get("position") or "通用白领"
    audience = str(body.get("audience") or "")
    if audience not in AUDIENCES:
        audience = AUDIENCES[0]
    length_key = str(body.get("length_key") or DEFAULT_LENGTH)
    if length_key not in LENGTHS:
        length_key = DEFAULT_LENGTH

    messages = build_aggregate_prompt(
        target_type=target_type,
        position=position,
        audience=audience,
        length_key=length_key,
        period=period,
        records=records,
    )
    code = info["code"]

    def stream():
        chunks: list[str] = []
        try:
            for chunk in llm.stream_chat(messages, temperature=0.4):
                if chunk:
                    chunks.append(chunk)
                    yield _sse({"type": "chunk", "text": chunk})
        except LLMError as exc:
            yield _sse({"type": "error", "message": str(exc)})
            return
        except Exception:
            yield _sse({"type": "error", "message": "汇总失败，请稍后重试"})
            return

        content = "".join(chunks).strip()
        if not content:
            yield _sse({"type": "error", "message": "模型没有返回内容，请稍后重试"})
            return

        guess = f"{position}{target_type}（{period}）"
        title = ensure_title(content, guess).splitlines()[0].lstrip("# ").strip() or guess
        yield _sse({"type": "progress", "text": f"已汇总 {len(records)} 份汇报，正在保存…"})
        try:
            report_id = store.save_report(
                code,
                title=title,
                position=position,
                report_type=target_type,
                period=period,
                content=content,
                versions=[{"label": "汇总初稿", "text": content}],
            )
        except Exception:
            yield _sse({"type": "error", "message": "报告保存失败，请稍后重试"})
            return

        ok, left = store.consume(token)
        yield _sse(
            {
                "type": "done",
                "report_id": report_id,
                "title": title,
                "remaining": left if ok else info["remaining"],
                "code": code,
                "sources": len(records),
            }
        )

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/api/refine/{report_id}")
async def api_refine(report_id: int, request: Request):
    info, token = _api_auth(request)
    record = store.get_report(report_id, info["code"])
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在或已删除")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")

    instruction = str(body.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(status_code=400, detail="请填写修改要求")
    position = str(body.get("position") or record["position"] or "")
    report_type = str(body.get("report_type") or record["report_type"] or "")
    if position not in POSITIONS:
        position = record["position"] or "通用白领"
    if report_type not in REPORT_TYPES:
        report_type = record["report_type"] or "周报"

    versions = _load_versions(record)
    if len(versions) - 1 >= settings.max_refines:
        raise HTTPException(
            status_code=400,
            detail=f"单份报告最多微调 {settings.max_refines} 轮，建议先生成一份新报告",
        )

    messages = build_refine_prompt(record["content"], instruction, position, report_type)
    code = info["code"]
    title = record["title"] or _title_of(record)
    period = record["period"]

    def stream():
        chunks: list[str] = []
        try:
            for chunk in llm.stream_chat(messages):
                if chunk:
                    chunks.append(chunk)
                    yield _sse({"type": "chunk", "text": chunk})
        except LLMError as exc:
            yield _sse({"type": "error", "message": str(exc)})
            return
        except Exception:
            yield _sse({"type": "error", "message": "微调失败，请稍后重试"})
            return

        content = "".join(chunks).strip()
        if not content:
            yield _sse({"type": "error", "message": "模型没有返回内容，请换个说法再试"})
            return

        new_versions = versions + [{"label": f"微调{len(versions)}", "text": content}]
        try:
            store.save_report(
                code,
                title=title,
                position=position,
                report_type=report_type,
                period=period,
                content=content,
                versions=new_versions,
                report_id=report_id,
            )
        except Exception:
            yield _sse({"type": "error", "message": "修改保存失败，请稍后重试"})
            return

        store.log_event(token, "refine", instruction[:80])
        yield _sse(
            {
                "type": "done",
                "report_id": report_id,
                "title": title,
                "versions": len(new_versions),
            }
        )

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/api/reports/{report_id}/edit")
async def api_edit_report(report_id: int, request: Request):
    """手动改标题/正文：不调用模型、不扣次数，保存后记入历史版本。"""
    info, _token = _api_auth(request)
    record = store.get_report(report_id, info["code"])
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在或已删除")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")

    title = str(body.get("title") or "").strip()[:80]
    content = str(body.get("content") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="标题不能为空")
    if len(content) < 10:
        raise HTTPException(status_code=400, detail="正文太短，至少写 10 个字")

    if title == (record["title"] or "") and content == record["content"]:
        return {"ok": True, "unchanged": True}

    versions = _load_versions(record)
    versions.append({"label": "手动修改", "text": content})
    if len(versions) > 30:
        versions = versions[-30:]

    store.save_report(
        info["code"],
        title=title,
        position=record["position"],
        report_type=record["report_type"],
        period=record["period"],
        content=content,
        versions=versions,
        report_id=report_id,
    )
    return {"ok": True, "report_id": report_id}


# ------------------------------------------------------------------ 我的报告
@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, q: str = "", start: str = "", end: str = ""):
    info, _token, redirect = _page_auth(request)
    if redirect:
        return redirect

    keyword = (q or "").strip()
    reports = store.list_reports(info["code"])
    filtered = []
    for record in reports:
        day = (record.get("updated_at") or "")[:10]
        if keyword and keyword not in (record["title"] + record["content"]):
            continue
        if start and day < start:
            continue
        if end and day > end:
            continue
        filtered.append(record)

    return _page(
        info,
        request,
        "reports",
        "reports.html",
        {
            "reports": filtered,
            "total": len(reports),
            "q": keyword,
            "start": start,
            "end": end,
        },
    )


@app.get("/reports/{report_id}", response_class=HTMLResponse)
def report_detail(report_id: int, request: Request):
    info, _token, redirect = _page_auth(request)
    if redirect:
        return redirect
    record = store.get_report(report_id, info["code"])
    if not record:
        return RedirectResponse("/reports", status_code=303)

    versions = _load_versions(record)
    return _page(
        info,
        request,
        "reports",
        "report_detail.html",
        {
            "record": record,
            "content_html": _render_markdown(record["content"]),
            "versions": versions,
            "quick_actions": QUICK_ACTIONS,
            "can_refine": len(versions) - 1 < settings.max_refines,
        },
    )


@app.get("/reports/{report_id}/docx")
def report_docx(report_id: int, request: Request):
    info, _token, redirect = _page_auth(request)
    if redirect:
        return redirect
    record = store.get_report(report_id, info["code"])
    if not record:
        raise HTTPException(status_code=404, detail="报告不存在或已删除")

    title = _title_of(record)
    data = md_to_docx(ensure_title(record["content"], title), title)
    filename = f"{record['position'] or '汇报'}{record['report_type']}_{(record['updated_at'] or '')[:10]}.docx"
    headers = {
        "Content-Disposition": f"attachment; filename=\"report.docx\"; filename*=UTF-8''{quote(filename)}"
    }
    return StreamingResponse(
        BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers=headers,
    )


@app.post("/reports/{report_id}/delete")
def report_delete(report_id: int, request: Request):
    info, _token, redirect = _page_auth(request)
    if redirect:
        return redirect
    store.delete_report(report_id, info["code"])
    return RedirectResponse("/reports", status_code=303)


# ------------------------------------------------------------------ 旧的付费入口（全站免费后统一回写汇报页）
@app.get("/buy", response_class=HTMLResponse)
def buy_page():
    return RedirectResponse("/write", status_code=303)


@app.post("/api/orders")
async def api_create_order(request: Request):
    if settings.free_mode:
        raise HTTPException(status_code=400, detail="全站已免费，无需购买")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求格式错误")

    plan_id = str(body.get("plan_id") or "")
    channel = str(body.get("channel") or "alipay").strip().lower()
    if channel not in payments.CHANNELS:
        channel = "alipay"
    plan = next((p for p in PLANS if p["id"] == plan_id), None)
    if not plan:
        raise HTTPException(status_code=400, detail="请选择有效的套餐")

    order_no = store.create_order(
        plan["id"], plan["name"], plan["price"], plan["uses"], channel, ""
    )

    pay_url = ""
    if payments.gateway_ready():
        result = payments.create_payment(
            order_no, plan["name"], plan["price"], channel, f"{request.base_url}buy?order={order_no}"
        )
        pay_url = result.pay_url if result.ok else ""

    qr = ""
    return JSONResponse(
        {
            "order_no": order_no,
            "plan_name": plan["name"],
            "amount": yuan(plan["price"]),
            "uses": plan["uses"],
            "status": "pending",
            "channel": channel,
            "channel_label": payments.CHANNELS[channel],
            "qr_url": qr,
            "pay_url": pay_url,
            "auto_confirm": payments.gateway_ready(),
            "support_wechat": settings.support_wechat,
            "support_text": settings.support_text,
        }
    )


@app.get("/api/orders/{order_no}")
def api_get_order(order_no: str, request: Request):
    order = store.get_order((order_no or "").strip())
    if not order:
        raise HTTPException(status_code=404, detail="订单号不存在，请检查后重试")

    # 配置了支付网关时，主动查单，到账即自动发码（无需人工确认）
    if order["status"] != "paid" and payments.gateway_ready():
        if payments.check_paid(order["order_no"]):
            store.mark_order_paid(order["order_no"], "epay")
            order = store.get_order(order["order_no"]) or order

    paid = order["status"] == "paid" and bool(order["code"])
    channel = order.get("channel") or "alipay"
    qr = ""
    return {
        "order_no": order["order_no"],
        "plan_name": order["plan_name"],
        "amount": yuan(order["amount"]),
        "uses": order["uses"],
        "status": order["status"],
        "status_text": "已支付" if order["status"] == "paid" else "待确认到账",
        "created_at": order["created_at"],
        "channel": channel,
        "channel_label": payments.CHANNELS.get(channel, "扫码支付"),
        "qr_url": qr,
        "auto_confirm": payments.gateway_ready(),
        "claimed": (order.get("remark") or "").startswith("用户已点付款"),
        "code": order["code"] if paid else "",
        "activate_url": f"/activate?code={quote(order['code'])}" if paid else "",
    }


@app.post("/api/orders/{order_no}/claim")
def api_claim_order(order_no: str):
    """用户点「我已付款」：记录催单，管理后台可优先核对。"""
    order = store.get_order((order_no or "").strip())
    if not order:
        raise HTTPException(status_code=404, detail="订单号不存在，请检查后重试")
    if order["status"] == "paid" and order["code"]:
        return {"ok": True, "paid": True, "code": order["code"]}
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    conn = connection()
    with conn:
        conn.execute(
            "UPDATE orders SET remark = ? WHERE order_no = ?",
            (f"用户已点付款 {stamp}", order["order_no"]),
        )
    return {"ok": True, "paid": False, "claimed_at": stamp}


# ------------------------------------------------------------------ 推广位 / 广告位
def _safe_promo_url(url: str) -> bool:
    text = (url or "").strip().lower()
    return text.startswith("http://") or text.startswith("https://")


@app.get("/api/promo")
def api_promo(placement: str = "write"):
    """前端同意广告后拉取的推广位，最多 3 条，每次返回计一次曝光。"""
    items: list[dict] = []
    try:
        units = [
            unit
            for unit in store.list_promo((placement or "write").strip()[:20], only_active=True)
            if _safe_promo_url(unit.get("url") or "")
        ][:3]
        for unit in units:
            store.add_promo_impression(unit["id"])
            items.append(
                {
                    "id": unit["id"],
                    "title": unit.get("title") or "",
                    "description": unit.get("description") or "",
                    "url": unit.get("url") or "",
                    "label": unit.get("label") or "推广",
                }
            )
    except Exception:
        items = []
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@app.get("/go/{unit_id}")
def promo_go(unit_id: int):
    """推广位统一跳转出口：校验协议、记点击后 302。"""
    unit = store.get_promo(unit_id)
    if not unit or not unit.get("active"):
        raise HTTPException(status_code=404, detail="推广链接不存在")
    url = (unit.get("url") or "").strip()
    if not _safe_promo_url(url):
        raise HTTPException(status_code=404, detail="推广链接不存在")
    store.add_promo_click(unit_id, "link")
    return RedirectResponse(url, status_code=302)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request):
    info, _ = _session(request)
    return _page(info, request, "", "privacy.html")


# ------------------------------------------------------------------ 模板下载（全部免费，直接下载）
PRODUCT_DIR = ROOT_DIR / "private" / "products"


def _product_file(value: str) -> Path | None:
    """商品文件必须落在 private/products/ 里；找不到就 404，不回退到公开静态目录。"""
    name = (value or "").strip()
    if not name:
        return None
    path = Path(name)
    if not path.is_absolute():
        path = ROOT_DIR / name
    try:
        path = path.resolve()
    except OSError:
        return None
    base = PRODUCT_DIR.resolve()
    if base not in path.parents:
        return None
    return path if path.is_file() else None


def _product_or_404(slug: str) -> dict:
    product = store.get_product(slug)
    if not product or not product.get("active"):
        raise HTTPException(status_code=404, detail="模板不存在或已下架")
    return product


def _detail_blocks(detail: str) -> list[dict]:
    """把 detail 拆成模板好渲染的块：以「- 」或「· 」开头的行算列表项，其余算段落。"""
    blocks: list[dict] = []
    for raw in (detail or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("- ", "· ")):
            blocks.append({"type": "li", "text": line[2:].strip()})
        else:
            blocks.append({"type": "p", "text": line})
    return blocks


# 商品详情页文案：适合/不适合，按 slug 配置，未配置的走通用兜底
_PRODUCT_AUDIENCE = {
    "ai-prompt-pack": ("已经在用 AI 写汇报，只是缺好提示词的人", "完全不用 AI、只想直接抄范文的人"),
    "all-packs": ("周报、述职、AI 写作三件事都要用，想一次下齐的人", "只缺其中一份、平时只写周报的人"),
    "weekly-report-pack": ("每周都要交周报，想省下措辞和结构时间的人", "不写周报，或已有自己成熟模板的人"),
    "shuzhi-pack": ("近期要述职，需要结构和范文打底的人", "短期没有述职安排，只想随便看看的人"),
    "shuzhi-quantao": ("马上要述职或晋升答辩，PPT 和问答得一起准备的人", "离述职还早，只想先了解结构的人"),
}
_AUDIENCE_FALLBACK = ("想省下写汇报时间、需要一份现成结构的人", "完全不需要写汇报的人")


def _product_extras(product: dict) -> dict:
    slug = product.get("slug") or ""
    fit_for, not_for = _PRODUCT_AUDIENCE.get(slug, _AUDIENCE_FALLBACK)
    return {
        "detail_blocks": _detail_blocks(product.get("detail") or ""),
        "fit_for": fit_for,
        "not_for": not_for,
    }


@app.get("/store", response_class=HTMLResponse)
def store_page(request: Request):
    """模板下载：成品模板文件全部免费，直接下载，站内写作功能也不收费。"""
    info, _ = _session(request)
    try:
        products = store.list_products(only_active=True)
    except Exception:
        products = []
    return _page(info, request, "store", "store.html", {"products": products})


@app.get("/store/{slug}", response_class=HTMLResponse)
def store_item_page(request: Request, slug: str):
    info, _ = _session(request)
    product = store.get_product(slug)
    if not product or not product.get("active"):
        return _page(
            info,
            request,
            "store",
            "store_item.html",
            {"product": None, "slug": slug},
            status_code=404,
        )
    return _page(
        info,
        request,
        "store",
        "store_item.html",
        {
            "product": product,
            **_product_extras(product),
        },
    )


@app.post("/store/{slug}/claim")
def store_claim(request: Request, slug: str):
    """点「免费下载」记一次下载，然后 303 到文件下载地址。"""
    product = _product_or_404(slug)
    store.record_claim(
        product["id"],
        product["slug"],
        _client_ip(request),
        (request.headers.get("user-agent") or "")[:200],
    )
    return RedirectResponse(f"/store/{product['slug']}/download", status_code=303)


@app.get("/store/{slug}/download")
def store_download(slug: str):
    product = _product_or_404(slug)
    path = _product_file(product.get("file_path") or "")
    if path is None:
        raise HTTPException(status_code=404, detail="文件还没准备好，请稍后再试")
    suffix = path.suffix.lower()
    if suffix == ".md":
        filename = f"{product['title']}.md"
        media = "text/markdown; charset=utf-8"
    else:
        filename = f"{product['title']}.docx"
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    store.increment_download(product["id"])
    return FileResponse(
        path,
        media_type=media,
        headers={
            "Content-Disposition": f"attachment; filename=\"product{suffix}\"; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


# ------------------------------------------------------------------ 管理后台
@app.get(ADMIN_BASE, response_class=HTMLResponse)
def admin_page(request: Request, ok: str = "", err: str = ""):
    authed = _admin_authed(request)
    orders: list[dict] = []
    summary = {"pending": 0, "paid": 0, "pending_amount": 0, "paid_amount": 0}
    if authed:
        orders, summary = _orders_snapshot()
    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "request": request,
            "authed": authed,
            "orders": orders,
            "summary": summary,
            "ok": ok,
            "err": err,
            "site_url": settings.site_url,
            "admin_base": ADMIN_BASE,
        },
    )


@app.post(ADMIN_BASE + "/login")
def admin_login(request: Request, username: str = Form(""), password: str = Form("")):
    if username.strip() == settings.admin_user and password == settings.admin_password:
        ts = str(int(time.time()))
        token = f"{settings.admin_user}|{ts}|{_admin_sig(settings.admin_user, ts)}"
        response = RedirectResponse(ADMIN_BASE, status_code=303)
        response.set_cookie(
            ADMIN_COOKIE, token, max_age=ADMIN_MAX_AGE, httponly=True, samesite="lax", path="/"
        )
        # 一步登录：同时发一张固定测试账号的会话，进站即为无限额度，不用再激活一次
        if settings.test_code:
            user_token = "adm_" + _admin_sig(settings.admin_user, ts)[:24]
            if store.activate(settings.test_code, user_token).ok:
                response.set_cookie(
                    COOKIE_NAME,
                    user_token,
                    max_age=COOKIE_MAX_AGE,
                    httponly=True,
                    samesite="lax",
                    path="/",
                )
        return response
    return RedirectResponse(ADMIN_BASE + "?err=用户名或密码错误", status_code=303)


@app.get(ADMIN_BASE + "/logout")
def admin_logout():
    response = RedirectResponse(ADMIN_BASE, status_code=303)
    response.delete_cookie(ADMIN_COOKIE, path="/")
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.post(ADMIN_BASE + "/orders/{order_no}/confirm")
def admin_confirm(order_no: str, request: Request):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    ok, code, message = store.mark_order_paid(order_no, "manual")
    tip = f"已确认 {order_no}，兑换码 {code}" if ok else message
    return RedirectResponse(ADMIN_BASE + "?ok=" + quote(tip), status_code=303)


def _promo_units_for_admin() -> list[dict]:
    units = store.list_promo("", only_active=False)
    for unit in units:
        views = int(unit.get("impressions") or 0)
        hits = int(unit.get("clicks") or 0)
        unit["ctr"] = round(hits / views * 100, 1) if views else 0.0
    return units


def _admin_promo_redirect(tip: str, ok: bool = True) -> RedirectResponse:
    key = "ok" if ok else "err"
    return RedirectResponse(f"{ADMIN_BASE}/promo?{key}={quote(tip)}", status_code=303)


@app.get(ADMIN_BASE + "/promo", response_class=HTMLResponse)
def admin_promo_page(request: Request, ok: str = "", err: str = ""):
    authed = _admin_authed(request)
    return _page(
        None,
        request,
        "",
        "admin_promo.html",
        {
            "authed": authed,
            "units": _promo_units_for_admin() if authed else [],
            "placements": ["write", "report", "home"],
            "ok": ok,
            "err": err,
            "admin_base": ADMIN_BASE,
        },
    )


@app.post(ADMIN_BASE + "/promo/create")
def admin_promo_create(
    request: Request,
    title: str = Form(""),
    description: str = Form(""),
    url: str = Form(""),
    label: str = Form("推广"),
    placement: str = Form("write"),
    weight: str = Form("10"),
):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    if not (title or "").strip():
        return _admin_promo_redirect("标题不能为空", ok=False)
    if not _safe_promo_url(url):
        return _admin_promo_redirect("链接必须以 http:// 或 https:// 开头", ok=False)
    try:
        weight_value = max(1, min(int(weight or 10), 1000))
    except (TypeError, ValueError):
        weight_value = 10
    store.create_promo(
        title,
        description,
        url,
        label=label or "推广",
        placement=(placement or "write").strip(),
        weight=weight_value,
    )
    return _admin_promo_redirect(f"已新建推广位「{title.strip()[:20]}」")


@app.post(ADMIN_BASE + "/promo/{unit_id}/toggle")
def admin_promo_toggle(unit_id: int, request: Request):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    unit = store.get_promo(unit_id)
    if not unit:
        return _admin_promo_redirect("推广位不存在", ok=False)
    store.update_promo(unit_id, active=not bool(unit.get("active")))
    return _admin_promo_redirect(f"已{'启用' if not unit.get('active') else '停用'}「{unit.get('title') or ''}」")


@app.post(ADMIN_BASE + "/promo/{unit_id}/delete")
def admin_promo_delete(unit_id: int, request: Request):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    deleted = store.delete_promo(unit_id)
    return _admin_promo_redirect("已删除推广位" if deleted else "推广位不存在", ok=deleted)


def _admin_products_redirect(tip: str, ok: bool = True) -> RedirectResponse:
    key = "ok" if ok else "err"
    return RedirectResponse(f"{ADMIN_BASE}/products?{key}={quote(tip)}", status_code=303)


@app.get(ADMIN_BASE + "/products", response_class=HTMLResponse)
def admin_products_page(request: Request, ok: str = "", err: str = ""):
    authed = _admin_authed(request)
    products: list[dict] = []
    stats = {"claims": 0, "downloads": 0}
    if authed:
        try:
            products = store.list_products(only_active=False)
            stats = store.claim_stats()
        except Exception:
            products, stats = [], {"claims": 0, "downloads": 0}
    return _page(
        None,
        request,
        "",
        "admin_products.html",
        {
            "authed": authed,
            "products": products,
            "stats": stats,
            "ok": ok,
            "err": err,
            "admin_base": ADMIN_BASE,
        },
    )


@app.post(ADMIN_BASE + "/products/{pid}/toggle")
def admin_product_toggle(pid: int, request: Request):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    product = store.get_product_by_id(pid)
    if not product:
        return _admin_products_redirect("商品不存在", ok=False)
    active = not bool(product.get("active"))
    store.update_product(pid, active=active)
    return _admin_products_redirect(f"已{'上架' if active else '下架'}「{product.get('title') or ''}」")


# ------------------------------------------------------------------ 后台：注册用户
def _admin_users_snapshot(limit: int = 200) -> list[dict]:
    users = store.list_users(limit)
    for user in users:
        user["code"] = _account_code_of(user["id"])
        user["reports"] = store.count_user_reports(user["code"])
    return users


def _admin_users_redirect(tip: str = "", newpwd: str = "", ok: bool = True) -> RedirectResponse:
    parts: list[str] = []
    if newpwd:
        parts.append("newpwd=" + quote(newpwd))
    if tip:
        parts.append(("ok=" if ok else "err=") + quote(tip))
    url = ADMIN_BASE + "/users" + (("?" + "&".join(parts)) if parts else "")
    return RedirectResponse(url, status_code=303)


@app.get(ADMIN_BASE + "/users", response_class=HTMLResponse)
def admin_users_page(request: Request, newpwd: str = "", ok: str = "", err: str = ""):
    authed = _admin_authed(request)
    return _page(
        None,
        request,
        "",
        "admin_users.html",
        {
            "authed": authed,
            "users": _admin_users_snapshot() if authed else [],
            "newpwd": newpwd,
            "ok": ok,
            "err": err,
            "admin_base": ADMIN_BASE,
        },
    )


@app.post(ADMIN_BASE + "/users/{uid}/toggle")
def admin_user_toggle(uid: int, request: Request):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    user = store.get_user(uid)
    if not user:
        return _admin_users_redirect("用户不存在", ok=False)
    active = not bool(int(user["active"]))
    store.set_user_active(uid, active)
    return _admin_users_redirect(f"已{'启用' if active else '禁用'}「{user['username']}」")


@app.post(ADMIN_BASE + "/users/{uid}/reset")
def admin_user_reset(uid: int, request: Request):
    if not _admin_authed(request):
        return RedirectResponse(ADMIN_BASE, status_code=303)
    user = store.get_user(uid)
    if not user:
        return _admin_users_redirect("用户不存在", ok=False)
    newpwd = store.reset_user_password(uid)
    if not newpwd:
        return _admin_users_redirect("重置失败，请稍后再试", ok=False)
    return _admin_users_redirect(f"已重置「{user['username']}」的密码", newpwd=newpwd)



@app.api_route("/pay/notify", methods=["GET", "POST"])
async def pay_notify(request: Request):
    """易支付异步回调：验签 + 金额校验，通过后自动发码。"""
    if not payments.gateway_ready():
        return PlainTextResponse("fail", status_code=400)
    params = dict(request.query_params) if request.method == "GET" else dict(await request.form())
    order_no = str(params.get("out_trade_no") or "").strip()
    order = store.get_order(order_no)
    if not order:
        return PlainTextResponse("fail", status_code=404)
    if not payments.verify_sign(params):
        return PlainTextResponse("fail", status_code=400)
    if str(params.get("trade_status") or "") != "TRADE_SUCCESS":
        return PlainTextResponse("fail", status_code=400)
    try:
        paid_cents = round(float(params.get("money") or 0) * 100)
    except (TypeError, ValueError):
        return PlainTextResponse("fail", status_code=400)
    if paid_cents != int(order["amount"]):
        return PlainTextResponse("fail", status_code=400)

    store.mark_order_paid(order_no, "epay")
    return PlainTextResponse("success")


# ------------------------------------------------------------------ 营销页兜底
# 必须放在所有业务路由之后，保证 /write、/admin、/api 等不会被这里拦截。
@app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
def marketing_page(full_path: str):
    page = _marketing_file(full_path)
    if page is None:
        raise HTTPException(status_code=404, detail="页面不存在")
    headers = None
    if page.suffix in (".html", ".xml", ".txt"):
        # 页面与站点地图不缓存，避免 CDN 拿到旧版本
        headers = {"Cache-Control": "no-cache, max-age=0, must-revalidate"}
    return FileResponse(page, headers=headers)
