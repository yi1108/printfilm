"""在线客服会话规则，与 App 联调约定对齐。

PrintFilm 没有 Apple 临时游客。已注销和停用账号无法登录，因此也不能成为客服。
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import User
from app.models_live_support import (
    LiveSupportAgent,
    LiveSupportAttachment,
    LiveSupportEvent,
    LiveSupportMessage,
    LiveSupportSession,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
IMAGE_LIMIT = 5 * 1024 * 1024
SEND_LIMIT = 20
ATTACHMENT_TTL = timedelta(hours=24)
PAGE_MAX = 50
CLIENT_MESSAGE_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class LiveSupportError(Exception):
    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class Outgoing:
    client_message_id: str
    kind: str
    text: str | None
    attachment_id: str | None
    round: int | None
    first_reply: bool | None
    agent_fields: bool


def new_id() -> str:
    """19 位十进制字符串。只按字符串传输，不转成 JS Number。"""
    return f"{int(datetime.now(timezone.utc).timestamp() * 1000):013d}{secrets.randbelow(1_000_000):06d}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return as_utc(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def person_name(user) -> str:
    nickname = (getattr(user, "nickname", None) or "").strip()
    username = (getattr(user, "username", None) or "").strip()
    return nickname or username or "用户"


def storage_root() -> Path:
    root = Path(__file__).resolve().parents[2] / "data" / "live-support"
    root.mkdir(parents=True, exist_ok=True)
    return root


def stored_file(name: str) -> Path:
    root = storage_root().resolve()
    path = (root / name).resolve()
    if path.parent != root:
        raise LiveSupportError(40071, "图片无效")
    return path


def parse_outgoing(body: dict, *, allow_agent_fields: bool) -> Outgoing:
    if not isinstance(body, dict):
        raise LiveSupportError(40071, "消息格式不正确")
    client_id = body.get("clientMessageId")
    kind = body.get("type")
    if not isinstance(client_id, str) or CLIENT_MESSAGE_ID.fullmatch(client_id) is None:
        raise LiveSupportError(40071, "消息编号不正确")
    if kind not in {"TEXT", "IMAGE"}:
        raise LiveSupportError(40071, "消息类型不正确")
    agent_fields = "round" in body or "firstReply" in body
    if agent_fields and not allow_agent_fields:
        raise LiveSupportError(40071, "用户消息不能携带接待参数")
    text = body.get("text")
    attachment_id = body.get("attachmentId")
    if kind == "TEXT":
        if not isinstance(text, str) or attachment_id not in (None, ""):
            raise LiveSupportError(40071, "文本消息格式不正确")
        text = text.strip()
        if not 1 <= len(text) <= 1000:
            raise LiveSupportError(40071, "文本长度需为 1 至 1000 字")
        attachment_id = None
    else:
        if not isinstance(attachment_id, str) or not attachment_id or text not in (None, ""):
            raise LiveSupportError(40071, "图片消息格式不正确")
        text = None
    rnd = body.get("round") if agent_fields else None
    first = body.get("firstReply") if agent_fields else None
    if allow_agent_fields:
        if not isinstance(rnd, int) or isinstance(rnd, bool) or rnd < 1:
            raise LiveSupportError(40071, "接待轮次不正确")
        if not isinstance(first, bool):
            raise LiveSupportError(40071, "是否首回不正确")
    return Outgoing(client_id, kind, text, attachment_id, rnd, first, agent_fields)


async def review_text(content: str) -> None:
    if not get_settings().aliyun_image_moderation_enabled:
        return
    from app.services.aliyun_image_moderation import moderate

    try:
        await moderate("prompt", content)
    except ValueError:
        raise LiveSupportError(40064, "内容未通过审核，请修改后重试。") from None
    except Exception:
        raise LiveSupportError(40064, "审核服务暂不可用，请稍后重试。") from None


async def review_image(path: Path) -> None:
    if not get_settings().aliyun_image_moderation_enabled:
        return
    from app.services.aliyun_image_moderation import moderate

    try:
        await moderate("image", path)
    except ValueError:
        raise LiveSupportError(40064, "图片未通过审核，请重新选择。") from None
    except Exception:
        raise LiveSupportError(40064, "审核服务暂不可用，请稍后重试。") from None


async def agent_enabled(db: AsyncSession, user_id: int) -> bool:
    row = await db.get(LiveSupportAgent, user_id)
    return bool(row and row.enabled)


async def find_message(db: AsyncSession, client_message_id: str) -> LiveSupportMessage | None:
    return await db.scalar(select(LiveSupportMessage).where(LiveSupportMessage.client_message_id == client_message_id))


def receipt(result: str, session_id: str | None, message: LiveSupportMessage | None = None) -> dict:
    return {
        "result": result,
        "conversationId": session_id,
        "messageId": None if message is None else message.id,
        "seq": None if message is None else message.seq,
    }


async def sent_for(db: AsyncSession, user_id: int, client_message_id: str) -> dict | None:
    existing = await find_message(db, client_message_id)
    if existing is None:
        return None
    if existing.sender_id != user_id:
        raise LiveSupportError(40071, "消息编号冲突")
    return receipt("SENT", existing.session_id, existing)


async def count_recent_sends(db: AsyncSession, user_id: int) -> int:
    since = utcnow() - timedelta(seconds=60)
    return int(await db.scalar(
        select(func.count()).select_from(LiveSupportMessage).where(
            LiveSupportMessage.sender_id == user_id,
            LiveSupportMessage.created_at >= since,
        )
    ) or 0)


async def unread_count(db: AsyncSession, session: LiveSupportSession, role: str) -> int:
    if role == "AGENT" and session.status == "WAITING":
        statement = select(func.count()).select_from(LiveSupportMessage).where(
            LiveSupportMessage.session_id == session.id,
            LiveSupportMessage.sender_role == "CUSTOMER",
            LiveSupportMessage.round == session.round,
        )
    elif role == "AGENT":
        statement = select(func.count()).select_from(LiveSupportMessage).where(
            LiveSupportMessage.session_id == session.id,
            LiveSupportMessage.sender_role == "CUSTOMER",
            LiveSupportMessage.seq > session.agent_read_seq,
        )
    else:
        statement = select(func.count()).select_from(LiveSupportMessage).where(
            LiveSupportMessage.session_id == session.id,
            LiveSupportMessage.sender_role == "AGENT",
            LiveSupportMessage.seq > session.customer_read_seq,
        )
    return int(await db.scalar(statement) or 0)


async def session_card(db: AsyncSession, session: LiveSupportSession, viewer_id: int) -> dict:
    role = "CUSTOMER" if session.customer_id == viewer_id else "AGENT"
    return {
        "id": session.id,
        "viewerRole": role,
        "status": session.status,
        "round": session.round,
        "customerName": session.customer_name,
        "agentName": session.agent_name,
        "lastMessage": session.last_message,
        "lastTime": format_time(session.last_time),
        "unreadCount": await unread_count(db, session, role),
        "createdAt": format_time(session.created_at),
        "firstReplyAt": format_time(session.first_reply_at),
        "closedAt": format_time(session.closed_at),
    }


def viewer_role(session: LiveSupportSession, user_id: int, enabled: bool) -> str | None:
    if session.customer_id == user_id:
        return "CUSTOMER"
    if not enabled:
        return None
    if session.status == "WAITING":
        return "AGENT"
    if session.agent_id == user_id and session.status in {"WAITING", "SERVING", "CLOSED"}:
        return "AGENT"
    return None


async def require_session(db: AsyncSession, session_id: str) -> LiveSupportSession:
    session = await db.get(LiveSupportSession, session_id)
    if session is None:
        raise LiveSupportError(40371, "当前会话无权访问")
    return session


async def home(db: AsyncSession, user) -> dict:
    enabled = await agent_enabled(db, user.id)
    customer_unread = int(await db.scalar(
        select(func.count()).select_from(LiveSupportMessage).join(
            LiveSupportSession, LiveSupportSession.id == LiveSupportMessage.session_id,
        ).where(
            LiveSupportSession.customer_id == user.id,
            LiveSupportMessage.sender_role == "AGENT",
            LiveSupportMessage.seq > LiveSupportSession.customer_read_seq,
        )
    ) or 0)
    agent_unread = 0
    waiting = 0
    if enabled:
        agent_unread = int(await db.scalar(
            select(func.count()).select_from(LiveSupportMessage).join(
                LiveSupportSession, LiveSupportSession.id == LiveSupportMessage.session_id,
            ).where(
                LiveSupportSession.agent_id == user.id,
                LiveSupportSession.status == "SERVING",
                LiveSupportMessage.sender_role == "CUSTOMER",
                LiveSupportMessage.seq > LiveSupportSession.agent_read_seq,
            )
        ) or 0)
        waiting = int(await db.scalar(
            select(func.count()).select_from(LiveSupportSession).where(
                LiveSupportSession.status == "WAITING",
                LiveSupportSession.customer_id != user.id,
            )
        ) or 0)
    current = await db.scalar(select(LiveSupportSession).where(
        LiveSupportSession.customer_id == user.id,
        LiveSupportSession.status != "CLOSED",
    ))
    return {
        "agentEnabled": enabled,
        "customerUnread": customer_unread,
        "agentUnread": agent_unread,
        "waitingCount": waiting,
        "current": None if current is None else await session_card(db, current, user.id),
    }


def page_bounds(page_num: int, page_size: int) -> tuple[int, int]:
    if page_num < 1 or page_size < 1 or page_size > PAGE_MAX:
        raise LiveSupportError(40071, "分页参数不正确")
    return page_num, page_size


async def history(db: AsyncSession, user, page_num: int, page_size: int) -> dict:
    page_num, page_size = page_bounds(page_num, page_size)
    filters = (LiveSupportSession.customer_id == user.id,)
    total = int(await db.scalar(select(func.count()).select_from(LiveSupportSession).where(*filters)) or 0)
    rows = (await db.scalars(
        select(LiveSupportSession).where(*filters)
        .order_by(LiveSupportSession.last_time.desc(), LiveSupportSession.id.desc())
        .offset((page_num - 1) * page_size).limit(page_size)
    )).all()
    return {"records": [await session_card(db, row, user.id) for row in rows], "total": total}


async def agent_sessions(db: AsyncSession, user, status: str, page_num: int, page_size: int) -> dict:
    if status not in {"WAITING", "SERVING", "CLOSED"}:
        raise LiveSupportError(40071, "会话状态不正确")
    if not await agent_enabled(db, user.id):
        raise LiveSupportError(40371, "当前账号不是客服")
    page_num, page_size = page_bounds(page_num, page_size)
    filters = [LiveSupportSession.status == status]
    if status == "WAITING":
        filters.append(LiveSupportSession.customer_id != user.id)
        order = (LiveSupportSession.created_at.asc(), LiveSupportSession.id.asc())
    else:
        filters.append(LiveSupportSession.agent_id == user.id)
        order = (LiveSupportSession.last_time.desc(), LiveSupportSession.id.desc())
    total = int(await db.scalar(select(func.count()).select_from(LiveSupportSession).where(*filters)) or 0)
    rows = (await db.scalars(
        select(LiveSupportSession).where(*filters).order_by(*order)
        .offset((page_num - 1) * page_size).limit(page_size)
    )).all()
    return {"records": [await session_card(db, row, user.id) for row in rows], "total": total}


def message_filters(session: LiveSupportSession, role: str):
    filters = [LiveSupportMessage.session_id == session.id]
    if role == "AGENT" and session.status == "WAITING":
        filters.append(LiveSupportMessage.sender_role == "CUSTOMER")
        filters.append(LiveSupportMessage.round == session.round)
    return filters


async def message_page(db: AsyncSession, user, session_id: str, before_seq: int | None, after_seq: int | None) -> dict:
    if before_seq is not None and after_seq is not None:
        raise LiveSupportError(40071, "不能同时按前后序号拉取")
    for cursor in (before_seq, after_seq):
        if cursor is not None and (not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 1):
            raise LiveSupportError(40071, "消息序号不正确")
    session = await require_session(db, session_id)
    role = viewer_role(session, user.id, await agent_enabled(db, user.id))
    if role is None:
        raise LiveSupportError(40371, "当前会话无权访问")
    filters = message_filters(session, role)
    if after_seq is not None:
        rows = (await db.scalars(
            select(LiveSupportMessage).where(*filters, LiveSupportMessage.seq > after_seq)
            .order_by(LiveSupportMessage.seq.asc()).limit(51)
        )).all()
        has_more = len(rows) > 50
        chosen = rows[:50]
    elif before_seq is not None:
        rows = (await db.scalars(
            select(LiveSupportMessage).where(*filters, LiveSupportMessage.seq < before_seq)
            .order_by(LiveSupportMessage.seq.desc()).limit(51)
        )).all()
        has_more = len(rows) > 50
        chosen = list(reversed(rows[:50]))
    else:
        rows = (await db.scalars(
            select(LiveSupportMessage).where(*filters).order_by(LiveSupportMessage.seq.desc()).limit(51)
        )).all()
        has_more = len(rows) > 50
        chosen = list(reversed(rows[:50]))
    messages = []
    for item in chosen:
        messages.append({
            "id": item.id,
            "seq": item.seq,
            "senderRole": item.sender_role,
            "senderName": item.sender_name,
            "type": item.type,
            "text": item.text,
            "attachmentId": item.attachment_id,
            "createdAt": format_time(item.created_at),
            "clientMessageId": item.client_message_id if item.sender_id == user.id else None,
        })
    return {
        "session": await session_card(db, session, user.id),
        "messages": messages,
        "hasMore": has_more,
        "events": [],
    }


async def bind_attachment(db: AsyncSession, user_id: int, outgoing: Outgoing) -> LiveSupportAttachment | None:
    if outgoing.kind != "IMAGE":
        await review_text(outgoing.text or "")
        return None
    attachment = await db.get(LiveSupportAttachment, outgoing.attachment_id)
    if attachment is None or attachment.uploader_id != user_id or attachment.message_id:
        raise LiveSupportError(40071, "图片无效或已使用")
    if as_utc(attachment.created_at) < utcnow() - ATTACHMENT_TTL:
        raise LiveSupportError(40071, "图片已过期，请重新上传")
    return attachment


async def ensure_rate(db: AsyncSession, user_id: int) -> None:
    if await count_recent_sends(db, user_id) >= SEND_LIMIT:
        raise LiveSupportError(40071, "发送过于频繁，请稍后再试")


async def append_message(
    db: AsyncSession,
    session: LiveSupportSession,
    user,
    role: str,
    outgoing: Outgoing,
    attachment: LiveSupportAttachment | None,
) -> LiveSupportMessage:
    now = utcnow()
    message = LiveSupportMessage(
        id=new_id(),
        session_id=session.id,
        seq=session.next_seq,
        round=session.round,
        sender_id=user.id,
        sender_role=role,
        sender_name=person_name(user),
        type=outgoing.kind,
        text=outgoing.text,
        attachment_id=None if attachment is None else attachment.id,
        client_message_id=outgoing.client_message_id,
        created_at=now,
    )
    session.next_seq += 1
    session.last_message = outgoing.text[:200] if outgoing.text else "[图片]"
    session.last_time = now
    db.add(message)
    if attachment is not None:
        attachment.message_id = message.id
    recipient = session.agent_id if role == "CUSTOMER" else session.customer_id
    route = "support_agent_chat" if role == "CUSTOMER" else "support_customer_chat"
    if recipient:
        db.add(LiveSupportEvent(
            id=new_id(),
            session_id=session.id,
            recipient_user_id=recipient,
            route=route,
            created_at=now,
        ))
    await db.flush()
    return message


async def open_or_create(db: AsyncSession, user) -> LiveSupportSession:
    existing = await db.scalar(
        select(LiveSupportSession)
        .where(LiveSupportSession.customer_id == user.id, LiveSupportSession.status != "CLOSED")
        .with_for_update()
    )
    if existing is not None:
        return existing
    now = utcnow()
    session = LiveSupportSession(
        id=new_id(),
        customer_id=user.id,
        customer_name=person_name(user),
        status="WAITING",
        round=1,
        next_seq=1,
        customer_read_seq=0,
        agent_read_seq=0,
        last_message="",
        last_time=now,
        created_at=now,
    )
    db.add(session)
    await db.flush()
    return session


async def consult(db: AsyncSession, user, body: dict) -> dict:
    outgoing = parse_outgoing(body, allow_agent_fields=False)
    for attempt in range(2):
        try:
            already = await sent_for(db, user.id, outgoing.client_message_id)
            if already:
                return already
            await ensure_rate(db, user.id)
            attachment = await bind_attachment(db, user.id, outgoing)
            session = await open_or_create(db, user)
            message = await append_message(db, session, user, "CUSTOMER", outgoing, attachment)
            await db.commit()
            return receipt("SENT", session.id, message)
        except IntegrityError:
            await db.rollback()
            if attempt == 1:
                raise LiveSupportError(40071, "请稍后重试") from None
    raise LiveSupportError(40071, "请稍后重试")


async def lock_session(db: AsyncSession, session_id: str) -> LiveSupportSession:
    session = await db.scalar(
        select(LiveSupportSession).where(LiveSupportSession.id == session_id).with_for_update()
    )
    if session is None:
        raise LiveSupportError(40371, "当前会话无权访问")
    return session


async def claim_first_reply(db: AsyncSession, session: LiveSupportSession, user, outgoing: Outgoing) -> dict | None:
    if outgoing.round != session.round:
        raise LiveSupportError(40071, "会话轮次已变化，请刷新后再发")
    if not outgoing.first_reply:
        raise LiveSupportError(40071, "待回复会话需要以首回发送")
    now = utcnow()
    await db.execute(
        update(LiveSupportSession)
        .where(
            LiveSupportSession.id == session.id,
            LiveSupportSession.status == "WAITING",
            LiveSupportSession.round == outgoing.round,
        )
        .values(
            status="SERVING",
            agent_id=user.id,
            agent_name=person_name(user),
            first_reply_at=now,
            claim_token=outgoing.client_message_id,
        )
    )
    db.expire(session)
    await db.refresh(session)
    if session.claim_token == outgoing.client_message_id and session.agent_id == user.id and session.status == "SERVING":
        return None
    if session.status == "WAITING":
        return receipt("PENDING", session.id)
    return receipt("ALREADY_HANDLED", session.id)


async def send(db: AsyncSession, user, session_id: str, body: dict) -> dict:
    enabled = await agent_enabled(db, user.id)
    session = await lock_session(db, session_id)
    role = viewer_role(session, user.id, enabled)
    if role is None:
        if enabled and session.customer_id != user.id and session.status == "SERVING":
            return receipt("ALREADY_HANDLED", session.id)
        raise LiveSupportError(40371, "当前会话无权访问")
    client_id = body.get("clientMessageId") if isinstance(body, dict) else None
    if isinstance(client_id, str):
        already = await sent_for(db, user.id, client_id)
        if already:
            return already
    if session.status == "CLOSED":
        raise LiveSupportError(40971, "咨询已结束")
    outgoing = parse_outgoing(body, allow_agent_fields=role == "AGENT")
    if role == "AGENT" and session.status == "WAITING":
        pending = await claim_first_reply(db, session, user, outgoing)
        if pending:
            return pending
    elif role == "AGENT":
        if session.agent_id != user.id:
            return receipt("ALREADY_HANDLED", session.id)
        if outgoing.first_reply or outgoing.round != session.round:
            raise LiveSupportError(40071, "请按当前轮次作为后续消息发送")
    await ensure_rate(db, user.id)
    attachment = await bind_attachment(db, user.id, outgoing)
    message = await append_message(db, session, user, role, outgoing, attachment)
    await db.commit()
    return receipt("SENT", session.id, message)


async def mark_read(db: AsyncSession, user, session_id: str, body: dict) -> None:
    if not isinstance(body, dict):
        raise LiveSupportError(40071, "已读参数不正确")
    read_seq = body.get("readSeq")
    if not isinstance(read_seq, int) or isinstance(read_seq, bool) or read_seq < 1:
        raise LiveSupportError(40071, "已读序号不正确")
    session = await lock_session(db, session_id)
    role = viewer_role(session, user.id, await agent_enabled(db, user.id))
    if role is None:
        raise LiveSupportError(40371, "当前会话无权访问")
    if role == "AGENT" and session.status == "WAITING":
        return
    capped = min(read_seq, max(session.next_seq - 1, 0))
    if role == "CUSTOMER":
        if capped > session.customer_read_seq:
            session.customer_read_seq = capped
    elif role == "AGENT" and session.agent_id == user.id:
        if capped > session.agent_read_seq:
            session.agent_read_seq = capped
    else:
        raise LiveSupportError(40371, "当前会话无权访问")
    await db.commit()


async def close_session(db: AsyncSession, user, session_id: str) -> None:
    session = await lock_session(db, session_id)
    role = viewer_role(session, user.id, await agent_enabled(db, user.id))
    if role is None:
        raise LiveSupportError(40371, "当前会话无权访问")
    if session.status == "CLOSED":
        raise LiveSupportError(40971, "咨询已结束")
    if role == "AGENT" and not (session.status == "SERVING" and session.agent_id == user.id):
        raise LiveSupportError(40071, "待回复会话需先回复后才能结束")
    session.status = "CLOSED"
    session.closed_at = utcnow()
    await db.commit()


def image_kind(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    return None


async def save_upload(db: AsyncSession, user, data: bytes) -> dict:
    if len(data) < 8 or len(data) > IMAGE_LIMIT:
        raise LiveSupportError(40071, "图片需为不超过 5MB 的 JPEG 或 PNG")
    kind = image_kind(data)
    if kind is None:
        raise LiveSupportError(40071, "图片需为 JPEG 或 PNG")
    mime, suffix = kind
    attachment_id = new_id()
    name = f"{attachment_id}{suffix}"
    path = stored_file(name)
    path.write_bytes(data)
    try:
        await review_image(path)
    except LiveSupportError:
        path.unlink(missing_ok=True)
        raise
    db.add(LiveSupportAttachment(
        id=attachment_id,
        uploader_id=user.id,
        stored_name=name,
        mime=mime,
        size=len(data),
        created_at=utcnow(),
    ))
    await db.commit()
    return {"attachmentId": attachment_id}


async def load_owned_message(db: AsyncSession, attachment_id: str) -> tuple[LiveSupportAttachment, LiveSupportMessage | None]:
    attachment = await db.get(LiveSupportAttachment, attachment_id)
    if attachment is None:
        raise LiveSupportError(40071, "图片无效")
    message = None
    if attachment.message_id:
        message = await db.get(LiveSupportMessage, attachment.message_id)
    return attachment, message


async def preview(db: AsyncSession, user, attachment_id: str) -> tuple[bytes, str]:
    attachment, message = await load_owned_message(db, attachment_id)
    if attachment.uploader_id != user.id:
        if message is None:
            raise LiveSupportError(40371, "当前图片无权访问")
        session = await require_session(db, message.session_id)
        role = viewer_role(session, user.id, await agent_enabled(db, user.id))
        if role is None:
            raise LiveSupportError(40371, "当前图片无权访问")
        if role == "AGENT" and session.status == "WAITING" and message.round != session.round:
            raise LiveSupportError(40371, "当前图片无权访问")
    path = stored_file(attachment.stored_name)
    if not path.is_file():
        raise LiveSupportError(40071, "图片无效")
    return path.read_bytes(), attachment.mime


async def requeue_serving(db: AsyncSession, agent_id: int) -> None:
    rows = (await db.scalars(select(LiveSupportSession).where(
        LiveSupportSession.agent_id == agent_id,
        LiveSupportSession.status == "SERVING",
    ))).all()
    for session in rows:
        last_agent_seq = await db.scalar(select(func.max(LiveSupportMessage.seq)).where(
            LiveSupportMessage.session_id == session.id,
            LiveSupportMessage.sender_role == "AGENT",
        ))
        session.status = "WAITING"
        session.agent_id = None
        session.agent_name = None
        session.claim_token = None
        session.agent_read_seq = 0
        session.round += 1
        if last_agent_seq:
            await db.execute(
                update(LiveSupportMessage)
                .where(
                    LiveSupportMessage.session_id == session.id,
                    LiveSupportMessage.sender_role == "CUSTOMER",
                    LiveSupportMessage.seq > last_agent_seq,
                )
                .values(round=session.round)
            )


async def list_agents(db: AsyncSession) -> list[dict]:
    rows = (await db.execute(
        select(LiveSupportAgent, User)
        .join(User, User.id == LiveSupportAgent.user_id)
        .where(LiveSupportAgent.enabled.is_(True))
        .order_by(LiveSupportAgent.updated_at.desc(), LiveSupportAgent.user_id.asc())
    )).all()
    return [
        {
            "user_id": user.id,
            "email": user.email,
            "username": user.username,
            "nickname": user.nickname,
            "enabled": agent.enabled,
        }
        for agent, user in rows
    ]


async def set_agent(db: AsyncSession, user_id: int, enabled: bool) -> dict:
    user = await db.get(User, user_id)
    if user is None or user.closed_at is not None or user.role == "suspended":
        raise LookupError("用户不存在或已停用")
    row = await db.get(LiveSupportAgent, user_id)
    now = utcnow()
    if row is None:
        row = LiveSupportAgent(user_id=user_id, enabled=enabled, created_at=now, updated_at=now)
        db.add(row)
    else:
        row.enabled = enabled
        row.updated_at = now
    if not enabled:
        await requeue_serving(db, user_id)
    await db.commit()
    return {
        "user_id": user.id,
        "email": user.email,
        "username": user.username,
        "nickname": user.nickname,
        "enabled": row.enabled,
    }
