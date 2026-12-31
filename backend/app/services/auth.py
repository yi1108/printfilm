import base64
import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
settings = get_settings()
ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return pwd_context.verify(plain, hashed)
    except (ValueError, TypeError):
        return False


def verify_wp_password(plain: str, stored: str) -> bool:
    """按 WordPress 6.8 的 $wp 前缀校验：HMAC-SHA384 后再验 bcrypt。不 trim。"""
    if not stored or not stored.startswith("$wp$2"):
        return False
    try:
        import bcrypt
        digest = hmac.new(b"wp-sha384", plain.encode("utf-8"), hashlib.sha384).digest()
        return bcrypt.checkpw(base64.b64encode(digest), stored[3:].encode("ascii"))
    except Exception:
        return False


async def get_user_for_login(db: AsyncSession, identifier: str) -> User | None:
    """用户名或邮箱登录。邮箱优先，已注销和停用账号不能登录。"""
    ident = identifier.strip().lower()
    if not ident:
        return None
    result = await db.execute(
        select(User).where(
            User.closed_at.is_(None),
            User.role != "suspended",
            or_(func.lower(User.email) == ident, func.lower(User.username) == ident),
        )
    )
    rows = list(result.scalars().all())
    for user in rows:
        if (user.email or "").lower() == ident:
            return user
    return rows[0] if rows else None


async def password_matches(db: AsyncSession, user: User, plain: str) -> bool:
    """先验现有 bcrypt。旧站摘要通过后立即改成 bcrypt 并清掉过渡字段。"""
    if user.hashed_password and verify_password(plain, user.hashed_password):
        return True
    if not verify_wp_password(plain, user.legacy_wp_hash or ""):
        return False
    try:
        user.hashed_password = hash_password(plain)
        user.legacy_wp_hash = None
        await db.commit()
        await db.refresh(user)
    except Exception:
        await db.rollback()
    return True


def create_access_token(subject: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)
    return jwt.encode({"sub": subject, "exp": expire}, settings.secret_key, algorithm=ALGORITHM)


def decode_token(token: str) -> str | None:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        return str(sub) if sub else None
    except JWTError:
        return None


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    """只返回可登录账号，已注销邮箱不能被资料修改或密码重置复用。"""
    result = await db.execute(select(User).where(User.email == email, User.closed_at.is_(None)))
    return result.scalar_one_or_none()


async def get_user_by_id(db: AsyncSession, user_id: int) -> User | None:
    """认证查询排除注销墓碑，使注销前签发的 JWT 立即失效。"""
    result = await db.execute(select(User).where(User.id == user_id, User.closed_at.is_(None)))
    return result.scalar_one_or_none()
