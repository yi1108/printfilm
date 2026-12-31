"""旧千知新发短视频：只记录公开地址并生成封面，不复制视频文件。"""
import asyncio
import logging
from pathlib import Path
import tempfile
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal
from .categories import legacy_entry
from .config import get_marketplace_settings
from .models import Asset, Event, Rights, Work
from . import storage

logger = logging.getLogger("marketplace.qianzhi_sync")

# 2026-12-30 晚上的 9233、9236 不在这次同步里。已撤下的广场作品帖号更小，也不会再进来。
POST_FLOOR = 9236
LINK_PREFIX = "qianzhi-link/"
ALLOWED_HOST = "qianzhi-com.oss-cn-hangzhou.aliyuncs.com"
LIST_URL = "https://qianzhi.com/wp-json/zib/v1/bbs/posts"
MAX_PAGES = 5
MAX_PER_TICK = 10
_next_sync = 0.0


def is_link_key(object_key: str | None) -> bool:
    """占位键只表示「去旧站播放」，不能拿去签名或转码。"""
    return bool(object_key and object_key.startswith(LINK_PREFIX))


def _public_object_url(value: str, suffixes: tuple[str, ...]) -> str | None:
    """只接受旧站杭州桶上的 https 对象。拒绝别的主机、跳转参数和账号口令。"""
    if not isinstance(value, str):
        return None
    parsed = urlparse(value.strip())
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    if host != ALLOWED_HOST or parsed.port not in (None, 443):
        return None
    if ".." in path or "\\" in path or not path.lower().endswith(suffixes):
        return None
    return f"https://{ALLOWED_HOST}{path}"


def allowlisted_video_url(value: str) -> str | None:
    return _public_object_url(value, (".mp4",))


def allowlisted_image_url(value: str) -> str | None:
    if not isinstance(value, str) or "spare-pic.svg" in value.lower():
        return None
    return _public_object_url(value, (".jpg", ".jpeg", ".png", ".webp"))


def remote_playback_url(details: dict | None, object_key: str | None) -> str | None:
    """外链作品才返回记下的地址，并且再校验一次主机。"""
    if not is_link_key(object_key):
        return None
    return allowlisted_video_url(str((details or {}).get("video_url") or ""))


def parse_item(raw: dict) -> dict | None:
    """从公开列表取出同步需要的字段。没有合格视频地址的新帖先跳过。"""
    if not isinstance(raw, dict):
        return None
    try:
        wp_id = int(raw.get("id"))
        author_id = int(raw.get("author_id") or 0)
    except (TypeError, ValueError):
        return None
    if raw.get("post_status") != "publish" or raw.get("bbs_type") != "short_video":
        return None
    cover = raw.get("cover") if isinstance(raw.get("cover"), dict) else {}
    plate = raw.get("plate") if isinstance(raw.get("plate"), dict) else {}
    title = str(raw.get("title") or "").strip()
    return {
        "id": wp_id,
        "author_id": author_id,
        "title": (title or f"短视频 {wp_id}")[:200],
        "excerpt": str(raw.get("excerpt") or "")[:2000],
        "plate": str(plate.get("title") or "").strip()[:60],
        "video_url": allowlisted_video_url(str(cover.get("video") or "")),
        "image_url": allowlisted_image_url(str(cover.get("image") or "")),
    }


async def owners_by_wp_post(db: AsyncSession, wp_ids: list[int]) -> dict[int, int]:
    """已有帖（含已撤下的）按帖号对应到原作者，用来幂等，也用来认出作者。"""
    if not wp_ids:
        return {}
    rows = (await db.execute(
        select(Rights.details, Work.owner_id)
        .join(Asset, Asset.id == Rights.asset_id)
        .join(Work, Work.asset_id == Asset.id)
        .where(Rights.details["source"].as_string() == "qianzhi")
        .where(Rights.details["wp_post_id"].as_string().in_([str(item) for item in wp_ids]))
    )).all()
    found: dict[int, int] = {}
    for details, owner_id in rows:
        try:
            found[int((details or {}).get("wp_post_id"))] = int(owner_id)
        except (TypeError, ValueError):
            continue
    return found


