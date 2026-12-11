from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import aliyun_image_moderation as moderation
from app.services import studio_tools


@pytest.mark.asyncio
async def test_moderation_blocks_flagged_images_and_provider_errors(monkeypatch):
    check = Mock(side_effect=["none", "low", TimeoutError("sensitive details")])
    monkeypatch.setattr(moderation, "_check", check)
    await moderation.moderate("prompt", "风景")
    with pytest.raises(ValueError, match="生成图片未通过内容审核"):
        await moderation.moderate("image", Path("example.png"))
    with pytest.raises(RuntimeError, match="内容审核服务暂不可用"):
        await moderation.moderate("prompt", "风景")
    with pytest.raises(ValueError, match="长度限制"):
        await moderation.moderate("prompt", "字" * 2001)
    assert check.call_count == 3


def test_only_known_successful_risk_levels_are_accepted():
    body = SimpleNamespace(code=200, data=SimpleNamespace(risk_level="none"))
    response = SimpleNamespace(status_code=200, body=body)
    assert moderation._risk_level(response) == "none"
    body.data.risk_level = None
    with pytest.raises(RuntimeError, match="Unknown moderation risk level"):
        moderation._risk_level(response)


@pytest.mark.asyncio
async def test_video_is_private_until_matching_bytes_pass_review(monkeypatch, tmp_path):
    async def download(url, path):
        assert not path.is_relative_to(tmp_path)
        path.write_bytes(b"video bytes")

    ark = SimpleNamespace(
        fetch_task_once=AsyncMock(return_value=SimpleNamespace(
            status="succeeded", url="https://example.test/video.mp4",
            total_tokens=0, completion_tokens=0, raw_usage=None,
        )),
        download_result_media=download,
    )
    monkeypatch.setattr(studio_tools, "get_ark", lambda: ark)
    monkeypatch.setattr(studio_tools, "tools_dir", lambda _: tmp_path)
    publish = Mock(return_value="https://example.test/approved.mp4")
    monkeypatch.setattr(studio_tools, "publish_public", publish)
    monkeypatch.setattr(moderation, "video_review", AsyncMock(side_effect=["review-id", None, "high", "none"]))
    user = SimpleNamespace(id=1)
    submitted = await studio_tools.poll_video_task(user, "provider-id", review={})
    assert submitted["status"] == "moderating"
    for expected in ("moderating", "failed"):
        result = await studio_tools.poll_video_task(user, "provider-id", review=submitted["review"])
        assert result["status"] == expected and not result["urls"]
    publish.assert_not_called()
    approved = await studio_tools.poll_video_task(user, "provider-id", review=submitted["review"])
    assert approved["urls"] == ["https://example.test/approved.mp4"]
    publish.assert_called_once()
