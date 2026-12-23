import base64
import binascii
from io import BytesIO
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit
import warnings

import httpx
from PIL import Image


MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_VIDEO_BYTES = 256 * 1024 * 1024
MEDIA_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "video/mp4": "mp4", "video/webm": "webm"}


def inspect_image(content: bytes) -> tuple[str, dict]:
    if not content or len(content) > MAX_IMAGE_BYTES:
        raise ValueError("图片文件为空或超过 30 MB")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(content)) as image:
                if image.format not in ("PNG", "JPEG", "WEBP"):
                    raise ValueError("仅支持 PNG、JPEG、WebP 图片")
                metadata = {"width": image.width, "height": image.height, "format": image.format}
                mime = Image.MIME[image.format]
                image.verify()
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ValueError("图片内容无法验证") from error
    return mime, metadata


def inspect_output(content: bytes, modality: str) -> tuple[str, dict]:
    if modality == "image":
        return inspect_image(content)
    if not content or len(content) > MAX_VIDEO_BYTES:
        raise ValueError("视频为空或超过 256 MB")
    if content[4:8] == b"ftyp":
        return "video/mp4", {"format": "MP4"}
    if content[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in content[:4096]:
        return "video/webm", {"format": "WebM"}
    raise ValueError("视频格式需为 MP4 或 WebM")


def download_public_media(url: str, maximum: int = MAX_IMAGE_BYTES) -> bytes:
    # 上游返回的图片地址使用独立无鉴权客户端，避免令牌被转发到 CDN。
    with httpx.Client(timeout=httpx.Timeout(90, connect=15), follow_redirects=False) as client:
        for _ in range(4):
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443):
                raise ValueError("上游图片地址必须是公开 HTTPS 地址")
            addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(address[4][0]).is_global for address in addresses):
                raise ValueError("上游图片地址不可指向本机或内网")
            with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                response.raise_for_status()
                chunks = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > maximum:
                        raise ValueError("上游文件超过保存限制")
                    chunks.append(chunk)
                return b"".join(chunks)
    raise ValueError("上游图片地址重定向次数过多")


def output_bytes(output: dict, modality: str = "image") -> bytes:
    maximum = MAX_IMAGE_BYTES if modality == "image" else MAX_VIDEO_BYTES
    if "b64_json" in output:
        encoded = output["b64_json"]
        if not isinstance(encoded, str) or len(encoded) > maximum * 4 // 3 + 8:
            raise ValueError("上游图片超过保存限制")
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("上游图片编码无效") from error
    return download_public_media(output["url"], maximum)
