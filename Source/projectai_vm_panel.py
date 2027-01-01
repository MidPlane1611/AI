from __future__ import annotations

import os
import queue
import shutil
import threading
import tkinter as tk
from tkinter import font as tkfont
from pathlib import Path, PurePosixPath
from tkinter import filedialog, messagebox, simpledialog, ttk

try:
    from virtual_machine import VirtualMachineManager, VMStatus, VMError
except Exception as _vm_runtime_error:
    VirtualMachineManager = None
    VMStatus = None
    VMError = RuntimeError

try:
    from PIL import Image, ImageOps, ImageTk, ImageDraw
except Exception:
    Image = ImageOps = ImageTk = ImageDraw = None

try:
    from inkvm import DPAPIProtector, InkVMContainer
    _INKVM_IMPORT_ERROR = None
except Exception as _import_error:  # Keep the main Project AI app usable if optional crypto wheels are absent.
    DPAPIProtector = None
    InkVMContainer = None
    _INKVM_IMPORT_ERROR = _import_error

try:
    from lock_screen import ProjectAILockScreen
except Exception as _lock_import_error:
    ProjectAILockScreen = None
    _LOCK_SCREEN_IMPORT_ERROR = _lock_import_error
else:
    _LOCK_SCREEN_IMPORT_ERROR = None

try:
    from compat_engine import CompatibilityEngine, PEFormatError
    from compatibility_center import CompatibilityCenter
    _COMPAT_IMPORT_ERROR = None
except Exception as _compat_import_error:
    CompatibilityEngine = None
    CompatibilityCenter = None
    _COMPAT_IMPORT_ERROR = _compat_import_error

try:
    from qemu_guest import QemuGuestManager, QemuGuestError
    _QEMU_GUEST_IMPORT_ERROR = None
except Exception as _qemu_guest_import_error:
    QemuGuestManager = None
    QemuGuestError = RuntimeError
    _QEMU_GUEST_IMPORT_ERROR = _qemu_guest_import_error

try:
    from virtual_apps import VirtualAppSuite
    _VIRTUAL_APPS_IMPORT_ERROR = None
except Exception as _virtual_apps_import_error:
    VirtualAppSuite = None
    _VIRTUAL_APPS_IMPORT_ERROR = _virtual_apps_import_error


def _apply_dark_titlebar(window) -> None:
    """Request a dark native title bar on supported Windows versions."""
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dark = ctypes.c_int(1)
        # 20 is DWMWA_USE_IMMERSIVE_DARK_MODE on current Windows 10/11;
        # 19 is retained as a fallback for older builds.
        for attribute in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(dark), ctypes.sizeof(dark)) == 0:
                break
    except Exception:
        pass


class VMCreateDialog(tk.Toplevel):
    """Fully dark, manual resource-configuration dialog for a new VM."""
    BG = "#0a1422"
    PANEL = "#0e1b2d"
    FIELD = "#14243a"
    FG = "#f1f5fb"
    MUTED = "#9dafc5"
    ACCENT = "#315b91"

    def __init__(self, parent, *, initial_name: str, available_ram_mb: int):
        super().__init__(parent)
        self.result = None
        self.available_ram_mb = max(0, int(available_ram_mb))
        self.title("Создать виртуальный ПК")
        self.configure(bg=self.BG)
        self.resizable(False, False)
        self.transient(parent)
        _apply_dark_titlebar(self)

        width, height = 560, 450
        self.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - width) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(width, height)

        outer = tk.Frame(self, bg=self.BG, padx=24, pady=20)
        outer.pack(fill="both", expand=True)
        tk.Label(outer, text="Новый виртуальный ПК", bg=self.BG, fg=self.FG,
                 font=("Segoe UI", 17, "bold")).pack(anchor="w", pady=(0, 16))

        self.name_var = tk.StringVar(value=initial_name)
        self.ram_var = tk.StringVar(value="")
        self.disk_var = tk.StringVar(value="")

        def label(text):
            tk.Label(outer, text=text, bg=self.BG, fg=self.MUTED,
                     font=("Segoe UI", 9), wraplength=500, justify="left").pack(anchor="w", pady=(8, 4))

        def entry(var, width=0):
            field = tk.Entry(
                outer, textvariable=var, bg=self.FIELD, fg=self.FG,
                insertbackground=self.FG, selectbackground="#315b91",
                selectforeground="#ffffff", relief="flat", bd=0,
                highlightthickness=1, highlightbackground="#344b68",
                highlightcolor="#5685bd", font=("Segoe UI", 11),
            )
            field.pack(fill="x", ipady=8)
            return field

        label("Название виртуального ПК")
        self.name_entry = entry(self.name_var)
        label("Выделить RAM (МБ) — введи число вручную")
        self.ram_entry = entry(self.ram_var)
        label(f"Допустимо 256–65536 МБ · доступно для новых машин: {self.available_ram_mb} МБ")
        label("Максимальный размер виртуального диска (ГБ) — введи число вручную")
        self.disk_entry = entry(self.disk_var)
        label("Допустимо 1–4096 ГБ. Это отдельный максимум для .inkvm и ёмкости системного диска гостевой ОС; qcow2-файл растёт по мере записи, место заранее не резервируется.")

        buttons = tk.Frame(outer, bg=self.BG)
        buttons.pack(fill="x", side="bottom", pady=(22, 0))
        tk.Button(buttons, text="Отмена", command=self.destroy,
                  bg="#1a2a40", fg=self.FG, activebackground="#263d5a",
                  activeforeground="#ffffff", relief="flat", bd=0,
                  font=("Segoe UI", 10), padx=18, pady=9, cursor="hand2").pack(side="right")
        tk.Button(buttons, text="Создать", command=self._submit,
                  bg=self.ACCENT, fg="#ffffff", activebackground="#416fa9",
                  activeforeground="#ffffff", relief="flat", bd=0,
                  font=("Segoe UI", 10, "bold"), padx=20, pady=9,
                  cursor="hand2").pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda _e: self._submit())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.grab_set()
        self.name_entry.focus_set()
        self.name_entry.selection_range(0, "end")

    def _submit(self) -> None:
        name = self.name_var.get().strip()
        ram_text = self.ram_var.get().strip()
        disk_text = self.disk_var.get().strip()
        if not name or len(name) > 48:
            messagebox.showwarning("Создать виртуальный ПК", "Имя должно содержать от 1 до 48 символов.", parent=self)
            self.name_entry.focus_set()
            return
        if not ram_text.isdigit():
            messagebox.showwarning("Создать виртуальный ПК", "Введи целое число мегабайт RAM.", parent=self)
            self.ram_entry.focus_set()
            return
        if not disk_text.isdigit():
            messagebox.showwarning("Создать виртуальный ПК", "Введи целое число гигабайт для виртуального диска.", parent=self)
            self.disk_entry.focus_set()
            return
        ram_mb, disk_gb = int(ram_text), int(disk_text)
        if not 256 <= ram_mb <= 65536:
            messagebox.showwarning("Создать виртуальный ПК", "RAM должна быть от 256 до 65536 МБ.", parent=self)
            self.ram_entry.focus_set()
            return
        if ram_mb > self.available_ram_mb:
            messagebox.showwarning("Создать виртуальный ПК", f"Доступный бюджет RAM: {self.available_ram_mb} МБ.", parent=self)
            self.ram_entry.focus_set()
            return
        if not 1 <= disk_gb <= 4096:
            messagebox.showwarning("Создать виртуальный ПК", "Размер виртуального диска должен быть от 1 до 4096 ГБ.", parent=self)
            self.disk_entry.focus_set()
            return
        self.result = (name, ram_mb, disk_gb)
        self.destroy()