async def owner_by_wp_author(db: AsyncSession, author_id: int) -> int | None:
    """同一旧站作者一旦对上过，后面的新帖沿用这个账号。"""
    if not author_id:
        return None
    return await db.scalar(
        select(Work.owner_id)
        .join(Asset, Asset.id == Work.asset_id)
        .join(Rights, Rights.asset_id == Asset.id)
        .where(Rights.details["wp_author_id"].as_string() == str(author_id))
        .limit(1)
    )


def write_cover(video_url: str, image_url: str | None, dest: Path) -> None:
    """有真实封面就下那张图，否则从公开视频抽一帧。视频本体不落盘。"""
    ffmpeg = get_settings().ffmpeg_path or "ffmpeg"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if image_url:
        raw = dest.with_suffix(".src")
        try:
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                response = client.get(image_url)
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/"):
                raise RuntimeError("封面图片不可用")
            if len(response.content) > 8 * 1024 * 1024:
                raise RuntimeError("封面图片过大")
            raw.write_bytes(response.content)
            _ffmpeg_jpeg(ffmpeg, raw, dest, seek=False)
        finally:
            raw.unlink(missing_ok=True)
        if not dest.is_file() or dest.stat().st_size < 100:
            raise RuntimeError("封面为空")
        return
    try:
        _ffmpeg_jpeg(ffmpeg, video_url, dest, seek=True)
    except Exception:
        _ffmpeg_jpeg(ffmpeg, video_url, dest, seek=False)
    if not dest.is_file() or dest.stat().st_size < 100:
        raise RuntimeError("封面为空")


def _ffmpeg_jpeg(ffmpeg: str, source, dest: Path, *, seek: bool) -> None:
    command = [ffmpeg, "-y", "-v", "error", "-protocol_whitelist", "file,https,tls,tcp,http"]
    if seek:
        command.extend(["-ss", "1"])
    command.extend(["-i", str(source), "-frames:v", "1", "-q:v", "3", str(dest)])
    import subprocess
    subprocess.run(command, check=True, timeout=40, capture_output=True)


def _upload_cover(key: str, path: Path, content_type: str) -> None:
    storage.upload(key, path, content_type)


async def _fetch_page(page: int) -> dict:
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        response = await client.get(LIST_URL, params={"type": "short_video", "per_page": 20, "page": page})
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("旧千知列表不是对象")
    return payload


async def _collect(fetch_pages) -> list[dict]:
    found: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        payload = await fetch_pages(page)
        batch = payload.get("items") or []
        if not batch:
            break
        ids: list[int] = []
        for raw in batch:
            item = parse_item(raw)
            if item:
                found.append(item)
                ids.append(item["id"])
        if ids and min(ids) <= POST_FLOOR:
            break
    return found


async def _insert(db: AsyncSession, item: dict, owner_id: int, cover_key: str, cover_size: int) -> None:
    plate = item["plate"] or "其他"
    category = legacy_entry(plate)
    video = Asset(
        owner_id=owner_id, kind="video", filename=f"qianzhi-{item['id']}.mp4", content_type="video/mp4",
        size_bytes=0, object_key=f"{LINK_PREFIX}{item['id']}", status="ready", fingerprint="",
        display_width=0, display_height=0,
    )
    cover = Asset(
        owner_id=owner_id, kind="image", filename=f"qianzhi-{item['id']}.jpg", content_type="image/jpeg",
        size_bytes=cover_size, object_key=cover_key, status="ready", fingerprint="",
        display_width=0, display_height=0,
    )
    db.add(video)
    db.add(cover)
    await db.flush()
    db.add(Rights(
        asset_id=video.id, owner_id=owner_id, version=1,
        details={
            "source": "qianzhi", "legacy": "published", "wp_post_id": str(item["id"]),
            "wp_author_id": str(item["author_id"]), "plate": plate, "video_url": item["video_url"],
            "sync": "link",
        },
        basic_status="approved", full_status="approved", evidence_ids=[],
    ))
    work = Work(
        owner_id=owner_id, asset_id=video.id, cover_asset_id=cover.id, title=item["title"],
        description=item["excerpt"], category=category["name_zh"], category_code=category["code"],
        tags=[], price_fen=0, sale_type="free", unlock_price_fen=0, source="qianzhi",
        audit_status="approved", listed=True, app_editions=["domestic"],
    )
    db.add(work)
    await db.flush()
    db.add(Event(actor_id=owner_id, target_type="work", target_id=work.id, action="qianzhi_link",
                 note=f"wp_post_id={item['id']}"))


