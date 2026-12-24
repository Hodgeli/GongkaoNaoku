#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""考公间隔重复系统 - 零依赖后端 (Python 标准库)
启动:  python server.py    然后浏览器打开 http://127.0.0.1:8300
"""
import os, re, sys, json, gzip, shutil, sqlite3, datetime, mimetypes, urllib.parse, threading, email.utils, hashlib, secrets, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fsrs
import insights
import migrate_v2

# ---------- 多用户（纯本地身份标识，最多 3 个账号） ----------
DEFAULT_UID = "u1"
MAX_USERS = 3

# ---------- 注册开关 ----------
# 默认关闭自助注册：想用的人发邮件申请，由管理员手动开号。
# 需要临时放开时，启动加环境变量 KAOGONG_ALLOW_REGISTER=1 即可，不用改代码。
ALLOW_SELF_REGISTER = (os.environ.get("KAOGONG_ALLOW_REGISTER") or "0").strip().lower() in ("1", "true", "yes", "on")
REGISTER_CONTACT = (os.environ.get("KAOGONG_REGISTER_CONTACT") or "").strip()
if REGISTER_CONTACT:
    REGISTER_CLOSED_MSG = "本站已关闭自助注册。需要使用本系统，请发邮件至 %s 申请开通账号。" % REGISTER_CONTACT
else:
    REGISTER_CLOSED_MSG = "本站已关闭自助注册。需要使用本系统，请联系管理员开通账号。"

# ---------- 游客模式开关 ----------
# 默认关闭游客（匿名）登录：只允许管理员开好号的账号登录。
# 需要临时放开时，启动加 KAOGONG_ALLOW_GUEST=1。
ALLOW_GUEST = (os.environ.get("KAOGONG_ALLOW_GUEST") or "0").strip().lower() in ("1", "true", "yes", "on")
if REGISTER_CONTACT:
    GUEST_CLOSED_MSG = "本站已关闭游客模式，请使用账号登录。没有账号请发邮件至 %s 申请开通。" % REGISTER_CONTACT
else:
    GUEST_CLOSED_MSG = "本站已关闭游客模式，请使用账号登录。没有账号请联系管理员开通。"

VAULT_ROOT = os.environ.get("KAOGONG_VAULT") or os.path.abspath(os.path.join(HERE, "..", "kaogongzhentizhengliu-main"))
DB_PATH = os.path.join(HERE, "kaogong.db")          # 题库（只读，ATTACH 为 qdb）
USERS_DB_PATH = os.path.join(HERE, "users.db")      # 用户库（主连接：账号/学习记录，首次启动自动生成）
# 图片优先读本目录内的自包含副本（WebP），没有再回退到原题库
_LOCAL_IMG = os.path.join(HERE, "90-图片")
IMG_ROOT = _LOCAL_IMG if os.path.isdir(_LOCAL_IMG) else os.path.join(VAULT_ROOT, "90-图片")
STATIC = os.path.join(HERE, "static")
OPS_DIR = os.path.join(HERE, "ops")          # 运营面板静态页（与用户端完全分离）
PORT = int(os.environ.get("PORT") or os.environ.get("KAOGONG_PORT") or "8300")
HOST = os.environ.get("KAOGONG_HOST") or "0.0.0.0"   # 默认保持兼容；经隧道/反代部署时设 127.0.0.1
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/manifest+json", ".webmanifest")   # PWA 清单

_Q_TOTAL = None               # 题库总题数缓存
_LOCK = threading.RLock()      # 进程内写串行：绝不让两条连接同时写 users.db
_conn_local = threading.local()  # 当前请求借到的那条连接

def _new_conn():
    # timeout / busy_timeout 都放到 30s：外部（备份、sqlite3 命令行、另一实例）短暂占锁时
    # 宁可等一等，也不要把 "database is locked" 直接甩给用户
    c = sqlite3.connect(USERS_DB_PATH, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    # ATTACH 必须在事务外（此刻刚 connect，无未决事务）；不支持参数绑定，' 需双写转义
    c.execute("ATTACH DATABASE '%s' AS qdb" % DB_PATH.replace("'", "''"))
    return c

class _Conn:
    """一条连接的生命周期：借出 → 用 → 关掉。
    用一条新建、用完即关，换来两件事：线程之间绝不共用同一条 SQLite 连接
    （之前所有线程共用一条，交叉提交/读未提交事务正是 locked 的放大器），
    且任何异常都不会把半截事务留在进程里把库锁死。"""
    def __enter__(self):
        self._c = _new_conn()
        _conn_local.c = self._c   # 临时借用也挂到线程上：db() 后续取用不会拿到已关闭的连接
        return self._c
    def __exit__(self, et, ev, tb):
        c, self._c = self._c, None
        if c is None:
            return False
        try:
            if c.in_transaction:
                c.rollback()
        finally:
            c.close()
        if getattr(_conn_local, "c", None) is c:
            _conn_local.c = None
        return False

def db():
    """主连接 = 用户库 users.db；题库 kaogong.db 以别名 qdb ATTACH 进来。
    题库表一律写 qdb.questions 等带前缀引用；跨库 JOIN/事务由 SQLite 主日志保证。"""
    t = getattr(_conn_local, "c", None)
    if t is None:   # 未显式借用（启动校验等）→ 临时一条，语句级自动提交
        with _Conn() as c:
            return c
    return t

def borrow():
    """一个请求内复用同一条连接（含事务）。"""
    ctx = _Conn()
    _conn_local.c = ctx.__enter__()
    return ctx

def unborrow():
    c = getattr(_conn_local, "c", None)
    if c is not None:
        _conn_local.c = None
        try:
            if c.in_transaction:
                c.rollback()
        finally:
            c.close()

def today():
    return datetime.date.today().isoformat()

def now():
    return datetime.datetime.now().isoformat(timespec="seconds")

# 「到期复习」唯一口径：/api/stats 的计数、due_by_module、/api/next?mode=review 的抽题
# 必须用同一套条件，否则会出现「总览说今日待复习 N 道、点进复习到期却是空的」。
# 注意：这个池**不允许**再叠加 exclude（近期已练去重）——复习题本来就是练过的题。
DUE_REVIEW_WHERE = "s.status!='new' AND s.due IS NOT NULL AND s.due<=?"

# ---------- 行测真实卷面：模块顺序与分值 ----------
# 顺序：国考/多数省考的卷面就是「政治理论(2025 起新增) → 常识 → 言语 → 数量 → 判断 → 资料」。
# 模考按这个顺序排题，而不是随机打散 —— 真实考试里「第 91 题起全是资料分析」本身就是
# 一种体力分配策略，随机打散反而练不出来。
MODULE_ORDER = ["政治理论", "常识判断", "言语理解与表达",
                "数量关系", "判断推理", "资料分析"]

# 每题分值权重：官方从不公布行测分值，这是市面上最通行的一套估分口径
# （常识 0.5 / 言语 0.8 / 数量 1.0 / 判断 0.8 / 资料 1.0）。
# 交卷时按 Σ权重 归一到 100 分，所以模块构成不同也还是百分制。
MODULE_WEIGHT = {"政治理论": 0.5, "常识判断": 0.5,
                 "言语理解与表达": 0.8, "数量关系": 1.0,
                 "判断推理": 0.8, "资料分析": 1.0}
DEFAULT_WEIGHT = 0.8


def module_rank(m):
    """模块在卷面上的序号；不认识的模块排到最后，不抛异常。"""
    try:
        return MODULE_ORDER.index(m)
    except ValueError:
        return len(MODULE_ORDER)


def module_weight(m):
    return MODULE_WEIGHT.get(m, DEFAULT_WEIGHT)


def exam_order_key(row):
    """卷面排序键：先模块顺序，再按 id（同模块内保持题库原始先后）。"""
    return (module_rank(row["module"]), row["id"])


def score_exam(items, mode="weight"):
    """算卷面分。items: [{module, correct}]。

    weight（默认）：按模块每题权重加权，归一到 100 —— 这才接近真实估分，
                    否则「资料分析 1 题」和「常识 1 题」同分，会系统性高估。
    even：每题等分，纯正确率。
    """
    if not items:
        return 0.0
    if mode == "even":
        return round(sum(1 for x in items if x["correct"]) / len(items) * 100, 1)
    total_w = sum(module_weight(x["module"]) for x in items)
    got_w = sum(module_weight(x["module"]) for x in items if x["correct"])
    return round(got_w / total_w * 100, 1) if total_w else 0.0


_APP_VER = {"v": None, "sig": None}

def app_ver():
    """前端资源版本号：由 static/app.js + style.css 的指纹自动生成。

    以前版本号是 index.html 里手写的字符串，代码改了忘改版本号时，浏览器（尤其手机）
    会按 max-age=30天 一直用旧脚本，出现「电脑正常、手机异常」。现在这两个文件一有改动
    URL 就自动变化，任何设备都必须回源取新脚本。
    """
    files = ("app.js", "style.css")
    try:
        sig = "|".join(
            "%s:%x:%x" % (n, st.st_size, int(st.st_mtime))
            for n, st in ((n, os.stat(os.path.join(STATIC, n))) for n in files)
        )
    except Exception:
        return _APP_VER["v"] or "0"
    if _APP_VER["sig"] == sig and _APP_VER["v"]:
        return _APP_VER["v"]
    v = hashlib.sha1(sig.encode()).hexdigest()[:10]
    _APP_VER.update(v=v, sig=sig)
    return v

def q_one(sql, args=()):
    r = db().execute(sql, args).fetchone()
    return dict(r) if r else None

def _int(v, d):
    """query 参数安全取整：非数字/空 → 默认值（防 ?size=abc 直接 500）"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return d

def q_all(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]

class Unauthorized(Exception):
    """未登录 / token 失效。由 do_GET / do_POST 统一捕获并返回 401。"""


def auth_uid(token):
    """由 token 反查账号 id；无效或缺失返回 None。
    注意：绝不采信客户端传来的 u= 参数，避免越权访问他人数据。"""
    tok = (token or "").strip()
    if not tok:
        return None
    r = q_one("SELECT id FROM users WHERE token=? AND IFNULL(token,'')<>''", (tok,))
    return r["id"] if r else None


def need_uid(token):
    """解析 token → 账号 id；失败抛 Unauthorized（上层转 401）。"""
    uid = auth_uid(token)
    if not uid:
        raise Unauthorized()
    return uid


def ensure_user(uid):
    """确保账号存在；不存在则按默认名创建。返回用户行。"""
    r = q_one("SELECT * FROM users WHERE id=?", (uid,))
    if not r:
        db().execute("INSERT INTO users(id,name,created) VALUES(?,?,?)",
                     (uid, "用户" + uid[-1], now()))
        db().commit()
        r = q_one("SELECT * FROM users WHERE id=?", (uid,))
    return r


def init_user_srs(uid):
    """新账号初始化。
    只建账号行、不预铺 2.7 万行空白进度：以前注册要写满全库题量，
    在 180 万行的 users.db 上要一两秒且长时间占写锁 —— 既慢又是 locked 的温床。
    现在进度按需生成：取题时 auto_create=1 会给抽到的题建行，
    统计「新题剩余」用总数减已学，不再依赖预铺行。"""
    return 0


def ensure_srs_rows(uid, qids):
    """给指定题补齐空白进度行（已存在的跳过）。抽题/看详情时按需调用，
    一条语句完成、耗时毫秒级，取代过去注册时一次性铺 2.7 万行。"""
    qids = [q for q in (qids or []) if q]
    if not qids:
        return
    vals = ",".join("(?,?,?)" for _ in qids)
    args = []
    for q in qids:
        args += [q, uid, "new"]
    with _LOCK:
        try:
            db().execute("INSERT OR IGNORE INTO srs(qid,user_id,status) VALUES " + vals, args)
            db().commit()
        except Exception:
            db().rollback()
            raise


def learned_qids(uid):
    """该账号已接触过的 qid 集合（有进度行即算）。"""
    return {r["qid"] for r in q_all("SELECT qid FROM srs WHERE user_id=?", (uid,))}


def daily_used(uid):
    """今日已消耗的「新题 / 复习」额度。

    新题口径：今天评分、且评分前该题 status='new'（reviews.prev_json 里的快照）。
    不能用 interval_before=0 判断 —— 被「忘记」过的复习题 interval 也是 0，
    那样会把复习误算成新题，白白吃掉新题额度。
    复习口径：今天评分总次数 - 新题数（同一题当天多次复习按次计，与 Anki 一致）。
    """
    r = q_one("""SELECT COUNT(*) n_all,
                        SUM(CASE WHEN json_extract(prev_json,'$.status')='new' THEN 1 ELSE 0 END) n_new
                 FROM reviews WHERE user_id=? AND ts LIKE ?""", (uid, today() + "%"))
    n_all = (r or {}).get("n_all") or 0
    n_new = (r or {}).get("n_new") or 0
    return {"new": n_new, "review": max(0, n_all - n_new)}


def daily_quota(uid, kind):
    """返回 (今日已用, 上限)。上限 <=0 表示不限量。上限按账号隔离。"""
    used = daily_used(uid).get(kind, 0)
    key = "daily_new" if kind == "new" else "daily_review"
    cap = _int(get_user_setting(uid, key, "0"), 0)
    return used, cap


def q_total():
    """题库总题数（进程内缓存，题库是只读的）。"""
    global _Q_TOTAL
    if _Q_TOTAL is None:
        _Q_TOTAL = q_one("SELECT COUNT(*) n FROM qdb.questions")["n"]
    return _Q_TOTAL


# ============ 云端账号：密码哈希 / token 鉴权 ============
def pw_hash(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 200000)
    return f"{salt.hex()}$200000${dk.hex()}"


def pw_verify(pw, stored):
    try:
        salt_hex, it, hash_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt_hex), int(it))
        return secrets.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def new_token():
    return secrets.token_hex(24)


def cloud_uid(token):
    """由 token 反查云端账号 id（即用户名）；无效返回 None。"""
    if not token:
        return None
    r = q_one("SELECT id FROM cloud_accounts WHERE token=?", (token,))
    return r["id"] if r else None


# ============ 数据导出 / 导入（同步载体，支持本地与云端两套命名空间） ============
def _read_ns(prefix, uid_col, uid):
    """从指定命名空间（本地 srs / 云端 cloud_srs）读取某账号的全量业务数据。
    uid_col 为该命名空间的账号列名（本地为 user_id，云端为 uid）。"""
    return {
        "srs": q_all(f"""SELECT qid,status,ease,interval,repetitions,lapses,due,last_review,
                                correct,wrong,wb_status,wb_streak,last_choice,step,
                                stability,difficulty,is_correct
                         FROM {prefix}srs WHERE {uid_col}=?""", (uid,)),
        "reviews": q_all(f"""SELECT id,qid,grade,ts,interval_before,interval_after,ease,timeout,is_correct
                           FROM {prefix}reviews WHERE {uid_col}=?""", (uid,)),
        "notes": q_all(f"SELECT qid,text,updated FROM {prefix}notes WHERE {uid_col}=?", (uid,)),
        "favorites": q_all(f"SELECT qid,added FROM {prefix}favorites WHERE {uid_col}=?", (uid,)),
        "doubt_status": q_all(f"SELECT qid,status,note,updated FROM {prefix}doubt_status WHERE {uid_col}=?", (uid,)),
        "exam_history": q_all(f"SELECT id,title,total,correct,score,duration,ts FROM {prefix}exam_history WHERE {uid_col}=?", (uid,)),
    }


def _write_ns(prefix, uid_col, uid, data):
    """把全量业务数据覆盖写入指定命名空间。全量覆盖（个人单用户、最后写入优先）。"""
    if not isinstance(data, dict):
        return
    with _LOCK:
        # 一次性长事务（原来逐表 commit，中途失败会留下半截数据）
        # srs：保留 qid 维度，按账号覆盖
        db().execute(f"DELETE FROM {prefix}srs WHERE {uid_col}=?", (uid,))
        for r in (data.get("srs") or []):
            db().execute(f"""INSERT OR REPLACE INTO {prefix}srs
                (qid,{uid_col},status,ease,interval,repetitions,lapses,due,last_review,
                 correct,wrong,wb_status,wb_streak,last_choice,step,stability,difficulty,is_correct)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (r["qid"], uid, r.get("status", "new"), r.get("ease", 2.5), r.get("interval", 0),
                 r.get("repetitions", 0), r.get("lapses", 0), r.get("due"), r.get("last_review"),
                 r.get("correct", 0), r.get("wrong", 0), r.get("wb_status", "active"),
                 r.get("wb_streak", 0), r.get("last_choice"), r.get("step", 0),
                 r.get("stability"), r.get("difficulty"), r.get("is_correct")))
        db().execute(f"DELETE FROM {prefix}reviews WHERE {uid_col}=?", (uid,))
        for r in (data.get("reviews") or []):
            db().execute(f"""INSERT OR REPLACE INTO {prefix}reviews
                (id,qid,{uid_col},grade,ts,interval_before,interval_after,ease,timeout,is_correct)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (r.get("id"), r.get("qid"), uid, r.get("grade"), r.get("ts"),
                 r.get("interval_before"), r.get("interval_after"), r.get("ease"),
                 r.get("timeout", 0), r.get("is_correct")))
        db().execute(f"DELETE FROM {prefix}notes WHERE {uid_col}=?", (uid,))
        for r in (data.get("notes") or []):
            db().execute(f"INSERT OR REPLACE INTO {prefix}notes(qid,{uid_col},text,updated) VALUES(?,?,?,?)",
                         (r["qid"], uid, r.get("text"), r.get("updated")))
        db().execute(f"DELETE FROM {prefix}favorites WHERE {uid_col}=?", (uid,))
        for r in (data.get("favorites") or []):
            db().execute(f"INSERT OR REPLACE INTO {prefix}favorites(qid,{uid_col},added) VALUES(?,?,?)",
                         (r["qid"], uid, r.get("added")))
        db().execute(f"DELETE FROM {prefix}doubt_status WHERE {uid_col}=?", (uid,))
        for r in (data.get("doubt_status") or []):
            db().execute(f"INSERT OR REPLACE INTO {prefix}doubt_status(qid,{uid_col},status,note,updated) VALUES(?,?,?,?,?)",
                         (r["qid"], uid, r.get("status"), r.get("note"), r.get("updated")))
        db().execute(f"DELETE FROM {prefix}exam_history WHERE {uid_col}=?", (uid,))
        for r in (data.get("exam_history") or []):
            db().execute(f"""INSERT OR REPLACE INTO {prefix}exam_history
                (id,title,total,correct,score,duration,ts,{uid_col}) VALUES(?,?,?,?,?,?,?,?)""",
                (r.get("id"), r.get("title"), r.get("total"), r.get("correct"),
                 r.get("score"), r.get("duration"), r.get("ts"), uid))
        db().commit()


