"""使用者回饋的上傳上限：nginx 要跟後端的張數×單張大小對得上。"""

from pathlib import Path

from app.models.user_feedback import (
    USER_FEEDBACK_ATTACHMENT_MAX_BYTES,
    USER_FEEDBACK_MAX_ATTACHMENTS,
)

_BODY_LIMIT_BYTES = 16 * 1024 * 1024


def test_feedback_routes_cap_the_upload_with_and_without_trailing_slash() -> None:
    config = (Path(__file__).parents[2] / "nginx" / "default.conf.template").read_text(
        encoding="utf-8"
    )

    for location in (
        "location = /api/v1/feedback {",
        "location ^~ /api/v1/feedback/ {",
    ):
        block = config.split(location, 1)[1].split("}", 1)[0]
        assert "client_max_body_size 16m;" in block
        assert "proxy_pass http://backend_pool;" in block

    # 一般 /api/ 只有 2m，回饋要靠自己的 location 才附得了圖
    generic = config.split("location /api/ {", 1)[1].split("}", 1)[0]
    assert "client_max_body_size 2m;" in generic


def test_nginx_limit_fits_a_full_set_of_attachments() -> None:
    """後端允許的附圖全部塞滿時 nginx 不能先擋掉，也不該寬到好幾倍。"""
    attachments = USER_FEEDBACK_MAX_ATTACHMENTS * USER_FEEDBACK_ATTACHMENT_MAX_BYTES

    assert attachments < _BODY_LIMIT_BYTES <= attachments * 2
