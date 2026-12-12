"""Windows host architecture for the Engine's platform tag."""

from __future__ import annotations

import ctypes as c
from functools import cache

_IMAGE_FILE_MACHINE_AMD64 = 0x8664
_IMAGE_FILE_MACHINE_ARM64 = 0xAA64
_PROCESSOR_ARCHITECTURE_ARM64 = 12


class _SystemInfo(c.Structure):
    _fields_ = [
        ("architecture", c.c_uint16),
        ("reserved", c.c_uint16),
        ("page_size", c.c_uint32),
        ("min_address", c.c_void_p),
        ("max_address", c.c_void_p),
        ("active_processor_mask", c.c_size_t),
        ("processor_count", c.c_uint32),
        ("processor_type", c.c_uint32),
        ("allocation_granularity", c.c_uint32),
        ("processor_level", c.c_uint16),
        ("processor_revision", c.c_uint16),
    ]


def _host_arch(kernel) -> str:
    query = getattr(kernel, "IsWow64Process2", None)
    if query is not None:
        current = kernel.GetCurrentProcess
        current.argtypes = ()
        current.restype = c.c_void_p
        query.argtypes = c.c_void_p, c.POINTER(c.c_uint16), c.POINTER(c.c_uint16)
        query.restype = c.c_int
        process, native = c.c_uint16(), c.c_uint16()
        if query(current(), c.byref(process), c.byref(native)):
            # An emulated process can have a different architecture from its host.
            if native.value == _IMAGE_FILE_MACHINE_ARM64:
                return "arm64"
            if native.value == _IMAGE_FILE_MACHINE_AMD64:
                return "x64"

    # Older Windows 10 builds do not export IsWow64Process2.
    info = _SystemInfo()
    read = kernel.GetNativeSystemInfo
    read.argtypes = (c.POINTER(_SystemInfo),)
    read.restype = None
    read(c.byref(info))
    return "arm64" if info.architecture == _PROCESSOR_ARCHITECTURE_ARM64 else "x64"


@cache
def windows_architecture() -> str:
    return _host_arch(c.WinDLL("kernel32"))
