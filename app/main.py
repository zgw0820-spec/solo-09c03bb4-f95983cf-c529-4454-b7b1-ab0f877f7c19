"""FastAPI 核对 API。

路由：
- GET  /healthz                        健康检查与当前根路径配置
- GET  /api/v1/slots                   列出 /dev/disk/by-path 盘槽及解析结果
- GET  /api/v1/targets/{pid}/mounts    查看指定进程的 mountinfo 解析结果与命名空间身份
- POST /api/v1/verify                  按盘槽做一次完整核对（采集前后指纹 + 阻塞项）
- POST /api/v1/recheck                 凭上次结果复核：永远重新取数并与上次基线对照
- GET  /api/v1/last                    已保存的上次结果索引（?slot= 取某盘槽完整记录）
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError

from . import __version__
from .collector import build_review, collect_verification
from .config import Settings
from .errors import DiskGuardError
from .fingerprint import now_iso
from .models import (
    HealthResponse,
    RecheckRequest,
    SlotsResponse,
    VerifyRequest,
    VerifyResponse,
)
from .mountinfo import parse_mountinfo
from .state import ResultStore
from .sysfs import SystemView


def create_app(
    settings: Settings | None = None,
    store: ResultStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or ResultStore(settings.state_dir)

    app = FastAPI(
        title="disk-guard 退盘占用核对 API",
        description=(
            "按 /dev/disk/by-path 盘槽选盘，从 sysfs 追查整盘/分区/多层 holders，"
            "并从指定进程的 mountinfo 关联每层挂载点；未挂载的设备映射同样计为阻塞。"
        ),
        version=__version__,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.view = SystemView(
        sysfs_root=settings.sysfs_root,
        proc_root=settings.proc_root,
        dev_disk_root=settings.dev_disk_root,
    )

    # 内部运维 API；样例/前端可能跨源调用，放开 CORS 便于本地核对页面
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(DiskGuardError)
    async def _handle_disk_guard_error(_: Request, exc: DiskGuardError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic v2 的 errors() 可能在 ctx 里携带原始异常对象，需转成可 JSON 序列化内容
        safe_errors: list[dict[str, Any]] = []
        for err in exc.errors():
            item = {key: value for key, value in err.items() if key != "ctx"}
            if "ctx" in err:
                item["ctx"] = {key: str(value) for key, value in err["ctx"].items()}
            safe_errors.append(item)
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "请求参数校验失败",
                    "details": {"errors": safe_errors},
                }
            },
        )

    @app.get("/healthz", response_model=HealthResponse, tags=["meta"])
    def healthz(request: Request) -> HealthResponse:
        view: SystemView = request.app.state.view
        return HealthResponse(
            status="ok",
            service="disk-guard",
            version=__version__,
            time=now_iso(),
            roots={
                "sysfs": settings.sysfs_root,
                "proc": settings.proc_root,
                "dev_disk": settings.dev_disk_root,
                "by_path": str(view.by_path_dir),
            },
            state_dir=settings.state_dir,
            state_writable=store.writable,
        )

    @app.get("/", tags=["meta"])
    def root() -> dict[str, Any]:
        return {
            "service": "disk-guard",
            "version": __version__,
            "endpoints": [
                "GET /healthz",
                "GET /api/v1/slots",
                "GET /api/v1/targets/{pid}/mounts",
                "POST /api/v1/verify",
                "POST /api/v1/recheck",
                "GET /api/v1/last",
            ],
            "docs": "/docs",
        }

    @app.get("/api/v1/slots", response_model=SlotsResponse, tags=["disk"])
    def list_slots(request: Request) -> SlotsResponse:
        data = request.app.state.view.list_slots()
        return SlotsResponse(**data)

    @app.get("/api/v1/targets/{pid}/mounts", tags=["proc"])
    def target_mounts(pid: int, request: Request) -> dict[str, Any]:
        view: SystemView = request.app.state.view
        text = view.read_mountinfo(pid)
        entries = parse_mountinfo(text)
        ns = view.namespace_identity(pid)
        return {
            "pid": pid,
            "namespace": ns.__dict__ if ns else None,
            "mount_count": len(entries),
            "mounts": [entry.to_dict() for entry in entries],
        }

    @app.post("/api/v1/verify", response_model=VerifyResponse, tags=["verify"])
    def verify(payload: VerifyRequest, request: Request) -> VerifyResponse:
        view: SystemView = request.app.state.view
        store: ResultStore = request.app.state.store
        response = collect_verification(view, payload)
        if payload.save:
            store.save(
                payload.slot,
                response.model_dump(mode="json"),
                payload.model_dump(mode="json"),
            )
        return response

    @app.post("/api/v1/recheck", response_model=VerifyResponse, tags=["verify"])
    def recheck(payload: RecheckRequest, request: Request) -> VerifyResponse:
        view: SystemView = request.app.state.view
        store: ResultStore = request.app.state.store

        record = store.load(payload.slot) if payload.slot else store.latest()
        if record is None:
            from .errors import NoLastResultError

            raise NoLastResultError(
                "没有找到上次核对结果：请先对目标盘槽调用 POST /api/v1/verify 建立基线，"
                "或在请求中指定 slot",
                details={"slot": payload.slot},
            )

        slot = payload.slot or record.get("slot")
        saved_request = record.get("request") or {}
        pid = payload.pid if payload.pid is not None else saved_request.get("pid", settings.default_pid)

        # 关键：复核必须重新取数，绝不直接回放旧结果
        fresh_request = VerifyRequest(slot=slot, pid=pid, save=payload.save)
        fresh = collect_verification(view, fresh_request)

        review = build_review(fresh, record)
        fresh.review = review

        if review.recheck_required:
            fresh.recheck_required = True
            fresh.conclusion = "needs_recheck"
            prefix = "【复核待重查】" + "；".join(review.reasons_zh) + "。"
            if review.prompt_zh:
                prefix += review.prompt_zh
            fresh.message_zh = prefix + fresh.message_zh
            if review.disk_replaced and review.prompt_zh:
                fresh.warnings.append(review.prompt_zh)

        if payload.save:
            store.save(
                slot,
                fresh.model_dump(mode="json"),
                fresh_request.model_dump(mode="json"),
            )
        return fresh

    @app.get("/api/v1/last", tags=["state"])
    def last_results(request: Request, slot: str | None = None) -> dict[str, Any]:
        store: ResultStore = request.app.state.store
        if slot is not None:
            record = store.load(slot)
            if record is None:
                from .errors import NoLastResultError

                raise NoLastResultError(f"盘槽 {slot!r} 没有已保存的上次核对结果")
            return record
        return {"records": store.index(), "state_writable": store.writable}

    return app


# uvicorn app.main:app 使用的默认实例（读取环境变量）
app = create_app()
