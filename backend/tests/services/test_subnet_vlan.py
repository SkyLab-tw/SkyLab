"""實驗室子網的選填 VLAN：schema 驗證與 net0 組字串。"""

import pytest
from pydantic import ValidationError

from app.schemas.ip_management import SubnetConfigCreate

_BASE = {
    "cidr": "10.10.0.0/24",
    "gateway": "10.10.0.1",
    "bridge_name": "vmbr1",
    "gateway_vm_ip": "10.10.0.2",
}


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_vlan_tag_blank_means_untagged(raw):
    assert SubnetConfigCreate(**_BASE, vlan_tag=raw).vlan_tag is None


@pytest.mark.parametrize("raw", [1, 100, "200", 4094])
def test_vlan_tag_accepts_valid_range(raw):
    assert SubnetConfigCreate(**_BASE, vlan_tag=raw).vlan_tag == int(raw)


@pytest.mark.parametrize("raw", [0, 4095, -1, 5000, "abc"])
def test_vlan_tag_rejects_out_of_range(raw):
    with pytest.raises(ValidationError):
        SubnetConfigCreate(**_BASE, vlan_tag=raw)
