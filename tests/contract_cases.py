"""tests/contract_cases.py —— 研数 HTTP 面的**黑盒契约用例表**（片 1 基线 / 片 4 双服对拍共用）。

这里**只有声明**，没有断言逻辑（引擎在 `tests/contract_diff.py`）。每条用例 = 一串「请求 → 期望」，
引擎逐条比对状态码 / 关键头 / body 形状。

## 两档语义（审定口径，2026-12-17）

· **MUST** —— 现有 `bridge/api.py` 已满足的行为。片 4 换成 FastAPI 之后必须**逐字不变**。
  任何 MUST 变红 = 契约破了，不许用任何理由解释掉。

· **NEW** —— 施工单第 2.5 节**明文列出**、但现有实现缺失的三项行为：
  ① 多行 `Cookie` 头合并（HTTP/2 客户端会拆成多行）
  ② 超 1MB 的 chunked 请求体 → 400
  ③ 每个响应都带 `X-Request-ID`（含 401 / 429 / 404 / 503）
  **只许装这三项**。任何其它失败都必须沉进 MUST 变红 —— 不许拿 NEW 当挡箭牌。

## 覆盖的契约（与施工单第 2.5 条逐项对应）

| 组 | 内容 |
|---|---|
| G1 | 路由存在性 / 方法不对 → 404 `not_found`（非 405）/ 尾斜杠不重定向 / `/m` 路由元数 |
| G2 | 鉴权次序（429 → 401 → 400）、域分离（cookie 值当 Bearer 与反向）、Remote-User 边缘鉴权、agent 绝不下发 Set-Cookie |
| G3 | 限速：`/api/*` 计全部请求、`/setup` 只计失败、锁定期间正确 token 也 429 |
| G4 | `/setup` 的 **302** + `Location: /` + cookie 五属性 + body `{"ok":true}` |
| G5 | 五个 `/api/*` 的语义与错误形状（含 409 冲突、400 malformed_request、404 unknown_qid） |
| G6 | `/m/<module>/<rpc>`：body ⊕ query（同名 query 优先、重复取末值、空体 `{}`、坏 JSON 400）、`_user` 覆写、空壳 RPC 保持 404、>1MB → 400 |
| G7 | 静态面：MIME 表 / HTML no-cache / dotfile·`/tests/**`·站外软链 → 403 / 未知路径 404（无 SPA fallback） |
| G8 | `HEAD` 与 `GET` 同状态码同头、空 body |
| G9 | **NEW** 多行 Cookie |
| G10 | 错误面：忙锁 → 503 `locked`、结构故障 → 500 `internal`（绝不纯文本） |
"""

from __future__ import annotations

# ---------------------------------------------------------------- 期望 DSL 哨兵
ANY = "=ANY="          # 任意值（存在即可）
ANY_STR = "=STR="      # 任意字符串
ANY_INT = "=INT="      # 任意整数
ANY_NUM = "=NUM="      # 任意数字


def keys_only(*names: str) -> dict:
    """顶层键集合**精确等于** names（多一个少一个都算破契约）。"""
    return {"=KEYS=": list(names)}


#: 研数的 JSON 响应固定 Content-Type（错误体也一样）
JSON_CT = "application/json; charset=utf-8"


# ---------------------------------------------------------------- 静态面夹具
#: 路径 → (内容, 期望 MIME)。`index.html` 由引擎额外单独创建（静态根 fail-closed 校验要求）。
STATIC_FILES = {
    "assets/app.js": ("console.log('ok');\n", "text/javascript; charset=utf-8"),
    "assets/app.mjs": ("export const ok = 1;\n", "text/javascript; charset=utf-8"),
    "assets/style.css": ("body{color:#000}\n", "text/css; charset=utf-8"),
    "assets/data.json": ('{"a":1}\n', "application/json; charset=utf-8"),
    "assets/logo.svg": ("<svg xmlns='http://www.w3.org/2000/svg'/>\n", "image/svg+xml"),
    "assets/pic.png": ("PNG", "image/png"),
    "assets/pic.PNG": ("PNG", "image/png"),          # 大写后缀：必须与 `.png` 同 MIME
    "assets/favicon.ico": ("ICO", "image/x-icon"),
    "assets/font.woff2": ("WOFF2", "font/woff2"),
    "assets/font.woff": ("WOFF", "font/woff"),
    "assets/font.ttf": ("TTF", "font/ttf"),
    "assets/hero.webp": ("WEBP", "image/webp"),
    "tests/case.html": ("<html>tests</html>\n", "text/html; charset=utf-8"),
    ".env": ("SECRET=should-never-be-served\n", None),   # dotfile → 403
    "index.html": ("<!doctype html><html><body>fixture</body></html>\n",
                   "text/html; charset=utf-8"),
}
#: 站外文件（静态根之外要读到的目标）与两条软链
OUTSIDE_FILE = "outside.txt"
SITE_PRIVATE_FILE = "private.txt"


