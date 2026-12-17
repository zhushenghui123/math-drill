"""单服务静态托管：把构建好的前端 dist 挂到同一个 FastAPI 进程上（教练独立进程用）。

## 为什么不再"前端 Vite 5173 + 后端 8770 两个进程"

开发时那样是对的（HMR）。上线时不是：两个端口、两套缓存、还要配一份反代
去把 `/api` 和 `/events` 指到后端 —— 多出来的每一样都能配错。

## 三条必须做对的事

① **启动期 fail-closed**：静态目录里没有 `index.html` 就直接抛。
   否则进程起得来、`/` 却 404，看起来像"前端崩了"，实际是路径配错。

② **必须在所有 `/api/*` 路由之后挂**：未知的 `/api/xxx` 永远回 404 JSON，
   **绝不** fallback 成 `index.html`（否则前端把一段 HTML 当 JSON 解析，
   报出毫不相关的错误）。而且要对**所有方法**成立 —— SPA 兜底只挂
   `GET/HEAD`，光靠它的话 `POST /api/nonexistent` 会得到 405
   （"路径在、方法不对"），而正确语义是 404（"端点不存在"）。

③ **两种缓存策略**：
   · `/assets/*`（带内容哈希的文件名）→ `immutable`，一年；
   · `index.html` → `no-cache`。这一条是**防白屏**的关键：`index.html`
     被缓存住之后，它引用的旧哈希 chunk 已经被新构建删掉了，
     浏览器拿到的是 404 的 JS —— 页面就是白屏，而用户只会说"打不开"。

⚠️ 不用手写 MIME 表、不用手拼路径：`StaticFiles` / `FileResponse`
   负责 MIME 与 `Range`，路径安全由"解析后必须仍在 static_dir 内"这一条守住。
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from starlette.staticfiles import StaticFiles

#: 带哈希文件名的一年缓存（`/assets/index-CKtbb0qm.js` 这类）。
IMMUTABLE_CACHE: Final[str] = "public, max-age=31536000, immutable"

#: `index.html` 的缓存策略：每次都回源校验，绝不拿旧的哈希清单。
NOCACHE: Final[str] = "no-cache"


class _ImmutableAssets(StaticFiles):
    """`/assets` 的静态文件服务：只给**成功**的响应加长缓存头。

    ⚠️ 404 不加：一个 404 被 `immutable` 缓存一年，等于那个文件名永久废掉
    （用户换浏览器才好）。判据是 `status_code == 200`。
    """

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = IMMUTABLE_CACHE
        return response


def mount_web_dist(app: FastAPI, static_dir: Path) -> None:
    """把构建好的前端挂到 `app` 上（**必须在所有 API 路由之后调用**）。"""
    root = Path(static_dir)
    index_html = root / "index.html"
    if not index_html.is_file():
        raise RuntimeError(f"静态目录缺少 index.html：{root}")

    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", _ImmutableAssets(directory=str(assets)), name="assets")

    root_resolved = root.resolve()

    def _safe_file(rel: str) -> Path | None:
        """`rel` 指向的文件在 `root` 内且是普通文件时返回它，否则 `None`。

        判据是**解析之后**仍在 `root` 里（`resolve()` 会展开 `..` 与符号链接）。
        `../etc/passwd` 在这里被拒，而不是被"过滤掉 `..` 再拼"。
        """
        if not rel:
            return None
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root_resolved):
            return None
        return candidate if candidate.is_file() else None

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(index_html, headers={"Cache-Control": NOCACHE})

    # ⚠️ `/api` 与 `/api/*` 的**全方法**兜底，必须注册在 `spa_fallback` 之前。
    #    只靠 `spa_fallback` 里的 `raise 404` 是不够的 —— 那条路由只挂了
    #    `GET/HEAD`，所以 `POST /api/nonexistent` 会在 Starlette 的路由匹配阶段
    #    就撞上"路径到了、方法不对"⇒ **405 Method Not Allowed**（实测）。
    #    405 对客户端是误导：它暗示"这个端点存在，换个方法再来"。
    #    真实语义是"这个端点根本不存在" ⇒ 404 JSON。
    _API_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

    @app.api_route("/api", methods=_API_METHODS, include_in_schema=False)
    async def api_root_missing() -> None:
        raise HTTPException(404, "Not Found")

    @app.api_route("/api/{rest:path}", methods=_API_METHODS, include_in_schema=False)
    async def api_missing(rest: str) -> None:
        raise HTTPException(404, "Not Found")

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa_fallback(full_path: str) -> FileResponse:
        # ① API 前缀**绝不** fallback 到 index.html：未知 API 必须是 404 JSON
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(404, "Not Found")
        # ② `/assets/*` 没命中（哈希文件名写错 / 已被新构建删除）⇒ 404，
        #    不许回 index.html：那会让浏览器把一个 HTML 当 JS 执行。
        if full_path.startswith("assets/"):
            raise HTTPException(404, "Not Found")
        # ③ 顶层真实文件（favicon.ico / robots.txt / manifest.json …）
        hit = _safe_file(full_path)
        if hit is not None:
            return FileResponse(hit, headers={"Cache-Control": NOCACHE})
        # ④ 其余一律回 index.html（前端路由自己接管）
        return FileResponse(index_html, headers={"Cache-Control": NOCACHE})


__all__ = ["IMMUTABLE_CACHE", "NOCACHE", "mount_web_dist"]
