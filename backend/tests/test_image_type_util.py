"""依檔頭判斷圖片類型（app/utils/image_type.py）。"""

import pytest

from app.utils.image_type import IMAGE_EXTENSIONS, sniff_image_content_type


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, "image/png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg"),
        (b"\xff\xd8\xff\xe1\x00\x10Exif", "image/jpeg"),
        (b"GIF87a" + b"\x00" * 8, "image/gif"),
        (b"GIF89a" + b"\x00" * 8, "image/gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp"),
    ],
    ids=["png", "jpeg-jfif", "jpeg-exif", "gif87a", "gif89a", "webp"],
)
def test_recognises_supported_images(data: bytes, expected: str) -> None:
    assert sniff_image_content_type(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x89PN",
        b"RIFF\x24\x00\x00\x00WAVEfmt ",
        b"RIFF",
        b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        b"<!DOCTYPE html><html></html>",
        b"BM\x36\x00\x00\x00",
        b"%PDF-1.7",
        b"  \x89PNG\r\n\x1a\n",
    ],
    ids=[
        "empty",
        "truncated-png",
        "riff-wave",
        "riff-only",
        "svg",
        "html",
        "bmp",
        "pdf",
        "leading-whitespace",
    ],
)
def test_rejects_everything_else(data: bytes) -> None:
    assert sniff_image_content_type(data) is None


def test_every_recognised_type_has_an_extension() -> None:
    assert set(IMAGE_EXTENSIONS) == {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
    }