def export_data(uid):
    """导出本地某账号（u1..u3）的全部学习数据。"""
    return _read_ns("", "user_id", uid)


def import_data(uid, data):
    """用 data 覆盖本地某账号的全部学习数据。"""
    _write_ns("", "user_id", uid, data)


def export_cloud(uid):
    """导出云端某账号的全部学习数据。"""
    return _read_ns("cloud_", "uid", uid)


def import_cloud(uid, data):
    """用 data 覆盖云端某账号的全部学习数据。"""
    _write_ns("cloud_", "uid", uid, data)


# ---------- 拆库迁移：旧版混合 kaogong.db → 纯题库 + users.db（一次性，幂等） ----------
USER_TABLES = ("users", "srs", "reviews", "notes", "favorites", "doubt_status", "settings",
               "exam_history", "exam_progress", "exam_submissions",
               "cloud_accounts", "cloud_meta", "cloud_srs", "cloud_reviews",
               "cloud_notes", "cloud_favorites", "cloud_doubt_status", "cloud_exam_history")


def ensure_split():
    """首次以拆库版启动时自动迁移：把 kaogong.db 里的用户表搬到 users.db。
    单事务跨 ATTACH 库（SQLite 主日志保证原子），失败整体回滚；迁移后主库 VACUUM 收缩。
    不开 WAL——跨库原子性依赖回滚日志的 super-journal。"""
    if os.path.exists(USERS_DB_PATH):
        return  # 已拆分，幂等返回
    src = sqlite3.connect(DB_PATH, timeout=30)
    have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    src.close()
    if "users" not in have:
        return  # 纯题库 + 全新用户 → ensure_tables 自建空用户库即可
    bak = DB_PATH + ".bak-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(DB_PATH, bak)
    print(f"[split] 备份原库 → {bak}")
    dst = sqlite3.connect(USERS_DB_PATH, timeout=30)
    dst.isolation_level = None  # 手动事务
    dst.execute("ATTACH DATABASE '%s' AS old" % DB_PATH.replace("'", "''"))
    try:
        dst.execute("BEGIN")
        for t in USER_TABLES:
            row = dst.execute("SELECT sql FROM old.sqlite_master WHERE type='table' AND name=?",
                              (t,)).fetchone()
            if not row:
                continue
            dst.execute(row[0])  # 原样 DDL 建入 users.db
            cols = ",".join(r[1] for r in dst.execute(f"PRAGMA old.table_info({t})"))
            dst.execute(f"INSERT INTO main.{t}({cols}) SELECT {cols} FROM old.{t}")
            n = dst.execute("SELECT changes()").fetchone()[0]
            print(f"[split] {t}: {n} 行")
        ph = ",".join("?" * len(USER_TABLES))
        for (sql,) in dst.execute("SELECT sql FROM old.sqlite_master WHERE type='index' "
                                  f"AND sql IS NOT NULL AND tbl_name IN ({ph})", USER_TABLES):
            dst.execute(sql)
        for t in USER_TABLES:
            dst.execute(f"DROP TABLE old.{t}")
        dst.execute("COMMIT")
    except Exception as e:
        dst.execute("ROLLBACK")
        dst.close()
        print(f"[split] 迁移失败已回滚（原库与 users.db 均未破坏）: {e}")
        sys.exit(1)
    dst.execute("DETACH DATABASE old")
    dst.close()
    v = sqlite3.connect(DB_PATH, timeout=30)
    v.execute("VACUUM")  # 事务外收缩主库
    v.close()
    print("[split] 题库/用户库拆分完成：kaogong.db(纯题库) + users.db")


def _warm():
    """启动预热：把首页要用的统计和整份 qid 列表先读一遍，让 OS 页缓存兜住冷读。"""
    try:
        q_all("SELECT qid FROM qdb.questions")
        q_all("SELECT module, COUNT(*) n FROM qdb.questions GROUP BY module")
    except Exception as e:
        print("[WARN] 预热失败（不影响服务）:", e)


def ensure_tables():
    migrate_v2.ensure(db())   # v2：多用户隔离 / 错题本字段 / 超时标记（幂等；含缺表兜底）
    db().executescript("""
    CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, name TEXT, created TEXT);
    CREATE TABLE IF NOT EXISTS notes(
        qid TEXT PRIMARY KEY, text TEXT, updated TEXT);
    CREATE TABLE IF NOT EXISTS favorites(
        qid TEXT PRIMARY KEY, added TEXT);
    CREATE TABLE IF NOT EXISTS doubt_status(
        qid TEXT PRIMARY KEY, status TEXT, note TEXT, updated TEXT);
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS exam_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT, total INT, correct INT, score REAL, duration INT, ts TEXT);
    -- 断点续考：一张卷只留一行，交卷/放弃即删（payload 是 JSON，见 api_exam_save）
    CREATE TABLE IF NOT EXISTS exam_progress(
        user_id TEXT PRIMARY KEY, payload TEXT, updated TEXT);
    -- 模考交卷幂等：同一用户同一 exam_key 只判分/写库一次，重复提交直接返回原结果
    CREATE TABLE IF NOT EXISTS exam_submissions(
        exam_key TEXT NOT NULL, user_id TEXT NOT NULL, result TEXT NOT NULL, ts TEXT,
        PRIMARY KEY(user_id, exam_key));
    """)
    for k, v in (("daily_goal", "20"), ("daily_new", "20"), ("daily_review", "200")):
        if not q_one("SELECT value FROM settings WHERE key=?", (k,)):
            db().execute("INSERT INTO settings(key,value) VALUES(?,?)", (k, v))
    db().commit()
    # 游客(匿名)账号标记：anon=1 表示免注册账号，退出时一并清除数据
    try:
        db().execute("ALTER TABLE users ADD COLUMN anon INTEGER DEFAULT 0")
        db().commit()
    except Exception:
        pass
    # 评分撤销：reviews 记录评分前的 srs 快照（老库补列，幂等）
    try:
        db().execute("ALTER TABLE reviews ADD COLUMN prev_json TEXT")
        db().commit()
    except Exception:
        pass
    # 模考成绩单：paper 记整卷来源，blueprint 记计分口径与模块构成，
    # detail 记当时的答题卡快照（历史记录可以回看「第 37 题我选了什么」）。
    # 必须放在 executescript 之后 —— 建表语句里的 exam_history 是老结构，后面再补新列。
    for ddl in ("ALTER TABLE exam_history ADD COLUMN paper TEXT",
                "ALTER TABLE exam_history ADD COLUMN blueprint TEXT",
                "ALTER TABLE exam_history ADD COLUMN detail TEXT"):
        try:
            db().execute(ddl)
            db().commit()
        except Exception:
            pass
    # 学习步：记录当前停在第几个学习步（1 分钟 / 10 分钟），老库补列幂等。
    # 学习步必须持久化，否则刷新页面就丢「这题还在 10 分钟档」的状态。
    try:
        db().execute("ALTER TABLE srs ADD COLUMN step INTEGER DEFAULT 0")
        db().commit()
    except Exception:
        pass
    # FSRS-5 记忆状态：稳定性 S（记住多久）与难度 D（这题对你多难）。
    # 老卡没有这两列，首次评分时按「间隔即稳定性」反推（见 fsrs.grade_state），
    # 所以不需要一次性批量迁移。
    for ddl in ("ALTER TABLE srs ADD COLUMN stability REAL",
                "ALTER TABLE srs ADD COLUMN difficulty REAL",
                "ALTER TABLE srs ADD COLUMN is_correct INTEGER"):
        try:
            db().execute(ddl)
            db().commit()
        except Exception:
            pass
    # is_correct：选项是否等于答案（客观口径）。与 correct/wrong（自评口径）并存，
    # 只用于统计「自评说记住了、其实选错了」的偏差，不参与错题本判定。
    try:
        db().execute("ALTER TABLE reviews ADD COLUMN is_correct INTEGER")
        db().commit()
    except Exception:
        pass
    # 每日额度统计要按「今天」扫 reviews；date(ts) 用不上索引，改用 ts LIKE 前缀匹配
    try:
        db().execute("CREATE INDEX IF NOT EXISTS idx_reviews_user_ts ON reviews(user_id, ts)")
        db().commit()
    except Exception:
        pass
    # ---------- 云端账号体系（与本地纯昵称账号并存，互不影响） ----------
    db().executescript("""
    CREATE TABLE IF NOT EXISTS cloud_accounts(
        id TEXT PRIMARY KEY, username TEXT UNIQUE,
        pw_hash TEXT, token TEXT, created TEXT);
    CREATE TABLE IF NOT EXISTS cloud_meta(uid TEXT PRIMARY KEY, last_sync TEXT);
    CREATE TABLE IF NOT EXISTS cloud_srs(
        qid TEXT NOT NULL, uid TEXT NOT NULL,
        status TEXT DEFAULT 'new', ease REAL DEFAULT 2.5,
        interval INTEGER DEFAULT 0, repetitions INTEGER DEFAULT 0,
        lapses INTEGER DEFAULT 0, due TEXT, last_review TEXT,
        correct INTEGER DEFAULT 0, wrong INTEGER DEFAULT 0,
        wb_status TEXT DEFAULT 'active', wb_streak INTEGER DEFAULT 0,
        last_choice TEXT, step INTEGER DEFAULT 0,
        stability REAL, difficulty REAL, is_correct INTEGER, PRIMARY KEY(qid, uid));
    CREATE TABLE IF NOT EXISTS cloud_reviews(
        id INTEGER PRIMARY KEY AUTOINCREMENT, qid TEXT, uid TEXT NOT NULL,
        grade INT, ts TEXT, interval_before INT, interval_after INT, ease REAL,
        timeout INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS cloud_notes(
        qid TEXT NOT NULL, uid TEXT NOT NULL, text TEXT, updated TEXT,
        PRIMARY KEY(qid, uid));
    CREATE TABLE IF NOT EXISTS cloud_favorites(
        qid TEXT NOT NULL, uid TEXT NOT NULL, added TEXT, PRIMARY KEY(qid, uid));
    CREATE TABLE IF NOT EXISTS cloud_doubt_status(
        qid TEXT NOT NULL, uid TEXT NOT NULL, status TEXT, note TEXT, updated TEXT,
        PRIMARY KEY(qid, uid));
    CREATE TABLE IF NOT EXISTS cloud_exam_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, total INT, correct INT,
        score REAL, duration INT, ts TEXT, uid TEXT);
    CREATE INDEX IF NOT EXISTS idx_cloud_srs ON cloud_srs(uid);
    CREATE INDEX IF NOT EXISTS idx_cloud_rev ON cloud_reviews(uid);
    """)
    # 老库补列：cloud_srs 必须在上面的建表语句之后补，否则首次启动时表还不存在
    for ddl in ("ALTER TABLE cloud_srs ADD COLUMN step INTEGER DEFAULT 0",
                "ALTER TABLE cloud_srs ADD COLUMN stability REAL",
                "ALTER TABLE cloud_srs ADD COLUMN difficulty REAL",
                "ALTER TABLE cloud_srs ADD COLUMN is_correct INTEGER",
                "ALTER TABLE cloud_reviews ADD COLUMN is_correct INTEGER"):
        try:
            db().execute(ddl)
            db().commit()
        except Exception:
            pass

def get_setting(key, default=None):
    r = q_one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def get_user_setting(uid, key, default=None):
    """按账号隔离的设置：优先 `<key>:<uid>`，没有则回退旧的全局键 `<key>`。

    老版本把 daily_goal / daily_new / daily_review / fsrs_retention / fsrs_w
    全存在全局 key 里，多账号会互相覆盖。改成按 uid 存之后，老库里的全局值
    仍作为默认值生效（平滑迁移，不丢现有配置），用户一改就写到自己的键上。
    """
    r = q_one("SELECT value FROM settings WHERE key=?", (key + ":" + uid,))
    if r is not None:
        return r["value"]
    r = q_one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_user_setting(uid, key, value):
    db().execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                 (key + ":" + uid, str(value)))


def user_fsrs(uid):
    """按账号取 FSRS 参数与目标保持率，返回 (w 或 None, retention)。

    读 `<key>:<uid>` → 旧全局键 → 官方默认。w 缺失或损坏时返回 None（调用方用 DEFAULT_W）。
    评分落库与 /api/fsrs 都走这里，保证「设置页看到的」和「排程实际用的」是同一套。
    """
    w = None
    wj = get_user_setting(uid, "fsrs_w")
    if wj:
        try:
            v = tuple(float(x) for x in json.loads(wj))
            if len(v) >= 19:
                w = v
        except (TypeError, ValueError):
            w = None
    ret = fsrs.REQUEST_RETENTION
    rv = get_user_setting(uid, "fsrs_retention")
    if rv:
        try:
            f = float(rv)
            if 0.70 <= f <= 0.97:
                ret = f
        except (TypeError, ValueError):
            pass
    return w, ret

def resolve_qid(qid_int):
    r = q_one("SELECT qid FROM qdb.questions WHERE id=?", (qid_int,))
    return r["qid"] if r else None


# 模考交卷幂等键：前端生成的 UUID v4（大小写都收）
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# 练习阶段对题干/材料做答案剧透清洗，避免直接泄露正确选项字母
_ANS_LEAK_PATTERNS = [
    # 负向断言(?!\s*项)：避免误伤题干设问，如"正确答案为D项的题目有多少道？"
    re.compile(r"正确答案[是为：: ]*[A-F](?!\s*项)"),
    re.compile(r"本题(的)?答案[是为：: ]*[A-F]"),
    re.compile(r"答案选[是为：: ]*[A-F]"),
    re.compile(r"应选[择：: ]*[A-F]"),
    re.compile(r"应当?选[择：: ]*[A-F]"),
    re.compile(r"因此?选[是为：: ]*[A-F]"),
    re.compile(r"故(而)?选[是为：: ]*[A-F]"),
]


def mask_answer_leak(text):
    """把题干/材料里直接点出正确选项的句式替换为占位，避免练习时剧透。
    仅作用于做题阶段(reveal=False)；作答后看解析(reveal=True)保留原文。"""
    if not text:
        return text
    for p in _ANS_LEAK_PATTERNS:
        text = p.sub("【答案已隐藏】", text)
    return text


# ---- 整块泄露剥离：材料里混入的「疑点/官方解析」备注会直接写出"答案X" ----
# Obsidian callout 块：'> [!warning] 标题' 及其后续连续的 '>' 行
_LEAK_CALLOUT = re.compile(r"^[ \t]*>[^\n]*(?:\n[ \t]*>[^\n]*)*", re.M)
# HTML 引用块
_LEAK_BLOCKQUOTE = re.compile(r"<blockquote\b[\s\S]*?</blockquote>", re.I)
# 行内强解析信号（用于兜底清理不带 callout 标记的裸解析段落）
_LEAK_LINE = re.compile(
    r"(官方解析|疑点|待人工复核|人工复核"
    r"|不影响\s*(正确)?答案|不影响结论|不影响本题"
    r"|与答案\s*[：:]?\s*[A-F]|答案\s*[：:]?\s*[A-F]\s*(无误|一致|不受影响)"
    r"|以\s*[A-F]\s*作答为准|解析笔误|应为笔误|结论\s*无误)")


def strip_leak_blocks(text):
    """剥离材料里混入的解析/疑点备注块（做题阶段调用）。
    这些块形如 '> [!warning] 疑点（官方解析可能有误…）' 并在正文中直接写明"答案B"，
    属于解析范畴，作答前展示等于剧透。看解析(reveal=True)时保留原文。"""
    if not text:
        return text
    s = _LEAK_BLOCKQUOTE.sub("", text)
    s = _LEAK_CALLOUT.sub("", s)          # 覆盖 190 条 callout 材料
    # 兜底：整行含强解析信号的（且不含图片标签）直接剔除，避免裸解析段落残留
    out = []
    for line in s.split("\n"):
        plain = re.sub(r"<[^>]+>", "", line)
        if plain.strip() and not re.search(r"<img|<p>|</p>", line, re.I) \
                and _LEAK_LINE.search(plain):
            continue
        out.append(line)
    s = "\n".join(out)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s


def safe_material(text, mask=True):
    """做题阶段展示材料：先剥离泄露块，再打码残留句式。"""
    if not text:
        return text
    s = strip_leak_blocks(text)
    return mask_answer_leak(s) if mask else s


