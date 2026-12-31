"""PVE 連線用的 CA 憑證檢查。

PVE 連線管理 API 與首次安裝精靈都要驗證管理員貼上的 CA 憑證，放在 service
層共用（驗證失敗要丟 i18n 的 BadRequestError，所以不放 infrastructure）。
"""

from __future__ import annotations

from cryptography import x509
from cryptography.hazmat.backends import default_backend

from app.core.i18n import t
from app.exceptions import BadRequestError


def validate_ca_cert_pem(pem: str | None) -> None:
    """有帶 CA 憑證時必須是可解析的 PEM，否則回 400（None／空字串不檢查）"""
    if not pem:
        return
    try:
        x509.load_pem_x509_certificate(pem.encode(), default_backend())
    except Exception:
        raise BadRequestError(t("proxmoxConfig.invalidCaCert"))
