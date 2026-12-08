"""FastAPI 核对 + 归档发布 API。

路由：
- GET  /healthz                        健康检查与当前根路径配置
- GET  /api/v1/slots                   列出 /dev/disk/by-path 盘槽及解析结果
- GET  /api/v1/targets/{pid}/mounts    查看指定进程的 mountinfo 解析结果与命名空间身份
- POST /api/v1/verify                  按盘槽做一次完整核对（采集前后指纹 + 阻塞项）
- POST /api/v1/recheck                 凭上次结果复核：永远重新取数并与上次基线对照
- GET  /api/v1/last                    已保存的上次结果索引（?slot= 取某盘槽完整记录）

归档发布（流式，内存占用不随文件大小增长）：
- GET  /api/v1/publish/targets          列出盘槽整盘/直接分区在 mountinfo 中的挂载点
- POST /api/v1/publish/preflight        接单前预检：确认目标目录归属与文件名
- PUT  /api/v1/publish                  流式接收归档，发布前复核身份，原子替换旧备份
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError

from . import __version__
from .collector import build_review, collect_verification
from .config import Settings
from .errors import DiskGuardError
from .fingerprint import capture_fingerprint, now_iso
from .models import (
    HealthResponse,
    PublishPreflightRequest,
    PublishPreflightResponse,
    PublishResultResponse,
    PublishTargetEntry,
    RecheckRequest,
    SlotsResponse,
    VerifyRequest,
    VerifyResponse,
)
from .mountinfo import parse_mountinfo
from .publisher import Publisher, validate_filename
from .state import ResultStore
from .sysfs import SystemView


def create_app(
    settings: Settings | None = None,
    store: ResultStore | None = None,
    publisher: Publisher | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or ResultStore(settings.state_dir)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 启动时清扫上次进程遗留的暂存（只动 .part 暂存，不碰正式备份）
        try:
            _publisher.cleanup_orphans()
        except OSError:
            pass
        yield

    app = FastAPI(
        title="disk-guard 退盘占用核对与归档发布 API",
        description=(
            "按 /dev/disk/by-path 盘槽选盘，从 sysfs 追查整盘/分区/多层 holders，"
            "并从指定进程的 mountinfo 关联每层挂载点；未挂载的设备映射同样计为阻塞。"
            "归档发布按流接收大文件，写入限定在接单确认的挂载，发布前重查盘与挂载身份。"
        ),
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.view = SystemView(
        sysfs_root=settings.sysfs_root,
        proc_root=settings.proc_root,
        dev_disk_root=settings.dev_disk_root,
    )
    _publisher = publisher or Publisher(
        view=app.state.view,
        archive_roots=settings.archive_roots,
        state_dir=settings.state_dir,
        chunk_size=settings.publish_chunk_size,
        recheck_interval_bytes=settings.publish_recheck_interval_bytes,
        enforce_staging_dev=settings.publish_enforce_staging_dev,
    )
    app.state.publisher = _publisher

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
                "GET /api/v1/publish/targets",
                "POST /api/v1/publish/preflight",
                "PUT /api/v1/publish",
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

    # ============================================================ 归档发布
    @app.get("/api/v1/publish/targets", tags=["publish"], response_model=dict)
    def publish_targets(
        request: Request,
        slot: str,
        pid: int | None = None,
    ) -> dict[str, Any]:
        """列出该盘槽整盘/直接分区在目标 mountinfo 中的全部挂载点。"""
        publisher: Publisher = request.app.state.publisher
        target_pid = pid if pid is not None else settings.default_pid
        targets = publisher.list_targets(slot, target_pid)
        return {
            "service": "disk-guard",
            "version": __version__,
            "slot": slot,
            "pid": target_pid,
            "archive_roots": list(settings.archive_roots),
            "count": len(targets),
            "targets": targets,
        }

    @app.post(
        "/api/v1/publish/preflight",
        tags=["publish"],
        response_model=PublishPreflightResponse,
    )
    def publish_preflight(
        payload: PublishPreflightRequest, request: Request
    ) -> PublishPreflightResponse:
        """接单预检：确认目标目录是所选整盘/直接分区的挂载点。"""
        publisher: Publisher = request.app.state.publisher
        pid = payload.pid if payload.pid is not None else settings.default_pid
        if payload.filename:
            validate_filename(payload.filename)
        devices, mount_entry = publisher.confirm_mount(payload.slot, pid, payload.target_dir)
        fp = capture_fingerprint(publisher.view, payload.slot, pid)
        return PublishPreflightResponse(
            checked_at=now_iso(),
            slot=payload.slot,
            pid=pid,
            target_dir=payload.target_dir,
            filename=payload.filename,
            admitted=True,
            mount={
                "mount_id": mount_entry.mount_id,
                "major_minor": mount_entry.major_minor,
                "mount_point": mount_entry.mount_point,
                "root": mount_entry.root,
                "fstype": mount_entry.fstype,
                "source": mount_entry.source,
            },
            allowed_devices=[d.to_dict() for d in devices],
            disk={
                "block_name": fp.resolved_block,
                "major_minor": fp.major_minor,
                "diskseq": fp.diskseq,
                "link_target": fp.link_target,
                "slot_map_digest": fp.slot_map_digest,
                "mnt_ns_link": fp.mnt_ns_link,
            },
            candidate_targets=[
                PublishTargetEntry(**item) for item in publisher.list_targets(payload.slot, pid)
            ],
            message_zh=(
                f"预检通过：目标目录 {mount_entry.mount_point} 是盘槽 {payload.slot} 链路设备 "
                f"{mount_entry.major_minor} 的挂载点，可以发起 PUT /api/v1/publish"
            ),
        )

    @app.put("/api/v1/publish", tags=["publish"])
    async def publish_archive(
        request: Request,
        x_slot: str = Header(..., alias="X-Slot"),
        x_target_dir: str = Header(..., alias="X-Target-Dir"),
        x_filename: str = Header(..., alias="X-Filename"),
        x_target_pid: int | None = Header(default=None, alias="X-Target-Pid"),
        x_content_sha256: str | None = Header(default=None, alias="X-Content-SHA256"),
    ) -> JSONResponse:
        """流式接收归档文件并原子发布。

        请求体为原始字节流（``application/octet-stream``）；服务端按固定块
        读取并直接写暂存文件，从不把整文件读入内存。
        """
        publisher: Publisher = request.app.state.publisher
        # 槽位/文件名非法均为 400，由全局 DiskGuardError 处理器统一返回
        slot = SystemView.validate_slot_name(x_slot)
        filename = validate_filename(x_filename)
        pid = x_target_pid if x_target_pid is not None else settings.default_pid
        expected = x_content_sha256.strip().lower() if x_content_sha256 else None
        if expected is not None and (len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected)):
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "validation_error",
                        "message": "X-Content-SHA256 必须是 64 位十六进制字符串",
                        "details": {"header": expected},
                    }
                },
            )
        max_bytes = settings.publish_max_bytes or None

        result = await publisher.publish_stream(
            slot=slot,
            pid=pid,
            target_dir=x_target_dir,
            filename=filename,
            body=request.stream(),
            expected_sha256=expected,
            max_bytes=max_bytes,
        )
        payload = PublishResultResponse(published_at=now_iso(), result=result.to_dict()).model_dump()
        if not result.ok:
            payload["error"] = {
                "code": "publish_aborted",
                "message": result.reason or "发布中止，暂存已清理，旧备份保留",
                "details": result.detail,
            }
            return JSONResponse(status_code=409, content=payload)
        return JSONResponse(status_code=200, content=payload)

    return app


# uvicorn app.main:app 使用的默认实例（读取环境变量）
app = create_app()