# ---------------------------------------------------------------- 种子数据
#: 三行知识点（`/api/kp` 的六列都要有值）
KP_ROWS = [
    ("l1n1", "行列式的定义", "第八章 行列式", "linear", "kaoyan", None),
    ("p1n1", "随机事件的关系", "第一章 随机事件", "prob", "kaoyan", None),
]
#: 三道题：可判定 / 自评 / 未审核（未审核不进练习池，但题库栏目看得见）
QUESTION_ROWS = [
    ("linalg.det.3x3.a", "l1n1", "blank", "rational", "计算三阶行列式的值",
     None, "-3", "按第一行展开", 2, "generated"),
    ("prob.event.1", "p1n1", "blank", "self_report", "说明互斥与独立的关系",
     None, "见解析", "", 3, "generated"),
    ("corpus.unverified.1", "l1n1", "blank", "rational", "未审核语料题（不得进练习池）",
     None, "1", "", None, "corpus"),
]
#: `verify='unverified'` 的那道题（ADR-019 决策 4）
UNVERIFIED_QID = "corpus.unverified.1"
#: 未审核题的 provenance 行（`verify` 决定它"看得见但练不了"）
PROVENANCE_ROW = {
    "qid": UNVERIFIED_QID, "bank": "fixture", "book_title": "fixture_book",
    "page_idx": 0, "bbox": "[]", "blocks": "[]", "number_source": "ocr",
    "number_evidence": None, "verify": "unverified", "segment_schema": 1,
    "whitelist_version": "fixture", "created_at": 0.0,
}

QID_JUDGEABLE = "linalg.det.3x3.a"     # answer_type=rational，raw_answer "-3" 必对
QID_SELF_REPORT = "prob.event.1"       # answer_type=self_report → 降级自评


