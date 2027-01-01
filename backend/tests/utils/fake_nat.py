"""假的 NAT 規則資料列。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class FakeNatRule:
    vmid: int
    external_port: int
    internal_port: int
    protocol: str
    vm_ip: str