def clean_card(row, reveal=False, uid=DEFAULT_UID):
    d = {
        "id": row["id"], "qid": row["qid"], "module": row["module"],
        "category": row["category"], "kadian": row["kadian"],
        "region": row["region"], "year": row["year"], "paper": row["paper"],
        "ask_model": row["ask_model"],
        # 做题阶段(reveal=False)才清洗；看解析时还原原题原文
        "stem": mask_answer_leak(row["stem"]) if not reveal else row["stem"],
        "options": json.loads(row["options"] or "[]"),
        "material": safe_material(row["material"]) if not reveal else row["material"],
        "material_ref": row.get("material_ref", ""),
        # 遗忘次数：前端据此提示「顽固题」，连续遗忘的题该去看解析而不是继续刷
        "srs_lapses": (row["srs_lapses"] if "srs_lapses" in row.keys() else 0) or 0,
        "leech": fsrs.is_leech(row["srs_lapses"] if "srs_lapses" in row.keys() else 0),
    }
    if not reveal:
        for o in d["options"]:
            o["is_answer"] = False
    else:
        d.update({
            "answer": row["answer"], "reasoning": row["reasoning"],
            "fastest": row["fastest"], "pitfalls": row["pitfalls"],
            "mother": row["mother"], "analysis": row["analysis"],
            "doubt": row["doubt"], "related": row["related"],
        })
        eqid = row["qid"]
        nt = q_one("SELECT text,updated FROM notes WHERE qid=? AND user_id=?", (eqid, uid))
        d["note"] = nt["text"] if nt else ""
        d["note_updated"] = nt["updated"] if nt else ""
        d["fav"] = 1 if q_one("SELECT qid FROM favorites WHERE qid=? AND user_id=?", (eqid, uid)) else 0
        ds = q_one("SELECT status,note FROM doubt_status WHERE qid=? AND user_id=?", (eqid, uid))
        d["doubt_status"] = ds["status"] if ds else ""
        d["srs_wrong"] = (q_one("SELECT wrong FROM srs WHERE qid=? AND user_id=?", (eqid, uid)) or {}).get("wrong", 0)
    vr = q_one("SELECT * FROM qdb.review_verified WHERE qid=?", (row["qid"],))
    if vr:
        # 做题阶段仅给"已复核"标记，不剧透答案；作答后(reveal)才给完整核实详情
        d["verified"] = {"status": vr["status"]} if not reveal else {
            "status": vr["status"], "answer": vr["verified_answer"],
            "supplement": vr["supplement"], "source_name": vr["source_name"],
            "source_url": vr["source_url"], "reasoning": vr["reasoning"],
        }
    else:
        d["verified"] = None
    return d

def plain_text(html, n=None):
    """题干/材料去 HTML 标签，取纯文本（导出与搜索摘要用）。"""
    s = re.sub(r"<[^>]+>", " ", html or "")
    s = re.sub(r"&(nbsp|amp|lt|gt|quot);?", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n] if n else s


# ---------- 全文检索 ----------
FTS_MIN = 3          # trigram 分词器最少 3 个字符，短于此退回 LIKE

_HTML_ESC = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"))


def esc_html(s):
    for a, b in _HTML_ESC:
        s = (s or "").replace(a, b)
    return s


def fts_expr(kw):
    """把用户输入转成 FTS5 短语表达式。

    每个词用双引号包成短语（引号自身转义成两个），既保证「连续出现」的语义，
    也顺手挡掉 `AND/OR/NOT/*/-` 这些 FTS5 语法 —— 用户输个 `a-b` 不该 500。
    全部词都短于 3 字符时返回 None，调用方退回 LIKE。
    """
    parts = [p for p in re.split(r"\s+", (kw or "").strip()) if len(p) >= FTS_MIN]
    if not parts:
        return None
    return " AND ".join('"%s"' % p.replace('"', '""') for p in parts)


