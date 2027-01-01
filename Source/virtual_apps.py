from __future__ import annotations

"""Per-account built-in desktop applications for the Project AI virtual desktop.

These windows are rendered by the Project AI desktop shell and operate only on
AccountSession's encrypted virtual filesystem. They never call Windows Explorer,
Notepad, a host shell, os.startfile, or host file associations.
"""

import json
import re
import tkinter as tk
import uuid
from pathlib import PurePosixPath
from tkinter import messagebox, simpledialog, ttk
from typing import Callable


_STANDARD_FOLDERS = (
    "Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos",
    "Applications",
)
_META_LAYOUT = "System/Meta/desktop_layout.json"
_META_SHORTCUTS = "System/Meta/desktop_shortcuts.json"
_ALLOWED_APP_TARGETS = {"notepad", "explorer", "terminal", "settings"}


def _clean_label(value: str, *, default: str = "Новая папка") -> str:
    label = " ".join(str(value).strip().split())
    if not label or len(label) > 80:
        raise ValueError("Имя должно содержать от 1 до 80 символов.")
    if label in {".", ".."} or any(ch in label for ch in "/\\:\x00"):
        raise ValueError("Имя содержит недопустимые символы.")
    if label.startswith("System") and label.casefold() == "system":
        raise ValueError("Это имя зарезервировано для системных данных.")
    return label