async def sync_once(db: AsyncSession | None = None, *, fetch_pages=None, write_cover_file=None, upload_cover=None) -> dict:
    """拉一页新短视频。已存在的帖号跳过，封面失败或作者对不上的留到下一轮。"""
    fetch_pages = fetch_pages or _fetch_page
    write_cover_file = write_cover_file or write_cover
    upload_cover = upload_cover or _upload_cover
    parsed = await _collect(fetch_pages)
    stats = {"imported": 0, "skipped": 0, "seen": len(parsed), "ids": []}

    async def plan(session: AsyncSession):
        existing = await owners_by_wp_post(session, [item["id"] for item in parsed])
        authors = {item["author_id"]: existing[item["id"]] for item in parsed if item["id"] in existing and item["author_id"]}
        pending = []
        for item in parsed:
            if item["id"] <= POST_FLOOR or item["id"] in existing or not item["video_url"]:
                stats["skipped"] += 1
                continue
            owner = authors.get(item["author_id"])
            if owner is None:
                owner = await owner_by_wp_author(session, item["author_id"])
                if owner:
                    authors[item["author_id"]] = owner
            if not owner:
                stats["skipped"] += 1
                logger.info("旧千知帖 %s 的作者 %s 还对不上账号，本轮跳过", item["id"], item["author_id"])
                continue
            pending.append((item, owner))
        pending.sort(key=lambda pair: pair[0]["id"])
        return pending[:MAX_PER_TICK]

    if db is None:
        async with AsyncSessionLocal() as session:
            pending = await plan(session)
    else:
        pending = await plan(db)

    prepared = []
    with tempfile.TemporaryDirectory(prefix="qianzhi-cover-") as directory:
        root = Path(directory)
        for item, owner in pending:
            dest = root / f"{item['id']}.jpg"
            try:
                await asyncio.to_thread(write_cover_file, item["video_url"], item["image_url"], dest)
                key = f"marketplace/qianzhi-covers/{item['id']}.jpg"
                await asyncio.to_thread(upload_cover, key, dest, "image/jpeg")
                prepared.append((item, owner, key, dest.stat().st_size))
            except Exception:
                logger.exception("旧千知帖 %s 封面失败，本轮跳过", item["id"])
                stats["skipped"] += 1

    async def write_rows(session: AsyncSession) -> None:
        for item, owner, key, size in prepared:
            try:
                if item["id"] in await owners_by_wp_post(session, [item["id"]]):
                    stats["skipped"] += 1
                    continue
                await _insert(session, item, owner, key, size)
                await session.commit()
                stats["imported"] += 1
                stats["ids"].append(item["id"])
            except IntegrityError:
                await session.rollback()
                stats["skipped"] += 1
            except Exception:
                await session.rollback()
                logger.exception("旧千知帖 %s 写入失败", item["id"])
                stats["skipped"] += 1

    if db is None:
        async with AsyncSessionLocal() as session:
            await write_rows(session)
    else:
        await write_rows(db)
    return stats


async def maybe_sync() -> None:
    """跟在媒体循环后面，约一分钟看一次，不占用媒体那把库锁。"""
    global _next_sync
    interval = int(get_marketplace_settings().qianzhi_sync_seconds or 0)
    if interval <= 0:
        return
    now = asyncio.get_running_loop().time()
    if now < _next_sync:
        return
    _next_sync = now + interval
    result = await sync_once()
    if result["imported"]:
        logger.info("旧千知地址同步写入 %s 条", result["imported"])
