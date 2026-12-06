"""Protect locally persisted CodeBuddy session credentials.

POSIX uses owner-only mode 0600. Windows requires an explicit protected DACL:
os.chmod(0o600) alone does not restrict NTFS access to the current user.
"""

from __future__ import annotations

import os
from pathlib import Path


def secure_session_file(path: Path) -> None:
    """Lock permissions *before* writing authentication data; fail closed."""
    if os.name == "nt":
        _secure_windows_acl(path)
    else:
        os.chmod(path, 0o600)


def _secure_windows_acl(path: Path) -> None:
    """Replace the file's DACL with current-user, SYSTEM and Administrators.

    Use built-in Windows security APIs rather than external executables or
    optional pywin32 dependencies. Replacing and protecting the DACL also
    removes any previously inherited/explicit broad grants.
    """
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    HANDLE = wintypes.HANDLE
    DWORD = wintypes.DWORD
    PVOID = ctypes.c_void_p
    BOOL = wintypes.BOOL

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("sid", PVOID), ("attributes", DWORD)]

    class TokenUser(ctypes.Structure):
        _fields_ = [("user", SidAndAttributes)]

    get_process = kernel.GetCurrentProcess
    get_process.argtypes = []
    get_process.restype = HANDLE

    open_token = advapi.OpenProcessToken
    open_token.argtypes = [HANDLE, DWORD, ctypes.POINTER(HANDLE)]
    open_token.restype = BOOL

    get_token_info = advapi.GetTokenInformation
    get_token_info.argtypes = [HANDLE, ctypes.c_int, PVOID, DWORD, ctypes.POINTER(DWORD)]
    get_token_info.restype = BOOL

    convert_sid = advapi.ConvertSidToStringSidW
    convert_sid.argtypes = [PVOID, ctypes.POINTER(wintypes.LPWSTR)]
    convert_sid.restype = BOOL

    convert_sddl = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert_sddl.argtypes = [wintypes.LPCWSTR, DWORD, ctypes.POINTER(PVOID), ctypes.POINTER(DWORD)]
    convert_sddl.restype = BOOL

    get_dacl = advapi.GetSecurityDescriptorDacl
    get_dacl.argtypes = [
        PVOID, ctypes.POINTER(BOOL), ctypes.POINTER(PVOID), ctypes.POINTER(BOOL),
    ]
    get_dacl.restype = BOOL

    set_security = advapi.SetNamedSecurityInfoW
    set_security.argtypes = [
        wintypes.LPWSTR, DWORD, DWORD, PVOID, PVOID, PVOID, PVOID,
    ]
    set_security.restype = DWORD

    local_free = kernel.LocalFree
    local_free.argtypes = [PVOID]
    local_free.restype = PVOID

    close_handle = kernel.CloseHandle
    close_handle.argtypes = [HANDLE]
    close_handle.restype = BOOL

    token = HANDLE()
    if not open_token(get_process(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())

    sid_text = wintypes.LPWSTR()
    descriptor = PVOID()
    try:
        size = DWORD()
        get_token_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if size.value == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        data = ctypes.create_string_buffer(size.value)
        if not get_token_info(token, 1, data, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.cast(data, ctypes.POINTER(TokenUser)).contents.user
        if not convert_sid(user.sid, ctypes.byref(sid_text)):
            raise ctypes.WinError(ctypes.get_last_error())

        # D:P = protected DACL (no inherited grants), FA = full file access.
        # SY and BA retain standard Windows administrative/recovery access.
        sddl = f"D:P(A;;FA;;;{sid_text.value})(A;;FA;;;SY)(A;;FA;;;BA)"
        if not convert_sddl(sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())

        present, defaulted, dacl = BOOL(), BOOL(), PVOID()
        if not get_dacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl),
            ctypes.byref(defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not present.value or not dacl.value:
            raise RuntimeError("Windows session file DACL was not created")

        # SE_FILE_OBJECT=1; DACL_SECURITY_INFORMATION=0x4;
        # PROTECTED_DACL_SECURITY_INFORMATION=0x80000000.
        rc = set_security(str(path), 1, 0x80000004, None, None, dacl, None)
        if rc:
            raise OSError(rc, ctypes.FormatError(rc), str(path))
    finally:
        if descriptor.value:
            local_free(descriptor)
        if sid_text:
            local_free(ctypes.cast(sid_text, PVOID))
        close_handle(token)
