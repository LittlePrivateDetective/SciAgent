"""SciAgent 后端入口。

启动顺序：建目录 → 初始化日志 → 建表 → 挂路由 → 托管前端静态文件。
访问 / 直接进 Web 界面，/docs 是自动生成的 API 文档（答辩时可现场演示）。
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from app.api.admin import router as admin_router
from app.api.auth import auth_router
from app.api.chat import chat_router
from app.api.collab import collab_router
from app.api.routes import router
from app.api.write_versions import write_v3_router
from app.core.config import BASE_DIR, settings
from app.core.guard import GuardMiddleware
from app.core.llm import RouteOverrideMiddleware
from app.core.logger import get_logger, setup_logging
from app.db.session import init_db
from app.rag.store import get_store

setup_logging()
log = get_logger(__name__)

app = FastAPI(
    title="SciAgent · 科研智能体",
    description="双栏感知 PDF 解析 + 锚点可验证 RAG + 多 Agent 编排",
    version="1.1.0",
)


class SelectiveGZipMiddleware(GZipMiddleware):
    """GZip，但放过流式接口。

    Starlette 自带的 GZip 会把响应体整体压完再发，SSE（/api/chat/stream）
    走这条路等于"等答案全部生成完才吐第一个 token"——比不压缩还糟。
    """

    async def __call__(self, scope, receive, send):  # noqa: ANN001
        if scope.get("type") == "http" and scope.get("path", "").startswith("/api/chat"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class StaticCacheMiddleware:
    """给 /static 加缓存头：带 ?v= 的资源可以永久缓存，其余一小时。

    没有这条时浏览器每次刷新都要回源确认一遍（304 也要一个往返），
    首屏 10 个资源就是 10 个 RTT。带版本号的地址内容不会变，可以直接 immutable。
    """

    def __init__(self, app):  # noqa: ANN001
        self.app = app

    async def __call__(self, scope, receive, send):  # noqa: ANN001
        if scope.get("type") != "http" or not scope.get("path", "").startswith("/static/"):
            await self.app(scope, receive, send)
            return
        versioned = "v=" in (scope.get("query_string") or b"").decode("latin-1")

        async def send_wrapper(message):  # noqa: ANN001
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable" if versioned else "public, max-age=3600"
                )
            await send(message)

        await self.app(scope, receive, send_wrapper)

# 访问防护放在 CORS 之后注册 = 位于外层：先挡掉超频与无令牌请求，
# 不让它们进到业务层（更不会花掉一次模型调用）。
app.add_middleware(GuardMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 压缩：首屏要拉 6 MB 的 vendor JS（mermaid 一个人就 3.18 MB），不压缩时
# 公网首开要好几秒、手机上更久。gzip 之后同一批资源约 1.4 MB。
# 流式问答（SSE）必须绕开：压缩会攒包，token 一个都吐不出来。
app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)
app.add_middleware(StaticCacheMiddleware)

# 请求级模型路由（X-LLM-Route）最后注册 = 最外层：上下文覆盖要在进入业务层之前
# 就位，并且要活到流式响应的最后一个 token 发完才撤销。
app.add_middleware(RouteOverrideMiddleware)

app.include_router(router)
app.include_router(admin_router)
app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(collab_router)
app.include_router(write_v3_router)

WEB_DIR = BASE_DIR / "web"


@app.on_event("startup")
async def _startup() -> None:
    # 先恢复上次的运行模式（云端 / 纯本地），再动别的初始化：
    # 否则会先用云端跑一轮，向量列和 LLM 路由都对不上当前模式。
    from app.core import runtime

    runtime.load_mode()
    settings.ensure_dirs()
    init_db()
    # 后台改过的参数存在 app_settings 表里，启动时回灌——否则重启一次全部失效，
    # 而界面上还显示"已保存"，是最容易踩的坑
    try:
        from app.core.params import load_overrides
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            load_overrides(db)
    except Exception:  # noqa: BLE001 参数加载失败不能挡住服务启动
        log.warning("后台参数回灌失败，本次以 .env / 默认值启动", exc_info=True)
    store = get_store()
    info = {
        "llm_route": "见 /api/system/info",
        "vector_backend": store.name,
        "data_dir": str(settings.data_path),
        "official_pdfs": len(list(settings.pdf_dir.glob("*.pdf"))),
    }
    log.info("SciAgent 启动完成：%s", info)

    # 五分钟心跳：本地模型默认 5 分钟没请求就被 Ollama 卸出显存，下一次请求要重新
    # 加载（3B 约 1.5–4 秒），演示第一句会莫名卡住。开关与间隔在后台「服务与安全」组
    try:
        from app.core import keepalive

        keepalive.start()
    except Exception:  # noqa: BLE001 保活起不来不能挡住服务
        log.warning("保活循环启动失败", exc_info=True)

    # 冷启动预热：云平台沙箱唤醒后第一个请求实测 37 s（热态 15 s）。
    # 放后台线程，/health 立刻可通，不等它跑完；失败也只记日志。
    try:
        import threading

        from app.core.warmup import warm_once

        threading.Thread(target=warm_once, kwargs={"tag": "startup"}, daemon=True).start()
    except Exception:  # noqa: BLE001
        log.warning("启动预热未生效", exc_info=True)

    # 论文定期追踪（官方 1.4.2）：默认关，后台「论文追踪」组打开后按间隔扫 arXiv
    try:
        from app.research import watcher

        watcher.start()
    except Exception:  # noqa: BLE001 追踪起不来同样不能挡住服务
        log.warning("论文追踪循环启动失败", exc_info=True)

    # 章节结构自愈：解析器升级后，把库里按旧规则生成的章节树重建一遍。
    # 云端的 data 目录是持久化的（部署只换代码不换库），不做这一步，
    # 用户看到的章节树永远停在旧版本——中文期刊那批就是"黄震华 / 林 / 威 / 1 引 / 言"。
    # 放后台线程：重解析 39 篇要几十秒，不能让 /health 跟着一起等。
    try:
        import threading

        def _heal() -> None:
            from app.db.session import SessionLocal
            from app.pipeline.reparse import heal_structures

            with SessionLocal() as db:
                try:
                    heal_structures(db)
                except Exception:  # noqa: BLE001 自愈失败只记日志，不影响服务
                    log.warning("章节结构自愈失败", exc_info=True)

        threading.Thread(target=_heal, daemon=True, name="structure-heal").start()
    except Exception:  # noqa: BLE001
        log.warning("章节结构自愈未启动", exc_info=True)


@app.on_event("shutdown")
async def _shutdown() -> None:
    try:
        from app.core import keepalive

        await keepalive.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.research import watcher

        await watcher.stop()
    except Exception:  # noqa: BLE001
        pass


@app.get("/health")
def health(deep: bool = False):
    """`deep=1` 时额外做向量库全量对账（数万行，耗几百毫秒，默认关闭）。

    向量库为空时检索会**静默**退化成纯 BM25，服务本身完全正常，所以
    `ok` 仍为 True（避免托管平台误判后重启），用 `vectors.degraded`
    单独暴露问题。
    """
    out = {"ok": True, "service": "sciagent", "version": app.version}
    try:
        from app.rag.store import vector_health

        out["vectors"] = vector_health(deep=deep)
    except Exception as exc:  # noqa: BLE001 健康检查不能因为自身出错而 500
        out["vectors"] = {"error": str(exc)}
    return out


# 首页 HTML 必须每次回源校验：JS/CSS 都挂了 ?v=N 版本号，唯独这个 HTML 没有，
# 于是浏览器缓存住旧 HTML 时，页面会一直引用旧版本的脚本——改了前端却"看不见"，
# 实测就是这么卡住过一次（本地已换成按钮，浏览器里还是旧徽标）。
NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}


@app.get("/")
def index():
    idx = WEB_DIR / "index.html"
    if idx.exists():
        return FileResponse(idx, headers=NO_CACHE)
    return {"message": "前端未构建，请访问 /docs 使用 API"}


@app.get("/admin")
def admin_page():
    """后台控制台。独立单页，不依赖主界面的构建链。"""
    page = WEB_DIR / "admin.html"
    if page.exists():
        return FileResponse(page, headers=NO_CACHE)
    return {"message": "后台页面未找到"}


# 静态资源（app.js / style.css / admin.js 等）
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.port, reload=False)
