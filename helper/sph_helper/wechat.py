"""只读检测电脑微信：是否在运行、版本号。只用标准库 ctypes；不打开进程内存，不改任何东西。"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Callable

PROCESS_NAME = "weixin.exe"

ListProcesses = Callable[[], list[tuple[int, str]]]
ImagePath = Callable[[int], str]
FileVersion = Callable[[str], str]


def _list_processes() -> list[tuple[int, str]]:
    """Toolhelp32 快照里的 (进程号, 进程名)。"""
    if sys.platform != "win32":
        return []

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)       # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return []
    found: list[tuple[int, str]] = []
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            found.append((int(entry.th32ProcessID), entry.szExeFile))
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return found


def _image_path(pid: int) -> str:
    """进程的可执行文件路径（只用查询权限）。拿不到就返回空串。"""
    if sys.platform != "win32":
        return ""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value
    finally:
        k32.CloseHandle(handle)


def _file_version(path: str) -> str:
    """文件版本 a.b.c.d（读 VS_FIXEDFILEINFO）。读不到返回空串。"""
    if sys.platform != "win32" or not path:
        return ""
    ver = ctypes.WinDLL("version", use_last_error=True)
    ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(wintypes.UINT)]
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, data):
        return ""
    ptr = ctypes.c_void_p()
    length = wintypes.UINT()
    if not ver.VerQueryValueW(data, "\\", ctypes.byref(ptr), ctypes.byref(length)) or length.value < 16 or not ptr.value:
        return ""
    fixed = (wintypes.DWORD * 4).from_address(ptr.value)       # dwSignature, dwStrucVersion, dwFileVersionMS, LS
    ms, ls = int(fixed[2]), int(fixed[3])
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


def detect(list_processes: ListProcesses | None = None, image_path: ImagePath | None = None,
           file_version: FileVersion | None = None) -> dict[str, object]:
    """{"running": 有没有 Weixin.exe 在运行, "version": 文件版本（读不到是空串）}。任何异常都当作读不到。"""
    list_processes = list_processes or _list_processes
    image_path = image_path or _image_path
    file_version = file_version or _file_version
    try:
        pids = [pid for pid, name in list_processes() if str(name).lower() == PROCESS_NAME]
    except Exception:
        return {"running": False, "version": ""}
    if not pids:
        return {"running": False, "version": ""}
    for pid in pids:
        try:
            path = image_path(pid)
            version = file_version(path) if path else ""
        except Exception:
            continue
        if version:
            return {"running": True, "version": version}
    return {"running": True, "version": ""}
