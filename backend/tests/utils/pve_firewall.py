"""單台機器的 PVE 防火牆端點替身，行為照 pve-firewall 的 Rules.pm、IPSet.pm、VM.pm。

規則與 ipset 都放在記憶體裡，寫入會真的改變下一次讀到的內容：

- 新增的規則一律在最上面，沒帶 ``enable`` 就是停用；
- 讀到的每一條都帶整份清單的 ``digest``，寫入時帶舊的 digest 會被拒絕（412）；
- ipset 不可重複建立、非空的不帶 ``force`` 刪不掉、``rename`` 不可蓋掉既有的。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Any

from proxmoxer.core import ResourceException


def _digest(items: Iterable[dict[str, Any]]) -> str:
    text = "\n".join(repr(sorted(item.items())) for item in items)
    return hashlib.sha1(text.encode()).hexdigest()


def _param_error(field: str, message: str) -> ResourceException:
    return ResourceException(
        400, "Bad Request", "Parameter verification failed.", errors={field: message}
    )


class FakeGuestFirewall:
    """``nodes(node).qemu(vmid).firewall`` 這一層。

    ``broken`` 放端點名稱（``rules.get``、``rules.delete``、``ipset.post`` …），呼叫時
    就像 PVE 回 500；``log`` 依序記下成功的寫入，``reads`` 是讀了幾次規則表。
    ``before_delete`` 會在下一次刪規則時、PVE 處理之前先執行（別人搶先改了規則表）。
    ``cut_off_after`` 記下哪些寫入之後機器會完全沒有 IPv4（ipfilter 的 ipset 是空的）。
    ``no_answer`` 給例外時，每個端點都拋它：節點沒有回應。
    """

    def __init__(self, rules: Iterable[dict[str, Any]] = ()) -> None:
        self.rule_list = [dict(rule) for rule in rules]
        self.option_values: dict[str, Any] = {"enable": 1, "policy_in": "DROP"}
        self.ipsets: dict[str, list[dict[str, Any]]] = {}
        self.ipset_comments: dict[str, str] = {}
        self.broken: set[str] = set()
        self.log: list[tuple[Any, ...]] = []
        self.cut_off_after: list[tuple[Any, ...]] = []
        self.reads = 0
        self.before_delete: Any = None
        self.no_answer: Exception | None = None
        self.rules = _Rules(self)
        self.options = _Options(self)
        self.ipset = _IpSets(self)

    def clone(self) -> FakeGuestFirewall:
        """PVE 克隆機器時整份複製來源的 .fw（``clone_vmfw_conf``）。"""
        copy = FakeGuestFirewall(self.rule_list)
        copy.option_values = dict(self.option_values)
        copy.ipsets = {
            name: [dict(entry) for entry in entries]
            for name, entries in self.ipsets.items()
        }
        copy.ipset_comments = dict(self.ipset_comments)
        return copy

    def comments(self) -> list[str]:
        return [rule.get("comment", "") for rule in self.rule_list]

    def addresses(self, name: str) -> list[str] | None:
        """ipset 的內容；這個 ipset 不存在時回 None。"""
        if name not in self.ipsets:
            return None
        return sorted(entry["cidr"] for entry in self.ipsets[name])

    def may_send_from(self, address: str, nic: str = "net0") -> bool:
        """這張網卡能不能用這個 IPv4 送封包、回應 ARP（Firewall.pm 的 ipfilter_applies）。"""
        entries = self.ipsets.get(f"ipfilter-{nic}")
        if entries is None:
            return not self.option_values.get("ipfilter")
        return any(entry["cidr"] == address for entry in entries)

    def record_ipset_write(self, *entry: Any) -> None:
        self.log.append(entry)
        # 名稱是 ipfilter-net<N> 而內容是空的：那張網卡的 IPv4 全部被擋
        if any(
            name.startswith("ipfilter-net") and not entries
            for name, entries in self.ipsets.items()
        ):
            self.cut_off_after.append(entry)

    def check(self, endpoint: str) -> None:
        if self.no_answer is not None:
            raise self.no_answer
        if endpoint in self.broken:
            raise ResourceException(500, "Internal Server Error", f"{endpoint} failed")

    @staticmethod
    def check_digest(items: Iterable[dict[str, Any]], digest: str | None) -> None:
        if digest is not None and digest != _digest(items):
            raise ResourceException(
                412,
                "Precondition Failed",
                "detected modified configuration - file changed by other user?",
            )


class _Rules:
    def __init__(self, firewall: FakeGuestFirewall) -> None:
        self._firewall = firewall

    def __call__(self, pos: Any) -> _Rule:
        return _Rule(self._firewall, int(pos))

    def get(self) -> list[dict[str, Any]]:
        self._firewall.reads += 1
        self._firewall.check("rules.get")
        rules = self._firewall.rule_list
        digest = _digest(rules)
        return [
            {**rule, "pos": pos, "digest": digest} for pos, rule in enumerate(rules)
        ]

    def post(self, **rule: Any) -> None:
        self._firewall.check("rules.post")
        rule.pop("pos", None)
        rule.pop("digest", None)
        rule.setdefault("enable", 0)
        self._firewall.rule_list.insert(0, rule)
        self._firewall.log.append(("rules.post", rule))


class _Rule:
    def __init__(self, firewall: FakeGuestFirewall, pos: int) -> None:
        self._firewall = firewall
        self._pos = pos

    def delete(self, *, digest: str | None = None) -> None:
        firewall = self._firewall
        if firewall.before_delete is not None:
            hook, firewall.before_delete = firewall.before_delete, None
            hook()
        firewall.check("rules.delete")
        firewall.check_digest(firewall.rule_list, digest)
        firewall.log.append(("rules.delete", firewall.rule_list.pop(self._pos)))

    def put(self, *, digest: str | None = None, **changes: Any) -> None:
        firewall = self._firewall
        firewall.check("rules.put")
        firewall.check_digest(firewall.rule_list, digest)
        moveto = changes.pop("moveto", None)
        if moveto is None:
            firewall.rule_list[self._pos].update(changes)
        else:
            rule = firewall.rule_list.pop(self._pos)
            target = moveto - 1 if moveto > self._pos else moveto
            firewall.rule_list.insert(target, rule)


class _Options:
    def __init__(self, firewall: FakeGuestFirewall) -> None:
        self._firewall = firewall

    def get(self) -> dict[str, Any]:
        self._firewall.check("options.get")
        return dict(self._firewall.option_values)

    def put(self, **options: Any) -> None:
        self._firewall.check("options.put")
        self._firewall.option_values.update(options)
        self._firewall.log.append(("options.put", options))


class _IpSets:
    def __init__(self, firewall: FakeGuestFirewall) -> None:
        self._firewall = firewall

    def __call__(self, name: str) -> _IpSet:
        return _IpSet(self._firewall, name)

    def _listed(self) -> list[dict[str, Any]]:
        comments = self._firewall.ipset_comments
        return [
            {"name": name, **({"comment": comments[name]} if name in comments else {})}
            for name in sorted(self._firewall.ipsets)
        ]

    def get(self) -> list[dict[str, Any]]:
        self._firewall.check("ipset.get")
        listed = self._listed()
        digest = _digest(listed)
        return [{**item, "digest": digest} for item in listed]

    def post(
        self,
        *,
        name: str,
        comment: str | None = None,
        rename: str | None = None,
        digest: str | None = None,
    ) -> None:
        firewall = self._firewall
        firewall.check("ipset.rename" if rename else "ipset.post")
        if rename:
            firewall.check_digest(self._listed(), digest)
            if rename not in firewall.ipsets:
                raise _param_error("name", f"IPSet '{rename}' does not exist")
            if name in firewall.ipsets and name != rename:
                raise _param_error("name", f"IPSet '{name}' does already exist")
            firewall.ipsets[name] = firewall.ipsets.pop(rename)
            if rename in firewall.ipset_comments:
                firewall.ipset_comments[name] = firewall.ipset_comments.pop(rename)
        else:
            if name in firewall.ipsets:
                raise _param_error("name", f"IPSet '{name}' already exists")
            firewall.ipsets[name] = []
        if comment is not None:
            firewall.ipset_comments[name] = comment
        firewall.record_ipset_write("ipset.post", name, rename)


class _IpSet:
    def __init__(self, firewall: FakeGuestFirewall, name: str) -> None:
        self._firewall = firewall
        self._name = name

    def __call__(self, cidr: str) -> _IpSetEntry:
        return _IpSetEntry(self._firewall, self._name, cidr)

    def _entries(self) -> list[dict[str, Any]]:
        if self._name not in self._firewall.ipsets:
            raise ResourceException(
                500, "Internal Server Error", f"no such IPSet '{self._name}'"
            )
        return self._firewall.ipsets[self._name]

    def get(self) -> list[dict[str, Any]]:
        self._firewall.check("ipset.get")
        entries = self._entries()
        digest = _digest(entries)
        return [{**entry, "digest": digest} for entry in entries]

    def post(
        self, *, cidr: str, comment: str | None = None, nomatch: int | None = None
    ) -> None:
        self._firewall.check("ipset.entry.post")
        entries = self._entries()
        cidr = cidr.removesuffix("/32")
        if any(entry["cidr"] == cidr for entry in entries):
            raise _param_error("cidr", f"address '{cidr}' already exists")
        entry: dict[str, Any] = {"cidr": cidr}
        if nomatch:
            entry["nomatch"] = 1
        if comment:
            entry["comment"] = comment
        entries.insert(0, entry)
        self._firewall.record_ipset_write("ipset.entry.post", self._name, cidr)

    def delete(self, *, force: int | None = None) -> None:
        self._firewall.check("ipset.delete")
        if self._entries() and not force:
            raise ResourceException(
                500, "Internal Server Error", f"IPSet '{self._name}' is not empty"
            )
        del self._firewall.ipsets[self._name]
        self._firewall.ipset_comments.pop(self._name, None)
        self._firewall.record_ipset_write("ipset.delete", self._name)


class _IpSetEntry:
    def __init__(self, firewall: FakeGuestFirewall, name: str, cidr: str) -> None:
        self._firewall = firewall
        self._name = name
        self._cidr = cidr

    def delete(self, *, digest: str | None = None) -> None:
        self._firewall.check("ipset.entry.delete")
        entries = self._firewall.ipsets[self._name]
        self._firewall.check_digest(entries, digest)
        self._firewall.ipsets[self._name] = [
            entry for entry in entries if entry["cidr"] != self._cidr
        ]
        self._firewall.record_ipset_write(
            "ipset.entry.delete", self._name, self._cidr
        )


__all__ = ["FakeGuestFirewall"]