class ProjectAIVirtualPCPanel(ttk.Frame):
    """Early Virtual PC shell for Project AI; manages encrypted .inkvm profiles.

    This is deliberately not presented as a CPU emulator. It provides the
    account/container layer while the native x86-64 execution engine is still
    under development.
    """

    _CONTEXT_FIELDS = (
        "container", "container_path", "last_account_path", "session", "session_window",
        "boot_screen", "account_tree", "file_tree", "frozen", "_profile_widgets",
        "_account_widgets", "file_context_menu", "runtime_open_root", "profile_hint",
        "add_account_button", "login_button", "rename_button", "delete_account_button",
        "add_file_button", "import_file_button", "open_file_button", "add_folder_button",
        "export_button", "delete_file_button", "logout_button", "change_session_button",
        "explorer_nav_list", "explorer_path_var", "_explorer_current_folder",
        "_explorer_category", "_explorer_visible_items", "_explorer_icons", "up_folder_button",
        "virtual_apps",
    )

    def __init__(self, master, app_home: Path):
        super().__init__(master, padding=12)
        self.app_home = Path(app_home)
        self.container_dir = self.app_home / "VirtualPC"
        self.vm_catalog_dir = self.container_dir
        self.accounts_dir = self.container_dir / "Accounts"
        self.account_store_path = self.accounts_dir / "Accounts.inkvm"
        self._shared_account_container = None
        self._legacy_account_stores = []
        if VirtualMachineManager is None:
            raise RuntimeError(f"Не удалось загрузить менеджер виртуальных машин: {_vm_runtime_error}")
        self.vm_manager = VirtualMachineManager(self.vm_catalog_dir)
        self.selected_vm_id = self.vm_manager.list()[0].id
        self._vm_contexts: dict[str, dict] = {}
        self.container: InkVMContainer | None = None
        self.container_path = self.account_store_path
        self.last_account_path = self.accounts_dir / "last_account.dat"
        self.session = None
        self.session_window: tk.Toplevel | None = None
        self.boot_screen: ProjectAILockScreen | None = None
        self.account_tree: ttk.Treeview | None = None
        self.file_tree: ttk.Treeview | None = None
        self.explorer_nav_list = None
        self.explorer_path_var = None
        self._explorer_current_folder = ""
        self._explorer_category = "Все файлы"
        self._explorer_visible_items = {}
        self._explorer_icons = {}
        self.up_folder_button = None
        self.frozen = False
        self._profile_widgets: list[tk.Widget] = []
        self._account_widgets: list[tk.Widget] = []
        self.file_context_menu: tk.Menu | None = None
        self.runtime_open_root = self.container_dir / "RuntimeApps" / self.selected_vm_id
        self.compatibility_engine = CompatibilityEngine() if CompatibilityEngine is not None else None
        self.compatibility_window = None
        self.guest_runtime = QemuGuestManager(self.app_home) if QemuGuestManager is not None else None
        self._preview_photo = None
        self._preview_bg_path = self.container_dir / "LockScreen" / "scene_06.jpg"
        self._vm_switching = False
        self._updating_machine_tree = False
        self._dashboard_after_id = None
        self.disk_var = None
        self.disk_entry = None
        self.apply_disk_button = None
        self.disk_info_label = None
        self._disk_edit_vm_id = self.selected_vm_id
        self._qemu_repair_thread: threading.Thread | None = None
        self._qemu_repair_lock = threading.Lock()
        self._qemu_repair_started = False
        self._qemu_runtime_ready = False
        self._qemu_repair_error: str | None = None
        self._qemu_dependency_status = "Проверка компонентов гостевой ОС…" if self.guest_runtime is not None else "QEMU backend недоступен"
        self._qemu_ui_queue: queue.Queue = queue.Queue()
        self._qemu_event_after_id = None
        self._build()
        self._load_vm_context(self.selected_vm_id)
        self._refresh_dashboard()
        self._schedule_dashboard_refresh()
        self._schedule_qemu_event_poll()
        # Repair QEMU asynchronously: the main account UI must remain usable
        # while a first-time ~1 GB guest runtime is downloaded and installed.
        if self.guest_runtime is not None:
            self._start_qemu_dependency_repair()

    def _build(self) -> None:
        header = ttk.Frame(self)
        header.pack(fill="x")
        title_area = ttk.Frame(header)
        title_area.pack(side="left", fill="x", expand=True)
        ttk.Label(title_area, text="Виртуальные ПК", style="Title.TLabel").pack(anchor="w")
        self.status = ttk.Label(title_area, text="Нет запущенных виртуальных ПК", style="Muted.TLabel")
        self.status.pack(anchor="w", pady=(2, 0))
        ttk.Button(header, text="＋ Создать ПК", style="Accent.TButton", command=self.add_virtual_machine).pack(side="right")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, pady=(12, 8))
        left = ttk.Frame(body, width=258, padding=(0, 0, 10, 0))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        right = ttk.Frame(body, padding=(8, 0, 0, 0))
        right.pack(side="left", fill="both", expand=True)

        ttk.Label(left, text="Все виртуальные ПК", style="SubTitle.TLabel").pack(anchor="w", pady=(0, 6))
        self.machine_tree = ttk.Treeview(left, columns=("state", "ram", "disk"), show="tree headings", height=12, selectmode="browse")
        self.machine_tree.heading("#0", text="Имя")
        self.machine_tree.heading("state", text="Статус")
        self.machine_tree.heading("ram", text="RAM")
        self.machine_tree.heading("disk", text="Диск")
        self.machine_tree.column("#0", width=128, minwidth=116)
        self.machine_tree.column("state", width=52, minwidth=48, anchor="center")
        self.machine_tree.column("ram", width=60, minwidth=54, anchor="e")
        self.machine_tree.column("disk", width=62, minwidth=56, anchor="e")
        self.machine_tree.pack(fill="both", expand=True)
        self.machine_tree.bind("<<TreeviewSelect>>", self._on_machine_tree_select)
        ttk.Label(left, text="Выбирай любую машину: запущенные ПК продолжают работать, пока ты смотришь другой.",
                  style="Muted.TLabel", wraplength=228, justify="left").pack(anchor="w", pady=(7, 0))

        ttk.Label(right, text="Экран выбранного виртуального ПК", style="SubTitle.TLabel").pack(anchor="w", pady=(0, 6))
        preview_row = ttk.Frame(right)
        preview_row.pack(fill="both", expand=True)
        self.prev_vm_button = tk.Button(preview_row, text="‹", width=2, command=lambda: self._step_vm(-1),
                                        bg="#152a45", fg="#f5f8ff", activebackground="#29496f",
                                        activeforeground="#ffffff", relief="flat", bd=0,
                                        font=("Segoe UI", 24, "bold"), cursor="hand2")
        self.prev_vm_button.pack(side="left", fill="y", padx=(0, 6))
        self.preview_canvas = tk.Canvas(preview_row, height=330, bg="#071426", highlightthickness=1,
                                        highlightbackground="#425a79", bd=0)
        self.preview_canvas.pack(side="left", fill="both", expand=True)
        self.next_vm_button = tk.Button(preview_row, text="›", width=2, command=lambda: self._step_vm(1),
                                        bg="#152a45", fg="#f5f8ff", activebackground="#29496f",
                                        activeforeground="#ffffff", relief="flat", bd=0,
                                        font=("Segoe UI", 24, "bold"), cursor="hand2")
        self.next_vm_button.pack(side="left", fill="y", padx=(6, 0))
        self.preview_canvas.bind("<Configure>", lambda _e: self._render_preview())
        self.preview_canvas.configure(takefocus=True)
        self.preview_canvas.bind("<Left>", self._on_carousel_left)
        self.preview_canvas.bind("<Right>", self._on_carousel_right)

        details = ttk.Frame(right)
        details.pack(fill="x", pady=(8, 0))
        self.selected_vm_label = ttk.Label(details, text="Project AI PC", style="SubTitle.TLabel")
        self.selected_vm_label.pack(side="left", anchor="w")
        self.vm_position_label = ttk.Label(details, text="1 / 1", style="Muted.TLabel")
        self.vm_position_label.pack(side="right", padx=(10, 0))
        self.selected_vm_state = ttk.Label(details, text="Выключен", style="Muted.TLabel")
        self.selected_vm_state.pack(side="right", anchor="e")

        controls = ttk.LabelFrame(self, text="Управление выбранным ПК", padding=10)
        controls.pack(fill="x", pady=(0, 8))
        ram_row = ttk.Frame(controls)
        ram_row.pack(fill="x")
        ttk.Label(ram_row, text="Лимит RAM (МБ):").pack(side="left")
        self.ram_var = tk.StringVar(value="")
        self.ram_entry = ttk.Entry(ram_row, textvariable=self.ram_var, width=12)
        self.ram_entry.pack(side="left", padx=(7, 8))
        self.ram_entry.bind("<Return>", lambda _event: self.apply_ram())
        self._ram_edit_vm_id = self.selected_vm_id
        self.apply_ram_button = ttk.Button(ram_row, text="Применить RAM", command=self.apply_ram)
        self.apply_ram_button.pack(side="left")
        self.ram_budget_label = ttk.Label(controls, text="", style="Muted.TLabel")
        self.ram_budget_label.pack(anchor="w", pady=(5, 0))
        self.ram_usage_label = ttk.Label(controls, text="Гостевая память выделяется по мере использования.", style="Muted.TLabel")
        self.ram_usage_label.pack(anchor="w", pady=(2, 0))

        disk_row = ttk.Frame(controls)
        disk_row.pack(fill="x", pady=(8, 0))
        ttk.Label(disk_row, text="Размер системного диска ВМ (ГБ):").pack(side="left")
        self.disk_var = tk.StringVar(value="20")
        self.disk_entry = ttk.Entry(disk_row, textvariable=self.disk_var, width=9)
        self.disk_entry.pack(side="left", padx=(7, 8))
        self.disk_entry.bind("<Return>", lambda _event: self.apply_disk_limit())
        self._disk_edit_vm_id = self.selected_vm_id
        self.apply_disk_button = ttk.Button(disk_row, text="Применить размер", command=self.apply_disk_limit)
        self.apply_disk_button.pack(side="left")
        self.disk_info_label = ttk.Label(controls, text="Системный диск ОС ещё не создан", style="Muted.TLabel")
        self.disk_info_label.pack(anchor="w", pady=(4, 0))

        action_row = ttk.Frame(controls)
        action_row.pack(fill="x", pady=(9, 0))
        self.start_button = ttk.Button(action_row, text="Запустить", style="Accent.TButton", command=self.start)
        self.start_button.pack(side="left")
        self.shutdown_button = ttk.Button(action_row, text="Выключить", command=self.shutdown, state="disabled")
        self.shutdown_button.pack(side="left", padx=(7, 0))
        self.freeze_button = ttk.Button(action_row, text="Заморозить", command=self.toggle_freeze, state="disabled")
        self.freeze_button.pack(side="left", padx=(7, 0))
        self.delete_vm_button = ttk.Button(action_row, text="Удалить ПК", command=self.delete_virtual_machine)
        self.delete_vm_button.pack(side="right")

        path_row = ttk.Frame(self)
        path_row.pack(fill="x")
        self.path_label = ttk.Label(path_row, text=str(self.container_path), style="Muted.TLabel")
        self.path_label.pack(side="left", fill="x", expand=True)
        ttk.Button(path_row, text="Открыть папку контейнера", command=self.open_container_folder).pack(side="right")
        ttk.Label(self, text=("Все виртуальные ПК используют общую папку Accounts и один список учётных записей. "
                              "Системный диск QEMU, установленная ОС и программы остаются отдельными у каждой ВМ. "
                              "Общие файлы профиля доступны из любого виртуального ПК."),
                  style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(7, 0))

    def _new_context(self, vm_id: str) -> dict:
        container_path = self.account_store_path
        return {
            "container": self._shared_account_container,
            "container_path": container_path,
            "last_account_path": self.accounts_dir / "last_account.dat",
            "session": None,
            "session_window": None,
            "boot_screen": None,
            "account_tree": None,
            "file_tree": None,
            "explorer_nav_list": None,
            "explorer_path_var": None,
            "_explorer_current_folder": "",
            "_explorer_category": "Все файлы",
            "_explorer_visible_items": {},
            "_explorer_icons": {},
            "up_folder_button": None,
            "frozen": False,
            "_profile_widgets": [],
            "_account_widgets": [],
            "file_context_menu": None,
            "runtime_open_root": self.vm_catalog_dir / "RuntimeApps" / vm_id,
            "profile_hint": None,
            "add_account_button": None,
            "login_button": None,
            "rename_button": None,
            "delete_account_button": None,
            "add_file_button": None,
            "import_file_button": None,
            "open_file_button": None,
            "add_folder_button": None,
            "export_button": None,
            "delete_file_button": None,
            "logout_button": None,
            "change_session_button": None,
            "virtual_apps": None,
        }

    def _save_active_context(self) -> None:
        if not self.selected_vm_id:
            return
        context = self._vm_contexts.setdefault(self.selected_vm_id, self._new_context(self.selected_vm_id))
        for field in self._CONTEXT_FIELDS:
            context[field] = getattr(self, field, None)

    def _load_vm_context(self, vm_id: str) -> None:
        context = self._vm_contexts.setdefault(vm_id, self._new_context(vm_id))
        for field in self._CONTEXT_FIELDS:
            setattr(self, field, context.get(field))
        self.container_path = Path(self.account_store_path)
        self.container_dir = self.accounts_dir
        self.container = self._shared_account_container
        self.last_account_path = self.accounts_dir / "last_account.dat"
        self.runtime_open_root = Path(context.get("runtime_open_root") or (self.vm_catalog_dir / "RuntimeApps" / vm_id))

    def _hide_active_vm_windows(self) -> None:
        self._close_compatibility_center()
        if self.virtual_apps is not None:
            try:
                self.virtual_apps.hide_all()
            except Exception:
                pass
        if self.boot_screen is not None and not self.boot_screen.destroyed:
            try:
                self.boot_screen.window.withdraw()
            except tk.TclError:
                pass
        if self.session_window is not None:
            try:
                if self.session_window.winfo_exists():
                    self.session_window.withdraw()
            except tk.TclError:
                pass

    def select_virtual_machine(self, vm_id: str, *, reveal: bool = True) -> None:
        if vm_id not in self.vm_manager.machines:
            return
        if vm_id == self.selected_vm_id:
            # TreeviewSelect also fires after programmatic focus/selection. Do
            # not refresh the whole tree again or Tk will generate an endless
            # stream of selection events.
            return
        self._hide_active_vm_windows()
        self._save_active_context()
        self.selected_vm_id = vm_id
        self._load_vm_context(vm_id)
        self._refresh_dashboard()
        if reveal:
            vm = self.vm_manager.get(vm_id)
            if vm.running:
                self._reveal_active_vm_window()

    def _reveal_active_vm_window(self) -> None:
        # The shell (login screen / desktop) is the VM's main visible screen.
        # The file manager is a separate app window and must stay hidden unless
        # the user explicitly opened it before switching machines.
        shell = self.boot_screen.window if self.boot_screen and not self.boot_screen.destroyed else None
        window = shell
        if window is None and self.session is not None:
            window = self.session_window
        try:
            if window is not None and window.winfo_exists():
                window.deiconify()
                window.lift()
        except tk.TclError:
            pass
        if self.boot_screen is not None and not self.boot_screen.destroyed:
            self.boot_screen.set_paused(self.vm_manager.get(self.selected_vm_id).status == VMStatus.PAUSED)
        if self.virtual_apps is not None:
            try:
                self.virtual_apps.show_all()
            except Exception:
                pass

    def _on_machine_tree_select(self, _event=None) -> None:
        if self._updating_machine_tree:
            return
        selection = self.machine_tree.selection()
        if selection:
            self.select_virtual_machine(selection[0])

    def _step_vm(self, step: int) -> None:
        ids = [vm.id for vm in self.vm_manager.list()]
        if len(ids) < 2:
            return
        try:
            index = ids.index(self.selected_vm_id)
        except ValueError:
            index = 0
        self.select_virtual_machine(ids[(index + step) % len(ids)])

    def _on_carousel_left(self, _event=None):
        if self.winfo_exists() and self.winfo_ismapped():
            self._step_vm(-1)
            return "break"

    def _on_carousel_right(self, _event=None):
        if self.winfo_exists() and self.winfo_ismapped():
            self._step_vm(1)
            return "break"

    def _schedule_dashboard_refresh(self) -> None:
        if self._dashboard_after_id is not None:
            try:
                self.after_cancel(self._dashboard_after_id)
            except tk.TclError:
                pass
        try:
            self._dashboard_after_id = self.after(1000, self._dashboard_tick)
        except tk.TclError:
            self._dashboard_after_id = None

    def _dashboard_tick(self) -> None:
        self._dashboard_after_id = None
        try:
            if not self.winfo_exists():
                return
            self._refresh_dashboard()
            self._schedule_dashboard_refresh()
        except tk.TclError:
            self._dashboard_after_id = None

    def add_virtual_machine(self) -> None:
        dialog = VMCreateDialog(
            self.winfo_toplevel(),
            initial_name=f"Project AI PC {len(self.vm_manager.list()) + 1}",
            available_ram_mb=max(0, self.vm_manager.ram_budget_mb - self.vm_manager.configured_ram_mb()),
        )
        self.winfo_toplevel().wait_window(dialog)
        if not dialog.result:
            return
        try:
            name, ram_mb, disk_limit_gb = dialog.result
            vm = self.vm_manager.create(name=name, ram_mb=ram_mb, disk_limit_gb=disk_limit_gb)
            self.select_virtual_machine(vm.id, reveal=False)
        except Exception as exc:
            messagebox.showerror("Создание виртуального ПК", str(exc), parent=self.winfo_toplevel())

    def delete_virtual_machine(self) -> None:
        vm = self.vm_manager.get(self.selected_vm_id)
        if vm.running or (self.guest_runtime is not None and self.guest_runtime.is_running(vm.id)):
            messagebox.showwarning("Виртуальный ПК запущен", "Сначала выключи выбранную виртуальную машину и гостевую ОС.", parent=self.winfo_toplevel())
            return
        if len(self.vm_manager.list()) <= 1:
            messagebox.showinfo("Удаление", "Нельзя удалить последнюю виртуальную машину.", parent=self.winfo_toplevel())
            return
        if not messagebox.askyesno("Удалить виртуальный ПК", f"Удалить запись «{vm.name}»? Файл .inkvm будет сохранён, чтобы не потерять данные.", parent=self.winfo_toplevel()):
            return
        old_id = self.selected_vm_id
        try:
            context = self._vm_contexts.pop(old_id, None)
            if context:
                for key in ("virtual_apps", "boot_screen", "session_window"):
                    obj = context.get(key)
                    try:
                        if key == "boot_screen" and obj and not obj.destroyed:
                            obj.destroy()
                        elif obj and obj.winfo_exists():
                            obj.destroy()
                    except Exception:
                        pass
            self.vm_manager.delete(old_id)
            self.selected_vm_id = self.vm_manager.list()[0].id
            self._load_vm_context(self.selected_vm_id)
            self._refresh_dashboard()
        except Exception as exc:
            messagebox.showerror("Удаление виртуального ПК", str(exc), parent=self.winfo_toplevel())

    def apply_ram(self) -> None:
        raw = self.ram_var.get().replace("МБ", "").strip()
        try:
            if not raw.isdigit():
                raise VMError("Введи целое число мегабайт, например 1536.")
            self.vm_manager.set_ram(self.selected_vm_id, int(raw))
            self._ram_edit_vm_id = self.selected_vm_id
            self._refresh_dashboard()
        except Exception as exc:
            messagebox.showerror("Изменение RAM", str(exc), parent=self.winfo_toplevel())

    def apply_disk_limit(self) -> None:
        raw = self.disk_var.get().strip() if self.disk_var is not None else ""
        try:
            if not raw.isdigit():
                raise VMError("Введи целое число гигабайт, например 40.")
            limit_gb = int(raw)
            vm = self.vm_manager.get(self.selected_vm_id)
            if vm.running:
                raise VMError("Чтобы изменить максимальный размер диска, сначала выключи виртуальный ПК.")
            self.vm_manager.set_disk_limit_gb(self.selected_vm_id, limit_gb)
            self._disk_edit_vm_id = self.selected_vm_id
            self._refresh_dashboard()
        except Exception as exc:
            messagebox.showerror("Размер виртуального диска", str(exc), parent=self.winfo_toplevel())

    def _refresh_dashboard(self) -> None:
        if not hasattr(self, "machine_tree"):
            return
        selected = self.selected_vm_id
        self._updating_machine_tree = True
        try:
            self.machine_tree.delete(*self.machine_tree.get_children())
            running = 0
            for vm in self.vm_manager.list():
                guest_active = bool(self.guest_runtime and self.guest_runtime.is_running(vm.id))
                vm_active = vm.status in {VMStatus.RUNNING, VMStatus.PAUSED, VMStatus.STARTING}
                if vm_active or guest_active:
                    running += 1
                state = {
                    VMStatus.STOPPED: "Выкл.",
                    VMStatus.STARTING: "Запуск",
                    VMStatus.RUNNING: "Активен",
                    VMStatus.PAUSED: "Пауза",
                    VMStatus.ERROR: "Ошибка",
                }.get(vm.status, "Неизв.")
                if guest_active:
                    state = "ОС QEMU"
                ram_cell = (f"{vm.ram_mb / 1024:.1f}ГБ"
                            if vm.ram_mb >= 1024 else f"{vm.ram_mb}МБ")
                guest_disk = self.guest_runtime.disk_path(vm.id) if self.guest_runtime is not None else None
                disk_used_gb = (guest_disk.stat().st_size / (1024 ** 3)
                                if guest_disk is not None and guest_disk.is_file() else 0.0)
                disk_cell = f"{disk_used_gb:.1f}/{vm.disk_limit_gb}Г"
                self.machine_tree.insert("", "end", iid=vm.id, text=vm.name,
                                         values=(state, ram_cell, disk_cell))
            if selected in self.vm_manager.machines:
                self.machine_tree.selection_set(selected)
                self.machine_tree.focus(selected)
        finally:
            self._updating_machine_tree = False
        vm = self.vm_manager.get(self.selected_vm_id)
        self.selected_vm_label.configure(text=vm.name)
        vm_list = self.vm_manager.list()
        vm_ids = [item.id for item in vm_list]
        vm_index = vm_ids.index(vm.id) if vm.id in vm_ids else 0
        self.vm_position_label.configure(text=f"{vm_index + 1} / {len(vm_list)}")
        arrows_state = "normal" if len(vm_list) > 1 else "disabled"
        self.prev_vm_button.configure(state=arrows_state)
        self.next_vm_button.configure(state=arrows_state)
        guest_active = bool(self.guest_runtime and self.guest_runtime.is_running(vm.id))
        state_text = {
            VMStatus.STOPPED: "Выключен",
            VMStatus.STARTING: "Запуск…",
            VMStatus.RUNNING: f"Запущен · {vm.uptime_seconds} с",
            VMStatus.PAUSED: "Заморожен",
            VMStatus.ERROR: "Ошибка",
        }.get(vm.status, "Неизвестно")
        if guest_active:
            state_text += " · ОС QEMU работает"
        self.selected_vm_state.configure(text=state_text)
        status_text = f"Запущено: {running} из {len(self.vm_manager.list())} виртуальных ПК"
        if self._qemu_dependency_status:
            status_text += f" · {self._qemu_dependency_status}"
        self.status.configure(text=status_text)
        # Do not overwrite text while the user is editing; the old periodic
        # refresh reset this field every second and made manual input impossible.
        current_focus = self.focus_get()
        editing_ram = current_focus is self.ram_entry
        if self._ram_edit_vm_id != self.selected_vm_id or not editing_ram:
            self.ram_var.set(str(vm.ram_mb))
            self._ram_edit_vm_id = self.selected_vm_id
        used = self.vm_manager.configured_ram_mb()
        self.ram_budget_label.configure(text=f"Суммарные лимиты: {used} / {self.vm_manager.ram_budget_mb} МБ")
        self.ram_usage_label.configure(text=f"Выделено гостевой ОС: {vm.ram_mb} МБ. Фактическое использование RAM смотри в диспетчере задач внутри гостевой ОС.")
        editing_disk = self.disk_entry is not None and self.focus_get() is self.disk_entry
        if self.disk_var is not None and (self._disk_edit_vm_id != self.selected_vm_id or not editing_disk):
            self.disk_var.set(str(vm.disk_limit_gb))
            self._disk_edit_vm_id = self.selected_vm_id
        if self.disk_info_label is not None:
            guest_disk = self.guest_runtime.disk_path(vm.id) if self.guest_runtime is not None else None
            guest_size = guest_disk.stat().st_size / (1024 ** 3) if guest_disk is not None and guest_disk.is_file() else 0.0
            vault_size = self.account_store_path.stat().st_size / (1024 ** 3) if self.account_store_path.is_file() else 0.0
            vault_limit = (self.container.storage_limit_bytes / (1024 ** 3)) if self.container is not None else 20.0
            self.disk_info_label.configure(
                text=f"Общий аккаунтный архив: {vault_size:.3f}/{vault_limit:.0f} ГБ · системный qcow2 этой ВМ: {guest_size:.3f}/{vm.disk_limit_gb} ГБ"
            )
        self.path_label.configure(text="Общий контейнер учётных записей: VirtualPC\\Accounts\\Accounts.inkvm")
        is_running = vm.running or guest_active
        self.shutdown_button.configure(state="normal" if is_running else "disabled")
        self.freeze_button.configure(state="normal" if vm.status in {VMStatus.RUNNING, VMStatus.PAUSED} else "disabled",
                                     text="Продолжить" if vm.status == VMStatus.PAUSED else "Заморозить")
        self.start_button.configure(text="Открыть экран" if is_running else "Запустить", state="normal")
        self.ram_entry.configure(state="disabled" if is_running else "normal")
        self.apply_ram_button.configure(state="disabled" if is_running else "normal")
        if self.disk_entry is not None:
            self.disk_entry.configure(state="disabled" if is_running else "normal")
            self.apply_disk_button.configure(state="disabled" if is_running else "normal")
        self.delete_vm_button.configure(state="disabled" if is_running or guest_active or len(self.vm_manager.list()) <= 1 else "normal")
        self._render_preview()

    def _render_preview(self) -> None:
        if not hasattr(self, "preview_canvas"):
            return
        try:
            self.preview_canvas.delete("all")
            width = max(300, self.preview_canvas.winfo_width())
            height = max(190, self.preview_canvas.winfo_height())
            vm = self.vm_manager.get(self.selected_vm_id)
            background = None
            if Image is not None and self._preview_bg_path.is_file():
                try:
                    with Image.open(self._preview_bg_path) as source:
                        background = ImageOps.fit(source.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS)
                    overlay = Image.new("RGB", (width, height), "#071426")
                    background = Image.blend(background, overlay, 0.30)
                    self._preview_photo = ImageTk.PhotoImage(background)
                    self.preview_canvas.create_image(0, 0, image=self._preview_photo, anchor="nw")
                except Exception:
                    background = None
            if background is None:
                self.preview_canvas.configure(bg="#0b172a")
            shade = "gray50" if vm.status == VMStatus.PAUSED else "gray25"
            self.preview_canvas.create_rectangle(0, 0, width, height, fill="#061329", stipple=shade, outline="")
            state = {
                VMStatus.STOPPED: "ВИРТУАЛЬНЫЙ ПК ВЫКЛЮЧЕН",
                VMStatus.STARTING: "ЗАПУСК ВИРТУАЛЬНОГО ПК",
                VMStatus.RUNNING: "ВИРТУАЛЬНЫЙ ПК РАБОТАЕТ",
                VMStatus.PAUSED: "ВИРТУАЛЬНЫЙ ПК ЗАМОРОЖЕН",
                VMStatus.ERROR: "ОШИБКА ВИРТУАЛЬНОГО ПК",
            }.get(vm.status, "PROJECT AI OS")
            self.preview_canvas.create_text(width / 2, height / 2 - 18, text="PROJECT AI OS",
                                            fill="#f4f7ff", font=("Segoe UI", max(18, int(height * 0.055)), "bold"))
            self.preview_canvas.create_text(width / 2, height / 2 + 22, text=state,
                                            fill="#d5e4f8", font=("Segoe UI", max(10, int(height * 0.026)), "bold"))
            footer = f"{vm.name}   •   RAM {vm.ram_used_mb}/{vm.ram_mb} МБ"
            if vm.status == VMStatus.RUNNING:
                footer += f"   •   {vm.uptime_seconds} с"
            self.preview_canvas.create_text(width / 2, height - 20, text=footer,
                                            fill="#dce7f7", font=("Segoe UI", max(9, int(height * 0.022))))
            guest_active = bool(self.guest_runtime and self.guest_runtime.is_running(vm.id))
            preview_note = "Полная гостевая ОС работает в окне QEMU" if guest_active else "Открой гостевую ОС, чтобы запускать оригинальные программы внутри неё"
            self.preview_canvas.create_text(width / 2, height - 45,
                                            text=preview_note,
                                            fill="#b9c9df", font=("Segoe UI", max(8, int(height * 0.019))))
        except tk.TclError:
            pass

    def _ensure_container(self) -> InkVMContainer:
        if InkVMContainer is None or DPAPIProtector is None:
            raise RuntimeError(
                "Не найдены криптографические библиотеки Project AI (cryptography и argon2-cffi). "
                "Подключи интернет на время установки этих компонентов и перезапусти приложение. "
                f"Подробность: {_INKVM_IMPORT_ERROR}"
            )
        if os.name != "nt":
            raise OSError("Рабочее открытие .inkvm в этой версии доступно в Windows 11 через DPAPI.")
        if self._shared_account_container is not None:
            self.container = self._shared_account_container
            self.container_path = self.account_store_path
            return self.container
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self._migrate_legacy_account_store()
        self.container_path = self.account_store_path
        self.container_dir = self.accounts_dir
        protector = DPAPIProtector()
        if self.container_path.is_file():
            self.container = InkVMContainer(self.container_path, protector)
        else:
            self.container = InkVMContainer.create(self.container_path, protector)
        self._shared_account_container = self.container
        # The account vault is global. Guest OS disks remain per VM.
        image_path = self.app_home / "VirtualPC" / "Boot" / "ProjectAI_OS.img"
        if image_path.is_file():
            ai_session = self.container.login_ai_for_service()
            target = "System/Boot/ProjectAI_OS.img"
            if not any(item["path"] == target for item in ai_session.list_items()):
                ai_session.add_file(image_path, target)
        self._save_active_context()
        return self.container

    def _migrate_legacy_account_store(self) -> None:
        """Move old per-VM vault files into the central Accounts folder without deleting data."""
        if self.account_store_path.exists():
            return
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        candidates = []
        for vm in self.vm_manager.list():
            legacy_path = self.vm_manager.container_path(vm.id)
            if legacy_path.is_file() and legacy_path.resolve() != self.account_store_path.resolve():
                candidates.append((vm.id, legacy_path))
        if not candidates:
            return
        # Prefer the original primary VM's vault; otherwise use the first saved VM.
        primary = next((item for item in candidates if item[0] == "vm-main"), candidates[0])
        source = primary[1]
        temp = self.account_store_path.with_suffix(".migrate.tmp")
        import shutil
        shutil.copy2(source, temp)
        try:
            # Verify DPAPI + catalog before making the shared store visible.
            verified = InkVMContainer(temp, DPAPIProtector())
            verified.accounts()
            os.replace(temp, self.account_store_path)
        except Exception:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        # Keep a recoverable copy of the selected source and move every old
        # per-VM vault into the one Accounts directory. Secondary vaults cannot
        # be merged without their users' passwords, so they remain intact as
        # Legacy-<vm-id>.inkvm files for explicit later import.
        for vm_id, old_path in candidates:
            archive = self.accounts_dir / f"Legacy-{vm_id}.inkvm"
            if old_path.resolve() == self.account_store_path.resolve() or archive.exists():
                continue
            try:
                shutil.move(str(old_path), str(archive))
                self._legacy_account_stores.append(archive)
            except OSError:
                self._legacy_account_stores.append(old_path)
        if len(candidates) > 1:
            messagebox.showwarning(
                "Старые хранилища учётных записей",
                "Создано единое хранилище аккаунтов из одного прежнего контейнера. "
                "Остальные старые контейнеры сохранены в папке Accounts под именами Legacy-*.inkvm. "
                "Их аккаунты не объединялись автоматически, потому что для переноса зашифрованных профилей нужны пароли владельцев.",
                parent=self.winfo_toplevel(),
            )

    def choose_container(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.winfo_toplevel(), title="Открыть контейнер Project AI",
            filetypes=[("Project AI container", "*.inkvm"), ("All files", "*.*")],
        )
        if not path:
            return
        if self.session_window is not None and self.session_window.winfo_exists():
            messagebox.showwarning("Контейнер занят", "Сначала выключи текущую сессию виртуального ПК.", parent=self.winfo_toplevel())
            return
        try:
            selected_path = Path(path)
            selected_container = InkVMContainer(selected_path, DPAPIProtector())
            self.container_path = selected_path
            self.account_store_path = selected_path
            self.accounts_dir = selected_path.parent
            self.container_dir = self.accounts_dir
            self.container = selected_container
            self._shared_account_container = selected_container
            self.path_label.configure(text=str(self.container_path))
            self.status.configure(text="Общий контейнер учётных записей открыт")
        except Exception as exc:
            self.container = None
            messagebox.showerror("Не удалось открыть .inkvm", str(exc), parent=self.winfo_toplevel())

    def open_container_folder(self) -> None:
        """Do not hand the virtual-PC Explorer action to the host file manager."""
        if self.session is not None:
            self.open_profile_files()
            return
        messagebox.showinfo(
            "Зашифрованное хранилище",
            "Аккаунты и файлы виртуального ПК хранятся в общем зашифрованном контейнере Project AI. "
            "Войди в аккаунт, чтобы открыть его содержимое во встроенном Проводнике.",
            parent=self.winfo_toplevel(),
        )

    def start(self) -> None:
        vm = self.vm_manager.get(self.selected_vm_id)
        try:
            if vm.status == VMStatus.PAUSED:
                vm.resume()
            elif vm.status == VMStatus.STOPPED:
                vm.start()
            elif vm.status == VMStatus.ERROR:
                raise VMError(vm.last_error or "Виртуальная машина завершилась с ошибкой.")
            if self.boot_screen is not None and not self.boot_screen.destroyed:
                self.boot_screen.set_paused(False)
                self.boot_screen.window.deiconify()
                self.boot_screen.window.lift()
            elif self.session_window is not None and self.session_window.winfo_exists() and self.session is not None:
                self.session_window.deiconify()
                self.session_window.lift()
            else:
                container = self._ensure_container()
                self._open_session_window(container)
            self.frozen = False
            self._apply_frozen_state()
            self.status.configure(text=f"Запущено: {sum(1 for item in self.vm_manager.list() if item.running)} из {len(self.vm_manager.list())} виртуальных ПК")
            self._save_active_context()
            self._refresh_dashboard()
        except Exception as exc:
            try:
                if vm.status in {VMStatus.RUNNING, VMStatus.STARTING} and self.boot_screen is None and self.session_window is None:
                    vm.stop()
            except Exception:
                pass
            messagebox.showerror("Не удалось запустить виртуальный ПК", str(exc), parent=self.winfo_toplevel())
            self._refresh_dashboard()

    def shutdown(self) -> None:
        vm = self.vm_manager.get(self.selected_vm_id)
        self._close_compatibility_center()
        if self.guest_runtime is not None:
            try:
                self.guest_runtime.stop(self.selected_vm_id, timeout=20.0)
            except Exception as guest_exc:
                messagebox.showwarning("Гостевая ОС", f"Не удалось корректно завершить гостевую ОС: {guest_exc}", parent=self.winfo_toplevel())
        self.session = None
        self.frozen = False
        try:
            shutil.rmtree(self.runtime_open_root, ignore_errors=True)
        except OSError:
            pass
        if self.boot_screen is not None:
            self.boot_screen.destroy()
            self.boot_screen = None
        if self.session_window is not None:
            try:
                if self.session_window.winfo_exists():
                    self.session_window.destroy()
            except tk.TclError:
                pass
        self.session_window = None
        self.account_tree = None
        self.file_tree = None
        self.profile_hint = None
        self._profile_widgets = []
        self._account_widgets = []
        self.file_context_menu = None
        try:
            vm.stop()
        except Exception as exc:
            messagebox.showerror("Выключение виртуального ПК", str(exc), parent=self.winfo_toplevel())
        self._save_active_context()
        self._refresh_dashboard()

    def toggle_freeze(self) -> None:
        vm = self.vm_manager.get(self.selected_vm_id)
        try:
            if vm.status == VMStatus.RUNNING:
                if self.guest_runtime is not None and self.guest_runtime.is_running(vm.id):
                    self.guest_runtime.pause(vm.id)
                vm.pause()
                self.frozen = True
            elif vm.status == VMStatus.PAUSED:
                vm.resume()
                if self.guest_runtime is not None and self.guest_runtime.is_running(vm.id):
                    self.guest_runtime.resume(vm.id)
                self.frozen = False
            else:
                return
            self._apply_frozen_state()
            if self.boot_screen is not None and not self.boot_screen.destroyed:
                self.boot_screen.set_paused(self.frozen)
            self._save_active_context()
            self._refresh_dashboard()
        except Exception as exc:
            messagebox.showerror("Состояние виртуального ПК", str(exc), parent=self.winfo_toplevel())

    @staticmethod
    def _set_widgets_enabled(widgets: list[tk.Widget], enabled: bool) -> None:
        for widget in widgets:
            try:
                if isinstance(widget, ttk.Treeview):
                    widget.state(["!disabled"] if enabled else ["disabled"])
                else:
                    widget.configure(state="normal" if enabled else "disabled")
            except tk.TclError:
                pass

    def _apply_frozen_state(self) -> None:
        state = "disabled" if self.frozen else "normal"
        for widget in self._account_widgets + self._profile_widgets:
            try:
                if isinstance(widget, ttk.Treeview):
                    widget.state(["disabled"] if self.frozen else ["!disabled"])
                else:
                    widget.configure(state=state)
            except tk.TclError:
                pass
        if self.boot_screen is not None and not self.boot_screen.destroyed:
            try:
                self.boot_screen.set_paused(self.frozen)
            except Exception:
                pass
        self._set_session_pause_overlay(self.frozen)
        if self.session_window is not None and self.session_window.winfo_exists():
            try:
                self.session_window.title("Project AI OS — ЗАМОРОЖЕНА" if self.frozen else "Project AI OS — Профиль")
            except tk.TclError:
                pass

    def _set_session_pause_overlay(self, paused: bool) -> None:
        window = self.session_window
        if window is None:
            return
        try:
            if not window.winfo_exists():
                return
            overlay = getattr(window, "_projectai_pause_overlay", None)
            if paused:
                if overlay is None or not overlay.winfo_exists():
                    overlay = tk.Frame(window, bg="#09182b", highlightthickness=1,
                                       highlightbackground="#8da6c7", bd=0)
                    overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
                    title = tk.Label(overlay, text="Ⅱ   ВИРТУАЛЬНЫЙ ПК ЗАМОРОЖЕН",
                                     bg="#09182b", fg="#f5f8ff",
                                     font=("Segoe UI", 20, "bold"))
                    title.place(relx=0.5, rely=0.46, anchor="center")
                    subtitle = tk.Label(overlay, text="Нажми «Продолжить» в панели виртуальных ПК",
                                        bg="#09182b", fg="#c5d4e8", font=("Segoe UI", 11))
                    subtitle.place(relx=0.5, rely=0.54, anchor="center")
                    for target in (overlay, title, subtitle):
                        target.bind("<Button-1>", lambda _e: "break")
                        target.bind("<Button-2>", lambda _e: "break")
                        target.bind("<Button-3>", lambda _e: "break")
                        target.bind("<KeyPress>", lambda _e: "break")
                    setattr(window, "_projectai_pause_overlay", overlay)
                    overlay.lift()
            elif overlay is not None:
                overlay.destroy()
                setattr(window, "_projectai_pause_overlay", None)
        except tk.TclError:
            pass

    def _make_explorer_icons(self) -> dict[str, object]:
        """Create crisp coloured 24px Explorer icons; keep PhotoImage refs alive."""
        if Image is None or ImageTk is None or ImageDraw is None:
            return {}
        icons = {}
        size = 72
        def finish(kind: str, draw_fn):
            image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            draw = ImageDraw.Draw(image)
            draw_fn(draw)
            image = image.resize((26, 26), Image.Resampling.LANCZOS)
            icons[kind] = ImageTk.PhotoImage(image)
        def folder(draw):
            draw.rounded_rectangle((7, 17, 64, 59), radius=8, fill="#1764ad", outline="#8bc9ff", width=2)
            draw.rounded_rectangle((9, 12, 34, 29), radius=5, fill="#f5c64c", outline="#ffe39a", width=2)
            draw.rounded_rectangle((7, 24, 64, 59), radius=7, fill="#e9ad35", outline="#ffe08a", width=2)
            draw.rounded_rectangle((10, 29, 61, 55), radius=5, fill="#f6ca62")
            draw.line((12, 31, 58, 31), fill="#fff0b5", width=2)
        def document(draw):
            draw.rounded_rectangle((17, 6, 56, 66), radius=5, fill="#eaf3ff", outline="#8eb9e9", width=3)
            draw.polygon([(43, 6), (56, 19), (43, 19)], fill="#9fc5ef")
            for y in (31, 40, 49, 57): draw.rounded_rectangle((24, y, 48, y+3), radius=1, fill="#6b91bf")
        def application(draw):
            draw.rounded_rectangle((7, 7, 65, 65), radius=13, fill="#1768b5", outline="#79c9ff", width=3)
            draw.rounded_rectangle((16, 16, 56, 56), radius=9, fill="#0c2e55")
            draw.polygon([(27, 21), (50, 36), (27, 51), (33, 36)], fill="#6be0bc")
            draw.polygon([(25, 22), (42, 36), (25, 50), (30, 36)], fill="#5ebcff")
        def image_icon(draw):
            draw.rounded_rectangle((6, 9, 66, 63), radius=8, fill="#edf5ff", outline="#88a9d1", width=3)
            draw.ellipse((45, 17, 56, 28), fill="#f7c85a")
            draw.polygon([(10, 54), (28, 31), (39, 43), (49, 34), (63, 54)], fill="#59a77a")
        def archive(draw):
            draw.rounded_rectangle((13, 6, 59, 66), radius=6, fill="#d58b39", outline="#f1c17d", width=3)
            for y in range(17, 57, 8): draw.rectangle((32, y, 40, y+6), fill="#69482e")
        finish("folder", folder); finish("document", document); finish("application", application)
        finish("image", image_icon); finish("archive", archive)
        return icons

    def _open_session_window(self, container: InkVMContainer) -> None:
        win = tk.Toplevel(self.winfo_toplevel())
        self.session_window = win
        win.title("Project AI — Проводник")
        win.geometry("1040x690")
        win.minsize(820, 540)
        win.resizable(True, True)
        win.transient(self.winfo_toplevel())
        win.protocol("WM_DELETE_WINDOW", self._hide_profile_window)

        outer = ttk.Frame(win, padding=12)
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 10))
        heading = ttk.Frame(header)
        heading.pack(side="left", fill="x", expand=True)
        ttk.Label(heading, text="Проводник", font=("Segoe UI", 17, "bold")).pack(anchor="w")
        self.profile_hint = ttk.Label(heading, text="Файлы текущей учётной записи", style="Muted.TLabel")
        self.profile_hint.pack(anchor="w", pady=(2, 0))
        self.add_file_button = ttk.Button(header, text="＋ Добавить файлы", style="Accent.TButton",
                                          command=self.import_files_to_profile)
        self.add_file_button.pack(side="right")
        self.import_file_button = ttk.Button(header, text="Добавить папку", command=self.import_folder_to_profile)
        self.import_file_button.pack(side="right", padx=(0, 8))

        content = ttk.Frame(outer)
        content.pack(fill="both", expand=True)
        left = ttk.Frame(content, width=205, padding=(0, 0, 12, 0))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        right = ttk.Frame(content)
        right.pack(side="left", fill="both", expand=True)

        ttk.Label(left, text="Быстрый доступ", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(2, 8))
        self.explorer_nav_list = tk.Listbox(
            left, height=10, bg="#101f35", fg="#e5efff", selectbackground="#245a91",
            selectforeground="#ffffff", activestyle="none", borderwidth=0, highlightthickness=0,
            font=("Segoe UI", 10), exportselection=False
        )
        self.explorer_nav_list.pack(fill="x")
        self.explorer_nav_categories = ["Все файлы", "Документы", "Изображения", "Программы", "Архивы"]
        for category in self.explorer_nav_categories:
            self.explorer_nav_list.insert("end", category)
        self.explorer_nav_list.selection_set(0)
        self.explorer_nav_list.bind("<<ListboxSelect>>", self._on_explorer_category)
        ttk.Label(left, text="Файлы хранятся в зашифрованном профиле .inkvm.",
                  style="Muted.TLabel", wraplength=190, justify="left").pack(anchor="w", pady=(12, 0))

        toolbar = ttk.Frame(right)
        toolbar.pack(fill="x", pady=(0, 8))
        self.up_folder_button = ttk.Button(toolbar, text="← Назад", command=self.go_up_folder)
        self.up_folder_button.pack(side="left")
        ttk.Button(toolbar, text="⌂ Домой", command=self.go_home).pack(side="left", padx=(6, 0))
        self.add_folder_button = ttk.Button(toolbar, text="Новая папка", command=self.add_folder)
        self.add_folder_button.pack(side="left", padx=(6, 0))
        self.open_file_button = ttk.Button(toolbar, text="Открыть", style="Accent.TButton", command=self.open_selected_file)
        self.open_file_button.pack(side="left", padx=(6, 0))
        self.export_button = ttk.Button(toolbar, text="Экспорт", command=self.export_file)
        self.export_button.pack(side="left", padx=(6, 0))
        self.delete_file_button = ttk.Button(toolbar, text="Удалить", command=self.delete_file)
        self.delete_file_button.pack(side="left", padx=(6, 0))
        self.explorer_path_var = tk.StringVar(value="Этот компьютер  ›  Профиль")
        pathbar = ttk.Entry(right, textvariable=self.explorer_path_var, state="readonly")
        pathbar.pack(fill="x", pady=(0, 8), ipady=3)

        table_frame = ttk.Frame(right)
        table_frame.pack(fill="both", expand=True)
        self.file_tree = ttk.Treeview(table_frame, columns=("kind", "size"),
                                      show="tree headings", selectmode="browse")
        self.file_tree.heading("#0", text="Имя")
        self.file_tree.heading("kind", text="Тип")
        self.file_tree.heading("size", text="Размер")
        self.file_tree.column("#0", width=440, minwidth=220, stretch=True)
        self.file_tree.column("kind", width=150, minwidth=100, anchor="center", stretch=False)
        self.file_tree.column("size", width=130, minwidth=100, anchor="e", stretch=False)
        style = ttk.Style()
        style.configure("ProjectAI.Explorer.Treeview", rowheight=38, font=("Segoe UI", 10),
                        background="#101d30", fieldbackground="#101d30", foreground="#eaf2ff",
                        borderwidth=0, relief="flat")
        style.map("ProjectAI.Explorer.Treeview",
                  background=[("selected", "#284d78")],
                  foreground=[("selected", "#ffffff")])
        style.configure("ProjectAI.Explorer.Treeview.Heading", background="#1c2d46",
                        foreground="#dce8f8", font=("Segoe UI Semibold", 9),
                        borderwidth=0, relief="flat", padding=(10, 9))
        style.map("ProjectAI.Explorer.Treeview.Heading",
                  background=[("active", "#294363")], foreground=[("active", "#ffffff")])
        style.configure("ProjectAI.Explorer.Vertical.TScrollbar", background="#2a4264",
                        troughcolor="#0d1828", bordercolor="#0d1828", arrowcolor="#cbd9eb",
                        relief="flat", arrowsize=13)
        style.configure("ProjectAI.Explorer.Path.TEntry", fieldbackground="#101d30",
                        foreground="#eaf2ff", insertcolor="#ffffff", bordercolor="#344d70",
                        relief="flat", padding=(9, 7))
        self.file_tree.configure(style="ProjectAI.Explorer.Treeview")
        self.file_tree.pack(fill="both", expand=True)
        # Keep the Explorer surface visually clean; scrolling remains available
        # through wheel, PageUp/PageDown and keyboard navigation.
        self.file_tree.bind("<MouseWheel>", self._on_explorer_mousewheel)
        self.file_tree.bind("<Button-4>", lambda _e: self.file_tree.yview_scroll(-3, "units"))
        self.file_tree.bind("<Button-5>", lambda _e: self.file_tree.yview_scroll(3, "units"))
        self.file_tree.bind("<Prior>", lambda _e: self.file_tree.yview_scroll(-1, "pages"))
        self.file_tree.bind("<Next>", lambda _e: self.file_tree.yview_scroll(1, "pages"))
        self.file_tree.tag_configure("folder", foreground="#f0c66c")
        self.file_tree.tag_configure("application", foreground="#8fcaff")
        self.file_tree.tag_configure("document", foreground="#eaf2ff")
        self.file_tree.tag_configure("image", foreground="#8de0b0")
        self.file_tree.tag_configure("archive", foreground="#e6ae79")
        self.file_tree.bind("<Double-1>", self._on_explorer_double_click)
        self.file_tree.bind("<Button-3>", self._show_file_context_menu)
        self.file_context_menu = tk.Menu(self.file_tree, tearoff=0)
        self._explorer_icons = self._make_explorer_icons()
        self._explorer_current_folder = ""
        self._explorer_category = "Все файлы"

        footer = ttk.Frame(right, padding=(0, 9, 0, 0))
        footer.pack(fill="x")
        ttk.Label(footer, text="Зашифрованный профиль · изменения сохраняются в .inkvm",
                  style="Muted.TLabel").pack(side="left")
        self.logout_button = ttk.Button(footer, text="Выйти из профиля", command=self.logout)
        self.logout_button.pack(side="right")
        self.change_session_button = ttk.Button(footer, text="Пароль сессии…",
                                                 command=self.change_session_password, state="disabled")
        self.change_session_button.pack(side="right", padx=(0, 8))
        self._account_widgets = []
        self._profile_widgets = [self.explorer_nav_list, self.file_tree, self.add_file_button, self.import_file_button,
                                 self.open_file_button, self.add_folder_button, self.export_button,
                                 self.delete_file_button, self.logout_button, self.change_session_button,
                                 ]
        self._set_widgets_enabled(self._profile_widgets, False)
        self._refresh_files()
        win.withdraw()
        self._show_boot_screen()

    def _show_boot_screen(self) -> None:
        if ProjectAILockScreen is None:
            raise RuntimeError(f"Не удалось загрузить экран входа Project AI: {_LOCK_SCREEN_IMPORT_ERROR}")
        if self.boot_screen is not None:
            self.boot_screen.destroy()
        self.boot_screen = ProjectAILockScreen(
            self.winfo_toplevel(), self.app_home / "VirtualPC" / "LockScreen",
            self.container.accounts, self._boot_add_account, self._boot_login, self._boot_shutdown,
            last_account_id=self._load_last_account_id(),
            on_open_files=self.open_profile_files,
            on_logout=self.logout,
            on_import_files=self.import_files_to_profile,
            on_import_folder=self.import_folder_to_profile,
            on_launch_edge=self.launch_edge,
            on_launch_guest=self.launch_guest_os,
            on_open_compatibility=self.open_compatibility_center,
            on_open_notepad=self.open_virtual_notepad,
            on_open_terminal=self.open_virtual_terminal,
            on_open_settings=self.open_virtual_settings,
            desktop_items_provider=self.get_desktop_items,
            desktop_layout_provider=self.get_desktop_layout,
            on_save_desktop_layout=self.save_desktop_layout,
            on_create_desktop_folder=self.create_desktop_folder,
            on_create_desktop_shortcut=self.create_desktop_shortcut,
            on_open_desktop_item=self.open_desktop_item,
            on_delete_desktop_item=self.delete_desktop_item,
        )
        self.boot_screen.set_paused(self.frozen)
        self._save_active_context()

    def _load_last_account_id(self) -> str | None:
        try:
            value = self.last_account_path.read_text(encoding="ascii").strip()
            if len(value) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in value):
                return value.lower()
        except (OSError, UnicodeError):
            pass
        return None

    def _save_last_account_id(self, account_id: str) -> None:
        # Only the random opaque account ID is persisted; never store credentials here.
        if len(account_id) != 32 or any(ch not in "0123456789abcdef" for ch in account_id.lower()):
            return
        self.container_dir.mkdir(parents=True, exist_ok=True)
        temp = self.last_account_path.with_suffix(".tmp")
        temp.write_text(account_id.lower(), encoding="ascii")
        os.replace(temp, self.last_account_path)

    def _boot_add_account(self, name: str, password: str, session_password: str) -> str | None:
        """Create an account from the inline lock-screen form; never open a modal window."""
        if self.frozen or self.session is not None:
            return None
        account_id = self.container.add_account(name, password, session_password)
        self._refresh_accounts()
        return account_id

    def _boot_login(self, account_id: str, password: str, session_password: str) -> bool:
        if self.frozen or self.session is not None:
            return False
        for other_vm_id, context in self._vm_contexts.items():
            if other_vm_id == self.selected_vm_id:
                continue
            other_session = context.get("session") if context else None
            if other_session is not None and other_session.account_id.hex() == account_id:
                other_vm = self.vm_manager.get(other_vm_id)
                raise RuntimeError(
                    f"Эта учётная запись уже открыта в «{other_vm.name}». "
                    "Сначала выйди из неё в другом виртуальном ПК."
                )
        account = self.container._find_account(account_id)
        if account.get("kind") == "guest":
            self.session = self.container.login_guest()
        else:
            self.session = self.container.login(account_id, password, session_password)
        self._activate_virtual_apps()
        try:
            self._save_last_account_id(account_id)
        except OSError:
            # Login must remain successful even if the optional UI preference cannot be written.
            pass
        profile_note = "гостевой профиль без пароля" if self.session.is_guest else "зашифрованный профиль"
        self.profile_hint.configure(text=f"{self.session.account_name} · {profile_note}")
        self._explorer_current_folder = ""
        self._refresh_files()
        self._set_widgets_enabled(self._profile_widgets, True)
        if self.change_session_button is not None and self.session.is_guest:
            self.change_session_button.configure(state="disabled")
        self._set_widgets_enabled(self._account_widgets[1:], False)
        self._refresh_accounts()
        # Keep the fullscreen shell alive: its login view turns into the Project AI desktop.
        # The profile file window remains hidden until the user clicks the Explorer icon.
        if self.session_window is not None and self.session_window.winfo_exists():
            self.session_window.withdraw()
        self.status.configure(text=f"{self.vm_manager.get(self.selected_vm_id).name} · рабочий стол открыт · {self.session.account_name}")
        self._save_active_context()
        return True

    def _activate_virtual_apps(self) -> None:
        if self.session is None:
            return
        if VirtualAppSuite is None:
            raise RuntimeError(f"Не удалось загрузить встроенные приложения виртуального рабочего стола: {_VIRTUAL_APPS_IMPORT_ERROR}")
        if self.virtual_apps is not None and self.virtual_apps.session is self.session:
            return
        if self.virtual_apps is not None:
            try:
                self.virtual_apps.close_all()
            except Exception:
                pass
        parent = self.boot_screen.window if self.boot_screen is not None else self.winfo_toplevel()
        self.virtual_apps = VirtualAppSuite(parent, self.session, on_transfer_program=self.transfer_program_to_guest)
        self._save_active_context()

    def open_profile_files(self) -> None:
        """Open the built-in virtual Explorer; never open the host Windows Explorer."""
        if self.frozen or self.session is None:
            return
        self._activate_virtual_apps()
        self.virtual_apps.open_explorer()

    def open_virtual_notepad(self, path: str | None = None) -> None:
        if self.frozen or self.session is None:
            return
        self._activate_virtual_apps()
        self.virtual_apps.open_notepad(path)

    def open_virtual_terminal(self) -> None:
        if self.frozen or self.session is None:
            return
        self._activate_virtual_apps()
        self.virtual_apps.open_terminal()

    def open_virtual_settings(self) -> None:
        if self.frozen or self.session is None:
            return
        self._activate_virtual_apps()
        self.virtual_apps.open_settings()

    def get_desktop_items(self) -> list[dict]:
        if self.session is None:
            return []
        self._activate_virtual_apps()
        return self.virtual_apps.desktop_items()

    def get_desktop_layout(self) -> dict:
        if self.session is None:
            return {}
        self._activate_virtual_apps()
        return self.virtual_apps.desktop_layout()

    def save_desktop_layout(self, layout: dict) -> None:
        if self.session is None:
            return
        self._activate_virtual_apps()
        self.virtual_apps.save_desktop_layout(layout)

    def create_desktop_folder(self, name: str) -> str:
        self._activate_virtual_apps()
        return self.virtual_apps.create_desktop_folder(name)

    def create_desktop_shortcut(self, name: str, target: str) -> str:
        self._activate_virtual_apps()
        return self.virtual_apps.create_desktop_shortcut(name, target)

    def open_desktop_item(self, item: dict) -> None:
        self._activate_virtual_apps()
        self.virtual_apps.open_desktop_item(item)

    def delete_desktop_item(self, item: dict) -> None:
        if self.session is None or self.frozen or not isinstance(item, dict):
            return
        parent = self.boot_screen.window if self.boot_screen else self.winfo_toplevel()
        try:
            if item.get("type") == "shortcut":
                self.virtual_apps.delete_shortcut(str(item.get("id", "")))
            else:
                path = str(item.get("path", ""))
                if path and messagebox.askyesno("Удалить объект", f"Удалить «{Path(path).name}» из этого профиля?", parent=parent):
                    self.session.delete_item(path)
            if self.boot_screen is not None and not self.boot_screen.destroyed:
                self.boot_screen._refresh_desktop()
        except Exception as exc:
            messagebox.showerror("Удаление", str(exc), parent=parent)

    def _hide_profile_window(self) -> None:
        if self.session_window is not None and self.session_window.winfo_exists():
            self.session_window.withdraw()

    def _boot_shutdown(self) -> None:
        if messagebox.askyesno("Выключить виртуальный ПК", "Завершить текущую сессию Project AI?",
                                parent=self.boot_screen.window if self.boot_screen else self.winfo_toplevel()):
            self.shutdown()

    def _refresh_accounts(self) -> None:
        if self.account_tree is None:
            return
        self.account_tree.delete(*self.account_tree.get_children())
        for account in self.container.accounts():
            kind = account.get("kind")
            label = "Системная" if kind == "system" else "Гостевая · без пароля" if kind == "guest" else "Пользовательская"
            self.account_tree.insert("", "end", iid=account["id"], text=account["name"], values=(label,))

    def _selected_account(self) -> dict | None:
        if self.account_tree is None:
            return None
        selected = self.account_tree.selection()
        if not selected:
            messagebox.showinfo("Учётные записи", "Сначала выбери учётную запись.", parent=self.session_window)
            return None
        account_id = selected[0]
        return next((a for a in self.container.accounts() if a["id"] == account_id), None)

    def _on_account_select(self, _event=None) -> None:
        account = self._selected_account_silent()
        if account is None:
            return
        protected = account.get("kind") in {"system", "guest"}
        try:
            self.login_button.configure(state="disabled" if account.get("kind") == "system" or self.session else "normal")
            self.rename_button.configure(state="disabled" if protected or self.session else "normal")
            self.delete_account_button.configure(state="disabled" if protected or self.session else "normal")
            self.add_account_button.configure(state="disabled" if self.session else "normal")
        except tk.TclError:
            pass

    def _selected_account_silent(self) -> dict | None:
        if self.account_tree is None:
            return None
        selected = self.account_tree.selection()
        if not selected:
            return None
        return next((a for a in self.container.accounts() if a["id"] == selected[0]), None)

    def add_account(self) -> None:
        if self.frozen or self.session is not None:
            return
        dialog = AccountCreateDialog(self.session_window)
        self.session_window.wait_window(dialog)
        if not dialog.result:
            return
        try:
            self.container.add_account(*dialog.result)
            self._refresh_accounts()
        except Exception as exc:
            messagebox.showerror("Не удалось создать учётную запись", str(exc), parent=self.session_window)

    def login_selected(self) -> None:
        if self.frozen or self.session is not None:
            return
        account = self._selected_account()
        if not account or account.get("kind") == "system":
            return
        if account.get("kind") == "guest":
            try:
                self.session = self.container.login_guest()
                self._activate_virtual_apps()
                self.profile_hint.configure(text="Guest · гостевой профиль без пароля")
                self._explorer_current_folder = ""
                self._refresh_files()
                self._set_widgets_enabled(self._profile_widgets, True)
                self.change_session_button.configure(state="disabled")
                self._set_widgets_enabled(self._account_widgets[1:], False)
                self._refresh_accounts()
                if self.session_window is not None and self.session_window.winfo_exists():
                    self.session_window.withdraw()
                self.status.configure(text=f"{self.vm_manager.get(self.selected_vm_id).name} · рабочий стол открыт · Guest")
                self._save_active_context()
                return
            except Exception as exc:
                messagebox.showerror("Вход в Guest не выполнен", str(exc), parent=self.session_window)
                return
        dialog = LoginDialog(self.session_window, account["name"])
        self.session_window.wait_window(dialog)
        if not dialog.result:
            return
        try:
            self.session = self.container.login(account["id"], *dialog.result)
            self._activate_virtual_apps()
            self.profile_hint.configure(text=f"Открыт профиль: {self.session.account_name}")
            self._refresh_files()
            self._set_widgets_enabled(self._profile_widgets, True)
            self._set_widgets_enabled(self._account_widgets[1:], False)
        except Exception as exc:
            messagebox.showerror("Вход не выполнен", str(exc), parent=self.session_window)

    def rename_selected(self) -> None:
        if self.frozen or self.session is not None:
            return
        account = self._selected_account()
        if not account or account.get("kind") in {"system", "guest"}:
            return
        new_name = simpledialog.askstring("Переименовать", "Новое имя учётной записи:",
                                          initialvalue=account["name"], parent=self.session_window)
        if new_name is None:
            return
        try:
            self.container.rename_account(account["id"], new_name)
            self._refresh_accounts()
        except Exception as exc:
            messagebox.showerror("Не удалось переименовать", str(exc), parent=self.session_window)

    def delete_selected(self) -> None:
        if self.frozen or self.session is not None:
            return
        account = self._selected_account()
        if not account or account.get("kind") in {"system", "guest"}:
            return
        if not messagebox.askyesno(
            "Удалить учётную запись?",
            f"Удалить профиль «{account['name']}»? Ключ профиля будет удалён из каталога, поэтому доступ к его зашифрованным данным будет потерян.",
            parent=self.session_window,
        ):
            return
        try:
            self.container.delete_account(account["id"])
            self._refresh_accounts()
        except Exception as exc:
            messagebox.showerror("Не удалось удалить", str(exc), parent=self.session_window)

    def _make_file_icon(self, kind: str):
        return self._explorer_icons.get(kind) if isinstance(self._explorer_icons, dict) else None

    def _on_explorer_category(self, _event=None) -> None:
        if self.explorer_nav_list is None:
            return
        selection = self.explorer_nav_list.curselection()
        if selection:
            self._explorer_category = self.explorer_nav_categories[int(selection[0])]
            self._explorer_current_folder = ""
            self._refresh_files()

    def go_home(self) -> None:
        self._explorer_current_folder = ""
        self._refresh_files()

    def go_up_folder(self) -> None:
        if not self._explorer_current_folder:
            return
        path = PurePosixPath(self._explorer_current_folder)
        parent = path.parent.as_posix()
        self._explorer_current_folder = "" if parent == "." else parent
        self._refresh_files()

    def _on_explorer_double_click(self, _event=None) -> None:
        selected = self._selected_file_silent()
        if not selected:
            return
        path, item = selected
        if item.get("type") == "folder":
            self._explorer_current_folder = path
            self._refresh_files()
        else:
            self.open_selected_file()

    def _category_accepts(self, path: str, item_type: str) -> bool:
        if item_type == "folder" or self._explorer_category == "Все файлы":
            return True
        suffix = PurePosixPath(path).suffix.casefold()
        categories = {
            "Документы": {".txt", ".md", ".pdf", ".doc", ".docx", ".rtf", ".odt", ".csv", ".json", ".py", ".cpp", ".h"},
            "Изображения": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"},
            "Программы": {".exe", ".dll", ".com", ".msi", ".msix", ".appx", ".bat", ".cmd", ".ps1", ".py", ".pyw", ".jar"},
            "Архивы": {".zip", ".7z", ".rar", ".tar", ".gz"},
        }
        return suffix in categories.get(self._explorer_category, set())

    def _refresh_files(self) -> None:
        if self.file_tree is None or self.session is None:
            return
        self.file_tree.delete(*self.file_tree.get_children())
        self._explorer_visible_items = {}
        all_items = self.session.list_items()
        current_parts = PurePosixPath(self._explorer_current_folder).parts if self._explorer_current_folder else ()
        visible: dict[str, dict] = {}
        for item in all_items:
            path = PurePosixPath(item["path"])
            parts = path.parts
            if current_parts and parts[:len(current_parts)] != current_parts:
                continue
            relative = parts[len(current_parts):]
            if not relative:
                continue
            if self._explorer_category != "Все файлы" and item.get("type") == "file":
                # Category views search recursively, just like common Explorer
                # navigation shortcuts (Documents, Pictures, Applications).
                if self._category_accepts(item["path"], "file"):
                    visible[item["path"]] = item
                continue
            if len(relative) > 1:
                # In the main folder view display only the first nested directory.
                child_path = (PurePosixPath(*current_parts) / relative[0]).as_posix()
                visible.setdefault(child_path, {"path": child_path, "type": "folder", "size": 0, "synthetic": True})
            else:
                visible[item["path"]] = item

        def sort_key(pair):
            path, item = pair
            return (0 if item.get("type") == "folder" else 1, PurePosixPath(path).name.casefold())

        for index, (path, item) in enumerate(sorted(visible.items(), key=sort_key)):
            kind = item.get("type", "file")
            if not self._category_accepts(path, kind):
                continue
            suffix = PurePosixPath(path).suffix.casefold()
            if kind == "folder":
                icon_kind, kind_label, size, tag = "folder", "Папка", "—", "folder"
            elif suffix in {".exe", ".dll", ".com", ".msi", ".msix", ".appx", ".bat", ".cmd", ".ps1", ".py", ".pyw", ".jar"}:
                icon_kind, kind_label, size, tag = "application", "Приложение", f"{item.get('size', 0):,} Б".replace(",", " "), "application"
            elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}:
                icon_kind, kind_label, size, tag = "image", "Изображение", f"{item.get('size', 0):,} Б".replace(",", " "), "image"
            elif suffix in {".zip", ".7z", ".rar", ".tar", ".gz"}:
                icon_kind, kind_label, size, tag = "archive", "Архив", f"{item.get('size', 0):,} Б".replace(",", " "), "archive"
            else:
                icon_kind, kind_label, size, tag = "document", "Файл", f"{item.get('size', 0):,} Б".replace(",", " "), "document"
            iid = f"explorer-{index}"
            display_name = PurePosixPath(path).name
            self.file_tree.insert("", "end", iid=iid, text=display_name, image=self._make_file_icon(icon_kind),
                                  values=(kind_label, size), tags=(tag,))
            self._explorer_visible_items[iid] = (path, item)

        if self.explorer_path_var is not None:
            suffix = self._explorer_current_folder.replace("/", "  ›  ")
            category = self._explorer_category
            self.explorer_path_var.set("Этот компьютер  ›  " + category + ("  ›  " + suffix if suffix else ""))
        if self.up_folder_button is not None:
            self.up_folder_button.configure(state="normal" if self._explorer_current_folder else "disabled")

    def _on_explorer_mousewheel(self, event):
        if self.file_tree is None:
            return "break"
        delta = getattr(event, "delta", 0)
        if delta:
            units = -1 if delta > 0 else 1
            self.file_tree.yview_scroll(units * max(1, abs(int(delta)) // 120), "units")
        return "break"

    def _selected_file_silent(self):
        if self.session is None or self.file_tree is None:
            return None
        selected = self.file_tree.selection()
        if not selected:
            return None
        return self._explorer_visible_items.get(selected[0])

    def _selected_file(self) -> tuple[str, dict] | None:
        selected = self._selected_file_silent()
        if selected is None:
            messagebox.showinfo("Файлы", "Сначала выбери файл или папку.", parent=self.session_window)
        return selected

    def _active_dialog_parent(self):
        if self.boot_screen is not None and not self.boot_screen.destroyed:
            return self.boot_screen.window
        if self.session_window is not None and self.session_window.winfo_exists():
            return self.session_window
        return self.winfo_toplevel()

    def _unique_import_path(self, desired: str) -> str:
        desired = PurePosixPath(desired).as_posix().lstrip("/")
        existing = {item["path"] for item in self.session.list_items()}
        if desired not in existing:
            return desired
        path = PurePosixPath(desired)
        parent = path.parent.as_posix()
        stem, suffix = path.stem, path.suffix
        index = 2
        while True:
            candidate_name = f"{stem} ({index}){suffix}"
            candidate = candidate_name if parent == "." else f"{parent}/{candidate_name}"
            if candidate not in existing:
                return candidate
            index += 1

    def _after_import(self, imported: list[str], errors: list[str]) -> None:
        self._refresh_files()
        parent = self._active_dialog_parent()
        if imported:
            message = f"Добавлено файлов: {len(imported)}\nФайлы помещены непосредственно в профиль .inkvm."
            if errors:
                message += f"\nНе удалось импортировать: {len(errors)}"
            messagebox.showinfo("Добавление завершено", message, parent=parent)
        elif errors:
            messagebox.showerror("Добавление не выполнено", "\n".join(errors[:8]), parent=parent)

    def import_files_to_profile(self, paths=None) -> list[str]:
        """Copy host-selected files directly into the active encrypted .inkvm profile."""
        if self.frozen or self.session is None:
            return []
        if paths is None:
            paths = filedialog.askopenfilenames(
                parent=self._active_dialog_parent(),
                title="Добавить файлы в Project AI",
                filetypes=[("Все файлы", "*.*")],
            )
        if not paths:
            return []
        if isinstance(paths, (str, os.PathLike)):
            paths = [paths]
        imported: list[str] = []
        errors: list[str] = []
        for raw in paths:
            source = Path(raw)
            try:
                if source.is_symlink() or not source.is_file():
                    raise ValueError("Выбранный объект не является обычным файлом.")
                target = self._unique_import_path(source.name)
                self.session.add_file(source, target)
                imported.append(target)
            except Exception as exc:
                errors.append(f"{source.name}: {exc}")
        self._after_import(imported, errors)
        return imported

    def import_folder_to_profile(self, folder=None) -> list[str]:
        """Import a host folder recursively, keeping its relative directory structure."""
        if self.frozen or self.session is None:
            return []
        if folder is None:
            folder = filedialog.askdirectory(
                parent=self._active_dialog_parent(),
                title="Добавить папку в Project AI",
                mustexist=True,
            )
        if not folder:
            return []
        source_root = Path(folder)
        if not source_root.is_dir() or source_root.is_symlink():
            messagebox.showerror("Добавление папки", "Выбранная папка недоступна.", parent=self._active_dialog_parent())
            return []
        imported: list[str] = []
        errors: list[str] = []
        folder_name = source_root.name or "Папка"
        destination_root = PurePosixPath(folder_name)
        self.session.create_folder(destination_root.as_posix())
        for current, dirs, files in os.walk(source_root, followlinks=False):
            current_path = Path(current)
            dirs[:] = [name for name in dirs if not (current_path / name).is_symlink()]
            relative = current_path.relative_to(source_root)
            target_dir = destination_root if str(relative) == "." else destination_root / PurePosixPath(relative.as_posix())
            try:
                self.session.create_folder(target_dir.as_posix())
            except Exception as exc:
                errors.append(f"Папка {relative}: {exc}")
            for name in files:
                source = current_path / name
                try:
                    if source.is_symlink() or not source.is_file():
                        continue
                    target = self._unique_import_path((target_dir / name).as_posix())
                    self.session.add_file(source, target)
                    imported.append(target)
                except Exception as exc:
                    errors.append(f"{source.name}: {exc}")
        self._after_import(imported, errors)
        return imported

    def _show_file_context_menu(self, event) -> str:
        if self.frozen or self.session is None or self.file_tree is None:
            return "break"
        row = self.file_tree.identify_row(event.y)
        if row:
            self.file_tree.selection_set(row)
            self.file_tree.focus(row)
        else:
            for selected_id in self.file_tree.selection():
                self.file_tree.selection_remove(selected_id)
        menu = self.file_context_menu
        if menu is None:
            return "break"
        menu.delete(0, "end")
        selected = self._selected_file_silent()
        if selected and selected[1].get("type") == "file":
            suffix = PurePosixPath(selected[0]).suffix.casefold()
            if suffix in {".exe", ".dll"}:
                menu.add_command(label="Проверить в Центре совместимости…",
                                 command=lambda p=selected[0]: self.open_compatibility_center(p))
            else:
                menu.add_command(label="Открыть документ", command=self.open_selected_file)
            menu.add_command(label="Экспортировать в Windows…", command=self.export_file)
            menu.add_separator()
        menu.add_command(label="Добавить файлы с Windows…", command=self.import_files_to_profile)
        menu.add_command(label="Добавить папку с Windows…", command=self.import_folder_to_profile)
        menu.add_command(label="Центр совместимости Windows…", command=self.open_compatibility_center)
        if selected and selected[1].get("type") == "file":
            menu.add_separator()
            menu.add_command(label="Удалить из профиля", command=self.delete_file)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _selected_file_silent(self):
        if self.session is None or self.file_tree is None:
            return None
        selected = self.file_tree.selection()
        if not selected:
            return None
        path = self.file_tree.item(selected[0], "text")
        item = next((x for x in self.session.list_items() if x["path"] == path), None)
        return (path, item) if item else None

    def open_selected_file(self) -> None:
        if self.frozen or self.session is None:
            return
        selected = self._selected_file_silent()
        if not selected:
            messagebox.showinfo("Открыть файл", "Выбери файл в Проводнике.", parent=self._active_dialog_parent())
            return
        virtual_path, item = selected
        if item.get("type") == "folder":
            self._explorer_current_folder = virtual_path
            self._refresh_files()
            return
        self._open_virtual_file_in_windows(virtual_path)

    def _open_virtual_file_in_windows(self, virtual_path: str) -> None:
        """Open supported guest-profile documents in Project AI apps, never on the host."""
        if self.session is None or self.frozen:
            return
        extension = Path(virtual_path).suffix.casefold()
        if extension == ".dll":
            self.open_compatibility_center(virtual_path)
            return
        if extension in {".txt", ".md"}:
            self.open_virtual_notepad(virtual_path)
            return
        executable_extensions = {".exe", ".com", ".bat", ".cmd", ".ps1", ".msi",
                                 ".msix", ".appx", ".msixbundle", ".appxbundle",
                                 ".scr", ".vbs", ".js", ".wsf", ".hta", ".py", ".pyw", ".jar"}
        if extension in executable_extensions:
            self.transfer_program_to_guest(virtual_path)
            return
        messagebox.showinfo(
            "Открытие файла",
            "Для этого формата пока нет встроенного приложения. Файл остаётся в зашифрованном профиле и не будет открываться программой основного Windows.",
            parent=self._active_dialog_parent(),
        )

    def transfer_program_to_guest(self, virtual_path: str) -> None:
        """Copy an encrypted-profile installer to the current guest's temporary SMB share."""
        if self.session is None or self.frozen or self.guest_runtime is None:
            return
        vm = self.vm_manager.get(self.selected_vm_id)
        if not self.guest_runtime.is_running(vm.id):
            self.launch_guest_os()
        if not self.guest_runtime.is_running(vm.id):
            return
        if not self.guest_runtime.share_enabled(vm.id):
            messagebox.showwarning(
                "Общая папка гостевой ОС недоступна",
                "QEMU запущен, но на компьютере не найден Samba smbd.exe — компонент, "
                "нужный для передачи файлов в гостевую Windows.\n\n"
                "Программа не запускалась на основном Windows. Установи Samba в "
                "MSYS2 рядом с QEMU или перенеси установщик в гостевую ОС другим способом.",
                parent=self._active_dialog_parent(),
            )
            return
        try:
            shared_root = self.guest_runtime.shared_path(vm.id, self.session.account_id.hex())
            relative = PurePosixPath(virtual_path)
            if any(part in {"", ".", ".."} for part in relative.parts):
                raise ValueError("Недопустимый путь файла в профиле.")
            destination = shared_root / "Imports"
            for part in relative.parts:
                destination = destination / part
            destination.parent.mkdir(parents=True, exist_ok=True)
            self.session.export_file(virtual_path, destination)
            guest_path = r"\\10.0.2.4\qemu\Imports" + "\\" + "\\".join(relative.parts)
            messagebox.showinfo(
                "Установщик передан в гостевую ОС",
                "Оригинальный файл скопирован из зашифрованного .inkvm в временную общую папку QEMU.\n\n"
                "Внутри гостевой Windows открой Проводник и введи этот адрес: \n\n"
                f"{guest_path}\n\n"
                "Скопируй установщик, например, в папку Downloads гостевой Windows, "
                "и запускай его уже там. На основном Windows этот файл не запускался.\n\n"
                "Временная копия общей папки удаляется после выключения гостевой ОС.",
                parent=self._active_dialog_parent(),
            )
        except Exception as exc:
            messagebox.showerror("Передача программы в гостевую ОС", str(exc), parent=self._active_dialog_parent())

    def _close_compatibility_center(self) -> None:
        if self.compatibility_window is not None:
            try:
                if self.compatibility_window.window.winfo_exists():
                    self.compatibility_window.window.destroy()
            except tk.TclError:
                pass
        self.compatibility_window = None

    def open_compatibility_center(self, initial_path: str | None = None) -> None:
        """Open the in-guest PE inspection/preparation center for the active encrypted profile."""
        if self.frozen or self.session is None:
            messagebox.showinfo("Совместимость Windows", "Сначала войди в учётную запись Project AI.", parent=self._active_dialog_parent())
            return
        if CompatibilityCenter is None or self.compatibility_engine is None:
            messagebox.showerror("Совместимость Windows", f"Не удалось загрузить Compatibility Engine: {_COMPAT_IMPORT_ERROR}", parent=self._active_dialog_parent())
            return
        if self.compatibility_window is not None:
            try:
                if self.compatibility_window.window.winfo_exists():
                    self.compatibility_window.window.deiconify()
                    self.compatibility_window.window.lift()
                    return
            except tk.TclError:
                pass
        try:
            self.compatibility_window = CompatibilityCenter(
                self._active_dialog_parent(), self.session, self.compatibility_engine, initial_path=initial_path
            )
        except Exception as exc:
            messagebox.showerror("Центр совместимости", str(exc), parent=self._active_dialog_parent())

    def _post_qemu_status(self, message: str) -> None:
        """Queue worker progress; only the Tk main thread touches widgets."""
        try:
            self._qemu_ui_queue.put_nowait(("progress", str(message)))
        except Exception:
            pass

    def _schedule_qemu_event_poll(self) -> None:
        try:
            if self.winfo_exists():
                self._qemu_event_after_id = self.after(200, self._poll_qemu_events)
        except tk.TclError:
            self._qemu_event_after_id = None

    def _poll_qemu_events(self) -> None:
        self._qemu_event_after_id = None
        latest_progress = None
        completion_received = False
        completion_error = None
        try:
            while True:
                kind, value = self._qemu_ui_queue.get_nowait()
                if kind == "progress":
                    latest_progress = value
                elif kind == "finished":
                    completion_received = True
                    completion_error = value
        except queue.Empty:
            pass
        if latest_progress is not None and self.winfo_exists():
            self._qemu_dependency_status = latest_progress
            self._refresh_dashboard()
        if completion_received:
            self._finish_qemu_repair(completion_error)
        self._schedule_qemu_event_poll()

    def _finish_qemu_repair(self, error: str | None) -> None:
        if not self.winfo_exists():
            return
        self._qemu_repair_error = error
        self._qemu_runtime_ready = error is None
        self._qemu_repair_started = False
        if error is None:
            self._qemu_dependency_status = "QEMU и UEFI готовы"
        else:
            self._qemu_dependency_status = "QEMU пока недоступен · повтор при следующем запуске"
        self._refresh_dashboard()
        if error:
            try:
                self._write_panel_log("QEMU dependency repair failed: " + error)
            except Exception:
                pass

    def _write_panel_log(self, line: str) -> None:
        path = self.app_home / "Logs" / "dependency-repair.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="replace") as handle:
            handle.write(line.rstrip() + "\n")

    def _start_qemu_dependency_repair(self, *, force: bool = False) -> None:
        """Install or repair the guest runtime without blocking the account UI."""
        if self.guest_runtime is None:
            return
        with self._qemu_repair_lock:
            if self._qemu_repair_started:
                return
            if self._qemu_runtime_ready and not force:
                return
            self._qemu_repair_started = True
            self._qemu_repair_error = None
        self._post_qemu_status("Подготавливаю QEMU и UEFI…")

        def worker() -> None:
            error = None
            try:
                self.guest_runtime.ensure_runtime(progress=self._post_qemu_status)
            except Exception as exc:
                error = str(exc)
            try:
                self._qemu_ui_queue.put_nowait(("finished", error))
            except Exception:
                pass

        self._qemu_repair_thread = threading.Thread(
            target=worker, name="ProjectAI-QEMU-repair", daemon=True
        )
        self._qemu_repair_thread.start()

    def launch_edge(self) -> None:
        """Never launch the host browser as a substitute for the guest app."""
        self.launch_guest_os()

    def launch_guest_os(self) -> None:
        """Start the real OS disk for this VM through QEMU.

        The guest OS owns its desktop and processes. Windows applications must be
        installed in that guest just as they would be on a physical PC; this does
        not start host executables or create per-application sandboxes.
        """
        if self.frozen:
            return
        if self.session is None:
            messagebox.showinfo(
                "Гостевая ОС",
                "Сначала войди в аккаунт виртуального ПК Project AI.",
                parent=self._active_dialog_parent(),
            )
            return
        if self.guest_runtime is None:
            messagebox.showerror(
                "Гостевая ОС",
                f"Не удалось загрузить QEMU backend: {_QEMU_GUEST_IMPORT_ERROR}",
                parent=self._active_dialog_parent(),
            )
            return
        if not self._qemu_runtime_ready:
            if not self._qemu_repair_started:
                self._start_qemu_dependency_repair(force=bool(self._qemu_repair_error))
            detail = self._qemu_repair_error or "Компоненты ещё загружаются или проверяются."
            messagebox.showinfo(
                "Подготовка гостевой ОС",
                "Project AI автоматически проверяет и устанавливает QEMU, системные библиотеки и UEFI.\n\n"
                "Основное приложение и аккаунты остаются доступны. Повтори запуск гостевой ОС, "
                "когда в строке состояния появится «QEMU и UEFI готовы».\n\n"
                + ("Последняя ошибка: " + detail if self._qemu_repair_error else ""),
                parent=self._active_dialog_parent(),
            )
            return
        vm = self.vm_manager.get(self.selected_vm_id)
        if self.guest_runtime.is_running(vm.id):
            messagebox.showinfo(
                "Гостевая ОС уже запущена",
                "Полноценная гостевая ОС уже работает в своём окне QEMU. "
                "Все программы нужно открывать на её рабочем столе.",
                parent=self._active_dialog_parent(),
            )
            return

        iso_path = None
        has_disk = self.guest_runtime.has_guest_disk(vm.id)
        if not has_disk:
            messagebox.showinfo(
                "Первый запуск гостевой ОС",
                "Для этого виртуального ПК ещё нет системного диска.\n\n"
                "Для запуска оригинальных Windows-программ выбери ISO установщика Windows. "
                "Project AI не скачивает и не включает установочные образы в комплект.\n\n"
                "Для Windows 10 обычно достаточно совместимой BIOS/UEFI-конфигурации. "
                "Windows 11 в этой версии пока не поддерживается для установки: TPM 2.0 "
                "ещё не подключён и не проверен.\n\n"
                f"Выбранный лимит системного диска: {vm.disk_limit_gb} ГБ. Проверь требования "
                "выбранного ISO; при необходимости сначала увеличь лимит.\n\n"
                "После установки ОС этот же системный диск будет использоваться "
                "при следующих запусках.",
                parent=self._active_dialog_parent(),
            )
            iso_path = filedialog.askopenfilename(
                parent=self._active_dialog_parent(),
                title="Выбрать ISO гостевой операционной системы",
                filetypes=[("Образы ISO", "*.iso"), ("Все файлы", "*.*")],
            )
            if not iso_path:
                return
        else:
            attach = messagebox.askyesno(
                "Установочный ISO",
                "Подключить ISO-образ к уже существующему виртуальному диску?\n\n"
                "Выбери «Нет», чтобы загрузить установленную систему.",
                parent=self._active_dialog_parent(),
            )
            if attach:
                iso_path = filedialog.askopenfilename(
                    parent=self._active_dialog_parent(),
                    title="Подключить ISO к гостевой ОС",
                    filetypes=[("Образы ISO", "*.iso"), ("Все файлы", "*.*")],
                )
                if not iso_path:
                    return
        try:
            shared_dir = self.guest_runtime.shared_path(vm.id, self.session.account_id.hex())
            log_path = self.guest_runtime.start(
                vm.id, ram_mb=vm.ram_mb, disk_limit_gb=vm.disk_limit_gb,
                installer_iso=iso_path, shared_dir=shared_dir,
            )
            self.status.configure(text=f"{vm.name} · гостевая ОС запущена через QEMU")
            self._refresh_dashboard()
            messagebox.showinfo(
                "Гостевая ОС запущена",
                "Открылось окно настоящей гостевой операционной системы.\n\n"
                "Устанавливай программы в этой системе и запускай их из её меню «Пуск» "
                "или с рабочего стола. Они работают как обычные процессы гостевой ОС; "
                "для каждой программы отдельная песочница Project AI не создаётся, "
                "а приложения не запускаются на основном Windows.\n\n"
                "Важно: системный файл QEMU расположен отдельно от зашифрованного .inkvm "
                "и сейчас сам по себе не зашифрован.\n\n"
                f"Журнал QEMU: {log_path}",
                parent=self._active_dialog_parent(),
            )
        except Exception as exc:
            messagebox.showerror(
                "Не удалось запустить гостевую ОС", str(exc),
                parent=self._active_dialog_parent(),
            )

    def add_file(self) -> None:
        if self.frozen or self.session is None:
            return
        local = filedialog.askopenfilename(parent=self.session_window, title="Добавить файл в профиль")
        if not local:
            return
        target = simpledialog.askstring("Путь в виртуальном профиле", "Путь/имя файла:",
                                        initialvalue=Path(local).name, parent=self.session_window)
        if target is None:
            return
        try:
            self.session.add_file(local, target)
            self._refresh_files()
        except Exception as exc:
            messagebox.showerror("Не удалось добавить файл", str(exc), parent=self.session_window)

    def add_folder(self) -> None:
        if self.frozen or self.session is None:
            return
        path = simpledialog.askstring("Новая папка", "Путь внутри профиля (например, Documents/Books):",
                                      parent=self.session_window)
        if path is None:
            return
        try:
            self.session.create_folder(path)
            self._refresh_files()
        except Exception as exc:
            messagebox.showerror("Не удалось создать папку", str(exc), parent=self.session_window)

    def export_file(self) -> None:
        if self.frozen or self.session is None:
            return
        selected = self._selected_file()
        if not selected:
            return
        path, item = selected
        if item["type"] != "file":
            messagebox.showinfo("Экспорт", "Выбранный объект — папка.", parent=self.session_window)
            return
        destination = filedialog.asksaveasfilename(parent=self.session_window,
                                                   initialfile=Path(path).name,
                                                   title="Экспортировать расшифрованную копию")
        if not destination:
            return
        try:
            self.session.export_file(path, destination)
            messagebox.showinfo("Экспорт", "Файл экспортирован в выбранное место.", parent=self.session_window)
        except Exception as exc:
            messagebox.showerror("Ошибка экспорта", str(exc), parent=self.session_window)

    def delete_file(self) -> None:
        if self.frozen or self.session is None:
            return
        selected = self._selected_file()
        if not selected:
            return
        path, item = selected
        if item["type"] != "file":
            messagebox.showinfo("Удаление", "В этой версии можно удалять только файлы.", parent=self.session_window)
            return
        if not messagebox.askyesno("Удалить файл", f"Убрать «{path}» из профиля?", parent=self.session_window):
            return
        try:
            self.session.delete_file(path)
            self._refresh_files()
        except Exception as exc:
            messagebox.showerror("Ошибка удаления", str(exc), parent=self.session_window)

    def change_session_password(self) -> None:
        if self.frozen or self.session is None:
            return
        dialog = ChangeSessionDialog(self.session_window)
        self.session_window.wait_window(dialog)
        if not dialog.result:
            return
        try:
            self.session.change_session_password(dialog.result)
            messagebox.showinfo("Пароль сессии", "Пароль сессии изменён. Файлы профиля не перешифровывались.", parent=self.session_window)
        except Exception as exc:
            messagebox.showerror("Не удалось изменить пароль сессии", str(exc), parent=self.session_window)

    def logout(self) -> None:
        if self.frozen:
            return
        self._close_compatibility_center()
        if self.guest_runtime is not None and self.guest_runtime.is_running(self.selected_vm_id):
            close_guest = messagebox.askyesno(
                "Завершить гостевую ОС?",
                "При выходе из аккаунта Project AI гостевая ОС будет корректно выключена, "
                "а временная общая папка установщиков очищена. Продолжить?",
                parent=self._active_dialog_parent(),
            )
            if not close_guest:
                return
            try:
                self.guest_runtime.stop(self.selected_vm_id, timeout=25.0)
            except Exception as exc:
                messagebox.showerror("Не удалось завершить гостевую ОС", str(exc), parent=self._active_dialog_parent())
                return
        if self.virtual_apps is not None:
            try:
                self.virtual_apps.close_all()
            except Exception:
                pass
            self.virtual_apps = None
        self.session = None
        self.profile_hint.configure(text="Войди в учётную запись, чтобы открыть её файлы.")
        self.file_tree.delete(*self.file_tree.get_children())
        self._set_widgets_enabled(self._profile_widgets, False)
        self._set_widgets_enabled(self._account_widgets[1:], True)
        self._on_account_select()
        if self.session_window is not None and self.session_window.winfo_exists():
            self.session_window.withdraw()
        self._show_boot_screen()
        self.status.configure(text=f"{self.vm_manager.get(self.selected_vm_id).name} · экран блокировки")
        self._save_active_context()


    def destroy(self) -> None:
        # Stop periodic UI callbacks and every VM supervisor before the app exits.
        if self._dashboard_after_id is not None:
            try:
                self.after_cancel(self._dashboard_after_id)
            except tk.TclError:
                pass
            self._dashboard_after_id = None
        for context in list(self._vm_contexts.values()):
            for key in ("boot_screen", "session_window"):
                obj = context.get(key)
                try:
                    if key == "boot_screen" and obj is not None and not obj.destroyed:
                        obj.destroy()
                    elif key == "virtual_apps" and obj is not None:
                        obj.close_all()
                    elif obj is not None and obj.winfo_exists():
                        obj.destroy()
                except Exception:
                    pass
        if self.guest_runtime is not None:
            try:
                self.guest_runtime.stop_all(timeout=8.0)
            except Exception:
                pass
        try:
            self.vm_manager.stop_all()
        except Exception:
            pass
        super().destroy()


class AccountCreateDialog(tk.Toplevel):
    """Compact glass-style account form with exactly three input fields."""
    def __init__(self, parent):
        super().__init__(parent)
        self.title("Добавить учётную запись · Project AI")
        self.configure(bg="#091a32")
        self.resizable(False, False)
        self.result = None
        width, height = 440, 390
        self.geometry(f"{width}x{height}")
        self.transient(parent)
        self.grab_set()

        outer = tk.Frame(self, bg="#091a32", highlightthickness=1,
                         highlightbackground="#6f8db6", bd=0)
        outer.pack(fill="both", expand=True, padx=1, pady=1)
        tk.Label(outer, text="＋", bg="#dce8f8", fg="#1b3555",
                 font=("Segoe UI", 24, "bold"), width=2, height=1).pack(pady=(22, 8))
        tk.Label(outer, text="Добавить учётную запись", bg="#091a32", fg="#f5f7ff",
                 font=("Segoe UI", 17, "bold")).pack(pady=(0, 18))

        form = tk.Frame(outer, bg="#091a32")
        form.pack(fill="x", padx=34)
        self.entries = {}
        fields = [
            ("name", "Имя", ""),
            ("password", "Пароль", "●"),
            ("session", "Пароль сессии", "●"),
        ]
        for row, (key, label, _) in enumerate(fields):
            tk.Label(form, text=label, bg="#091a32", fg="#c9d8ec",
                     font=("Segoe UI", 10), anchor="w").pack(fill="x", pady=(0, 5))
            entry = tk.Entry(form, bg="#142b49", fg="#ffffff", insertbackground="#ffffff",
                             relief="flat", bd=0, highlightthickness=1,
                             highlightbackground="#405f86", highlightcolor="#a9c5ed",
                             font=("Segoe UI", 12), show="" if key == "name" else "●")
            entry.pack(fill="x", ipady=8, pady=(0, 12))
            self.entries[key] = entry

        self.entries["name"].insert(0, "User")
        actions = tk.Frame(outer, bg="#091a32")
        actions.pack(fill="x", padx=34, pady=(1, 18))
        tk.Button(actions, text="Отмена", command=self.destroy, bg="#172f4d", fg="#e7effb",
                  activebackground="#29496f", activeforeground="#ffffff", relief="flat", bd=0,
                  font=("Segoe UI", 10), cursor="hand2", padx=16, pady=9).pack(side="right")
        tk.Button(actions, text="Создать", command=self._accept, bg="#dce8f8", fg="#112743",
                  activebackground="#ffffff", activeforeground="#112743", relief="flat", bd=0,
                  font=("Segoe UI", 10, "bold"), cursor="hand2", padx=18, pady=9).pack(side="right", padx=(0, 8))
        self.entries["name"].focus_set()
        self.entries["name"].selection_range(0, "end")

    def _accept(self) -> None:
        name = self.entries["name"].get().strip()
        password = self.entries["password"].get()
        session = self.entries["session"].get()
        if not name:
            messagebox.showerror("Проверка", "Укажи имя учётной записи.", parent=self)
            return
        if len(password) < 8:
            messagebox.showerror("Проверка", "Пароль должен содержать не менее 8 символов.", parent=self)
            return
        if len(session) < 8:
            messagebox.showerror("Проверка", "Пароль сессии должен содержать не менее 8 символов.", parent=self)
            return
        if password == session:
            messagebox.showerror("Проверка", "Пароль и пароль сессии должны отличаться.", parent=self)
            return
        self.result = (name, password, session)
        self.destroy()


class LoginDialog(tk.Toplevel):
    def __init__(self, parent, account_name: str):
        super().__init__(parent)
        self.title(f"Вход · {account_name}")
        self.resizable(False, False)
        self.result = None
        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Пароль").grid(row=0, column=0, sticky="w", pady=(0, 3))
        self.password = ttk.Entry(frame, width=36, show="●")
        self.password.grid(row=1, column=0, pady=(0, 10))
        ttk.Label(frame, text="Пароль сессии").grid(row=2, column=0, sticky="w", pady=(0, 3))
        self.session = ttk.Entry(frame, width=36, show="●")
        self.session.grid(row=3, column=0, pady=(0, 12))
        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, sticky="e")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Войти", style="Accent.TButton", command=self._accept).pack(side="right")
        self.transient(parent)
        self.grab_set()
        self.password.focus_set()

    def _accept(self) -> None:
        password = self.password.get()
        session = self.session.get()
        if not password or not session:
            messagebox.showerror("Вход", "Заполни оба поля.", parent=self)
            return
        self.result = (password, session)
        self.destroy()


class ChangeSessionDialog(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title("Изменить пароль сессии")
        self.resizable(False, False)
        self.result = None
        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Новый пароль сессии (не менее 8 символов)").grid(row=0, column=0, sticky="w", pady=(0, 3))
        self.new = ttk.Entry(frame, width=38, show="●")
        self.new.grid(row=1, column=0, pady=(0, 10))
        ttk.Label(frame, text="Повтори новый пароль сессии").grid(row=2, column=0, sticky="w", pady=(0, 3))
        self.confirm = ttk.Entry(frame, width=38, show="●")
        self.confirm.grid(row=3, column=0, pady=(0, 12))
        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, sticky="e")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Сохранить", style="Accent.TButton", command=self._accept).pack(side="right")
        self.transient(parent)
        self.grab_set()
        self.new.focus_set()

    def _accept(self) -> None:
        new = self.new.get()
        confirm = self.confirm.get()
        if len(new) < 8:
            messagebox.showerror("Проверка", "Пароль сессии должен содержать не менее 8 символов.", parent=self)
            return
        if new != confirm:
            messagebox.showerror("Проверка", "Новые пароли сессии не совпадают.", parent=self)
            return
        self.result = new
        self.destroy()