def build_cases(env: dict) -> list[dict]:
    """按 runner 生成的凭据/题号，产出完整用例表（顺序即执行顺序）。"""
    token = env["token"]
    q1 = QID_JUDGEABLE
    q2 = QID_SELF_REPORT
    big = env["big_body"]                     # > 1MB 的合法 JSON 文本

    cases: list[dict] = []

    def add(cid, tag, srv, note, *, req=None, expect=None, steps=None):
        assert (req is None) != (steps is None), cid
        c = {"id": cid, "tag": tag, "srv": srv, "note": note}
        if steps is None:
            c["steps"] = [{"req": req, "expect": expect}]
        else:
            c["steps"] = steps
        cases.append(c)

    # ------------------------------------------------------------ G2 鉴权次序
    add("G2.1", "MUST", "main", "匿名 GET /api/state → 401 unauthorized，且不下发 cookie",
        req={"method": "GET", "path": "/api/state"},
        expect={"status": 401, "ct": JSON_CT, "json": {"error": "unauthorized"},
                "set_cookie": "absent"})
    add("G2.2", "MUST", "main", "匿名 + 坏 JSON → 401（鉴权先于读体，绝不 400/422）",
        req={"method": "POST", "path": "/api/judge", "body": b"{not json"},
        expect={"status": 401, "ct": JSON_CT, "json": {"error": "unauthorized"},
                "set_cookie": "absent"})
    add("G2.3", "MUST", "main", "cookie → 200 + 滑动续期 Set-Cookie（五属性逐字）",
        req={"method": "GET", "path": "/api/state", "auth": "cookie"},
        expect={"status": 200, "ct": JSON_CT, "json": keys_only("server_version", "data"),
                "set_cookie": {"name": "md_session", "value": env["session"],
                               "attrs": {"HttpOnly": None, "Secure": None,
                                         "SameSite": "Strict", "Max-Age": "31536000",
                                         "Path": "/"}}})
    add("G2.4", "MUST", "main", "agent Bearer → 200 且**绝不**下发 Set-Cookie",
        req={"method": "GET", "path": "/api/state", "auth": "bearer"},
        expect={"status": 200, "ct": JSON_CT, "set_cookie": "absent"})
    add("G2.5", "MUST", "main", "域分离：会话值当 Bearer → 401",
        req={"method": "GET", "path": "/api/state", "auth": "session_as_bearer"},
        expect={"status": 401, "json": {"error": "unauthorized"}, "set_cookie": "absent"})
    add("G2.6", "MUST", "main", "域分离：服务间值当 cookie → 401",
        req={"method": "GET", "path": "/api/state", "auth": "agent_as_cookie"},
        expect={"status": 401, "json": {"error": "unauthorized"}})
    add("G2.7", "MUST", "main", "坏 Bearer → 401（提示串不得泄露期望形状）",
        req={"method": "GET", "path": "/api/state", "auth": "bad_bearer"},
        expect={"status": 401, "json": {"error": "unauthorized"}})
    add("G2.8", "MUST", "main", "Remote-User（回环来源）→ 浏览器身份 200 + 下发 cookie",
        req={"method": "GET", "path": "/api/state", "auth": "remote"},
        expect={"status": 200, "json": keys_only("server_version", "data"),
                "set_cookie": {"name": "md_session", "value": env["session"]}})
    add("G2.9", "MUST", "main", "匿名 /m/qbank/list → 401（模块路由同样过门）",
        req={"method": "GET", "path": "/m/qbank/list"},
        expect={"status": 401, "json": {"error": "unauthorized"}})

    # ------------------------------------------------------------ G3 限速（srv=rl，限 5/min）
    rl_steps = []
    for i in range(1, 6):
        rl_steps.append({"req": {"method": "GET", "path": "/api/state"},
                         "expect": {"status": 401, "json": {"error": "unauthorized"}}})
    rl_steps.append({"req": {"method": "GET", "path": "/api/state"},
                     "expect": {"status": 429, "ct": JSON_CT,
                                "json": {"error": "rate_limited"}}})
    add("G3.1", "MUST", "rl", "限 5/min：第 6 次 → 429 rate_limited（计全部请求）",
        steps=rl_steps)
    add("G3.2", "MUST", "rl", "429 先于 401：额度耗尽后带坏 JSON 仍 429（不是 401/400）",
        req={"method": "POST", "path": "/api/judge", "body": b"{oops"},
        expect={"status": 429, "json": {"error": "rate_limited"}})
    add("G3.3", "MUST", "rl", "额度耗尽后即便凭据正确也 429（限速在鉴权之前）",
        req={"method": "GET", "path": "/api/kp", "auth": "cookie"},
        expect={"status": 429, "json": {"error": "rate_limited"}, "set_cookie": "absent"})

    # ------------------------------------------------------------ G4 /setup（只计失败）
    add("G4.1", "MUST", "main", "/setup 正确 token → 302 + Location:/ + 五属性 cookie + body",
        req={"method": "GET", "path": f"/setup?t={token}"},
        expect={"status": 302, "ct": JSON_CT, "location": "/",
                "json": {"ok": True},
                "set_cookie": {"name": "md_session", "value": env["session"],
                               "attrs": {"HttpOnly": None, "Secure": None,
                                         "SameSite": "Strict", "Max-Age": "31536000",
                                         "Path": "/"}}})
    add("G4.2", "MUST", "main", "/setup 缺 t → 401（失败计数 1）",
        req={"method": "GET", "path": "/setup"},
        expect={"status": 401, "json": {"error": "unauthorized"}, "set_cookie": "absent"})
    add("G4.3", "MUST", "main", "/setup 错 token → 401（失败计数 2，不回显任何信息）",
        req={"method": "GET", "path": "/setup?t=wrong-token"},
        expect={"status": 401, "json": {"error": "unauthorized"}})
    add("G4.4", "MUST", "main", "/setup 错 token → 401（失败计数 3，达上限）",
        req={"method": "GET", "path": "/setup?t=wrong-token-2"},
        expect={"status": 401, "json": {"error": "unauthorized"}})
    add("G4.5", "MUST", "main", "/setup 锁定期间**正确 token 也 429**",
        req={"method": "GET", "path": f"/setup?t={token}"},
        expect={"status": 429, "json": {"error": "rate_limited"}, "set_cookie": "absent"})

    # ------------------------------------------------------------ G5 五个 /api/*
    add("G5.1", "MUST", "main", "GET /api/state 空库 → {server_version:0,data:{}}",
        req={"method": "GET", "path": "/api/state", "auth": "cookie"},
        expect={"status": 200, "json": {"server_version": 0, "data": {}}})
    add("G5.2", "MUST", "main", "POST /api/state 缺 base_version → 视为 -1（与库里 v0 不符）⇒ 409",
        req={"method": "POST", "path": "/api/state", "auth": "cookie",
             "body": {"data": {"daily": {"locked": True}}}},
        expect={"status": 409, "ct": JSON_CT,
                "json": {"error": "conflict",
                         "latest": {"server_version": 0, "data": {}}}})
    add("G5.3", "MUST", "main", "POST /api/state base_version=0 → 写成功，version 前推到 1",
        req={"method": "POST", "path": "/api/state", "auth": "cookie",
             "body": {"base_version": 0, "data": {"daily": {"locked": True}}}},
        expect={"status": 200, "json": {"server_version": 1,
                                        "data": {"daily": {"locked": True}}}})
    add("G5.4", "MUST", "main", "POST /api/state 旧 base_version → 409 conflict + latest",
        req={"method": "POST", "path": "/api/state", "auth": "cookie",
             "body": {"base_version": 0, "data": {"daily": {}}}},
        expect={"status": 409, "ct": JSON_CT,
                "json": {"error": "conflict",
                         "latest": {"server_version": 1,
                                    "data": {"daily": {"locked": True}}}}})
    add("G5.4", "MUST", "main", "GET /api/daily（浏览器）→ 顶层四键 + 题带 answer/analysis",
        req={"method": "GET", "path": "/api/daily", "auth": "cookie"},
        expect={"status": 200, "ct": JSON_CT,
                "json_keys": ["server_version", "daily", "plan", "questions"],
                "json_sub": {"plan": keys_only("active", "day", "revision", "count", "rationale")},
                "list_min": {"questions": 1},
                "list_each_has": {"questions": ["id", "kid", "stem", "answer", "analysis",
                                                "answerType", "chapter", "subject", "done"]}})
    add("G5.5", "MUST", "main", "GET /api/daily（agent）→ 题**不含** answer / analysis",
        req={"method": "GET", "path": "/api/daily", "auth": "bearer"},
        expect={"status": 200,
                "json_keys": ["server_version", "daily", "plan", "questions"],
                "json_lacks": ["answer", "analysis"],
                "set_cookie": "absent"})
    add("G5.6", "MUST", "main", "GET /api/kp → {schemaVersion:1, items:[六列]}",
        req={"method": "GET", "path": "/api/kp", "auth": "cookie"},
        expect={"status": 200, "json_keys": ["schemaVersion", "items"], "json_sub": {
                    "schemaVersion": 1},
                "list_each_has": {"items": ["id", "title", "chapter", "subject", "exam",
                                            "related"]}})
    add("G5.7", "MUST", "main", "GET /api/attempts?days=abc → 400 malformed_request",
        req={"method": "GET", "path": "/api/attempts?days=abc", "auth": "cookie"},
        expect={"status": 400,
                "json": {"error": "malformed_request",
                         "message": "days/limit 必须是整数"}})
    add("G5.8", "MUST", "main", "GET /api/attempts?days=0&limit=99999 → 200 且被 clamp",
        req={"method": "GET", "path": "/api/attempts?days=0&limit=99999", "auth": "cookie"},
        expect={"status": 200,
                "json_keys": ["schemaVersion", "window", "totals", "byKid", "byDifficulty",
                              "recent"],
                "json_sub": {"schemaVersion": 1, "window": {"days": 1, "since": ANY_NUM}}})
    add("G5.9", "MUST", "main", "POST /api/judge qid 不是字符串 → 400 malformed_request",
        req={"method": "POST", "path": "/api/judge", "auth": "cookie",
             "body": {"qid": 123, "raw_answer": "x"}},
        expect={"status": 400,
                "json": {"error": "malformed_request",
                         "message": "需要 qid 与 raw_answer（字符串）"}})
    add("G5.10", "MUST", "main", "POST /api/judge 未知 qid → 404 unknown_qid",
        req={"method": "POST", "path": "/api/judge", "auth": "cookie",
             "body": {"qid": "no.such.qid", "raw_answer": "1"}},
        expect={"status": 404,
                "json": {"error": "unknown_qid", "message": "题库没有 no.such.qid"}})
    add("G5.11", "MUST", "main", "POST /api/judge 可判定题答对 → 200 且落库",
        req={"method": "POST", "path": "/api/judge", "auth": "cookie",
             "body": {"qid": q1, "raw_answer": "-3", "user_ms": 1000, "device": "fixture"}},
        expect={"status": 200, "json_sub": {"correct": True}})
    add("G5.12", "MUST", "main", "GET /api/attempts 能看见刚落的判定（同一用户）",
        req={"method": "GET", "path": "/api/attempts?days=30", "auth": "cookie"},
        expect={"status": 200,
                "json_sub": {"totals": {"n": 1, "correct": 1, "wrong": 0, "pending": 0,
                                        "accuracy": 1.0}},
                "list_min": {"recent": 1}})
    add("G5.13", "MUST", "main", "POST /api/judge 自评题（取值可识别）→ 200 self_reported",
        req={"method": "POST", "path": "/api/judge", "auth": "cookie",
             "body": {"qid": q2, "raw_answer": "错"}},
        expect={"status": 200, "json_sub": {"verdict": "self_reported", "correct": False}})
    add("G5.14", "MUST", "main", "POST /api/judge 自评取值认不出 → 400 malformed_request（fail-closed）",
        req={"method": "POST", "path": "/api/judge", "auth": "cookie",
             "body": {"qid": q2, "raw_answer": "我觉得是对的"}},
        expect={"status": 400, "json_sub": {"error": "malformed_request"}})

    # ------------------------------------------------------------ G1 路由/方法（放后面：无写副作用）
    add("G1.1", "MUST", "main", "POST /api/kp（方法不对）→ 404 not_found（不是 405）",
        req={"method": "POST", "path": "/api/kp", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G1.2", "MUST", "main", "PUT /api/daily → 404 not_found",
        req={"method": "PUT", "path": "/api/daily", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G1.3", "MUST", "main", "GET /api/judge → 404 not_found",
        req={"method": "GET", "path": "/api/judge", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G1.4", "MUST", "main", "GET /api/state/（尾斜杠）→ 404，**不重定向**",
        req={"method": "GET", "path": "/api/state/", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}, "location": "absent"})
    add("G1.5", "MUST", "main", "未知 /api/nope → 404 且 body 恰为 {error:not_found}",
        req={"method": "GET", "path": "/api/nope", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G1.6", "MUST", "main", "/m/qbank（元数不足）→ 404 not_found",
        req={"method": "GET", "path": "/m/qbank", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G1.7", "MUST", "main", "/m/qbank/list/x（元数过多）→ 404 not_found",
        req={"method": "GET", "path": "/m/qbank/list/x", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G1.8", "MUST", "main", "/m/qbank/nope（未声明 rpc）→ 404 no_such_rpc",
        req={"method": "GET", "path": "/m/qbank/nope", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "no_such_rpc", "message": ANY_STR}})
    add("G1.9", "MUST", "main", "/m/classroom/list（未装载模块）→ 404 no_such_rpc",
        req={"method": "GET", "path": "/m/classroom/list", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "no_such_rpc", "message": ANY_STR}})

    # ------------------------------------------------------------ G6 /m/*（10 个实装 + 3 个空壳）
    add("G6.1", "MUST", "main", "qbank/list → 五键形状",
        req={"method": "GET", "path": "/m/qbank/list?limit=2", "auth": "cookie"},
        expect={"status": 200,
                "json_keys": ["schemaVersion", "subjects", "groups", "items", "counts"],
                "json_sub": {"schemaVersion": 1}})
    add("G6.2", "MUST", "main", "qbank/detail → 只读视图（六个顶层键，不含 answer/analysis）",
        req={"method": "GET", "path": f"/m/qbank/detail?qid={q1}", "auth": "cookie"},
        expect={"status": 200,
                "json_keys": ["schemaVersion", "question", "attempts", "correct", "done",
                              "notes"],
                "json_lacks": ["answer", "analysis"],
                "json_sub": {"schemaVersion": 1,
                             "question": {"qid": q1, "answerType": "rational"}}})
    add("G6.3", "MUST", "main", "qbank/stem → 单题题面（结构上不含答案）",
        req={"method": "GET", "path": f"/m/qbank/stem?qid={q1}", "auth": "cookie"},
        expect={"status": 200, "json_sub": {"qid": q1}, "json_lacks": ["answer", "analysis"]})
    add("G6.4", "MUST", "main", "qbank/set_difficulty（唯一写动作）→ ok",
        req={"method": "POST", "path": "/m/qbank/set_difficulty", "auth": "cookie",
             "body": {"qid": q1, "difficulty": 4, "reason": "需要先配方再展开"}},
        expect={"status": 200, "json_sub": {"ok": True, "qid": q1, "difficulty": 4}})
    add("G6.5", "MUST", "main", "body ⊕ query：同名参数**查询串优先**（limit=2 压过 body 的 1）",
        req={"method": "POST", "path": "/m/qbank/list?limit=2", "auth": "cookie",
             "body": {"limit": 1}},
        expect={"status": 200, "list_len": {"items": 2}})
    add("G6.6", "MUST", "main", "重复 query key 取**末值**（limit=1&limit=2 → 2 条）",
        req={"method": "GET", "path": "/m/qbank/list?limit=1&limit=2", "auth": "cookie"},
        expect={"status": 200, "list_len": {"items": 2}})
    add("G6.7", "MUST", "main", "空体当 {}（POST 无 body → 默认参数）",
        req={"method": "POST", "path": "/m/qbank/list", "auth": "cookie"},
        expect={"status": 200, "json_keys": ["schemaVersion", "subjects", "groups",
                                             "items", "counts"]})
    add("G6.8", "MUST", "main", "坏 JSON → 400 malformed_request（不静默当空对象）",
        req={"method": "POST", "path": "/m/qbank/list", "auth": "cookie", "body": b"{oops"},
        expect={"status": 400, "json": {"error": "malformed_request",
                                        "message": "请求体不是合法 JSON"}})
    add("G6.9", "MUST", "main", "picker/plan_write → plan_read 幂等替换（题单一条）",
        steps=[
            {"req": {"method": "POST", "path": "/m/picker/plan_write", "auth": "cookie",
                     "body": {"items": [q1]}},
             "expect": {"status": 200, "json_sub": {"ok": True, "revision": 1, "count": 1}}},
            {"req": {"method": "GET", "path": "/m/picker/plan_read", "auth": "cookie"},
             "expect": {"status": 200,
                        "json_sub": {"active": True, "revision": 1, "count": 1}}},
        ])
    add("G6.10", "MUST", "main", "feedback/file（kind 白名单）→ list 可见",
        steps=[
            {"req": {"method": "POST", "path": "/m/feedback/file", "auth": "cookie",
                     "body": {"qid": q1, "kind": "stem", "note": "fixture 报错"}},
             "expect": {"status": 200,
                        "json_sub": {"ok": True, "qid": q1, "kind": "stem",
                                     "status": "open"}}},
            {"req": {"method": "GET", "path": "/m/feedback/list", "auth": "cookie"},
             "expect": {"status": 200, "json_sub": {"status": "open", "n": 1},
                        "list_min": {"reports": 1}}},
        ])
    add("G6.11", "MUST", "main", "feedback/file 非法 kind → 400",
        req={"method": "POST", "path": "/m/feedback/file", "auth": "cookie",
             "body": {"qid": q1, "kind": "不存在的类型"}},
        expect={"status": 400, "json_sub": {"error": "malformed_request"}})
    add("G6.12", "MUST", "main", "coach/note → coach/list 按人读回",
        steps=[
            {"req": {"method": "POST", "path": "/m/coach/note", "auth": "cookie",
                     "body": {"qid": q1, "kind": "grade", "summary": "步骤完整，算术有一处错",
                              "reason": "fixture"}},
             "expect": {"status": 200,
                        "json_sub": {"ok": True, "qid": q1, "kind": "grade"}}},
            {"req": {"method": "GET", "path": f"/m/coach/list?qid={q1}", "auth": "cookie"},
             "expect": {"status": 200, "list_len": {"notes": 1}}},
        ])
    add("G6.13", "MUST", "main", "`_user` 由服务端覆写：body 里冒充别人的值必须被覆盖",
        steps=[
            {"req": {"method": "POST", "path": "/m/coach/note", "auth": "cookie",
                     "body": {"qid": q1, "kind": "review", "summary": "冒充测试",
                              "_user": "victim"}},
             "expect": {"status": 200, "json_sub": {"ok": True, "user": "owner"}}},
            {"req": {"method": "GET", "path": f"/m/coach/list?qid={q1}", "auth": "cookie"},
             "expect": {"status": 200, "list_len": {"notes": 2}}},
        ])
    add("G6.14", "MUST", "main",
        "空壳 RPC 保持 404（practice/next —— 未实现 on_request）",
        req={"method": "GET", "path": "/m/practice/next", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "no_such_rpc", "message": ANY_STR}})
    add("G6.15", "MUST", "main", "空壳 RPC 保持 404（practice/submit）",
        req={"method": "POST", "path": "/m/practice/submit", "auth": "cookie",
             "body": {"qid": q1}},
        expect={"status": 404, "json": {"error": "no_such_rpc", "message": ANY_STR}})
    add("G6.16", "MUST", "main", "空壳 RPC 保持 404（daily/today）",
        req={"method": "GET", "path": "/m/daily/today", "auth": "cookie"},
        expect={"status": 404, "json": {"error": "no_such_rpc", "message": ANY_STR}})
    add("G6.17", "MUST", "main", "请求体超 1MB → 400（Content-Length 超限即拒）",
        req={"method": "POST", "path": "/m/qbank/list", "auth": "cookie",
             "body": big.encode("utf-8")},
        expect={"status": 400, "json_sub": {"error": "malformed_request"}})

    # ------------------------------------------------------------ G7 静态面
    add("G7.1", "MUST", "main", "GET / → index.html + no-cache",
        req={"method": "GET", "path": "/"},
        expect={"status": 200, "ct": "text/html; charset=utf-8", "cache_control": "no-cache",
                "body_prefix": "<!doctype html>"})
    for i, (fname, (content, ctype)) in enumerate(STATIC_FILES.items(), start=2):
        # `index.html` 由 G7.1 覆盖；`tests/**` 由 G7.50 覆盖（文件真实存在但必须 403）
        if fname == "index.html" or fname.startswith("tests/"):
            continue
        exp = {"status": 200, "ct": ctype}
        if ctype and ctype.startswith("text/html"):
            exp["cache_control"] = "no-cache"
        else:
            exp["cache_control"] = "absent"
        add(f"G7.{i}", "MUST", "main", f"GET /{fname} → {ctype}"
            if ctype else f"GET /{fname} → 403（dotfile）",
            req={"method": "GET", "path": "/" + fname},
            expect=exp if ctype else {"status": 403, "json": {"error": "forbidden"}})
    add("G7.50", "MUST", "main", "`web/tests/**` 一律 403（哪怕文件真在静态根里）",
        req={"method": "GET", "path": "/tests/case.html"},
        expect={"status": 403, "json": {"error": "forbidden"}})
    add("G7.90", "MUST", "main", "未知路径 → 404 JSON（**无 SPA history fallback**）",
        req={"method": "GET", "path": "/nope/deep/link"},
        expect={"status": 404, "ct": JSON_CT, "json": {"error": "not_found"}})
    add("G7.91", "MUST", "main", "指向站外的软链 → 403（不是 200/404）",
        req={"method": "GET", "path": "/link-out.txt"},
        expect={"status": 403, "json": {"error": "forbidden"}})
    add("G7.92", "MUST", "main", "指向**兄弟目录**的软链 → 403（前缀比较会误放的经典洞）",
        req={"method": "GET", "path": "/link-sibling.txt"},
        expect={"status": 403, "json": {"error": "forbidden"}})
    add("G7.93", "MUST", "main", "目录请求（/assets/）→ 404",
        req={"method": "GET", "path": "/assets/"},
        expect={"status": 404, "json": {"error": "not_found"}})
    add("G7.94", "MUST", "main", "未规范化的穿越路径 → 403",
        req={"method": "GET", "path": "/../outside.txt", "raw": True},
        expect={"status": 403, "json": {"error": "forbidden"}})

    # ------------------------------------------------------------ G8 HEAD
    add("G8.1", "MUST", "main", "HEAD / 与 GET 同状态/同头 + 空 body",
        steps=[
            {"req": {"method": "GET", "path": "/"}, "expect": {"status": 200}},
            {"req": {"method": "HEAD", "path": "/"},
             "expect": {"status": 200, "empty_body": True,
                        "headers_equal_prev": ["content-type", "content-length",
                                               "cache-control"]}},
        ])
    add("G8.2", "MUST", "main", "HEAD /api/daily 与 GET 同头 + 空 body",
        steps=[
            {"req": {"method": "GET", "path": "/api/daily", "auth": "cookie"},
             "expect": {"status": 200}},
            {"req": {"method": "HEAD", "path": "/api/daily", "auth": "cookie"},
             "expect": {"status": 200, "empty_body": True,
                        "headers_equal_prev": ["content-type", "content-length"]}},
        ])
    add("G8.3", "MUST", "main", "HEAD /api/state（匿名）→ 401 且空 body",
        req={"method": "HEAD", "path": "/api/state"},
        expect={"status": 401, "empty_body": True, "ct": JSON_CT})
    add("G8.4", "MUST", "main", "HEAD /nope → 404 且空 body",
        req={"method": "HEAD", "path": "/nope"},
        expect={"status": 404, "empty_body": True})

    # ------------------------------------------------------------ G9 NEW：多行 Cookie
    add("G9.1", "NEW", "main",
        "两行 Cookie（HTTP/2 会拆行），会话在第二行 → 必须合并后认出 → 200",
        req={"method": "GET", "path": "/api/state",
             "headers": [("Cookie", "other=1"),
                         ("Cookie", f"md_session={env['session']}")]},
        expect={"status": 200, "json_keys": ["server_version", "data"]})

    # ------------------------------------------------------------ NEW：chunked 超 1MB
    add("G9.2", "NEW", "main",
        "chunked 请求体超 1MB（无 Content-Length）→ 必须 400（现状整块当空体）",
        req={"method": "POST", "path": "/m/qbank/list", "auth": "cookie",
             "chunked_body": big.encode("utf-8")},
        expect={"status": 400, "ct": JSON_CT, "json_sub": {"error": "malformed_request"}})

    # ------------------------------------------------------------ NEW：X-Request-ID
    add("G10.1", "NEW", "main", "每个响应都带 X-Request-ID（200/401/404 各取一条）",
        steps=[
            {"req": {"method": "GET", "path": "/api/kp", "auth": "cookie"},
             "expect": {"status": 200, "header_present": ["x-request-id"]}},
            {"req": {"method": "GET", "path": "/api/state"},
             "expect": {"status": 401, "header_present": ["x-request-id"]}},
            {"req": {"method": "GET", "path": "/nope"},
             "expect": {"status": 404, "header_present": ["x-request-id"]}},
        ])

    # ------------------------------------------------------------ G10 错误面（放最后：有破坏性）
    add("G10.2", "MUST", "main", "库被外部写事务锁住 → 503 {error:locked}（可重试语义）",
        req={"method": "POST", "path": "/api/judge", "auth": "cookie",
             "body": {"qid": q1, "raw_answer": "-3"}, "timeout": 20},
        expect={"status": 503, "ct": JSON_CT,
                "json": {"error": "locked", "message": ANY_STR}})
    add("G10.3", "MUST", "main", "结构性故障（表没了）→ 500 {error:internal}（绝不纯文本）",
        req={"method": "GET", "path": "/api/kp", "auth": "cookie"},
        expect={"status": 500, "ct": JSON_CT, "json": {"error": "internal"}})

    return cases


#: 引擎要先拍的「破坏性前置」钩子：G10.2 需要外部持锁、G10.3 需要删表（**必须是最后一条**）。
DESTRUCTIVE_IDS = ("G10.2", "G10.3")
LOCK_CASE_ID = "G10.2"
DROP_TABLE_CASE_ID = "G10.3"
