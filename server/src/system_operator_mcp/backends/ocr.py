"""Text from pixels via the OCR engine built into Windows (Windows.Media.Ocr).

Used for canvas, game and custom-drawn windows whose accessibility tree is empty, so the
model can read and target text without viewing a screenshot.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from PIL import Image

MAX_LINES = 80


def _recognize(img: Image.Image) -> list[dict[str, Any]] | None:
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return None
    # Windows OCR misses small UI text (~9pt) at 1x; upscaling small captures 2x fixes most of it.
    scale = 2 if max(img.size) * 2 <= 4000 else 1
    if scale != 1:
        img = img.resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    writer = DataWriter()
    writer.write_bytes(Image.merge("RGBA", (b, g, r, a)).tobytes())
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, rgba.width, rgba.height, BitmapAlphaMode.PREMULTIPLIED
    )

    async def _await() -> Any:
        return await engine.recognize_async(bitmap)  # WinRT async ops are awaitable, not coroutines

    result = asyncio.run(_await())
    lines: list[dict[str, Any]] = []
    for line in result.lines:
        if len(lines) >= MAX_LINES:
            break
        text = (line.text or "").strip()
        words = list(line.words)
        if not text or not words:
            continue
        x0 = min(w.bounding_rect.x for w in words)
        y0 = min(w.bounding_rect.y for w in words)
        x1 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
        y1 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
        lines.append(
            {"text": text, "bounds": [int(x0 / scale), int(y0 / scale), int(round((x1 - x0) / scale)), int(round((y1 - y0) / scale))]}
        )
    return lines


def read_text_lines(img: Image.Image, timeout_sec: float = 3.0) -> list[dict[str, Any]] | None:
    """Return up to 80 text lines with bounds in the image's pixels, or None if OCR is unavailable/slow.

    Runs on its own thread (fresh asyncio loop, MTA) with a deadline so OCR never blocks a capture.
    """
    out: dict[str, Any] = {}

    def _work() -> None:
        try:
            out["lines"] = _recognize(img)
        except Exception as exc:  # missing winrt packages, unsupported language, decode errors
            out["error"] = exc

    worker = threading.Thread(target=_work, name="system-operator-ocr", daemon=True)
    worker.start()
    worker.join(timeout_sec)
    if worker.is_alive():
        return None
    return out.get("lines")