class VirtualAppSuite:
    """Built-in apps scoped to one logged-in encrypted account."""

    def __init__(self, parent: tk.Misc, session, *,
                 on_transfer_program: Callable[[str], None] | None = None):
        self.parent = parent
        self.session = session
        self.on_transfer_program = on_transfer_program
        self.windows: dict[str, tk.Toplevel] = {}
        self._explorer_counter = 0
        self._notepad_counter = 0
        self.session.ensure_folders(list(_STANDARD_FOLDERS) + ["System/Meta"])

    def _read_json(self, path: str, default):
        try:
            raw = self.session.read_file(path)
            value = json.loads(raw.decode("utf-8"))
            return value
        except (FileNotFoundError, UnicodeError, ValueError, TypeError):
            return default

    def _write_json(self, path: str, value) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.session.write_file_bytes(path, payload)

    def desktop_layout(self) -> dict:
        value = self._read_json(_META_LAYOUT, {})
        if not isinstance(value, dict):
            return {}
        result = {}
        for key, point in value.items():
            if not isinstance(key, str) or not isinstance(point, (list, tuple)) or len(point) != 2:
                continue
            try:
                x, y = int(point[0]), int(point[1])
            except (TypeError, ValueError):
                continue
            result[key] = [max(35, min(x, 10000)), max(45, min(y, 10000))]
        return result

    def save_desktop_layout(self, layout: dict) -> None:
        safe = {}
        if isinstance(layout, dict):
            for key, point in layout.items():
                if not isinstance(key, str) or not isinstance(point, (list, tuple)) or len(point) != 2:
                    continue
                try:
                    x, y = int(point[0]), int(point[1])
                except (TypeError, ValueError):
                    continue
                safe[key[:240]] = [max(35, min(x, 10000)), max(45, min(y, 10000))]
        self._write_json(_META_LAYOUT, safe)

    def desktop_shortcuts(self) -> list[dict]:
        value = self._read_json(_META_SHORTCUTS, [])
        if not isinstance(value, list):
            return []
        result = []
        for item in value:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id", ""))
            label = str(item.get("name", ""))
            target = str(item.get("target", ""))
            if not re.fullmatch(r"[0-9a-f]{32}", sid):
                continue
            if not label or len(label) > 80 or not target or len(target) > 512:
                continue
            result.append({"id": sid, "name": label, "target": target,
                           "key": "shortcut:" + sid, "type": "shortcut"})
        return result

    def desktop_items(self) -> list[dict]:
        items = []
        for item in self.session.list_items():
            path = str(item.get("path", ""))
            if not path.startswith("Desktop/"):
                continue
            if path.count("/") != 1:
                continue
            name = path.split("/", 1)[1]
            if not name or name.startswith("."):
                continue
            items.append({**item, "name": name, "key": "file:" + path})
        items.extend(self.desktop_shortcuts())
        return sorted(items, key=lambda x: (x.get("type") != "folder", str(x.get("name", "")).casefold()))

    def create_desktop_folder(self, name: str) -> str:
        clean = _clean_label(name)
        path = f"Desktop/{clean}"
        reserved = {"блокнот", "проводник", "терминал", "параметры"}
        existing = {str(item.get("path", "")).casefold() for item in self.session.list_items()}
        if clean.casefold() in reserved or path.casefold() in existing:
            raise FileExistsError(f"На рабочем столе уже существует «{clean}». ")
        self.session.create_folder(path)
        return path

    def create_desktop_shortcut(self, name: str, target: str) -> str:
        clean = _clean_label(name, default="Ярлык")
        target = str(target).strip()
        if target.startswith("app:"):
            app = target[4:].casefold()
            if app not in _ALLOWED_APP_TARGETS:
                raise ValueError("Ярлык приложения может вести только к Блокноту, Проводнику, Терминалу или Параметрам.")
            target = "app:" + app
        else:
            # File shortcuts may only point to a relative virtual profile path.
            parts = PurePosixPath(target.replace("\\", "/")).parts
            if not parts or any(part in {"", ".", ".."} for part in parts) or target.startswith("/"):
                raise ValueError("Укажи относительный путь к файлу внутри виртуального профиля.")
            if target not in {str(x.get("path")) for x in self.session.list_items()}:
                raise FileNotFoundError("Целевой файл или папка не найдены в этом профиле.")
        entries = self.desktop_shortcuts()
        desktop_names = {
            "блокнот", "проводник", "терминал", "параметры",
            *(
                str(item.get("name", "")).casefold()
                for item in self.desktop_items()
                if item.get("type") != "shortcut"
            ),
        }
        if clean.casefold() in desktop_names or any(x["name"].casefold() == clean.casefold() for x in entries):
            raise FileExistsError("Объект с таким именем уже существует на рабочем столе.")
        shortcut_id = uuid.uuid4().hex
        entries.append({"id": shortcut_id, "name": clean, "target": target})
        self._write_json(_META_SHORTCUTS, entries)
        return shortcut_id

    def rename_shortcut(self, shortcut_id: str, name: str) -> None:
        clean = _clean_label(name)
        entries = self._read_json(_META_SHORTCUTS, [])
        if not isinstance(entries, list):
            raise ValueError("Повреждён список ярлыков.")
        found = False
        for item in entries:
            if isinstance(item, dict) and item.get("id") == shortcut_id:
                item["name"] = clean
                found = True
        if not found:
            raise FileNotFoundError("Ярлык не найден.")
        self._write_json(_META_SHORTCUTS, entries)

    def delete_shortcut(self, shortcut_id: str) -> None:
        entries = self._read_json(_META_SHORTCUTS, [])
        kept = [x for x in entries if not (isinstance(x, dict) and x.get("id") == shortcut_id)]
        if len(kept) == len(entries):
            raise FileNotFoundError("Ярлык не найден.")
        self._write_json(_META_SHORTCUTS, kept)

    def open_desktop_item(self, item: dict) -> None:
        if not isinstance(item, dict):
            return
        if item.get("type") == "shortcut":
            target = str(item.get("target", ""))
            if target.startswith("app:"):
                self.open_app(target[4:])
            else:
                self.open_path(target)
            return
        path = str(item.get("path", ""))
        if path:
            self.open_path(path)

    def open_path(self, path: str) -> None:
        path = str(path).replace("\\", "/")
        item = next((x for x in self.session.list_items() if x.get("path") == path), None)
        if item is None:
            messagebox.showwarning("Project AI", "Файл или папка больше не существует в этом профиле.", parent=self.parent)
            return
        if item.get("type") == "folder":
            self.open_explorer(path)
            return
        suffix = PurePosixPath(path).suffix.casefold()
        if suffix in {".txt", ".md"}:
            self.open_notepad(path)
        elif suffix in {".exe", ".msi", ".com", ".bat", ".cmd", ".ps1", ".py", ".pyw", ".jar"}:
            if self.on_transfer_program:
                self.on_transfer_program(path)
            else:
                messagebox.showinfo("Открытие программы", "Для запуска оригинальной программы сначала подготовь гостевую ОС в QEMU.", parent=self.parent)
        else:
            messagebox.showinfo("Проводник", "Для этого типа файла пока нет встроенного приложения.", parent=self.parent)

    def open_app(self, app_name: str) -> None:
        app = str(app_name).casefold()
        if app == "explorer":
            self.open_explorer()
        elif app == "notepad":
            self.open_notepad()
        elif app == "terminal":
            self.open_terminal()
        elif app == "settings":
            self.open_settings()

    def hide_all(self) -> None:
        """Hide this account's internal app windows when switching VMs."""
        for record in list(self.windows.values()):
            try:
                outer = record.get("outer") if isinstance(record, dict) else record
                if outer is not None and outer.winfo_exists():
                    outer.place_forget()
                    if isinstance(record, dict):
                        record["visible"] = False
            except tk.TclError:
                pass

    def show_all(self) -> None:
        """Restore internal app windows over this VM's desktop shell."""
        for record in list(self.windows.values()):
            try:
                if not isinstance(record, dict):
                    continue
                outer = record.get("outer")
                if outer is not None and outer.winfo_exists() and not record.get("visible", True):
                    outer.place(**record["placement"])
                    outer.lift()
                    record["visible"] = True
            except tk.TclError:
                pass

    def close_all(self) -> None:
        for record in list(self.windows.values()):
            try:
                outer = record.get("outer") if isinstance(record, dict) else record
                if outer is not None and outer.winfo_exists():
                    outer.destroy()
            except tk.TclError:
                pass
        self.windows.clear()

    def _window(self, key: str, title: str, geometry: str = "900x600") -> tk.Frame:
        """Create an MDI-style window *inside* the virtual desktop shell.

        The app is a child Frame of the VM's desktop Toplevel, not a second OS
        window. This keeps Explorer/Notepad/Terminal/Settings inside the VM
        desktop surface and prevents them from appearing as host applications.
        """
        existing = self.windows.get(key)
        if isinstance(existing, dict):
            try:
                outer = existing["outer"]
                body = existing["body"]
                if outer.winfo_exists() and body.winfo_exists():
                    if not existing.get("visible", True):
                        outer.place(**existing["placement"])
                        existing["visible"] = True
                    outer.lift()
                    return body
            except (tk.TclError, KeyError):
                pass

        try:
            requested_w, requested_h = (int(value) for value in geometry.lower().split("x", 1))
        except (TypeError, ValueError):
            requested_w, requested_h = 900, 600
        self.parent.update_idletasks()
        parent_w = max(800, self.parent.winfo_width())
        parent_h = max(560, self.parent.winfo_height())
        width = max(440, min(requested_w, parent_w - 36))
        height = max(320, min(requested_h, parent_h - 110))
        x = max(12, (parent_w - width) // 2)
        y = max(12, (parent_h - height) // 2 - 12)
        placement = {"x": x, "y": y, "width": width, "height": height}

        outer = tk.Frame(self.parent, bg="#0b1422", bd=1,
                         highlightthickness=1, highlightbackground="#506986")
        outer.place(**placement)
        titlebar = tk.Frame(outer, bg="#172943", height=38)
        titlebar.pack(fill="x")
        titlebar.pack_propagate(False)
        title_label = tk.Label(titlebar, text=title, bg="#172943", fg="#f5f8ff",
                               font=("Segoe UI", 10, "bold"), anchor="w")
        title_label.pack(side="left", fill="both", expand=True, padx=(12, 8))
        body = tk.Frame(outer, bg="#0b1422", bd=0)
        body.pack(fill="both", expand=True)
        record = {"outer": outer, "body": body, "placement": placement, "visible": True}
        self.windows[key] = record

        def focus_window(_event=None):
            try:
                outer.lift()
            except tk.TclError:
                pass

        drag_state = {"x": 0, "y": 0, "start_x": x, "start_y": y}

        def begin_drag(event):
            drag_state["x"] = event.x_root
            drag_state["y"] = event.y_root
            drag_state["start_x"] = record["placement"]["x"]
            drag_state["start_y"] = record["placement"]["y"]
            focus_window()

        def move_drag(event):
            dx = event.x_root - drag_state["x"]
            dy = event.y_root - drag_state["y"]
            max_x = max(0, self.parent.winfo_width() - outer.winfo_width())
            max_y = max(0, self.parent.winfo_height() - outer.winfo_height())
            new_x = max(0, min(max_x, drag_state["start_x"] + dx))
            new_y = max(0, min(max_y, drag_state["start_y"] + dy))
            record["placement"].update(x=new_x, y=new_y)
            outer.place_configure(x=new_x, y=new_y)

        for widget in (titlebar, title_label):
            widget.bind("<Button-1>", begin_drag)
            widget.bind("<B1-Motion>", move_drag)
            widget.bind("<ButtonRelease-1>", focus_window)
        outer.bind("<Button-1>", focus_window, add="+")
        body.bind("<Button-1>", focus_window, add="+")

        def closed():
            self.windows.pop(key, None)
            try:
                outer.destroy()
            except tk.TclError:
                pass

        close_button = tk.Button(titlebar, text="×", command=closed,
                                 bg="#172943", fg="#ffffff",
                                 activebackground="#b83e49", activeforeground="#ffffff",
                                 relief="flat", bd=0, width=4,
                                 font=("Segoe UI", 13), cursor="hand2")
        close_button.pack(side="right", fill="y")
        outer.lift()
        return body

    @staticmethod
    def _style_tree(tree: ttk.Treeview) -> None:
        style = ttk.Style(tree)
        style.configure("PAI.Virtual.Treeview", rowheight=32, background="#111f32",
                        fieldbackground="#111f32", foreground="#eaf2ff",
                        borderwidth=0, font=("Segoe UI", 10))
        style.map("PAI.Virtual.Treeview", background=[("selected", "#285481")],
                  foreground=[("selected", "#ffffff")])
        style.configure("PAI.Virtual.Treeview.Heading", background="#1c2d46",
                        foreground="#eaf2ff", borderwidth=0, font=("Segoe UI", 9, "bold"),
                        padding=(8, 7))
        tree.configure(style="PAI.Virtual.Treeview")

    def open_explorer(self, initial_path: str = "") -> None:
        win = self._window("explorer", "Проводник", "1000x640")
        for child in win.winfo_children():
            child.destroy()
        current = {"path": initial_path}
        selected = {"path": None}
        outer = tk.Frame(win, bg="#0b1422")
        outer.pack(fill="both", expand=True, padx=14, pady=14)
        header = tk.Frame(outer, bg="#0b1422")
        header.pack(fill="x", pady=(0, 10))
        tk.Label(header, text="Проводник", bg="#0b1422", fg="#f5f8ff",
                 font=("Segoe UI", 19, "bold")).pack(side="left")
        tk.Label(header, text=f"{self.session.account_name} · личные файлы",
                 bg="#0b1422", fg="#8ea4c3", font=("Segoe UI", 9)).pack(side="left", padx=14, pady=(8, 0))

        toolbar = tk.Frame(outer, bg="#101d30")
        toolbar.pack(fill="x", pady=(0, 8))
        content = tk.Frame(outer, bg="#0b1422")
        content.pack(fill="both", expand=True)
        nav = tk.Frame(content, bg="#101d30", width=190)
        nav.pack(side="left", fill="y", padx=(0, 10))
        nav.pack_propagate(False)
        tk.Label(nav, text="БЫСТРЫЙ ДОСТУП", bg="#101d30", fg="#8ea4c3",
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(14, 8))
        tree_frame = tk.Frame(content, bg="#101d30")
        tree_frame.pack(side="left", fill="both", expand=True)
        path_var = tk.StringVar(value=initial_path or "Этот компьютер")
        path_label = tk.Entry(outer, textvariable=path_var, state="readonly",
                              readonlybackground="#111f32", fg="#dce8f8", relief="flat",
                              insertbackground="#ffffff", font=("Segoe UI", 10))
        path_label.pack(fill="x", pady=(0, 8), ipady=7)
        tree = ttk.Treeview(tree_frame, columns=("type", "size"), show="tree headings", selectmode="browse")
        tree.heading("#0", text="Имя")
        tree.heading("type", text="Тип")
        tree.heading("size", text="Размер")
        tree.column("#0", width=500, minwidth=240, stretch=True)
        tree.column("type", width=140, anchor="center", stretch=False)
        tree.column("size", width=120, anchor="e", stretch=False)
        self._style_tree(tree)
        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        name_by_iid: dict[str, dict] = {}

        for label, path in (("Рабочий стол", "Desktop"), ("Документы", "Documents"),
                            ("Загрузки", "Downloads"), ("Изображения", "Pictures"),
                            ("Музыка", "Music"), ("Видео", "Videos"), ("Все файлы", "")):
            tk.Button(nav, text=label, anchor="w", bg="#101d30", fg="#e5efff",
                      activebackground="#294766", activeforeground="#ffffff",
                      relief="flat", bd=0, padx=14, pady=8,
                      command=lambda p=path: (current.update(path=p), refresh())).pack(fill="x", padx=5)

        def parent_path(path: str) -> str:
            p = PurePosixPath(path)
            parent = p.parent.as_posix()
            return "" if parent == "." else parent

        def refresh():
            tree.delete(*tree.get_children())
            name_by_iid.clear()
            base = current["path"].strip("/")
            path_var.set("Этот компьютер" + ("  ›  " + base.replace("/", "  ›  ") if base else ""))
            all_items = self.session.list_items()
            direct = []
            for item in all_items:
                path = str(item.get("path", ""))
                if path.startswith("System/Meta/") or path.startswith("."):
                    continue
                if parent_path(path) != base:
                    continue
                direct.append(item)
            direct.sort(key=lambda x: (0 if x.get("type") == "folder" else 1,
                                       PurePosixPath(str(x["path"])).name.casefold()))
            for index, item in enumerate(direct):
                path = str(item["path"])
                name = PurePosixPath(path).name
                iid = f"item-{index}"
                kind = item.get("type", "file")
                size = "—" if kind == "folder" else f"{int(item.get('size', 0)):,} Б".replace(",", " ")
                tree.insert("", "end", iid=iid, text=("📁  " if kind == "folder" else "📄  ") + name,
                            values=("Папка" if kind == "folder" else "Файл", size))
                name_by_iid[iid] = item

        def selected_item():
            sel = tree.selection()
            return name_by_iid.get(sel[0]) if sel else None

        def open_selected(_event=None):
            item = selected_item()
            if not item:
                return
            if item.get("type") == "folder":
                current["path"] = str(item["path"])
                refresh()
            else:
                self.open_path(str(item["path"]))

        def new_folder():
            name = simpledialog.askstring("Новая папка", "Имя папки:", parent=win)
            if name is None:
                return
            try:
                clean = _clean_label(name)
                base = current["path"]
                target = f"{base}/{clean}" if base else clean
                self.session.create_folder(target)
                refresh()
            except Exception as exc:
                messagebox.showerror("Папка не создана", str(exc), parent=win)

        def new_text_file():
            name = simpledialog.askstring("Новый текстовый документ", "Имя файла (.txt или .md):",
                                          initialvalue="Новый документ.txt", parent=win)
            if name is None:
                return
            try:
                clean = _clean_label(name)
                suffix = PurePosixPath(clean).suffix.casefold()
                if suffix not in {".txt", ".md"}:
                    raise ValueError("Поддерживаются только расширения .txt и .md.")
                base = current["path"]
                path = f"{base}/{clean}" if base else clean
                self.session.write_file_bytes(path, b"")
                refresh()
                self.open_notepad(path)
            except Exception as exc:
                messagebox.showerror("Документ не создан", str(exc), parent=win)

        def rename_selected():
            item = selected_item()
            if not item:
                return
            old_path = str(item["path"])
            old_name = PurePosixPath(old_path).name
            name = simpledialog.askstring("Переименовать", "Новое имя:", initialvalue=old_name, parent=win)
            if name is None:
                return
            try:
                clean = _clean_label(name)
                parent = parent_path(old_path)
                target = f"{parent}/{clean}" if parent else clean
                self.session.move_item(old_path, target)
                refresh()
            except Exception as exc:
                messagebox.showerror("Переименование не выполнено", str(exc), parent=win)

        def delete_selected():
            item = selected_item()
            if not item:
                return
            path = str(item["path"])
            if not messagebox.askyesno("Удалить объект", f"Удалить «{PurePosixPath(path).name}» из этого профиля?", parent=win):
                return
            try:
                self.session.delete_item(path)
                refresh()
            except Exception as exc:
                messagebox.showerror("Удаление не выполнено", str(exc), parent=win)

        def context_menu(event):
            row = tree.identify_row(event.y)
            if row:
                tree.selection_set(row)
                tree.focus(row)
            menu = tk.Menu(win, tearoff=0, bg="#202b3a", fg="#f3f6fb",
                           activebackground="#34485f", activeforeground="#ffffff",
                           bd=0, relief="flat", font=("Segoe UI", 9))
            menu.add_command(label="Открыть", command=open_selected)
            menu.add_command(label="Новая папка", command=new_folder)
            menu.add_command(label="Новый текстовый документ", command=new_text_file)
            if selected_item():
                menu.add_separator()
                menu.add_command(label="Переименовать", command=rename_selected)
                menu.add_command(label="Удалить", command=delete_selected)
            menu.tk_popup(event.x_root, event.y_root)
            menu.grab_release()
            return "break"

        tk.Button(toolbar, text="← Назад", bg="#1b2b40", fg="#eaf2ff", relief="flat",
                  command=lambda: (current.update(path=parent_path(current["path"])) if current["path"] else None, refresh())).pack(side="left", padx=4, pady=6)
        tk.Button(toolbar, text="⌂ Домой", bg="#1b2b40", fg="#eaf2ff", relief="flat",
                  command=lambda: (current.update(path=""), refresh())).pack(side="left", padx=4, pady=6)
        tk.Button(toolbar, text="Новая папка", bg="#1b2b40", fg="#eaf2ff", relief="flat",
                  command=new_folder).pack(side="left", padx=4, pady=6)
        tk.Button(toolbar, text="Новый документ", bg="#1b2b40", fg="#eaf2ff", relief="flat",
                  command=new_text_file).pack(side="left", padx=4, pady=6)
        tk.Button(toolbar, text="Открыть", bg="#245b91", fg="#ffffff", relief="flat",
                  command=open_selected).pack(side="right", padx=4, pady=6)
        tree.bind("<Double-1>", open_selected)
        tree.bind("<Return>", open_selected)
        tree.bind("<Button-3>", context_menu)
        tree.bind("<Delete>", lambda _e: delete_selected())
        tree.bind("<F2>", lambda _e: rename_selected())
        tree.bind("<MouseWheel>", lambda e: tree.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        refresh()
        return win

    def open_notepad(self, path: str | None = None) -> None:
        self._notepad_counter += 1
        key = "notepad" if path is None else "notepad:" + path
        win = self._window(key, "Блокнот", "820x600")
        for child in win.winfo_children():
            child.destroy()
        current_path = {"value": path}
        header = tk.Frame(win, bg="#0b1422")
        header.pack(fill="x", padx=14, pady=(14, 8))
        tk.Label(header, text="Блокнот", bg="#0b1422", fg="#f5f8ff",
                 font=("Segoe UI", 18, "bold")).pack(side="left")
        status = tk.StringVar(value=path or "Новый документ")
        tk.Label(header, textvariable=status, bg="#0b1422", fg="#9db2ce",
                 font=("Segoe UI", 9)).pack(side="left", padx=14, pady=(8, 0))
        actions = tk.Frame(win, bg="#101d30")
        actions.pack(fill="x", padx=14, pady=(0, 8))
        text_frame = tk.Frame(win, bg="#101d30")
        text_frame.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        editor = tk.Text(text_frame, wrap="word", undo=True, bg="#101d30", fg="#eaf2ff",
                         insertbackground="#ffffff", selectbackground="#285b8f",
                         font=("Consolas", 11), relief="flat", padx=12, pady=12,
                         tabs=(32,))
        yscroll = ttk.Scrollbar(text_frame, orient="vertical", command=editor.yview)
        editor.configure(yscrollcommand=yscroll.set)
        editor.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        if path:
            try:
                raw = self.session.read_file(path)
                try:
                    content = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    content = raw.decode("cp1251", errors="replace")
                editor.insert("1.0", content)
            except Exception as exc:
                messagebox.showerror("Блокнот", f"Не удалось прочитать документ: {exc}", parent=win)

        def save_as():
            name = simpledialog.askstring("Сохранить документ", "Имя файла (.txt или .md):",
                                          initialvalue="Новый документ.txt", parent=win)
            if name is None:
                return
            try:
                clean = _clean_label(name)
                if PurePosixPath(clean).suffix.casefold() not in {".txt", ".md"}:
                    raise ValueError("Сохраняй документы с расширением .txt или .md.")
                current_path["value"] = "Documents/" + clean
                save()
            except Exception as exc:
                messagebox.showerror("Не удалось сохранить", str(exc), parent=win)

        def save():
            target = current_path["value"]
            if not target:
                save_as()
                return
            try:
                payload = editor.get("1.0", "end-1c").replace("\r\n", "\n").encode("utf-8")
                self.session.write_file_bytes(target, payload)
                status.set(target + " · сохранено")
            except Exception as exc:
                messagebox.showerror("Не удалось сохранить документ", str(exc), parent=win)

        def open_dialog():
            self.open_explorer("Documents")

        for label, callback, color in (("Сохранить", save, "#245b91"),
                                       ("Сохранить как…", save_as, "#1b2b40"),
                                       ("Открыть…", open_dialog, "#1b2b40")):
            tk.Button(actions, text=label, command=callback, bg=color, fg="#ffffff",
                      activebackground="#355b80", activeforeground="#ffffff",
                      relief="flat", padx=12, pady=6).pack(side="left", padx=(0, 7), pady=6)
        editor.bind("<Control-s>", lambda _e: (save(), "break")[1])
        editor.focus_set()
        return win

    def open_terminal(self) -> None:
        win = self._window("terminal", "Терминал", "760x480")
        if not win.winfo_children():
            body = tk.Frame(win, bg="#070d15")
            body.pack(fill="both", expand=True)
        else:
            for child in win.winfo_children():
                child.destroy()
            tk.Frame(win, bg="#070d15").pack(fill="both", expand=True)
        return win

    def open_settings(self) -> None:
        win = self._window("settings", "Параметры", "760x520")
        for child in win.winfo_children():
            child.destroy()
        tk.Frame(win, bg="#0b1422").pack(fill="both", expand=True)
        return win
