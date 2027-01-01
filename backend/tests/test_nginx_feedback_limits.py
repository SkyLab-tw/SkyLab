"""使用者回饋的上傳上限：nginx 要跟後端的張數×單張大小對得上。"""

from pathlib import Path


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
