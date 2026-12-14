from __future__ import annotations

"""QEMU-backed isolated Linux guest for Project AI.

The VM is deliberately separated from the Windows host. It is not a security
proof against QEMU/guest vulnerabilities, but it does not expose host drives,
clipboard, shared folders, or host administrator credentials by default.
"""

import json
import csv
import io
import os
import shlex
import shutil
import socket
import stat
import subprocess
import threading
import time
import uuid
import hashlib
import struct
import urllib.request
import traceback
import platform
import sys
import re
from functools import wraps
from pathlib import Path
from typing import Any


class VMError(RuntimeError):
    pass


def _qemu_boot_arguments(boot_mode: str, boot_from_iso: bool) -> list[str]:
    """Return a valid QEMU -boot pair for the selected VM mode.

    Automatic mode always boots the managed Ubuntu cloud disk. Manual mode
    prefers the CD-ROM only when the user explicitly enabled ISO boot.
    QEMU expects a contiguous order string ("dc"), not comma separators.
    """
    if str(boot_mode).lower() == "manual" and bool(boot_from_iso):
        return ["-boot", "order=dc"]
    return ["-boot", "order=c"]


class VMDiagnosticLog:
    """Rotating, structured diagnostics for one VM startup/runtime attempt."""

    def __init__(self, directory: Path, keep_history: int = 10):
        self.directory = Path(directory)
        self.history_dir = self.directory / "History"
        self.latest_path = self.directory / "latest.log"
        self.keep_history = max(1, int(keep_history))
        self._lock = threading.RLock()
        self._active = False
        self._session_id = ""

    def begin(self, reason: str, context: dict[str, Any] | None = None) -> Path:
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.history_dir.mkdir(parents=True, exist_ok=True)
            if self.latest_path.is_file() and self.latest_path.stat().st_size:
                stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
                archived = self.history_dir / f"vm_diagnostic_{stamp}.log"
                suffix = 1
                while archived.exists():
                    archived = self.history_dir / f"vm_diagnostic_{stamp}_{suffix}.log"
                    suffix += 1
                shutil.copy2(self.latest_path, archived)
                self._prune_history()
            self._session_id = uuid.uuid4().hex[:12]
            self._active = True
            with self.latest_path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write("PROJECT AI — VIRTUAL PC DIAGNOSTIC LOG\n")
                handle.write(f"Session: {self._session_id}\n")
                handle.write(f"Started: {time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime())}\n")
                handle.write("Format: UTF-8 JSON Lines; each following line is one event.\n")
                handle.write("Secrets/passwords/private keys are not intentionally recorded.\n\n")
                handle.flush()
            self.write("INFO", "session.begin", {"reason": reason, **(context or {})})
            return self.latest_path

    def _prune_history(self) -> None:
        try:
            files = sorted(self.history_dir.glob("vm_diagnostic_*.log"), key=lambda item: item.stat().st_mtime, reverse=True)
            for old in files[self.keep_history:]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _json_default(value: Any) -> str:
        if isinstance(value, Path):
            return str(value)
        return repr(value)

    @staticmethod
    def _sanitize(value: Any, key: str = "") -> Any:
        """Redact secret-like fields and common credential strings before persistence."""
        secret_key = re.compile(r"(?i)(password|passwd|passphrase|secret|api[_-]?key|access[_-]?key|refresh[_-]?token|auth[_-]?token|private[_-]?key|authorization|cookie|credential)")
        if key and secret_key.search(key):
            return "[REDACTED]"
        if isinstance(value, dict):
            return {str(k): VMDiagnosticLog._sanitize(v, str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [VMDiagnosticLog._sanitize(item) for item in value]
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, str):
            text = value
            text = re.sub(
                r"""(?i)\b(password|passwd|passphrase|token|secret|api[_-]?key|access[_-]?key|client[_-]?secret)\b(\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
                r"\1\2[REDACTED]", text,
            )
            text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", text)
            text = re.sub(r"(?im)(^\s*authorization\s*:\s*)[^\r\n]+", r"\1[REDACTED]", text)
            text = re.sub(r"(?im)(^\s*cookie\s*:\s*)[^\r\n]+", r"\1[REDACTED]", text)
            text = re.sub(
                r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
                "[REDACTED PRIVATE KEY]", text, flags=re.DOTALL,
            )
            return text
        return value

    def write(self, level: str, event: str, details: dict[str, Any] | None = None, *, flush: bool = False) -> None:
        if not self._active:
            return
        payload = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + f".{int((time.time() % 1) * 1000):03d}",
            "session": self._session_id,
            "level": str(level).upper(),
            "event": str(event),
            "details": self._sanitize(details or {}),
        }
        line = json.dumps(payload, ensure_ascii=False, default=self._json_default, separators=(",", ":"))
        try:
            with self._lock:
                self.directory.mkdir(parents=True, exist_ok=True)
                with self.latest_path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    if flush:
                        os.fsync(handle.fileno())
        except OSError:
            # Diagnostics must never prevent the VM or UI from functioning.
            pass

    def exception(self, stage: str, exc: BaseException, details: dict[str, Any] | None = None) -> None:
        info = {
            "exception_type": type(exc).__name__,
            "message": str(exc),
            "traceback": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-24000:],
        }
        if details:
            info.update(details)
        self.write("ERROR", f"exception.{stage}", info, flush=True)

    def attach_tail(self, label: str, path: Path, max_bytes: int = 24000) -> None:
        path = Path(path)
        try:
            if not path.is_file():
                self.write("INFO", "external_log.missing", {"label": label, "path": str(path)})
                return
            size = path.stat().st_size
            with path.open("rb") as handle:
                if size > max_bytes:
                    handle.seek(-max_bytes, os.SEEK_END)
                raw = handle.read(max_bytes)
            text = raw.decode("utf-8", errors="replace")
            self.write("INFO", "external_log.tail", {
                "label": label, "path": str(path), "size_bytes": size,
                "truncated_from_start": size > max_bytes, "tail": text[-max_bytes:],
            }, flush=True)
        except Exception as exc:
            self.exception(f"read_external_log_{label}", exc, {"path": str(path)})


def _trace_vm_method(*, log_start: bool = True, log_success: bool = True):
    """Log selected VM method boundaries without serializing possibly sensitive arguments."""
    def decorate(function):
        @wraps(function)
        def wrapped(self, *args, **kwargs):
            diag = getattr(self, "diagnostics", None)
            stage = function.__name__
            started = time.monotonic()
            if diag and log_start:
                diag.write("INFO", f"method.begin.{stage}", {
                    "positional_argument_count": len(args),
                    "keyword_names": sorted(str(key) for key in kwargs.keys()),
                })
            try:
                result = function(self, *args, **kwargs)
            except BaseException as exc:
                if diag:
                    diag.exception(stage, exc)
                    if stage in {"start", "wait_for_guest_ready", "prepare", "ensure_qemu_ready"}:
                        try:
                            self.collect_diagnostic_artifacts(f"failure in {stage}")
                        except Exception as collect_exc:
                            diag.exception(f"artifact_collection_after_{stage}", collect_exc)
                raise
            else:
                if diag and log_success:
                    diag.write("INFO", f"method.end.{stage}", {
                        "duration_seconds": round(time.monotonic() - started, 3),
                        "result_type": type(result).__name__,
                    })
                return result
        return wrapped
    return decorate


def _project_ai_home() -> Path:
    r"""Return the fixed per-user data root: %LOCALAPPDATA%\ProjectAI."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return (Path(local_app_data).expanduser().resolve() / "ProjectAI")
    if os.name == "nt":
        raise VMError("Windows не предоставила LOCALAPPDATA; каталог данных Project AI определить невозможно.")
    return (Path.home() / ".local" / "share" / "ProjectAI").resolve()


class QMPClient:
    def __init__(self, host: str, port: int, timeout: float = 1.5):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.reader = self.sock.makefile("r", encoding="utf-8", newline="\n")
        self.writer = self.sock.makefile("w", encoding="utf-8", newline="\n")
        self.lock = threading.Lock()
        self.counter = 0
        greeting = self._read_object()
        if "QMP" not in greeting:
            self.close()
            raise VMError("QEMU не прислал приветствие QMP.")
        self.execute("qmp_capabilities")

    def _read_object(self) -> dict[str, Any]:
        while True:
            line = self.reader.readline()
            if not line:
                raise VMError("Соединение с монитором QEMU закрыто.")
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value

    def execute(self, command: str, arguments: dict | None = None) -> Any:
        with self.lock:
            self.counter += 1
            request_id = self.counter
            payload: dict[str, Any] = {"execute": command, "id": request_id}
            if arguments is not None:
                payload["arguments"] = arguments
            self.writer.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.writer.flush()
            while True:
                response = self._read_object()
                if response.get("id") != request_id:
                    continue
                if "error" in response:
                    error = response["error"]
                    raise VMError(str(error.get("desc", error)))
                return response.get("return")

    def close(self) -> None:
        try:
            self.reader.close()
        except Exception:
            pass
        try:
            self.writer.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class QemuVMManager:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        app_root = self.root.parent.parent
        self.diagnostics = VMDiagnosticLog(app_root / "Logs" / "VirtualPC")
        self.disk_path = self.root / "system.qcow2"
        self.base_image_path = self.root / "ubuntu-noble-cloudimg-amd64.img"
        self.default_iso_path = self.root / "ubuntu-24.04.5-live-server-amd64.iso"
        self.manual_disk_path = self.root / "manual-system.qcow2"
        self.seed_dir = self.root / "cloud-init-seed"
        self.seed_dir.mkdir(parents=True, exist_ok=True)
        self.exchange_in = self.root / "exchange" / "to_guest"
        self.exchange_out = self.root / "exchange" / "from_guest"
        self.exchange_in.mkdir(parents=True, exist_ok=True)
        self.exchange_out.mkdir(parents=True, exist_ok=True)
        self.ssh_private_key_path = self.root / "projectai_vm_ed25519"
        self.provision_marker = self.root / "provisioned.json"
        self.log_path = self.root / "qemu.log"
        self.process: subprocess.Popen | None = None
        self.qmp_port: int | None = None
        self.ssh_port: int | None = None
        self._qmp: QMPClient | None = None
        self._lock = threading.RLock()
        self._last_frames: list[Path] = []
        self._qemu_binary: str | None = None
        self._qemu_data_dir: str | None = None
        self._custom_qemu_binary: str | None = None
        self._custom_iso_path: str | None = None
        self._boot_mode = "automatic"
        self._boot_from_iso = False
        self._network_enabled = False
        self._runtime_network_enabled: bool | None = None
        self._runtime_ssh_enabled = False
        self._memory_mb = 4096
        self._cpu_count = 2
        self._disk_gb = 40
        self._prepared = False
        self.guest_username = "projectai"
        self._provision_lock = threading.RLock()
        self._screen_observation_lock = threading.RLock()
        self.ai_screen_dir = self.root / "ai_screen"
        self.ai_screen_dir.mkdir(parents=True, exist_ok=True)
        self.ai_screen_image_path = self.ai_screen_dir / "latest.ppm"
        self.ai_screen_observation_path = self.ai_screen_dir / "latest.json"
        self._last_screen_size: tuple[int, int] | None = None
        self._tesseract_binary: str | None = None
        self._runtime_started_epoch: float = 0.0
        self._diagnostic_ocr_success_count = 0

    def begin_diagnostic_session(self, reason: str = "Virtual PC action") -> Path:
        """Replace latest.log for this attempt while archiving the previous session."""
        context = {
            "reason": str(reason),
            "app_root": str(self.root.parent.parent),
            "vm_root": str(self.root),
            "platform": platform.platform(),
            "python_version": sys.version.replace("\n", " "),
            "python_executable": sys.executable,
            "working_directory": os.getcwd(),
            "boot_mode": self._boot_mode,
            "boot_from_iso": self._boot_from_iso,
            "memory_mb": self._memory_mb,
            "cpu_count": self._cpu_count,
            "disk_gb_setting": self._disk_gb,
            "network_setting": self._network_enabled,
        }
        path = self.diagnostics.begin(reason, context)
        for name, file_path in (
            ("qemu", self.find_qemu() or ""),
            ("qemu_img", str(Path(self.find_qemu() or "").with_name("qemu-img.exe")) if self.find_qemu() else ""),
            ("tesseract", str(self.root.parent.parent / "Dependencies" / "MSYS2" / "ucrt64" / "bin" / "tesseract.exe")),
            ("cloud_image", str(self.base_image_path)),
            ("system_disk", str(self.disk_path)),
            ("installer_iso", str(self.default_iso_path)),
            ("cloud_init_user_data", str(self.seed_dir / "user-data")),
            ("cloud_init_meta_data", str(self.seed_dir / "meta-data")),
        ):
            try:
                candidate = Path(file_path) if file_path else None
                details = {"name": name, "path": file_path, "exists": bool(candidate and candidate.is_file())}
                if candidate and candidate.is_file():
                    stat_result = candidate.stat()
                    details.update({"size_bytes": stat_result.st_size, "modified_epoch": stat_result.st_mtime})
                self.diagnostics.write("INFO", "file.probe", details)
            except OSError as exc:
                self.diagnostics.exception("file_probe", exc, {"name": name, "path": file_path})
        return path

    def log_diagnostic(self, level: str, event: str, details: dict[str, Any] | None = None) -> None:
        self.diagnostics.write(level, event, details, flush=(str(level).upper() in {"ERROR", "CRITICAL"}))

    def log_diagnostic_exception(self, stage: str, exc: BaseException, details: dict[str, Any] | None = None) -> None:
        self.diagnostics.exception(stage, exc, details)

    def collect_diagnostic_artifacts(self, reason: str = "diagnostic collection") -> None:
        app_root = self.root.parent.parent
        self.diagnostics.write("INFO", "artifacts.collect", {"reason": reason})
        self.diagnostics.attach_tail("QEMU runtime", self.log_path, 32000)
        self.diagnostics.attach_tail("MSYS2 and OCR installation", self.root / "downloads" / "qemu-install.log", 24000)
        self.diagnostics.attach_tail("Ubuntu ISO download", self.root / "downloads" / "ubuntu-iso-download.log", 12000)
        self.diagnostics.attach_tail("Project AI application", app_root / "Logs" / "project_ai.log", 16000)
        self.diagnostics.attach_tail("Project AI Python startup", app_root / "Logs" / "python-startup.log", 12000)
        self.diagnostics.attach_tail("Project AI launcher", app_root / "Logs" / "launcher.log", 8000)
        for label, path in (("system disk", self.disk_path), ("cloud image", self.base_image_path),
                            ("manual disk", self.manual_disk_path), ("installer ISO", self.default_iso_path)):
            try:
                if path.is_file():
                    stat_result = path.stat()
                    self.diagnostics.write("INFO", "artifact.file", {
                        "label": label, "path": str(path), "size_bytes": stat_result.st_size,
                        "modified_epoch": stat_result.st_mtime,
                    })
            except OSError as exc:
                self.diagnostics.exception("artifact_stat", exc, {"path": str(path), "label": label})
        self.diagnostics.write("INFO", "artifacts.complete", {"latest_log": str(self.diagnostics.latest_path)}, flush=True)

    @staticmethod
    def find_qemu() -> str | None:
        root = _project_ai_home()
        candidates = [
            root / "Dependencies" / "MSYS2" / "ucrt64" / "bin" / "qemu-system-x86_64.exe",
            root / "Dependencies" / "QEMU" / "bin" / "qemu-system-x86_64.exe",
        ]
        for path in candidates:
            if path.is_file():
                return str(path.resolve())
        return None

    @staticmethod
    def find_qemu_img(qemu_binary: str) -> str | None:
        binary = Path(qemu_binary)
        name = "qemu-img.exe" if binary.suffix.lower() == ".exe" else "qemu-img"
        candidates = [
            binary.with_name(name),
            binary.parent / "bin" / name,
            binary.parent.parent / name,
            binary.parent.parent / "bin" / name,
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate.resolve())
        return None

    def _qemu_runtime_environment(self, qemu_binary: str | None = None) -> dict[str, str]:
        """Build a clean UCRT64 environment for QEMU and its dependent DLLs."""
        env = os.environ.copy()
        root = (_project_ai_home() / "Dependencies" / "MSYS2").resolve()
        ucrt = root / "ucrt64"
        qemu_path = Path(qemu_binary).resolve() if qemu_binary else None
        managed = bool(qemu_path and (qemu_path == root or root in qemu_path.parents))
        bin_dir = qemu_path.parent if qemu_path else (ucrt / "bin")
        candidates = [bin_dir]
        if managed:
            candidates.extend([ucrt / "bin", root / "usr" / "bin", ucrt / "lib"])
        path_entries: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            if candidate.is_dir():
                resolved = str(candidate.resolve())
                key = os.path.normcase(resolved).casefold()
                if key not in seen:
                    seen.add(key)
                    path_entries.append(resolved)
        for entry in env.get("PATH", "").split(os.pathsep):
            if entry:
                key = os.path.normcase(os.path.abspath(entry)).casefold()
                if key not in seen:
                    seen.add(key)
                    path_entries.append(entry)
        env["PATH"] = os.pathsep.join(path_entries)
        if managed:
            env["MSYSTEM"] = "UCRT64"
            env["MSYSTEM_PREFIX"] = "/ucrt64"
            env["MINGW_PREFIX"] = str(ucrt)
            env["MSYSTEM_CARCH"] = "x86_64"
            env["MSYSTEM_CHOST"] = "x86_64-w64-mingw32"
            env["MINGW_CHOST"] = "x86_64-w64-mingw32"
            env["MSYS2_PATH_TYPE"] = "inherit"
            env["CHERE_INVOKING"] = "1"
            env["QEMU_DATA_DIR"] = str(ucrt / "share" / "qemu")
        return env

    @staticmethod
    def _pe_imports(path: Path) -> list[str]:
        """Read PE normal and delay-load DLL imports using only the stdlib."""
        data = path.read_bytes()
        if len(data) < 0x100 or data[:2] != b"MZ":
            return []
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if pe + 24 > len(data) or data[pe:pe + 4] != b"PE\0\0":
            return []
        coff = pe + 4
        section_count = struct.unpack_from("<H", data, coff + 2)[0]
        optional_size = struct.unpack_from("<H", data, coff + 16)[0]
        optional = coff + 20
        if optional + optional_size > len(data):
            return []
        magic = struct.unpack_from("<H", data, optional)[0]
        if magic == 0x20B:
            dirs, count_offset = optional + 112, optional + 108
        elif magic == 0x10B:
            dirs, count_offset = optional + 96, optional + 92
        else:
            return []
        directory_count = struct.unpack_from("<I", data, count_offset)[0]
        size_headers = struct.unpack_from("<I", data, optional + 60)[0]
        section_table = optional + optional_size
        sections = []
        for index in range(section_count):
            off = section_table + index * 40
            if off + 40 > len(data):
                break
            virtual_size, virtual_address, raw_size, raw_ptr = struct.unpack_from("<IIII", data, off + 8)
            sections.append((virtual_address, max(virtual_size, raw_size), raw_ptr, raw_size))

        def rva_offset(rva: int) -> int | None:
            if rva < size_headers and rva < len(data):
                return rva
            for va, span, raw_ptr, raw_size in sections:
                if va <= rva < va + span:
                    offset = raw_ptr + rva - va
                    if offset < raw_ptr + raw_size and offset < len(data):
                        return offset
            return None

        def read_name(rva: int) -> str | None:
            offset = rva_offset(rva)
            if offset is None:
                return None
            end = data.find(b"\0", offset, min(len(data), offset + 512))
            if end < 0:
                return None
            try:
                return data[offset:end].decode("ascii")
            except UnicodeDecodeError:
                return None

        result: set[str] = set()
        tables = []
        if directory_count > 1:
            tables.append((1, 20, False))
        if directory_count > 13:
            tables.append((13, 32, True))
        for directory_index, entry_size, is_delay in tables:
            entry = dirs + directory_index * 8
            if entry + 8 > optional + optional_size:
                continue
            table_rva, table_size = struct.unpack_from("<II", data, entry)
            table = rva_offset(table_rva) if table_rva else None
            if table is None:
                continue
            max_items = min(4096, max(1, table_size // entry_size if table_size else 1024))
            for index in range(max_items):
                off = table + index * entry_size
                if off + entry_size > len(data):
                    break
                if is_delay:
                    fields = struct.unpack_from("<IIIIIIII", data, off)
                    if not any(fields):
                        break
                    name_rva = fields[1] if (fields[0] & 1) else 0
                else:
                    fields = struct.unpack_from("<IIIII", data, off)
                    if not any(fields):
                        break
                    name_rva = fields[3]
                name = read_name(name_rva) if name_rva else None
                if name:
                    result.add(name)
        return sorted(result, key=str.casefold)

    @classmethod
    def _audit_pe_dependencies(cls, executable: Path, search_dirs: list[Path]) -> dict[str, Any]:
        """Best-effort recursive DLL import audit for a Windows executable."""
        directories: list[Path] = []
        seen_dirs: set[str] = set()
        for item in search_dirs:
            try:
                resolved = item.resolve()
            except OSError:
                continue
            key = str(resolved).casefold()
            if resolved.is_dir() and key not in seen_dirs:
                seen_dirs.add(key)
                directories.append(resolved)
        pending = [executable.resolve()]
        scanned: set[str] = set()
        missing: dict[str, list[str]] = {}
        while pending and len(scanned) < 1500:
            current = pending.pop(0)
            current_key = str(current).casefold()
            if current_key in scanned or not current.is_file():
                continue
            scanned.add(current_key)
            try:
                imports = cls._pe_imports(current)
            except (OSError, ValueError, struct.error):
                continue
            for name in imports:
                lowered = name.casefold()
                if lowered.startswith(("api-ms-win-", "ext-ms-win-")):
                    continue
                found = next((directory / name for directory in directories if (directory / name).is_file()), None)
                if found is None:
                    missing.setdefault(name, []).append(current.name)
                elif found.suffix.casefold() == ".dll":
                    pending.append(found)
        return {
            "missing": {name: sorted(set(parents)) for name, parents in sorted(missing.items(), key=lambda item: item[0].casefold())},
            "scanned_count": len(scanned),
            "search_dirs": [str(item) for item in directories],
        }

    def _qemu_dll_diagnostic(self, qemu_binary: str) -> str:
        qemu = Path(qemu_binary).resolve()
        root = _project_ai_home() / "Dependencies" / "MSYS2"
        windows = Path(os.environ.get("WINDIR", r"C:\Windows"))
        env = self._qemu_runtime_environment(str(qemu))
        search_dirs = [qemu.parent, root / "ucrt64" / "bin", root / "usr" / "bin", root / "ucrt64" / "lib",
                       windows / "System32", windows / "SysWOW64", windows]
        search_dirs.extend(Path(item) for item in env.get("PATH", "").split(os.pathsep) if item)
        audit = self._audit_pe_dependencies(qemu, search_dirs)
        output = [f"PE dependency audit: scanned {audit['scanned_count']} executable/DLL files."]
        if audit["missing"]:
            output.append("Unresolved DLL imports:")
            for name, parents in list(audit["missing"].items())[:100]:
                output.append(f"  {name} (imported by: {', '.join(parents)})")
        else:
            output.append("Static audit found no unresolved import names; Windows may be failing on a delay-loaded or OS runtime component.")
        output.append("DLL search directories:")
        output.extend(f"  {folder}" for folder in audit["search_dirs"])
        return "\n".join(output)

    def _qemu_version_probe(self, qemu_binary: str, flag: str = "-version") -> subprocess.CompletedProcess:
        qemu = Path(qemu_binary).resolve()
        return subprocess.run(
            [str(qemu), flag], capture_output=True, text=True, errors="replace", timeout=30,
            cwd=str(qemu.parent), env=self._qemu_runtime_environment(str(qemu)),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False
        )

    @_trace_vm_method()
    def ensure_qemu_ready(self, progress=None) -> tuple[str, str]:
        """Resolve QEMU and qemu-img, installing the managed copy when automatic mode is active."""
        # Migrate an older MSYS2 directory before searching for its QEMU binary;
        # otherwise the found legacy path would become stale during relocation.
        managed_root = self._managed_msys2_root()
        if self._custom_qemu_binary:
            custom = Path(self._custom_qemu_binary).expanduser().resolve()
            if not custom.is_file():
                raise VMError(
                    "Выбранный вручную QEMU больше не найден. Выбери существующий qemu-system-x86_64.exe "
                    "или нажми «Автоматически», чтобы Project AI установил собственную копию."
                )
            qemu = str(custom)
        else:
            qemu = self._qemu_binary if self._qemu_binary and Path(self._qemu_binary).is_file() else self.find_qemu()
            if not qemu or not Path(qemu).is_file():
                self._emit_progress(progress, "QEMU отсутствует. Запускаю автоматическую установку перед стартом VM…")
                qemu = self.ensure_qemu_installed(progress)
        # Make UCRT64 runtime DLL and firmware paths available without duplicating PATH entries.
        try:
            qemu_resolved = Path(qemu).resolve()
            managed_root = managed_root.resolve()
            if managed_root == qemu_resolved or managed_root in qemu_resolved.parents:
                prefix = "ucrt64" if "ucrt64" in [part.lower() for part in qemu_resolved.parts] else "mingw64"
                self._qemu_data_dir = str(managed_root / prefix / "share" / "qemu")
                os.environ.update(self._qemu_runtime_environment(str(qemu_resolved)))
                os.environ["QEMU_DATA_DIR"] = self._qemu_data_dir
        except (OSError, RuntimeError):
            pass
        qemu_img = self.find_qemu_img(qemu)
        if not qemu_img or not Path(qemu_img).is_file():
            if self._custom_qemu_binary:
                raise VMError(
                    "В выбранной вручную папке QEMU отсутствует qemu-img.exe. Выбери полную установку QEMU "
                    "или верни автоматический компонент."
                )
            self._emit_progress(progress, "Найден QEMU без qemu-img. Повторно проверяю автоматическую установку…")
            qemu = self.ensure_qemu_installed(progress, force_reinstall=True)
            qemu_img = self.find_qemu_img(qemu)
            if not qemu_img or not Path(qemu_img).is_file():
                raise VMError(
                    "QEMU установлен, но qemu-img.exe не найден. Проверь журнал установки QEMU в папке VirtualPC/downloads."
                )
        version = self._qemu_version_probe(qemu, "-version")
        self.diagnostics.write("INFO" if version.returncode == 0 else "ERROR", "qemu.version_probe", {
            "binary": str(qemu), "qemu_img": str(qemu_img), "return_code": version.returncode,
            "stdout": (version.stdout or "")[-2000:], "stderr": (version.stderr or "")[-4000:],
        }, flush=(version.returncode != 0))
        if version.returncode != 0:
            if self._custom_qemu_binary:
                if (version.returncode & 0xFFFFFFFF) == 0xC0000135:
                    diagnostic = self._qemu_dll_diagnostic(qemu)
                    raise VMError("Выбранный вручную QEMU не загрузил необходимые DLL (0xC0000135).\n\n" + diagnostic[:5000])
                raise VMError(
                    "Выбранный вручную QEMU не запускается. Проверь совместимые DLL или выбери автоматический компонент. "
                    + (version.stderr or version.stdout or f"Код завершения: {version.returncode}")[-800:]
                )
            if (version.returncode & 0xFFFFFFFF) == 0xC0000135:
                diagnostic = self._qemu_dll_diagnostic(qemu)
                log_path = self.root / "downloads" / "qemu-install.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write("\n=== QEMU runtime DLL audit (existing install) ===\n" + diagnostic + "\n")
                raise VMError(
                    "QEMU уже установлен, но Windows не смогла загрузить DLL для qemu-system-x86_64.exe "
                    "(0xC0000135). Повторная установка не запускается.\n\n" + diagnostic[:5000]
                    + f"\nЖурнал: {log_path}"
                )
            self._emit_progress(progress, "QEMU не прошёл проверку запуска. Восстанавливаю автоматическую установку…")
            qemu = self.ensure_qemu_installed(progress, force_reinstall=True)
            qemu_img = self.find_qemu_img(qemu)
            if not qemu_img:
                raise VMError("После восстановления QEMU не найден qemu-img.exe.")
            version = self._qemu_version_probe(qemu, "-version")
            if version.returncode != 0:
                raise VMError("Автоматически установленный QEMU не прошёл проверку запуска: " + (version.stderr or version.stdout or f"Код завершения: {version.returncode}")[-800:])
        self._qemu_binary = str(Path(qemu).resolve())
        return self._qemu_binary, str(Path(qemu_img).resolve())

    @staticmethod
    def _free_port(exclude: set[int] | None = None) -> int:
        excluded = exclude or set()
        for _attempt in range(32):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
                server.bind(("127.0.0.1", 0))
                port = int(server.getsockname()[1])
            if port not in excluded:
                return port
        raise VMError("Не удалось выбрать отдельный локальный порт для QEMU.")

    def configure(self, qemu_binary: str | None = None, memory_mb: int = 4096,
                  cpu_count: int = 2, disk_gb: int = 40, network_enabled: bool = False,
                  iso_path: str | None = None, boot_mode: str = "automatic",
                  boot_from_iso: bool = False) -> None:
        memory_mb = int(memory_mb)
        cpu_count = int(cpu_count)
        disk_gb = int(disk_gb)
        if not 2048 <= memory_mb <= 8192:
            raise VMError("Память виртуальной машины должна быть от 2048 до 8192 МБ.")
        if not 1 <= cpu_count <= 6:
            raise VMError("Число виртуальных ядер должно быть от 1 до 6.")
        if not 20 <= disk_gb <= 200:
            raise VMError("Размер виртуального диска должен быть от 20 до 200 ГБ.")
        if boot_mode not in ("automatic", "manual"):
            raise VMError("Неизвестный режим загрузки виртуального компьютера.")
        manual_qemu = str(Path(qemu_binary).expanduser().resolve()) if qemu_binary else None
        if manual_qemu and not Path(manual_qemu).is_file():
            raise VMError("Выбранный файл QEMU не найден. Выбери qemu-system-x86_64.exe или верни автоматический выбор.")
        if manual_qemu and Path(manual_qemu).name.lower() not in ("qemu-system-x86_64.exe", "qemu-system-x86_64"):
            raise VMError("Нужно выбрать именно qemu-system-x86_64.exe, а не установщик или папку QEMU.")
        if manual_qemu and not self.find_qemu_img(manual_qemu):
            raise VMError("Рядом с выбранным QEMU не найден qemu-img. Выбери полную папку установки QEMU или верни автоматический вариант.")
        custom_iso = str(Path(iso_path).expanduser().resolve()) if iso_path else None
        if custom_iso:
            iso_file = Path(custom_iso)
            if not iso_file.is_file() or iso_file.suffix.lower() != ".iso":
                raise VMError("Выбранный Linux ISO не найден или файл не имеет расширения .iso.")
            if iso_file.stat().st_size < 100 * 1024 * 1024:
                raise VMError("Выбранный ISO слишком мал. Проверь, что выбран полный установочный образ Linux.")
        self._custom_qemu_binary = manual_qemu
        resolved = manual_qemu or self.find_qemu()
        self._qemu_binary = str(Path(resolved).resolve()) if resolved and Path(resolved).is_file() else None
        self._custom_iso_path = custom_iso
        self._boot_mode = boot_mode
        # The managed automatic Ubuntu image is bootable by itself; an ISO is
        # only meaningful for the separate manual installation disk.
        self._boot_from_iso = bool(boot_from_iso) if boot_mode == "manual" else False
        self._memory_mb = memory_mb
        self._cpu_count = cpu_count
        self._disk_gb = disk_gb
        self._network_enabled = bool(network_enabled)

    def selected_qemu_path(self) -> str | None:
        return self._qemu_binary or self.find_qemu()

    def selected_iso_path(self) -> str | None:
        if self._custom_iso_path:
            return self._custom_iso_path
        return str(self.default_iso_path) if self.default_iso_path.is_file() else None

    @staticmethod
    def _emit_progress(progress, message: str) -> None:
        if progress:
            try:
                progress(message)
            except Exception:
                pass

    @staticmethod
    def _download_verified(url: str, destination: Path, expected_digest: str | None = None,
                           algorithm: str = "sha256", progress=None, timeout: int = 60) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".download")
        digest = hashlib.new(algorithm) if expected_digest else None
        request = urllib.request.Request(url, headers={"User-Agent": "ProjectAI/2.0 VM setup"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response, temporary.open("wb") as output:
                total = int(response.headers.get("Content-Length") or 0)
                received = 0
                last_reported_percent = -1
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    received += len(chunk)
                    if digest:
                        digest.update(chunk)
                    if progress and total:
                        percent = min(100, int(received * 100 / total))
                        # Read chunks may leave the integer percentage unchanged;
                        # emit only when the displayed value actually changes.
                        if percent != last_reported_percent:
                            QemuVMManager._emit_progress(progress, f"Загрузка {destination.name}: {percent}%")
                            last_reported_percent = percent
                output.flush()
                os.fsync(output.fileno())
            if expected_digest and digest and digest.hexdigest().lower() != expected_digest.lower():
                raise VMError(f"Контрольная сумма {destination.name} не совпадает. Файл удалён.")
            temporary.replace(destination)
            return destination
        except urllib.error.HTTPError as error:
            temporary.unlink(missing_ok=True)
            raise VMError(
                f"HTTP {error.code} {error.reason} при загрузке {url}. "
                "Project AI попробует резервное зеркало, если оно настроено."
            ) from error
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def _managed_msys2_root(self) -> Path:
        """Return the managed MSYS2 installation inside the LocalAppData data root."""
        app_home = _project_ai_home()
        managed = app_home / "Dependencies" / "MSYS2"
        managed.parent.mkdir(parents=True, exist_ok=True)
        managed_is_valid = (managed / "usr" / "bin" / "bash.exe").is_file()

        # First adopt a valid older per-user MSYS2 install, even if the new
        # managed directory was pre-created as an empty placeholder.
        if not managed_is_valid:
            local = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
            legacy_candidates = (
                local / "Programs" / "ProjectAI" / "MSYS2",
                local / "Programs" / "Project AI" / "MSYS2",
            )
            destination_key = str(managed.resolve()).casefold()
            for legacy in legacy_candidates:
                try:
                    if str(legacy.resolve()).casefold() == destination_key:
                        continue
                except OSError:
                    pass
                if (legacy / "usr" / "bin" / "bash.exe").is_file():
                    try:
                        if managed.exists():
                            try:
                                empty = not any(managed.iterdir())
                            except OSError:
                                empty = False
                            if empty:
                                managed.rmdir()
                            else:
                                backup = managed.with_name(f"MSYS2.incomplete-{time.time_ns()}")
                                managed.rename(backup)
                        shutil.move(str(legacy), str(managed))
                        self._emit_progress(None, r"Существующая MSYS2 перенесена в %LOCALAPPDATA%\ProjectAI\Dependencies\MSYS2.")
                        managed_is_valid = True
                        break
                    except OSError as exc:
                        raise VMError(
                            f"Не удалось перенести существующую MSYS2 в {managed}: {exc}. "
                            f"Старая папка сохранена: {legacy}"
                        ) from exc

        # An empty directory is only a placeholder. Preserve a non-empty but
        # incomplete bootstrap separately before a fresh installer run.
        if managed.exists() and not (managed / "usr" / "bin" / "bash.exe").is_file():
            try:
                non_empty = any(managed.iterdir())
            except OSError:
                non_empty = True
            if non_empty:
                backup = managed.with_name(f"MSYS2.incomplete-{time.time_ns()}")
                try:
                    managed.rename(backup)
                    self._emit_progress(None, f"Незавершённая установка MSYS2 сохранена в {backup.name}; создаётся чистая установка.")
                except OSError as exc:
                    raise VMError(f"Не удалось подготовить папку MSYS2 внутри локального хранилища Project AI: {exc}") from exc
        managed.mkdir(parents=True, exist_ok=True)
        return managed

    @staticmethod
    def _enable_msys2_ucrt64_repo(root: Path) -> None:
        """Ensure the official UCRT64 repository and its mirror list are active."""
        config = root / "etc" / "pacman.conf"
        mirrorlist = root / "etc" / "pacman.d" / "mirrorlist.mingw"
        if not config.is_file():
            raise VMError(f"Не найден файл конфигурации MSYS2: {config}")
        if not mirrorlist.is_file():
            raise VMError(f"MSYS2 не содержит общий список зеркал MinGW/UCRT64: {mirrorlist}")

        text = config.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        section_start = None
        section_end = len(lines)
        for index, line in enumerate(lines):
            if line.strip() == "[ucrt64]":
                section_start = index
                for following in range(index + 1, len(lines)):
                    candidate = lines[following].strip()
                    if candidate.startswith("[") and candidate.endswith("]"):
                        section_end = following
                        break
                break

        expected_include = "Include = /etc/pacman.d/mirrorlist.mingw"
        if section_start is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.extend(["[ucrt64]", expected_include])
        else:
            section = lines[section_start + 1:section_end]
            if not any(line.strip() == expected_include for line in section):
                lines.insert(section_end, expected_include)

        updated = "\n".join(lines).rstrip() + "\n"
        if updated != text:
            backup = config.with_suffix(".conf.projectai-backup")
            if not backup.exists():
                shutil.copy2(config, backup)
            config.write_text(updated, encoding="utf-8", newline="\n")

        mirror_text = mirrorlist.read_text(encoding="utf-8", errors="replace")
        has_active_server = any(
            line.lstrip().startswith("Server = ") for line in mirror_text.splitlines()
        )
        if not has_active_server:
            mirrorlist.write_text(
                "# Official MSYS2 MinGW-family mirrors (including UCRT64); TLS/signatures remain enabled.\n"
                "Server = https://repo.msys2.org/mingw/$repo/\n"
                "Server = https://mirror.msys2.org/mingw/$repo/\n",
                encoding="utf-8", newline="\n"
            )

    @staticmethod
    def _parse_sha256_sidecar(text: str) -> str | None:
        import re
        match = re.search(r"(?i)(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", text or "")
        return match.group(0).lower() if match else None

    @staticmethod
    def _verify_windows_authenticode(path: Path) -> tuple[bool, str]:
        """Check Authenticode without treating missing PowerShell output as a valid signature."""
        powershell = (
            shutil.which("powershell.exe")
            or shutil.which("powershell")
            or shutil.which("pwsh.exe")
            or shutil.which("pwsh")
        )
        if not powershell:
            return False, "PowerShell не найден для проверки Authenticode."
        escaped = str(path.resolve()).replace("'", "''")
        script = (
            "$ErrorActionPreference = 'Stop'; "
            "try { "
            "$s = Get-AuthenticodeSignature -LiteralPath '" + escaped + "' -ErrorAction Stop; "
            "if ($null -eq $s) { throw 'Get-AuthenticodeSignature вернул пустой результат' }; "
            "$status = if ($null -ne $s.Status) { [string]$s.Status } else { 'Unknown' }; "
            "$subject = ''; $thumbprint = ''; "
            "if ($null -ne $s.SignerCertificate) { "
            "$subject = [string]$s.SignerCertificate.Subject; "
            "$thumbprint = [string]$s.SignerCertificate.Thumbprint }; "
            "[ordered]@{Status=$status; Subject=$subject; Thumbprint=$thumbprint} "
            "| ConvertTo-Json -Compress -Depth 3 "
            "} catch { [ordered]@{Error=$_.Exception.Message} | ConvertTo-Json -Compress; exit 2 }"
        )
        try:
            result = subprocess.run(
                [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, errors="replace", timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False
            )
            stdout = (result.stdout or "").strip()
            data = None
            # PowerShell hosts may prepend harmless formatting or warning lines.
            for line in reversed(stdout.splitlines()):
                candidate = line.strip()
                if candidate.startswith("{") and candidate.endswith("}"):
                    try:
                        parsed = json.loads(candidate)
                        if isinstance(parsed, dict):
                            data = parsed
                            break
                    except json.JSONDecodeError:
                        continue
            if data is None:
                stderr = (result.stderr or "").strip()[-1000:]
                return False, (
                    "PowerShell не вернул корректные данные Authenticode: "
                    f"ExitCode={result.returncode}; STDOUT={stdout[-1000:]}; STDERR={stderr}"
                )
            if data.get("Error"):
                return False, f"Ошибка Authenticode: {data['Error']}"
            status = str(data.get("Status") or "Unknown")
            subject = str(data.get("Subject") or "")
            thumbprint = str(data.get("Thumbprint") or "")
            detail = f"Status={status}; Subject={subject}; Thumbprint={thumbprint}; ExitCode={result.returncode}"
            return result.returncode == 0 and status.lower() == "valid", detail
        except Exception as exc:
            return False, f"Не удалось проверить Authenticode: {type(exc).__name__}: {exc}"

    def _run_msys2(self, root: Path, arguments: list[str], stage: str,
                   progress=None, timeout: int = 1800) -> subprocess.CompletedProcess:
        bash = root / "usr" / "bin" / "bash.exe"
        if not bash.is_file():
            raise VMError(f"MSYS2 не найден или установлен не полностью: {bash}")
        # Some minimal MSYS2 roots lack directories expected by UCRT64 package
        # post-transaction hooks. Create the standard empty cache/schema paths
        # before pacman runs so optional desktop-cache hooks can complete.
        for relative in (
            "ucrt64/lib/gio/modules",
            "ucrt64/share/glib-2.0/schemas",
            "ucrt64/share/mime/packages",
        ):
            (root / Path(relative)).mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["MSYSTEM"] = "UCRT64"
        env["MSYSTEM_PREFIX"] = "/ucrt64"
        env["MINGW_PREFIX"] = str(root / "ucrt64")
        env["MSYSTEM_CARCH"] = "x86_64"
        env["MSYSTEM_CHOST"] = "x86_64-w64-mingw32"
        env["MINGW_CHOST"] = "x86_64-w64-mingw32"
        env["CHERE_INVOKING"] = "1"
        env["MSYS2_PATH_TYPE"] = "inherit"
        env["MSYS2_ARG_CONV_EXCL"] = "*"
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        env["PATH"] = str(root / "ucrt64" / "bin") + os.pathsep + str(root / "usr" / "bin") + os.pathsep + env.get("PATH", "")
        command_text = " ".join(shlex.quote(value) for value in arguments)
        self._emit_progress(progress, stage)
        started = time.monotonic()
        self.diagnostics.write("INFO", "msys2.command.begin", {
            "stage": stage, "command": command_text, "working_directory": str(root), "timeout_seconds": timeout,
        })
        try:
            result = subprocess.run(
                [str(bash), "-lc", command_text], cwd=str(root), env=env,
                capture_output=True, text=True, errors="replace", timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False
            )
        except BaseException as exc:
            self.diagnostics.exception("msys2.command", exc, {"stage": stage, "command": command_text})
            raise
        log = self.root / "downloads" / "qemu-install.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"\n=== {stage} ===\nCommand: {command_text}\nExit code: {result.returncode}\n")
            handle.write("STDOUT:\n" + (result.stdout or "")[-12000:] + "\n")
            handle.write("STDERR:\n" + (result.stderr or "")[-12000:] + "\n")
        self.diagnostics.write("INFO" if result.returncode == 0 else "ERROR", "msys2.command.end", {
            "stage": stage, "return_code": result.returncode,
            "duration_seconds": round(time.monotonic() - started, 3),
            "stdout_tail": (result.stdout or "")[-16000:],
            "stderr_tail": (result.stderr or "")[-16000:],
            "persistent_log": str(log),
        }, flush=(result.returncode != 0))
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "Нет вывода pacman.")[-1800:]
            raise VMError(f"Этап MSYS2 завершился с кодом {result.returncode}: {stage}\n{detail}\nЖурнал: {log}")
        return result

    @_trace_vm_method()
    def ensure_screen_ocr_installed(self, progress=None) -> str:
        """Install a small offline OCR engine and English/Russian data in managed MSYS2."""
        root = self._managed_msys2_root()
        binary = root / "ucrt64" / "bin" / "tesseract.exe"
        tessdata = root / "ucrt64" / "share" / "tessdata"
        required_data = (tessdata / "eng.traineddata", tessdata / "rus.traineddata")
        if not binary.is_file() or not all(path.is_file() for path in required_data):
            self._run_msys2(
                root,
                [
                    "pacman", "-S", "--noconfirm", "--needed",
                    "ucrt64/mingw-w64-ucrt-x86_64-tesseract-ocr",
                    "ucrt64/mingw-w64-ucrt-x86_64-tesseract-data-eng",
                    "ucrt64/mingw-w64-ucrt-x86_64-tesseract-data-rus",
                ],
                "Установка локального OCR для наблюдения экрана ИИ (1 кадр/с)…",
                progress, timeout=1200,
            )
        if not binary.is_file():
            raise VMError("MSYS2 не установил tesseract.exe. Проверь журнал Sandbox\\VirtualPC\\downloads\\qemu-install.log.")
        missing = [path.name for path in required_data if not path.is_file()]
        if missing:
            raise VMError("Не найдены языковые данные OCR: " + ", ".join(missing))
        self._tesseract_binary = str(binary.resolve())
        return self._tesseract_binary

    @_trace_vm_method()
    def ensure_qemu_installed(self, progress=None, force_reinstall: bool = False) -> str:
        """Install QEMU from the official MSYS2 repository with TLS and package-signature checks."""
        root = self._managed_msys2_root()
        managed_qemu = root / "ucrt64" / "bin" / "qemu-system-x86_64.exe"
        managed_qemu_img = root / "ucrt64" / "bin" / "qemu-img.exe"
        if managed_qemu.is_file() and managed_qemu_img.is_file() and not force_reinstall:
            env_path = str(root / "ucrt64" / "bin") + os.pathsep + str(root / "usr" / "bin") + os.pathsep + os.environ.get("PATH", "")
            os.environ["PATH"] = env_path
            os.environ["MSYSTEM"] = "UCRT64"
            self._qemu_data_dir = str(root / "ucrt64" / "share" / "qemu")
            os.environ["QEMU_DATA_DIR"] = self._qemu_data_dir
            self._qemu_binary = str(managed_qemu.resolve())
            return self._qemu_binary

        if os.name != "nt":
            raise VMError("Автоматическая установка QEMU через MSYS2 настроена для Windows x64.")
        if os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64").upper() not in ("AMD64", "X86_64"):
            raise VMError("Автоматическая установка QEMU через MSYS2 в этой сборке рассчитана на Windows x64.")

        # MSYS2's official 2026-11-20 installer is code-signed. QEMU itself is
        # installed as signed packages by pacman from the MSYS2 repository.
        release = "2026-11-20"
        file_stamp = "20261120"
        filename = f"msys2-x86_64-{file_stamp}.exe"
        # Release-pinned digest for the official MSYS2 2026-11-20 x86_64 installer.
        # This is an independent fallback when the project's HTTPS .sha256 sidecar
        # cannot be reached; any mismatch still aborts installation.
        pinned_installer_sha256 = {
            "20261120": "8b715fa9e2a667f5c21b34a02d75185eead325370b9a7e5851cf56ae09160370",
        }.get(file_stamp)
        github_url = f"https://github.com/msys2/msys2-installer/releases/download/{release}/{filename}"
        repository_url = f"https://repo.msys2.org/distrib/x86_64/{filename}"
        downloads = _project_ai_home() / "Installers" / "MSYS2"
        downloads.mkdir(parents=True, exist_ok=True)
        try:
            free_bytes = shutil.disk_usage(root.anchor or str(Path.home().anchor)).free
        except OSError:
            free_bytes = 0
        if free_bytes and free_bytes < 2 * 1024 * 1024 * 1024:
            raise VMError(
                "Для установки MSYS2 и QEMU требуется минимум 2 ГБ свободного места на системном диске. "
                f"Сейчас доступно примерно {free_bytes / (1024 ** 3):.1f} ГБ."
            )
        installer = downloads / filename
        checksum_path = downloads / (filename + ".sha256")
        install_log = downloads / "qemu-install.log"
        install_log.parent.mkdir(parents=True, exist_ok=True)

        # A previous QEMU installer from qemu.weilnetz.de / qemu.eu caused
        # HTTP 404 and hostname-mismatch TLS errors. Those endpoints are no
        # longer used. We never disable certificate validation.
        urls = (github_url, repository_url)
        if not root.joinpath("usr", "bin", "bash.exe").is_file():
            self._emit_progress(progress, "Загружаю официальный установщик MSYS2 с проверкой HTTPS/подписи…")
            last_errors: list[str] = []
            downloaded = False
            for url in urls:
                try:
                    self._download_verified(url, installer, progress=progress, timeout=180)
                    downloaded = True
                    break
                except Exception as exc:
                    last_errors.append(f"{url}: {type(exc).__name__}: {exc}")
                    installer.unlink(missing_ok=True)
            if not downloaded:
                raise VMError("Не удалось загрузить официальный установщик MSYS2. " + " | ".join(last_errors))

            # Prefer the official SHA-256 sidecar when present. New MSYS2
            # Windows installers are Authenticode-signed; require a valid
            # Windows trust-chain signature if the sidecar is unavailable.
            expected_sha = None
            checksum_errors = []
            for url in urls:
                try:
                    self._download_verified(url + ".sha256", checksum_path, progress=progress, timeout=45)
                    expected_sha = self._parse_sha256_sidecar(checksum_path.read_text("utf-8", errors="replace"))
                    if expected_sha:
                        break
                    checksum_errors.append(f"Некорректный SHA-256 sidecar: {url}.sha256")
                except Exception as exc:
                    checksum_errors.append(f"{url}.sha256: {type(exc).__name__}: {exc}")
            # The digest pinned to this exact upstream release is authoritative.
            # When the official sidecar is reachable, it must agree with the pin.
            # Authenticode remains a strict fallback only for releases for which
            # neither a published sidecar nor a local release pin is available.
            if expected_sha and pinned_installer_sha256 and expected_sha.lower() != pinned_installer_sha256.lower():
                installer.unlink(missing_ok=True)
                raise VMError(
                    "SHA-256 sidecar официального MSYS2 не совпадает с закреплённым хешем релиза. "
                    "Установка отменена, загруженный файл удалён."
                )
            expected_digest = pinned_installer_sha256 or expected_sha
            if expected_digest:
                digest = hashlib.sha256()
                with installer.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                actual_digest = digest.hexdigest().lower()
                if actual_digest != expected_digest.lower():
                    installer.unlink(missing_ok=True)
                    source = "официального SHA-256 sidecar" if expected_sha else "закреплённого SHA-256 релиза"
                    raise VMError(
                        f"SHA-256 установщика MSYS2 не совпадает с {source}. "
                        f"Ожидался {expected_digest.lower()}, получен {actual_digest}. Файл удалён."
                    )
                with install_log.open("a", encoding="utf-8") as handle:
                    method = "official .sha256 sidecar" if expected_sha else "release-pinned SHA-256"
                    handle.write(f"\nInstaller integrity: VERIFIED ({method}); SHA256={actual_digest}\n")
            else:
                valid_signature, signature_detail = self._verify_windows_authenticode(installer)
                if not valid_signature:
                    installer.unlink(missing_ok=True)
                    raise VMError(
                        "Не удалось подтвердить подлинность установщика MSYS2: SHA-256 sidecar отсутствует, "
                        "а проверка Authenticode не прошла. Установка отменена. "
                        + signature_detail + " " + " | ".join(checksum_errors[-2:])
                    )
                with install_log.open("a", encoding="utf-8") as handle:
                    handle.write(f"\nInstaller integrity: VERIFIED (Authenticode); {signature_detail}\n")

        # Do not run Authenticode a second time after the official SHA-256 was
        # already verified. R16 performed this redundant check unconditionally,
        # which blocked valid installers when PowerShell returned empty metadata.

        # Installer CLI syntax is documented by MSYS2. Install into the single
        # Project AI root; no administrator elevation is requested for this path.
        if not (root / "usr" / "bin" / "bash.exe").is_file():
            root.parent.mkdir(parents=True, exist_ok=True)
            self._emit_progress(progress, "Устанавливаю MSYS2 в локальное хранилище Project AI…")
            install_command = [str(installer), "in", "--confirm-command", "--accept-messages", "--root", root.as_posix()]
            result = subprocess.run(
                install_command, capture_output=True, text=True, errors="replace", timeout=900,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False
            )
            with install_log.open("a", encoding="utf-8") as handle:
                handle.write(f"\n=== MSYS2 bootstrap ===\nCommand: {install_command!r}\nExit code: {result.returncode}\n")
                handle.write("STDOUT:\n" + (result.stdout or "")[-12000:] + "\nSTDERR:\n" + (result.stderr or "")[-12000:] + "\n")
            if result.returncode not in (0, 2) or not (root / "usr" / "bin" / "bash.exe").is_file():
                detail = (result.stderr or result.stdout or "Установщик не создал bash.exe.")[-1600:]
                raise VMError(f"Не удалось установить MSYS2 (код {result.returncode}). {detail}\nЖурнал: {install_log}")

        # MSYS2's bootstrap log showed that only the MSYS core repository had
        # been synchronized. Ensure UCRT64 is an active repository before
        # refreshing databases; a correct package name cannot be found if the
        # repository block is commented out in pacman.conf.
        self._enable_msys2_ucrt64_repo(root)

        # Force-sync all configured databases once, then repeat the standard
        # update cycle because pacman may update itself and require a new shell.
        self._run_msys2(
            root, ["pacman", "-Syyu", "--noconfirm"],
            "Полное обновление баз MSYS2, включая UCRT64 (1/3)…", progress, timeout=1800
        )
        for attempt in range(2, 4):
            self._run_msys2(
                root, ["pacman", "-Syu", "--noconfirm"],
                f"Завершение обновления MSYS2 ({attempt}/3)…", progress, timeout=1800
            )

        # Verify that pacman can actually see the exact official package in
        # the UCRT64 repo before trying to install it. This turns a vague
        # 'target not found' into a useful repository/configuration diagnostic.
        self._run_msys2(
            root, ["pacman", "-Si", "ucrt64/mingw-w64-ucrt-x86_64-qemu"],
            "Проверка доступности QEMU в официальном репозитории UCRT64…", progress, timeout=120
        )
        self._run_msys2(
            root,
            ["pacman", "-S", "--noconfirm", "--needed",
             "ucrt64/mingw-w64-ucrt-x86_64-qemu",
             "ucrt64/mingw-w64-ucrt-x86_64-qemu-image-util",
             "ucrt64/mingw-w64-ucrt-x86_64-ncurses"],
            "Установка QEMU, qemu-img и обязательных runtime-библиотек MSYS2 UCRT64…", progress, timeout=2400
        )

        # QEMU's system emulator needs libncursesw6.dll on Windows. Some package
        # metadata snapshots have not pulled it in as a hard dependency, so
        # keep it explicit and validate the file before probing QEMU.
        required_runtime_dlls = [root / "ucrt64" / "bin" / "libncursesw6.dll"]
        missing_runtime_dlls = [path for path in required_runtime_dlls if not path.is_file()]
        if missing_runtime_dlls:
            self._run_msys2(
                root,
                ["pacman", "-S", "--noconfirm", "ucrt64/mingw-w64-ucrt-x86_64-ncurses"],
                "Восстанавливаю обязательную библиотеку ncurses для QEMU…", progress, timeout=300
            )
            missing_runtime_dlls = [path for path in required_runtime_dlls if not path.is_file()]
        if missing_runtime_dlls:
            missing_names = ", ".join(path.name for path in missing_runtime_dlls)
            raise VMError(f"Не найдены обязательные DLL для QEMU: {missing_names}. Проверь журнал: {install_log}")

        if not managed_qemu.is_file() or not managed_qemu_img.is_file():
            raise VMError(
                "MSYS2 завершил установку пакетов, но qemu-system-x86_64.exe или qemu-img.exe не найден. "
                f"Ожидались файлы: {managed_qemu} и {managed_qemu_img}. Журнал: {install_log}"
            )

        # Build a complete and deduplicated UCRT64 environment for the native binaries.
        self._qemu_data_dir = str(root / "ucrt64" / "share" / "qemu")
        os.environ.update(self._qemu_runtime_environment(str(managed_qemu)))
        os.environ["QEMU_DATA_DIR"] = self._qemu_data_dir
        qemu_env = self._qemu_runtime_environment(str(managed_qemu))
        bin_dir = root / "ucrt64" / "bin"

        version = subprocess.run(
            [str(managed_qemu), "-version"], capture_output=True, text=True, errors="replace", timeout=30,
            cwd=str(bin_dir), env=qemu_env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False
        )
        image_version = subprocess.run(
            [str(managed_qemu_img), "--version"], capture_output=True, text=True, errors="replace", timeout=30,
            cwd=str(bin_dir), env=qemu_env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False
        )
        with install_log.open("a", encoding="utf-8") as handle:
            handle.write("\n=== Проверка qemu-system-x86_64 ===\n")
            handle.write(f"Command: {managed_qemu} -version\nExit code: {version.returncode}\n")
            handle.write("STDOUT:\n" + (version.stdout or "")[-4000:] + "\n")
            handle.write("STDERR:\n" + (version.stderr or "")[-4000:] + "\n")
            handle.write("\n=== Проверка qemu-img ===\n")
            handle.write(f"Command: {managed_qemu_img} --version\nExit code: {image_version.returncode}\n")
            handle.write("STDOUT:\n" + (image_version.stdout or "")[-4000:] + "\n")
            handle.write("STDERR:\n" + (image_version.stderr or "")[-4000:] + "\n")
            handle.write("\n=== QEMU runtime environment ===\n")
            handle.write("PATH=" + qemu_env.get("PATH", "") + "\n")
            handle.write("MSYSTEM=" + qemu_env.get("MSYSTEM", "") + "\n")
            handle.write("MSYSTEM_PREFIX=" + qemu_env.get("MSYSTEM_PREFIX", "") + "\n")
            handle.write("MINGW_PREFIX=" + qemu_env.get("MINGW_PREFIX", "") + "\n")
        if version.returncode != 0 or image_version.returncode != 0:
            if (version.returncode & 0xFFFFFFFF) == 0xC0000135:
                diagnostic = self._qemu_dll_diagnostic(str(managed_qemu))
                with install_log.open("a", encoding="utf-8") as handle:
                    handle.write("\n=== QEMU DLL dependency audit ===\n" + diagnostic + "\n")
                raise VMError(
                    "QEMU установлен, но Windows не смогла загрузить DLL для qemu-system-x86_64.exe "
                    "(STATUS_DLL_NOT_FOUND, 0xC0000135). Повторная загрузка QEMU не выполнялась.\n\n"
                    + diagnostic[:5000] + f"\nПолный журнал: {install_log}"
                )
            details = (version.stderr or version.stdout or f"qemu-system-x86_64 завершился с кодом {version.returncode}.") + "\n" + (image_version.stderr or image_version.stdout or "qemu-img не вывел диагностический текст.")
            raise VMError("QEMU из MSYS2 установлен, но не прошёл проверку запуска. " + details[-1800:] + f"\nЖурнал: {install_log}")

        self._qemu_binary = str(managed_qemu.resolve())
        self._emit_progress(progress, "QEMU и qemu-img установлены из официального репозитория MSYS2 и прошли проверку.")
        return self._qemu_binary

    @_trace_vm_method()
    def ensure_ubuntu_image(self, progress=None) -> Path:
        if self.base_image_path.is_file() and self.base_image_path.stat().st_size > 100_000_000:
            return self.base_image_path
        base_url = "https://cloud-images.ubuntu.com/noble/current/"
        sums_path = self.root / "downloads" / "ubuntu-SHA256SUMS"
        self._emit_progress(progress, "Загружаю официальный Ubuntu 24.04 LTS cloud image…")
        self._download_verified(base_url + "SHA256SUMS", sums_path, progress=progress)
        sums_text = sums_path.read_text("utf-8", errors="replace")
        expected = None
        for line in sums_text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[-1].lstrip("*") == "noble-server-cloudimg-amd64.img":
                expected = parts[0].lower()
                break
        if not expected or len(expected) != 64:
            raise VMError("В официальном SHA256SUMS Ubuntu не найден cloud image amd64.")
        self._download_verified(base_url + "noble-server-cloudimg-amd64.img", self.base_image_path,
                                expected, "sha256", progress, timeout=120)
        return self.base_image_path

    @_trace_vm_method()
    def ensure_ubuntu_iso(self, progress=None) -> Path:
        """Download the recommended Ubuntu installer ISO from resilient mirrors.

        Try official Ubuntu release endpoints that expose both the installer
        and SHA256SUMS. TLS verification remains enabled, and the ISO must match
        the checksum obtained from the same endpoint.
        """
        downloads = _project_ai_home() / "Downloads" / "Ubuntu"
        downloads.mkdir(parents=True, exist_ok=True)
        # These official Ubuntu release endpoints currently publish both the
        # requested ISO and its matching SHA256SUMS. Avoid the old be/cdimage
        # paths, which can resolve to a certificate-mismatched mirror or a
        # directory that does not contain this live-server ISO.
        mirrors = (
            "https://s.releases.ubuntu.com/24.04.5/",
            "https://us.releases.ubuntu.com/24.04.5/",
            "https://releases.ubuntu.com/24.04.5/",
        )
        errors: list[str] = []
        filename = self.default_iso_path.name

        for index, base_url in enumerate(mirrors, start=1):
            sums_path = downloads / f"ubuntu-24.04.5-SHA256SUMS-mirror-{index}"
            self._emit_progress(
                progress,
                f"Проверяю зеркало Ubuntu {index}/{len(mirrors)} для установочного ISO…"
            )
            try:
                # Always refresh the checksum list from the active mirror. A
                # stale checksum file must not silently validate another asset.
                sums_path.unlink(missing_ok=True)
                self._download_verified(base_url + "SHA256SUMS", sums_path, progress=progress)
                checksum_text = sums_path.read_text("utf-8", errors="replace")
                expected = None
                for line in checksum_text.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
                        expected = parts[0].lower()
                        break
                if not expected or len(expected) != 64 or any(
                    ch not in "0123456789abcdef" for ch in expected
                ):
                    raise VMError(
                        f"В SHA256SUMS зеркала {base_url} не найден хеш {filename}."
                    )

                if self.default_iso_path.is_file():
                    digest = hashlib.sha256()
                    with self.default_iso_path.open("rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if digest.hexdigest().lower() == expected:
                        self._emit_progress(
                            progress,
                            f"Ubuntu ISO проверен по SHA-256 через зеркало {index} и готов к использованию."
                        )
                        return self.default_iso_path
                    self._emit_progress(
                        progress,
                        "Существующий Ubuntu ISO не прошёл SHA-256; загружаю проверенную копию."
                    )
                    self.default_iso_path.unlink(missing_ok=True)

                self._download_verified(
                    base_url + filename,
                    self.default_iso_path,
                    expected,
                    "sha256",
                    progress,
                    timeout=1800,
                )
                self._emit_progress(
                    progress,
                    f"Ubuntu Server ISO загружен и проверен по SHA-256 через зеркало {index}."
                )
                return self.default_iso_path
            except Exception as exc:
                errors.append(f"{base_url}: {type(exc).__name__}: {exc}")
                self._emit_progress(
                    progress,
                    f"Зеркало Ubuntu {index} недоступно ({exc}); пробую следующее…"
                )
                try:
                    (self.default_iso_path.with_suffix(self.default_iso_path.suffix + ".download")).unlink(missing_ok=True)
                except OSError:
                    pass

        log_path = downloads / "ubuntu-iso-download.log"
        try:
            log_path.write_text(
                "Не удалось загрузить рекомендуемый Ubuntu ISO.\n" + "\n".join(errors) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        raise VMError(
            "Не удалось загрузить Ubuntu Server ISO ни с одного зеркала. "
            f"Автоматическая Ubuntu из cloud image может продолжить работу; журнал: {log_path}. "
            + " | ".join(errors[-3:])
        )

    def _ensure_ssh_key(self) -> str:
        """Load the persistent VM SSH key or create an Ed25519 key via cryptography.

        Paramiko can read Ed25519 keys, but its Ed25519Key class does not expose a
        generate() method. Key generation belongs to cryptography; the OpenSSH
        serialization format is then loaded by Paramiko for normal SSH use.
        """
        try:
            import paramiko
        except ImportError as exc:
            raise VMError("Не установлен компонент SSH. Нажми «Установить компоненты» в Project AI и повтори запуск VM.") from exc

        if self.ssh_private_key_path.is_file():
            try:
                key = paramiko.Ed25519Key.from_private_key_file(str(self.ssh_private_key_path))
            except Exception as exc:
                raise VMError(
                    "Сохранённый SSH-ключ виртуальной машины повреждён или имеет неподдерживаемый формат. "
                    "Файл ключа не был перезаписан. Проверь Sandbox\\VirtualPC\\projectai_vm_ed25519."
                ) from exc
            return f"{key.get_name()} {key.get_base64()} projectai-vm"

        temporary_path = self.ssh_private_key_path.with_name(
            self.ssh_private_key_path.name + f".{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

            private_key = Ed25519PrivateKey.generate()
            private_bytes = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.OpenSSH,
                encryption_algorithm=serialization.NoEncryption(),
            )
            with temporary_path.open("xb") as handle:
                handle.write(private_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temporary_path, 0o600)
            except OSError:
                pass
            os.replace(temporary_path, self.ssh_private_key_path)
            key = paramiko.Ed25519Key.from_private_key_file(str(self.ssh_private_key_path))
        except ImportError as exc:
            temporary_path.unlink(missing_ok=True)
            raise VMError(
                "Не установлен компонент cryptography, необходимый для создания SSH-ключа VM. "
                "Нажми «Установить компоненты» и повтори запуск."
            ) from exc
        except Exception as exc:
            temporary_path.unlink(missing_ok=True)
            raise VMError(f"Не удалось создать SSH-ключ виртуальной машины: {type(exc).__name__}: {exc}") from exc

        return f"{key.get_name()} {key.get_base64()} projectai-vm"

    def _write_cloud_init_seed(self) -> None:
        public_key = self._ensure_ssh_key()
        user_data = f'''#cloud-config
hostname: projectai-vm
manage_etc_hosts: true
users:
  - default
  - name: projectai
    gecos: Project AI Guest
    groups: [adm, sudo, audio, video, plugdev, netdev]
    shell: /bin/bash
    lock_passwd: true
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys:
      - {public_key}
ssh_pwauth: false
package_update: true
package_upgrade: false
packages:
  - openssh-server
  - xfce4
  - xfce4-goodies
  - lightdm
  - xorg
  - x11-xserver-utils
  - xcvt
  - dbus-x11
  - xfce4-terminal
  - thunar
  - mousepad
  - file-roller
  - git
  - git-lfs
  - curl
  - wget
  - ca-certificates
  - zip
  - unzip
  - xz-utils
  - build-essential
  - gcc
  - g++
  - clang
  - cmake
  - ninja-build
  - gdb
  - lldb
  - make
  - pkg-config
  - python3
  - python3-venv
  - python3-pip
  - python3-dev
  - python-is-python3
  - nodejs
  - npm
  - default-jdk
  - golang-go
  - rustc
  - cargo
  - php-cli
  - ruby-full
  - lua5.4
  - sqlite3
  - jq
  - ripgrep
  - htop
  - tree
  - libreoffice-writer
  - libreoffice-calc
  - evince
  - ristretto
  - vlc
  - snapd
  - libfontconfig1
  - libfreetype6
  - libgl1
  - libegl1
  - libx11-6
  - libxcursor1
  - libxi6
  - libxinerama1
  - libxrandr2
  - libxrender1
  - libasound2t64
  - libpulse0
  - libxkbcommon0
write_files:
  - path: /etc/lightdm/lightdm.conf.d/50-projectai-autologin.conf
    owner: root:root
    permissions: '0644'
    content: |
      [Seat:*]
      autologin-user=projectai
      autologin-user-timeout=0
      user-session=xfce
  - path: /etc/sudoers.d/projectai
    owner: root:root
    permissions: '0440'
    content: |
      projectai ALL=(ALL) NOPASSWD:ALL
  - path: /home/projectai/Desktop/Firefox.desktop
    owner: projectai:projectai
    permissions: '0755'
    content: |
      [Desktop Entry]
      Type=Application
      Name=Firefox Web Browser
      Exec=/snap/bin/firefox %u
      Icon=firefox
      Terminal=false
      Categories=Network;WebBrowser;
  - path: /home/projectai/Desktop/Godot.desktop
    owner: projectai:projectai
    permissions: '0755'
    content: |
      [Desktop Entry]
      Type=Application
      Name=Godot Engine 4.7.2
      Exec=/usr/local/bin/godot --editor
      Terminal=false
      Categories=Development;IDE;
runcmd:
  - [systemctl, enable, ssh]
  - [systemctl, enable, lightdm]
  - [systemctl, set-default, graphical.target]
  - [bash, -lc, 'mkdir -p /home/projectai/ProjectAI/incoming /home/projectai/ProjectAI/outgoing /home/projectai/Projects && chown -R projectai:projectai /home/projectai/ProjectAI /home/projectai/Projects']
  - [bash, -lc, 'for i in $(seq 1 90); do snap wait system seed.loaded && break || sleep 2; done; if ! snap list firefox >/dev/null 2>&1; then snap install firefox; fi']
  - [bash, -lc, 'set -e; mkdir -p /opt/godot; cd /opt/godot; curl -fL --retry 3 https://github.com/godotengine/godot/releases/download/4.7.2-stable/Godot_v4.7.2-stable_linux.x86_64.zip -o godot.zip; echo "cadd3204e728a35d3f13adb7fd0d7902636b79f6b95c40c265eb73b6c35329e4  godot.zip" | sha256sum -c -; unzip -oq godot.zip; install -m 0755 Godot_v4.7.2-stable_linux.x86_64 /usr/local/bin/godot; rm -f godot.zip; godot --version']
  - [bash, -lc, 'mkdir -p /home/projectai/Desktop /home/projectai/Projects && chown -R projectai:projectai /home/projectai/Desktop /home/projectai/Projects']
  - [systemctl, restart, ssh]
  - [systemctl, restart, lightdm]
final_message: Project AI virtual computer is ready.
'''
        meta_data = "instance-id: projectai-vm-ubuntu-noble-v1\nlocal-hostname: projectai-vm\n"
        self.seed_dir.mkdir(parents=True, exist_ok=True)
        (self.seed_dir / "user-data").write_text(user_data, "utf-8")
        (self.seed_dir / "meta-data").write_text(meta_data, "utf-8")

    @_trace_vm_method()
    def prepare(self, memory_mb: int = 4096, cpu_count: int = 2, disk_gb: int = 40,
                network_enabled: bool = False, progress=None) -> None:
        # Install QEMU, fetch a verified Ubuntu cloud image and prepare first-boot provisioning.
        with self._provision_lock:
            self.configure(
                self._custom_qemu_binary, memory_mb, cpu_count, disk_gb, network_enabled,
                iso_path=self._custom_iso_path, boot_mode=self._boot_mode, boot_from_iso=self._boot_from_iso
            )
            self.diagnostics.write("INFO", "prepare.configuration", {
                "memory_mb": self._memory_mb, "cpu_count": self._cpu_count,
                "disk_gb": self._disk_gb, "network_enabled": self._network_enabled,
                "boot_mode": self._boot_mode, "boot_from_iso": self._boot_from_iso,
                "manual_qemu": self._custom_qemu_binary,
                "manual_iso": self._custom_iso_path,
            })
            self._emit_progress(progress, "Проверяю виртуализацию и системные компоненты…")
            self._qemu_binary, qemu_img = self.ensure_qemu_ready(progress)
            self.diagnostics.write("INFO", "prepare.qemu_ready", {
                "qemu_binary": self._qemu_binary, "qemu_img": qemu_img,
                "qemu_data_dir": self._qemu_data_dir,
            })
            self.ensure_screen_ocr_installed(progress)
            self.diagnostics.write("INFO", "prepare.ocr_ready", {"tesseract": self._tesseract_binary})
            if not self.base_image_path.is_file():
                self.ensure_ubuntu_image(progress)
            self.diagnostics.write("INFO", "prepare.cloud_image_checked", {
                "exists": self.base_image_path.is_file(),
                "size_bytes": self.base_image_path.stat().st_size if self.base_image_path.is_file() else None,
            })
            # The automatic managed VM boots directly from the verified Ubuntu
            # Cloud Image. The 4+ GiB installer ISO is downloaded only for the
            # explicitly selected manual mode with "boot from ISO" enabled.
            needs_manual_iso = self._boot_mode == "manual" and self._boot_from_iso
            if needs_manual_iso and not self._custom_iso_path and (
                not self.default_iso_path.is_file() or self.default_iso_path.stat().st_size <= 1_000_000_000
            ):
                self.ensure_ubuntu_iso(progress)
            marker = self.root / "auto_image_created.json"
            marker_data = {}
            if marker.is_file():
                try:
                    marker_data = json.loads(marker.read_text("utf-8"))
                except (OSError, ValueError):
                    marker_data = {}
            if self.disk_path.is_file() and not marker.is_file():
                backup = self.root / f"system-legacy-{int(time.time())}.qcow2"
                self.disk_path.replace(backup)
                self._emit_progress(progress, f"Старый виртуальный диск сохранён как {backup.name}; создаю новую автоматическую VM.")
            actual_disk_gb = int(marker_data.get("disk_gb", 0) or 0)
            if not self.disk_path.is_file():
                self._emit_progress(progress, "Создаю постоянный виртуальный диск из Ubuntu cloud image…")
                shutil.copy2(self.base_image_path, self.disk_path)
                result = subprocess.run([qemu_img, "resize", str(self.disk_path), f"{self._disk_gb}G"],
                                        capture_output=True, text=True, timeout=120, check=False)
                if result.returncode != 0:
                    raise VMError((result.stderr or result.stdout or "qemu-img resize failed")[-1600:])
                actual_disk_gb = self._disk_gb
            elif self._disk_gb > actual_disk_gb:
                self._emit_progress(progress, f"Расширяю виртуальный диск до {self._disk_gb} ГБ…")
                result = subprocess.run([qemu_img, "resize", str(self.disk_path), f"{self._disk_gb}G"],
                                        capture_output=True, text=True, timeout=120, check=False)
                if result.returncode != 0:
                    raise VMError((result.stderr or result.stdout or "qemu-img resize failed")[-1600:])
                actual_disk_gb = self._disk_gb
            elif actual_disk_gb <= 0:
                # Preserve an existing disk if an older marker is incomplete; never shrink it.
                actual_disk_gb = max(self._disk_gb, 40)
            if self._disk_gb < actual_disk_gb:
                self._emit_progress(progress, f"Существующий диск {actual_disk_gb} ГБ не уменьшается автоматически, чтобы не потерять данные.")
            marker.write_text(json.dumps({
                "image": "Ubuntu 24.04 LTS noble cloud image",
                "installer_iso": str(self.default_iso_path),
                "created_at": marker_data.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "disk_gb": actual_disk_gb
            }, ensure_ascii=False, indent=2), "utf-8")
            self._write_cloud_init_seed()
            self.diagnostics.write("INFO", "prepare.disk_and_cloud_init_ready", {
                "disk_path": str(self.disk_path), "disk_exists": self.disk_path.is_file(),
                "disk_size_bytes": self.disk_path.stat().st_size if self.disk_path.is_file() else None,
                "cloud_init_user_data_bytes": (self.seed_dir / "user-data").stat().st_size,
                "cloud_init_meta_data_bytes": (self.seed_dir / "meta-data").stat().st_size,
                "auto_image_created": str(marker),
                "marker": marker_data,
            })
            self._prepared = True
            if self._boot_mode == "automatic":
                self._emit_progress(
                    progress,
                    "Автоматический режим: загрузочный диск Ubuntu Cloud Image подготовлен; установочный ISO не используется."
                )
            elif self._boot_from_iso:
                selected_iso = self.selected_iso_path()
                self._emit_progress(
                    progress,
                    "Ручной режим: загрузка с ISO " + (Path(selected_iso).name if selected_iso else "не выбран")
                )
            else:
                self._emit_progress(progress, "Ручной режим: загрузка с существующего виртуального диска.")
            self._emit_progress(progress, "Подготовка виртуального компьютера завершена.")

    def create_disk(self, disk_gb: int | None = None) -> Path:
        self.prepare(disk_gb=int(disk_gb or self._disk_gb))
        return self.disk_path

    @_trace_vm_method()
    def start(self, network_enabled: bool | None = None) -> None:
        with self._lock:
            if self.is_running():
                return
            self._qemu_binary, _qemu_img = self.ensure_qemu_ready(
                progress=lambda message: self._emit_progress(None, message)
            )
            if not (self.seed_dir / "user-data").is_file() or not (self.seed_dir / "meta-data").is_file():
                raise VMError("Виртуальный компьютер ещё не подготовлен. Вызови prepare() перед start().")
            if self._boot_mode == "manual":
                qemu_img = self.find_qemu_img(self._qemu_binary)
                selected_iso = self.selected_iso_path()
                if not self.manual_disk_path.is_file() and not selected_iso:
                    raise VMError("Для ручной системы сначала выбери Linux ISO. Отдельный виртуальный диск будет создан автоматически.")
                if not qemu_img:
                    raise VMError("Не найден qemu-img для создания отдельного диска ручной системы.")
                if not self.manual_disk_path.is_file():
                    result = subprocess.run(
                        [qemu_img, "create", "-f", "qcow2", str(self.manual_disk_path), f"{self._disk_gb}G"],
                        capture_output=True, text=True, timeout=120, check=False
                    )
                    if result.returncode != 0:
                        raise VMError((result.stderr or result.stdout or "Не удалось создать отдельный диск ручной системы")[-1200:])
                else:
                    info = subprocess.run(
                        [qemu_img, "info", "--output=json", str(self.manual_disk_path)],
                        capture_output=True, text=True, timeout=60, check=False
                    )
                    if info.returncode == 0:
                        try:
                            current_size = int(json.loads(info.stdout).get("virtual-size", 0))
                        except (ValueError, TypeError, json.JSONDecodeError):
                            current_size = 0
                        requested_size = self._disk_gb * 1024 * 1024 * 1024
                        if current_size and requested_size > current_size:
                            grown = subprocess.run(
                                [qemu_img, "resize", str(self.manual_disk_path), f"{self._disk_gb}G"],
                                capture_output=True, text=True, timeout=120, check=False
                            )
                            if grown.returncode != 0:
                                raise VMError((grown.stderr or grown.stdout or "Не удалось расширить отдельный диск ручной системы")[-1200:])
                if self._boot_from_iso and not selected_iso:
                    raise VMError("Для загрузки из ISO сначала выбери Linux ISO или вернись к автоматической Ubuntu.")
                active_disk = self.manual_disk_path
            else:
                if not self.disk_path.is_file():
                    raise VMError("Автоматический диск Ubuntu ещё не подготовлен. Вызови prepare() перед start().")
                active_disk = self.disk_path
            self.qmp_port = self._free_port()
            self.ssh_port = self._free_port({self.qmp_port})
            command = [self._qemu_binary]
            if self._qemu_data_dir and Path(self._qemu_data_dir).is_dir():
                command.extend(["-L", self._qemu_data_dir])
            command.extend([
                "-name", "ProjectAI-Linux-Sandbox",
                "-machine", "q35,accel=whpx:tcg" if os.name == "nt" else "q35,accel=kvm:tcg",
                "-cpu", "max", "-smp", str(self._cpu_count), "-m", str(self._memory_mb),
                "-drive", f"file={active_disk},if=virtio,format=qcow2",
                "-vga", "std", "-device", "usb-tablet", "-display", "none",
                "-qmp", f"tcp:127.0.0.1:{self.qmp_port},server=on,wait=off",
                *_qemu_boot_arguments(self._boot_mode, self._boot_from_iso),
                "-no-reboot", "-no-shutdown",
            ])
            if self._boot_mode == "automatic":
                seed_options = json.dumps({
                    "driver": "vvfat",
                     "node-name": "projectai-cidata",
                     "dir": str(self.seed_dir.resolve()),
                     "label": "CIDATA",
                     "rw": False,
                     "read-only": True,
                }, ensure_ascii=False, separators=(",", ":"))
                command.extend([
                    "-blockdev", seed_options,
                    "-device", "virtio-blk-pci,drive=projectai-cidata",
                ])
            if self._boot_mode == "manual" and self._boot_from_iso:
                selected_iso = self.selected_iso_path()
                if not selected_iso:
                    raise VMError("Для ручной загрузки с ISO не выбран установочный образ.")
                command.extend(["-cdrom", str(Path(selected_iso).resolve())])
            active_network = self._network_enabled if network_enabled is None else bool(network_enabled)
            net_restrict = "off" if active_network else "on"
            command.extend([
                "-netdev", f"user,id=net0,restrict={net_restrict},hostfwd=tcp:127.0.0.1:{self.ssh_port}-:22",
                "-device", "virtio-net-pci,netdev=net0",
            ])
            self.diagnostics.write("INFO", "qemu.launch.command", {
                "binary": self._qemu_binary, "argv": command[1:],
                "active_disk": str(active_disk), "boot_mode": self._boot_mode,
                "boot_from_iso": self._boot_from_iso,
                "boot_arguments": _qemu_boot_arguments(self._boot_mode, self._boot_from_iso),
                "network_enabled": active_network,
                "network_restrict": net_restrict, "qmp_port": self.qmp_port,
                "ssh_forward_port": self.ssh_port, "memory_mb": self._memory_mb,
                "cpu_count": self._cpu_count, "qemu_log": str(self.log_path),
            })
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = self.log_path.open("ab")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                qemu_env = self._qemu_runtime_environment(self._qemu_binary)
                qemu_cwd = str(Path(self._qemu_binary).resolve().parent)
                self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log_handle,
                                                stderr=subprocess.STDOUT, cwd=qemu_cwd, env=qemu_env,
                                                creationflags=creationflags, close_fds=(os.name != "nt"))
            except Exception as exc:
                log_handle.close()
                self.process = None
                self.diagnostics.exception("qemu_process_start", exc, {
                    "binary": self._qemu_binary, "working_directory": qemu_cwd,
                })
                raise
            log_handle.close()
            self.diagnostics.write("INFO", "qemu.process.started", {
                "pid": self.process.pid, "poll": self.process.poll(),
                "qemu_log": str(self.log_path),
            })
            self._runtime_network_enabled = active_network
            self._runtime_ssh_enabled = True
            self._runtime_started_epoch = time.time()

    @_trace_vm_method()
    def wait_for_guest_ready(self, timeout: int = 3600, progress=None) -> None:
        deadline = time.monotonic() + max(60, int(timeout))
        last_report = 0.0
        last_error = None
        attempt = 0
        self.diagnostics.write("INFO", "cloud_init.wait.begin", {"timeout_seconds": timeout, "username": self.guest_username})
        while time.monotonic() < deadline:
            attempt += 1
            if not self.is_running():
                self.diagnostics.write("ERROR", "cloud_init.qemu_exited", {
                    "attempt": attempt, "return_code": self.process.poll() if self.process else None,
                }, flush=True)
                self.collect_diagnostic_artifacts("QEMU exited while waiting for cloud-init")
                raise VMError("Виртуальная машина завершилась во время первой настройки. Проверь qemu.log.")
            try:
                status = self.run_command("cloud-init status --wait", self.guest_username, "",
                                          timeout=min(1800, max(30, int(deadline - time.monotonic()))), use_sudo=False)
                self.diagnostics.write("INFO" if status["return_code"] == 0 else "WARNING", "cloud_init.status", {
                    "attempt": attempt, "return_code": status["return_code"],
                    "duration_seconds": status.get("duration"),
                    "stdout": (status.get("stdout") or "")[-6000:],
                    "stderr": (status.get("stderr") or "")[-6000:],
                }, flush=(status["return_code"] != 0))
                if status["return_code"] != 0:
                    raise VMError((status["stderr"] or status["stdout"] or "cloud-init failed")[-1200:])
                check = self.run_command("test -x /snap/bin/firefox; test -x /usr/local/bin/godot; test -d /home/projectai/Projects",
                                         self.guest_username, "", timeout=30, use_sudo=False)
                self.diagnostics.write("INFO" if check["return_code"] == 0 else "WARNING", "cloud_init.required_files_check", {
                    "return_code": check["return_code"], "stdout": (check.get("stdout") or "")[-4000:],
                    "stderr": (check.get("stderr") or "")[-4000:],
                }, flush=(check["return_code"] != 0))
                if check["return_code"] != 0:
                    raise VMError("Cloud-init завершился, но Firefox, Godot 4.7.2 или рабочие папки пока не найдены.")
                self.provision_marker.write_text(json.dumps({
                    "ready": True, "username": self.guest_username,
                    "image": "ubuntu-noble-cloudimg-amd64", "ready_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                }, ensure_ascii=False, indent=2), "utf-8")
                self._emit_progress(progress, "Linux, XFCE, Firefox, Godot 4.7.2 и инструменты разработки готовы.")
                return
            except Exception as exc:
                last_error = exc
                if attempt == 1 or attempt % 5 == 0:
                    self.diagnostics.write("WARNING", "cloud_init.wait.retry", {
                        "attempt": attempt, "exception_type": type(exc).__name__, "message": str(exc),
                        "qemu_running": self.is_running(),
                    })
                if time.monotonic() - last_report > 12:
                    self._emit_progress(progress, "Ожидаю завершения первой настройки Linux…")
                    last_report = time.monotonic()
                time.sleep(3)
        self.diagnostics.write("ERROR", "cloud_init.wait.timeout", {
            "timeout_seconds": timeout, "attempts": attempt,
            "last_error_type": type(last_error).__name__ if last_error else None,
            "last_error": str(last_error) if last_error else None,
        }, flush=True)
        self.collect_diagnostic_artifacts("cloud-init timeout")
        raise VMError(f"Linux не завершил первоначальную настройку за {timeout} секунд: {last_error}")

    def is_guest_provisioned(self) -> bool:
        try:
            payload = json.loads(self.provision_marker.read_text("utf-8"))
            return bool(payload.get("ready")) and payload.get("username") == self.guest_username
        except Exception:
            return False

    def set_guest_resolution(self, width: int, height: int) -> dict[str, Any]:
        """Change the guest XFCE/Xorg display mode without changing the host window size."""
        width = int(width)
        height = int(height)
        if not (800 <= width <= 3840 and 600 <= height <= 2160):
            raise VMError("Разрешение должно находиться в пределах 800×600–3840×2160.")
        mode = f"{width}x{height}"
        mode_name = f"ProjectAI_{width}x{height}_60"
        # Width and height are validated integers before they are inserted into the shell script.
        command = (
            "set -eu; export DISPLAY=:0; export XAUTHORITY=/home/projectai/.Xauthority; "
            "OUT=$(xrandr --query | awk '$2 == \"connected\" {print $1; exit}'); "
            "[ -n \"$OUT\" ] || { echo 'Не найден подключённый X11-дисплей'; exit 2; }; "
            f"MODE={shlex.quote(mode)}; MODE_NAME={shlex.quote(mode_name)}; "
            "if ! xrandr --query | grep -Fq \"$MODE\"; then "
            f"MODEL_LINE=$(cvt {width} {height} 60 2>/dev/null | sed -n 's/^Modeline \"[^\"]*\" //p'); "
            "[ -n \"$MODEL_LINE\" ] || { echo 'Не удалось создать modeline'; exit 3; }; "
            "set -- $MODEL_LINE; xrandr --newmode \"$MODE_NAME\" \"$@\" 2>/dev/null || true; "
            "xrandr --addmode \"$OUT\" \"$MODE_NAME\" 2>/dev/null || true; MODE=$MODE_NAME; fi; "
            "xrandr --output \"$OUT\" --mode \"$MODE\"; xrandr --query | head -n 8"
        )
        result = self.run_command(command, self.guest_username, "", timeout=25, use_sudo=False)
        if result["return_code"] != 0:
            raise VMError((result["stderr"] or result["stdout"] or "Не удалось изменить разрешение гостевого экрана.")[-1200:])
        return result

    def open_firefox(self) -> None:
        result = self.run_command(
            "mkdir -p /home/projectai/.cache/projectai; "
            "(DISPLAY=:0 XAUTHORITY=/home/projectai/.Xauthority nohup /snap/bin/firefox --new-window about:blank "
            ">/home/projectai/.cache/projectai/firefox.log 2>&1 </dev/null &)",
            self.guest_username, "", timeout=20, use_sudo=False
        )
        if result["return_code"] != 0:
            raise VMError((result["stderr"] or result["stdout"] or "Не удалось открыть Firefox")[-1200:])

    def open_godot(self, project_path: str | None = None) -> None:
        if project_path:
            guest_path = str(project_path)
            if not guest_path.startswith("/home/projectai/Projects/"):
                raise VMError("Godot может открывать проекты только внутри /home/projectai/Projects.")
            target = f"--path {shlex.quote(guest_path)}"
        else:
            target = "--editor"
        command = (
            "mkdir -p /home/projectai/.cache/projectai; "
            f"(DISPLAY=:0 XAUTHORITY=/home/projectai/.Xauthority nohup /usr/local/bin/godot {target} "
            ">/home/projectai/.cache/projectai/godot.log 2>&1 </dev/null &)"
        )
        result = self.run_command(command, self.guest_username, "", timeout=25, use_sudo=False)
        if result["return_code"] != 0:
            raise VMError((result["stderr"] or result["stdout"] or "Не удалось открыть Godot")[-1200:])

    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    @_trace_vm_method()
    def stop(self, graceful: bool = True) -> None:
        with self._lock:
            self.diagnostics.write("INFO", "qemu.stop.request", {
                "graceful": bool(graceful), "is_running": self.is_running(),
                "pid": self.process.pid if self.process else None,
            })
            if not self.is_running():
                self._close_qmp()
                self._runtime_started_epoch = 0.0
                self._runtime_network_enabled = None
                self._runtime_ssh_enabled = False
                return
            if graceful:
                try:
                    self.qmp().execute("system_powerdown")
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and self.is_running():
                        time.sleep(0.2)
                except Exception:
                    pass
            if self.is_running():
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            self._close_qmp()
            self._runtime_network_enabled = None
            self._runtime_ssh_enabled = False
            self._runtime_started_epoch = 0.0
            self.diagnostics.write("INFO", "qemu.stop.complete", {
                "return_code": self.process.returncode if self.process else None,
            })
            self.collect_diagnostic_artifacts("VM stopped")

    def _close_qmp(self) -> None:
        if self._qmp is not None:
            self._qmp.close()
            self._qmp = None

    @_trace_vm_method()
    def qmp(self) -> QMPClient:
        if not self.is_running() or not self.qmp_port:
            raise VMError("Виртуальный компьютер не запущен.")
        if self._qmp is None:
            last_error = None
            for _ in range(10):
                try:
                    self._qmp = QMPClient("127.0.0.1", self.qmp_port, timeout=1.2)
                    break
                except OSError as exc:
                    last_error = exc
                    time.sleep(0.15)
            if self._qmp is None:
                raise VMError(f"Не удалось подключиться к монитору QEMU: {last_error}")
        return self._qmp

    @_trace_vm_method(log_start=False, log_success=False)
    def capture_screen(self, retain_until_released: bool = False) -> Path:
        frame = self.root / f"screen_{uuid.uuid4().hex}.ppm"
        frame_posix = frame.as_posix().replace('"', '\\"')
        command = f'screendump "{frame_posix}"'
        self.qmp().execute("human-monitor-command", {"command-line": command})
        if not frame.is_file() or frame.stat().st_size < 32:
            raise VMError("QEMU не создал снимок экрана. Проверь графический адаптер гостевой ОС.")
        # AI OCR owns its temporary frame until it has copied it. The faster
        # user preview must not evict that frame while both threads are active.
        if not retain_until_released:
            self._last_frames.append(frame)
            while len(self._last_frames) > 2:
                old = self._last_frames.pop(0)
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
        return frame

    @_trace_vm_method(log_start=False, log_success=False)
    def observe_screen_ocr(self, max_dimension: int = 1280) -> dict[str, Any]:
        """Capture one current guest frame and convert visible text to OCR boxes.

        The latest PPM frame is kept locally in ai_screen/latest.ppm. The built-in Project AI
        Scratch model is text-only, so the agent consumes this OCR representation
        rather than raw image pixels. Capture frequency is controlled by the UI
        monitor (target: one observation per second).
        """
        with self._screen_observation_lock:
            if not self.is_running():
                raise VMError("Виртуальный компьютер не запущен.")
            ocr_started = time.monotonic()
            tesseract = self._tesseract_binary
            if not tesseract or not Path(tesseract).is_file():
                tesseract = str(self.ensure_screen_ocr_installed())
            tessdata = Path(tesseract).parent.parent / "share" / "tessdata"
            if not tessdata.is_dir():
                raise VMError("Не найдена папка языковых данных Tesseract OCR.")

            capture_started_epoch = time.time()
            frame = self.capture_screen(retain_until_released=True)
            try:
                # QEMU screendump produces P6 PPM, which Tesseract/Leptonica can
                # read directly. Avoid making Pillow a hidden prerequisite for AI OCR.
                with frame.open("rb") as handle:
                    header = handle.read(512)
                tokens: list[bytes] = []
                index = 0
                while len(tokens) < 4 and index < len(header):
                    while index < len(header):
                        if header[index:index + 1] in b" \t\r\n\v\f":
                            index += 1
                            continue
                        if header[index:index + 1] == b"#":
                            while index < len(header) and header[index:index + 1] not in (b"\r", b"\n"):
                                index += 1
                            continue
                        break
                    begin = index
                    while index < len(header) and header[index:index + 1] not in b" \t\r\n\v\f#":
                        index += 1
                    if begin == index:
                        break
                    tokens.append(header[begin:index])
                if len(tokens) != 4 or tokens[0] != b"P6" or tokens[3] != b"255":
                    raise VMError("QEMU создал снимок экрана в неожиданном формате PPM.")
                original_width, original_height = int(tokens[1]), int(tokens[2])
                if original_width <= 0 or original_height <= 0:
                    raise VMError("QEMU сообщил некорректное разрешение снимка экрана.")
                self._last_screen_size = (original_width, original_height)
                self.ai_screen_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(frame, self.ai_screen_image_path)
            except Exception as exc:
                raise VMError(f"Не удалось подготовить снимок экрана для ИИ: {type(exc).__name__}: {exc}") from exc
            finally:
                try:
                    frame.unlink(missing_ok=True)
                except OSError:
                    pass

            languages = []
            if (tessdata / "eng.traineddata").is_file():
                languages.append("eng")
            if (tessdata / "rus.traineddata").is_file():
                languages.append("rus")
            language_arg = "+".join(languages) or "eng"
            env = self._qemu_runtime_environment(tesseract)
            env["TESSDATA_PREFIX"] = str(tessdata)
            try:
                result = subprocess.run(
                    [tesseract, str(self.ai_screen_image_path), "stdout", "--tessdata-dir", str(tessdata),
                     "-l", language_arg, "--oem", "1", "--psm", "11", "tsv"],
                    capture_output=True, text=True, errors="replace", timeout=18,
                    cwd=str(Path(tesseract).parent), env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise VMError("Распознавание экрана превысило лимит 18 секунд.") from exc
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "Tesseract завершился с ошибкой.")[-1000:]
                raise VMError("Не удалось распознать текст экрана: " + detail)

            scale_x = 1.0
            scale_y = 1.0
            grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
            try:
                rows = csv.DictReader(io.StringIO(result.stdout), delimiter="\t")
                for row in rows:
                    if row.get("level") != "5":
                        continue
                    text_value = " ".join(str(row.get("text", "")).split()).strip()
                    try:
                        confidence = float(row.get("conf", "-1"))
                        left = int(row.get("left", 0)); top = int(row.get("top", 0))
                        width = int(row.get("width", 0)); height = int(row.get("height", 0))
                    except (TypeError, ValueError):
                        continue
                    if not text_value or confidence < 20 or width <= 0 or height <= 0:
                        continue
                    key = (str(row.get("page_num", "1")), str(row.get("block_num", "0")),
                           str(row.get("par_num", "0")), str(row.get("line_num", "0")))
                    item = grouped.setdefault(key, {
                        "text": [], "left": left, "top": top,
                        "right": left + width, "bottom": top + height, "confidence": [],
                    })
                    item["text"].append(text_value)
                    item["left"] = min(item["left"], left)
                    item["top"] = min(item["top"], top)
                    item["right"] = max(item["right"], left + width)
                    item["bottom"] = max(item["bottom"], top + height)
                    item["confidence"].append(confidence)
            except Exception as exc:
                raise VMError(f"Не удалось разобрать результат OCR: {exc}") from exc

            lines = []
            for item in grouped.values():
                text_value = " ".join(item["text"]).strip()
                if not text_value:
                    continue
                left = int(round(item["left"] * scale_x))
                top = int(round(item["top"] * scale_y))
                right = int(round(item["right"] * scale_x))
                bottom = int(round(item["bottom"] * scale_y))
                lines.append({
                    "text": text_value[:300],
                    "x": max(0, min(original_width - 1, (left + right) // 2)),
                    "y": max(0, min(original_height - 1, (top + bottom) // 2)),
                    "left": left, "top": top, "width": max(1, right - left), "height": max(1, bottom - top),
                    "confidence": round(sum(item["confidence"]) / max(1, len(item["confidence"])), 1),
                })
            lines.sort(key=lambda item: (item["top"], item["left"]))
            captured_epoch = time.time()
            captured_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(captured_epoch))
            text_lines = [
                f"[{index}] x={item['x']} y={item['y']} box={item['left']},{item['top']},{item['width']},{item['height']} "
                f"confidence={item['confidence']}: {item['text']}"
                for index, item in enumerate(lines[:100], 1)
            ]
            observation = {
                "captured_at": captured_at, "captured_epoch": captured_epoch,
                "capture_started_epoch": capture_started_epoch,
                "width": int(original_width), "height": int(original_height),
                "image_path": str(self.ai_screen_image_path), "ocr_language": language_arg,
                "vision_mode": "ocr_text_and_bounding_boxes_only",
                "lines": lines[:100], "ocr_text": "\n".join(text_lines)[:18000],
            }
            temporary = self.ai_screen_observation_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(observation, ensure_ascii=False, indent=2), "utf-8")
            os.replace(temporary, self.ai_screen_observation_path)
            self._diagnostic_ocr_success_count += 1
            # Keep the 1 FPS monitor from producing an unbounded success log.
            # Record the first good frame and then one heartbeat per minute.
            if self._diagnostic_ocr_success_count == 1 or self._diagnostic_ocr_success_count % 60 == 0:
                self.diagnostics.write("DEBUG", "screen.ocr.success", {
                    "captured_at": captured_at, "width": original_width, "height": original_height,
                    "ocr_language": language_arg, "recognized_lines": len(lines),
                    "observation_count": self._diagnostic_ocr_success_count,
                    "duration_seconds": round(time.monotonic() - ocr_started, 3),
                })
            return observation

    def read_latest_screen_observation(self, max_age_seconds: float = 3.0) -> dict[str, Any] | None:
        """Return the last 1-FPS monitor observation if it is still fresh."""
        try:
            payload = json.loads(self.ai_screen_observation_path.read_text("utf-8"))
            captured_epoch = float(payload.get("captured_epoch", 0.0))
            if captured_epoch <= 0 or (self._runtime_started_epoch and captured_epoch < self._runtime_started_epoch):
                return None
            age = max(0.0, time.time() - captured_epoch)
            if age > max(0.0, float(max_age_seconds)):
                return None
            return payload if isinstance(payload, dict) else None
        except Exception:
            return None

    def click_screen_pixels(self, x: int, y: int, button: str = "left", width: int | None = None, height: int | None = None) -> None:
        observation = self.read_latest_screen_observation(max_age_seconds=10.0)
        screen_width = int(width or (observation or {}).get("width") or (self._last_screen_size or (0, 0))[0])
        screen_height = int(height or (observation or {}).get("height") or (self._last_screen_size or (0, 0))[1])
        if screen_width <= 0 or screen_height <= 0:
            raise VMError("Сначала получи снимок экрана, чтобы определить разрешение гостевой системы.")
        x = int(x); y = int(y)
        if not (0 <= x < screen_width and 0 <= y < screen_height):
            raise VMError(f"Координаты ({x}, {y}) находятся за пределами экрана {screen_width}×{screen_height}.")
        button = str(button).lower()
        if button not in {"left", "right", "middle"}:
            raise VMError("Поддерживаются только кнопки мыши: left, right, middle.")
        absolute_x = int(round(x / max(1, screen_width - 1) * 32767))
        absolute_y = int(round(y / max(1, screen_height - 1) * 32767))
        self.send_mouse(absolute_x, absolute_y, button, True)
        time.sleep(0.04)
        self.send_mouse(absolute_x, absolute_y, button, False)

    def press_key(self, qcode: str) -> None:
        """Send one allow-listed QEMU key code or a short modifier chord."""
        raw = str(qcode).strip().lower()
        aliases = {"enter": "ret", "return": "ret", "escape": "esc", "pageup": "pgup", "pagedown": "pgdn", "space": "spc"}
        allowed = {"ret", "tab", "esc", "space", "spc", "backspace", "delete", "shift", "ctrl", "alt",
                   "left", "right", "up", "down", "home", "end", "pgup", "pgdn",
                   "insert", "print", "pause", "minus", "equal", "comma", "dot", "slash",
                   "semicolon", "apostrophe", "bracket_left", "bracket_right", "backslash", "grave_accent"}
        allowed.update(chr(code) for code in range(ord("a"), ord("z") + 1))
        allowed.update(str(number) for number in range(10))
        allowed.update(f"f{number}" for number in range(1, 13))
        keys = [aliases.get(part.strip(), part.strip()) for part in raw.split("+")]
        if not keys or len(keys) > 3 or any(not key or key not in allowed for key in keys):
            raise VMError("Клавиша или комбинация не входит в список поддерживаемых безопасных QEMU key codes.")
        pressed: list[str] = []
        try:
            for key in keys:
                self.send_key(key, True)
                pressed.append(key)
            time.sleep(0.045)
        finally:
            for key in reversed(pressed):
                try:
                    self.send_key(key, False)
                except Exception:
                    pass

    def type_text(self, text: str, max_chars: int = 2000) -> int:
        """Type conservative US-layout ASCII text into the guest through QMP."""
        value = str(text)
        if not value or len(value) > max_chars:
            raise VMError(f"Текст для ввода должен содержать от 1 до {max_chars} символов.")
        plain = {" ": "spc", "\n": "ret", "\t": "tab", "\b": "backspace",
                 "-": "minus", "=": "equal", ",": "comma", ".": "dot", "/": "slash",
                 ";": "semicolon", "'": "apostrophe", "[": "bracket_left", "]": "bracket_right",
                 "\\": "backslash", "`": "grave_accent"}
        shifted = {
            "!": ("1", True), "@": ("2", True), "#": ("3", True), "$": ("4", True),
            "%": ("5", True), "^": ("6", True), "&": ("7", True), "*": ("8", True),
            "(": ("9", True), ")": ("0", True), "_": ("minus", True), "+": ("equal", True),
            ":": ("semicolon", True), '"': ("apostrophe", True), "<": ("comma", True),
            ">": ("dot", True), "?": ("slash", True), "{": ("bracket_left", True),
            "}": ("bracket_right", True), "|": ("backslash", True), "~": ("grave_accent", True),
        }
        typed = 0
        for char in value:
            if char in plain:
                self.press_key(plain[char])
            elif "a" <= char <= "z" or "0" <= char <= "9":
                self.press_key(char)
            elif "A" <= char <= "Z":
                self.press_key("shift+" + char.lower())
            elif char in shifted:
                key, use_shift = shifted[char]
                self.press_key("shift+" + key if use_shift else key)
            else:
                raise VMError(
                    f"Символ {char!r} не поддерживается безопасным вводом через US-клавиатуру. "
                    "Используй латиницу/цифры или команду vm_shell для ввода Unicode в гостевой Linux."
                )
            typed += 1
        return typed

    def send_key(self, qcode: str, down: bool = True) -> None:
        self.qmp().execute("input-send-event", {"events": [{"type": "key", "data": {
            "down": bool(down), "key": {"type": "qcode", "data": str(qcode)}}}]})

    def send_mouse(self, axis_x: int, axis_y: int, button: str | None = None, down: bool = True) -> None:
        events = [
            {"type": "abs", "data": {"axis": "x", "value": max(0, min(32767, int(axis_x)))}},
            {"type": "abs", "data": {"axis": "y", "value": max(0, min(32767, int(axis_y)))}}
        ]
        if button:
            events.append({"type": "btn", "data": {"down": bool(down), "button": button}})
        self.qmp().execute("input-send-event", {"events": events})

    @_trace_vm_method()
    def ssh_client(self, username: str, password: str, port: int | None = None):
        try:
            import paramiko
        except ImportError as exc:
            raise VMError("Для управления гостевой Linux через SSH нужен компонент Paramiko. Установи дополнительные компоненты Project AI.") from exc
        if not self.is_running():
            raise VMError("Сначала запусти виртуальный компьютер.")
        if not self._runtime_ssh_enabled:
            raise VMError("У запущенной VM не активен локальный SSH-канал управления. Перезапусти виртуальный компьютер.")
        client = paramiko.SSHClient()
        known_hosts = self.root / "known_hosts"
        if known_hosts.exists():
            client.load_host_keys(str(known_hosts))
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            key = paramiko.Ed25519Key.from_private_key_file(str(self.ssh_private_key_path))
            client.connect("127.0.0.1", port=int(port or self.ssh_port or 2222), username=username,
                           pkey=key, timeout=6, banner_timeout=6, auth_timeout=6,
                           allow_agent=False, look_for_keys=False, password=None)
        except Exception:
            client.close()
            raise
        try:
            client.save_host_keys(str(known_hosts))
        except Exception:
            pass
        return client

    @_trace_vm_method()
    def run_command(self, command: str, username: str, password: str, timeout: int = 300,
                    use_sudo: bool = True, max_output_bytes: int = 512 * 1024) -> dict[str, Any]:
        command = str(command).strip()
        if not command or len(command) > 12000:
            raise VMError("Команда пуста или превышает ограничение длины 12 000 символов.")
        timeout = max(1, min(int(timeout), 1800))
        wrapped = command
        if use_sudo:
            wrapped = "sudo -n -- sh -lc " + shlex.quote(command)
        command_fingerprint = hashlib.sha256(command.encode("utf-8", errors="replace")).hexdigest()[:16]
        self.diagnostics.write("INFO", "guest.command.begin", {
            "username": username, "command_length": len(command),
            "command_sha256_prefix": command_fingerprint, "timeout_seconds": timeout,
            "use_sudo": bool(use_sudo),
        })
        client = self.ssh_client(username, password)
        try:
            _stdin, stdout, stderr = client.exec_command(wrapped, timeout=timeout, get_pty=False)
            channel = stdout.channel
            start = time.monotonic()
            out = bytearray()
            err = bytearray()
            while not channel.exit_status_ready():
                while channel.recv_ready():
                    out.extend(channel.recv(32768))
                    if len(out) > max_output_bytes:
                        channel.close()
                        raise VMError("Вывод команды превысил лимит 512 КБ.")
                while channel.recv_stderr_ready():
                    err.extend(channel.recv_stderr(32768))
                    if len(err) > max_output_bytes:
                        channel.close()
                        raise VMError("Вывод ошибок превысил лимит 512 КБ.")
                if time.monotonic() - start > timeout:
                    channel.close()
                    raise VMError(f"Команда превысила лимит времени {timeout} секунд.")
                time.sleep(0.05)
            while channel.recv_ready():
                out.extend(channel.recv(32768))
            while channel.recv_stderr_ready():
                err.extend(channel.recv_stderr(32768))
            result = {"stdout": bytes(out[:max_output_bytes]).decode("utf-8", errors="replace"),
                      "stderr": bytes(err[:max_output_bytes]).decode("utf-8", errors="replace"),
                      "return_code": channel.recv_exit_status(), "duration": time.monotonic() - start}
            self.diagnostics.write("INFO" if result["return_code"] == 0 else "WARNING", "guest.command.end", {
                "username": username, "command_sha256_prefix": command_fingerprint,
                "return_code": result["return_code"], "duration_seconds": round(result["duration"], 3),
                "stdout_tail": result["stdout"][-6000:], "stderr_tail": result["stderr"][-6000:],
            }, flush=(result["return_code"] != 0))
            return result
        finally:
            client.close()

    def upload_file(self, local_path: str | Path, remote_path: str, username: str, password: str) -> None:
        local = Path(local_path).resolve()
        if not local.is_file():
            raise VMError("Выбранный файл не существует.")
        if not remote_path.startswith("/") or ".." in Path(remote_path).parts:
            raise VMError("Недопустимый путь назначения внутри Linux.")
        client = self.ssh_client(username, password)
        try:
            sftp = client.open_sftp()
            try:
                parent = remote_path.rsplit("/", 1)[0]
                current = ""
                for part in parent.split("/"):
                    if not part:
                        continue
                    current += "/" + part
                    try:
                        sftp.stat(current)
                    except OSError:
                        sftp.mkdir(current)
                sftp.put(str(local), remote_path)
            finally:
                sftp.close()
        finally:
            client.close()

    def download_file(self, remote_path: str, local_path: str | Path, username: str, password: str) -> Path:
        if not remote_path.startswith("/") or ".." in Path(remote_path).parts:
            raise VMError("Недопустимый путь источника внутри Linux.")
        target = Path(local_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        client = self.ssh_client(username, password)
        try:
            sftp = client.open_sftp()
            try:
                sftp.get(remote_path, str(target))
            finally:
                sftp.close()
        finally:
            client.close()
        return target


    def upload_folder(self, local_dir: str | Path, remote_dir: str, username: str, password: str,
                      max_files: int = 10000, max_total_bytes: int = 2 * 1024 * 1024 * 1024) -> dict[str, int]:
        """Upload a folder tree without following symlinks or leaving the selected tree."""
        local_root = Path(local_dir).resolve()
        if not local_root.is_dir():
            raise VMError("Выбранная папка не существует.")
        if not remote_dir.startswith("/") or ".." in Path(remote_dir).parts:
            raise VMError("Недопустимый путь папки назначения внутри Linux.")
        files = []
        total_bytes = 0
        for path in local_root.rglob("*"):
            if path.is_symlink():
                continue
            if path.is_file():
                files.append(path)
                total_bytes += path.stat().st_size
                if len(files) > max_files:
                    raise VMError(f"В папке слишком много файлов (лимит {max_files}).")
                if total_bytes > max_total_bytes:
                    raise VMError("Размер выбранной папки превышает лимит передачи 2 ГБ.")
        client = self.ssh_client(username, password)
        try:
            sftp = client.open_sftp()
            try:
                remote_root = remote_dir.rstrip("/") or "/"
                self._sftp_mkdirs(sftp, remote_root)
                for path in files:
                    relative = path.relative_to(local_root).as_posix()
                    destination = remote_root + "/" + relative
                    self._sftp_mkdirs(sftp, destination.rsplit("/", 1)[0])
                    sftp.put(str(path), destination)
                return {"files": len(files), "bytes": total_bytes}
            finally:
                sftp.close()
        finally:
            client.close()

    def download_folder(self, remote_dir: str, local_dir: str | Path, username: str, password: str,
                        max_files: int = 10000, max_total_bytes: int = 2 * 1024 * 1024 * 1024) -> dict[str, int]:
        """Download a folder tree; paths are normalized and writes stay under the chosen destination."""
        if not remote_dir.startswith("/") or ".." in Path(remote_dir).parts:
            raise VMError("Недопустимый путь папки-источника внутри Linux.")
        local_root = Path(local_dir).resolve()
        local_root.mkdir(parents=True, exist_ok=True)
        client = self.ssh_client(username, password)
        copied = 0
        total_bytes = 0
        try:
            sftp = client.open_sftp()
            try:
                def walk(remote_path: str, relative: Path) -> None:
                    nonlocal copied, total_bytes
                    for entry in sftp.listdir_attr(remote_path):
                        if entry.filename in (".", ".."):
                            continue
                        remote_child = remote_path.rstrip("/") + "/" + entry.filename
                        relative_child = relative / entry.filename
                        mode = entry.st_mode
                        local_target = (local_root / relative_child).resolve()
                        if local_target != local_root and local_root not in local_target.parents:
                            raise VMError("Обнаружен недопустимый путь внутри гостевой папки.")
                        if stat.S_ISDIR(mode):
                            local_target.mkdir(parents=True, exist_ok=True)
                            walk(remote_child, relative_child)
                        elif stat.S_ISREG(mode):
                            copied += 1
                            total_bytes += int(entry.st_size or 0)
                            if copied > max_files:
                                raise VMError(f"В папке слишком много файлов (лимит {max_files}).")
                            if total_bytes > max_total_bytes:
                                raise VMError("Размер папки превышает лимит передачи 2 ГБ.")
                            target = (local_root / relative_child).resolve()
                            if target != local_root and local_root not in target.parents:
                                raise VMError("Обнаружен недопустимый путь внутри гостевой папки.")
                            target.parent.mkdir(parents=True, exist_ok=True)
                            sftp.get(remote_child, str(target))
                walk(remote_dir.rstrip("/") or "/", Path())
                return {"files": copied, "bytes": total_bytes}
            finally:
                sftp.close()
        finally:
            client.close()

    @staticmethod
    def _sftp_mkdirs(sftp, remote_path: str) -> None:
        current = ""
        for part in remote_path.split("/"):
            if not part:
                continue
            current += "/" + part
            try:
                sftp.stat(current)
            except OSError:
                try:
                    sftp.mkdir(current)
                except OSError:
                    # Another concurrent upload may have created the directory.
                    sftp.stat(current)

    def close(self) -> None:
        self.stop(graceful=False)
