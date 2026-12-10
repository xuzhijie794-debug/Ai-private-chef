import alibabacloud_oss_v2 as oss
from fastapi import APIRouter, HTTPException, Response
from datetime import timedelta
import os
import hashlib
import hmac
import re
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit, parse_qs
from uuid import uuid4
# 加载环境变量
from dotenv import load_dotenv

load_dotenv()
router = APIRouter()

# 从环境变量中加载凭证信息，用于身份验证
credentials_provider = oss.credentials.EnvironmentVariableCredentialsProvider()

# 加载SDK的默认配置，并设置凭证提供者
cfg = oss.config.load_default()
cfg.credentials_provider = credentials_provider

# 方式一：只填写Region（推荐）
# 必须指定Region ID，SDK会根据Region自动构造HTTPS访问域名
cfg.region = os.getenv("OSS_REGION", "cn-beijing")
cfg.endpoint = os.getenv("OSS_ENDPOINT", f"oss-{cfg.region}.aliyuncs.com")

# 使用配置好的信息创建OSS客户端
client = oss.Client(cfg)

# OSS 域名配置
OSS_ENDPOINT = urlsplit(f"//{cfg.endpoint}" if "://" not in cfg.endpoint else cfg.endpoint).netloc
OSS_BUCKET = os.getenv("OSS_BUCKET")
IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif",
}


def object_key(url: str) -> str:
    parsed = urlsplit(url)
    key = parsed.path.lstrip("/")
    if (
        not OSS_BUCKET or parsed.scheme != "https" or parsed.netloc != f"{OSS_BUCKET}.{OSS_ENDPOINT}"
        or not re.fullmatch(r"(?:chef-images/[0-9a-f]{32}|[0-9]{13})\.[a-zA-Z0-9]+", key)
        or Path(key).suffix.lower() not in IMAGE_TYPES
    ):
        raise ValueError("图片链接不属于此应用的 OSS 存储")
    return key


def _preview_signature(key: str, expires: int) -> str:
    secret = os.environ["OSS_ACCESS_KEY_SECRET"].encode()
    payload = f"chef-preview:{OSS_BUCKET}:{key}:{expires}".encode()
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def preview_url(url: str) -> str:
    key = object_key(url)
    expires = int(time.time()) + 3600
    query = urlencode({"key": key, "expires": expires, "signature": _preview_signature(key, expires)})
    return f"/api/v1/oss/preview?{query}"


def _verified_image_url(key: str, expires: int, signature: str) -> str:
    url = f"https://{OSS_BUCKET}.{OSS_ENDPOINT}/{key}"
    if object_key(url) != key or expires < time.time() or not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise ValueError("图片链接无效或已过期")
    if not hmac.compare_digest(_preview_signature(key, expires), signature):
        raise ValueError("图片链接无效或已过期")
    return url


def submitted_image_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme or parsed.netloc or parsed.path != "/api/v1/oss/preview":
        raise ValueError("请重新上传图片")
    query = parse_qs(parsed.query)
    try:
        return _verified_image_url(query["key"][0], int(query["expires"][0]), query["signature"][0])
    except (KeyError, ValueError) as error:
        raise ValueError("图片链接无效或已过期，请重新上传") from error


@router.get("/oss/preview")
def image_preview(key: str, expires: int, signature: str):
    from app.agents.personal_chief import read_oss_image

    try:
        url = _verified_image_url(key, expires, signature)
    except ValueError as error:
        raise HTTPException(403, "图片链接无效或已过期") from error
    try:
        data, media_type = read_oss_image(url)
    except (ValueError, oss.exceptions.OperationError) as error:
        raise HTTPException(404, "图片无法读取") from error
    return Response(data, media_type=media_type, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/oss/presign")
def chat_endpoint(filename: str, response: Response):
    suffix = Path(filename).suffix.lower()
    if suffix not in IMAGE_TYPES:
        raise HTTPException(400, "不支持的图片格式")
    content_type = IMAGE_TYPES[suffix]
    key = f"chef-images/{uuid4().hex}{suffix}"

    pre_result = client.presign(oss.PutObjectRequest(
        bucket=OSS_BUCKET,
        key=key,
        content_type=content_type,
    ), expires=timedelta(minutes=10))

    # 返回上传 URL 和可访问的图片路径
    response.headers["Cache-Control"] = "no-store"
    return {
        "uploadUrl": pre_result.url.strip('"'),
        "contentType": content_type,
        "accessUrl": preview_url(f"https://{OSS_BUCKET}.{OSS_ENDPOINT}/{key}")
    }