def highlight(text, kws, width=70):
    """纯文本里定位关键词，截取前后片段并把命中处包成 `<mark>`。

    不用 FTS5 自带的 snippet()：trigram 按 3 字符切 token，snippet 会把中文从中间
    截断（「基尼系」+「数」）。这里按字符定位，中文不会断。
    """
    plain = plain_text(text)
    if not plain:
        return ""
    low = plain.lower()
    pos, hit = -1, ""
    for k in kws:
        p = low.find(k.lower())
        if p >= 0 and (pos < 0 or p < pos):
            pos, hit = p, k
    if pos < 0:
        cut = plain[:width * 2]
        return esc_html(cut) + ("…" if len(plain) > len(cut) else "")
    a = max(0, pos - width // 2)
    b = min(len(plain), pos + len(hit) + width)
    frag = plain[a:b]
    out, i, ll, hl = [], 0, frag.lower(), hit.lower()
    while True:
        j = ll.find(hl, i)
        if j < 0:
            out.append(esc_html(frag[i:]))
            break
        out.append(esc_html(frag[i:j]))
        out.append("<mark>" + esc_html(frag[j:j + len(hit)]) + "</mark>")
        i = j + len(hit)
    return ("…" if a > 0 else "") + "".join(out) + ("…" if b < len(plain) else "")


_FACETS = None


def corpus_facets():
    """搜索页「地区 / 年份」下拉的选项，取自题库全量，进程内缓存一次。

    不能用 /api/accuracy：那是按本人答题历史算的正确率维度，新账号全空，
    下拉会只剩「全部」。题库是只读的，缓存到进程结束也不会脏。
    """
    global _FACETS
    if _FACETS is None:
        _FACETS = {
            "region": q_all("SELECT region k, COUNT(*) n FROM qdb.questions "
                            "WHERE IFNULL(region,'')<>'' GROUP BY region ORDER BY n DESC"),
            "year": q_all("SELECT year k, COUNT(*) n FROM qdb.questions "
                          "WHERE IFNULL(year,'')<>'' GROUP BY year ORDER BY k DESC"),
        }
    return _FACETS


def build_where(module, category, kadian, region=None, year=None, paper=None):
    cond, args = [], []
    if module:
        cond.append("q.module=?"); args.append(module)
    if category:
        cond.append("q.category=?"); args.append(category)
    if kadian:
        cond.append("q.kadian LIKE ?"); args.append("%" + kadian + "%")
    # 真题整卷组卷：地区/年份/试卷名三者可单独或组合使用
    if region:
        cond.append("q.region=?"); args.append(region)
    if year:
        cond.append("q.year=?"); args.append(year)
    if paper:
        cond.append("q.paper=?"); args.append(paper)
    return (" AND " + " AND ".join(cond)) if cond else "", args


# 资料分析「材料组」：同一份材料下的小题一次给全，否则每做一道都要重读一遍材料。
# 口径必须是 (region, year, material_ref) 三元组 —— 只用 material_ref 会把
# 「湖北 2019 案例分析」这种 60 道题共用一段材料的组也当成材料组，一次塞 60 道。
GROUP_MAX = 6        # 组内 ≤6 题才整组；更大的组保持单题抽
GROUP_LIMIT = 3      # 一次最多整组带出 3 个组，避免队列膨胀
GROUP_BUDGET = 10    # 整组补充后允许比 size 多出的题数


def group_materials(rows, uid, size):
    """把抽到的资料分析题替换成「整组」。已抽到的同组题会去重，不会重复。

    分组键是 `material_id`（材料正文指纹）而不是 `material_ref`：
    `material_ref` 是「编号 + 材料首句」，编号由各份试卷自己编，同一段材料在不同
    卷子里编号不同就会被拆开，不同材料撞上同一编号又会被并到一起。`material_id`
    由 `materials.py` 按正文内容生成，天然唯一。再叠 `region`/`year` 是为了区分
    「同一段材料被多份试卷复用」的情况 —— 联考同题很常见，跨卷合并会一次塞进几十题。
    """
    if not rows:
        return rows
    seen, out, used = set(), [], 0
    budget = size + GROUP_BUDGET
    for r in rows:
        if r["qid"] in seen:
            continue
        mid = (r.get("material_id") or "").strip()
        if r.get("module") == "资料分析" and mid and used < GROUP_LIMIT:
            key = (mid, r.get("region") or "", r.get("year") or "")
            grp = q_all("""SELECT q.*, IFNULL(s.status,'new') AS srs_status,
                                  IFNULL(s.lapses,0) AS srs_lapses
                           FROM qdb.questions q
                           LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?
                           WHERE q.material_id=? AND IFNULL(q.region,'')=? AND IFNULL(q.year,'')=?
                           ORDER BY q.id LIMIT ?""", (uid, *key, GROUP_MAX + 1))
            # 只整组 2~6 题的组；1 题没什么可带，>6 题（案例分析那类）保持单题
            if 2 <= len(grp) <= GROUP_MAX and len(out) + len(grp) <= budget:
                for g in grp:
                    if g["qid"] not in seen:
                        seen.add(g["qid"]); out.append(g)
                used += 1
                continue
        seen.add(r["qid"]); out.append(r)
    return out


# ============ 只读运营面板（/ops）============
# 设计约束：
# 1. 口令只从环境变量 OPS_TOKEN 取，不落库、不进代码库；未配置则整个面板不可用（默认关闭）。
# 2. 会话令牌只存在进程内存（重启即失效），与用户 token 体系完全隔离 —— 普通用户 token 进不来。
# 3. 全部接口只读：只做 SELECT，没有任何写库路径。
OPS_TOKEN = (os.environ.get("OPS_TOKEN") or "").strip()
_OPS_SESS = {}            # sid -> (expire_ts, ua_hash)
_OPS_TTL = 8 * 3600
_OPS_TRIES = {}           # ip -> [timestamps]，失败口令限流
_OPS_HIDE_ANON = os.environ.get("OPS_HIDE_ANON", "1") != "0"   # 默认不把游客算进活跃


def ops_enabled():
    """口令至少 16 位才启用 —— 短口令等同没口令，宁可面板不可用。"""
    return len(OPS_TOKEN) >= 16


def _ops_rate_ok(ip):
    """同一 IP 10 分钟内最多 8 次失败，防暴力猜口令。"""
    now_ts = time.time()
    lst = [t for t in _OPS_TRIES.get(ip, []) if now_ts - t < 600]
    _OPS_TRIES[ip] = lst
    return len(lst) < 8


def _ops_fail(ip):
    _OPS_TRIES.setdefault(ip, []).append(time.time())


def ops_issue():
    sid = secrets.token_urlsafe(32)
    _OPS_SESS[sid] = (time.time() + _OPS_TTL, None)
    if len(_OPS_SESS) > 32:      # 会话上限，防内存被刷
        for k in sorted(_OPS_SESS, key=lambda k: _OPS_SESS[k][0])[:len(_OPS_SESS) - 32]:
            _OPS_SESS.pop(k, None)
    return sid


def ops_check(sid):
    rec = _OPS_SESS.get(sid or "")
    if not rec:
        return False
    if rec[0] < time.time():
        _OPS_SESS.pop(sid, None)
        return False
    return True


def ops_drop(sid):
    _OPS_SESS.pop(sid or "", None)


def ops_overview(days=30):
    days = max(1, min(365, int(days)))
    anon_cond = " AND IFNULL(u.anon,0)=0" if _OPS_HIDE_ANON else ""
    t = today()
    c = db()
    one = lambda sql, a=(): (c.execute(sql, a).fetchone() or [0])[0]

    # --- 账号 ---
    total_users = one("SELECT COUNT(*) FROM users")
    real_users = one("SELECT COUNT(*) FROM users WHERE IFNULL(anon,0)=0")
    anon_users = total_users - real_users
    new_today = one("SELECT COUNT(*) FROM users WHERE date(created)=?", (t,))
    new_7 = one("SELECT COUNT(*) FROM users WHERE date(created)>=date(?,'-6 day')", (t,))

    # --- 活跃（有答题记录 = 真学过的证据）---
    def active_users(d0):
        return one(f"""SELECT COUNT(DISTINCT r.user_id) FROM reviews r JOIN users u ON u.id=r.user_id
                       WHERE date(r.ts)>=date(?,'-{d0} day'){anon_cond}""", (t,))
    act_today = one(f"""SELECT COUNT(DISTINCT r.user_id) FROM reviews r JOIN users u ON u.id=r.user_id
                        WHERE date(r.ts)=?{anon_cond}""", (t,))
    act_7, act_30 = active_users(6), active_users(29)

    # --- 答题量 ---
    ans_today = one("SELECT COUNT(*) FROM reviews WHERE date(ts)=?", (t,))
    ans_7 = one("SELECT COUNT(*) FROM reviews WHERE date(ts)>=date(?,'-6 day')", (t,))
    ans_all = one("SELECT COUNT(*) FROM reviews")

    # --- 日期轴先铺满（没数据的日期补 0），否则柱子会挤在一侧、刻度也对不上 ---
    d0 = (datetime.date.today() - datetime.timedelta(days=days - 1)).isoformat()
    axis = [(datetime.date.fromisoformat(d0) + datetime.timedelta(days=i)).isoformat()
            for i in range(days)]

    # --- 每日趋势 ---
    rows = {r["d"]: dict(r) for r in c.execute(f"""
        SELECT date(r.ts) d, COUNT(DISTINCT r.user_id) users, COUNT(*) answers,
               SUM(CASE WHEN r.grade>=3 THEN 1 ELSE 0 END) right_n
        FROM reviews r JOIN users u ON u.id=r.user_id
        WHERE date(r.ts)>=date(?,'-{days - 1} day'){anon_cond}
        GROUP BY d ORDER BY d""", (t,))}
    trend = [rows.get(d) or {"d": d, "users": 0, "answers": 0, "right_n": 0} for d in axis]

    # --- 新增账号趋势 ---
    rrows = {r["d"]: dict(r) for r in c.execute(f"""
        SELECT date(u.created) d, COUNT(*) n,
               SUM(CASE WHEN IFNULL(u.anon,0)=0 THEN 1 ELSE 0 END) real_n
        FROM users u WHERE date(u.created)>=date(?,'-{days - 1} day')
        GROUP BY d ORDER BY d""", (t,))}
    reg = [rrows.get(d) or {"d": d, "n": 0, "real_n": 0} for d in axis]

    # --- 用户粘性分布 ---
    stick = [dict(r) for r in c.execute(f"""
        SELECT CASE WHEN n>=100 THEN '100+ 题' WHEN n>=30 THEN '30-99 题'
                    WHEN n>=10 THEN '10-29 题' WHEN n>=1 THEN '1-9 题' ELSE '0 题' END b,
               COUNT(*) n FROM (
            SELECT u.id, COUNT(r.user_id) n FROM users u
            LEFT JOIN reviews r ON r.user_id=u.id WHERE 1=1{anon_cond} GROUP BY u.id)
        GROUP BY b""")]

    # --- 最近活跃账号（只显示昵称与量级，不含任何学习内容）---
    recent = [dict(r) for r in c.execute(f"""
        SELECT u.name, IFNULL(u.anon,0) anon, MAX(r.ts) last_ts, COUNT(*) answers
        FROM reviews r JOIN users u ON u.id=r.user_id
        WHERE date(r.ts)>=date(?,'-6 day'){anon_cond}
        GROUP BY u.id ORDER BY last_ts DESC LIMIT 12""", (t,))]

    return {
        "today": t,
        "accounts": {"total": total_users, "real": real_users, "anon": anon_users,
                     "new_today": new_today, "new_7": new_7},
        "active": {"today": act_today, "d7": act_7, "d30": act_30},
        "answers": {"today": ans_today, "d7": ans_7, "all": ans_all},
        "trend": trend, "reg": reg, "stick": stick, "recent": recent,
        "scope": "正式账号" if _OPS_HIDE_ANON else "含游客",
    }


# 完整性自检很贵：1.8GB 的 users.db 上 PRAGMA quick_check 实测要分钟级，
# 且 journal_mode=delete 下它会持共享锁把并发写全堵住（曾导致游客登录 database is locked）。
# 结论：这个操作不属于 HTTP 请求，也不该跟服务跑在同一个连接/线程里。
# 做法：接口只报告 state 文件；真正的检查由独立进程（运维脚本/低峰期 cron）写文件。
_INTEG_FILE = os.path.join(HERE, "kaogong-integrity.json")
_INTEG_CACHE = {"mtime": None, "data": None}


def _integrity_read():
    """读最近一次自检结果（独立进程写入的文件），带 mtime 缓存，绝不触发实际检查。"""
    try:
        st = os.stat(_INTEG_FILE)
    except Exception:
        return {"state": "未执行", "at": None, "took": None,
                "how": "由服务器定时任务或手动执行 check_integrity.py 生成"}
    if _INTEG_CACHE["mtime"] == st.st_mtime:
        return _INTEG_CACHE["data"]
    try:
        with open(_INTEG_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        data = {"state": "读取失败: " + str(e)[:60], "at": None, "took": None}
    _INTEG_CACHE.update(mtime=st.st_mtime, data=data)
    return data


def ops_health():
    """题库与库文件健康度（只读，全部走计数与缓存，不做重活）。"""
    c = db()
    out = {"questions": q_one("SELECT COUNT(*) n FROM qdb.questions")["n"]}
    ig = _integrity_read()
    out["integrity"] = ig.get("state") or "未执行"
    out["integrity_at"] = ig.get("at")
    out["integrity_took"] = ig.get("took")
    try:
        out["users_db_mb"] = round(os.path.getsize(USERS_DB_PATH) / 1048576)
        out["qbank_mb"] = round(os.path.getsize(DB_PATH) / 1048576)
    except Exception:
        pass
    out["srs_rows"] = q_one("SELECT COUNT(*) n FROM srs")["n"]
    out["no_analysis"] = q_one("SELECT COUNT(*) n FROM qdb.questions WHERE IFNULL(analysis,'')=''")["n"]
    out["no_image_flag"] = q_one("SELECT COUNT(*) n FROM qdb.questions WHERE has_image=1")["n"]
    out["by_module"] = q_all("SELECT module m, COUNT(*) n FROM qdb.questions GROUP BY module ORDER BY n DESC")
    out["db_journal_mode"] = c.execute("PRAGMA journal_mode").fetchone()[0]
    out["ops_scope"] = "正式账号" if _OPS_HIDE_ANON else "含游客"
    return out


def _srs_snapshot(row):
    """评分前的 srs 快照，供「撤销上一次评分」原样恢复。
    只取会被 _apply_grade 改动的列；不存 qid/user_id（由 WHERE 指定）。"""
    keys = ("status", "ease", "interval", "repetitions", "lapses", "due",
            "last_review", "correct", "wrong", "wb_status", "wb_streak", "last_choice",
            "step", "stability", "difficulty", "is_correct")
    return {k: (row[k] if k in row.keys() else None) for k in keys}


# ============================================================
# 安全加固：真实 IP / 请求体上限 / 失败限流
# ============================================================
# 反向代理之后才采信 X-Forwarded-For —— 直连公网时该头可被任意伪造，
# 无条件采信等于把限流关掉。只有显式 TRUST_PROXY=1 才读。
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
# 请求体上限：接口都是小 JSON，2MB 足够；防止超大 body 撑爆内存
MAX_BODY = int(os.environ.get("MAX_BODY_BYTES") or 2 * 1024 * 1024)

_RATE = {}                       # key -> [失败时间戳]
_RATE_LOCK = threading.Lock()


def rate_ok(key, limit, window=600):
    """滑动窗口：window 秒内失败次数 < limit 才放行。成功一次即清零（见 rate_clear）。"""
    now_ts = time.time()
    with _RATE_LOCK:
        lst = [t for t in _RATE.get(key, []) if now_ts - t < window]
        if lst:
            _RATE[key] = lst
        else:
            _RATE.pop(key, None)
        if len(_RATE) > 4096:            # 兜底：被扫表刷爆内存时丢弃最老的一半
            for k in sorted(_RATE, key=lambda k: max(_RATE[k]))[:2048]:
                _RATE.pop(k, None)
        return len(lst) < limit


def rate_fail(key):
    with _RATE_LOCK:
        _RATE.setdefault(key, []).append(time.time())


def rate_clear(key):
    with _RATE_LOCK:
        _RATE.pop(key, None)


def _inside(path, root):
    """路径必须落在 root 之内（防目录穿越）。

    不用 str.startswith：`/static/../static-x/a.js` 归一化后是 `/…/static-x/a.js`，
    它的前缀恰好也是 `/…/static`，会被误放行。commonpath 按路径分量比较，不会。"""
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(root)]) == os.path.abspath(root)
    except (ValueError, OSError):
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---------- 安全：响应头 / 客户端 IP / token 来源 / CORS ----------
    # 与业务无关的通用加固头，所有响应都带
    _SEC_HEADERS = (
        ("X-Content-Type-Options", "nosniff"),      # 禁 MIME 嗅探
        ("X-Frame-Options", "SAMEORIGIN"),          # 禁第三方 iframe 嵌套（配合 CSP frame-ancestors）
        ("Referrer-Policy", "no-referrer"),         # 外链不带来源，避免 URL 里的信息外泄
        ("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()"),
        ("Cross-Origin-Opener-Policy", "same-origin"),
    )

    def _client_ip(self):
        """限流用的客户端 IP。直连取 socket 地址；只有 TRUST_PROXY=1 才看代理头。

        Cloudflare 会单独下发 CF-Connecting-IP（真实访客地址），优先使用它；X-Forwarded-For
        的最左项可被访客自己伪造，仅在非 Cloudflare 反代场景下作为回退。
        """
        if TRUST_PROXY:
            cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
            if cf_ip:
                return cf_ip
            xff = self.headers.get("X-Forwarded-For") or ""
            if xff:
                return xff.split(",")[0].strip() or "?"
        return self.client_address[0]

    def _header_token(self):
        """从请求头取登录令牌：Authorization: Bearer xxx，其次 X-Auth-Token。"""
        a = (self.headers.get("Authorization") or "").strip()
        if a[:7].lower() == "bearer ":
            return a[7:].strip()
        return (self.headers.get("X-Auth-Token") or "").strip()

    def _cors(self):
        """只在「同源」时放行 CORS。

        以前是无条件 `Access-Control-Allow-Origin: *`：任何第三方站点都能用用户
        浏览器里的登录态发请求、并读到响应内容（配合 token 放在 URL/body 更是直接可窃取）。
        本应用的页面与接口本来就同源，所以默认不需要 CORS；只有反向代理改写了
        Host、或前后端分开部署时才需要——那时 Origin 与 Host 仍然一致，echo 回去即可。
        """
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return {}
        host = (self.headers.get("Host") or "").strip().lower()
        try:
            o = urllib.parse.urlparse(origin)
        except Exception:
            return {}
        if o.netloc and o.netloc.lower() == host:
            return {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Auth-Token",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            }
        return {}

    def _sec_headers(self):
        h = dict(self._SEC_HEADERS)
        h.update(self._cors())
        # 只有经 HTTPS 反向代理进来才发 HSTS，避免本机 http 调试时被浏览器强制跳转
        if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
            h["Strict-Transport-Security"] = "max-age=31536000"
        return h

    # gzip 压缩结果缓存（静态文件按 path+mtime 复用，避免每请求重复压缩）
    _GZ_CACHE = {}
    _GZ_TYPES = ("text/", "application/json", "application/javascript")

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None, gz_key=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        # gzip：文本类响应 + 客户端支持 + 超过阈值才压（304/HEAD/小响应自动跳过）；
        # 必须在 send_response（状态行）之后、end_headers 之前发头
        if (code == 200 and gz_key is not False and len(body) > 512
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                and any(t in ctype for t in self._GZ_TYPES)):
            if gz_key:
                hit = self._GZ_CACHE.get(gz_key)
                if hit and hit[0] == gz_key[1]:
                    body = hit[1]
                else:
                    body = gzip.compress(body, 6)
                    if len(self._GZ_CACHE) > 64:
                        self._GZ_CACHE.clear()
                    self._GZ_CACHE[gz_key] = (gz_key[1], body)
            else:
                body = gzip.compress(body, 6)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in self._sec_headers().items():
            self.send_header(k, v)
        # 默认禁用缓存；但若 extra 已提供 Cache-Control（如静态资源/图片长缓存），
        # 则不再叠加 no-store，避免两个 Cache-Control 头互相冲突导致缓存失效。
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


    def _file(self, path, cache=True, max_age=86400, revalidate=False):
        """发送磁盘文件；静态资源/图片默认长缓存(强缓存+ETag+304)，
        避免资料分析材料展开时几十张公式图反复向服务端拉取导致卡顿。
        revalidate=True → 只发 `no-cache`（仍带 ETag，未变更返回 304），
        用于 index.html / app.js / style.css，保证改版后浏览器立即拿到新文件。"""
        try:
            st = os.stat(path)
        except Exception:
            return self._send(404, {"error": "not found"})
        with open(path, "rb") as f:
            data = f.read()
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        extra = {}
        if cache:
            etag = f'"{st.st_size:x}-{int(st.st_mtime):x}"'
            extra["Cache-Control"] = "no-cache" if revalidate else f"public, max-age={max_age}"
            extra["Last-Modified"] = email.utils.formatdate(st.st_mtime, usegmt=True)
            extra["ETag"] = etag
            inm = self.headers.get("If-None-Match")
            ims = self.headers.get("If-Modified-Since")
            if inm and inm.strip('"') == etag.strip('"'):
                return self._send(304, b"", extra=extra)
            if ims and not inm:
                try:
                    its = email.utils.parsedate_to_datetime(ims)
                    if its.tzinfo is None:
                        its = its.replace(tzinfo=datetime.timezone.utc)
                    if st.st_mtime <= its.timestamp() + 1:
                        return self._send(304, b"", extra=extra)
                except Exception:
                    pass
        self._send(200, data, ctype, extra=extra, gz_key=(path, int(st.st_mtime)))

    def _html_index(self):
        """首页：把 ?v=<版本> 与 kg-app-ver 换成当前资源指纹后再下发。

        版本号不再手写，改完 app.js / style.css 刷新即生效，杜绝手机端被 30 天强缓存钉在旧版本。
        """
        fp = os.path.join(STATIC, "index.html")
        try:
            with open(fp, "rb") as f:
                data = f.read()
            mt = os.stat(fp).st_mtime
        except Exception:
            return self._send(404, {"error": "not found"})
        ver = app_ver()
        vb = ver.encode()
        data = re.sub(rb"\?v=[0-9A-Za-z_.\-]+", b"?v=" + vb, data)
        data = re.sub(rb'(name="kg-app-ver"\s+content=")[^"]*(")', rb"\g<1>" + vb + rb"\g<2>", data)
        etag = '"%s-html"' % ver
        extra = {"Cache-Control": "no-cache", "ETag": etag,
                 "Last-Modified": email.utils.formatdate(mt, usegmt=True),
                 # CSP：只允许本站脚本/样式/图片，禁止外域脚本、禁止 eval、禁止被嵌套。
                 # 注：页面里有少量内联 <script> 与 onclick= 属性，故 script-src 仍需
                 # 'unsafe-inline'；真正把注入面收窄要等这些内联处理器改成事件委托。
                 "Content-Security-Policy": (
                     "default-src 'self'; "
                     "script-src 'self' 'unsafe-inline'; "
                     "style-src 'self' 'unsafe-inline'; "
                     "img-src 'self' data: blob:; "
                     "connect-src 'self'; "
                     "font-src 'self' data:; "
                     "object-src 'none'; base-uri 'none'; form-action 'self'; "
                     "frame-ancestors 'none'"
                 )}
        if (self.headers.get("If-None-Match") or "").strip('"') == etag.strip('"'):
            return self._send(304, b"", extra=extra)
        self._send(200, data, "text/html; charset=utf-8", extra=extra, gz_key=(fp, ver))

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        qs = urllib.parse.parse_qs(u.query)
        hdr_tok = self._header_token()

        def g(k, d=""):
            # 登录令牌优先取请求头（不再拼进 URL：URL 会进浏览器历史、代理日志、Referer）。
            # 仍兼容 ?token= 只是为了让旧缓存页面不至于立刻失效，新前端一律走请求头。
            if k == "token" and hdr_tok:
                return hdr_tok
            return (qs.get(k) or [d])[0]

        if path == "/" or path == "/index.html":
            return self._html_index()
        if path == "/ops" or path == "/ops/":
            # 未配置口令 → 404，连"这里有个后台"都不暴露
            if not ops_enabled():
                return self._send(404, {"error": "no route"})
            fp = os.path.join(OPS_DIR, "index.html")
            return self._file(fp, cache=False)
        if path.startswith("/ops/api/"):
            return self.ops_api(path[len("/ops/api/"):], g)

        if path == "/favicon.ico":
            return self._send(200, b"", "image/x-icon")
        if path == "/sw.js":
            # Service Worker 必须从根路径发出，作用域才能覆盖整站；
            # 同时给 Service-Worker-Allowed 兜底，并禁止缓存以便随时更新策略。
            try:
                with open(os.path.join(STATIC, "sw.js"), "rb") as f:
                    data = f.read()
                # SW 版本号以 index.html 的 kg-app-ver 为唯一来源，避免三处手改漏一处
                data = data.replace(b"__APP_VER__", app_ver().encode())
            except Exception:
                return self._send(404, {"error": "not found"})
            return self._send(200, data, "application/javascript; charset=utf-8",
                              extra={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})
        if path.startswith("/static/"):
            fp = os.path.normpath(os.path.join(STATIC, path[len("/static/"):]))
            if not _inside(fp, STATIC):
                return self._send(403, {"error": "forbidden"})
            # 页面脚本/样式：内容随 ?v= 版本串变化 → 强缓存 30 天，版本升级即换 URL 必回源，
            # 日常访问零协商 RTT（此前 no-cache 每次都多付一个往返）
            if fp.endswith(".js") or fp.endswith(".css"):
                return self._file(fp, cache=True, max_age=2592000)
            return self._file(fp, cache=True, max_age=600)
        if path.startswith("/90-图片/"):
            rel = path[len("/90-图片/"):]
            fp = os.path.normpath(os.path.join(IMG_ROOT, rel))
            if not _inside(fp, IMG_ROOT):
                return self._send(403, {"error": "forbidden"})
            if not os.path.exists(fp):  # 缺图兜底：返回"图片暂缺"占位 WebP，避免破图图标
                fp = os.path.join(IMG_ROOT, "__missing__.webp")
            return self._file(fp, cache=True, max_age=2592000)  # 图片内容不变，长缓存省回源
        if path.startswith("/api/"):
            borrow()   # 本请求独占一条连接（多线程不再共用，杜绝 database is locked）
            try:
                return self.api(path, g)
            except Unauthorized:
                return self._send(401, {"error": "未登录或登录已失效，请重新登录"})
            except Exception:
                return self._fail_500()
            finally:
                unborrow()
        return self._send(404, {"error": "no route"})

    def _fail_500(self):
        """内部错误统一出口：异常只进服务端日志，响应里只给一个可对账的 ref。

        以前是 `{"error": str(e)}` —— SQL 片段、文件路径、库名都会漏给客户端，
        等于免费给攻击者做信息收集。"""
        import traceback
        ref = secrets.token_hex(4)
        sys.stderr.write("\n[500 %s] %s %s\n" % (ref, self.command, self.path))
        traceback.print_exc()
        return self._send(500, {"error": "服务器内部错误，请稍后重试", "ref": ref})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._send(400, {"error": "请求格式错误"})
        if n < 0 or n > MAX_BODY:
            return self._send(413, {"error": "请求体过大"})
        raw = self.rfile.read(n) if n else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        # 令牌同样优先取请求头；body 里的 token 仅作旧客户端兼容
        hdr_tok = self._header_token()
        if hdr_tok:
            payload["token"] = hdr_tok
        if path in ("/ops/api/login", "/ops/api/logout"):
            return self.ops_post(path, payload)

        routes = {
            "/api/grade": self.api_grade,
            "/api/grade/undo": self.api_grade_undo,
            "/api/note": self.api_note,
            "/api/fav": self.api_fav,
            "/api/goal": self.api_goal,
            "/api/limits": self.api_limits,
            "/api/fsrs": self.api_fsrs,
            "/api/doubt": self.api_doubt,
            "/api/exam/submit": self.api_exam_submit,
            "/api/exam/save": self.api_exam_save,
            "/api/exam/discard": self.api_exam_discard,
            "/api/users/rename": self.api_users_rename,
            "/api/users/delete": self.api_users_delete,
            # 账号：注册 / 登录 / 退出 / 改密码 / 老账号补设密码
            "/api/auth/register": self.api_auth_register,
            "/api/auth/login": self.api_auth_login,
            "/api/auth/logout": self.api_auth_logout,
            "/api/auth/guest": self.api_auth_guest,
            "/api/auth/upgrade": self.api_auth_upgrade,
            "/api/auth/password": self.api_auth_password,
            "/api/auth/claim": self.api_auth_claim,
        }
        fn = routes.get(path)
        if fn:
            borrow()   # 同上：注册/登录/游客等写操作各用各的连接
            try:
                return fn(payload)
            except Unauthorized:
                return self._send(401, {"error": "未登录或登录已失效，请重新登录"})
            except Exception:
                return self._fail_500()
            finally:
                unborrow()
        return self._send(404, {"error": "no route"})

    def do_OPTIONS(self):
        """CORS 预检：仅对同源请求返回放行头（跨源直接 204 空响应，不给任何许可）。"""
        self.send_response(204)
        for k, v in self._sec_headers().items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- GET API ----------
    # ---------- 只读运营面板 ----------
    def _ops_sid(self, g):
        sid = g("sid") or self.headers.get("X-Ops-Sid") or ""
        if not sid:
            ck = self.headers.get("Cookie") or ""
            for part in ck.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "kg_ops":
                    sid = v
        return sid

    def _ops_guard(self, g):
        """返回 True 表示已鉴权；否则已自行响应 401/429，调用方直接 return。"""
        if not ops_enabled():
            self._send(404, {"error": "no route"})
            return False
        if not ops_check(self._ops_sid(g)):
            self._send(401, {"error": "需要运营口令"})
            return False
        return True

    def ops_post(self, path, p):
        ip = self.client_address[0]
        if not ops_enabled():
            return self._send(404, {"error": "no route"})
        if path == "/ops/api/logout":
            ops_drop(self._ops_sid(lambda k, d="": (p.get(k) or d)))
            return self._send(200, {"ok": True}, extra={
                "Set-Cookie": "kg_ops=; Path=/ops; Max-Age=0; HttpOnly; SameSite=Strict"})
        # 登录
        if not _ops_rate_ok(ip):
            return self._send(429, {"error": "尝试过于频繁，请 10 分钟后再试"})
        got = (p.get("token") or "").strip()
        if not got or not secrets.compare_digest(got, OPS_TOKEN):
            _ops_fail(ip)
            time.sleep(0.4)          # 拖慢暴力猜解
            return self._send(401, {"error": "口令不正确"})
        sid = ops_issue()
        # 经 HTTPS 反代进来时补 Secure，避免 Cookie 在明文连接上被嗅探
        secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
        return self._send(200, {"ok": True}, extra={
            "Set-Cookie": "kg_ops=%s; Path=/ops; Max-Age=%d; HttpOnly; SameSite=Strict%s"
                          % (sid, _OPS_TTL, secure)})

    def ops_api(self, name, g):
        if not self._ops_guard(g):
            return
        borrow()          # 只读也要独立连接：不与主站请求抢同一条连接
        try:
            if name == "overview":
                return self._send(200, ops_overview(_int(g("days"), 30)))
            if name == "health":
                return self._send(200, ops_health())
            if name == "session":
                return self._send(200, {"ok": True, "scope": "正式账号" if _OPS_HIDE_ANON else "含游客"})
            return self._send(404, {"error": "no such ops api"})
        except Exception as e:
            import traceback; traceback.print_exc()
            return self._send(500, {"error": str(e)})
        finally:
            unborrow()

    def api(self, path, g):
        if path == "/api/bootstrap":
            mods = q_all("SELECT module, COUNT(*) n FROM qdb.questions GROUP BY module ORDER BY n DESC")
            cats = q_all("SELECT module, category, COUNT(*) n FROM qdb.questions GROUP BY module,category ORDER BY n DESC")
            total = q_one("SELECT COUNT(*) n FROM qdb.questions")["n"]
            return self._send(200, {
                "total": total, "modules": mods, "categories": cats, "today": today(),
                "contact": REGISTER_CONTACT,
                "allow_register": ALLOW_SELF_REGISTER,
                "allow_guest": ALLOW_GUEST,
            })

        if path == "/api/stats":
            t = today(); uid = need_uid(g("token")); tn = now()
            learned = q_one("SELECT COUNT(*) n FROM srs WHERE user_id=? AND status!='new'", (uid,))["n"]
            total_q = q_total()
            due_new = max(0, total_q - learned)   # 没进度行的题都算新题，不必预铺行
            # 口径统一用 now()：学习步里的题（1/10 分钟后再见）此刻还没到期，
            # 若按「今天」算进待复习数，就会出现「总览说 8 道、点进去只有 5 道」。
            due_rev = q_one(f"SELECT COUNT(*) n FROM srs s WHERE s.user_id=? AND {DUE_REVIEW_WHERE}",
                            (uid, tn))["n"]
            # 今天稍后（30 分钟内）到期的题：学习步的题会在刷题过程中自己回来
            soon_to = (datetime.datetime.now() + datetime.timedelta(minutes=30)).isoformat(timespec="seconds")
            due_soon = q_one(f"""SELECT COUNT(*) n FROM srs s WHERE s.user_id=?
                                 AND s.status!='new' AND s.due>? AND s.due<=?""",
                             (uid, tn, soon_to))["n"]
            studied_today = q_one("SELECT COUNT(DISTINCT qid) n FROM reviews WHERE user_id=? AND date(ts)=?", (uid, t))["n"]
            wrong_n = q_one("SELECT COUNT(*) n FROM srs WHERE user_id=? AND wrong>0", (uid,))["n"]
            fav_n = q_one("SELECT COUNT(*) n FROM favorites WHERE user_id=?", (uid,))["n"]
            # 自评偏差：最近一次选项选错了，但历史上自评过「对」——
            # 说明「我以为记住了」和「真做对了」不一致，比单纯的错题数更能反映虚假掌握
            biased = q_one("""SELECT COUNT(*) n FROM srs
                              WHERE user_id=? AND is_correct=0 AND correct>0""", (uid,))["n"]
            leech_n = q_one("SELECT COUNT(*) n FROM srs WHERE user_id=? AND lapses>=?",
                            (uid, fsrs.LEECH_AT))["n"]
            by_mod = q_all("""SELECT q.module m, COUNT(*) total,
                              SUM(CASE WHEN s.qid IS NOT NULL AND s.status!='new' THEN 1 ELSE 0 END) learned
                              FROM qdb.questions q LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?
                              GROUP BY q.module""", (uid,))
            due_by_mod = q_all(f"""SELECT q.module m, COUNT(*) n FROM srs s JOIN qdb.questions q ON q.qid=s.qid
                                  WHERE s.user_id=? AND {DUE_REVIEW_WHERE} GROUP BY q.module""", (uid, tn))
            mastery = q_all("SELECT interval FROM srs WHERE user_id=? AND status!='new'", (uid,))
            buckets = {"学习中": 0, "初记": 0, "短期": 0, "长期": 0, "稳固": 0}
            for r in mastery:
                buckets[fsrs.mastery_bucket(r["interval"])] += 1
            used = daily_used(uid)
            return self._send(200, {
                "new": due_new, "due_review": due_rev, "due_soon": due_soon, "learned": learned,
                "studied_today": studied_today, "by_module": by_mod,
                "due_by_module": due_by_mod, "mastery": buckets,
                "wrong": wrong_n, "fav": fav_n,
                "self_biased": biased, "leech": leech_n, "leech_at": fsrs.LEECH_AT,
                "today_new": used["new"], "today_review": used["review"],
                "limit_new": _int(get_user_setting(uid, "daily_new", "0"), 0),
                "limit_review": _int(get_user_setting(uid, "daily_review", "0"), 0),
                "total": total_q,
            })

        if path == "/api/next":
            mode = g("mode", "mix")
            # 模考整卷可能有 135 题，60 的上限会把真题卷截断成半套
            size_cap = 200 if mode == "exam" else 60
            size = max(1, min(size_cap, _int(g("size"), 10)))
            uid = need_uid(g("token"))
            cond, args = build_where(g("module"), g("category"), g("kadian"),
                                     g("region"), g("year"), g("paper"))
            ref = g("ref")
            # 跨次去重：排除近期已练习过的 qid（由前端传入，限额 500，仅作用于新题补充分支）
            excl = g("exclude", "")
            excl_ids = [x for x in excl.split(",") if re.fullmatch(r"\d+", x.strip())][:500] if excl else []
            ea = args + excl_ids
            # 进度行按需生成：LEFT JOIN 让没有进度行的题也视为「新题」，
            # 不再依赖注册时预铺 2.7 万行空白记录（那是注册慢 + 写锁长的根源）
            J = "FROM qdb.questions q LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?"
            NEW = "(s.qid IS NULL OR s.status='new')"
            # 带 srs_status 的列清单：前端据此判断「抽到的是新题还是复习题」，
            # 只有新题才写进 kg_seen（近期已练去重名单），避免复习题污染新题去重。
            # srs_lapses 让前端能提示「这题已遗忘 N 次」——顽固题该去看解析、记笔记，
            # 而不是继续靠反复刷（leech 提示不额外建列，直接读 lapses）。
            SEL = "q.*, IFNULL(s.status,'new') AS srs_status, IFNULL(s.lapses,0) AS srs_lapses"
            excl_clause = (f" AND q.qid NOT IN ({','.join('?' * len(excl_ids))})") if excl_ids else ""
            # 每日额度：超量顺延到明天。否则一天能刷 200 道新题，
            # 第二天一次性涌来 200 道复习，直接被埋掉、然后就弃坑了。
            used_new, cap_new = daily_quota(uid, "new")
            used_rev, cap_rev = daily_quota(uid, "review")
            left_new = max(0, cap_new - used_new) if cap_new > 0 else 10 ** 9
            left_rev = max(0, cap_rev - used_rev) if cap_rev > 0 else 10 ** 9
            limited = None
            if mode in ("new", "study"):
                if size > left_new:
                    size = left_new
                if size <= 0:
                    limited = "new"
            elif mode == "review":
                if size > left_rev:
                    size = left_rev
                if size <= 0:
                    limited = "review"
            if mode == "ids":
                # 按指定 id 取题（临时标记题复盘），保持传入顺序
                ids = [int(x) for x in g("ids", "").split(",") if re.fullmatch(r"\d+", x.strip())][:200]
                if not ids:
                    rows = []
                else:
                    ph = ",".join("?" * len(ids))
                    rows = q_all(f"SELECT * FROM qdb.questions WHERE id IN ({ph})", ids)
                    order = {int(x): i for i, x in enumerate(ids)}
                    rows.sort(key=lambda r: order.get(r["id"], 9999))
            elif mode == "material":
                # 按材料取整组：优先用 material_id（材料正文指纹，见 materials.py），
                # 老客户端传 ref 时退回 material_ref 匹配。
                mid = g("mid").strip()
                if mid:
                    cond2, args2 = "q.material_id=?", [mid]
                    if g("region"):
                        cond2 += " AND IFNULL(q.region,'')=?"; args2.append(g("region"))
                    if g("year"):
                        cond2 += " AND IFNULL(q.year,'')=?"; args2.append(g("year"))
                    rows = q_all(f"SELECT * FROM qdb.questions q WHERE {cond2} ORDER BY q.id LIMIT ?",
                                 (*args2, size))
                else:
                    rows = q_all("SELECT * FROM qdb.questions WHERE material_ref=? ORDER BY id LIMIT ?",
                                 (ref, size))
            elif mode == "fav":
                rows = q_all(f"""SELECT {SEL} {J}
                                WHERE q.qid IN (SELECT qid FROM favorites WHERE user_id=?){cond}
                                ORDER BY RANDOM() LIMIT ?""", (uid, uid, *args, size))
            elif mode == "wrongredo":
                # 错题专项重练：只抽「待重练」的错题，随机打散（不受 exclude 影响）
                rows = q_all(f"""SELECT {SEL} {J}
                                WHERE s.wrong>0 AND IFNULL(s.wb_status,'active')='active'{cond}
                                ORDER BY RANDOM() LIMIT ?""", (uid, *args, size))
            elif mode == "wrong":
                # 错题优先按「错得多」排；同错次数下难度高的（FSRS difficulty）排前面。
                # ease 是 SM-2 时代的字段，已不再更新，只作历史参考。
                rows = q_all(f"""SELECT {SEL} {J}
                                WHERE s.wrong>0{cond}
                                ORDER BY s.wrong DESC, IFNULL(s.difficulty,5) DESC LIMIT ?""",
                             (uid, *args, size))
            elif mode == "review":
                # 到期复习：只按 SM-2 到期判断，绝不再套 exclude ——
                # 到期题必然是「练过的题」，一旦被近期已练去重排除，复习页就会永远为空。
                # 用 now() 而非 today()：学习步里的题要等到 1/10 分钟后才真正回来。
                rows = q_all(f"""SELECT {SEL} {J}
                                WHERE {DUE_REVIEW_WHERE}{cond}
                                ORDER BY s.due ASC, s.ease ASC LIMIT ?""", (uid, now(), *args, size))
            elif mode == "mix":
                # 重复练习题优先：答错 > 遗忘(lapses) > 到期复习（此池不受 exclude 限制，刚做错的也能立刻重练）；
                # 新题仅作补充，且排除近期已练过的，避免无意义重复。
                rows = q_all(f"""SELECT {SEL} {J}
                                WHERE 1=1{cond} AND (s.wrong>0 OR s.lapses>0 OR ({DUE_REVIEW_WHERE}))
                                ORDER BY (CASE WHEN s.wrong>0 THEN 0 WHEN s.lapses>0 THEN 1 ELSE 2 END),
                                         s.due ASC, RANDOM() LIMIT ?""", (uid, now(), *args, size))
                # 补充新题也要吃每日新题额度：智能复习同样不该一次塞进 100 道生题
                fill_n = min(size - len(rows), left_new)
                if fill_n > 0:
                    fill = q_all(f"""SELECT {SEL} {J}
                                    WHERE 1=1{cond} AND {NEW}{excl_clause} ORDER BY RANDOM() LIMIT ?""",
                                 (uid, *ea, fill_n))
                    rows += fill
            elif mode == "exam":
                # 模考组卷：从整个题库随机抽（含已学题）。
                # 以前 exam 走 new 分支，只抽「未学」题 —— 学到后期题库耗尽就组不出卷，
                # 而模考本来就是检验「已学得怎么样」，不该只考没见过的题。
                # 指定 region/year/paper 时不随机：整卷全取，再按卷面模块顺序排好。
                exact = bool(g("paper") or g("region") or g("year"))
                rows = q_all(f"""SELECT * FROM qdb.questions q
                                WHERE 1=1{cond} ORDER BY {'q.id' if exact else 'RANDOM()'} LIMIT ?""",
                             (*args, size))
                # 卷面顺序：政治理论 → 常识 → 言语 → 数量 → 判断 → 资料（同模块内按 id）
                rows.sort(key=exam_order_key)
            else:  # new / study
                rows = q_all(f"""SELECT {SEL} {J}
                                WHERE {NEW}{cond}{excl_clause} ORDER BY RANDOM() LIMIT ?""", (uid, *ea, size))
            if rows:
                # 资料分析整组带出（只在新题/智能复习里做，复习到期保持严格的到期口径）
                if mode in ("new", "study", "mix"):
                    rows = group_materials(rows, uid, size)
                ensure_srs_rows(uid, [r["qid"] for r in rows])   # 抽到的题补齐进度行（一次事务）
            cards = []
            for r in rows:
                c_ = clean_card(r, reveal=False)
                # is_new：让前端只把新题写进「近期已练」名单；无 srs_status 的分支（ids/material）按新题处理
                c_["is_new"] = (r["srs_status"] == "new") if "srs_status" in r.keys() else True
                cards.append(c_)
            # 复习页空了但学习步里的题几分钟后就到：告诉用户「稍等」，别让他以为题刷完了
            due_soon = 0
            if mode == "review" and not rows:
                soon_to = (datetime.datetime.now() + datetime.timedelta(minutes=30)).isoformat(timespec="seconds")
                due_soon = q_one(f"""SELECT COUNT(*) n FROM srs s WHERE s.user_id=?
                                     AND s.status!='new' AND s.due>? AND s.due<=?""",
                                 (uid, now(), soon_to))["n"]
            return self._send(200, {"mode": mode, "count": len(rows), "cards": cards,
                                    "limited": limited, "due_soon": due_soon,
                                    "quota": {"new": [used_new, cap_new],
                                              "review": [used_rev, cap_rev]}})

        if path == "/api/question":
            uid = need_uid(g("token"))
            r = q_one("SELECT * FROM qdb.questions WHERE id=?", (_int(g("id"), 0),))
            if not r:
                return self._send(404, {"error": "no such question"})
            srs = q_one("SELECT * FROM srs WHERE qid=? AND user_id=?", (r["qid"], uid))
            if not srs:   # 按需生成：直接看某题也补一条空白进度，详情页/收藏才能正常标状态
                ensure_srs_rows(uid, [r["qid"]])
                srs = q_one("SELECT * FROM srs WHERE qid=? AND user_id=?", (r["qid"], uid))
            if srs:
                srs["leech"] = fsrs.is_leech(srs.get("lapses"))
            return self._send(200, {"card": clean_card(r, reveal=True, uid=uid), "srs": srs})

        if path == "/api/search":
            # 全文检索：题干 / 解析 / 考点 / 分类。
            # ≥3 字符走 FTS5 trigram（毫秒级），更短的词退回 LIKE 全表扫（27k 行约 100~300ms）
            # —— trigram 最少要 3 个字符才能切出一个 token，「比重」这种两字查询它接不住。
            need_uid(g("token"))
            kw = (g("q") or "").strip()[:60]
            page = max(1, _int(g("page"), 1))
            size = max(1, min(50, _int(g("size"), 20)))
            cond, args = build_where(g("module"), g("category"), g("kadian"),
                                     g("region"), g("year"))
            if not kw:
                return self._send(200, {"total": 0, "page": page, "size": size,
                                        "rows": [], "mode": "empty", "q": "",
                                        "facets": corpus_facets()})
            kws = [p for p in re.split(r"\s+", kw) if p]
            expr = fts_expr(kw)
            rows, mode = [], "like"
            if expr:
                try:
                    total = q_one(f"""SELECT COUNT(*) n FROM qdb.questions_fts f
                                      JOIN qdb.questions q ON q.id=f.rowid
                                      WHERE f.questions_fts MATCH ?{cond}""",
                                  (expr, *args))["n"]
                    rows = q_all(f"""SELECT q.id, q.qid, q.module, q.category, q.region,
                                            q.year, q.kadian, q.answer, q.has_image,
                                            q.stem, q.analysis
                                     FROM qdb.questions_fts f
                                     JOIN qdb.questions q ON q.id=f.rowid
                                     WHERE f.questions_fts MATCH ?{cond}
                                     ORDER BY f.rank LIMIT ? OFFSET ?""",
                                 (expr, *args, size, (page - 1) * size))
                    mode = "fts"
                except Exception as e:
                    # 索引缺失 / 表达式不被接受 → 下面统一走 LIKE，不让搜索整个坏掉
                    print("[WARN] FTS 查询失败，退回 LIKE：", e)
                    rows = []
            if mode == "like":
                like = []
                for k in kws:
                    like += ["%" + k + "%"] * 3
                w = " AND ".join("(q.stem LIKE ? OR q.analysis LIKE ? OR q.kadian LIKE ?)"
                                 for _ in kws)
                cond2 = cond + " AND " + w
                total = q_one(f"SELECT COUNT(*) n FROM qdb.questions q WHERE 1=1{cond2}",
                              (*args, *like))["n"]
                rows = q_all(f"""SELECT q.id, q.qid, q.module, q.category, q.region,
                                        q.year, q.kadian, q.answer, q.has_image,
                                        q.stem, q.analysis
                                 FROM qdb.questions q WHERE 1=1{cond2}
                                 ORDER BY q.id LIMIT ? OFFSET ?""",
                             (*args, *like, size, (page - 1) * size))
            out = []
            for r in rows:
                # 命中位置优先报「题干」，其次「解析」，最后「考点」—— 用户最想看到的是题干
                frag, hit = highlight(r["stem"], kws), "题干"
                if "<mark>" not in frag:
                    f2 = highlight(r["analysis"], kws)
                    if "<mark>" in f2:
                        frag, hit = f2, "解析"
                    else:
                        f3 = highlight(r["kadian"] or "", kws)
                        if "<mark>" in f3:
                            frag, hit = f3, "考点"
                out.append({"id": r["id"], "qid": r["qid"], "module": r["module"],
                            "category": r["category"], "region": r["region"],
                            "year": r["year"], "kadian": r["kadian"],
                            "answer": r["answer"], "has_image": bool(r["has_image"]),
                            "hit": hit, "frag": frag})
            return self._send(200, {"total": total, "page": page, "size": size,
                                    "rows": out, "mode": mode, "q": kw,
                                    "facets": corpus_facets()})

        if path == "/api/browse":
            page = max(1, _int(g("page"), 1)); size = max(1, min(100, _int(g("size"), 25)))
            uid = need_uid(g("token"))
            cond, args = build_where(g("module"), g("category"), g("kadian"))
            region = g("region"); year = g("year"); kw = g("q")
            only = g("only")  # wrong | fav | mastered
            a2, b2 = list(args), list(args)
            if only == "wrong":
                cond += " AND s.wrong>0 AND IFNULL(s.wb_status,'active')='active'"
            elif only == "mastered":
                cond += " AND s.wrong>0 AND s.wb_status='cleared'"
            elif only == "fav":
                cond += " AND q.qid IN (SELECT qid FROM favorites WHERE user_id=?)"
                a2.append(uid); b2.append(uid)
            if region:
                cond += " AND q.region=?"; a2.append(region); b2.append(region)
            if year:
                cond += " AND q.year=?"; a2.append(year); b2.append(year)
            if kw:
                cond += " AND (q.stem LIKE ? OR q.kadian LIKE ?)"; a2 += ["%" + kw + "%"] * 2; b2 += ["%" + kw + "%"] * 2
            # LEFT JOIN：没进度行的题也列出（空白进度 = 新题），不再依赖预铺行
            total = q_one(f"""SELECT COUNT(*) n FROM qdb.questions q LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?
                              WHERE 1=1{cond}""", (uid, *b2))["n"]
            rows = q_all(f"""SELECT q.id,q.qid,q.module,q.category,q.kadian,q.region,q.year,q.answer,q.has_image,q.ask_model,
                            IFNULL(s.status,'new') status,s.due,s.interval,
                            IFNULL(s.correct,0) correct,IFNULL(s.wrong,0) wrong,
                            IFNULL(s.wb_status,'active') wb_status,
                            CASE WHEN f.qid IS NOT NULL THEN 1 ELSE 0 END fav
                            FROM qdb.questions q
                            LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?
                            LEFT JOIN favorites f ON f.qid=q.qid AND f.user_id=?
                            WHERE 1=1{cond}
                            ORDER BY q.module,q.category,q.year DESC LIMIT ? OFFSET ?""",
                         (uid, uid, *a2, size, (page - 1) * size))
            return self._send(200, {"total": total, "page": page, "size": size, "rows": rows})

        if path == "/api/kadian":
            cond, args = build_where(g("module"), g("category"), "")
            rows = q_all(f"""SELECT q.kadian kd, q.module m, q.category c, COUNT(*) n,
                            MIN(q.mother) mother
                            FROM qdb.questions q WHERE 1=1{cond}
                            GROUP BY q.kadian ORDER BY n DESC LIMIT ?""", (*args, _int(g("size"), 500)))
            return self._send(200, {"rows": rows})

        if path == "/api/facets":
            return self._send(200, {
                "regions": [r["region"] for r in q_all("SELECT DISTINCT region FROM qdb.questions WHERE region!='' ORDER BY region")],
                "years": [r["year"] for r in q_all("SELECT DISTINCT year FROM qdb.questions WHERE year!='' ORDER BY year DESC")],
            })

        if path == "/api/favs":
            uid = need_uid(g("token"))
            ids = [r["qid"] for r in q_all("SELECT qid FROM favorites WHERE user_id=?", (uid,))]
            return self._send(200, {"ids": ids})

        if path == "/api/heatmap":
            days = max(30, min(365, _int(g("days"), 120)))
            uid = need_uid(g("token"))
            rows = q_all("""SELECT date(ts) d, COUNT(*) n FROM reviews WHERE user_id=?
                            GROUP BY date(ts) ORDER BY d DESC LIMIT ?""", (uid, days))
            return self._send(200, {"days": [{"d": r["d"], "n": r["n"]} for r in reversed(rows)]})

        if path == "/api/streak":
            uid = need_uid(g("token"))
            dates = [r["d"] for r in q_all("""SELECT DISTINCT date(ts) d FROM reviews
                                              WHERE user_id=? ORDER BY d DESC""", (uid,))]
            dset = set(dates)
            cur = 0
            probe = datetime.date.today()
            # 今天没学也不断签：从昨天开始数
            if probe.isoformat() not in dset and dates:
                probe = probe - datetime.timedelta(days=1)
            while probe.isoformat() in dset:
                cur += 1
                probe -= datetime.timedelta(days=1)
            # best streak
            best = 0; run = 0; prev = None
            for d in sorted(dset):
                dt = datetime.date.fromisoformat(d)
                if prev and (dt - prev).days == 1:
                    run += 1
                else:
                    run = 1
                best = max(best, run); prev = dt
            try:
                goal = max(1, min(500, int(get_user_setting(uid, "daily_goal", "20") or 20)))
            except (TypeError, ValueError):
                goal = 20
            today_n = q_one("SELECT COUNT(DISTINCT qid) n FROM reviews WHERE user_id=? AND date(ts)=?",
                            (uid, today()))["n"]
            return self._send(200, {"current": cur, "best": best, "goal": goal, "today": today_n})

        if path == "/api/accuracy":
            uid = need_uid(g("token"))
            def agg(col):
                return q_all(f"""SELECT q.{col} k, COUNT(*) n, SUM(s.correct) c, SUM(s.wrong) w
                                FROM qdb.questions q JOIN srs s ON s.qid=q.qid AND s.user_id=?
                                WHERE s.status!='new' GROUP BY q.{col} HAVING n>=1 ORDER BY n DESC LIMIT 40""", (uid,))
            return self._send(200, {
                "module": agg("module"), "category": agg("category"),
                "region": agg("region"), "year": agg("year"),
            })

        if path == "/api/weak":
            uid = need_uid(g("token"))
            rows = q_all("""SELECT q.kadian kd, q.module m, q.category cat, COUNT(*) seen,
                            SUM(s.correct) c, SUM(s.wrong) w, SUM(s.lapses) lp, MIN(s.ease) ease
                            FROM qdb.questions q JOIN srs s ON s.qid=q.qid AND s.user_id=?
                            WHERE s.status!='new' GROUP BY q.kadian
                            HAVING seen>=1 AND (w>0 OR lp>0)
                            ORDER BY (CAST(w AS REAL)+lp)/seen DESC, ease ASC LIMIT 30""", (uid,))
            for r in rows:
                tot = (r["c"] or 0) + (r["w"] or 0)
                r["acc"] = round((r["c"] or 0) / tot * 100, 1) if tot else 0
            return self._send(200, {"rows": rows})

        if path == "/api/stats/forgetting":
            # 实测遗忘曲线 vs 模型预测（只统计间隔 ≥1 天的复习）
            uid = need_uid(g("token"))
            return self._send(200, insights.forgetting(q_all, uid,
                                                       days=max(30, _int(g("days"), 730))))

        if path == "/api/stats/calendar":
            # 每日目标达成日历（近 13 周）
            uid = need_uid(g("token"))
            return self._send(200, insights.calendar(q_all, uid,
                                                     days=max(14, min(371, _int(g("days"), 91)))))

        if path == "/api/stats/kadian-trend":
            # 考点正确率的周序列（题量最大的前 N 个考点）
            uid = need_uid(g("token"))
            return self._send(200, insights.kadian_trend(
                q_all, uid,
                weeks=max(4, min(52, _int(g("weeks"), 12))),
                top=max(1, min(12, _int(g("top"), 6)))))

        if path == "/api/fsrs":
            # 记忆曲线当前状态：目标保持率、参数来源、以及「够不够训练」的样本量
            uid = need_uid(g("token"))
            n_rev = q_one("SELECT COUNT(*) n FROM reviews WHERE user_id=?", (uid,))["n"]
            n_card = q_one("SELECT COUNT(DISTINCT qid) n FROM reviews WHERE user_id=?",
                           (uid,))["n"]
            # 可训练事件：同一道题里「间隔 ≥1 天」的复习。只有这些才含「记住了吗」的信息
            n_ev = q_one("""SELECT COUNT(*) n FROM reviews r
                            WHERE r.user_id=? AND r.grade IS NOT NULL AND EXISTS(
                              SELECT 1 FROM reviews p WHERE p.user_id=r.user_id
                                AND p.qid=r.qid AND p.ts < r.ts
                                AND julianday(r.ts)-julianday(p.ts) >= 1)""", (uid,))["n"]
            w, ret = user_fsrs(uid)
            return self._send(200, {
                "retention": ret,
                "default_retention": 0.9,
                "custom_w": w is not None,
                "w": list(w or fsrs.DEFAULT_W),
                "default_w": list(fsrs.DEFAULT_W),
                "reviews": n_rev, "cards": n_card, "trainable": n_ev,
                "min_events": 200,
            })

        if path == "/api/materials":
            # 材料组题：按材料（而不是按 material_ref）聚合。同一段材料被多份试卷复用时
            # n_paper > 1，点进去再按卷子选 —— 联考同题很常见，不区分会一次塞进几十题。
            size = max(1, min(120, _int(g("size"), 60)))
            page = max(1, _int(g("page"), 1))
            lo = max(1, _int(g("min"), 2))
            hi = max(lo, _int(g("max"), 8))
            if g("all") in ("1", "true"):
                lo, hi = 1, 10 ** 6
            kw = (g("q") or "").strip()
            where, args = "m.n_q BETWEEN ? AND ?", [lo, hi]
            if kw:
                where += " AND (m.title LIKE ? OR m.body LIKE ?)"
                args += ["%" + kw + "%", "%" + kw + "%"]
            total = q_one(f"SELECT COUNT(*) n FROM qdb.materials m WHERE {where}", args)["n"]
            rows = q_all(f"""SELECT m.mid, m.title, m.n_q, m.n_paper, m.has_image, m.body,
                                    (SELECT q.region FROM qdb.questions q
                                      WHERE q.material_id=m.mid LIMIT 1) region,
                                    (SELECT q.year FROM qdb.questions q
                                      WHERE q.material_id=m.mid LIMIT 1) year,
                                    (SELECT q.paper FROM qdb.questions q
                                      WHERE q.material_id=m.mid LIMIT 1) paper
                             FROM qdb.materials m WHERE {where}
                             ORDER BY m.n_q DESC, m.mid LIMIT ? OFFSET ?""",
                         args + [size, (page - 1) * size])
            out = []
            for r in rows:
                # 先剥离疑点/解析块，避免材料组列表页剧透答案
                snippet = re.sub(r"<[^>]+>", " ", strip_leak_blocks(r["body"] or ""))
                snippet = re.sub(r"\s+", " ", snippet).strip()[:90]
                out.append({"mid": r["mid"], "title": r["title"] or "", "n": r["n_q"],
                            "n_paper": r["n_paper"], "has_image": bool(r["has_image"]),
                            "snippet": snippet, "region": r["region"] or "",
                            "year": r["year"] or "", "paper": r["paper"] or ""})
            return self._send(200, {"total": total, "page": page, "size": size, "rows": out})

        if path == "/api/materials/one":
            # 某段材料被哪些试卷用到、每份卷子下有几道题
            need_uid(g("token"))
            mid = (g("mid") or "").strip()
            m = q_one("SELECT mid,title,n_q,n_paper,has_image FROM qdb.materials WHERE mid=?", (mid,))
            if not m:
                return self._send(404, {"error": "没有这段材料"})
            papers = q_all("""SELECT IFNULL(region,'') region, IFNULL(year,'') year,
                                     IFNULL(paper,'') paper, COUNT(*) n, MIN(id) first_id
                              FROM qdb.questions WHERE material_id=?
                              GROUP BY region, year, paper
                              ORDER BY year DESC, n DESC""", (mid,))
            return self._send(200, {"material": m, "papers": papers})

        if path == "/api/doubts":
            page = max(1, _int(g("page"), 1)); size = max(1, min(50, _int(g("size"), 20)))
            only = g("only")  # pending
            # 必须按当前账号过滤：doubt_status 的主键是 (qid,user_id)，
            # 少了 user_id 条件时，别人标的「已复核」会改变你的列表，同一题被多人标记还会产生重复行。
            uid = need_uid(g("token"))
            cond = "q.doubt!=''"; args = [uid]
            if only == "pending":
                cond += " AND (ds.status IS NULL OR ds.status='')"
            total = q_one(f"""SELECT COUNT(*) n FROM qdb.questions q
                             LEFT JOIN doubt_status ds ON ds.qid=q.qid AND ds.user_id=?
                             WHERE {cond}""", args)["n"]
            rows = q_all(f"""SELECT q.id,q.qid,q.module,q.category,q.kadian,q.region,q.year,q.doubt,
                            ds.status ds_status, ds.note ds_note
                            FROM qdb.questions q
                            LEFT JOIN doubt_status ds ON ds.qid=q.qid AND ds.user_id=?
                            WHERE {cond} ORDER BY q.module,q.category LIMIT ? OFFSET ?""",
                         args + [size, (page - 1) * size])
            return self._send(200, {"total": total, "page": page, "size": size, "rows": rows})

        if path == "/api/exam/history":
            uid = need_uid(g("token"))
            hid = _int(g("id"), 0)
            if hid:
                # 单次成绩详情：返回当时的答题卡快照，可回看「哪题选了什么」
                r = q_one("SELECT * FROM exam_history WHERE id=? AND user_id=?", (hid, uid))
                if not r:
                    return self._send(404, {"error": "没有这条模考记录"})
                for k in ("detail", "blueprint"):
                    try:
                        r[k] = json.loads(r[k]) if r.get(k) else None
                    except Exception:
                        r[k] = None
                return self._send(200, {"row": r})
            rows = q_all("""SELECT id,title,total,correct,score,duration,ts,paper,blueprint
                            FROM exam_history WHERE user_id=? ORDER BY id DESC LIMIT 30""", (uid,))
            for r in rows:
                # 列表只需要知道「这卷是不是整卷真题、按什么口径算的分」
                try:
                    bp = json.loads(r["blueprint"]) if r.get("blueprint") else None
                except Exception:
                    bp = None
                r["blueprint"] = {"score_mode": (bp or {}).get("score_mode", "weight"),
                                  "paper": (bp or {}).get("paper") or r.get("paper") or ""} if bp else None
            return self._send(200, {"rows": rows})

        if path == "/api/exam/papers":
            # 可一键组卷的真题整卷清单。只列题量 ≥20 的，零散的单题不成卷。
            need_uid(g("token"))
            rows = q_all("""SELECT region, year, paper, COUNT(*) n
                            FROM qdb.questions
                            WHERE paper IS NOT NULL AND paper<>''
                            GROUP BY region, year, paper HAVING n>=20
                            ORDER BY year DESC, region, paper""")
            return self._send(200, {"rows": rows})

        if path == "/api/exam/resume":
            uid = need_uid(g("token"))
            r = q_one("SELECT payload,updated FROM exam_progress WHERE user_id=?", (uid,))
            if not r:
                return self._send(200, {"ok": True, "progress": None})
            try:
                payload = json.loads(r["payload"])
            except Exception:
                return self._send(200, {"ok": True, "progress": None})
            # 超过 6 小时未动的卷视为放弃：没人会隔天接着做一张行测卷，
            # 留着只会让人以为「有任务没完成」。
            try:
                age = (datetime.datetime.now()
                       - datetime.datetime.fromisoformat(r["updated"])).total_seconds()
            except Exception:
                age = 0
            if age > 6 * 3600:
                db().execute("DELETE FROM exam_progress WHERE user_id=?", (uid,)); db().commit()
                return self._send(200, {"ok": True, "progress": None})
            payload["updated"] = r["updated"]
            return self._send(200, {"ok": True, "progress": payload})

        # ---------- 账号 ----------
        if path == "/api/users":
            # 仅返回「当前登录者自己」的信息；不再列出全部账号，避免泄露他人昵称
            uid = need_uid(g("token"))
            u = q_one("SELECT id,name,username,anon,created FROM users WHERE id=?", (uid,))
            return self._send(200, {"users": [u] if u else [], "me": u, "max": 0})
        if path == "/api/auth/me":
            uid = auth_uid(g("token"))
            if not uid:
                return self._send(200, {"ok": False})
            u = q_one("SELECT id,name,username,anon FROM users WHERE id=?", (uid,))
            return self._send(200, {"ok": True, "user": u})

        # ---------- 功能1：错题本统计 ----------
        if path == "/api/wrongbook/stats":
            uid = need_uid(g("token"))
            total = q_one("SELECT COUNT(*) n FROM srs WHERE user_id=? AND wrong>0", (uid,))["n"]
            mastered = q_one("""SELECT COUNT(*) n FROM srs WHERE user_id=? AND wrong>0
                                AND wb_status='cleared'""", (uid,))["n"]
            return self._send(200, {"total": total, "mastered": mastered, "pending": total - mastered})

        # ---------- 功能4：题干关键词搜题 ----------
        if path == "/api/search":
            uid = need_uid(g("token"))
            kw = (g("q") or "").strip()
            size = max(1, min(60, _int(g("size"), 30)))
            if not kw:
                return self._send(200, {"total": 0, "rows": []})
            cond, args = build_where(g("module"), g("category"), "")
            like, pre = "%" + kw + "%", kw + "%"
            total = q_one(f"""SELECT COUNT(*) n FROM qdb.questions q LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?
                              WHERE (q.stem LIKE ? OR q.kadian LIKE ?){cond}""",
                          (uid, like, like, *args))["n"]
            rows = q_all(f"""SELECT q.id,q.qid,q.module,q.category,q.kadian,q.region,q.year,q.stem,
                                    q.answer,q.ask_model,s.wrong,IFNULL(s.status,'new') status,
                                    (SELECT 1 FROM favorites f WHERE f.qid=q.qid AND f.user_id=?) fav
                             FROM qdb.questions q LEFT JOIN srs s ON s.qid=q.qid AND s.user_id=?
                             WHERE (q.stem LIKE ? OR q.kadian LIKE ?){cond}
                             ORDER BY (CASE WHEN q.stem LIKE ? THEN 0 ELSE 1 END), q.id LIMIT ?""",
                         (uid, uid, like, like, *args, pre, size))
            out = []
            for r in rows:
                d = {k: r[k] for k in ("id", "qid", "module", "category", "kadian",
                                       "region", "year", "answer", "wrong", "status", "fav")}
                d["snippet"] = plain_text(r["stem"], 20)      # 题干前 20 字摘要
                out.append(d)
            return self._send(200, {"total": total, "rows": out})

        # ---------- 功能5：Markdown 导出 ----------
        if path == "/api/export/wrongbook":
            uid = need_uid(g("token"))
            rows = q_all("""SELECT q.id,q.qid,q.module,q.category,q.kadian,q.stem,q.options,q.answer,
                                   q.analysis,q.reasoning,q.fastest,q.pitfalls,
                                   s.wrong,s.correct,s.last_choice,s.wb_status
                            FROM qdb.questions q JOIN srs s ON s.qid=q.qid AND s.user_id=?
                            WHERE s.wrong>0 ORDER BY q.module, s.wrong DESC, q.id""", (uid,))
            bymod = {}
            for r in rows:
                bymod.setdefault(r["module"] or "未分类", []).append(r)
            L = [f"# 错题本 · {today()}", "",
                 f"> 共 {len(rows)} 题 · 待重练 {sum(1 for r in rows if (r['wb_status'] or 'active') != 'cleared')} "
                 f"· 已掌握 {sum(1 for r in rows if r['wb_status'] == 'cleared')}", ""]
            for mod, items in bymod.items():
                L.append(f"## {mod}（{len(items)} 题）")
                for i, r in enumerate(items, 1):
                    L.append(f"\n### {i}. {plain_text(r['kadian'], 40) or '未命名考点'}")
                    L.append(f"- **题干**：{plain_text(r['stem'], 300)}")
                    try:
                        opts = json.loads(r["options"] or "[]")
                    except Exception:
                        opts = []
                    if opts:
                        L.append("- **选项**：" + " / ".join(
                            f"{o.get('key','')}. {plain_text(o.get('html') or o.get('label',''), 60)}" for o in opts))
                    L.append(f"- **你的答案**：{r['last_choice'] or '—'}")
                    L.append(f"- **正确答案**：{r['answer'] or '—'}")
                    L.append(f"- **错误次数**：{r['wrong'] or 0}　**答对次数**：{r['correct'] or 0}")
                    L.append(f"- **状态**：{'✅ 已掌握（已移出待重练）' if r['wb_status']=='cleared' else '🔁 待重练'}")
                    if r["analysis"]:
                        L.append(f"- **官方解析**：{plain_text(r['analysis'], 500)}")
                    elif r["reasoning"]:
                        L.append(f"- **推理链**：{plain_text(r['reasoning'], 500)}")
                    if r["pitfalls"]:
                        L.append(f"- **易错点**：{plain_text(r['pitfalls'], 300)}")
                    L.append(f"- [查看详情](#/detail?id={r['id']})")
            return self._send(200, {"filename": f"错题本_{today().replace('-','')}.md",
                                    "count": len(rows), "text": "\n".join(L) + "\n"})

        if path == "/api/export/notes":
            uid = need_uid(g("token"))
            rows = q_all("""SELECT q.id,q.qid,q.module,q.kadian,q.stem,n.text,n.updated
                            FROM notes n JOIN qdb.questions q ON q.qid=n.qid
                            WHERE n.user_id=? AND TRIM(IFNULL(n.text,''))!=''
                            ORDER BY q.module, n.updated DESC""", (uid,))
            bymod = {}
            for r in rows:
                bymod.setdefault(r["module"] or "未分类", []).append(r)
            L = [f"# 我的笔记 · {today()}", "", f"> 共 {len(rows)} 条笔记", ""]
            for mod, items in bymod.items():
                L.append(f"## {mod}（{len(items)} 条）")
                for i, r in enumerate(items, 1):
                    L.append(f"\n### {i}. {plain_text(r['kadian'], 40) or '未命名考点'}")
                    L.append(f"- **题干摘要**：{plain_text(r['stem'], 80)}")
                    L.append(f"- **更新时间**：{r['updated'] or '—'}")
                    L.append(f"\n{r['text']}\n")
            return self._send(200, {"filename": f"我的笔记_{today().replace('-','')}.md",
                                    "count": len(rows), "text": "\n".join(L) + "\n"})

        return self._send(404, {"error": "no api"})

    # ---------- POST API ----------
    def _apply_grade(self, eqid, grade, uid=DEFAULT_UID, timeout=0, choice=None):
        """写入一次评分。含错题本状态机：连续 2 次自评「一般/熟悉」自动移出错题本。"""
        st = q_one("SELECT * FROM srs WHERE qid=? AND user_id=?", (eqid, uid))
        if not st:
            return None
        before = st["interval"]
        w, ret = user_fsrs(uid)
        new = fsrs.grade_state(st, grade, w=w, retention=ret)
        correct = 1 if grade >= 3 else 0
        wrong_now = (st["wrong"] or 0) + (0 if correct else 1)
        streak = st["wb_streak"] or 0
        wb = st["wb_status"] or "active"
        if wrong_now > 0:                      # 只有错过题的题才在错题本里
            if correct and grade >= 4:         # 一般(4) / 熟悉(5)
                streak += 1
                if streak >= 2:
                    wb = "cleared"             # 连续两次掌握 → 移出错题本
            else:
                streak = 0
                wb = "active"                  # 又答错/遗忘 → 回到待重练
        # 客观对错：选项是否等于答案。多选答案（如 'ABD'）与空答案不参与 ——
        # 前端只让选一个键，拿它比多选答案永远是错，会把「自评偏差」统计灌成噪声。
        ic = None
        if choice:
            ans = (q_one("SELECT answer FROM qdb.questions WHERE qid=?", (eqid,)) or {}).get("answer") or ""
            ans = str(ans).strip().upper()
            if len(ans) == 1:
                ic = 1 if str(choice).strip().upper()[:1] == ans else 0
        db().execute("""UPDATE srs SET status=?,ease=?,interval=?,repetitions=?,lapses=?,due=?,
                        last_review=?, correct=correct+?, wrong=wrong+?, wb_status=?, wb_streak=?,
                        last_choice=COALESCE(?,last_choice), step=?, stability=?, difficulty=?,
                        is_correct=COALESCE(?,is_correct)
                        WHERE qid=? AND user_id=?""",
                     (new["status"], new["ease"], new["interval"], new["repetitions"], new["lapses"],
                      new["due"], now(), correct, 0 if correct else 1, wb, streak, choice,
                      new.get("step") or 0, new.get("stability"), new.get("difficulty"),
                      ic, eqid, uid))
        db().execute("""INSERT INTO reviews(qid,user_id,grade,ts,interval_before,interval_after,ease,timeout,prev_json,is_correct)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",
                     (eqid, uid, grade, now(), before, new["interval"], new["ease"],
                      1 if timeout else 0, json.dumps(_srs_snapshot(st), ensure_ascii=False), ic))
        return new

    def api_grade(self, p):
        try:
            qid_int = int(p.get("id")); grade = int(p.get("grade"))
        except Exception:
            return self._send(400, {"error": "id/grade required"})
        uid = need_uid(p.get("token"))
        timeout = 1 if p.get("timeout") else 0
        choice = (p.get("choice") or "").strip()[:4] or None
        eqid = resolve_qid(qid_int)
        if not eqid:
            return self._send(404, {"error": "no such question"})
        st = q_one("SELECT * FROM srs WHERE qid=? AND user_id=?", (eqid, uid))
        if not st:   # 按需生成：极端情况下（旧缓存页面、外部写入）也能正常评分
            ensure_srs_rows(uid, [eqid])
            st = q_one("SELECT * FROM srs WHERE qid=? AND user_id=?", (eqid, uid))
        with _LOCK:
            new = self._apply_grade(eqid, grade, uid, timeout, choice)
            db().commit()
        return self._send(200, {"ok": True, "eqid": eqid, **(new or {})})

    UNDO_WINDOW = 180   # 秒：只允许撤销最近的评分，避免翻旧账把历史状态改乱

    def api_grade_undo(self, p):
        """撤销最近一次评分：用 reviews.prev_json 里的快照把 srs 原样写回，并删掉那条流水。
        用于误点「忘记/熟悉」——立即切题后已看不到原题，没有撤销就只能靠再练一次纠正。"""
        uid = need_uid(p.get("token"))
        eqid = None
        if p.get("id"):
            try:
                eqid = resolve_qid(int(p.get("id")))
            except (TypeError, ValueError):
                eqid = None
        with _LOCK:
            if eqid:
                row = q_one("""SELECT * FROM reviews WHERE user_id=? AND qid=? AND prev_json IS NOT NULL
                               ORDER BY id DESC LIMIT 1""", (uid, eqid))
            else:
                row = q_one("""SELECT * FROM reviews WHERE user_id=? AND prev_json IS NOT NULL
                               ORDER BY id DESC LIMIT 1""", (uid,))
            if not row:
                return self._send(400, {"error": "没有可撤销的评分"})
            try:
                ts = datetime.datetime.fromisoformat(row["ts"])
                too_old = (datetime.datetime.now() - ts).total_seconds() > self.UNDO_WINDOW
            except Exception:
                too_old = True
            if too_old:
                return self._send(400, {"error": "这条评分已超过可撤销时间"})
            try:
                prev = json.loads(row["prev_json"])
            except Exception:
                return self._send(400, {"error": "评分快照已损坏，无法撤销"})
            db().execute("""UPDATE srs SET status=?,ease=?,interval=?,repetitions=?,lapses=?,due=?,
                            last_review=?,correct=?,wrong=?,wb_status=?,wb_streak=?,last_choice=?,
                            step=?,stability=?,difficulty=?,is_correct=?
                            WHERE qid=? AND user_id=?""",
                         (prev.get("status") or "new", prev.get("ease") or 2.5,
                          prev.get("interval") or 0, prev.get("repetitions") or 0,
                          prev.get("lapses") or 0, prev.get("due"), prev.get("last_review"),
                          prev.get("correct") or 0, prev.get("wrong") or 0,
                          prev.get("wb_status") or "active", prev.get("wb_streak") or 0,
                          prev.get("last_choice"), prev.get("step") or 0,
                          prev.get("stability"), prev.get("difficulty"), prev.get("is_correct"),
                          row["qid"], uid))
            db().execute("DELETE FROM reviews WHERE id=?", (row["id"],))
            db().commit()
        return self._send(200, {"ok": True, "qid": row["qid"], "grade": row["grade"],
                                "restored": {k: prev.get(k) for k in ("status", "due", "interval")}})

    def api_note(self, p):
        eqid = resolve_qid(int(p.get("id", 0)))
        if not eqid:
            return self._send(404, {"error": "no question"})
        uid = need_uid(p.get("token"))
        text = (p.get("text") or "").strip()
        if len(text) > 2000:
            return self._send(400, {"error": "笔记最多 2000 字"})
        with _LOCK:
            if text:
                db().execute("INSERT OR REPLACE INTO notes(qid,user_id,text,updated) VALUES(?,?,?,?)",
                             (eqid, uid, text, now()))
            else:
                db().execute("DELETE FROM notes WHERE qid=? AND user_id=?", (eqid, uid))
            db().commit()
        return self._send(200, {"ok": True, "text": text})

    def api_fav(self, p):
        eqid = resolve_qid(int(p.get("id", 0)))
        if not eqid:
            return self._send(404, {"error": "no question"})
        uid = need_uid(p.get("token"))
        on = bool(p.get("on"))
        ensure_srs_rows(uid, [eqid])   # 没进度行就补一条，保证后续评分/错题本可用
        with _LOCK:
            if on:
                db().execute("INSERT OR IGNORE INTO favorites(qid,user_id,added) VALUES(?,?,?)", (eqid, uid, now()))
            else:
                db().execute("DELETE FROM favorites WHERE qid=? AND user_id=?", (eqid, uid))
            db().commit()
        return self._send(200, {"ok": True, "on": on})

    def api_goal(self, p):
        # 按账号隔离 + 验 token + 值域严格校验（旧实现不验 token、写全局 key，
        # 谁都能 POST 改掉所有人的目标）
        uid = need_uid(p.get("token"))
        raw = p.get("value")
        v = None
        if isinstance(raw, int) and not isinstance(raw, bool):
            v = raw
        elif isinstance(raw, str) and re.fullmatch(r"\d{1,4}", raw.strip()):
            v = int(raw.strip())
        if v is None:
            return self._send(400, {"error": "目标必须是 1~500 的整数"})
        if v < 1 or v > 500:
            return self._send(400, {"error": "目标必须在 1~500 之间"})
        with _LOCK:
            set_user_setting(uid, "daily_goal", v)
            db().commit()
        return self._send(200, {"ok": True, "goal": v})

    def api_limits(self, p):
        """保存每日新题 / 复习上限。0 = 不限量。上限按账号隔离。"""
        uid = need_uid(p.get("token"))
        out = {}
        with _LOCK:
            for key, hi in (("daily_new", 300), ("daily_review", 2000)):
                if key in p:
                    v = max(0, min(hi, _int(p.get(key), 0)))
                    set_user_setting(uid, key, v)
                    out[key] = v
            db().commit()
        return self._send(200, {"ok": True, **out})

    def api_fsrs(self, p):
        """记忆曲线设置：目标保持率 / 清掉训练出来的自定义参数。

        两者都按账号隔离（`fsrs_retention:<uid>` / `fsrs_w:<uid>`）；
        没设过的账号回退到旧全局键，再回退到官方默认（见 user_fsrs）。
        """
        uid = need_uid(p.get("token"))
        if p.get("reset_w"):
            with _LOCK:
                db().execute("DELETE FROM settings WHERE key=?", ("fsrs_w:" + uid,))
                db().commit()
            return self._send(200, {"ok": True, "custom_w": False,
                                    "retention": user_fsrs(uid)[1]})
        if "retention" in p:
            try:
                v = float(p.get("retention"))
            except (TypeError, ValueError):
                return self._send(400, {"error": "retention 需要是数字"})
            if not (0.70 <= v <= 0.97):
                return self._send(400, {"error": "保持率请取 0.70–0.97 之间"})
            with _LOCK:
                set_user_setting(uid, "fsrs_retention", round(v, 3))
                db().commit()
            return self._send(200, {"ok": True, "retention": round(v, 3)})
        return self._send(400, {"error": "nothing to do"})

    def api_doubt(self, p):
        eqid = resolve_qid(int(p.get("id", 0)))
        if not eqid:
            return self._send(404, {"error": "no question"})
        uid = need_uid(p.get("token"))
        status = (p.get("status") or "").strip()
        note = (p.get("note") or "").strip()
        with _LOCK:
            if status or note:
                db().execute("INSERT OR REPLACE INTO doubt_status(qid,user_id,status,note,updated) VALUES(?,?,?,?,?)",
                             (eqid, uid, status, note, now()))
            else:
                db().execute("DELETE FROM doubt_status WHERE qid=? AND user_id=?", (eqid, uid))
            db().commit()
        return self._send(200, {"ok": True, "status": status})

    def api_exam_save(self, p):
        """断点续考：把进行中的卷存到服务端（换设备/关浏览器都能接着做）。

        只存「题号 + 选了什么 + 截止时间戳」，不存题干材料 —— 重开时按 id 重新取题，
        避免一次塞进几百 KB 的 HTML（也顺带保证题干是库里的最新版本）。
        """
        uid = need_uid(p.get("token"))
        payload = p.get("payload")
        if not isinstance(payload, dict) or not payload.get("items"):
            return self._send(400, {"error": "没有可保存的进度"})
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw) > 600 * 1024:
            return self._send(413, {"error": "进度太大，无法保存"})
        with _LOCK:
            db().execute("INSERT OR REPLACE INTO exam_progress(user_id,payload,updated) VALUES(?,?,?)",
                         (uid, raw, now()))
            db().commit()
        return self._send(200, {"ok": True})

    def api_exam_discard(self, p):
        uid = need_uid(p.get("token"))
        db().execute("DELETE FROM exam_progress WHERE user_id=?", (uid,))
        db().commit()
        return self._send(200, {"ok": True})

    def api_exam_submit(self, p):
        # 信任边界：服务端按题库答案判分 + 卷级幂等 + 输入校验。
        # 前端只提交每题 choice（A/B/C/D）；correct / 得分 / SRS / 错题本全由服务端算，
        # 伪造 correct 字段一律忽略（旧实现信 it["correct"]，改一下请求就能刷满分）。
        uid = need_uid(p.get("token"))

        ekey = (p.get("exam_key") or "").strip()
        if not ekey or not _UUID_RE.match(ekey):
            return self._send(400, {"error": "invalid exam_key"})

        items = p.get("items")
        if not isinstance(items, list) or not (1 <= len(items) <= 200):
            return self._send(400, {"error": "items 必须是 1~200 条的数组"})
        try:
            title = (p.get("title") or "模拟考试").strip()[:40]
            duration = int(p.get("duration") or 0)
        except (TypeError, ValueError):
            return self._send(400, {"error": "invalid duration"})
        if duration < 0 or duration > 86400:
            return self._send(400, {"error": "duration 超出范围"})
        score_mode = "even" if (p.get("score_mode") or "weight") == "even" else "weight"

        # 幂等：同一张卷已交过 → 直接返回原结果，不重复判分/写库（防连点、防重试双计）
        prior = q_one("SELECT result FROM exam_submissions WHERE user_id=? AND exam_key=?", (uid, ekey))
        if prior:
            try:
                result = json.loads(prior["result"])
            except Exception:
                result = {}
            return self._send(200, {**result, "duplicate": True})

        # 逐题解析 + 校验：id 必须存在、不重复、choice 合法；答案从题库读，不信客户端
        parsed = []      # (id_int, eqid, answered, choice, answer, ok, timeout)
        seen = set()
        for it in items:
            if not isinstance(it, dict):
                return self._send(400, {"error": "item 格式非法"})
            try:
                id_int = int(it.get("id", 0) or 0)
            except (TypeError, ValueError):
                return self._send(400, {"error": "item id 非法"})
            row = q_one("SELECT qid,answer FROM qdb.questions WHERE id=?", (id_int,))
            if not row:
                return self._send(404, {"error": "题目不存在"})
            eqid = row["qid"]
            if eqid in seen:
                return self._send(400, {"error": "交卷题目重复"})
            seen.add(eqid)
            ans = str(row["answer"] or "").strip().upper()
            raw_choice = it.get("choice")
            # 未作答：choice 缺省/空，或显式 answered=False / 0 → 记未作答（计 0 分、不碰 SRS）
            ansd = (it.get("answered") is not False and it.get("answered") not in (0, "0")
                    and raw_choice not in (None, ""))
            choice = ""
            if ansd:
                if not isinstance(raw_choice, str):
                    return self._send(400, {"error": "choice 非法"})
                choice = raw_choice.strip().upper()
                if choice not in ("A", "B", "C", "D"):
                    return self._send(400, {"error": "choice 必须是 A/B/C/D"})
            ok = bool(ansd and ans and choice == ans)
            parsed.append((id_int, eqid, ansd, choice, ans, ok, 1 if it.get("timeout") else 0))

        total = len(parsed)
        correct = sum(1 for x in parsed if x[5])
        # answered=False 表示「跳过没做」：仍计入总分（模考就是按卷面算分），
        # 但不写记忆曲线 —— 跳过不等于遗忘，按「忘记」记账会平白把间隔打回起点。
        ensure_srs_rows(uid, [x[1] for x in parsed if x[2]])   # 只给真做过的题补行

        # 模块归属由服务端查库决定，不信前端传的 module
        mods = {}
        live = [x[1] for x in parsed]
        for i in range(0, len(live), 400):
            chunk = live[i:i + 400]
            for r in q_all("SELECT qid,module FROM qdb.questions WHERE qid IN (%s)"
                           % ",".join("?" * len(chunk)), chunk):
                mods[r["qid"]] = r["module"]

        scored, detail, by_mod = [], [], {}
        with _LOCK:
            # 锁内再查一次：并发重复交卷时只有一个请求真正判分
            prior = q_one("SELECT result FROM exam_submissions WHERE user_id=? AND exam_key=?", (uid, ekey))
            if prior:
                try:
                    result = json.loads(prior["result"])
                except Exception:
                    result = {}
                return self._send(200, {**result, "duplicate": True})
            for id_int, eqid, ansd, choice, ans, ok, timeout in parsed:
                m = mods.get(eqid) or "未分类"
                scored.append({"module": m, "correct": ok})
                detail.append({"id": id_int, "qid": eqid, "module": m,
                               "chosen": choice, "answer": ans,
                               "correct": ok, "answered": ansd})
                b = by_mod.setdefault(m, {"n": 0, "correct": 0, "answered": 0})
                b["n"] += 1
                b["answered"] += 1 if ansd else 0
                b["correct"] += 1 if ok else 0
                if not ansd:
                    continue
                self._apply_grade(eqid, 4 if ok else 1, uid, timeout)
            score = score_exam(scored, score_mode)
            # 模块明细按卷面顺序给出，前端直接渲染成绩单
            breakdown = [dict(by_mod[m], module=m,
                              weight=round(module_weight(m), 2),
                              score=score_exam([x for x in scored if x["module"] == m], "weight"))
                         for m in sorted(by_mod, key=module_rank)]
            paper = (p.get("paper") or "").strip()[:120]
            blueprint = json.dumps({"score_mode": score_mode, "paper": paper,
                                    "order": MODULE_ORDER, "modules": by_mod},
                                   ensure_ascii=False)
            cur = db().execute("""INSERT INTO exam_history(title,total,correct,score,duration,ts,user_id,
                                                          paper,blueprint,detail)
                                  VALUES(?,?,?,?,?,?,?,?,?,?)""",
                               (title, total, correct, score, duration, now(), uid,
                                paper, blueprint, json.dumps(detail, ensure_ascii=False)))
            hid = cur.lastrowid
            result = {"ok": True, "id": hid, "total": total, "correct": correct,
                      "score": score, "score_mode": score_mode, "breakdown": breakdown}
            db().execute("""INSERT OR REPLACE INTO exam_submissions(exam_key,user_id,result,ts)
                            VALUES(?,?,?,?)""",
                         (ekey, uid, json.dumps(result, ensure_ascii=False), now()))
            db().execute("DELETE FROM exam_progress WHERE user_id=?", (uid,))   # 交卷即清存档
            db().commit()
        return self._send(200, result)


    # ---------- 账号：注册 / 登录 / 退出 / 密码 ----------
    def _new_uid(self):
        """生成新账号 id（不限制账号数量）。"""
        return "u" + secrets.token_hex(8)

    def _issue(self, uid):
        """签发新 token 并返回账号公开信息。"""
        tok = new_token()
        try:
            db().execute("UPDATE users SET token=? WHERE id=?", (tok, uid))
            db().commit()
        except Exception:
            db().rollback()
            raise
        r = q_one("SELECT id,name,username,anon FROM users WHERE id=?", (uid,))
        return {"ok": True, "token": tok, "user": {"id": r["id"], "name": r["name"], "username": r["username"], "anon": bool(r["anon"])}}

    def api_auth_register(self, p):
        # 自助注册已关闭（默认）：直接拒绝，提示发邮件申请。
        # 想临时放开：KAOGONG_ALLOW_REGISTER=1 启动服务。
        if not ALLOW_SELF_REGISTER:
            return self._send(403, {"error": REGISTER_CLOSED_MSG, "register_closed": True,
                                    "contact": REGISTER_CONTACT})
        # 注册限流：同 IP 10 分钟内最多 20 次，防止脚本批量灌账号撑爆 users.db
        rk = "reg:" + self._client_ip()
        if not rate_ok(rk, 20):
            return self._send(429, {"error": "注册过于频繁，请稍后再试"})
        username = (p.get("username") or "").strip()
        name = (p.get("name") or username).strip()[:12]
        pw = p.get("password") or ""
        if len(username) < 2 or len(username) > 20:
            rate_fail(rk)
            return self._send(400, {"error": "用户名需 2-20 个字符"})
        if not re.fullmatch(r"[\w一-龥\-]+", username):
            rate_fail(rk)
            return self._send(400, {"error": "用户名仅支持中文、字母、数字、下划线、连字符"})
        if len(pw) < 6:
            rate_fail(rk)
            return self._send(400, {"error": "密码至少 6 位"})
        if q_one("SELECT 1 FROM users WHERE username=?", (username,)):
            rate_fail(rk)
            return self._send(400, {"error": "该用户名已被注册，换一个试试"})
        uid = self._new_uid()
        with _LOCK:
            try:
                db().execute("INSERT INTO users(id,name,username,pw_hash,token,created) VALUES(?,?,?,?,?,?)",
                             (uid, name or username, username, pw_hash(pw), "", now()))
                init_user_srs(uid)      # 新账号初始化一套空白进度
                db().commit()
            except Exception:
                db().rollback()     # 失败整体回滚，不留半截账号
                raise
        return self._send(200, self._issue(uid))

    def api_auth_login(self, p):
        # 登录限流，两级计数：
        #   ① 同 IP 10 分钟内最多 20 次失败 —— 挡「换着用户名撞库」
        #   ② 同 IP + 同用户名最多 10 次      —— 挡「盯一个账号爆破」
        # 只按 IP 计数会让别人在同一出口 IP 上试错就把你锁死；加上账号维度后，
        # 正常用户换网络/换设备仍能登录。成功登录只清 ②，①保留继续累计。
        ip = self._client_ip()
        username = (p.get("username") or "").strip()
        rk_ip = "login-ip:" + ip
        rk_user = "login-acc:" + ip + ":" + username
        if not rate_ok(rk_ip, 20) or not rate_ok(rk_user, 10):
            return self._send(429, {"error": "登录尝试过于频繁，请 10 分钟后再试"})

        def _bad():
            rate_fail(rk_ip)
            rate_fail(rk_user)
            time.sleep(0.25)          # 拖慢在线爆破的吞吐
            return self._send(401, {"error": "用户名或密码错误"})

        pw = p.get("password") or ""
        r = q_one("SELECT * FROM users WHERE username=?", (username,))
        if not r:
            return _bad()
        if not r["pw_hash"]:
            # 老账号尚未设置密码：提示前端进入「补设密码」流程
            return self._send(200, {"ok": False, "need_password": True, "username": username})
        if not pw_verify(pw, r["pw_hash"]):
            return _bad()
        rate_clear(rk_user)
        return self._send(200, self._issue(r["id"]))

    def api_auth_logout(self, p):
        tok = (p.get("token") or "").strip()
        if tok:
            with _LOCK:
                u = q_one("SELECT id,anon FROM users WHERE token=?", (tok,))
                if u and u["anon"]:
                    # 游客账号：退出即彻底清除，不留痕迹
                    for t in ("srs", "reviews", "notes", "favorites", "doubt_status", "exam_history", "exam_progress"):
                        db().execute(f"DELETE FROM {t} WHERE user_id=?", (u["id"],))
                    db().execute("DELETE FROM users WHERE id=?", (u["id"],))
                else:
                    db().execute("UPDATE users SET token='' WHERE token=?", (tok,))
                db().commit()
        return self._send(200, {"ok": True})

    def api_auth_guest(self, p):
        """游客模式（匿名）：免注册，自动生成仅本浏览器可见的云端身份。
        数据落服务端但与该 token 绑定；换浏览器/清缓存即新身份，彼此隔离。
        默认已关闭（ALLOW_GUEST=0），直接返回 403，防止绕过前端刷匿名账号。"""
        if not ALLOW_GUEST:
            return self._send(403, {"error": GUEST_CLOSED_MSG, "guest_closed": True,
                                   "contact": REGISTER_CONTACT})
        # 每次调用都会写一行账号，限制频率避免被脚本刷爆 users.db
        rk = "guest:" + self._client_ip()
        if not rate_ok(rk, 30):
            return self._send(429, {"error": "创建游客身份过于频繁，请稍后再试"})
        rate_fail(rk)
        uid = self._new_uid()
        suffix = ''.join(secrets.choice("0123456789") for _ in range(4))
        username = "游客" + suffix
        while q_one("SELECT 1 FROM users WHERE username=?", (username,)):
            suffix = ''.join(secrets.choice("0123456789") for _ in range(4))
            username = "游客" + suffix
        with _LOCK:
            try:
                db().execute("INSERT INTO users(id,name,username,pw_hash,token,created,anon) VALUES(?,?,?,?,?,?,1)",
                             (uid, username, username, None, "", now()))
                init_user_srs(uid)
                db().commit()
            except Exception:
                db().rollback()
                raise
        return self._send(200, self._issue(uid))

    def api_auth_upgrade(self, p):
        """游客账号升级为正式账号：设定用户名 + 密码，解除匿名。"""
        uid = need_uid(p.get("token"))
        r = q_one("SELECT * FROM users WHERE id=?", (uid,))
        if not r["anon"]:
            return self._send(400, {"error": "该账号已是正式账号"})
        username = (p.get("username") or "").strip()
        pw = p.get("password") or ""
        if len(username) < 2 or len(username) > 20:
            return self._send(400, {"error": "用户名需 2-20 个字符"})
        if not re.fullmatch(r"[\w一-龥\-]+", username):
            return self._send(400, {"error": "用户名仅支持中文、字母、数字、下划线、连字符"})
        if len(pw) < 6:
            return self._send(400, {"error": "密码至少 6 位"})
        if q_one("SELECT 1 FROM users WHERE username=?", (username,)):
            return self._send(400, {"error": "该用户名已被占用，换一个试试"})
        with _LOCK:
            db().execute("UPDATE users SET username=?, name=?, pw_hash=?, anon=0 WHERE id=?",
                         (username, username, pw_hash(pw), uid))
            db().commit()
        return self._send(200, self._issue(uid))

    def _is_local_request(self):
        """请求是否来自部署本服务的这台机器（直连，未经过反向代理）。
        用于「老账号首次设密」这类没有密码可验的场景：只允许在主机本地完成，
        否则任何知道用户名的人都能远程接管无密码账号。"""
        if (self.headers.get("X-Forwarded-For") or "").strip():
            return False   # 经过代理后来源不可信，不能再按回环地址放行
        ip = (self.client_address[0] or "").strip()
        return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _legacy_claim_error(self, row, legacy_id):
        """老账号补设密码的准入判定。返回 None 表示允许，否则返回错误文案。
        规则：账号必须尚无密码；携带本机账号标识时必须匹配；
        没带标识时只允许主机本地请求（本机用户自己升级老账号）。"""
        if row["pw_hash"]:
            return "该账号已设置密码，请直接登录"
        lid = (legacy_id or "").strip()
        if lid:
            return None if lid == row["id"] else "账号标识不匹配"
        if self._is_local_request():
            return None
        return "为保护账号安全，无密码的老账号只能在部署本服务的机器上完成首次设密"

    def api_auth_password(self, p):
        """修改密码（需已登录）；也用于老账号首次补设密码。"""
        rk = "pw:" + self._client_ip()
        if not rate_ok(rk, 10):
            return self._send(429, {"error": "尝试过于频繁，请 10 分钟后再试"})
        uid = auth_uid(p.get("token"))
        old = p.get("old_password")
        newpw = p.get("password") or ""
        if len(newpw) < 6:
            return self._send(400, {"error": "新密码至少 6 位"})
        if not uid:
            # 未登录 → 走老账号补设：凭用户名 + 该账号当前无密码。
            # 必须做归属校验，否则等于「知道用户名就能改掉别人的密码」。
            username = (p.get("username") or "").strip()
            r = q_one("SELECT * FROM users WHERE username=?", (username,))
            if not r:
                rate_fail(rk)
                return self._send(401, {"error": "请重新登录后再修改密码"})
            err = self._legacy_claim_error(r, p.get("legacy_id"))
            if err:
                rate_fail(rk)
                return self._send(403, {"error": err})
            uid = r["id"]
        else:
            r = q_one("SELECT * FROM users WHERE id=?", (uid,))
            if r["pw_hash"] and not pw_verify(old or "", r["pw_hash"]):
                return self._send(400, {"error": "原密码不正确"})
        with _LOCK:
            db().execute("UPDATE users SET pw_hash=? WHERE id=?", (pw_hash(newpw), uid))
            db().commit()
        return self._send(200, self._issue(uid))

    def api_auth_claim(self, p):
        """老账号首次补设密码：仅当该账号尚无密码时可用（一次性）。"""
        rk = "claim:" + self._client_ip()
        if not rate_ok(rk, 10):
            return self._send(429, {"error": "尝试过于频繁，请 10 分钟后再试"})
        username = (p.get("username") or "").strip()
        pw = p.get("password") or ""
        legacy_id = (p.get("legacy_id") or "").strip()
        if len(pw) < 6:
            rate_fail(rk)
            return self._send(400, {"error": "密码至少 6 位"})
        r = q_one("SELECT * FROM users WHERE username=?", (username,))
        if not r:
            rate_fail(rk)
            return self._send(400, {"error": "账号不存在"})
        # 以前这里只在「带了 legacy_id 且不匹配」时拒绝，传空即通过 —— 等于没有校验。
        err = self._legacy_claim_error(r, legacy_id)
        if err:
            rate_fail(rk)
            return self._send(403, {"error": err})
        with _LOCK:
            db().execute("UPDATE users SET pw_hash=? WHERE id=?", (pw_hash(pw), r["id"]))
            db().commit()
        rate_clear(rk)
        return self._send(200, self._issue(r["id"]))

    def api_users_rename(self, p):
        uid = need_uid(p.get("token"))
        name = (p.get("name") or "").strip()[:12]
        if not name:
            return self._send(400, {"error": "昵称不能为空"})
        with _LOCK:
            db().execute("UPDATE users SET name=? WHERE id=?", (name, uid))
            db().commit()
        return self._send(200, {"ok": True, "name": name})

    def api_users_delete(self, p):
        """删除当前登录账号及其全部学习数据（需再次输入密码确认）。"""
        uid = need_uid(p.get("token"))
        r = q_one("SELECT * FROM users WHERE id=?", (uid,))
        if not pw_verify(p.get("password") or "", r["pw_hash"] or ""):
            return self._send(400, {"error": "密码不正确，删除已取消"})
        with _LOCK:
            for t in ("srs", "reviews", "notes", "favorites", "doubt_status", "exam_history",
                      "exam_progress", "exam_submissions"):
                db().execute(f"DELETE FROM {t} WHERE user_id=?", (uid,))
            db().execute("DELETE FROM settings WHERE key LIKE ?", ("%:" + uid,))
            db().execute("DELETE FROM users WHERE id=?", (uid,))
            db().commit()
        return self._send(200, {"ok": True})


def ensure_materials():
    """题库升级兜底：老库没有 `material_id` / `materials` 表结构不全时自动补建一次。

    正常交付的库是构建时就跑过 `materials.py` 的，这里只花一次 PRAGMA 的时间。
    但用户自己拿旧版 `kaogong.db` 直接换上来时，不补这一下「材料组题」就是空的。
    """
    try:
        mcols = {r["name"] for r in q_all("PRAGMA qdb.table_info(materials)")}
        qcols = {r["name"] for r in q_all("PRAGMA qdb.table_info(questions)")}
        if "n_q" in mcols and "material_id" in qcols:
            if q_one("SELECT COUNT(*) n FROM qdb.materials")["n"]:
                return
        import materials as materials_mod
        materials_mod.build(DB_PATH)
    except Exception as e:
        print("[WARN] 材料表初始化失败（不影响其他功能）：", e)


def ensure_search():
    """题库升级兜底：没有全文索引就建一次（约 7 秒，只在第一次启动时花）。

    失败不影响其他功能 —— `/api/search` 会退回 LIKE 全表扫描，慢但能搜到。
    """
    try:
        have = q_one("SELECT 1 ok FROM qdb.sqlite_master WHERE type='table' "
                     "AND name='questions_fts'")
        if have:
            return
        import search as search_mod
        search_mod.build(DB_PATH)
    except Exception as e:
        print("[WARN] 全文索引构建失败（搜索将退回 LIKE）：", e)


def main():
    if not os.path.exists(DB_PATH):
        print("[ERR] 数据库不存在，请先运行: python3 assemble_db.py")
        sys.exit(1)
    ensure_split()
    borrow()   # 启动期整段复用一个连接：建表迁移 → 题库校验
    try:
        ensure_tables()
        q_one("SELECT COUNT(*) n FROM qdb.questions")   # 兜底：ATTACH 缺文件会静默建空库
        ensure_materials()   # 材料独立成表（老库自动补建，幂等）
        ensure_search()      # 全文索引（老库自动补建；失败则搜索退回 LIKE）
        # 自定义 FSRS 参数（settings.fsrs_w 存 19 个浮点的 JSON 数组），没配就用官方默认
        try:
            wj = get_setting("fsrs_w")
            if wj:
                fsrs.set_params(json.loads(wj))
        except Exception:
            pass
        # 目标保持率（settings.fsrs_retention）。只影响间隔反解，改了立刻生效
        try:
            rv = get_setting("fsrs_retention")
            if rv:
                fsrs.set_retention(rv)
        except Exception:
            pass
        _warm()      # 预热题库 → OS 页缓存（新账号播种、出题查询首次都更快）
    except Exception as e:
        print(f"[ERR] 题库 kaogong.db 不可读: {e}")
        sys.exit(1)
    finally:
        unborrow()
    print(f"[INFO] vault  = {VAULT_ROOT}")
    print(f"[INFO] images = {IMG_ROOT}  exists={os.path.isdir(IMG_ROOT)}")
    print(f"[INFO] 打开浏览器访问:  http://127.0.0.1:{PORT}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[INFO] 已停止")


if __name__ == "__main__":
    main()
