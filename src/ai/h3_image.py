"""Wire format for MiniMax H3 generation and multi-image editing."""

from collections.abc import Sequence
from typing import Any, Optional, Union

from src.ai.image_exceptions import ImageProviderError

ReferenceImages = Union[str, Sequence[str]]
H3_MODELS = frozenset({"MiniMax-H3-Image", "MiniMax-H3-Image-Highspeed"})
MAX_REFERENCES = 16


def reference_list(images: ReferenceImages, model: str) -> list[str]:
    refs = [images] if isinstance(images, str) else list(images)
    limit = MAX_REFERENCES if model in H3_MODELS else 1
    if not 1 <= len(refs) <= limit or any(not isinstance(r, str) or not r.strip() for r in refs):
        raise ImageProviderError(
            code="image_invalid_references", category="invalid_request", retryable=False,
            public_message=f"当前图片模型需要 1 至 {limit} 张有效参考图。",
        )
    return refs


def endpoint(base: str, *, editing: bool) -> str:
    base = base.rstrip("/")
    for suffix in ("/image_generation", "/images/generations", "/images/edits"):
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            break
    root = base if base.endswith("/v1") else base + "/v1"
    return root + ("/images/edits" if editing else "/images/generations")


def payload(
    model: str,
    prompt: str,
    dimensions: Optional[tuple[int, int]],
    count: int,
    response_format: str,
    params: dict[str, Any],
    refs: Optional[list[str]] = None,
) -> dict[str, Any]:
    w, h = dimensions or (1024, 1024)
    # H3 defaults to 4K for auto size and rejects the old 512px smoke request.
    if not (655_360 <= w * h <= 20_000_000 and 1 / 3 <= w / h <= 3):
        w, h = 1024, 1024
    negative = params.get("negative_prompt")
    if negative:
        prompt += f"\nAvoid: {negative}"
    result: dict[str, Any] = {
        "model": model,
        "prompt": prompt[:32000],
        "size": f"{w}x{h}",
        "n": min(10, max(1, count)),
        "output_format": "jpeg",
        "response_format": "url" if params.get("response_format", response_format) == "url" else "b64_json",
    }
    if refs:
        result["images"] = [{"image_url": ref} for ref in refs]
    elif params.get("prompt_optimizer") is False:
        result["disable_prompt_enhanced"] = True
    return result
