"""Alibaba Cloud Green checks for Studio text-to-image."""
import asyncio
import json
import logging
from pathlib import Path
from uuid import uuid4

from app.config import get_settings

logger = logging.getLogger(__name__)


def _client():
    from alibabacloud_green20220302.client import Client
    from alibabacloud_tea_openapi.models import Config

    settings = get_settings()
    if not settings.aliyun_moderation_access_key_id or not settings.aliyun_moderation_access_key_secret:
        raise RuntimeError("Missing moderation credentials")
    region = settings.aliyun_moderation_region
    return Client(Config(
        access_key_id=settings.aliyun_moderation_access_key_id,
        access_key_secret=settings.aliyun_moderation_access_key_secret,
        region_id=region, endpoint=f"green-cip.{region}.aliyuncs.com",
        connect_timeout=5000, read_timeout=15000,
    ))
def _upload(client, path: Path) -> dict:
    import oss2

    token = client.describe_upload_token()
    if token.status_code != 200 or token.body.code != 200 or not token.body.data:
        raise RuntimeError("Moderation upload token unavailable")
    data = token.body.data
    bucket = oss2.Bucket(
        oss2.StsAuth(data.access_key_id, data.access_key_secret, data.security_token),
        data.oss_internet_end_point, data.bucket_name, connect_timeout=10,
    )
    name = f"{data.file_name_prefix}{uuid4().hex}{path.suffix}"
    bucket.put_object_from_file(name, str(path))
    return {"ossBucketName": data.bucket_name, "ossObjectName": name}


def _check(kind: str, value: str | Path) -> str:
    from alibabacloud_green20220302 import models

    client = _client()
    if kind == "prompt":
        response = client.text_moderation_plus(models.TextModerationPlusRequest(
            service="llm_query_moderation",
            service_parameters=json.dumps({"content": value}, ensure_ascii=False),
        ))
    else:
        params = _upload(client, value) if isinstance(value, Path) else {"imageUrl": value}
        response = client.image_moderation(models.ImageModerationRequest(
            service="aigcCheck",
            service_parameters=json.dumps(params),
        ))
    return _risk_level(response)


def _risk_level(response) -> str:
    if response.status_code != 200 or response.body.code != 200 or not response.body.data:
        raise RuntimeError("Invalid moderation response")
    level = response.body.data.risk_level
    if level not in {"none", "low", "medium", "high"}:
        raise RuntimeError("Unknown moderation risk level")
    return level


async def moderate(kind: str, value: str | Path) -> None:
    if kind == "prompt" and len(str(value).encode("utf-16-le")) // 2 > 2000:
        raise ValueError("文生图提示词及反向提示词合计超过内容审核长度限制，请精简后重试。")
    try:
        level = await asyncio.to_thread(_check, kind, value)
    except Exception as exc:
        logger.warning("Alibaba Cloud moderation unavailable kind=%s error_type=%s", kind, type(exc).__name__)
        raise RuntimeError("内容审核服务暂不可用，请稍后重试。") from None
    if level != "none":
        message = "提示词未通过内容审核，请修改后重试。" if kind == "prompt" else "生成图片未通过内容审核，请调整提示词后重试。"
        raise ValueError(message)


def _video_request(path: Path | None, task_id: str | None) -> str | None:
    from alibabacloud_green20220302 import models

    client = _client()
    if path is not None:
        response = client.video_moderation(models.VideoModerationRequest(
            service="videoDetectionByVL", service_parameters=json.dumps(_upload(client, path)),
        ))
        if response.status_code == 200 and response.body.code == 200 and response.body.data and response.body.data.task_id:
            return response.body.data.task_id
        raise RuntimeError("Video moderation submission failed")
    response = client.video_moderation_result(models.VideoModerationResultRequest(
        service="videoDetectionByVL", service_parameters=json.dumps({"taskId": task_id}),
    ))
    if response.status_code == 200 and response.body.code in {280, 288}:
        return None
    return _risk_level(response)


async def video_review(*, path: Path | None = None, task_id: str | None = None) -> str | None:
    try:
        return await asyncio.to_thread(_video_request, path, task_id)
    except Exception as exc:
        logger.warning("Alibaba Cloud video moderation unavailable error_type=%s", type(exc).__name__)
        raise RuntimeError("视频内容审核服务暂不可用，请稍后重试。") from None
