"""授权与计费：兑换码 + 次数扣减。本地 SQLite，云端 Postgres（设 DATABASE_URL 即切换）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import string
from dataclasses import dataclass
from datetime import datetime, timedelta

from .db import connection

SCHEMA = """
CREATE TABLE IF NOT EXISTS codes (
    code        TEXT PRIMARY KEY,
    total       INTEGER NOT NULL DEFAULT 10,
    used        INTEGER NOT NULL DEFAULT 0,
    note        TEXT    NOT NULL DEFAULT '',
    active      INTEGER NOT NULL DEFAULT 1,
    expires_at  TEXT,
    created_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    code        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    last_seen   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    code        TEXT,
    action      TEXT,
    detail      TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    order_no    TEXT PRIMARY KEY,
    code        TEXT,
    plan_id     TEXT NOT NULL,
    plan_name   TEXT NOT NULL,
    amount      INTEGER NOT NULL,
    uses        INTEGER NOT NULL,
    channel     TEXT NOT NULL DEFAULT 'alipay',
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL,
    paid_at     TEXT,
    remark      TEXT
);
CREATE TABLE IF NOT EXISTS reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    position    TEXT NOT NULL DEFAULT '',
    report_type TEXT NOT NULL DEFAULT '',
    period      TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL,
    versions    TEXT NOT NULL DEFAULT '[]',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    salt          TEXT    NOT NULL,
    created_at    TEXT    NOT NULL,
    last_login_at TEXT,
    active        INTEGER NOT NULL DEFAULT 1,
    note          TEXT    NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS trials (
    visitor     TEXT PRIMARY KEY,
    used        INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    last_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tenants (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    contact     TEXT NOT NULL DEFAULT '',
    price_cents INTEGER NOT NULL DEFAULT 5,
    note        TEXT NOT NULL DEFAULT '',
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant      TEXT NOT NULL,
    action      TEXT NOT NULL,
    cost_cents  INTEGER NOT NULL DEFAULT 0,
    ts          TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS promo_units (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL,
    label       TEXT NOT NULL DEFAULT '推广',
    placement   TEXT NOT NULL DEFAULT 'write',
    weight      INTEGER NOT NULL DEFAULT 10,
    active      INTEGER NOT NULL DEFAULT 1,
    impressions INTEGER NOT NULL DEFAULT 0,
    clicks      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS promo_clicks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id    INTEGER NOT NULL,
    placement  TEXT NOT NULL DEFAULT '',
    ts         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tip_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL DEFAULT 'view',
    ts         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT    NOT NULL UNIQUE,
    title       TEXT    NOT NULL,
    summary     TEXT    NOT NULL DEFAULT '',
    detail      TEXT    NOT NULL DEFAULT '',
    price_cents INTEGER NOT NULL DEFAULT 0,
    file_path   TEXT    NOT NULL DEFAULT '',
    downloads   INTEGER NOT NULL DEFAULT 0,
    claims      INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 1,
    sort        INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    slug       TEXT    NOT NULL,
    ip         TEXT    NOT NULL DEFAULT '',
    ua         TEXT    NOT NULL DEFAULT '',
    ts         TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tip_events_ts ON tip_events(ts);
CREATE INDEX IF NOT EXISTS idx_claims_product ON claims(product_id);
CREATE INDEX IF NOT EXISTS idx_sessions_code ON sessions(code);
CREATE INDEX IF NOT EXISTS idx_reports_code ON reports(code);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events(ts);
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
"""

_CODE_ALPHABET = string.ascii_uppercase + string.digits


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _remaining(total: int, used: int) -> int:
    """次数：total 为负数表示无限次（管理员账号），剩余统一用 -1 表示。"""
    total = int(total)
    used = int(used)
    return -1 if total < 0 else max(0, total - used)


def _conn():
    return connection()


_ready = False


def init_db() -> None:
    global _ready
    if _ready:
        return
    conn = _conn()
    schema = SCHEMA
    if conn.backend != "sqlite":
        schema = schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    with conn:
        conn.executescript(schema)
    _ready = True


def _normalize(code: str) -> str:
    return (code or "").strip().upper().replace(" ", "")


def _log(code: str | None, action: str, detail: str = "") -> None:
    try:
        with _conn() as conn:
            conn.execute(
                "INSERT INTO usage_log (ts, code, action, detail) VALUES (?,?,?,?)",
                (_now(), code, action, detail),
            )
    except Exception:
        pass


@dataclass
class CodeInfo:
    code: str
    total: int
    used: int
    remaining: int
    active: bool
    expires_at: str | None
    note: str
    created_at: str


def create_codes(
    count: int = 1,
    uses: int = 10,
    prefix: str = "RP",
    expires_days: int = 0,
    note: str = "",
) -> list[str]:
    """批量生成兑换码。"""
    count = max(1, min(int(count), 200))
    uses = int(uses)
    uses = -1 if uses < 0 else max(1, min(uses, 100000))
    prefix = (_normalize(prefix) or "RP")[:8]
    expires_at = None
    if expires_days and expires_days > 0:
        expires_at = (datetime.now() + timedelta(days=expires_days)).strftime("%Y-%m-%d %H:%M:%S")

    created: list[str] = []
    with _conn() as conn:
        for _ in range(count):
            for _try in range(20):
                suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
                code = f"{prefix}-{suffix}"
                exists = conn.execute("SELECT 1 FROM codes WHERE code = ?", (code,)).fetchone()
                if exists:
                    continue
                conn.execute(
                    "INSERT INTO codes (code, total, used, note, active, expires_at, created_at)"
                    " VALUES (?,?,?,?,1,?,?)",
                    (code, uses, 0, note, expires_at, _now()),
                )
                created.append(code)
                break
    _log(None, "create_codes", f"生成 {len(created)} 个，每个 {uses} 次")
    return created


def ensure_code(code: str, uses: int = -1, note: str = "") -> None:
    """确保某个兑换码存在（不存在则创建一条永久有效的码），已存在则直接返回。"""
    code = _normalize(code)
    if not code:
        return
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM codes WHERE code = ?", (code,)).fetchone():
            return
        conn.execute(
            "INSERT INTO codes (code, total, used, note, active, expires_at, created_at)"
            " VALUES (?,?,?,?,1,?,?)",
            (code, int(uses), 0, note or "免费模式", None, _now()),
        )


def _code_row(conn, code: str) -> dict | None:
    return conn.execute("SELECT * FROM codes WHERE code = ?", (_normalize(code),)).fetchone()


def _is_expired(row) -> bool:
    if not row["expires_at"]:
        return False
    try:
        return datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S") < datetime.now()
    except ValueError:
        return False


@dataclass
class ActivateResult:
    ok: bool
    message: str
    remaining: int = 0
    token: str = ""


def activate(raw_code: str, token: str) -> ActivateResult:
    """用兑换码激活当前会话，返回会话 token。"""
    code = _normalize(raw_code)
    if not code:
        return ActivateResult(False, "请输入兑换码")

    with _conn() as conn:
        row = _code_row(conn, code)
        if not row:
            return ActivateResult(False, "兑换码不存在，请核对后重试")
        if not row["active"]:
            return ActivateResult(False, "该兑换码已被停用，请联系客服")
        if _is_expired(row):
            return ActivateResult(False, "该兑换码已过期，请联系客服续费")
        remaining = _remaining(row["total"], row["used"])
        if remaining == 0:
            return ActivateResult(False, "该兑换码次数已用完，请联系客服续费")

        if not token:
            token = secrets.token_urlsafe(18)
        conn.execute(
            "INSERT INTO sessions (token, code, created_at, last_seen) VALUES (?,?,?,?)"
            " ON CONFLICT(token) DO UPDATE SET code = excluded.code, last_seen = excluded.last_seen",
            (token, code, _now(), _now()),
        )
    _log(code, "activate")
    return ActivateResult(True, "激活成功", remaining, token)


def session_info(token: str | None) -> dict | None:
    """返回会话信息：code / remaining / total / used / expires_at。无效 token 返回 None。"""
    if not token:
        return None
    with _conn() as conn:
        row = conn.execute(
            "SELECT s.code AS code, s.created_at AS created_at, c.total AS total, c.used AS used,"
            " c.active AS active, c.expires_at AS expires_at"
            " FROM sessions s JOIN codes c ON c.code = s.code WHERE s.token = ?",
            (token,),
        ).fetchone()
        if not row:
            return None
        if not row["active"] or _is_expired(row):
            return None
        conn.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (_now(), token))
    remaining = _remaining(row["total"], row["used"])
    return {
        "code": row["code"],
        "total": int(row["total"]),
        "used": int(row["used"]),
        "remaining": remaining,
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
    }


def remaining_of(token: str | None) -> int:
    info = session_info(token)
    return info["remaining"] if info else 0


def consume(token: str) -> tuple[bool, int]:
    """扣减 1 次。返回 (是否成功, 剩余次数)。"""
    info = session_info(token)
    if not info or info["remaining"] == 0:
        return False, 0
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE codes SET used = used + 1"
            " WHERE code = ? AND active = 1 AND (total < 0 OR total - used > 0)",
            (info["code"],),
        )
        if cur.rowcount == 0:
            return False, 0
        conn.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (_now(), token))
    _log(info["code"], "generate")
    left = -1 if info["remaining"] < 0 else info["remaining"] - 1
    return True, left


def trial_left(visitor: str, limit: int) -> int:
    """免费试用剩余次数（按浏览器访客标识计）。"""
    if not visitor or limit <= 0:
        return 0
    with _conn() as conn:
        row = conn.execute("SELECT used FROM trials WHERE visitor = ?", (visitor,)).fetchone()
    used = int(row["used"]) if row else 0
    return max(0, limit - used)


def consume_trial(visitor: str, limit: int) -> tuple[bool, int]:
    """消耗 1 次免费试用。返回 (是否成功, 剩余试用次数)。"""
    if not visitor or limit <= 0:
        return False, 0
    with _conn() as conn:
        row = conn.execute("SELECT used FROM trials WHERE visitor = ?", (visitor,)).fetchone()
        used = int(row["used"]) if row else 0
        if used >= limit:
            return False, 0
        if row:
            conn.execute(
                "UPDATE trials SET used = used + 1, last_at = ? WHERE visitor = ?",
                (_now(), visitor),
            )
        else:
            conn.execute(
                "INSERT INTO trials (visitor, used, created_at, last_at) VALUES (?,?,?,?)",
                (visitor, 1, _now(), _now()),
            )
    _log(None, "trial", f"访客 {visitor[:8]} 试用 1 次")
    return True, max(0, limit - used - 1)


def log_event(token: str | None, action: str, detail: str = "") -> None:
    info = session_info(token)
    _log(info["code"] if info else None, action, detail)


def code_detail(raw_code: str) -> CodeInfo | None:
    with _conn() as conn:
        row = _code_row(conn, raw_code)
    if not row:
        return None
    return CodeInfo(
        code=row["code"],
        total=int(row["total"]),
        used=int(row["used"]),
        remaining=_remaining(row["total"], row["used"]),
        active=bool(row["active"]),
        expires_at=row["expires_at"],
        note=row["note"],
        created_at=row["created_at"],
    )


def list_codes(keyword: str = "", limit: int = 300) -> list[CodeInfo]:
    kw = f"%{_normalize(keyword)}%"
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM codes WHERE code LIKE ? OR note LIKE ? ORDER BY created_at DESC LIMIT ?",
            (kw, f"%{keyword.strip()}%", limit),
        ).fetchall()
    return [
        CodeInfo(
            code=r["code"],
            total=int(r["total"]),
            used=int(r["used"]),
            remaining=_remaining(r["total"], r["used"]),
            active=bool(r["active"]),
            expires_at=r["expires_at"],
            note=r["note"],
            created_at=r["created_at"],
        )
        for r in rows
    ]


def set_code_active(raw_code: str, active: bool) -> bool:
    with _conn() as conn:
        cur = conn.execute("UPDATE codes SET active = ? WHERE code = ?", (1 if active else 0, _normalize(raw_code)))
    _log(_normalize(raw_code), "enable" if active else "disable")
    return cur.rowcount > 0


def add_uses(raw_code: str, delta: int) -> bool:
    if delta == 0:
        return False
    code = _normalize(raw_code)
    with _conn() as conn:
        row = conn.execute("SELECT total, used FROM codes WHERE code = ?", (code,)).fetchone()
        if not row:
            return False
        total = max(int(row["total"]) + int(delta), int(row["used"]))
        conn.execute("UPDATE codes SET total = ? WHERE code = ?", (total, code))
    _log(code, "add_uses", str(delta))
    return True


def admin_stats() -> dict:
    with _conn() as conn:
        codes = conn.execute("SELECT COUNT(*) c, SUM(total) t, SUM(used) u FROM codes").fetchone()
        users = conn.execute("SELECT COUNT(DISTINCT code) c FROM sessions").fetchone()
        today = datetime.now().strftime("%Y-%m-%d")
        today_gen = conn.execute(
            "SELECT COUNT(*) c FROM usage_log WHERE action = 'generate' AND ts LIKE ?", (f"{today}%",)
        ).fetchone()
    return {
        "codes": int(codes["c"] or 0),
        "total_uses": int(codes["t"] or 0),
        "used_uses": int(codes["u"] or 0),
        "users": int(users["c"] or 0),
        "today": int(today_gen["c"] or 0),
    }


def recent_logs(limit: int = 30) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, code, action, detail FROM usage_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ 订单（充值）
def _new_order_no() -> str:
    return datetime.now().strftime("%Y%m%d%H%M%S") + str(secrets.randbelow(9000) + 1000)


def create_order(
    plan_id: str, plan_name: str, amount_cents: int, uses: int, channel: str = "alipay", remark: str = ""
) -> str:
    order_no = _new_order_no()
    with _conn() as conn:
        conn.execute(
            "INSERT INTO orders (order_no, plan_id, plan_name, amount, uses, channel, status, created_at, remark)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                order_no,
                plan_id,
                plan_name,
                int(amount_cents),
                int(uses),
                channel,
                "pending",
                _now(),
                remark,
            ),
        )
    _log(None, "create_order", f"{order_no} {plan_name} {amount_cents}")
    return order_no


def get_order(order_no: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_no = ?", (order_no,)).fetchone()
    return dict(row) if row else None


def mark_order_paid(order_no: str, remark: str = "auto") -> tuple[bool, str, str]:
    """订单支付成功后发放兑换码。返回 (成功, 兑换码, 提示)。幂等：已发过码直接返回原码。"""
    order = get_order(order_no)
    if not order:
        return False, "", "订单不存在"
    if order["status"] == "paid" and order["code"]:
        return True, order["code"], "订单已支付"

    code = create_codes(1, int(order["uses"]), "RP", 0, f"订单{order_no}")[0]
    with _conn() as conn:
        conn.execute(
            "UPDATE orders SET status = 'paid', code = ?, paid_at = ?, remark = ? WHERE order_no = ?",
            (code, _now(), remark, order_no),
        )
    _log(code, "order_paid", order_no)
    return True, code, "支付成功，兑换码已发放"


def order_stats() -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    with _conn() as conn:
        total = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM orders WHERE status = 'paid'"
        ).fetchone()
        today_row = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM orders WHERE status = 'paid' AND paid_at LIKE ?",
            (f"{today}%",),
        ).fetchone()
        pending = conn.execute("SELECT COUNT(*) c FROM orders WHERE status = 'pending'").fetchone()
    return {
        "paid_count": int(total["c"] or 0),
        "revenue": int(total["s"] or 0),
        "today_count": int(today_row["c"] or 0),
        "today_revenue": int(today_row["s"] or 0),
        "pending": int(pending["c"] or 0),
    }


def list_orders(keyword: str = "", limit: int = 200) -> list[dict]:
    with _conn() as conn:
        if keyword.strip():
            rows = conn.execute(
                "SELECT * FROM orders WHERE order_no LIKE ? OR code LIKE ? ORDER BY created_at DESC LIMIT ?",
                (f"%{keyword.strip()}%", f"%{keyword.strip()}%", limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ 云端报告（多端同步）
def save_report(
    code: str,
    *,
    title: str,
    position: str,
    report_type: str,
    period: str,
    content: str,
    versions: list[dict],
    report_id: int | None = None,
) -> int:
    payload = json.dumps(versions, ensure_ascii=False)
    with _conn() as conn:
        if report_id:
            row = conn.execute("SELECT code FROM reports WHERE id = ?", (report_id,)).fetchone()
            if row and row["code"] == code:
                conn.execute(
                    "UPDATE reports SET title=?, position=?, report_type=?, period=?, content=?, versions=?,"
                    " updated_at=? WHERE id=?",
                    (title, position, report_type, period, content, payload, _now(), report_id),
                )
                return report_id
        return conn.insert(
            "INSERT INTO reports (code, title, position, report_type, period, content, versions, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (code, title, position, report_type, period, content, payload, _now(), _now()),
        )


def list_reports(code: str, limit: int = 60) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, title, position, report_type, period, content, created_at, updated_at"
            " FROM reports WHERE code = ? ORDER BY updated_at DESC LIMIT ?",
            (code, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def latest_report(code: str, report_type: str) -> dict | None:
    """取该账号最近一份同类型报告，用于衔接上一期计划。"""
    with _conn() as conn:
        row = conn.execute(
            "SELECT id, title, report_type, period, content, created_at FROM reports"
            " WHERE code = ? AND report_type = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (code, report_type),
        ).fetchone()
    return dict(row) if row else None


def reports_between(code: str, start: str, end: str, exclude_type: str = "") -> list[dict]:
    """按日期区间取报告（含起止日），用于一键汇总月报/季报。"""
    sql = (
        "SELECT id, title, position, report_type, period, content, created_at FROM reports"
        " WHERE code = ? AND substr(created_at, 1, 10) BETWEEN ? AND ?"
    )
    args: list = [code, start, end]
    if exclude_type:
        sql += " AND report_type != ?"
        args.append(exclude_type)
    sql += " ORDER BY created_at ASC"
    with _conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def get_report(report_id: int, code: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM reports WHERE id = ? AND code = ?", (report_id, code)
        ).fetchone()
    return dict(row) if row else None


def delete_report(report_id: int, code: str) -> bool:
    with _conn() as conn:
        cur = conn.execute("DELETE FROM reports WHERE id = ? AND code = ?", (report_id, code))
    return cur.rowcount > 0


# ------------------------------------------------------------------ 账号（用户名 + 密码）
# 一个账号就是一个永久无限次的兑换码 U-<id>，报告仍然按 code 归属，
# 所以登录后沿用既有 reports / list_reports 逻辑即可跨设备同步。
_USERNAME_RE = re.compile(r"^[a-z0-9_]{3,20}$")
_PBKDF2_ROUNDS = 120000
_RESET_ALPHABET = string.ascii_letters + string.digits


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    """返回 (hash_hex, salt_hex)。盐不传则随机生成，只存哈希不存明文。"""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ROUNDS
    )
    return digest.hex(), salt


def _norm_username(username: str) -> str:
    return (username or "").strip().lower()


def get_user(uid: int) -> dict | None:
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return None
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return dict(row) if row else None


def get_user_by_name(username: str) -> dict | None:
    name = _norm_username(username)
    if not name:
        return None
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (name,)).fetchone()
    return dict(row) if row else None


def create_user(username: str, password: str) -> tuple[bool, str, dict | None]:
    """注册账号。返回 (是否成功, 提示文案, 用户信息)；用户名统一小写存储。"""
    name = _norm_username(username)
    if not _USERNAME_RE.match(name):
        return False, "用户名需 3-20 位，只能用字母、数字和下划线", None
    if len(password or "") < 6:
        return False, "密码至少 6 位", None
    if get_user_by_name(name):
        return False, "该用户名已被注册，换一个再试", None
    pwd_hash, salt = hash_password(password)
    try:
        with _conn() as conn:
            uid = conn.insert(
                "INSERT INTO users (username, password_hash, salt, created_at, last_login_at, active, note)"
                " VALUES (?,?,?,?,?,1,'')",
                (name, pwd_hash, salt, _now(), None),
            )
    except Exception:
        # 并发注册同名时唯一约束兜底
        if get_user_by_name(name):
            return False, "该用户名已被注册，换一个再试", None
        raise
    _log(None, "register", name)
    return True, "注册成功", get_user(uid)


def verify_user(username: str, password: str) -> dict | None:
    """校验账号密码，通过则更新最近登录时间；被禁用的账号一律不通过。"""
    name = _norm_username(username)
    if not name or not password:
        return None
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (name,)).fetchone()
    if not row or not int(row["active"]):
        return None
    calc, _salt = hash_password(password, row["salt"])
    if not hmac.compare_digest(calc, row["password_hash"]):
        return None
    now = _now()
    with _conn() as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, int(row["id"])))
    _log(None, "login", name)
    user = dict(row)
    user["last_login_at"] = now
    return user


def list_users(limit: int = 200) -> list[dict]:
    """后台用户列表：不返回密码哈希与盐。"""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, username, created_at, last_login_at, active, note FROM users"
            " ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def set_user_active(uid: int, active: bool) -> bool:
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE users SET active = ? WHERE id = ?", (1 if active else 0, int(uid))
        )
    _log(None, "user_enable" if active else "user_disable", str(uid))
    return cur.rowcount > 0


def reset_user_password(uid: int) -> str:
    """重置为 8 位随机密码，返回明文一次供后台展示；用户不存在返回空串。"""
    if not get_user(uid):
        return ""
    password = "".join(secrets.choice(_RESET_ALPHABET) for _ in range(8))
    pwd_hash, salt = hash_password(password)
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?", (pwd_hash, salt, int(uid))
        )
    _log(None, "reset_password", str(uid))
    return password


def count_user_reports(code: str) -> int:
    with _conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM reports WHERE code = ?", (code,)).fetchone()
    return int((row or {}).get("c") or 0)


def migrate_reports(from_code: str, to_code: str) -> int:
    """把某个 code 下的报告整体改挂到另一个 code（注册时并入新账号），返回迁移条数。"""
    src = (from_code or "").strip()
    dst = (to_code or "").strip()
    if not src or not dst or src == dst:
        return 0
    with _conn() as conn:
        cur = conn.execute("UPDATE reports SET code = ? WHERE code = ?", (dst, src))
        moved = int(cur.rowcount or 0)
    if moved:
        _log(dst, "migrate_reports", f"{src} -> {dst}，共 {moved} 份")
    return moved


# ------------------------------------------------------------------ 渠道与用量（内部账单，C 端不展示）
def _tenant_id(raw: str) -> str:
    """渠道 ID 规范化：小写，只留字母数字和 -_，最长 32 字符。"""
    keep = "".join(c for c in (raw or "").strip().lower() if c.isascii() and (c.isalnum() or c in "-_"))
    return keep[:32]


def upsert_tenant(
    tenant_id: str, name: str, contact: str = "", price_cents: int = 5, note: str = ""
) -> str:
    """新建或更新渠道，返回规范化后的渠道 ID（无效 ID 返回空串）。"""
    tid = _tenant_id(tenant_id)
    if not tid:
        return ""
    name = (name or "").strip()[:60] or tid
    contact = (contact or "").strip()[:80]
    note = (note or "").strip()[:200]
    try:
        price = max(0, int(price_cents))
    except (TypeError, ValueError):
        price = 5
    with _conn() as conn:
        row = conn.execute("SELECT 1 FROM tenants WHERE id = ?", (tid,)).fetchone()
        if row:
            conn.execute(
                "UPDATE tenants SET name = ?, contact = ?, price_cents = ?, note = ? WHERE id = ?",
                (name, contact, price, note, tid),
            )
        else:
            conn.execute(
                "INSERT INTO tenants (id, name, contact, price_cents, note, active, created_at)"
                " VALUES (?,?,?,?,?,1,?)",
                (tid, name, contact, price, note, _now()),
            )
    return tid


def get_tenant(tenant_id: str) -> dict | None:
    tid = _tenant_id(tenant_id)
    if not tid:
        return None
    with _conn() as conn:
        row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tid,)).fetchone()
    return dict(row) if row else None


def list_tenants() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM tenants ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def set_tenant_active(tenant_id: str, active: bool) -> bool:
    tid = _tenant_id(tenant_id)
    if not tid:
        return False
    with _conn() as conn:
        cur = conn.execute("UPDATE tenants SET active = ? WHERE id = ?", (1 if active else 0, tid))
    return cur.rowcount > 0


def record_usage(tenant: str, action: str, cost_cents: int = 0) -> None:
    """记一条用量事件（成功生成报告后调用）。"""
    tid = _tenant_id(tenant) or "direct"
    try:
        cost = max(0, int(cost_cents))
    except (TypeError, ValueError):
        cost = 0
    with _conn() as conn:
        conn.execute(
            "INSERT INTO usage_events (tenant, action, cost_cents, ts) VALUES (?,?,?,?)",
            (tid, (action or "generate")[:32], cost, _now()),
        )


def _month_bounds(month: str) -> tuple[str, str, str]:
    """把 "2026-12" 解析成 (月份, 起始时刻, 结束时刻)，按 ts 区间过滤，避免 LIKE 通配符。"""
    text = (month or "").strip()
    try:
        start = datetime.strptime(text, "%Y-%m")
    except ValueError:
        now = datetime.now()
        start = datetime(now.year, now.month, 1)
    year, mon = start.year, start.month
    nxt = datetime(year + 1, 1, 1) if mon == 12 else datetime(year, mon + 1, 1)
    return (
        f"{year:04d}-{mon:02d}",
        start.strftime("%Y-%m-%d %H:%M:%S"),
        nxt.strftime("%Y-%m-%d %H:%M:%S"),
    )


def billing_rows(month: str) -> list[dict]:
    """按月按渠道聚合：tenant / name / uses / amount_cents。未知渠道 name 用渠道 ID 兜底。"""
    _label, start, end = _month_bounds(month)
    with _conn() as conn:
        rows = conn.execute(
            "SELECT tenant AS tenant, COUNT(*) AS uses, COALESCE(SUM(cost_cents), 0) AS amount_cents"
            " FROM usage_events WHERE ts >= ? AND ts < ? GROUP BY tenant",
            (start, end),
        ).fetchall()
        tenants = conn.execute("SELECT id, name FROM tenants").fetchall()
    names = {r["id"]: r["name"] for r in tenants}
    result = [
        {
            "tenant": r["tenant"],
            "name": names.get(r["tenant"]) or r["tenant"],
            "uses": int(r["uses"] or 0),
            "amount_cents": int(r["amount_cents"] or 0),
        }
        for r in rows
    ]
    result.sort(key=lambda x: (-x["amount_cents"], -x["uses"], x["tenant"]))
    return result


def recent_usage(limit: int = 20) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, tenant, action, cost_cents, ts FROM usage_events ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ 广告位 / 场景化推广位
_PROMO_FIELDS = ("title", "description", "url", "label", "placement", "weight", "active")


def list_promo(placement: str = "", only_active: bool = True) -> list[dict]:
    sql = "SELECT * FROM promo_units"
    args: list = []
    where = []
    if placement:
        where.append("placement = ?")
        args.append(placement)
    if only_active:
        where.append("active = 1")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY weight DESC, id DESC"
    with _conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def get_promo(unit_id: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM promo_units WHERE id = ?", (int(unit_id),)).fetchone()
    return dict(row) if row else None


def create_promo(
    title: str,
    description: str,
    url: str,
    label: str = "推广",
    placement: str = "write",
    weight: int = 10,
) -> int:
    with _conn() as conn:
        return conn.insert(
            "INSERT INTO promo_units (title, description, url, label, placement, weight, active,"
            " impressions, clicks, created_at) VALUES (?,?,?,?,?,?,1,0,0,?)",
            (
                (title or "").strip()[:80],
                (description or "").strip()[:200],
                (url or "").strip()[:500],
                (label or "推广").strip()[:20],
                (placement or "write").strip()[:20],
                int(weight),
                _now(),
            ),
        )


def update_promo(unit_id: int, **fields) -> bool:
    sets: list[str] = []
    args: list = []
    for key, value in fields.items():
        if key not in _PROMO_FIELDS:
            continue
        if key == "active":
            value = 1 if value else 0
        elif key == "weight":
            value = int(value)
        else:
            value = str(value or "").strip()
        sets.append(f"{key} = ?")
        args.append(value)
    if not sets:
        return False
    args.append(int(unit_id))
    with _conn() as conn:
        cur = conn.execute(f"UPDATE promo_units SET {', '.join(sets)} WHERE id = ?", args)
    return cur.rowcount > 0


def delete_promo(unit_id: int) -> bool:
    with _conn() as conn:
        cur = conn.execute("DELETE FROM promo_units WHERE id = ?", (int(unit_id),))
        conn.execute("DELETE FROM promo_clicks WHERE unit_id = ?", (int(unit_id),))
    return cur.rowcount > 0


def add_promo_impression(unit_id: int) -> None:
    try:
        with _conn() as conn:
            conn.execute("UPDATE promo_units SET impressions = impressions + 1 WHERE id = ?", (int(unit_id),))
    except Exception:
        pass


def add_promo_click(unit_id: int, placement: str = "") -> None:
    try:
        with _conn() as conn:
            conn.execute("UPDATE promo_units SET clicks = clicks + 1 WHERE id = ?", (int(unit_id),))
            conn.execute(
                "INSERT INTO promo_clicks (unit_id, placement, ts) VALUES (?,?,?)",
                (int(unit_id), (placement or "")[:20], _now()),
            )
    except Exception:
        pass


def record_tip_view(kind: str = "view") -> None:
    try:
        with _conn() as conn:
            conn.execute("INSERT INTO tip_events (kind, ts) VALUES (?,?)", ((kind or "view")[:20], _now()))
    except Exception:
        pass


def tip_stats() -> dict:
    """赞赏页访问量、今日访问量与收款码展开次数，用于后台看效果。"""
    today = datetime.now().strftime("%Y-%m-%d")
    with _conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM tip_events WHERE kind = 'view'").fetchone()
        today_row = conn.execute(
            "SELECT COUNT(*) AS c FROM tip_events WHERE kind = 'view' AND ts LIKE ?", (today + "%",)
        ).fetchone()
        reveal = conn.execute(
            "SELECT COUNT(*) AS c FROM tip_events WHERE kind LIKE ?", ("reveal_%",)
        ).fetchone()
    return {
        "total": int((total or {}).get("c") or 0),
        "today": int((today_row or {}).get("c") or 0),
        "reveal": int((reveal or {}).get("c") or 0),
    }


# ------------------------------------------------------------------ 模板商店（虚拟商品，信任制自助领取）
_PRODUCT_FIELDS = ("slug", "title", "summary", "detail", "price_cents", "file_path", "active", "sort")


def list_products(only_active: bool = True) -> list[dict]:
    sql = "SELECT * FROM products"
    if only_active:
        sql += " WHERE active = 1"
    sql += " ORDER BY sort DESC, id DESC"
    with _conn() as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows]


def get_product(slug: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE slug = ?", ((slug or "").strip(),)).fetchone()
    return dict(row) if row else None


def get_product_by_id(pid: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (int(pid),)).fetchone()
    return dict(row) if row else None


def create_product(
    slug: str,
    title: str,
    summary: str = "",
    detail: str = "",
    price_cents: int = 0,
    file_path: str = "",
    active: bool = True,
    sort: int = 0,
) -> int:
    with _conn() as conn:
        return conn.insert(
            "INSERT INTO products (slug, title, summary, detail, price_cents, file_path,"
            " downloads, claims, active, sort, created_at) VALUES (?,?,?,?,?,?,0,0,?,?,?)",
            (
                (slug or "").strip()[:80],
                (title or "").strip()[:120],
                (summary or "").strip()[:200],
                (detail or "").strip()[:2000],
                int(price_cents),
                (file_path or "").strip()[:300],
                1 if active else 0,
                int(sort),
                _now(),
            ),
        )


def update_product(pid: int, **fields) -> bool:
    sets: list[str] = []
    args: list = []
    for key, value in fields.items():
        if key not in _PRODUCT_FIELDS:
            continue
        if key == "active":
            value = 1 if value else 0
        elif key in ("price_cents", "sort"):
            value = int(value)
        else:
            value = str(value or "").strip()
        sets.append(f"{key} = ?")
        args.append(value)
    if not sets:
        return False
    args.append(int(pid))
    with _conn() as conn:
        cur = conn.execute(f"UPDATE products SET {', '.join(sets)} WHERE id = ?", args)
    return cur.rowcount > 0


def record_claim(product_id: int, slug: str, ip: str, ua: str) -> None:
    """记一次领取：写入流水并把商品上的领取数 +1。"""
    with _conn() as conn:
        conn.execute(
            "INSERT INTO claims (product_id, slug, ip, ua, ts) VALUES (?,?,?,?,?)",
            (int(product_id), (slug or "").strip()[:80], (ip or "")[:60], (ua or "")[:200], _now()),
        )
        conn.execute("UPDATE products SET claims = claims + 1 WHERE id = ?", (int(product_id),))


def increment_download(pid: int) -> None:
    try:
        with _conn() as conn:
            conn.execute("UPDATE products SET downloads = downloads + 1 WHERE id = ?", (int(pid),))
    except Exception:
        pass


def claim_stats() -> dict:
    """模板商店整体数据：领取与下载总量。"""
    with _conn() as conn:
        claims = conn.execute("SELECT COUNT(*) AS c FROM claims").fetchone()
        downloads = conn.execute("SELECT COALESCE(SUM(downloads), 0) AS c FROM products").fetchone()
    return {
        "claims": int((claims or {}).get("c") or 0),
        "downloads": int((downloads or {}).get("c") or 0),
    }


# 内置模板商品：file_path 都在 private/products/ 下，不走公开静态目录
# 排序思路：低价引流（AI 提示词）→ 组合包提客单 → 常规单件 → 高价单件赚利润
SEED_PRODUCTS = (
    {
        "slug": "ai-prompt-pack",
        "title": "AI 写作提示词包",
        "summary": "周报、月报、总结、汇报口播、会议纪要各 2 条提示词，复制即用。",
        "detail": "包含：周报提示词 2 条（碎片整理型、无素材型）。\n"
        "包含：月报提示词 2 条（多份周报汇总型、目标对照型）。\n"
        "包含：总结提示词 2 条（阶段总结型、复盘总结型）。\n"
        "包含：汇报口播提示词 2 条（3 分钟汇报、一页纸汇报）。\n"
        "包含：会议纪要提示词 2 条（讨论型会议、决策型会议）。\n"
        "包含：占位符填写说明、迭代修改技巧与隐私注意事项。\n"
        "格式：Word（.docx），可直接编辑。",
        "price_cents": 690,
        "file_path": "private/products/ai-prompt-pack.docx",
        "sort": 50,
    },
    {
        "slug": "all-packs",
        "title": "全部模板合集",
        "summary": "三份模板合成一份，还多一段「怎么用」的顺序说明，省得来回翻三个文件。",
        "detail": "- 周报模板包核心内容：四模块骨架、4 个岗位关注点、开头结尾句式库、量化改法、提交前自查清单\n"
        "- 述职报告模板包核心内容：述职结构、成绩/问题/规划写法、3 个方向范文片段、追问应答\n"
        "- AI 写作提示词包核心内容：周报、月报、总结、口播、纪要各 2 条提示词，可直接复制\n"
        "- 新增「怎么用这份文件」：三份内容的使用顺序、常见卡点与应对句式\n"
        "- 格式：Word（.docx），下载后可直接编辑",
        "price_cents": 1990,
        "file_path": "private/products/all-packs.docx",
        "sort": 40,
    },
    {
        "slug": "weekly-report-pack",
        "title": "周报模板包",
        "summary": "通用周报骨架 + 技术/产品/运营/销售 4 个岗位模板，照着填就能交。",
        "detail": "包含：通用周报模板一份（结论先行 + 进展 + 数据 + 风险 + 下期计划）。\n"
        "包含：技术岗、产品岗、运营岗、销售岗 4 份岗位模板，各自带常用句式和关注点。\n"
        "包含：周报开头结尾句式库，忙得没时间想措辞时直接抄。\n"
        "包含：量化成果写法与提交前自查清单，把「做了什么」改成「做成了什么」。\n"
        "格式：Word（.docx），可直接编辑。",
        "price_cents": 990,
        "file_path": "private/products/weekly-report-pack.docx",
        "sort": 30,
    },
    {
        "slug": "shuzhi-pack",
        "title": "述职报告模板包",
        "summary": "述职结构 + 成绩/问题/规划写法 + 3 个完整范文片段 + 常见追问应答。",
        "detail": "包含：述职报告完整结构（一页结论 + 四段主体 + 收尾表态）。\n"
        "包含：成绩、问题、下阶段规划三块的写法与句式，避免自夸或自贬。\n"
        "包含：技术、产品运营、管理 3 个方向的完整范文片段，可直接替换事实。\n"
        "包含：评委常见追问与应答思路，以及述职前自查清单。\n"
        "格式：Word（.docx），可直接编辑。",
        "price_cents": 1290,
        "file_path": "private/products/shuzhi-pack.docx",
        "sort": 20,
    },
    {
        "slug": "shuzhi-quantao",
        "title": "述职答辩全套",
        "summary": "述职报告骨架 + 12 页 PPT 大纲 + 20 个答辩问答 + 数据表述模板，四合一，两小时能交稿。",
        "detail": "- 述职报告骨架：一页结论 + 四段主体 + 收尾表态，附段落写作要点与字数控制\n"
        "- 一段完整范文：技术岗年度述职全文，可直接替换成自己的事实\n"
        "- 述职 PPT 12 页大纲：每页标题 + 要点，照着排就能用\n"
        "- 晋升答辩 20 个高频问题与答法：Q/A 形式，每题给应答思路\n"
        "- 数据表述模板：把「完成了项目」写成带数字的成绩，含四类改法与提交前自查清单\n"
        "- 格式：Word（.docx），下载后可直接编辑",
        "price_cents": 3900,
        "file_path": "private/products/shuzhi-quantao.docx",
        "sort": 10,
    },
)


def seed_products() -> None:
    """写入内置模板商品：按 slug 幂等，可重复调用。

    已存在的商品只同步排序，不覆盖价格——后台改过的价格重启后必须保留。
    """
    for item in SEED_PRODUCTS:
        row = get_product(item["slug"])
        if row:
            update_product(row["id"], sort=item["sort"])
            continue
        create_product(**item)



