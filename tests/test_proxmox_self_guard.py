"""Offline: the proxmox tool refuses to reboot, stop or delete the VM the brain runs on (by proxmox.self_vmid, or
by the VM's name matching this host's name), and still allows other VMs and reads."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: E402,F401

from aetheris import brain as B  # noqa: E402
from aetheris import config  # noqa: E402


def test_pattern_matches_power_and_delete_paths_only():
    assert B.SELF_VM_RX.match("/nodes/n1/qemu/101/status/reboot")
    assert B.SELF_VM_RX.match("/nodes/n1/qemu/101/status/stop")
    assert B.SELF_VM_RX.match("/nodes/n1/qemu/101")
    assert not B.SELF_VM_RX.match("/nodes/n1/qemu/101/status/current")
    assert not B.SELF_VM_RX.match("/nodes/n1/qemu/101/snapshot")


def test_refuses_own_vmid_without_calling_the_api(monkeypatch):
    for k, v in {"PROXMOX_URL": "https://pve.example:8006", "PROXMOX_TOKEN_ID": "t@pve!x",
                 "PROXMOX_TOKEN_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(config.C.setdefault("proxmox", {}), "self_vmid", 101)
    out = asyncio.run(B.proxmox_call("POST", "/nodes/n1/qemu/101/status/reboot", "{}"))
    assert out.startswith("ERROR: refused")
