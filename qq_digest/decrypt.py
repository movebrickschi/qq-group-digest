"""Decrypt NTQQ SQLCipher databases by reading keys from QQ process memory.

Adapted from NapNeko/qq_dump_db (MIT): external ReadProcessMemory only, no inject/hook.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac as hmac_mod
import json
import os
import re
import shutil
import struct
import time
from ctypes import byref, create_string_buffer, sizeof, windll
from dataclasses import dataclass
from pathlib import Path

import ctypes.wintypes as wt
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from .ui import console

PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
MEM_COMMIT = 0x1000
READABLE_PROTS = {0x02, 0x04, 0x06, 0x08, 0x20, 0x40, 0x60, 0x80}
MAX_REGION = 256 * 1024 * 1024

EXT_HEADER = 1024
PAGE_SIZE = 4096
SALT_SIZE = 16
KEY_SIZE = 32
IV_SIZE = 16
HMAC_SIZE = 20
RESERVE = 48
HMAC_MASK = 0x3A
KDF_ITER = 4000
FAST_ITER = 2
PRE_LOGIN_KEY = b"BD156D6710D54D8782F4"
HEX_CHARS = set(b"0123456789abcdefABCDEF")


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


class MODULEENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("th32ModuleID", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("GlblcntUsage", wt.DWORD),
        ("ProccntUsage", wt.DWORD),
        ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)),
        ("modBaseSize", wt.DWORD),
        ("hModule", wt.HMODULE),
        ("szModule", ctypes.c_char * 256),
        ("szExePath", ctypes.c_char * 260),
    ]


@dataclass
class DecryptResult:
    output_dir: Path
    decrypted: list[Path]
    key_map: dict[str, str]


def find_qq_pids() -> list[int]:
    snapshot = windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (ctypes.c_void_p(-1).value, -1):
        return []
    pe = PROCESSENTRY32()
    pe.dwSize = sizeof(PROCESSENTRY32)
    pids: list[int] = []
    if windll.kernel32.Process32First(snapshot, byref(pe)):
        while True:
            name = pe.szExeFile.decode("utf-8", errors="replace").lower()
            if name == "qq.exe":
                pids.append(pe.th32ProcessID)
            if not windll.kernel32.Process32Next(snapshot, byref(pe)):
                break
    windll.kernel32.CloseHandle(snapshot)
    return pids


def pid_has_module(pid: int, module_name: str) -> bool:
    snapshot = windll.kernel32.CreateToolhelp32Snapshot(
        TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid
    )
    if snapshot in (ctypes.c_void_p(-1).value, -1, 0):
        return False
    me = MODULEENTRY32()
    me.dwSize = sizeof(MODULEENTRY32)
    found = False
    if windll.kernel32.Module32First(snapshot, byref(me)):
        while True:
            mod = me.szModule.decode("utf-8", errors="replace").lower()
            if mod == module_name.lower():
                found = True
                break
            if not windll.kernel32.Module32Next(snapshot, byref(me)):
                break
    windll.kernel32.CloseHandle(snapshot)
    return found


def find_qq_main_pid() -> int | None:
    pids = find_qq_pids()
    if not pids:
        return None
    for pid in pids:
        if pid_has_module(pid, "wrapper.node"):
            return pid
    return pids[0]


def read_mem(handle, addr: int, size: int) -> bytes | None:
    buf = create_string_buffer(size)
    n = ctypes.c_size_t(0)
    if windll.kernel32.ReadProcessMemory(
        handle, ctypes.c_void_p(addr), buf, size, byref(n)
    ):
        return buf.raw[: n.value]
    return None


def verify_key_hmac(page1_data: bytes, enc_key_bytes: bytes) -> bool:
    salt = page1_data[:SALT_SIZE]
    hmac_salt = bytes(b ^ HMAC_MASK for b in salt)
    hmac_key = hashlib.pbkdf2_hmac("sha512", enc_key_bytes, hmac_salt, FAST_ITER, KEY_SIZE)
    data_end = PAGE_SIZE - RESERVE
    content = page1_data[SALT_SIZE:data_end]
    iv = page1_data[data_end : data_end + IV_SIZE]
    stored = page1_data[data_end + IV_SIZE : data_end + IV_SIZE + HMAC_SIZE]
    computed = hmac_mod.new(
        hmac_key, content + iv + struct.pack("<I", 1), hashlib.sha1
    ).digest()
    return hmac_mod.compare_digest(computed, stored)


def derive_enc_key(passphrase: bytes, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha512", passphrase, salt, KDF_ITER, KEY_SIZE)


def decrypt_page(page_data: bytes, enc_key: bytes, skip_salt: int = 0) -> bytes:
    data = page_data[skip_salt:]
    encrypted = data[: len(data) - RESERVE]
    iv = data[len(data) - RESERVE : len(data) - RESERVE + IV_SIZE]
    cipher = Cipher(algorithms.AES(enc_key), modes.CBC(iv))
    dec = cipher.decryptor()
    return dec.update(encrypted) + dec.finalize()


def decrypt_db(input_path: Path, output_path: Path, enc_key_bytes: bytes) -> bool:
    with input_path.open("rb") as f:
        file_data = f.read()

    sc_data = file_data[EXT_HEADER:]
    if len(sc_data) < PAGE_SIZE:
        return False

    total_pages = len(sc_data) // PAGE_SIZE
    output = bytearray()

    for pgno in range(1, total_pages + 1):
        page_start = (pgno - 1) * PAGE_SIZE
        page_raw = sc_data[page_start : page_start + PAGE_SIZE]
        skip = SALT_SIZE if pgno == 1 else 0
        decrypted = decrypt_page(page_raw, enc_key_bytes, skip_salt=skip)

        if pgno == 1:
            hdr = bytearray(b"SQLite format 3\x00")
            full = bytearray(hdr + decrypted)
            full[16:18] = struct.pack(">H", PAGE_SIZE)
            full[20] = 0
            full = bytes(full[:PAGE_SIZE])
            if len(full) < PAGE_SIZE:
                full += b"\x00" * (PAGE_SIZE - len(full))
            output.extend(full)
        else:
            output.extend(decrypted)
            pad = PAGE_SIZE - len(decrypted)
            if pad > 0:
                output.extend(b"\x00" * pad)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as f:
        f.write(output)

    try:
        import sqlite3

        conn = sqlite3.connect(str(output_path))
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        conn.close()
        return len(tables) > 0
    except Exception:
        return False


def _read_page1(path: Path) -> bytes | None:
    try:
        with path.open("rb") as f:
            hdr = f.read(EXT_HEADER + PAGE_SIZE)
        if len(hdr) < EXT_HEADER + PAGE_SIZE:
            return None
        if hdr[:16] != b"SQLite header 3\x00":
            return None
        return hdr[EXT_HEADER : EXT_HEADER + PAGE_SIZE]
    except OSError:
        return None


def scan_by_salt(handle, salt_hexes: list[str]) -> dict[str, tuple[int, str]]:
    needles = [(sh.encode("ascii"), sh) for sh in salt_hexes]
    results: dict[str, tuple[int, str]] = {}
    total = 0
    t0 = time.time()
    mbi = MEMORY_BASIC_INFORMATION()
    addr = 0
    while True:
        ret = windll.kernel32.VirtualQueryEx(
            handle, ctypes.c_void_p(addr), byref(mbi), sizeof(mbi)
        )
        if ret == 0:
            break
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if (
            mbi.State == MEM_COMMIT
            and (mbi.Protect & 0xFF) in READABLE_PROTS
            and 0 < size <= MAX_REGION
        ):
            data = read_mem(handle, base, size)
            if data:
                total += len(data)
                for needle, sh in needles:
                    if sh in results:
                        continue
                    off = 0
                    while True:
                        idx = data.find(needle, off)
                        if idx == -1:
                            break
                        if idx >= 66 and idx + 33 <= len(data):
                            if (
                                data[idx - 66 : idx - 64] == b"x'"
                                and data[idx + 32 : idx + 33] == b"'"
                                and all(c in HEX_CHARS for c in data[idx - 64 : idx])
                            ):
                                key_hex = data[idx - 64 : idx].decode("ascii").lower()
                                results[sh] = (base + idx - 66, key_hex)
                                break
                        off = idx + 1
        nxt = base + size
        if nxt <= addr or nxt >= 0x7FFFFFFFFFFF:
            break
        addr = nxt
    console.print(
        f"  内存扫描 {total / 1048576:.0f} MB / {time.time() - t0:.1f}s → "
        f"{len(results)}/{len(salt_hexes)} 个密钥"
    )
    return results


def _load_key_cache(cache_path: Path) -> dict[str, str]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return dict(data.get("key_map") or {})
    except (OSError, json.JSONDecodeError):
        return {}


def _save_key_cache(cache_path: Path, key_map: dict[str, str]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {"key_map": key_map, "_generated": time.strftime("%Y-%m-%d %H:%M:%S")},
            indent=2,
        ),
        encoding="utf-8",
    )


def _needs_refresh(src: Path, dst: Path, force: bool) -> bool:
    if force or not dst.is_file():
        return True
    try:
        # Encrypted source changed after last decrypt
        return src.stat().st_mtime > dst.stat().st_mtime + 1
    except OSError:
        return True


def ensure_decrypted(
    nt_db_dir: Path,
    output_dir: Path,
    databases: list[str],
    force: bool = False,
    key_cache_path: Path | None = None,
) -> DecryptResult:
    if not nt_db_dir.is_dir():
        raise FileNotFoundError(f"找不到 QQ 数据库目录: {nt_db_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    cache_path = key_cache_path or (output_dir / "key_map.json")
    key_map = _load_key_cache(cache_path)

    targets: list[tuple[Path, bytes]] = []
    for name in databases:
        src = nt_db_dir / name
        if not src.is_file():
            console.print(f"[yellow]跳过不存在的库: {name}[/yellow]")
            continue
        page1 = _read_page1(src)
        if page1 is None:
            console.print(f"[yellow]无法读取库头: {name}[/yellow]")
            continue
        targets.append((src, page1))

    if not targets:
        raise FileNotFoundError("没有可解密的数据库文件")

    # Resolve keys
    unresolved: list[tuple[Path, bytes]] = []
    for src, page1 in targets:
        salt_hex = page1[:SALT_SIZE].hex()
        key_hex = key_map.get(salt_hex)
        if key_hex and verify_key_hmac(page1, bytes.fromhex(key_hex)):
            continue
        # try pre-login key (global DBs)
        enc = derive_enc_key(PRE_LOGIN_KEY, page1[:SALT_SIZE])
        if verify_key_hmac(page1, enc):
            key_map[salt_hex] = enc.hex()
            continue
        unresolved.append((src, page1))

    if unresolved:
        pid = find_qq_main_pid()
        if not pid:
            raise RuntimeError("未找到正在运行的 QQ.exe，请先登录 PC QQ 后再扫描")
        console.print(f"从 QQ 进程内存读取密钥 (PID {pid}) …")
        handle = windll.kernel32.OpenProcess(
            PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid
        )
        if not handle:
            raise RuntimeError(
                f"无法打开 QQ 进程 (err={ctypes.GetLastError()})，可尝试以管理员运行"
            )
        try:
            salt_hexes = [p[:SALT_SIZE].hex() for _, p in unresolved]
            hits = scan_by_salt(handle, salt_hexes)
            for src, page1 in unresolved:
                sh = page1[:SALT_SIZE].hex()
                if sh not in hits:
                    continue
                _, key_hex = hits[sh]
                if verify_key_hmac(page1, bytes.fromhex(key_hex)):
                    key_map[sh] = key_hex
                    console.print(f"  [green]OK[/green] {src.name}")
                else:
                    console.print(f"  [red]HMAC 校验失败[/red] {src.name}")
        finally:
            windll.kernel32.CloseHandle(handle)
        _save_key_cache(cache_path, key_map)

    decrypted: list[Path] = []
    for src, page1 in targets:
        dst = output_dir / src.name
        salt_hex = page1[:SALT_SIZE].hex()
        key_hex = key_map.get(salt_hex)
        if not key_hex:
            console.print(f"[red]缺少密钥，跳过 {src.name}[/red]")
            continue
        if not _needs_refresh(src, dst, force):
            console.print(f"缓存有效: {src.name}")
            decrypted.append(dst)
            continue
        # Copy then decrypt from a snapshot to reduce lock issues
        tmp_src = output_dir / f".{src.name}.snap"
        try:
            shutil.copy2(src, tmp_src)
            # also try copy wal if present (best-effort; decrypt uses main file)
            console.print(f"解密 {src.name} …")
            ok = decrypt_db(tmp_src, dst, bytes.fromhex(key_hex))
            if ok:
                console.print(f"  [green]完成[/green] → {dst}")
                decrypted.append(dst)
            else:
                console.print(f"  [red]解密失败[/red] {src.name}")
        finally:
            if tmp_src.exists():
                tmp_src.unlink(missing_ok=True)

    _save_key_cache(cache_path, key_map)
    return DecryptResult(output_dir=output_dir, decrypted=decrypted, key_map=key_map)
