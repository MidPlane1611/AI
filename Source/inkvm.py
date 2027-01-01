"""Project AI VM container v1 prototype.

Single-file append-only encrypted container with per-account keys and per-block AEAD.
Windows production unlock uses DPAPI to protect the container catalog key.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import struct
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"INKVM01\x00"
VERSION = 1
HEADER_SIZE = 4096
STATIC = struct.Struct("<8sI16sI")
SLOT_MAGIC = b"INKSLOT1"
SLOT = struct.Struct("<8sQQQ32s")
SLOT_OFFSETS = (2048, 2176)
REC_MAGIC = b"IKR1"
REC = struct.Struct("<4s16sB3xQ12s")
REC_CATALOG = 1
REC_MANIFEST = 2
REC_FILE_CHUNK = 3
CHUNK_SIZE = 256 * 1024
ARGON_TIME = 3
ARGON_MEMORY_KIB = 64 * 1024
ARGON_PARALLELISM = 4
LEGACY_ARGON_PARALLELISM = 2
MAX_CATALOG_SIZE = 1024 * 1024
MAX_RECORD_SIZE = 512 * 1024 * 1024
DEFAULT_STORAGE_LIMIT_GB = 20
MIN_STORAGE_LIMIT_GB = 1
MAX_STORAGE_LIMIT_GB = 4096
STORAGE_METADATA_RESERVE = MAX_CATALOG_SIZE + 128 * 1024



def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def _aad(container_id: bytes, record_id: bytes, record_type: int, extra: bytes = b"") -> bytes:
    return b"ProjectAI/inkvm/v1\x00" + container_id + record_id + bytes([record_type]) + extra


def _derive_password_key(password: str, salt: bytes) -> bytes:
    """Legacy v1 derivation, kept only to migrate existing prototype profiles."""
    if len(password) < 8:
        raise ValueError("Пароль должен содержать не менее 8 символов.")
    return hash_secret_raw(
        secret=password.encode("utf-8"), salt=salt,
        time_cost=ARGON_TIME, memory_cost=ARGON_MEMORY_KIB,
        parallelism=LEGACY_ARGON_PARALLELISM, hash_len=32, type=Type.ID,
    )


def _derive_factor_key(value: str, salt: bytes, factor: bytes, *,
                       parallelism: int = ARGON_PARALLELISM,
                       version: int = 4) -> bytes:
    if len(value) < 8:
        label = "Пароль" if factor == b"password" else "Пароль сессии"
        raise ValueError(f"{label} должен содержать не менее 8 символов.")
    secret = (b"ProjectAI/inkvm/account/v" + str(version).encode("ascii") + b"/" +
              factor + b"\x00" + value.encode("utf-8"))
    return hash_secret_raw(
        secret=secret, salt=salt, time_cost=ARGON_TIME,
        memory_cost=ARGON_MEMORY_KIB, parallelism=parallelism,
        hash_len=32, type=Type.ID,
    )


def _derive_password_factor(password: str, salt: bytes) -> bytes:
    return _derive_factor_key(password, salt, b"password")


def _derive_session_factor(session_password: str, salt: bytes) -> bytes:
    return _derive_factor_key(session_password, salt, b"session")


def _derive_legacy_factor(value: str, salt: bytes, factor: bytes) -> bytes:
    """Exact v2/v3 KDF domain and parameters retained for seamless migration."""
    if len(value) < 8:
        label = "Пароль" if factor == b"password" else "Пароль сессии"
        raise ValueError(f"{label} должен содержать не менее 8 символов.")
    secret = b"ProjectAI/inkvm/account/v2/" + factor + b"\x00" + value.encode("utf-8")
    return hash_secret_raw(
        secret=secret, salt=salt, time_cost=ARGON_TIME,
        memory_cost=ARGON_MEMORY_KIB, parallelism=LEGACY_ARGON_PARALLELISM,
        hash_len=32, type=Type.ID,
    )


def _derive_password_factor_v3(password: str, salt: bytes) -> bytes:
    return _derive_legacy_factor(password, salt, b"password")


def _derive_session_factor_v3(session_password: str, salt: bytes) -> bytes:
    return _derive_legacy_factor(session_password, salt, b"session")


def _combine_credential_factors(password_factor: bytes, session_factor: bytes,
                                password_salt: bytes, session_salt: bytes,
                                *, version: int = 4) -> bytes:
    """Derive ONE wrapping key that requires both independently-derived factors."""
    if len(password_factor) != 32 or len(session_factor) != 32:
        raise ValueError("Некорректные данные факторов учётной записи.")
    combined_salt = hashlib.sha256(
        b"ProjectAI/inkvm/account/v" + str(version).encode("ascii") +
        b"/salts\x00" + password_salt + session_salt
    ).digest()
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=combined_salt,
        info=b"ProjectAI/inkvm/account/v" + str(version).encode("ascii") + b"/profile-key-wrap",
    ).derive(password_factor + session_factor)



def _safe_virtual_path(path: str) -> str:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("Путь файла не может быть пустым.")
    normalized = path.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise ValueError("Виртуальный путь должен быть относительным.")
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Недопустимый путь внутри виртуального диска.")
    return str(PurePosixPath(*parts))


class StorageQuotaExceeded(ValueError):
    """The encrypted single-file VM disk has reached its configured capacity."""


LOGIN_FAILURE_MESSAGE = "Не удалось выполнить вход. Проверь учётные данные или попробуй позже."


class KeyProtector(Protocol):
    def protect(self, data: bytes) -> bytes: ...
    def unprotect(self, blob: bytes) -> bytes: ...


class DPAPIProtector:
    """Current-Windows-user DPAPI. No sidecar key file is created."""
    def __init__(self):
        if os.name != "nt":
            raise OSError("DPAPI доступен только в Windows.")

    def _crypt(self, data: bytes, decrypt: bool) -> bytes:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        blob_ptr = ctypes.POINTER(DATA_BLOB)
        crypt32.CryptProtectData.argtypes = [blob_ptr, wintypes.LPCWSTR, blob_ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_ptr]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        crypt32.CryptUnprotectData.argtypes = [blob_ptr, ctypes.c_void_p, blob_ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_ptr]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        source_buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        source = DATA_BLOB(len(data), ctypes.cast(source_buf, ctypes.POINTER(ctypes.c_ubyte)))
        output = DATA_BLOB()
        if decrypt:
            ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(output))
        else:
            description = "Project AI VM catalog key"
            ok = crypt32.CryptProtectData(ctypes.byref(source), description, None, None, None, 0x1, ctypes.byref(output))
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            kernel32.LocalFree(output.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._crypt(data, False)

    def unprotect(self, blob: bytes) -> bytes:
        return self._crypt(blob, True)


@dataclass
class AccountSession:
    container: "InkVMContainer"
    account_id: bytes
    account_name: str
    data_key: bytes
    manifest: dict
    password_factor: bytes | None = None
    is_system: bool = False
    is_guest: bool = False

    def list_items(self) -> list[dict]:
        folders = [{"path": p, "type": "folder", "size": 0} for p in self.manifest.get("folders", [])]
        files = [
            {"path": p, "type": "file", "size": int(info.get("size", 0))}
            for p, info in self.manifest.get("files", {}).items()
        ]
        return sorted(folders + files, key=lambda x: (x["path"].casefold(), x["type"]))

    def create_folder(self, path: str) -> None:
        path = _safe_virtual_path(path)
        folders = set(self.manifest.get("folders", []))
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            folders.add("/".join(parts[:i]))
        self.manifest["folders"] = sorted(folders)
        self.container._save_manifest(self)

    def add_file(self, source: str | os.PathLike, virtual_path: str | None = None) -> None:
        src = Path(source)
        if not src.is_file():
            raise FileNotFoundError(src)
        target = _safe_virtual_path(virtual_path or src.name)
        source_size = src.stat().st_size
        chunk_count = (source_size + CHUNK_SIZE - 1) // CHUNK_SIZE
        # Check the whole import before appending anything. This avoids leaving
        # orphaned chunks when a virtual disk runs out of its configured space.
        estimate = (source_size + chunk_count * (REC.size + 16) +
                    STORAGE_METADATA_RESERVE + 128 * 1024)
        self.container.ensure_capacity(estimate)
        file_id = os.urandom(16)
        chunks: list[str] = []
        digest = hashlib.sha256()
        size = 0
        with src.open("rb") as f:
            index = 0
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                block_id = self.container._append_record(
                    REC_FILE_CHUNK,
                    self.data_key,
                    chunk,
                    extra=self.account_id + file_id + struct.pack("<I", index),
                )
                chunks.append(block_id.hex())
                index += 1
        self.manifest.setdefault("files", {})[target] = {
            "file_id": file_id.hex(),
            "size": size,
            "sha256": digest.hexdigest(),
            "chunks": chunks,
            "updated": int(time.time()),
        }
        self.manifest["folders"] = sorted(set(self.manifest.get("folders", [])) | set(_parent_paths(target)))
        self.container._save_manifest(self)

    def read_file(self, virtual_path: str) -> bytes:
        virtual_path = _safe_virtual_path(virtual_path)
        info = self.manifest.get("files", {}).get(virtual_path)
        if not info:
            raise FileNotFoundError(virtual_path)
        file_id = bytes.fromhex(info["file_id"])
        output = bytearray()
        for index, block_hex in enumerate(info["chunks"]):
            output.extend(self.container._read_record(
                bytes.fromhex(block_hex), self.data_key, REC_FILE_CHUNK,
                extra=self.account_id + file_id + struct.pack("<I", index),
            ))
        data = bytes(output)
        if len(data) != int(info["size"]) or hashlib.sha256(data).hexdigest() != info["sha256"]:
            raise ValueError("Проверка целостности файла не пройдена.")
        return data

    def export_file(self, virtual_path: str, destination: str | os.PathLike) -> None:
        data = self.read_file(virtual_path)
        dest = Path(destination)
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.with_name(dest.name + ".inkvm-tmp")
        temp.write_bytes(data)
        os.replace(temp, dest)

    def delete_file(self, virtual_path: str) -> None:
        virtual_path = _safe_virtual_path(virtual_path)
        if virtual_path not in self.manifest.get("files", {}):
            raise FileNotFoundError(virtual_path)
        del self.manifest["files"][virtual_path]
        self.container._save_manifest(self)

    def write_file_bytes(self, virtual_path: str, data: bytes | bytearray | memoryview) -> None:
        """Store bytes directly in the encrypted profile without creating a host-side file."""
        target = _safe_virtual_path(virtual_path)
        payload = bytes(data)
        chunk_count = (len(payload) + CHUNK_SIZE - 1) // CHUNK_SIZE
        estimate = len(payload) + chunk_count * (REC.size + 16) + STORAGE_METADATA_RESERVE + 128 * 1024
        self.container.ensure_capacity(estimate)
        file_id = os.urandom(16)
        chunks: list[str] = []
        digest = hashlib.sha256(payload)
        for index, offset in enumerate(range(0, len(payload), CHUNK_SIZE)):
            block = payload[offset:offset + CHUNK_SIZE]
            block_id = self.container._append_record(
                REC_FILE_CHUNK, self.data_key, block,
                extra=self.account_id + file_id + struct.pack("<I", index),
            )
            chunks.append(block_id.hex())
        self.manifest.setdefault("files", {})[target] = {
            "file_id": file_id.hex(), "size": len(payload),
            "sha256": digest.hexdigest(), "chunks": chunks,
            "updated": int(time.time()),
        }
        folders = set(self.manifest.get("folders", []))
        folders.update(_parent_paths(target))
        self.manifest["folders"] = sorted(folders)
        self.container._save_manifest(self)

    def ensure_folders(self, paths: list[str] | tuple[str, ...]) -> None:
        """Ensure standard profile directories exist with one encrypted manifest commit."""
        folders = set(self.manifest.get("folders", []))
        for raw in paths:
            path = _safe_virtual_path(str(raw))
            parts = path.split("/")
            for index in range(1, len(parts) + 1):
                folders.add("/".join(parts[:index]))
        if folders != set(self.manifest.get("folders", [])):
            self.manifest["folders"] = sorted(folders)
            self.container._save_manifest(self)

    def move_item(self, old_path: str, new_path: str) -> None:
        """Move a file or complete folder subtree inside the encrypted guest profile."""
        old = _safe_virtual_path(old_path)
        new = _safe_virtual_path(new_path)
        if old == new:
            return
        files = self.manifest.setdefault("files", {})
        folders = set(self.manifest.get("folders", []))
        is_file = old in files
        is_folder = old in folders
        if not (is_file or is_folder):
            raise FileNotFoundError(old)
        if is_folder and (new == old or new.startswith(old + "/")):
            raise ValueError("Нельзя переместить папку внутрь самой себя.")
        source_files = {path: info for path, info in files.items()
                        if path == old or (is_folder and path.startswith(old + "/"))}
        source_folders = {path for path in folders
                          if path == old or (is_folder and path.startswith(old + "/"))}
        suffix_files = {new + path[len(old):]: info for path, info in source_files.items()}
        suffix_folders = {new + path[len(old):] for path in source_folders}
        occupied_files = {path.casefold() for path in files if path not in source_files}
        occupied_folders = {path.casefold() for path in folders if path not in source_folders}
        if any(path.casefold() in occupied_files or path.casefold() in occupied_folders
               for path in list(suffix_files) + list(suffix_folders)):
            raise FileExistsError(new)
        if any(path.casefold() == new.casefold() for path in suffix_files) and is_folder:
            raise FileExistsError(new)
        for path in source_files:
            files.pop(path, None)
        files.update(suffix_files)
        folders.difference_update(source_folders)
        folders.update(suffix_folders)
        folders.update(_parent_paths(new))
        self.manifest["folders"] = sorted(folders)
        self.container._save_manifest(self)

    def delete_item(self, virtual_path: str) -> None:
        """Delete a file or a folder and its descendants from the visible manifest."""
        path = _safe_virtual_path(virtual_path)
        files = self.manifest.setdefault("files", {})
        folders = set(self.manifest.get("folders", []))
        if path in files:
            del files[path]
        elif path in folders:
            for file_path in list(files):
                if file_path == path or file_path.startswith(path + "/"):
                    del files[file_path]
            folders = {item for item in folders
                       if item != path and not item.startswith(path + "/")}
        else:
            raise FileNotFoundError(path)
        self.manifest["folders"] = sorted(folders)
        self.container._save_manifest(self)

    def change_session_password(self, new_session_password: str) -> None:
        self.container.change_session_password(self, new_session_password)


def _parent_paths(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


class InkVMContainer:
    """Single-file encrypted VM container. Catalog and file data are append-only records."""
    def __init__(self, path: str | os.PathLike, protector: KeyProtector):
        self.path = Path(path)
        self.protector = protector
        self.container_id: bytes
        self.catalog_key: bytes
        self.catalog: dict
        self.generation: int
        self.catalog_record_offset: int
        self.catalog_record_length: int
        self._open()

    @classmethod
    def create(cls, path: str | os.PathLike, protector: KeyProtector | None = None) -> "InkVMContainer":
        protector = protector or DPAPIProtector()
        p = Path(path)
        if p.exists():
            raise FileExistsError(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        container_id = os.urandom(16)
        catalog_key = AESGCM.generate_key(bit_length=256)
        protected = protector.protect(catalog_key)
        if len(protected) > 1024:
            raise ValueError("Ключ защиты контейнера слишком велик.")
        with p.open("xb") as f:
            f.write(b"\x00" * HEADER_SIZE)
            f.seek(0)
            f.write(STATIC.pack(MAGIC, VERSION, container_id, len(protected)))
            f.write(protected)
            f.flush()
            os.fsync(f.fileno())
        obj = cls.__new__(cls)
        obj.path = p
        obj.protector = protector
        obj.container_id = container_id
        obj.catalog_key = catalog_key
        obj.catalog = {
            "accounts": [], "format": 1,
            "storage_limit_bytes": DEFAULT_STORAGE_LIMIT_GB * 1024 ** 3,
        }
        obj.generation = 0
        obj.catalog_record_offset = 0
        obj.catalog_record_length = 0
        obj._record_offsets = {}
        obj._record_offsets_loaded = True
        obj._create_system_account()
        obj._create_guest_account()
        obj._commit_catalog()
        return obj

    def _open(self) -> None:
        with self.path.open("rb") as f:
            header = f.read(HEADER_SIZE)
        if len(header) != HEADER_SIZE:
            raise ValueError("Файл контейнера повреждён или слишком короткий.")
        magic, version, self.container_id, prot_len = STATIC.unpack_from(header, 0)
        if magic != MAGIC or version != VERSION or not (1 <= prot_len <= 1024):
            raise ValueError("Это не поддерживаемый контейнер Project AI VM.")
        protected = header[STATIC.size:STATIC.size + prot_len]
        self.catalog_key = self.protector.unprotect(protected)
        if len(self.catalog_key) != 32:
            raise ValueError("Не удалось открыть ключ контейнера.")
        valid = []
        for offset in SLOT_OFFSETS:
            raw = header[offset:offset + SLOT.size]
            if len(raw) != SLOT.size:
                continue
            slot_magic, generation, rec_offset, rec_len, checksum = SLOT.unpack(raw)
            base = struct.pack("<8sQQQ", slot_magic, generation, rec_offset, rec_len)
            expected = hashlib.sha256(self.container_id + base).digest()
            if slot_magic == SLOT_MAGIC and checksum == expected and rec_offset >= HEADER_SIZE and rec_len > REC.size:
                valid.append((generation, rec_offset, rec_len))
        if not valid:
            raise ValueError("В контейнере нет корректного каталога или он повреждён.")
        self.generation, self.catalog_record_offset, self.catalog_record_length = max(valid, key=lambda x: x[0])
        payload = self._read_record_at(self.catalog_record_offset, self.catalog_record_length,
                                       self.catalog_key, REC_CATALOG, extra=b"catalog")
        if len(payload) > MAX_CATALOG_SIZE:
            raise ValueError("Каталог превышает допустимый размер.")
        self.catalog = json.loads(payload.decode("utf-8"))
        self._record_offsets = {}
        self._record_offsets_loaded = False
        if self.catalog.get("format") != 1 or not isinstance(self.catalog.get("accounts"), list):
            raise ValueError("Каталог контейнера имеет неверный формат.")
        storage_limit = self.catalog.get("storage_limit_bytes")
        if not isinstance(storage_limit, int) or storage_limit < MIN_STORAGE_LIMIT_GB * 1024 ** 3:
            # Existing prototype containers receive a conservative default.
            self.catalog["storage_limit_bytes"] = DEFAULT_STORAGE_LIMIT_GB * 1024 ** 3
            self._commit_catalog()
        elif storage_limit > MAX_STORAGE_LIMIT_GB * 1024 ** 3:
            raise ValueError("Лимит виртуального диска в контейнере некорректен.")
        self._ensure_guest_account()

    @property
    def storage_limit_bytes(self) -> int:
        return int(self.catalog.get("storage_limit_bytes", DEFAULT_STORAGE_LIMIT_GB * 1024 ** 3))

    @property
    def storage_used_bytes(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def storage_info(self) -> dict:
        used = self.storage_used_bytes
        limit = self.storage_limit_bytes
        return {
            "used_bytes": used,
            "limit_bytes": limit,
            "used_gb": used / (1024 ** 3),
            "limit_gb": limit / (1024 ** 3),
            "free_bytes": max(0, limit - used),
        }

    def ensure_capacity(self, additional_bytes: int) -> None:
        if not isinstance(additional_bytes, int) or additional_bytes < 0:
            raise ValueError("Некорректный объём записи на виртуальный диск.")
        if self.storage_used_bytes + additional_bytes > self.storage_limit_bytes:
            available = max(0, self.storage_limit_bytes - self.storage_used_bytes)
            raise StorageQuotaExceeded(
                f"Недостаточно места в виртуальном диске .inkvm. Свободно {available / (1024 ** 3):.2f} ГБ. "
                "Увеличь лимит диска или удали ненужные файлы."
            )

    def set_storage_limit_gb(self, limit_gb: int) -> None:
        if (not isinstance(limit_gb, int) or isinstance(limit_gb, bool) or
                not MIN_STORAGE_LIMIT_GB <= limit_gb <= MAX_STORAGE_LIMIT_GB):
            raise ValueError(
                f"Укажи целое число от {MIN_STORAGE_LIMIT_GB} до {MAX_STORAGE_LIMIT_GB} ГБ."
            )
        limit_bytes = limit_gb * 1024 ** 3
        if limit_bytes == self.storage_limit_bytes:
            return
        minimum_safe = self.storage_used_bytes + STORAGE_METADATA_RESERVE
        if limit_bytes < minimum_safe:
            raise StorageQuotaExceeded(
                f"В контейнере уже занято {self.storage_used_bytes / (1024 ** 3):.2f} ГБ. "
                "Новый лимит должен быть больше текущего размера с запасом для служебного каталога."
            )
        self.catalog["storage_limit_bytes"] = limit_bytes
        self._commit_catalog()

    def _create_system_account(self) -> None:
        account_id = os.urandom(16)
        data_key = AESGCM.generate_key(bit_length=256)
        wrapped = self._wrap_key(self.catalog_key, data_key, self.container_id + account_id + b"AI-profile-key")
        verified = self._unwrap_key(self.catalog_key, wrapped, self.container_id + account_id + b"AI-profile-key")
        if not secrets.compare_digest(verified, data_key):
            raise RuntimeError("Не удалось проверить ключ системного профиля.")
        manifest = {"files": {}, "folders": [], "format": 1}
        manifest_id = self._append_record(REC_MANIFEST, data_key,
                                          json.dumps(manifest, separators=(",", ":")).encode(),
                                          extra=account_id + b"manifest")
        self.catalog["accounts"].append({
            "id": account_id.hex(), "name": "AI", "kind": "system",
            "key_mode": "catalog", "wrapped_key": _b64(wrapped), "manifest": manifest_id.hex()
        })

    def _create_guest_account(self) -> dict:
        """Create the permanent passwordless Guest profile, wrapped by the local vault key."""
        account_id = os.urandom(16)
        data_key = AESGCM.generate_key(bit_length=256)
        aad = self.container_id + account_id + b"Guest-profile-key/v1"
        wrapped = self._wrap_key(self.catalog_key, data_key, aad)
        verified = self._unwrap_key(self.catalog_key, wrapped, aad)
        if not secrets.compare_digest(verified, data_key):
            raise RuntimeError("Не удалось проверить ключ гостевого профиля.")
        manifest = {
            "files": {},
            "folders": ["Desktop", "Documents", "Downloads", "Music", "Pictures", "Videos"],
            "format": 1,
        }
        manifest_id = self._append_record(
            REC_MANIFEST, data_key,
            json.dumps(manifest, separators=(",", ":")).encode(),
            extra=account_id + b"manifest",
        )
        account = {
            "id": account_id.hex(), "name": "Guest", "kind": "guest",
            "key_mode": "catalog", "wrapped_key": _b64(wrapped),
            "manifest": manifest_id.hex(), "guest_profile_version": 1,
        }
        self.catalog["accounts"].append(account)
        return account

    def _ensure_guest_account(self) -> None:
        """Repair the built-in Guest entry if missing or invalid without touching user data."""
        changed = False
        guests = [a for a in self.catalog.get("accounts", []) if a.get("kind") == "guest"]
        valid_guest = None
        for candidate in guests:
            try:
                account_id = bytes.fromhex(candidate["id"])
                data_key = self._unwrap_key(
                    self.catalog_key, _unb64(candidate["wrapped_key"]),
                    self.container_id + account_id + b"Guest-profile-key/v1",
                )
                manifest_bytes = self._read_record(
                    bytes.fromhex(candidate["manifest"]), data_key, REC_MANIFEST,
                    extra=account_id + b"manifest",
                )
                manifest = json.loads(manifest_bytes.decode("utf-8"))
                if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
                    raise ValueError("Guest manifest invalid")
                valid_guest = candidate
                break
            except (InvalidTag, KeyError, ValueError, UnicodeError, TypeError):
                continue
        # Preserve corrupt/duplicate metadata in the encrypted catalog archive.
        archived = self.catalog.setdefault("archived_system_accounts", [])
        for candidate in guests:
            if candidate is valid_guest:
                continue
            archived.append({**candidate, "archive_reason": "guest-repair"})
            self.catalog["accounts"].remove(candidate)
            changed = True
        # Reserve Guest globally without destroying the profile of an older
        # user who happened to choose that name in a pre-Guest release.
        for account in self.catalog.get("accounts", []):
            if account.get("kind") == "user" and str(account.get("name", "")).casefold() == "guest":
                account["name"] = "Guest (старый аккаунт)"
                changed = True
        if valid_guest is None:
            valid_guest = self._create_guest_account()
            changed = True
        elif valid_guest.get("name") != "Guest":
            valid_guest["name"] = "Guest"
            changed = True
        # Keep Guest first among interactive accounts; system AI remains internal.
        ordered = sorted(
            self.catalog["accounts"],
            key=lambda a: (0 if a.get("kind") == "system" else 1 if a.get("kind") == "guest" else 2,
                           str(a.get("name", "")).casefold()),
        )
        if ordered != self.catalog["accounts"]:
            self.catalog["accounts"] = ordered
            changed = True
        if changed:
            self._commit_catalog()

    @staticmethod
    def _wrap_key(kek: bytes, data_key: bytes, aad: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(kek).encrypt(nonce, data_key, aad)

    @staticmethod
    def _unwrap_key(kek: bytes, wrapped: bytes, aad: bytes) -> bytes:
        if len(wrapped) != 60:
            raise ValueError("Повреждённая запись ключа аккаунта.")
        return AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], aad)

    def accounts(self, include_system: bool = True) -> list[dict]:
        entries = [a for a in self.catalog["accounts"] if a.get("kind") != "guest-backup"]
        if not include_system:
            entries = [a for a in entries if a.get("kind") not in {"system", "guest"}]
        return [dict(a) for a in entries]

    def add_account(self, name: str, password: str, session_password: str) -> str:
        if password == session_password:
            raise ValueError("Пароль и пароль сессии должны отличаться.")
        clean = " ".join(name.strip().split())
        if not clean or len(clean) > 48:
            raise ValueError("Имя должно содержать от 1 до 48 символов.")
        if clean.casefold() == "ai":
            raise ValueError("Имя AI зарезервировано для системной учётной записи.")
        if clean.casefold() == "guest":
            raise ValueError("Имя Guest зарезервировано для постоянной гостевой учётной записи.")
        if any(a["name"].casefold() == clean.casefold() for a in self.catalog["accounts"]):
            raise ValueError("Учётная запись с таким именем уже существует.")
        account_id = os.urandom(16)
        password_salt = os.urandom(16)
        session_salt = os.urandom(16)
        password_factor = _derive_password_factor(password, password_salt)
        session_factor = _derive_session_factor(session_password, session_salt)
        wrapping_key = _combine_credential_factors(
            password_factor, session_factor, password_salt, session_salt)
        data_key = AESGCM.generate_key(bit_length=256)
        wrapped_key = self._wrap_key(
            wrapping_key, data_key, self.container_id + account_id + b"user-profile-key/v4")
        verified_data_key = self._unwrap_key(
            wrapping_key, wrapped_key, self.container_id + account_id + b"user-profile-key/v4")
        if not secrets.compare_digest(verified_data_key, data_key):
            raise RuntimeError("Не удалось проверить новый ключ профиля.")
        manifest = {"files": {}, "folders": [], "format": 1}
        manifest_id = self._append_record(REC_MANIFEST, data_key,
                                          json.dumps(manifest, separators=(",", ":")).encode(),
                                          extra=account_id + b"manifest")
        self.catalog["accounts"].append({
            "id": account_id.hex(), "name": clean, "kind": "user",
            "credential_version": 5, "key_mode": "combined-password+session",
            "kdf_params": {
                "algorithm": "argon2id", "time_cost": ARGON_TIME,
                "memory_kib": ARGON_MEMORY_KIB, "parallelism": ARGON_PARALLELISM,
            },
            "password_salt": _b64(password_salt),
            "session_salt": _b64(session_salt),
            "wrapped_key": _b64(wrapped_key),
            "manifest": manifest_id.hex()
        })
        self._commit_catalog()
        return account_id.hex()

    def _upgrade_account_to_v5(self, account: dict, account_id: bytes, data_key: bytes,
                               password: str, session_password: str) -> None:
        """Normalize legacy credentials to the two-password format without a recovery bypass."""
        password_salt = os.urandom(16)
        session_salt = os.urandom(16)
        password_factor = _derive_password_factor(password, password_salt)
        session_factor = _derive_session_factor(session_password, session_salt)
        wrapping_key = _combine_credential_factors(
            password_factor, session_factor, password_salt, session_salt, version=4)
        wrapped = self._wrap_key(
            wrapping_key, data_key, self.container_id + account_id + b"user-profile-key/v4")
        verified = self._unwrap_key(
            wrapping_key, wrapped, self.container_id + account_id + b"user-profile-key/v4")
        if not secrets.compare_digest(verified, data_key):
            raise RuntimeError("Не удалось проверить новую запись ключа аккаунта.")
        account["password_salt"] = _b64(password_salt)
        account["session_salt"] = _b64(session_salt)
        account["wrapped_key"] = _b64(wrapped)
        account["credential_version"] = 5
        account["key_mode"] = "combined-password+session"
        account["kdf_params"] = {
            "algorithm": "argon2id", "time_cost": ARGON_TIME,
            "memory_kib": ARGON_MEMORY_KIB, "parallelism": ARGON_PARALLELISM,
        }
        for legacy_field in (
            "salt", "password_wrapped_key", "session_wrapped_key",
            "recovery_salt", "recovery_wrapped_key",
        ):
            account.pop(legacy_field, None)
        self._commit_catalog()

    def _check_login_delay(self, account: dict) -> None:
        until = int(account.get("login_locked_until", 0) or 0)
        if time.time() < until:
            raise PermissionError(LOGIN_FAILURE_MESSAGE)

    def _record_login_failure(self, account: dict) -> None:
        failures = min(32, int(account.get("login_failures", 0) or 0) + 1)
        # Local online throttle only. The KDF is the primary defence against
        # offline guesses; an attacker with a copied container can roll back
        # this application-level counter, so it is never described as a hard lock.
        delay = 0 if failures <= 1 else min(60, 2 ** (failures - 2))
        account["login_failures"] = failures
        account["login_locked_until"] = int(time.time() + delay)
        self._commit_catalog()

    def _clear_login_failures(self, account: dict) -> None:
        if "login_failures" in account or "login_locked_until" in account:
            account.pop("login_failures", None)
            account.pop("login_locked_until", None)
            self._commit_catalog()

    def rename_account(self, account_id_hex: str, new_name: str) -> None:
        clean = " ".join(new_name.strip().split())
        if not clean or len(clean) > 48:
            raise ValueError("Имя должно содержать от 1 до 48 символов.")
        account = self._find_account(account_id_hex)
        if account["kind"] in {"system", "guest"}:
            raise ValueError("Системные учётные записи AI и Guest переименовать нельзя.")
        if clean.casefold() in {"ai", "guest"} or any(a["id"] != account_id_hex and a["name"].casefold() == clean.casefold() for a in self.catalog["accounts"]):
            raise ValueError("Это имя уже занято или зарезервировано.")
        account["name"] = clean
        self._commit_catalog()

    def delete_account(self, account_id_hex: str) -> None:
        account = self._find_account(account_id_hex)
        if account["kind"] in {"system", "guest"}:
            raise ValueError("Системные учётные записи AI и Guest удалить нельзя.")
        self.catalog["accounts"] = [a for a in self.catalog["accounts"] if a["id"] != account_id_hex]
        self._commit_catalog()

    def _find_account(self, account_id_hex: str) -> dict:
        for a in self.catalog["accounts"]:
            if a["id"] == account_id_hex:
                return a
        raise KeyError("Учётная запись не найдена.")

    def login_guest(self) -> AccountSession:
        """Open the protected built-in Guest profile without asking for credentials."""
        self._ensure_guest_account()
        account = next(a for a in self.catalog["accounts"] if a.get("kind") == "guest")
        account_id = bytes.fromhex(account["id"])
        data_key = self._unwrap_key(
            self.catalog_key, _unb64(account["wrapped_key"]),
            self.container_id + account_id + b"Guest-profile-key/v1",
        )
        manifest_bytes = self._read_record(
            bytes.fromhex(account["manifest"]), data_key, REC_MANIFEST,
            extra=account_id + b"manifest",
        )
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        return AccountSession(self, account_id, "Guest", data_key, manifest, is_guest=True)

    def login(self, account_id_hex: str, password: str, session_password: str) -> AccountSession:
        account = self._find_account(account_id_hex)
        if account["kind"] == "system":
            raise PermissionError("AI — служебная учётная запись. Её открывает только служба Project AI.")
        if account["kind"] == "guest":
            raise PermissionError("Guest не требует пароля. Используй вход без пароля.")
        self._check_login_delay(account)
        account_id = bytes.fromhex(account_id_hex)
        credential_version = int(account.get("credential_version", 1))
        try:
            if credential_version >= 4:
                params = account.get("kdf_params", {})
                if params.get("algorithm", "argon2id") != "argon2id":
                    raise ValueError("unsupported KDF")
                time_cost = int(params.get("time_cost", ARGON_TIME))
                memory_kib = int(params.get("memory_kib", ARGON_MEMORY_KIB))
                parallelism = int(params.get("parallelism", ARGON_PARALLELISM))
                if not (1 <= time_cost <= 10 and 32 * 1024 <= memory_kib <= 1024 * 1024 and 1 <= parallelism <= 16):
                    raise ValueError("invalid KDF parameters")
                password_salt = _unb64(account["password_salt"])
                session_salt = _unb64(account["session_salt"])
                password_factor = _derive_factor_key(password, password_salt, b"password", parallelism=parallelism, version=4)
                session_factor = _derive_factor_key(session_password, session_salt, b"session", parallelism=parallelism, version=4)
                wrapping_key = _combine_credential_factors(
                    password_factor, session_factor, password_salt, session_salt, version=4)
                data_key = self._unwrap_key(
                    wrapping_key, _unb64(account["wrapped_key"]),
                    self.container_id + account_id + b"user-profile-key/v4")
            elif credential_version == 3:
                # Exact legacy derivation for existing pre-release accounts, then upgrade.
                password_salt = _unb64(account["password_salt"])
                session_salt = _unb64(account["session_salt"])
                password_factor = _derive_password_factor_v3(password, password_salt)
                session_factor = _derive_session_factor_v3(session_password, session_salt)
                wrapping_key = _combine_credential_factors(
                    password_factor, session_factor, password_salt, session_salt, version=3)
                data_key = self._unwrap_key(
                    wrapping_key, _unb64(account["wrapped_key"]),
                    self.container_id + account_id + b"user-profile-key/v3")
                manifest_bytes = self._read_record(bytes.fromhex(account["manifest"]), data_key, REC_MANIFEST,
                                                   extra=account_id + b"manifest")
                json.loads(manifest_bytes.decode("utf-8"))
                self._upgrade_account_to_v5(account, account_id, data_key, password, session_password)
                password_salt = _unb64(account["password_salt"])
                params = account["kdf_params"]
                password_factor = _derive_factor_key(password, password_salt, b"password",
                                                     parallelism=int(params["parallelism"]), version=4)
            elif credential_version == 2:
                # Upgrade the intermediate pre-release format that stored two independent wraps.
                password_salt = _unb64(account["password_salt"])
                session_salt = _unb64(account["session_salt"])
                password_factor = _derive_password_factor_v3(password, password_salt)
                session_factor = _derive_session_factor_v3(session_password, session_salt)
                old_password_key = self._unwrap_key(
                    password_factor, _unb64(account["password_wrapped_key"]),
                    self.container_id + account_id + b"user-profile-key/password")
                old_session_key = self._unwrap_key(
                    session_factor, _unb64(account["session_wrapped_key"]),
                    self.container_id + account_id + b"user-profile-key/session")
                if not __import__("hmac").compare_digest(old_password_key, old_session_key):
                    raise InvalidTag
                data_key = old_password_key
                self._upgrade_account_to_v5(account, account_id, data_key, password, session_password)
                params = account["kdf_params"]
                password_salt = _unb64(account["password_salt"])
                password_factor = _derive_factor_key(password, password_salt, b"password",
                                                     parallelism=int(params["parallelism"]), version=4)
            else:
                # Original password-only prototype: migrate after the original credential succeeds.
                legacy_salt = _unb64(account["salt"])
                legacy_kek = _derive_password_key(password, legacy_salt)
                data_key = self._unwrap_key(
                    legacy_kek, _unb64(account["wrapped_key"]),
                    self.container_id + account_id + b"user-profile-key")
                self._upgrade_account_to_v5(account, account_id, data_key, password, session_password)
                params = account["kdf_params"]
                password_salt = _unb64(account["password_salt"])
                password_factor = _derive_factor_key(password, password_salt, b"password",
                                                     parallelism=int(params["parallelism"]), version=4)

            manifest_bytes = self._read_record(bytes.fromhex(account["manifest"]), data_key, REC_MANIFEST,
                                               extra=account_id + b"manifest")
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            # Older releases stored an alternate Recovery Key wrapper. The normal
            # password pair has already authenticated the DEK, so discard that
            # alternate unlock path on successful login.
            changed = int(account.get("credential_version", 1)) < 5
            for legacy_field in ("recovery_salt", "recovery_wrapped_key"):
                if legacy_field in account:
                    account.pop(legacy_field, None)
                    changed = True
            if changed:
                account["credential_version"] = 5
                self._commit_catalog()
            self._clear_login_failures(account)
        except (InvalidTag, KeyError, ValueError, UnicodeError, TypeError) as exc:
            self._record_login_failure(account)
            raise PermissionError(LOGIN_FAILURE_MESSAGE) from exc
        return AccountSession(self, account_id, account["name"], data_key, manifest, password_factor)

    def change_session_password(self, session: AccountSession, new_session_password: str) -> None:
        if session.is_system or session.is_guest:
            raise PermissionError("У системных профилей AI и Guest нет пользовательского пароля сессии.")
        if session.password_factor is None:
            raise PermissionError("Не найден временный ключ основной учётной записи; войди повторно.")
        account = self._find_account(session.account_id.hex())
        password_salt = _unb64(account["password_salt"])
        session_salt = os.urandom(16)
        if len(new_session_password) < 8:
            raise ValueError("Пароль сессии должен содержать не менее 8 символов.")
        params = account.get("kdf_params", {})
        parallelism = int(params.get("parallelism", ARGON_PARALLELISM))
        candidate_password_factor = _derive_factor_key(
            new_session_password, password_salt, b"password", parallelism=parallelism, version=4)
        if __import__("hmac").compare_digest(candidate_password_factor, session.password_factor):
            raise ValueError("Пароль сессии должен отличаться от основного пароля.")
        session_factor = _derive_factor_key(
            new_session_password, session_salt, b"session", parallelism=parallelism, version=4)
        wrapping_key = _combine_credential_factors(
            session.password_factor, session_factor, password_salt, session_salt, version=4)
        wrapped_key = self._wrap_key(
            wrapping_key, session.data_key,
            self.container_id + session.account_id + b"user-profile-key/v4")
        verified = self._unwrap_key(
            wrapping_key, wrapped_key,
            self.container_id + session.account_id + b"user-profile-key/v4")
        if not secrets.compare_digest(verified, session.data_key):
            raise RuntimeError("Не удалось проверить новый ключ входа.")
        account["session_salt"] = _b64(session_salt)
        account["wrapped_key"] = _b64(wrapped_key)
        account["credential_version"] = 5
        account["key_mode"] = "combined-password+session"
        account["kdf_params"] = {
            "algorithm": "argon2id", "time_cost": ARGON_TIME,
            "memory_kib": ARGON_MEMORY_KIB, "parallelism": parallelism,
        }
        for legacy_field in ("password_wrapped_key", "session_wrapped_key", "recovery_salt", "recovery_wrapped_key"):
            account.pop(legacy_field, None)
        self._commit_catalog()

    def login_ai_for_service(self) -> AccountSession:
        """Internal API for the trusted Project AI service; deliberately not used by login UI."""
        account = next(a for a in self.catalog["accounts"] if a["kind"] == "system")
        account_id = bytes.fromhex(account["id"])
        data_key = self._unwrap_key(self.catalog_key, _unb64(account["wrapped_key"]),
                                    self.container_id + account_id + b"AI-profile-key")
        manifest = self._read_record(bytes.fromhex(account["manifest"]), data_key, REC_MANIFEST,
                                     extra=account_id + b"manifest")
        return AccountSession(self, account_id, "AI", data_key, json.loads(manifest.decode("utf-8")), is_system=True)

    def _save_manifest(self, session: AccountSession) -> None:
        payload = json.dumps(session.manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        new_ref = self._append_record(REC_MANIFEST, session.data_key, payload,
                                      extra=session.account_id + b"manifest")
        account = self._find_account(session.account_id.hex())
        account["manifest"] = new_ref.hex()
        self._commit_catalog()

    def _append_record(self, record_type: int, key: bytes, plaintext: bytes, extra: bytes = b"") -> bytes:
        if len(plaintext) > MAX_RECORD_SIZE:
            raise ValueError("Слишком большой блок данных.")
        record_bytes = REC.size + len(plaintext) + 16
        reserve = 0 if record_type == REC_CATALOG else STORAGE_METADATA_RESERVE
        if self.storage_used_bytes + record_bytes + reserve > self.storage_limit_bytes:
            available = max(0, self.storage_limit_bytes - self.storage_used_bytes - reserve)
            raise StorageQuotaExceeded(
                f"Виртуальный диск заполнен. Доступно для новых данных примерно "
                f"{available / (1024 ** 3):.2f} ГБ. Увеличь лимит диска или удали ненужные файлы."
            )
        record_id = os.urandom(16)
        nonce = os.urandom(12)
        aad = _aad(self.container_id, record_id, record_type, extra)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
        head = REC.pack(REC_MAGIC, record_id, record_type, len(ciphertext), nonce)
        with self.path.open("ab") as f:
            offset = f.tell()
            f.write(head)
            f.write(ciphertext)
            f.flush()
            os.fsync(f.fileno())
        # offset is tracked in the private lookup table in the in-memory/catalog record map.
        self._record_offsets[record_id.hex()] = (offset, len(head) + len(ciphertext))
        return record_id

    def _ensure_record_offsets(self):
        if not getattr(self, "_record_offsets_loaded", False):
            self._record_offsets = {}
            with self.path.open("rb") as f:
                f.seek(HEADER_SIZE)
                while True:
                    offset = f.tell()
                    head = f.read(REC.size)
                    if not head:
                        break
                    if len(head) != REC.size:
                        break
                    magic, rec_id, _typ, length, _nonce = REC.unpack(head)
                    if magic != REC_MAGIC or length > MAX_RECORD_SIZE + 16:
                        raise ValueError("Повреждённая запись в контейнере.")
                    self._record_offsets[rec_id.hex()] = (offset, REC.size + length)
                    f.seek(length, os.SEEK_CUR)
            self._record_offsets_loaded = True

    def _read_record(self, record_id: bytes, key: bytes, expected_type: int, extra: bytes = b"") -> bytes:
        self._ensure_record_offsets()
        try:
            offset, length = self._record_offsets[record_id.hex()]
        except KeyError as exc:
            raise ValueError("Блок данных не найден в контейнере.") from exc
        return self._read_record_at(offset, length, key, expected_type, extra)

    def _read_record_at(self, offset: int, total_length: int, key: bytes, expected_type: int, extra: bytes = b"") -> bytes:
        with self.path.open("rb") as f:
            f.seek(offset)
            head = f.read(REC.size)
            if len(head) != REC.size:
                raise ValueError("Повреждён заголовок блока.")
            magic, record_id, record_type, cipher_len, nonce = REC.unpack(head)
            if magic != REC_MAGIC or record_type != expected_type or cipher_len + REC.size != total_length or cipher_len > MAX_RECORD_SIZE + 16:
                raise ValueError("Неверный тип или длина блока.")
            ciphertext = f.read(cipher_len)
        return AESGCM(key).decrypt(nonce, ciphertext, _aad(self.container_id, record_id, record_type, extra))

    def _commit_catalog(self) -> None:
        self.generation += 1
        payload = json.dumps(self.catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_CATALOG_SIZE:
            raise ValueError("Каталог слишком большой.")
        record_id = self._append_record(REC_CATALOG, self.catalog_key, payload, extra=b"catalog")
        self._ensure_record_offsets()
        offset, length = self._record_offsets[record_id.hex()]
        base = struct.pack("<8sQQQ", SLOT_MAGIC, self.generation, offset, length)
        checksum = hashlib.sha256(self.container_id + base).digest()
        packed = SLOT.pack(SLOT_MAGIC, self.generation, offset, length, checksum)
        slot_index = self.generation % 2
        with self.path.open("r+b") as f:
            f.seek(SLOT_OFFSETS[slot_index])
            f.write(packed)
            f.flush()
            os.fsync(f.fileno())
        self.catalog_record_offset = offset
        self.catalog_record_length = length

    def info(self) -> dict:
        stat = self.path.stat()
        return {"path": str(self.path), "size": stat.st_size, "generation": self.generation,
                "accounts": len(self.catalog.get("accounts", [])), "format": VERSION}
