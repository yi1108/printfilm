"""App 在线客服。业务码放在响应体，登录失效仍走统一的 HTTP 401。"""

from functools import wraps

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.deps import get_current_admin, get_current_user
from app.services import live_support
from app.services.live_support import LiveSupportError

router = APIRouter(tags=["live-support"])
admin_router = APIRouter(tags=["admin"])


def fail(code: int, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message, "data": None})


def ok(data) -> dict:
    return {"code": 0, "message": "成功", "data": data}


def guarded(func):
    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except LiveSupportError as exc:
            db = kwargs.get("db")
            if db is not None:
                await db.rollback()
            return fail(exc.code, exc.message)

    return wrapper


async def json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw:
        return {}
    try:
        body = await request.json()
    except Exception:
        raise LiveSupportError(40071, "消息格式不正确") from None
    if not isinstance(body, dict):
        raise LiveSupportError(40071, "消息格式不正确")
    return body


@router.get("/home")
@guarded
async def support_home(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return ok(await live_support.home(db, user))


@router.get("/history")
@guarded
async def support_history(
    pageNum: int = Query(1),
    pageSize: int = Query(20),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return ok(await live_support.history(db, user, pageNum, pageSize))


@router.get("/agent/sessions")
@guarded
async def support_agent_sessions(
    status: str = Query(...),
    pageNum: int = Query(1),
    pageSize: int = Query(20),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return ok(await live_support.agent_sessions(db, user, status, pageNum, pageSize))


@router.get("/sessions/{session_id}/messages")
@guarded
async def support_messages(
    session_id: str,
    beforeSeq: int | None = None,
    afterSeq: int | None = None,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return ok(await live_support.message_page(db, user, session_id, beforeSeq, afterSeq))


@router.post("/consult")
@guarded
async def support_consult(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return ok(await live_support.consult(db, user, await json_body(request)))


@router.post("/sessions/{session_id}/send")
@guarded
async def support_send(
    session_id: str,
    request: Request,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return ok(await live_support.send(db, user, session_id, await json_body(request)))


@router.post("/sessions/{session_id}/read")
@guarded
async def support_read(
    session_id: str,
    request: Request,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await live_support.mark_read(db, user, session_id, await json_body(request))
    return ok(None)


@router.post("/sessions/{session_id}/close")
@guarded
async def support_close(
    session_id: str,
    request: Request,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await json_body(request)
    await live_support.close_session(db, user, session_id)
    return ok(None)


@router.post("/attachments/upload")
@guarded
async def support_upload(
    file: UploadFile = File(...),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return ok(await live_support.save_upload(db, user, await file.read(live_support.IMAGE_LIMIT + 1)))


@router.get("/attachments/{attachment_id}/preview")
@guarded
async def support_preview(attachment_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    data, mime = await live_support.preview(db, user, attachment_id)
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, no-store"})


class AgentUpdate(BaseModel):
    enabled: bool


@admin_router.get("/agents")
async def admin_agents(_admin=Depends(get_current_admin), db: AsyncSession = Depends(get_db)):
    return {"items": await live_support.list_agents(db)}


@admin_router.put("/agents/{user_id}")
async def admin_set_agent(
    user_id: int,
    body: AgentUpdate,
    _admin=Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await live_support.set_agent(db, user_id, body.enabled)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
