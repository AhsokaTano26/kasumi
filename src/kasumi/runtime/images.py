"""Single-shot OpenAI Image API requests. Keep all image bytes in memory."""

import asyncio
import base64
import io

import httpx
import openai

from kasumi.config import OpenAI
from kasumi.core.drawing import Drawing, GeneratedImage
from kasumi.core.local_images import DIRECT_LIMIT, MAX_SOURCE, encode_upload
from kasumi.runtime import ModelError
from kasumi.runtime.usage import ModelLog

_TYPES = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


def _decode(encoded: str, limit: int, mime: str = "") -> tuple[bytes, str]:
    from PIL import Image

    if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((limit + 2) // 3):
        raise ValueError
    data = base64.b64decode(encoded, validate=True)
    if len(data) > limit:
        raise ValueError
    try:
        allowed = [_TYPES[mime]] if mime else list(_TYPES.values())
        with Image.open(io.BytesIO(data), formats=allowed) as image:
            if image.width * image.height > (24_000_000 if mime else 8_294_400):
                raise ValueError
            if getattr(image, "is_animated", False):
                raise ValueError
            image.load()
            return data, image.format
    except (Image.DecompressionBombError, OSError, SyntaxError, EOFError, OverflowError):
        raise ValueError from None


def _files(images: tuple[str, ...]) -> list[tuple[str, bytes, str]]:
    files = []
    for number, uri in enumerate(images, start=1):
        header, sep, encoded = uri.partition(";base64,")
        mime = header.removeprefix("data:")
        if not sep or not header.startswith("data:") or mime not in _TYPES:
            raise ValueError
        data, fmt = _decode(encoded, 10_000_000, mime)
        files.append((f"reference-{number}.{fmt.lower()}", data, mime))
    return files


def _attachment(encoded: str) -> GeneratedImage:
    data, fmt = _decode(encoded, MAX_SOURCE)
    # Preserve the original image and its provenance when it already fits QQ.
    if fmt == "WEBP" or len(data) > DIRECT_LIMIT:
        data = encode_upload(data, fmt)
    return GeneratedImage(data)


async def render(
    client: openai.AsyncOpenAI,
    config: OpenAI,
    drawing: Drawing,
    images: tuple[str, ...],
    *,
    safety_id: str,
    log_id: str,
) -> GeneratedImage:
    if not config.image_model or len(images) != len(drawing.references):
        raise ModelError("画图未开启或缺少参考图。")
    try:
        files = await asyncio.to_thread(_files, images) if images else []
    except ValueError:
        raise ModelError("参考图读不出来啦，重新发张 PNG、JPEG 或 WebP 给我吧。") from None

    options = {
        "model": config.image_model,
        "prompt": drawing.prompt,
        "size": drawing.size,
        "quality": config.image_quality,
        "n": 1,
        "output_format": "jpeg",
        "output_compression": 95,
        "timeout": config.image_timeout_seconds,
        "extra_body": {"safety_identifier": safety_id},
    }
    try:
        with ModelLog("改图" if files else "画图", config.image_model, log_id) as metrics:
            async with metrics.budget(config.image_timeout_seconds):
                with metrics.measure():
                    if files:
                        result = await client.images.edit(image=files, **options)
                    else:
                        result = await client.images.generate(**options)
                    metrics.observe(result)
                if not result.data or len(result.data) != 1:
                    raise ValueError
                return await asyncio.to_thread(_attachment, result.data[0].b64_json)
    except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError):
        raise ModelError("图像模型暂时不可用，请检查模型名称和账号权限。") from None
    except openai.RateLimitError:
        raise ModelError("画图服务限流或额度不足，请稍后再试。") from None
    except (TimeoutError, openai.APITimeoutError, httpx.TimeoutException):
        raise ModelError("这张图等太久了，暂时没收到结果。我没有自动重画。") from None
    except openai.BadRequestError as error:
        if error.code in ("moderation_blocked", "content_policy_violation", "content_filter"):
            raise ModelError("这次画图请求未通过内容审核。") from None
        raise ModelError("画图请求未被接受，请检查图片格式或图像模型设置。") from None
    except (openai.OpenAIError, httpx.HTTPError):
        raise ModelError("画图服务暂时不可用，我没有自动重画。") from None
    except (AttributeError, TypeError, ValueError, OSError):
        raise ModelError("没有收到能发到 QQ 的图片，我没有自动重画。") from None
