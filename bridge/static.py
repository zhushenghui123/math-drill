"""bridge/static.py —— 静态面（匿名可读）+ 路径合法性（403/404）+ MIME 表。

## 规则（与 §11.5 / Stage 4.5 审计 P0-2 对应）

    · 匿名可读；**路径合法性检查先于鉴权**（越权一律 403，不看凭据）
    · dotfile（任一路径分量以 `.` 开头）→ 403
    · `/tests/**` → 403（哪怕文件真在静态根里）
    · 站外 / **兄弟目录**软链 → 403（`is_relative_to`，不是字符串前缀比较）
    · 目录 → 404；不存在的路径 → 404（**没有 SPA history fallback**）

## 为什么 MIME 表要显式写死 + 同时 `mimetypes.add_type` 兜底

`.woff2` / `.mjs` 这些扩展名在不少系统上**没有** `/etc/mime.types` 表项，于是
`guess_type()` 给出 `application/octet-stream`。对字体而言后果不是"下载慢"：
浏览器**静默不应用**该字体；对 `.mjs` 则是 ESM 加载器按 MIME 直接拒收。

所以：**契约咬住的那几个扩展名走显式表**（逐字等于断言值，含 `.PNG` 这种大写后缀
先小写再查），其余扩展名交给 `mimetypes`（并补注册缺的那几个）。
两件事都做 —— 显式表保证契约，`add_type` 保证将来别人加的扩展名不会静默变 octet。
"""

from __future__ import annotations

import mimetypes
from http import HTTPStatus
from pathlib import Path

from starlette.responses import FileResponse

#: 契约咬住的扩展名 → 基础类型（**不含 charset**，charset 由 `media_type_for` 统一加）
EXPLICIT_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
}

#: 系统 `mimetypes` 表里常常缺（或给错）的项 —— 补注册（ADR-034 的那两行在这里落成通用机制）
_ADD_TYPES = {
    ".mjs": "text/javascript",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".ico": "image/x-icon",
}


def register_mime_types() -> None:
    """把缺的表项补进标准库 `mimetypes`（幂等；模块导入时调一次）。"""
    for ext, ctype in _ADD_TYPES.items():
        mimetypes.add_type(ctype, ext)


def media_type_for(path: Path) -> str:
    """文件 → `Content-Type`（`.PNG` 这类大写后缀先小写再查表）。

    charset 只给"文本类"与 `application/json`：`image/png` 后面挂
    `charset=utf-8` 是错的（契约 G7 逐条比对字符串）。
    """
    suffix = path.suffix.lower()
    base = EXPLICIT_TYPES.get(suffix)
    if base is None:
        base = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if base.startswith("text/") or base == "application/json":
        return base + "; charset=utf-8"
    return base


class StaticSite:
    """静态根 + 路径合法性 + 响应构造（`StaticSite` 只管读，不管鉴权）。"""

    def __init__(self, root: Path | str) -> None:
        register_mime_types()
        self.root = Path(root).resolve()
        # **fail-closed 启动校验**（Stage 4.5 审计 P0-2）：静态根里没有 index.html ⇒ 拒绝启动。
        # 为什么要在**启动时**炸：`static_root` 指向一个还没构建/拷过来的目录时，服务会
        # "起来了但首页 404" —— 线上表现是整站打不开，而 systemd 说 active、日志说"起在 …"，
        # 排查方向被带偏。早炸晚炸只能选早炸：运维在 `systemctl restart` 当场就能看到原因。
        if not (self.root / "index.html").is_file():
            raise RuntimeError(
                f"静态根 {self.root} 里没有 index.html —— 拒绝启动。"
                f"构建产物没拷上去（前端 `npm run build` → rsync `frontend/dist/`），"
                f"或 config/server.toml 的 static_root 写错了。"
            )

    def resolve(self, url_path: str) -> tuple[Path | None, int]:
        """返回 (文件路径 | None, HTTP 状态)。403 = 越权；404 = 不存在。"""
        # ⚠️ NUL 字节（`GET /%00`）**在碰文件系统之前**就 403：不拦的话
        #    `Path.lstat` 会抛 `ValueError: lstat: embedded null character in path`，
        #    经 400 的 `malformed_request` 处理器把**系统调用的报错原文**回显给匿名请求者。
        if "\x00" in url_path:
            return None, HTTPStatus.FORBIDDEN
        rel = url_path.lstrip("/") or "index.html"
        rel = rel.split("?", 1)[0]
        parts = [p for p in rel.split("/") if p]
        if any(p.startswith(".") for p in parts):      # dotfile（含 `..`）一律 403
            return None, HTTPStatus.FORBIDDEN
        if parts and parts[0] == "tests":              # web/tests/** 一律 403
            return None, HTTPStatus.FORBIDDEN
        candidate = (self.root / rel).resolve()
        # 目录穿越 / **兄弟目录**一律 403。
        # ⚠️ 旧写法 `str(candidate).startswith(str(root))` 是个真漏洞（Stage 4.5 审计 P0-2）：
        # 前缀比较不认目录边界，`root=/srv/site` 时 `/srv/site-private/x` 也"startswith"
        # 通过 —— 而 `.resolve()` 已经展开了符号链接，所以一条指向兄弟目录的软链就能读到
        # 站外文件。`is_relative_to()` 按**路径分量**比较，没有这个歧义。
        if not candidate.is_relative_to(self.root):
            return None, HTTPStatus.FORBIDDEN          # 目录穿越 / 站外符号链接
        if not candidate.is_file():
            return None, HTTPStatus.NOT_FOUND
        return candidate, HTTPStatus.OK

    def response(self, path: Path) -> FileResponse:
        """文件响应：显式 MIME + HTML 加 `Cache-Control: no-cache`。

        ADR-038：生产 Caddy 给 `/assets/*` 打了 `immutable` 长缓存，而 `index.html`
        引用的 chunk 名带内容哈希 —— 发版后浏览器若拿旧 HTML，就会去拉已经被删掉的
        旧 chunk，结果不是"样式旧了"而是**整页白屏**。assets 由哈希兜住，HTML 只能
        靠这个头。**别的一律不加 Cache-Control**（契约 G7 要求非 HTML 文件该头 absent）。
        """
        headers = {"Cache-Control": "no-cache"} if path.suffix.lower() == ".html" else None
        return FileResponse(path, media_type=media_type_for(path), headers=headers)
