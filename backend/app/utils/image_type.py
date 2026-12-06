"""依檔頭判斷圖片類型。

上傳端自稱的 Content-Type 與副檔名都可以亂填；要把使用者上傳的東西當圖片存下來、
之後再送回瀏覽器，就得自己看內容開頭的簽章。只認瀏覽器能直接顯示、又不會夾帶
指令碼的點陣圖格式（SVG 是 XML、可以帶 script，刻意不收）。
"""

from __future__ import annotations

_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_GIF = (b"GIF87a", b"GIF89a")

# 類型 → 下載時用的副檔名
IMAGE_EXTENSIONS: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def sniff_image_content_type(data: bytes) -> str | None:
    """回傳 ``image/png``／``image/jpeg``／``image/gif``／``image/webp``；都不是就 ``None``。"""
    if data.startswith(_PNG):
        return "image/png"
    if data.startswith(_JPEG):
        return "image/jpeg"
    if data.startswith(_GIF):
        return "image/gif"
    # RIFF 容器：前 4 位元組 "RIFF"、接 4 位元組長度、再接格式代碼 "WEBP"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


__all__ = ["IMAGE_EXTENSIONS", "sniff_image_content_type"]
