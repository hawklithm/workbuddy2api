"""POSIX hosts must produce a usable device identity instead of failing.

The registration and activation endpoints declare ``os=Windows``, so a POSIX
host reports that platform's OS triple while keeping its own hardware
identifiers. These tests pin the values a Linux login depends on.
"""
import platform
import uuid

import pytest

from buddy_agent_auth.providers.trae import device_hardware


@pytest.fixture
def posix(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(device_hardware, "_baseline", None)
    return monkeypatch


def _set_files(monkeypatch, mapping):
    # Mirror the real helper, which strips surrounding whitespace.
    monkeypatch.setattr(device_hardware, "_read_text", lambda path: mapping.get(path, "").strip())


def test_posix_device_uuids_are_stable_and_formatted(posix):
    _set_files(posix, {device_hardware._POSIX_DMI_PRODUCT_UUID: "4c4c4544-0042-3510-8050-b4c04f4d3332"})
    first, second = device_hardware.device_uuids()
    assert first == second
    assert uuid.UUID(first).version is not None
    assert first == first.upper()


def test_posix_device_uuids_skip_unset_sentinels(posix):
    _set_files(posix, {
        device_hardware._POSIX_DMI_PRODUCT_UUID: "00000000-0000-0000-0000-000000000000",
        device_hardware._POSIX_MACHINE_ID: "3f2a1b4c5d6e7f8091a2b3c4d5e6f708",
    })
    value, _ = device_hardware.device_uuids()
    assert value != "00000000-0000-0000-0000-000000000000"
    assert value == "3F2A1B4C-5D6E-7F80-91A2-B3C4D5E6F708"


def test_posix_device_uuids_fall_back_to_hostname(posix):
    _set_files(posix, {})
    value, _ = device_hardware.device_uuids()
    assert uuid.UUID(value)


def test_invalid_dmi_uuid_falls_back_to_machine_id(posix):
    _set_files(posix, {
        device_hardware._POSIX_DMI_PRODUCT_UUID: "Not Present",
        device_hardware._POSIX_MACHINE_ID: "3f2a1b4c5d6e7f8091a2b3c4d5e6f708",
    })
    assert device_hardware.device_uuids()[0] == "3F2A1B4C-5D6E-7F80-91A2-B3C4D5E6F708"
    assert device_hardware.legacy_posix_uuid() != device_hardware.device_uuids()[0]


def test_posix_disk_serial_uses_first_non_empty(posix, monkeypatch):
    posix.setattr(device_hardware.glob, "glob",
                  lambda pattern: ["/sys/block/sda/device/serial"] if "device/serial" in pattern else [])
    _set_files(posix, {"/sys/block/sda/device/serial": "  TESTSERIAL0001  "})
    assert device_hardware.disk_serial() == "TESTSERIAL0001"


def test_posix_disk_serial_reports_absence(posix, monkeypatch):
    posix.setattr(device_hardware.glob, "glob", lambda pattern: [])
    _set_files(posix, {})
    assert device_hardware.disk_serial() == ""


def test_posix_mac_address_skips_virtual_and_multicast(posix, monkeypatch):
    paths = ["/sys/class/net/docker0/address", "/sys/class/net/eth0/address"]
    posix.setattr(device_hardware.glob, "glob", lambda pattern: paths)
    posix.setattr(device_hardware.os.path, "isdir", lambda path: "/eth0/" in path.replace("\\", "/"))
    _set_files(posix, {
        "/sys/class/net/docker0/address": "02:42:ac:11:00:01",
        "/sys/class/net/eth0/address": "aa:bb:cc:dd:ee:ff",
    })
    assert device_hardware.mac_address() == "AA-BB-CC-DD-EE-FF"


def test_posix_mac_address_rejects_multicast(posix, monkeypatch):
    posix.setattr(device_hardware.glob, "glob", lambda pattern: ["/sys/class/net/eth0/address"])
    posix.setattr(device_hardware.os.path, "isdir", lambda path: True)
    _set_files(posix, {"/sys/class/net/eth0/address": "01:00:5e:00:00:01"})
    assert device_hardware.mac_address() == ""


def test_posix_mac_address_rejects_invalid_hex(posix):
    posix.setattr(device_hardware.glob, "glob", lambda pattern: ["/sys/class/net/eth0/address"])
    posix.setattr(device_hardware.os.path, "isdir", lambda path: True)
    _set_files(posix, {"/sys/class/net/eth0/address": "aa:xx:cc:dd:ee:ff"})
    assert device_hardware.mac_address() == ""


def test_posix_mac_address_without_physical_interface(posix):
    posix.setattr(device_hardware.glob, "glob", lambda pattern: ["/sys/class/net/docker0/address"])
    posix.setattr(device_hardware.os.path, "isdir", lambda path: False)
    assert device_hardware.mac_address() == ""


def test_read_text_invalid_utf8_is_unavailable(tmp_path):
    path = tmp_path / "bad"
    path.write_bytes(b"\xff")
    assert device_hardware._read_text(str(path)) == ""


def test_posix_cpu_brand_reads_proc_cpuinfo(posix):
    _set_files(posix, {
        device_hardware._POSIX_CPUINFO: "processor\t: 0\nmodel name\t: Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz\n",
    })
    assert device_hardware.cpu_brand() == "Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz"


def test_posix_read_real_reports_windows_os_triple(posix):
    _set_files(posix, {
        device_hardware._POSIX_DMI_PRODUCT_UUID: "4c4c4544-0042-3510-8050-b4c04f4d3332",
        device_hardware._POSIX_DMI_SYS_VENDOR: "LENOVO",
        device_hardware._POSIX_CPUINFO: "model name\t: AMD Ryzen 9 5900X\n",
    })
    posix.setattr(device_hardware.glob, "glob", lambda pattern: [])
    hardware = device_hardware.Hardware.read_real()
    assert hardware.os_name == "windows"
    assert hardware.os_version == "Windows 11 Pro"
    assert hardware.os_release == "10.0.22631"
    assert hardware.brand == "LENOVO"
    assert hardware.cpu == "AMD Ryzen 9 5900X"
    assert hardware.pc_uuid == "4C4C4544-0042-3510-8050-B4C04F4D3332"


def test_posix_read_real_is_cached(posix):
    _set_files(posix, {device_hardware._POSIX_DMI_PRODUCT_UUID: "4c4c4544-0042-3510-8050-b4c04f4d3332"})
    posix.setattr(device_hardware.glob, "glob", lambda pattern: [])
    first = device_hardware.Hardware.read_real()
    second = device_hardware.Hardware.read_real()
    assert first is second


def test_posix_allocate_keeps_profile_stable(posix):
    _set_files(posix, {
        device_hardware._POSIX_DMI_PRODUCT_UUID: "4c4c4544-0042-3510-8050-b4c04f4d3332",
        device_hardware._POSIX_CPUINFO: "model name\t: test cpu\n",
    })
    posix.setattr(device_hardware.glob, "glob", lambda pattern: [])
    first = device_hardware.Hardware.allocate()
    second = device_hardware.Hardware.allocate()
    assert first.pc_uuid != second.pc_uuid
    assert first.os_name == second.os_name == "windows"

def test_posix_device_model_reads_dmi(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.trae import client_metadata

    product = tmp_path / "product_name"
    product.write_text("Test Product Name\n", encoding="utf-8")
    real_open = open

    def fake_open(path, *args, **kwargs):
        if str(path).endswith("product_name"):
            return real_open(product, *args, **kwargs)
        raise OSError(path)

    monkeypatch.setattr(client_metadata.sys, "platform", "linux")
    monkeypatch.setattr("builtins.open", fake_open)
    assert client_metadata.device_model() == "Test Product Name"


def test_posix_device_model_reports_absence(monkeypatch):
    from buddy_agent_auth.providers.trae import client_metadata

    def fake_open(path, *args, **kwargs):
        raise OSError(path)

    monkeypatch.setattr(client_metadata.sys, "platform", "linux")
    monkeypatch.setattr("builtins.open", fake_open)
    assert client_metadata.device_model() == ""


def test_posix_device_model_skips_invalid_utf8(monkeypatch, tmp_path):
    from buddy_agent_auth.providers.trae import client_metadata

    bad = tmp_path / "bad"
    good = tmp_path / "good"
    bad.write_bytes(b"\xff")
    good.write_text("Valid model", encoding="utf-8")
    real_open = open

    def fake_open(path, *args, **kwargs):
        if path == "/sys/class/dmi/id/product_name":
            return real_open(bad, *args, **kwargs)
        if path == "/sys/devices/virtual/dmi/id/product_name":
            return real_open(good, *args, **kwargs)
        raise OSError(path)

    monkeypatch.setattr("builtins.open", fake_open)
    assert client_metadata._posix_device_model() == "Valid model"


def test_existing_account_profile_survives_hardware_change(posix, tmp_path):
    posix.setenv("TRAE2API_HOME", str(tmp_path))
    _set_files(posix, {device_hardware._POSIX_MACHINE_ID: "3f2a1b4c5d6e7f8091a2b3c4d5e6f708"})
    posix.setattr(device_hardware.glob, "glob", lambda pattern: [])
    original = device_hardware.Hardware.for_account("test-account")
    posix.setattr(device_hardware.Hardware, "allocate", classmethod(lambda cls: pytest.fail("profile regenerated")))
    posix.setattr(device_hardware, "_baseline", None)
    assert device_hardware.Hardware.for_account("test-account") == original
