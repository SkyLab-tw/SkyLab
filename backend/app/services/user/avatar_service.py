"""使用者頭像檔案的存放、查找與清除。

頭像存在 repo 根的 ``data/avatars``（與 teacher-judge 慣例一致），檔名固定為
``{user_id}{ext}``；每位使用者同時只保留一個檔。
"""

import logging
import os
import threading
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

AVATAR_DIR = Path(__file__).resolve().parents[4] / "data" / "avatars"
AVATAR_MAX_BYTES = 2 * 1024 * 1024
AVATAR_CONTENT_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

# 同一使用者同時換頭像時，換上新檔與清掉其他副檔名的舊檔必須是同一段
# 互斥區：否則後換上的那張可能被先換的那個請求的清理迴圈刪掉，
# 兩邊都換完才刪的話最後一個檔都不剩。
_avatar_files_lock = threading.Lock()


def store_avatar(user_id: uuid.UUID, ext: str, data: bytes) -> None:
    """寫入新頭像並移除該使用者其他副檔名的舊檔。

    先寫到同目錄的暫存檔（檔名不符 ``{user_id}.*``，``find_avatar`` 不會
    看到），再用 ``os.replace`` 換上；只有換上成功才刪其他副檔名的舊檔，
    寫入失敗時舊頭像不受影響、也不會留下不完整的檔。
    """
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    target = AVATAR_DIR / f"{user_id}{ext}"
    tmp_path = AVATAR_DIR / f".{user_id}.tmp-{uuid.uuid4().hex}"
    try:
        tmp_path.write_bytes(data)
    except BaseException:
        # 寫入失敗時清掉殘缺的暫存檔，舊頭像不受影響
        tmp_path.unlink(missing_ok=True)
        raise
    with _avatar_files_lock:
        try:
            os.replace(tmp_path, target)
        finally:
            # 換上後 tmp_path 已不存在（missing_ok）；換上失敗時清掉殘缺的暫存檔
            tmp_path.unlink(missing_ok=True)
        for old in AVATAR_DIR.glob(f"{user_id}.*"):
            if old != target:
                old.unlink(missing_ok=True)


def delete_avatar_files(user_id: uuid.UUID) -> None:
    """帳號永久刪除（離開資源回收桶）後移除頭像檔。

    帳號還在資源回收桶時檔案留著，還原後頭像才拿得回來；頭像端點不驗證身分，
    所以它對已刪除的帳號一律回 404，不靠「檔案已經不在」來擋。
    """
    with _avatar_files_lock:
        for path in AVATAR_DIR.glob(f"{user_id}.*"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Failed to remove avatar file %s", path, exc_info=True
                )


def find_avatar(user_id: uuid.UUID) -> Path | None:
    """回傳使用者目前的頭像檔路徑，沒有則 None。"""
    matches = sorted(AVATAR_DIR.glob(f"{user_id}.*"))
    return matches[0] if matches else None
