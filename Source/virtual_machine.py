from __future__ import annotations

"""Project AI Virtual PC lifecycle manager (pre-alpha).

This module manages independent VM configurations, lazy guest address spaces,
and run/pause/stop lifecycle loops. It does NOT claim to boot the guest OS:
the current guest CPU subset is not wired to the PE loader or OS kernel yet.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import threading
import time
import uuid
from typing import Optional

from guest_memory import GuestAddressSpace

MIB = 1024 * 1024
MIN_RAM_MB = 256
MAX_RAM_MB = 65536
MIN_DISK_LIMIT_GB = 1
MAX_DISK_LIMIT_GB = 4096
DISK_METADATA_RESERVE_BYTES = 2 * 1024 * 1024


class VMError(RuntimeError):
    pass


class VMStatus(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    ERROR = "error"


@dataclass(frozen=True)
class VMConfig:
    id: str
    name: str
    ram_mb: int
    created_at: str
    container_relpath: str
    disk_limit_gb: int = 20


class VirtualMachine:
    """One independent virtual machine control context.

    RAM is a configured guest address-space limit and is committed lazily by
    guest pages. The worker currently supervises lifecycle/heartbeat only; it
    is ready to host CPU slices when the guest boot path is connected.
    """

    def __init__(self, config: VMConfig):
        self.config = config
        self.status = VMStatus.STOPPED
        self.address_space: GuestAddressSpace | None = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._paused_ack = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self.ticks = 0
        self.started_at: float | None = None
        self._paused_at: float | None = None
        self._paused_total = 0.0
        self.last_error: str | None = None

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def ram_mb(self) -> int:
        return self.config.ram_mb

    @property
    def disk_limit_gb(self) -> int:
        return self.config.disk_limit_gb

    @property
    def running(self) -> bool:
        return self.status in {VMStatus.RUNNING, VMStatus.PAUSED, VMStatus.STARTING}

    @property
    def uptime_seconds(self) -> int:
        if self.started_at is None or not self.running:
            return 0
        now = self._paused_at if self.status == VMStatus.PAUSED and self._paused_at is not None else time.monotonic()
        return max(0, int(now - self.started_at - self._paused_total))

    @property
    def ram_used_mb(self) -> int:
        """Amount of guest RAM pages actually mapped in this prototype."""
        if self.address_space is None:
            return 0
        return (self.address_space.mapped_bytes + MIB - 1) // MIB

    def set_config(self, config: VMConfig) -> None:
        with self._lock:
            if self.running:
                raise VMError("RAM и имя можно менять только у выключенной виртуальной машины.")
            if config.id != self.config.id:
                raise VMError("Нельзя менять идентификатор виртуальной машины.")
            self.config = config

    def start(self) -> None:
        with self._lock:
            if self.status == VMStatus.RUNNING:
                return
            if self.status == VMStatus.PAUSED:
                self.resume()
                return
            if self._thread and self._thread.is_alive():
                raise VMError("Предыдущий поток виртуальной машины ещё завершает работу.")
            self.status = VMStatus.STARTING
            self.last_error = None
            self.address_space = GuestAddressSpace(max_bytes=self.ram_mb * MIB)
            self._stop.clear()
            self._resume.set()
            self._paused_ack.clear()
            self.ticks = 0
            self.started_at = time.monotonic()
            self._paused_at = None
            self._paused_total = 0.0
            self._thread = threading.Thread(target=self._lifecycle_loop,
                                            name=f"ProjectAI-VM-{self.id}", daemon=True)
            self._thread.start()
            self.status = VMStatus.RUNNING

    def _lifecycle_loop(self) -> None:
        try:
            while not self._stop.is_set():
                if not self._resume.wait(timeout=0.1):
                    self._paused_ack.set()
                    while not self._stop.is_set() and not self._resume.wait(timeout=0.1):
                        pass
                    self._paused_ack.clear()
                    continue
                if self._stop.wait(0.1):
                    break
                self.ticks += 1
        except Exception as exc:  # defensive boundary for the VM worker
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.status = VMStatus.ERROR

    def pause(self, timeout: float = 1.0) -> None:
        with self._lock:
            if self.status == VMStatus.STOPPED:
                raise VMError("Нельзя заморозить выключенную виртуальную машину.")
            if self.status == VMStatus.PAUSED:
                return
            self._resume.clear()
            thread = self._thread
        if thread and thread.is_alive():
            acknowledged = self._paused_ack.wait(timeout=timeout)
            if not acknowledged:
                self._resume.set()
                raise VMError("Виртуальная машина не подтвердила остановку потока; состояние не изменено.")
        with self._lock:
            if self.status == VMStatus.ERROR:
                raise VMError(self.last_error or "Виртуальная машина завершилась с ошибкой.")
            self._paused_at = time.monotonic()
            self.status = VMStatus.PAUSED

    def resume(self) -> None:
        with self._lock:
            if self.status == VMStatus.STOPPED:
                raise VMError("Нельзя продолжить выключенную виртуальную машину.")
            if self.status == VMStatus.ERROR:
                raise VMError(self.last_error or "Виртуальная машина завершилась с ошибкой.")
            if self._paused_at is not None:
                self._paused_total += max(0.0, time.monotonic() - self._paused_at)
                self._paused_at = None
            self._resume.set()
            self.status = VMStatus.RUNNING

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            thread = self._thread
            self._stop.set()
            self._resume.set()
        if thread and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            if thread and thread.is_alive():
                self.status = VMStatus.ERROR
                self.last_error = "Поток виртуальной машины не завершился в отведённое время."
                raise VMError(self.last_error)
            self._thread = None
            self.address_space = None
            self.started_at = None
            self._paused_at = None
            self._paused_total = 0.0
            self.status = VMStatus.STOPPED
            self._paused_ack.clear()


class VirtualMachineManager:
    """Persistent VM catalog and independent runtime controllers."""

    def __init__(self, root: Path, *, ram_budget_mb: int | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "machines.json"
        self.ram_budget_mb = int(ram_budget_mb or self._detect_ram_budget())
        self.machines: dict[str, VirtualMachine] = {}
        self.order: list[str] = []
        self._load()

    @staticmethod
    def _detect_ram_budget() -> int:
        total = 0
        try:
            import psutil
            total = int(psutil.virtual_memory().total / MIB)
        except Exception:
            if os.name == "nt":
                try:
                    import ctypes
                    class MEMORYSTATUSEX(ctypes.Structure):
                        _fields_ = [
                            ("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                        ]
                    status = MEMORYSTATUSEX()
                    status.dwLength = ctypes.sizeof(status)
                    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                        total = int(status.ullTotalPhys / MIB)
                except Exception:
                    total = 0
            if not total:
                try:
                    total = int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / MIB)
                except (AttributeError, OSError, ValueError):
                    total = 8192
        # Keep roughly 25% of physical host RAM outside configured guest limits.
        return max(1024, int(total * 0.75))

    def _load(self) -> None:
        raw: list[dict] = []
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("machines"), list):
                raw = data["machines"]
        except (OSError, ValueError, TypeError):
            raw = []
        if not raw:
            raw = [{
                "id": "vm-main",
                "name": "Project AI PC",
                "ram_mb": 2048,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "container_relpath": "ProjectAI.inkvm",
            }]
        for item in raw:
            try:
                vm_id = str(item["id"])
                name = str(item["name"]).strip()[:48] or "Project AI PC"
                ram_mb = int(item.get("ram_mb", 2048))
                if not self.valid_ram(ram_mb):
                    ram_mb = 2048
                disk_limit_gb = int(item.get("disk_limit_gb", 20))
                if not self.valid_disk_limit(disk_limit_gb):
                    disk_limit_gb = 20
                rel = str(item.get("container_relpath") or ("ProjectAI.inkvm" if vm_id == "vm-main" else f"Machines/{vm_id}/ProjectAI.inkvm"))
                if Path(rel).is_absolute() or ".." in Path(rel).parts:
                    continue
                config = VMConfig(vm_id, name, ram_mb,
                                  str(item.get("created_at") or datetime.now(timezone.utc).isoformat()), rel,
                                  disk_limit_gb)
                self.machines[vm_id] = VirtualMachine(config)
                self.order.append(vm_id)
            except (KeyError, TypeError, ValueError):
                continue
        if not self.machines:
            config = VMConfig("vm-main", "Project AI PC", 2048,
                              datetime.now(timezone.utc).isoformat(), "ProjectAI.inkvm", 20)
            self.machines[config.id] = VirtualMachine(config)
            self.order.append(config.id)
        self.save()

    @staticmethod
    def valid_ram(ram_mb: int) -> bool:
        # User-defined integer amount; no preset dropdown values.
        return isinstance(ram_mb, int) and not isinstance(ram_mb, bool) and MIN_RAM_MB <= ram_mb <= MAX_RAM_MB

    @staticmethod
    def valid_disk_limit(limit_gb: int) -> bool:
        return (isinstance(limit_gb, int) and not isinstance(limit_gb, bool) and
                MIN_DISK_LIMIT_GB <= limit_gb <= MAX_DISK_LIMIT_GB)

    def save(self) -> None:
        data = {
            "schema": 1,
            "ram_budget_mb": self.ram_budget_mb,
            "machines": [
                {
                    "id": self.machines[vm_id].config.id,
                    "name": self.machines[vm_id].config.name,
                    "ram_mb": self.machines[vm_id].config.ram_mb,
                    "disk_limit_gb": self.machines[vm_id].config.disk_limit_gb,
                    "created_at": self.machines[vm_id].config.created_at,
                    "container_relpath": self.machines[vm_id].config.container_relpath,
                }
                for vm_id in self.order if vm_id in self.machines
            ],
        }
        temporary = self.config_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.config_path)

    def list(self) -> list[VirtualMachine]:
        return [self.machines[key] for key in self.order if key in self.machines]

    def get(self, vm_id: str) -> VirtualMachine:
        try:
            return self.machines[vm_id]
        except KeyError as exc:
            raise VMError("Виртуальная машина не найдена.") from exc

    def container_path(self, vm_id: str) -> Path:
        vm = self.get(vm_id)
        return self.root / Path(vm.config.container_relpath)

    def disk_usage_bytes(self, vm_id: str) -> int:
        try:
            return self.container_path(vm_id).stat().st_size
        except OSError:
            return 0

    def configured_ram_mb(self, *, except_id: str | None = None) -> int:
        return sum(vm.ram_mb for vm in self.list() if vm.id != except_id)

    def set_ram(self, vm_id: str, ram_mb: int) -> None:
        vm = self.get(vm_id)
        if vm.running:
            raise VMError("Сначала выключи виртуальную машину, затем меняй её RAM.")
        if not self.valid_ram(ram_mb):
            raise VMError(f"Укажи целое число RAM от {MIN_RAM_MB} до {MAX_RAM_MB} МБ.")
        total = self.configured_ram_mb(except_id=vm_id) + ram_mb
        if total > self.ram_budget_mb:
            raise VMError(f"Суммарная конфигурация RAM составит {total} МБ, бюджет виртуальных машин — {self.ram_budget_mb} МБ.")
        vm.set_config(VMConfig(vm.id, vm.name, ram_mb, vm.config.created_at,
                               vm.config.container_relpath, vm.disk_limit_gb))
        self.save()

    def set_disk_limit_gb(self, vm_id: str, limit_gb: int) -> None:
        vm = self.get(vm_id)
        if vm.running:
            raise VMError("Сначала выключи виртуальную машину, затем меняй размер её диска.")
        if not self.valid_disk_limit(limit_gb):
            raise VMError(f"Укажи целое число от {MIN_DISK_LIMIT_GB} до {MAX_DISK_LIMIT_GB} ГБ.")
        used = self.disk_usage_bytes(vm_id)
        if used + DISK_METADATA_RESERVE_BYTES > limit_gb * 1024 ** 3:
            raise VMError(
                f"В контейнере уже занято {used / (1024 ** 3):.2f} ГБ. "
                "Новый лимит должен оставить ещё место для зашифрованного каталога."
            )
        vm.set_config(VMConfig(vm.id, vm.name, vm.ram_mb, vm.config.created_at,
                               vm.config.container_relpath, limit_gb))
        self.save()

    def rename(self, vm_id: str, name: str) -> None:
        vm = self.get(vm_id)
        if vm.running:
            raise VMError("Переименовать машину можно только после выключения.")
        name = str(name).strip()
        if not name or len(name) > 48:
            raise VMError("Имя должно содержать от 1 до 48 символов.")
        vm.set_config(VMConfig(vm.id, name, vm.ram_mb, vm.config.created_at,
                               vm.config.container_relpath, vm.disk_limit_gb))
        self.save()

    def create(self, name: str | None = None, ram_mb: int = 2048,
               disk_limit_gb: int = 20) -> VirtualMachine:
        if not self.valid_ram(ram_mb):
            raise VMError(f"Укажи целое число RAM от {MIN_RAM_MB} до {MAX_RAM_MB} МБ.")
        if not self.valid_disk_limit(disk_limit_gb):
            raise VMError(f"Укажи лимит диска от {MIN_DISK_LIMIT_GB} до {MAX_DISK_LIMIT_GB} ГБ.")
        if self.configured_ram_mb() + ram_mb > self.ram_budget_mb:
            raise VMError(f"Недостаточно бюджета RAM. Доступно для настройки: {max(0, self.ram_budget_mb - self.configured_ram_mb())} МБ.")
        number = len(self.machines) + 1
        vm_id = "vm-" + uuid.uuid4().hex[:12]
        config = VMConfig(vm_id, (name or f"Project AI PC {number}").strip()[:48], ram_mb,
                          datetime.now(timezone.utc).isoformat(), f"Machines/{vm_id}/ProjectAI.inkvm",
                          disk_limit_gb)
        vm = VirtualMachine(config)
        self.machines[vm_id] = vm
        self.order.append(vm_id)
        self.save()
        return vm

    def delete(self, vm_id: str) -> None:
        vm = self.get(vm_id)
        if vm.running:
            raise VMError("Нельзя удалить запущенную или замороженную виртуальную машину.")
        if len(self.machines) <= 1:
            raise VMError("Нельзя удалить последнюю виртуальную машину.")
        self.order.remove(vm_id)
        del self.machines[vm_id]
        self.save()

    def stop_all(self) -> None:
        errors = []
        for vm in self.list():
            try:
                vm.stop()
            except Exception as exc:
                errors.append(f"{vm.name}: {exc}")
        if errors:
            raise VMError("Не удалось корректно остановить все ВМ: " + "; ".join(errors))
