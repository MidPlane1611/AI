from __future__ import annotations

"""Run a real guest operating system for each Project AI virtual PC.

This backend deliberately does not emulate PE files or launch host applications.
Programs execute as native processes inside the guest OS booted by QEMU.
"""

from dataclasses import dataclass
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import urllib.error
from typing import Callable, Optional


class QemuGuestError(RuntimeError):
    pass


@dataclass(frozen=True)
class QemuPaths:
    system: Path
    image: Path
    bin_dir: Path
    ovmf_code: Path | None = None
    ovmf_vars: Path | None = None
    smbd: Path | None = None


@dataclass
class GuestProcess:
    vm_id: str
    process: subprocess.Popen
    qmp_port: int
    disk_path: Path
    log_path: Path
    log_handle: object
    shared_dir: Path | None = None
    smb_enabled: bool = False
    paused: bool = False


class QemuGuestManager:
    """Persistent QEMU guest manager. A VM has one OS disk, not per-app sandboxes."""

    MSYS2_RELEASE_API = "https://api.github.com/repos/msys2/msys2-installer/releases/tags/nightly-x86_64"
    MSYS2_INSTALLER_NAME = "msys2-x86_64-latest.exe"
    QEMU_PACKAGE = "mingw-w64-ucrt-x86_64-qemu"

    def __init__(self, app_home: Path, *, popen=None, which=None, clock=None):
        self.app_home = Path(app_home)
        self.guest_root = self.app_home / "VirtualPC" / "Guests"
        self.guest_root.mkdir(parents=True, exist_ok=True)
        self._popen = popen or subprocess.Popen
        self._which = which or shutil.which
        self._clock = clock or time.monotonic
        self._processes: dict[str, GuestProcess] = {}
        self._lock = threading.RLock()
        self._bootstrap_lock = threading.Lock()

    @staticmethod
    def _find_file(candidates: list[Path]) -> Path | None:
        return next((p for p in candidates if p.is_file()), None)

    def discover(self) -> QemuPaths | None:
        local = Path(os.environ.get("LOCALAPPDATA", self.app_home))
        roots = [
            self.app_home / "Dependencies" / "MSYS2" / "ucrt64" / "bin",
            local / "ProjectAI" / "Dependencies" / "MSYS2" / "ucrt64" / "bin",
            self.app_home / "Dependencies" / "QEMU" / "bin",
            local / "ProjectAI" / "Dependencies" / "QEMU" / "bin",
        ]
        system = image = bin_dir = None
        for root in roots:
            qsystem = root / "qemu-system-x86_64.exe"
            qimage = root / "qemu-img.exe"
            if qsystem.is_file() and qimage.is_file():
                system, image, bin_dir = qsystem, qimage, root
                break
        if system is None:
            system_name = self._which("qemu-system-x86_64.exe") or self._which("qemu-system-x86_64")
            image_name = self._which("qemu-img.exe") or self._which("qemu-img")
            if system_name and image_name:
                system, image = Path(system_name), Path(image_name)
                bin_dir = system.parent
        if system is None or image is None or bin_dir is None:
            return None

        share_candidates = [bin_dir.parent / "share", bin_dir.parent / "share" / "qemu"]
        code_names = ("edk2-x86_64-code.fd", "OVMF_CODE.fd", "edk2-x64-code.fd")
        vars_names = ("edk2-i386-vars.fd", "edk2-x86_64-vars.fd", "OVMF_VARS.fd", "edk2-x64-vars.fd")
        code_candidates, vars_candidates = [], []
        for share in share_candidates:
            for name in code_names:
                code_candidates += [share / name, share / "edk2-x86_64" / name, share / "OVMF" / name]
            for name in vars_names:
                vars_candidates += [share / name, share / "edk2-x86_64" / name, share / "OVMF" / name]
        ovmf_code = self._find_file(code_candidates)
        ovmf_vars = self._find_file(vars_candidates)
        msys_root = bin_dir.parent.parent if bin_dir.parent.name.lower() in {"ucrt64", "mingw64", "clang64", "clangarm64"} else bin_dir.parent
        samba_candidates = [bin_dir / "smbd.exe", bin_dir / "smbd",
                            msys_root / "usr" / "bin" / "smbd.exe",
                            msys_root / "usr" / "bin" / "smbd"]
        smbd_name = self._which("smbd.exe") or self._which("smbd")
        smbd = Path(smbd_name) if smbd_name else self._find_file(samba_candidates)
        return QemuPaths(system, image, bin_dir, ovmf_code, ovmf_vars, smbd)

    @staticmethod
    def _report_progress(progress: Callable[[str], None] | None, message: str) -> None:
        if progress is not None:
            try:
                progress(str(message))
            except Exception:
                pass

    @staticmethod
    def _write_dependency_log(path: Path, text: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", errors="replace") as handle:
                handle.write(text.rstrip() + "\n")
        except OSError:
            pass

    def _download_msys2_installer(self, root: Path,
                                  progress: Callable[[str], None] | None = None) -> Path:
        """Download the official MSYS2 installer and verify its GitHub SHA-256 digest."""
        downloads = self.app_home / "Downloads" / "Dependencies"
        downloads.mkdir(parents=True, exist_ok=True)
        installer = downloads / self.MSYS2_INSTALLER_NAME
        temporary = installer.with_suffix(installer.suffix + ".part")
        self._report_progress(progress, "Получаю официальный манифест MSYS2…")
        request = urllib.request.Request(
            self.MSYS2_RELEASE_API,
            headers={"User-Agent": "ProjectAI-DependencyRepair/1.0",
                     "Accept": "application/vnd.github+json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                release = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            raise QemuGuestError(f"Не удалось получить официальный список компонентов MSYS2: {exc}") from exc
        asset = next((item for item in release.get("assets", [])
                      if item.get("name") == self.MSYS2_INSTALLER_NAME), None)
        if not asset:
            raise QemuGuestError("Официальный выпуск MSYS2 не содержит ожидаемый установщик x64.")
        url = str(asset.get("browser_download_url") or "")
        digest = str(asset.get("digest") or "")
        if not url.startswith("https://github.com/msys2/msys2-installer/releases/download/"):
            raise QemuGuestError("Адрес установщика MSYS2 не прошёл проверку источника.")
        if not digest.startswith("sha256:") or len(digest) != 71:
            raise QemuGuestError("GitHub не предоставил SHA-256 установщика MSYS2; загрузка отменена.")
        expected = digest.split(":", 1)[1].lower()
        self._report_progress(progress, "Загружаю установщик MSYS2…")
        download_request = urllib.request.Request(url, headers={"User-Agent": "ProjectAI-DependencyRepair/1.0"})
        hasher = hashlib.sha256()
        received = 0
        last_percent = -1
        try:
            with urllib.request.urlopen(download_request, timeout=60) as response, temporary.open("wb") as handle:
                total = int(response.headers.get("Content-Length") or asset.get("size") or 0)
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    hasher.update(chunk)
                    received += len(chunk)
                    if total > 0:
                        percent = min(100, int(received * 100 / total))
                        if percent // 5 != last_percent // 5:
                            last_percent = percent
                            self._report_progress(progress, f"Загружаю MSYS2… {percent}%")
            actual = hasher.hexdigest().lower()
            if actual != expected:
                raise QemuGuestError("Контрольная сумма установщика MSYS2 не совпала. Файл удалён.")
            temporary.replace(installer)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return installer

    def _install_msys2(self, root: Path,
                       progress: Callable[[str], None] | None = None) -> None:
        bash = root / "usr" / "bin" / "bash.exe"
        pacman = root / "usr" / "bin" / "pacman.exe"
        if bash.is_file() and pacman.is_file():
            return
        self._report_progress(progress, "Подготавливаю менеджер компонентов MSYS2…")
        installer = self._download_msys2_installer(root, progress)
        self._report_progress(progress, "Устанавливаю базовую среду MSYS2…")
        root.parent.mkdir(parents=True, exist_ok=True)
        command = [str(installer), "in", "--confirm-command", "--accept-messages",
                   "--root", root.as_posix()]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            completed = subprocess.run(
                command, cwd=str(root.parent), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors="replace",
                timeout=1200, creationflags=creationflags,
            )
        except Exception as exc:
            raise QemuGuestError(f"Не удалось установить MSYS2: {exc}") from exc
        self._write_dependency_log(self.app_home / "Logs" / "dependency-repair.log",
                                   "MSYS2 installer output:\n" + (completed.stdout or ""))
        # The MSYS2 installer can return code 2 while it reports an installation
        # that is still in progress. The actual installation is accepted only if
        # the expected shell and package manager files now exist.
        if not bash.is_file() or not (root / "usr" / "bin" / "pacman.exe").is_file():
            raise QemuGuestError(
                "Установщик MSYS2 завершился, но bash.exe/pacman.exe не появились. "
                f"Код завершения: {completed.returncode}. Подробности: "
                f"{self.app_home / 'Logs' / 'dependency-repair.log'}"
            )
        self._report_progress(progress, "Базовая среда MSYS2 установлена.")

    def _run_pacman(self, root: Path, arguments: list[str], *,
                    progress: Callable[[str], None] | None = None,
                    timeout: int = 3600) -> str:
        bash = root / "usr" / "bin" / "bash.exe"
        if not bash.is_file():
            raise QemuGuestError("Внутренний менеджер пакетов MSYS2 отсутствует.")
        command = "pacman " + " ".join(arguments)
        env = os.environ.copy()
        env["MSYSTEM"] = "UCRT64"
        env["CHERE_INVOKING"] = "1"
        env["MSYS2_PATH_TYPE"] = "inherit"
        stage = "Обновляю системные компоненты MSYS2…" if arguments and arguments[0] == "-Syu" else "Устанавливаю QEMU, библиотеки и UEFI…"
        self._report_progress(progress, stage)
        last_output = ""
        for attempt in range(3):
            try:
                completed = subprocess.run(
                    [str(bash), "--login", "-c", command], cwd=str(root), env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace", timeout=timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                )
            except Exception as exc:
                raise QemuGuestError(f"Не удалось выполнить {command}: {exc}") from exc
            last_output = completed.stdout or ""
            self._write_dependency_log(self.app_home / "Logs" / "dependency-repair.log",
                                       f"Command: {command} (attempt {attempt + 1})\n{last_output}")
            if completed.returncode == 0:
                return last_output
            # Core MSYS2 updates may replace running shell files. A clean second
            # process is the documented way to finish such an update.
            self._report_progress(progress, f"Повторяю подготовку MSYS2… ({attempt + 2}/3)")
            time.sleep(2)
        tail = last_output[-1400:]
        raise QemuGuestError(f"Не удалось выполнить {command}.\n{tail}")

    @staticmethod
    def _verify_runtime(paths: QemuPaths) -> tuple[bool, str]:
        """Check both runtime files and whether Windows can load their binaries."""
        required = (paths.system, paths.image, paths.ovmf_code, paths.ovmf_vars)
        for item in required:
            if item is None or not item.is_file():
                return False, f"Отсутствует обязательный файл: {item}"
            try:
                if item.stat().st_size < 4096:
                    return False, f"Файл компонента повреждён или слишком мал: {item.name}"
            except OSError as exc:
                return False, f"Не удалось проверить {item.name}: {exc}"
        for executable in (paths.system, paths.image):
            try:
                check = subprocess.run(
                    [str(executable), "--version"], stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, errors="replace", timeout=25,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                )
            except Exception as exc:
                return False, f"Не удалось загрузить {executable.name}: {exc}"
            if check.returncode != 0:
                return False, f"{executable.name} не прошёл проверку запуска: {(check.stdout or '')[-500:]}"
        return True, ""

    def ensure_runtime(self, progress: Callable[[str], None] | None = None) -> QemuPaths:
        """Repair the QEMU runtime once, keeping downloads under the Project AI data root."""
        with self._bootstrap_lock:
            paths = self.discover()
            if paths is not None:
                healthy, reason = self._verify_runtime(paths)
                if healthy:
                    self._report_progress(progress, "Компоненты гостевой ОС готовы.")
                    return paths
                self._report_progress(progress, "Найдены повреждённые компоненты QEMU; восстанавливаю…")
                self._write_dependency_log(self.app_home / "Logs" / "dependency-repair.log",
                                           "Runtime verification failed: " + reason)
            dependency_root = self.app_home / "Dependencies" / "MSYS2"
            try:
                free = shutil.disk_usage(self.app_home).free
            except OSError:
                free = 0
            # QEMU currently occupies close to 1 GB after installation. Keep a
            # conservative reserve for package cache, update files and rollback.
            if free and free < 3 * 1024 ** 3:
                raise QemuGuestError(
                    "Для установки и проверки QEMU нужно не менее 3 ГБ свободного места. "
                    "Освободи место и перезапусти Project AI."
                )
            self._install_msys2(dependency_root, progress)
            self._report_progress(progress, "Загружаю и устанавливаю QEMU, системные библиотеки и UEFI-прошивку…")
            self._run_pacman(dependency_root, ["-Syu", "--noconfirm"], progress=progress)
            self._run_pacman(dependency_root,
                             ["-S", "--needed", "--noconfirm", self.QEMU_PACKAGE],
                             progress=progress, timeout=5400)
            paths = self.discover()
            if paths is None or paths.ovmf_code is None or paths.ovmf_vars is None:
                raise QemuGuestError(
                    "QEMU установился, но не прошёл проверку qemu-system, qemu-img или UEFI-прошивки. "
                    f"Журнал: {self.app_home / 'Logs' / 'dependency-repair.log'}"
                )
            # Verify executable loading and firmware integrity, not just filenames.
            healthy, reason = self._verify_runtime(paths)
            if not healthy:
                raise QemuGuestError(
                    "QEMU установился, но компоненты не прошли итоговую проверку: " + reason
                )
            self._report_progress(progress, "Компоненты гостевой ОС установлены и проверены.")
            return paths

    def vm_dir(self, vm_id: str) -> Path:
        # The catalog uses the stable legacy id "vm-main" and new ids in the
        # exact format "vm-" + 12 lowercase hexadecimal characters. Earlier
        # code rejected its own "vm-" prefix, which made every VM fail during
        # dashboard initialization. Keep strict allow-list validation so an
        # ID can never become a path traversal segment.
        clean = str(vm_id).strip().lower()
        valid_id = (
            clean == "vm-main"
            or re.fullmatch(r"vm-[0-9a-f]{12}", clean) is not None
            or re.fullmatch(r"[0-9a-f]{32}", clean) is not None
            or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", clean) is not None
        )
        if not valid_id:
            raise QemuGuestError("Некорректный идентификатор виртуального ПК.")
        path = (self.guest_root / clean).resolve()
        if self.guest_root.resolve() not in path.parents:
            raise QemuGuestError("Путь гостевой машины выходит за пределы каталога VirtualPC.")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def disk_path(self, vm_id: str) -> Path:
        return self.vm_dir(vm_id) / "system.qcow2"

    def has_guest_disk(self, vm_id: str) -> bool:
        return self.disk_path(vm_id).is_file()

    def shared_path(self, vm_id: str, account_id: str) -> Path:
        # Validate the VM identifier even though this account folder is global.
        self.vm_dir(vm_id)
        account = str(account_id).lower()
        if not account or any(ch not in "0123456789abcdef" for ch in account) or len(account) != 32:
            raise QemuGuestError("Некорректный идентификатор аккаунта для общей папки.")
        # A user's shared files follow the global Project AI account, not a VM.
        # This lets the same account see the same transfer folder in every VM.
        path = self.app_home / "VirtualPC" / "Accounts" / "Shared" / account
        path.mkdir(parents=True, exist_ok=True)
        return path

    def share_enabled(self, vm_id: str) -> bool:
        with self._lock:
            guest = self._processes.get(vm_id)
            return bool(guest and guest.process.poll() is None and guest.smb_enabled)

    def is_running(self, vm_id: str) -> bool:
        with self._lock:
            guest = self._processes.get(vm_id)
            if guest is None:
                return False
            active = guest.process.poll() is None
            if not active:
                self._forget(vm_id)
            return active

    def is_paused(self, vm_id: str) -> bool:
        with self._lock:
            guest = self._processes.get(vm_id)
            return bool(guest and guest.process.poll() is None and guest.paused)

    @staticmethod
    def _qemu_path(path: Path) -> str:
        # QEMU option parsing treats commas as separators; quote/escape Windows paths.
        return str(path.resolve()).replace("\\", "/").replace(",", "\\,")

    @staticmethod
    def _free_tcp_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    @staticmethod
    def _run_checked(args: list[str], *, cwd: Path, env: dict, timeout: int = 120) -> str:
        try:
            completed = subprocess.run(args, cwd=str(cwd), env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, errors="replace", timeout=timeout,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except FileNotFoundError as exc:
            raise QemuGuestError(f"Не найден компонент QEMU: {args[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise QemuGuestError("Команда QEMU превысила допустимое время выполнения.") from exc
        if completed.returncode != 0:
            output = (completed.stdout or "").strip()
            raise QemuGuestError("QEMU завершился с ошибкой.\n" + output[-1800:])
        return completed.stdout or ""

    def create_disk(self, vm_id: str, disk_limit_gb: int, paths: QemuPaths | None = None) -> Path:
        if not 1 <= int(disk_limit_gb) <= 4096:
            raise QemuGuestError("Размер гостевого диска должен быть от 1 до 4096 ГБ.")
        paths = paths or self.discover()
        if paths is None:
            raise QemuGuestError("Не найден QEMU. Установи QEMU или укажи его bin-папку в настройках Project AI.")
        disk = self.disk_path(vm_id)
        env = os.environ.copy()
        search_dirs = [paths.bin_dir]
        if paths.smbd is not None:
            search_dirs.append(paths.smbd.parent)
        env["PATH"] = os.pathsep.join(str(item) for item in search_dirs) + os.pathsep + env.get("PATH", "")
        if not disk.exists():
            args = [str(paths.image), "create", "-f", "qcow2", "-o", "lazy_refcounts=on", str(disk), f"{int(disk_limit_gb)}G"]
            self._run_checked(args, cwd=paths.bin_dir, env=env, timeout=180)
            if not disk.is_file() or disk.stat().st_size < 1024:
                raise QemuGuestError("QEMU не создал файл системного диска виртуальной машины.")
        # The qcow2 virtual size follows the VM's configured disk limit. Grow-only:
        # shrinking an installed OS disk could silently destroy partitions/data.
        info_text = self._run_checked(
            [str(paths.image), "info", "--output=json", str(disk)],
            cwd=paths.bin_dir, env=env, timeout=60,
        )
        try:
            virtual_size = int(json.loads(info_text).get("virtual-size", 0))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise QemuGuestError("Не удалось определить размер существующего системного диска QEMU.") from exc
        requested_size = int(disk_limit_gb) * 1024 ** 3
        if virtual_size <= 0:
            raise QemuGuestError("QEMU сообщил некорректный виртуальный размер системного диска.")
        if requested_size < virtual_size:
            current_gb = virtual_size / (1024 ** 3)
            raise QemuGuestError(
                f"Уже созданный системный диск имеет размер {current_gb:.1f} ГБ. "
                "Уменьшать его автоматически небезопасно. Укажи такой же или больший лимит."
            )
        if requested_size > virtual_size:
            self._run_checked(
                [str(paths.image), "resize", str(disk), f"{int(disk_limit_gb)}G"],
                cwd=paths.bin_dir, env=env, timeout=180,
            )
        return disk

    def _firmware_args(self, vm_id: str, paths: QemuPaths) -> list[str]:
        if paths.ovmf_code is None or paths.ovmf_vars is None:
            return []
        vars_target = self.vm_dir(vm_id) / "uefi-vars.fd"
        if not vars_target.is_file():
            shutil.copy2(paths.ovmf_vars, vars_target)
        return [
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={self._qemu_path(paths.ovmf_code)}",
            "-drive", f"if=pflash,format=raw,unit=1,file={self._qemu_path(vars_target)}",
        ]

    def start(self, vm_id: str, *, ram_mb: int, disk_limit_gb: int,
              installer_iso: str | Path | None = None,
              shared_dir: str | Path | None = None) -> Path:
        with self._lock:
            if self.is_running(vm_id):
                return self._processes[vm_id].log_path
            paths = self.discover()
            if paths is None:
                raise QemuGuestError(
                    "Не найден QEMU. Нужны qemu-system-x86_64.exe и qemu-img.exe. "
                    "Ожидаемый каталог: %LOCALAPPDATA%\\ProjectAI\\Dependencies\\MSYS2\\ucrt64\\bin."
                )
            if int(ram_mb) < 256 or int(ram_mb) > 65536:
                raise QemuGuestError("RAM гостевой ОС должна быть от 256 до 65536 МБ.")
            iso = Path(installer_iso).expanduser().resolve() if installer_iso else None
            if iso is not None and (not iso.is_file() or iso.suffix.lower() != ".iso"):
                raise QemuGuestError("Выбранный установочный образ не является доступным ISO-файлом.")
            disk = self.disk_path(vm_id)
            if not disk.exists() and iso is None:
                raise QemuGuestError("Системный диск ещё не создан. Для первой загрузки выбери установочный ISO.")
            disk = self.create_disk(vm_id, disk_limit_gb, paths)
            vm_dir = self.vm_dir(vm_id)
            log_path = vm_dir / "qemu-guest.log"
            qmp_port = self._free_tcp_port()
            firmware = self._firmware_args(vm_id, paths)
            shared = Path(shared_dir).expanduser().resolve() if shared_dir else None
            if shared is not None:
                shared.mkdir(parents=True, exist_ok=True)
            base = [
                str(paths.system), "-name", f"Project AI - {vm_id}",
                "-machine", "q35", "-cpu", "max", "-smp", "2", "-m", str(int(ram_mb)),
                "-nodefaults", "-display", "sdl", "-vga", "std",
                "-device", "ich9-ahci,id=sata",
                "-device", "ich9-usb-ehci1,id=usb",
                "-device", "usb-kbd,bus=usb.0", "-device", "usb-tablet,bus=usb.0",
                "-drive", f"if=none,id=osdisk,file={self._qemu_path(disk)},format=qcow2",
                "-device", "ide-hd,drive=osdisk,bus=sata.0",
                "-device", "e1000,netdev=net0",
                "-rtc", "base=localtime", "-monitor", "none",
                "-qmp", f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
            ]
            smb_enabled = bool(shared is not None and paths.smbd is not None)
            if smb_enabled:
                base += ["-netdev", f"user,id=net0,smb={self._qemu_path(shared)}"]
            else:
                base += ["-netdev", "user,id=net0"]
            if iso is not None:
                base += ["-drive", f"file={self._qemu_path(iso)},media=cdrom,if=none,id=installmedia",
                         "-device", "ide-cd,drive=installmedia,bus=sata.1"]
                # Prefer the installer on first boot; later launches boot the OS disk.
                base += ["-boot", "order=d,menu=on"]
            else:
                base += ["-boot", "order=c,menu=on"]
            base += firmware
            env = os.environ.copy()
            search_dirs = [paths.bin_dir]
            if paths.smbd is not None:
                search_dirs.append(paths.smbd.parent)
            env["PATH"] = os.pathsep.join(str(item) for item in search_dirs) + os.pathsep + env.get("PATH", "")
            log_handle = open(log_path, "ab", buffering=0)
            process = None
            errors = []
            # WHPX is preferred for performance on Windows; fall back to portable TCG.
            accelerators = ["whpx", "tcg"] if os.name == "nt" else ["tcg"]
            for accelerator in accelerators:
                try:
                    process = self._popen(
                        [base[0], "-accel", accelerator] + base[1:],
                        cwd=str(paths.bin_dir), env=env, stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception as exc:
                    errors.append(f"{accelerator}: {exc}")
                    process = None
                    continue
                time.sleep(1.0)
                if process.poll() is None:
                    break
                errors.append(f"{accelerator}: QEMU завершился с кодом {process.returncode}")
                process = None
            if process is None:
                log_handle.close()
                tail = ""
                try:
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-1800:]
                except OSError:
                    pass
                raise QemuGuestError("Не удалось запустить гостевую ОС.\n" + "\n".join(errors) + ("\n" + tail if tail else ""))
            self._processes[vm_id] = GuestProcess(
                vm_id, process, qmp_port, disk, log_path, log_handle,
                shared_dir=shared, smb_enabled=smb_enabled,
            )
            return log_path

    def _qmp(self, guest: GuestProcess, command: str, timeout: float = 2.0) -> dict:
        try:
            with socket.create_connection(("127.0.0.1", guest.qmp_port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                stream = sock.makefile("rwb")
                greeting = stream.readline()
                if not greeting:
                    raise QemuGuestError("QEMU QMP не ответил на подключение.")
                stream.write(b'{"execute":"qmp_capabilities"}\r\n')
                stream.flush()
                for _ in range(8):
                    line = stream.readline()
                    if not line:
                        break
                    try:
                        data = json.loads(line.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
                    if "return" in data or "error" in data:
                        break
                stream.write(json.dumps({"execute": command}).encode("utf-8") + b"\r\n")
                stream.flush()
                deadline = self._clock() + timeout
                while self._clock() < deadline:
                    line = stream.readline()
                    if not line:
                        break
                    try:
                        data = json.loads(line.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
                    if "return" in data:
                        return data
                    if "error" in data:
                        raise QemuGuestError(str(data["error"].get("desc", "Ошибка QMP")))
        except (OSError, socket.timeout) as exc:
            raise QemuGuestError(f"Не удалось связаться с QEMU: {exc}") from exc
        raise QemuGuestError(f"QEMU не подтвердил команду {command}.")

    def pause(self, vm_id: str) -> None:
        with self._lock:
            guest = self._processes.get(vm_id)
            if guest is None or guest.process.poll() is not None:
                raise QemuGuestError("Гостевая ОС не запущена.")
            self._qmp(guest, "stop")
            guest.paused = True

    def resume(self, vm_id: str) -> None:
        with self._lock:
            guest = self._processes.get(vm_id)
            if guest is None or guest.process.poll() is not None:
                raise QemuGuestError("Гостевая ОС не запущена.")
            self._qmp(guest, "cont")
            guest.paused = False

    def stop(self, vm_id: str, *, timeout: float = 25.0, force: bool = False) -> None:
        with self._lock:
            guest = self._processes.get(vm_id)
            if guest is None:
                return
            if guest.process.poll() is None and not force:
                try:
                    self._qmp(guest, "system_powerdown")
                except QemuGuestError:
                    pass
                deadline = self._clock() + timeout
                while guest.process.poll() is None and self._clock() < deadline:
                    time.sleep(0.25)
            if guest.process.poll() is None:
                try:
                    guest.process.terminate()
                    guest.process.wait(timeout=4)
                except Exception:
                    try:
                        guest.process.kill()
                    except Exception:
                        pass
            self._forget(vm_id)

    def _forget(self, vm_id: str) -> None:
        guest = self._processes.pop(vm_id, None)
        if guest is None:
            return
        try:
            guest.log_handle.close()
        except Exception:
            pass
        if guest.shared_dir is not None:
            try:
                # Imported binaries are plaintext only while this VM session is active.
                # Their encrypted originals remain in the .inkvm profile.
                shutil.rmtree(guest.shared_dir, ignore_errors=True)
            except OSError:
                pass

    def stop_all(self, *, timeout: float = 12.0) -> None:
        with self._lock:
            vm_ids = list(self._processes)
        for vm_id in vm_ids:
            self.stop(vm_id, timeout=timeout)

    def running_vm_ids(self) -> tuple[str, ...]:
        with self._lock:
            result = []
            for vm_id in list(self._processes):
                if self.is_running(vm_id):
                    result.append(vm_id)
            return tuple(result)
