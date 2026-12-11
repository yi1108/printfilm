from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic import Field

from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_ENV_FILE = _BACKEND_DIR / ".env"


class Settings(BaseSettings):
    apple_environment: Literal["Production", "Sandbox"] = Field("Production", validation_alias="MARKETPLACE_APPLE_ENVIRONMENT")
    apple_sandbox_enabled: bool = False
    apple_sandbox_user_ids: str = Field("", max_length=4000, pattern=r"^(?:[1-9][0-9]*(?:,[1-9][0-9]*)*)?$")
    apple_iap_enabled: bool = Field(False, validation_alias="MARKETPLACE_APPLE_IAP_ENABLED")
    apple_bundle_id: str = Field("", validation_alias="MARKETPLACE_APPLE_BUNDLE_ID")
    apple_app_id: int = 0
    apple_domestic_bundle_id: str = ""
    apple_domestic_app_id: int = 0
    apple_issuer_id: str = Field("", validation_alias="MARKETPLACE_APPLE_ISSUER_ID")
    apple_key_id: str = Field("", validation_alias="MARKETPLACE_APPLE_KEY_ID")
    apple_private_key: str = ""
    apple_root_certificates: str = ""
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE) if _ENV_FILE.is_file() else ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "PRINTFILM"
    debug: bool = True
    # 是否打印 SQLAlchemy 原始 SQL（默认关，避免刷屏；需要排查 SQL 时设 SQL_ECHO=true）
    sql_echo: bool = False
    secret_key: str = "dev-secret-change-me"
    access_token_expire_minutes: int = 60 * 24 * 7

    database_url: str = "postgresql+asyncpg://printfilm:change-me-strong-db-password@127.0.0.1:15432/printfilm"
    database_url_sync: str = "postgresql+psycopg2://printfilm:change-me-strong-db-password@127.0.0.1:15432/printfilm"
    # 连接已初始化的共享库时可关闭建表/补列/种子数据；仍加载数据库中的模型配置。
    database_bootstrap_enabled: bool = True
    # 每个 API 进程与任务平台共用；默认最多 70，PG 上限 100 时保留 30 给其他连接。
    db_pool_size: int = 50
    db_max_overflow: int = 20
    db_pool_recycle_sec: int = 1800
    db_pool_timeout_sec: int = 30
    redis_url: str = "redis://127.0.0.1:6379/0"

    ark_api_key: str = ""
    ark_base_url: str = "https://www.tokenfree.com/v1"
    # 文字模型：开源版固定 TokenFree New API，后台选模型
    openai_api_key: str = ""
    openai_base_url: str = "https://www.tokenfree.com/v1"
    # 默认示例为 kimi；实际以后台渠道 models + 默认定稿为准，可改为 deepseek-chat 等
    model_llm: str = "kimi-k2.6"
    model_image: str = "doubao-seedream-5-0-260128"
    # Seedream 4.5 接入点（可选；未配则回退 model_image）
    model_image_45: str = ""
    model_video: str = "doubao-seedance-2-5-260628"
    # Seedance 2.0 接入点（可选；未配则仅使用 MODEL_VIDEO）
    model_video_2: str = ""
    # Seedance 2.5 官方范围约 4–30 秒
    seedance_duration_min: int = 4
    seedance_duration_max: int = 30
    model_audio: str = "qwen-tts-2025-05-22"
    # Seedream: 2k|3k|4k or WIDTHxHEIGHT，且总像素 >= 3686400（约 2560x1440）
    ark_image_size: str = "2k"
    ark_video_resolution: str = "480p"
    ark_video_ratio: str = "16:9"
    ark_video_poll_interval: float = 8.0
    ark_video_poll_timeout: float = 900.0
    # Parallel generation concurrency (per project)
    pipeline_image_concurrency: int = 3
    # TokenFree / New API 同时观察的生图任务上限（超出会 429）
    tokenfree_image_concurrency: int = 1
    # Seedance 2.5 官方并发上限约 10
    pipeline_video_concurrency: int = 10
    pipeline_audio_concurrency: int = 4
    # 单用户漫剧视频并发上限（同时 submit/awaiting_poll）；超出部分保持 pending 排队
    drama_user_video_job_limit: int = 12
    # 单个分镜视频最大尝试次数；超过后直接失败，避免长时间卡在同一镜
    drama_fragment_max_attempts: int = 3
    # 角色新音色设计暂未开放；已有音色和普通项目配音继续可用。
    drama_voice_generation_enabled: bool = False
    # 科普 full：Seedance 视频内置口播+环境音，后期不再叠外部 TTS
    kepu_seedance_native_audio: bool = True
    # 仅当 native_audio=false 时生效：Seedance 只要操作音效，口播改后期 TTS（默认开）
    kepu_seedance_sfx_audio: bool = True

    ark_mock: bool = False
    # 本地媒体联调：文字仍请求真实 LLM，图片/视频/语音仅留痕并返回默认素材。
    local_media_mock: bool = False
    # 本地连接共享测试库时关闭，避免本机和服务器同时消费、恢复同一队列。
    task_runtime_enabled: bool = True
    # 未单独配置队列时，每个队列使用的并发上限。
    task_runtime_max_concurrency: int = 4
    # 三个独立队列；None 沿用 task_runtime_max_concurrency 作为各队列容量。
    task_queue_text_concurrency: int | None = None
    task_queue_image_concurrency: int | None = None
    task_queue_video_concurrency: int | None = None
    # 单用户在每个队列的并发上限；视频包含等待上游完成的任务。
    task_user_max_concurrency: int = 4
    # 团队共用生成槽位，不取代单用户与全站上限。
    task_team_max_concurrency: int = 4
    # Selector 每轮并发非阻塞查询上游的上限（类似 NIO select 就绪 channel 批处理）。
    task_poll_max_concurrency: int = 20
    # 孤儿恢复：leased/running 超过该秒数无更新、且本进程无执行协程时重排队。
    task_runtime_recover_grace_sec: int = 30
    # 运行中每隔多少秒扫描一次孤儿任务（调度 tick 内执行）。
    task_runtime_orphan_check_sec: int = 30
    # 调度 tick 心跳超过该秒数未刷新 → 看门狗软重启调度循环。
    task_runtime_tick_stale_sec: int = 60
    # Selector 心跳超过该秒数未刷新 → 看门狗软重启 poller。
    task_poll_stale_sec: int = 600
    # 看门狗检查间隔（秒）。
    task_runtime_watchdog_interval_sec: float = 5.0

    max_shot_duration: int = 30
    default_preview_resolution: str = "480p"
    new_user_quota: int = 5
    # Legacy flag; prefer billing_enabled
    quota_enabled: bool = False

    # Token 计费：用户扣费 = TokenFree 官方成本（billing_markup 保留兼容，不再乘）
    billing_enabled: bool = False
    unified_wallet_enabled: bool = False
    wallet_environment: Literal["Production", "Sandbox"] = "Production"
    billing_markup: float = 1.0
    # token / 视频时长估价缓冲；按张生图官价不再乘此系数（否则 5 元赠金冻不住一张图）
    billing_estimate_buffer: float = 1.2
    # Yuan per million tokens (provider cost)
    billing_seedance_video0: float = 46.0
    billing_seedance_video1: float = 28.0
    billing_llm_per_m: float = 5.0
    billing_seedream_per_m: float = 8.0
    billing_tts_per_m: float = 2.0
    # Kie：1 credit 折合人民币分（约 $0.005 ≈ ¥0.035 → 3.5）
    billing_kie_fen_per_credit: float = 3.5
    # TokenFree / New API：quota→USD→人民币（500000 quota = 1 USD）
    # 与 TokenFree / New API 控制台一致（价目表达式里常见 /7.3 折美元）
    billing_usd_cny: float = 7.3
    # Fallback tokens when API omits usage
    billing_est_llm_tokens: int = 80_000
    # Seedream / gpt-image 无 quota 时按张价结算，不再用 4.5 万 token × 8 元/百万
    billing_est_seedream_tokens: int = 45_000
    billing_est_tts_tokens: int = 5_000
    billing_est_seedance_tokens_per_sec: int = 32_000
    # Signup grant (fen)
    billing_signup_grant_fen: int = 500

    # 用户消费里程碑弹窗（累计扣费每达 interval 分提醒一次；默认 10000 = ¥100）
    billing_user_alert_enabled: bool = True
    billing_user_alert_interval_fen: int = 10000

    # SMTP（密码重置与团队邀请邮件）
    smtp_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True

    # Epay (pay.gitcc.com)
    epay_api_url: str = "https://pay.gitcc.com"
    epay_pid: str = ""
    epay_key: str = ""
    epay_notify_url: str = ""
    epay_return_url: str = ""
    android_epay_enabled: bool = False
    android_epay_alipay_enabled: bool = False
    android_epay_wxpay_enabled: bool = False
    android_epay_package_name: str = ""
    android_epay_sha256_fingerprints: str = ""
    android_epay_return_base_url: str = ""
    android_epay_checkout_hosts: str = ""
    android_epay_app_scheme: str = ""


    # Stripe Checkout（后台配置优先，环境变量用于初始默认值）
    stripe_enabled: bool = False
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    # 前端独立部署时指定其公网地址；空值使用 public_base_url。
    stripe_frontend_url: str = ""
    # auto: 中文 CNY、英文 USD；固定币种保留用于兼容原配置。
    stripe_currency: str = "cny"
    # 精确十进制文本：1 单位外币对应多少人民币；空串表示尚未配置。
    stripe_usd_cny_rate: str = ""
    stripe_hkd_cny_rate: str = ""

    public_base_url: str = "http://127.0.0.1:8000"
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    # 数字资产市场。环境变量 MARKETPLACE_ENABLED；管理端保存后以数据库为准。
    marketplace_enabled: bool = False
    # App 视频。环境变量 MARKETPLACE_APP_ENABLED 只作为尚未保存时的初始值；管理端保存后以数据库为准。
    marketplace_app_enabled: bool = False
    marketplace_social_initialization_enabled: bool = False
    marketplace_sharing_enabled: bool = False
    marketplace_share_base_url: str = ""
    marketplace_share_apple_team_id: str = ""
    marketplace_share_android_package_name: str = ""
    marketplace_share_android_sha256_fingerprints: str = ""
    # 完整视频最长秒数。环境变量 MARKETPLACE_MAX_DURATION_SECONDS；管理端保存后以数据库为准。
    marketplace_max_duration_seconds: int = 1800
    # Printfilm Studio 新工作台；默认关闭，便于灰度发布。
    printfilm_studio_enabled: bool = False

    tos_endpoint: str = ""
    tos_bucket: str = ""
    tos_access_key: str = ""
    tos_secret_key: str = ""
    cdn_base: str = "http://localhost:8000/static"

    # Aliyun OSS — 成片/分镜上传；FFmpeg 仍读本地文件
    oss_enabled: bool = False
    oss_endpoint: str = "oss-cn-beijing.aliyuncs.com"
    oss_region: str = "cn-hangzhou"
    aliyun_image_moderation_enabled: bool = False
    aliyun_video_moderation_enabled: bool = False
    aliyun_moderation_region: str = "cn-shanghai"
    aliyun_moderation_access_key_id: str = ""
    aliyun_moderation_access_key_secret: str = ""
    oss_bucket: str = ""
    oss_folder: str = "kepu"
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    # 可选自定义域名；空则用 https://{bucket}.{endpoint}
    oss_public_base: str = ""
    # 生成链路：先落盘返回 /static，再入队异步上传并回填 OSS URL
    oss_upload_async: bool = True
    oss_upload_queue: str = "oss"

    cors_origins: str = (
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:5174,http://127.0.0.1:5174"
    )
    # Comma-separated emails promoted to admin on startup (existing users only)
    admin_bootstrap_emails: str = ""


@lru_cache
def get_settings() -> Settings:
    base = Settings()
    try:
        from app.services.model_settings import get_overlay_dict

        overlay = get_overlay_dict()
        if overlay:
            return base.model_copy(update=overlay)
    except Exception:  # noqa: BLE001
        pass
    return base


def reload_settings() -> Settings:
    get_settings.cache_clear()
    from app.marketplace.app_settings import get_app_settings
    get_app_settings.cache_clear()
    from app.marketplace.apple_client import _official_objects
    _official_objects.cache_clear()
    try:
        from app.services.oss import reset_oss_client

        reset_oss_client()
    except Exception:  # noqa: BLE001
        pass
    return get_settings()
