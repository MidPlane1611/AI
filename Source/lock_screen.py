from __future__ import annotations

import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, simpledialog

from PIL import Image, ImageDraw, ImageOps, ImageTk


class ProjectAILockScreen:
    """Windows-style lock/login shell for Project AI's encrypted .inkvm profiles.

    Account creation is an in-place state of this screen (not a modal window).
    The bottom-left account switcher has no opaque backing panel; its background
    is sampled from the wallpaper so only profile avatars and names are visible.
    """

    def __init__(self, parent, asset_dir: Path, accounts_provider, on_add_account,
                 on_login, on_shutdown, last_account_id: str | None = None,
                 on_open_files=None, on_logout=None, on_import_files=None,
                 on_import_folder=None, on_open_import=None, on_launch_edge=None, on_open_compatibility=None,
                 on_launch_guest=None, on_open_notepad=None, on_open_terminal=None,
                 on_open_settings=None, desktop_items_provider=None, desktop_layout_provider=None,
                 on_save_desktop_layout=None, on_create_desktop_folder=None,
                 on_create_desktop_shortcut=None, on_open_desktop_item=None,
                 on_delete_desktop_item=None):
        self.parent = parent
        self.asset_dir = Path(asset_dir)
        self.accounts_provider = accounts_provider
        self.on_add_account = on_add_account
        self.on_login = on_login
        self.on_shutdown = on_shutdown
        self.on_open_files = on_open_files
        self.on_logout = on_logout
        self.on_import_files = on_import_files
        self.on_import_folder = on_import_folder
        self.on_open_import = on_open_import
        self.on_launch_edge = on_launch_edge
        self.on_launch_guest = on_launch_guest
        self.on_open_compatibility = on_open_compatibility
        self.on_open_notepad = on_open_notepad
        self.on_open_terminal = on_open_terminal
        self.on_open_settings = on_open_settings
        self.desktop_items_provider = desktop_items_provider
        self.desktop_layout_provider = desktop_layout_provider
        self.on_save_desktop_layout = on_save_desktop_layout
        self.on_create_desktop_folder = on_create_desktop_folder
        self.on_create_desktop_shortcut = on_create_desktop_shortcut
        self.on_open_desktop_item = on_open_desktop_item
        self.on_delete_desktop_item = on_delete_desktop_item
        self.desktop_context_menu = None
        self._desktop_records: list[dict] = []
        self._desktop_selected: set[str] = set()
        self._desktop_selection_rect = None
        self._desktop_drag_record = None
        self._desktop_drag_last = None
        self._desktop_drag_moved = False
        self._desktop_sort = "name"
        self._desktop_icon_size = "medium"
        self.last_account_id = last_account_id
        self.account_display_name = ""
        self._icon_cache: dict[tuple[str, int, str], ImageTk.PhotoImage] = {}
        self._icon_refs: list[ImageTk.PhotoImage] = []
        self._corner_widgets: list[dict] = []
        self.taskbar_bg_item = None
        self.taskbar_bg_photo = None
        self.taskbar_strip_image = None
        self._taskbar_buttons: list[dict] = []
        self.taskbar_y = 0
        self.desktop_clock_item = None
        self.start_menu_open = False
        self.destroyed = False

        self.window = tk.Toplevel(parent)
        self.window.title("Project AI — виртуальный ПК")
        self.window.configure(bg="#061329")
        self._fullscreen = False
        self._windowed_geometry = None
        self.is_paused = False
        self.pause_overlay = None
        self._resize_after = None
        screen_w = max(1024, self.window.winfo_screenwidth())
        screen_h = max(700, self.window.winfo_screenheight())
        # Keep the VM windowed by default; F11 is the explicit fullscreen toggle.
        initial_w = min(1280, screen_w - 160)
        initial_h = min(720, screen_h - 160)
        initial_w = max(960, initial_w)
        initial_h = max(600, initial_h)
        pos_x = max(0, (screen_w - initial_w) // 2)
        pos_y = max(0, (screen_h - initial_h) // 2)
        self._windowed_geometry = f"{initial_w}x{initial_h}+{pos_x}+{pos_y}"
        self.window.geometry(self._windowed_geometry)
        self.window.minsize(900, 560)
        self.window.resizable(True, True)
        self.window.protocol("WM_DELETE_WINDOW", self._request_shutdown)
        self.window.bind("<Escape>", self._on_escape)
        self.window.bind("<F11>", self._toggle_fullscreen)
        self.window.bind("<Configure>", self._on_window_configure, add="+")
        self.window.update_idletasks()

        self.width = max(800, self.window.winfo_width())
        self.height = max(600, self.window.winfo_height())
        self.scale = min(self.width / 1600.0, self.height / 900.0)
        self.taskbar_y = self.height - max(54, int(62 * self.scale))
        self.canvas = tk.Canvas(self.window, width=self.width, height=self.height,
                                bg="#07152b", highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)

        self.stage = "lock"
        self.scene_index = datetime.now().hour // 2
        self.current_image = self._load_scene(self.scene_index)
        self.visible_image = self.current_image
        self.photo = ImageTk.PhotoImage(self.current_image)
        self.bg_item = self.canvas.create_image(0, 0, image=self.photo, anchor="nw")
        self._transition_after = None
        self._clock_after = None
        self._fade_step = 0
        self._fade_start = None
        self._fade_end = None
        self._fade_target_index = None
        self._clock_items = []
        self._center_items = []
        self._corner_items = []
        self._form_widgets: list[tk.Widget] = []
        self._ui_widgets: list[tk.Widget] = []

        self.account_canvas: tk.Canvas | None = None
        self.account_canvas_bg = None
        self.account_canvas_bg_item = None
        self.account_canvas_size = (0, 0)
        self.account_scroll = 0.0
        self._account_scroll_target = 0.0
        self._account_scroll_after = None
        self._account_scroll_drag_offset = 0.0
        self._login_form_kind = None
        self.account_row_height = max(38, int(43 * self.scale))
        self.account_view_height = int(self.account_row_height * 3.5)
        self.account_list_x = int(24 * self.scale)
        self.account_list_y = self.height - self.account_view_height - int(62 * self.scale)
        self.account_list_w = int(285 * self.scale)

        self.password_entry = None
        self.session_entry = None
        self.name_entry = None
        self.login_button = None
        self.selected_account_id = None
        self.accounts = []
        self._eye_labels: list[tuple[tk.Entry, tk.Label]] = []
        self._form_action_items = []

        self.canvas.bind("<Button-1>", self._on_lock_click)
        self.window.bind("<KeyPress>", self._on_keypress)
        self._draw_lock_screen()
        self._tick_clock()
        self.window.lift()
        try:
            self.window.focus_force()
        except tk.TclError:
            pass

    def _load_scene(self, index: int) -> Image.Image:
        path = self.asset_dir / f"scene_{index + 1:02d}.jpg"
        if not path.is_file():
            raise FileNotFoundError(f"Не найден фон экрана входа: {path}")
        with Image.open(path) as source:
            return ImageOps.fit(source.convert("RGB"), (self.width, self.height),
                                method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))

    def _toggle_fullscreen(self, _event=None):
        if self.destroyed:
            return "break"
        self._fullscreen = not self._fullscreen
        try:
            self.window.attributes("-fullscreen", self._fullscreen)
            if not self._fullscreen and self._windowed_geometry:
                self.window.geometry(self._windowed_geometry)
        except tk.TclError:
            pass
        return "break"

    def _on_window_configure(self, event=None):
        if self.destroyed or event is None or event.widget is not self.window:
            return
        if self._resize_after is not None:
            try:
                self.window.after_cancel(self._resize_after)
            except tk.TclError:
                pass
        self._resize_after = self.window.after(100, self._apply_window_resize)

    def _apply_window_resize(self):
        self._resize_after = None
        if self.destroyed:
            return
        new_w = max(800, self.window.winfo_width())
        new_h = max(560, self.window.winfo_height())
        if new_w == self.width and new_h == self.height:
            return
        old_w, old_h = self.width, self.height
        sx, sy = new_w / old_w, new_h / old_h
        self.width, self.height = new_w, new_h
        self.scale = min(new_w / 1600.0, new_h / 900.0)
        self.taskbar_y = new_h - max(54, int(62 * self.scale))
        self.account_row_height = max(38, int(43 * self.scale))
        self.account_view_height = int(self.account_row_height * 3.5)
        self.account_list_x = int(24 * self.scale)
        self.account_list_y = new_h - self.account_view_height - int(62 * self.scale)
        self.account_list_w = int(285 * self.scale)
        try:
            self.canvas.scale("all", 0, 0, sx, sy)
            self.canvas.configure(width=new_w, height=new_h)
            self.visible_image = ImageOps.fit(self.visible_image, (new_w, new_h), method=Image.Resampling.LANCZOS)
            self.current_image = ImageOps.fit(self.current_image, (new_w, new_h), method=Image.Resampling.LANCZOS)
            if self._fade_start is not None:
                self._fade_start = ImageOps.fit(self._fade_start, (new_w, new_h), method=Image.Resampling.LANCZOS)
            if self._fade_end is not None:
                self._fade_end = ImageOps.fit(self._fade_end, (new_w, new_h), method=Image.Resampling.LANCZOS)
            for widget in self.window.winfo_children():
                if widget is self.canvas:
                    continue
                try:
                    info = widget.place_info()
                    if not info:
                        continue
                    values = {}
                    for key, factor in (("x", sx), ("y", sy), ("width", sx), ("height", sy)):
                        raw = info.get(key, "")
                        if raw not in ("", None):
                            values[key] = max(1, int(float(raw) * factor))
                    if values:
                        widget.place_configure(**values)
                    if widget is self.account_canvas:
                        widget.configure(width=self.account_list_w, height=self.account_view_height)
                        widget.scale("all", 0, 0, sx, sy)
                except (tk.TclError, ValueError):
                    pass
            for record in self._taskbar_buttons:
                record["x"] *= sx
                record["center_y"] *= sy
                record["width"] = max(1, int(record["width"] * sx))
                record["height"] = max(1, int(record["height"] * sy))
            for record in self._corner_widgets:
                record["center_x"] *= sx
                record["center_y"] *= sy
                record["size"] = max(1, int(record["size"] * min(sx, sy)))
                icon = self._make_icon_photo(record.get("name", "wifi"), max(22, int(29 * self.scale)))
                record["icon_photo"] = icon
                try:
                    record["widget"].configure(width=record["size"], height=record["size"])
                    record["widget"].itemconfigure(record["icon_item"], image=icon)
                    record["widget"].place_configure(width=record["size"], height=record["size"])
                except tk.TclError:
                    pass
            if not self._fullscreen:
                try:
                    self._windowed_geometry = self.window.geometry()
                except tk.TclError:
                    pass
            self._render_background()
            self._refresh_taskbar_background()
            self._refresh_corner_controls()
            if self.stage in {"login", "create"}:
                self.refresh_accounts(keep_scroll=True)
            if self.is_paused:
                self.set_paused(True)
        except (tk.TclError, ValueError):
            pass

    def set_paused(self, paused: bool) -> None:
        """Block input and show an unmistakable freeze overlay for this VM screen."""
        requested = bool(paused)
        if self.destroyed or requested == self.is_paused:
            return
        self.is_paused = requested
        if self.is_paused:
            # Freeze guest-facing animation timers as well as input. They resume
            # from their current state when the VM is continued.
            for attr in ("_clock_after", "_transition_after"):
                after_id = getattr(self, attr, None)
                if after_id is not None:
                    try:
                        self.window.after_cancel(after_id)
                    except tk.TclError:
                        pass
                    setattr(self, attr, None)
            if self.pause_overlay is None or not self.pause_overlay.winfo_exists():
                overlay = tk.Frame(self.window, bg="#09182b", highlightthickness=1,
                                   highlightbackground="#8da6c7", bd=0)
                overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
                title = tk.Label(overlay, text="Ⅱ   ВИРТУАЛЬНЫЙ ПК ЗАМОРОЖЕН", bg="#09182b",
                                 fg="#f5f8ff", font=("Segoe UI", 22, "bold"))
                title.place(relx=0.5, rely=0.46, anchor="center")
                subtitle = tk.Label(overlay, text="Нажми «Продолжить» в панели виртуальных ПК", bg="#09182b",
                                    fg="#c5d4e8", font=("Segoe UI", 12))
                subtitle.place(relx=0.5, rely=0.54, anchor="center")
                for target in (overlay, title, subtitle):
                    for sequence in ("<Button-1>", "<Button-2>", "<Button-3>", "<KeyPress>"):
                        target.bind(sequence, lambda _e: "break")
                self.pause_overlay = overlay
                overlay.lift()
        else:
            if self.pause_overlay is not None:
                try:
                    self.pause_overlay.destroy()
                except tk.TclError:
                    pass
                self.pause_overlay = None
            self._clock_after = self.window.after(1000, self._tick_clock)
            if self._fade_start is not None and self._fade_end is not None:
                self._transition_after = self.window.after(55, self._fade_frame)
        try:
            self.window.title("Project AI OS — ЗАМОРОЖЕНА" if self.is_paused else "Project AI OS — виртуальный ПК")
        except tk.TclError:
            pass

    def _start_scene_transition(self, index: int) -> None:
        if index == self.scene_index or self.destroyed:
            return
        if self._transition_after is not None:
            try:
                self.window.after_cancel(self._transition_after)
            except tk.TclError:
                pass
            self._transition_after = None
        self._fade_start = self.visible_image.copy()
        self._fade_end = self._load_scene(index)
        self._fade_target_index = index
        self._fade_step = 0
        self._fade_frame()

    def _fade_frame(self) -> None:
        if self.destroyed or self._fade_start is None or self._fade_end is None:
            return
        self._fade_step += 1
        alpha = min(1.0, self._fade_step / 24.0)
        self.visible_image = Image.blend(self._fade_start, self._fade_end, alpha)
        self._render_background()
        if self._fade_step >= 24:
            self.current_image = self._fade_end
            self.visible_image = self._fade_end
            self.scene_index = int(self._fade_target_index)
            self._fade_start = self._fade_end = None
            self._fade_target_index = None
            self._transition_after = None
            return
        self._transition_after = self.window.after(55, self._fade_frame)

    def _background_for_stage(self) -> Image.Image:
        # Keep the wallpaper bright and clear. The small amount of dimming is
        # only for legibility; no panel or backdrop is drawn behind the buttons.
        if self.stage in {"login", "create"}:
            shade = Image.new("RGB", self.visible_image.size, "#07152b")
            return Image.blend(self.visible_image, shade, 0.10)
        return self.visible_image

    def _render_background(self) -> None:
        display = self._background_for_stage()
        self.photo = ImageTk.PhotoImage(display)
        self.canvas.itemconfigure(self.bg_item, image=self.photo)
        self._refresh_account_canvas_background()
        self._refresh_corner_controls()
        if self.stage == "desktop" and self.taskbar_bg_item is not None:
            self._refresh_taskbar_background()

    @staticmethod
    def _ru_date(now: datetime) -> str:
        weekdays = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
        months = ("января", "февраля", "марта", "апреля", "мая", "июня",
                  "июля", "августа", "сентября", "октября", "ноября", "декабря")
        return f"{weekdays[now.weekday()]}, {now.day} {months[now.month - 1]}"

    def _draw_lock_screen(self) -> None:
        size = max(48, int(88 * self.scale))
        self._clock_items = [
            self.canvas.create_text(self.width / 2, self.height * 0.34, text="",
                                    fill="#f5f8ff", font=("Segoe UI Light", size), anchor="center"),
            self.canvas.create_text(self.width / 2, self.height * 0.34 + size * 0.78, text="",
                                    fill="#eef3ff", font=("Segoe UI", max(13, int(19 * self.scale))), anchor="center"),
            self.canvas.create_text(self.width / 2, self.height * 0.84,
                                    text="Нажмите любую клавишу или коснитесь экрана",
                                    fill="#edf3ff", font=("Segoe UI", max(11, int(15 * self.scale))), anchor="center"),
        ]
        self._tick_clock_text()

    def _tick_clock_text(self) -> None:
        if self.destroyed:
            return
        now = datetime.now()
        if self.stage == "lock" and self._clock_items:
            self.canvas.itemconfigure(self._clock_items[0], text=now.strftime("%H:%M"))
            self.canvas.itemconfigure(self._clock_items[1], text=self._ru_date(now))
        elif self.stage == "desktop" and self.desktop_clock_item is not None:
            self.canvas.itemconfigure(self.desktop_clock_item, text=now.strftime("%H:%M\n%d.%m.%Y"))
            if getattr(self, "battery_percent_item", None) is not None:
                self.canvas.itemconfigure(self.battery_percent_item, text=self._battery_percent_text())

    def _on_escape(self, _event=None):
        if self.stage == "lock":
            self._request_shutdown()
        elif self.stage == "desktop" and self.start_menu_open:
            self._close_start_menu()
        elif self.stage == "desktop":
            self._toggle_start_menu()
        return "break"

    def _tick_clock(self) -> None:
        if self.destroyed:
            return
        now = datetime.now()
        new_index = now.hour // 2
        if new_index != self.scene_index and self._fade_target_index != new_index:
            self._start_scene_transition(new_index)
        self._tick_clock_text()
        self._clock_after = self.window.after(1000, self._tick_clock)

    def _on_lock_click(self, _event=None) -> None:
        if self.is_paused:
            return
        if self.stage == "lock":
            self.show_login()

    def _on_keypress(self, _event=None) -> None:
        if self.is_paused:
            return
        if self.stage == "lock":
            self.show_login()

    @staticmethod
    def _round_rect(canvas, x1, y1, x2, y2, radius, **kwargs):
        points = [x1 + radius, y1, x2 - radius, y1, x2, y1, x2, y1 + radius,
                  x2, y2 - radius, x2, y2, x2 - radius, y2, x1 + radius, y2,
                  x1, y2, x1, y2 - radius, x1, y1 + radius, x1, y1]
        return canvas.create_polygon(points, smooth=True, splinesteps=16, **kwargs)

    def _clear_form(self) -> None:
        for widget in self._form_widgets:
            try:
                widget.destroy()
            except tk.TclError:
                pass
        self._form_widgets.clear()
        self._eye_labels.clear()
        self.password_entry = None
        self.session_entry = None
        self.name_entry = None
        self.login_button = None
        self.canvas.delete("center")

    def show_login(self) -> None:
        if self.stage != "lock" or self.destroyed:
            return
        for item in self._clock_items:
            self.canvas.delete(item)
        self.stage = "login"
        self._render_background()
        self._build_account_switcher()
        self._build_corner_controls()
        self._build_login_center()
        self.refresh_accounts()
        self.canvas.tag_lower(self.bg_item)
        self.window.lift()

    def _draw_avatar(self, center_x: int, center_y: int, radius: int) -> None:
        self.canvas.create_oval(center_x - radius, center_y - radius,
                                center_x + radius, center_y + radius,
                                fill="#e8f0fb", outline="#ffffff", width=max(1, int(1.4 * self.scale)),
                                tags=("center",))
        self.canvas.create_oval(center_x - int(radius * .24), center_y - int(radius * .52),
                                center_x + int(radius * .24), center_y - int(radius * .04),
                                outline="#1b3150", width=max(2, int(2.4 * self.scale)), tags=("center",))
        self.canvas.create_arc(center_x - int(radius * .55), center_y - int(radius * .02),
                               center_x + int(radius * .55), center_y + int(radius * .78),
                               start=25, extent=130, style="arc", outline="#1b3150",
                               width=max(2, int(2.4 * self.scale)), tags=("center",))

    def _build_login_center(self) -> None:
        self._clear_form()
        self.stage = "login"
        s = self.scale
        cx = self.width * 0.5
        avatar_y = int(self.height * 0.28)
        selected = next((a for a in self.accounts if a.get("id") == self.selected_account_id), None)
        is_guest = bool(selected and selected.get("kind") == "guest")
        self._login_form_kind = "guest" if is_guest else "user"
        self._draw_avatar(int(cx), avatar_y, int(48 * s))
        self.account_name_item = self.canvas.create_text(
            cx, avatar_y + int(76 * s), text=(selected.get("name", "Guest") if selected else "Выбери учётную запись"),
            fill="#f7f9ff", font=("Segoe UI", max(15, int(21 * s))), anchor="center", tags=("center",)
        )
        field_w = int(330 * s)
        field_h = max(34, int(38 * s))
        x = int(cx - field_w / 2)
        first_y = avatar_y + int(117 * s)
        if is_guest:
            self.password_entry = None
            self.session_entry = None
            self.canvas.create_text(
                cx, first_y + int(10 * s), text="Вход без пароля",
                fill="#eaf2ff", font=("Segoe UI", max(11, int(14 * s))), anchor="center", tags=("center",)
            )
            action_y = first_y + int(76 * s)
        else:
            self.password_entry = self._make_input("Пароль", x, first_y, field_w, field_h, password=True)
            second_y = first_y + int(78 * s)
            self.session_entry = self._make_input("Пароль сессии", x, second_y, field_w, field_h, password=True)
            self.password_entry.bind("<Return>", lambda _e: self.session_entry.focus_set())
            self.session_entry.bind("<Return>", lambda _e: self._attempt_login())
            action_y = second_y + field_h + int(30 * s)
        self.login_button = self.canvas.create_text(
            cx, action_y, text=("Войти без пароля   →" if is_guest else "Войти   →"),
            fill="#f4f7ff", font=("Segoe UI", max(12, int(15 * s)), "bold"),
            anchor="center", tags=("center", "login_action"),
        )
        self.canvas.tag_bind("login_action", "<Button-1>", lambda _e: self._attempt_login())
        self.canvas.tag_bind("login_action", "<Enter>", lambda _e: self.canvas.configure(cursor="hand2"))
        self.canvas.tag_bind("login_action", "<Leave>", lambda _e: self.canvas.configure(cursor=""))
        if not selected:
            self.canvas.itemconfigure(self.account_name_item, text="Выбери учётную запись")
        if self.password_entry is not None:
            self.password_entry.focus_set()

    def _make_input(self, label_text: str, x: int, y: int, width: int, height: int,
                    password: bool = False, default: str = "") -> tk.Entry:
        s = self.scale
        label = self.canvas.create_text(
            x + 2, y - int(5 * s), text=label_text, fill="#f0f5ff",
            font=("Segoe UI", max(10, int(12 * s))), anchor="sw", tags=("center",)
        )
        entry = tk.Entry(
            self.window, show="●" if password else "", bg="#102747", fg="#ffffff",
            insertbackground="#ffffff", selectbackground="#3c6594", selectforeground="#ffffff",
            relief="flat", bd=0, highlightthickness=1, highlightbackground="#8ba7ca",
            highlightcolor="#d8e7ff", font=("Segoe UI", max(11, int(14 * s)))
        )
        eye = None
        if password:
            eye_width = max(30, int(36 * s))
            entry.place(x=x, y=y, width=width - eye_width, height=height)
            eye = tk.Canvas(self.window, width=eye_width, height=height, bg="#102747",
                            highlightthickness=0, bd=0, cursor="hand2")
            eye.place(x=x + width - eye_width, y=y, width=eye_width, height=height)
            self._draw_eye_icon(eye, hidden=True)
            eye.bind("<Button-1>", lambda _e, e=entry, eye_widget=eye: self._toggle_eye(e, eye_widget))
            self._form_widgets.extend([entry, eye])
            self._eye_labels.append((entry, eye))
        else:
            entry.place(x=x, y=y, width=width, height=height)
            self._form_widgets.append(entry)
        if default:
            entry.insert(0, default)
        return entry

    @staticmethod
    def _draw_eye_icon(eye: tk.Canvas, hidden: bool) -> None:
        eye.delete("eye")
        width = max(1, int(float(eye.cget("width"))))
        height = max(1, int(float(eye.cget("height"))))
        cx, cy = width / 2, height / 2
        eye.create_oval(cx - 9, cy - 6, cx + 9, cy + 6, outline="#e5eefc",
                        width=1.5, tags=("eye",))
        eye.create_oval(cx - 2.7, cy - 2.7, cx + 2.7, cy + 2.7,
                        fill="#e5eefc", outline="", tags=("eye",))
        if hidden:
            eye.create_line(cx - 10, cy + 9, cx + 10, cy - 9,
                            fill="#e5eefc", width=1.5, tags=("eye",))

    @staticmethod
    def _toggle_eye(entry: tk.Entry, eye: tk.Canvas) -> None:
        try:
            visible = entry.cget("show") == ""
            entry.configure(show="●" if visible else "")
            ProjectAILockScreen._draw_eye_icon(eye, hidden=visible)
        except tk.TclError:
            pass

    def _build_account_switcher(self) -> None:
        if self.account_canvas is not None:
            return
        self.account_canvas = tk.Canvas(
            self.window, width=self.account_list_w, height=self.account_view_height,
            bg="#07152b", highlightthickness=0, bd=0,
        )
        self.account_canvas.place(x=self.account_list_x, y=self.account_list_y)
        self.account_canvas.bind("<MouseWheel>", self._on_list_wheel)
        self.account_canvas.bind("<Button-4>", lambda _e: self._scroll_accounts(-1))
        self.account_canvas.bind("<Button-5>", lambda _e: self._scroll_accounts(1))
        self.account_canvas_bg_item = self.account_canvas.create_image(0, 0, anchor="nw")

        add_y = self.account_list_y + self.account_view_height + int(18 * self.scale)
        plus_r = int(13 * self.scale)
        self.canvas.create_oval(
            self.account_list_x + plus_r, add_y - plus_r,
            self.account_list_x + plus_r * 3, add_y + plus_r,
            outline="#f1f6ff", width=max(1, int(1.4 * self.scale)), tags=("account_add", "add_account_action"),
        )
        plus_x = self.account_list_x + plus_r * 2
        self.canvas.create_line(plus_x - int(6 * self.scale), add_y,
                                plus_x + int(6 * self.scale), add_y,
                                fill="#ffffff", width=max(1, int(2 * self.scale)),
                                tags=("account_add", "add_account_action"))
        self.canvas.create_line(plus_x, add_y - int(6 * self.scale),
                                plus_x, add_y + int(6 * self.scale),
                                fill="#ffffff", width=max(1, int(2 * self.scale)),
                                tags=("account_add", "add_account_action"))
        self.canvas.create_text(
            self.account_list_x + plus_r * 4 + int(7 * self.scale), add_y,
            text="Добавить аккаунт", fill="#f4f7ff",
            font=("Segoe UI", max(10, int(12 * self.scale))), anchor="w",
            tags=("account_add", "add_account_action"),
        )
        self.canvas.tag_bind("add_account_action", "<Button-1>", lambda _e: self._add_account())
        self.canvas.tag_bind("add_account_action", "<Enter>", lambda _e: self.canvas.configure(cursor="hand2"))
        self.canvas.tag_bind("add_account_action", "<Leave>", lambda _e: self.canvas.configure(cursor=""))

    def _refresh_account_canvas_background(self) -> None:
        if self.account_canvas is None or self.destroyed:
            return
        try:
            x, y = self.account_list_x, self.account_list_y
            w, h = self.account_list_w, self.account_view_height
            crop = self._background_for_stage().crop((x, y, min(self.width, x + w), min(self.height, y + h)))
            if crop.size != (w, h):
                crop = ImageOps.fit(crop, (w, h), method=Image.Resampling.LANCZOS)
            self.account_canvas_bg = ImageTk.PhotoImage(crop)
            self.account_canvas.itemconfigure(self.account_canvas_bg_item, image=self.account_canvas_bg)
        except tk.TclError:
            pass

    def _make_icon_photo(self, name: str, size: int = 26, color: str = "#f5f8ff") -> ImageTk.PhotoImage:
        """Render crisp vector-like icons with 4x supersampling for Tk canvases."""
        size = max(16, int(size))
        key = (name, size, color)
        cached = self._icon_cache.get(key)
        if cached is not None:
            return cached
        if name == "edge":
            logo_path = self.asset_dir / "edge_icon.png"
            if logo_path.is_file():
                try:
                    with Image.open(logo_path) as source:
                        logo = source.convert("RGBA")
                    logo = ImageOps.fit(logo, (size, size), method=Image.Resampling.LANCZOS)
                    photo = ImageTk.PhotoImage(logo)
                    self._icon_cache[key] = photo
                    self._icon_refs.append(photo)
                    return photo
                except (OSError, ValueError):
                    pass
        factor = 4
        canvas_size = size * factor
        image = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        stroke = max(1, int(2.15 * factor))

        def pt(v):
            return int(round(v * factor))

        def line(points, width=1.9, joint="curve"):
            draw.line([(pt(x), pt(y)) for x, y in points], fill=color,
                      width=max(1, pt(width)), joint=joint)

        def ellipse(box, outline=color, width=1.9, fill=None):
            draw.ellipse(tuple(pt(v) for v in box), outline=outline,
                         width=max(1, pt(width)), fill=fill)

        def arc(box, start, end, width=1.9):
            draw.arc(tuple(pt(v) for v in box), start=start, end=end,
                     fill=color, width=max(1, pt(width)))

        if name == "wifi":
            # Three smooth, balanced Wi-Fi arches and a solid signal point.
            import math
            for radius, y_center, start_deg, end_deg, width in (
                (10.4, 17.0, 225, 315, 2.35),
                (7.0, 17.2, 225, 315, 2.25),
                (3.5, 17.5, 225, 315, 2.05),
            ):
                points = []
                for step in range(25):
                    angle = math.radians(start_deg + (end_deg - start_deg) * step / 24)
                    points.append((12 + radius * math.cos(angle), y_center + radius * math.sin(angle)))
                line(points, width)
            ellipse((10.5, 19.0, 13.5, 22.0), fill=color, outline=color, width=1)
        elif name == "volume":
            draw.polygon([(pt(2.8), pt(9)), (pt(7.7), pt(9)), (pt(14.2), pt(3.8)),
                          (pt(14.2), pt(20.2)), (pt(7.7), pt(15)), (pt(2.8), pt(15))], fill=color)
            import math
            for radius, width in ((5.2, 2.2), (9.0, 2.0)):
                points = []
                for step in range(25):
                    angle = math.radians(-58 + (116 * step / 24))
                    points.append((13.2 + radius * math.cos(angle), 12 + radius * math.sin(angle)))
                line(points, width)
        elif name == "battery":
            draw.rounded_rectangle((pt(2), pt(5.2), pt(20.4), pt(18.8)),
                                   radius=pt(2.0), outline=color, width=stroke)
            draw.rounded_rectangle((pt(21.2), pt(9.1), pt(23.5), pt(14.9)),
                                   radius=pt(1.0), fill=color)
            draw.rounded_rectangle((pt(4.1), pt(7.3), pt(16.1), pt(16.7)),
                                   radius=pt(1.2), fill="#61D38A")
        elif name == "access":
            ellipse((9, 2.5, 15, 8.5), width=1.8)
            line([(12, 9), (12, 17)], 1.8)
            line([(5, 12), (19, 12)], 1.8)
            line([(12, 16), (7, 23)], 1.8)
            line([(12, 16), (17, 23)], 1.8)
        elif name == "power":
            # Open-top power ring, with a centered vertical stem.
            import math
            points = []
            for step in range(41):
                angle = math.radians(42 + (276 * step / 40))
                points.append((12 + 9.0 * math.cos(angle), 13 + 9.0 * math.sin(angle)))
            line(points, 2.35)
            line([(12, 1.2), (12, 13.2)], 2.55)
        elif name == "start":
            gap = 2.0
            draw.rounded_rectangle((pt(3), pt(3), pt(11), pt(11)), radius=pt(1), fill=color)
            draw.rounded_rectangle((pt(13), pt(3), pt(21), pt(11)), radius=pt(1), fill=color)
            draw.rounded_rectangle((pt(3), pt(13), pt(11), pt(21)), radius=pt(1), fill=color)
            draw.rounded_rectangle((pt(13), pt(13), pt(21), pt(21)), radius=pt(1), fill=color)
        elif name == "folder":
            # Bright Windows-like Explorer folder icon with gold body and blue depth.
            draw.rounded_rectangle((pt(1.2), pt(4.5), pt(22.8), pt(21.5)),
                                   radius=pt(3.8), fill="#1264A8")
            draw.polygon([(pt(2.5),pt(7)), (pt(9),pt(7)), (pt(11),pt(9)),
                          (pt(21.5),pt(9)), (pt(21.5),pt(19.8)), (pt(2.5),pt(19.8))],
                         fill="#EAAE2A", outline="#FFE08A")
            draw.polygon([(pt(2.5),pt(5)), (pt(9.2),pt(5)), (pt(11.5),pt(7.5)),
                          (pt(17.5),pt(7.5)), (pt(17.5),pt(10)), (pt(2.5),pt(10))],
                         fill="#FFD66B")
            draw.rounded_rectangle((pt(2.5), pt(10), pt(21.5), pt(20)),
                                   radius=pt(2), fill="#F6C34D", outline="#FFF0BB", width=pt(0.7))
            draw.line([(pt(4), pt(11)), (pt(20), pt(11))], fill="#FFF4D1", width=max(1, pt(1.0)))
        elif name == "notepad":
            draw.rounded_rectangle((pt(3), pt(1.5), pt(21), pt(22.5)), radius=pt(2),
                                   fill="#e9f1fb", outline="#82a6ce", width=pt(1))
            draw.rectangle((pt(6), pt(5), pt(18), pt(8)), fill="#4c8ed1")
            for yy in (11, 14, 17, 20):
                draw.line([(pt(6), pt(yy)), (pt(18), pt(yy))], fill="#6c7f98", width=pt(0.8))
        elif name == "terminal":
            draw.rounded_rectangle((pt(1.5), pt(3), pt(22.5), pt(21)), radius=pt(2.5),
                                   fill="#111c2a", outline="#7897bd", width=pt(1.2))
            line([(5, 9), (9, 12), (5, 15)], 1.8)
            line([(11, 16), (18, 16)], 1.6)
        elif name == "document":
            draw.rounded_rectangle((pt(4), pt(1.5), pt(20), pt(22.5)), radius=pt(1.5),
                                   fill="#e7edf5", outline="#8ba4c3", width=pt(0.8))
            for yy in (8, 11, 14, 17):
                draw.line([(pt(7), pt(yy)), (pt(17), pt(yy))], fill="#6b83a0", width=pt(0.8))
        elif name == "shortcut":
            draw.rounded_rectangle((pt(3), pt(2), pt(21), pt(21)), radius=pt(3),
                                   fill="#173e65", outline="#91bce5", width=pt(1))
            line([(5, 8), (10, 8), (10, 13), (18, 13)], 1.8)
            line([(14, 9), (18, 13), (14, 17)], 1.8)
        elif name == "ai":
            pts = [(12, 2), (14.5, 9.5), (22, 12), (14.5, 14.5),
                   (12, 22), (9.5, 14.5), (2, 12), (9.5, 9.5)]
            draw.polygon([(pt(x), pt(y)) for x, y in pts], fill=color)
            ellipse((17.5, 2.5, 20.5, 5.5), fill=color, outline=color, width=1)
        elif name == "settings":
            ellipse((6.5, 6.5, 17.5, 17.5), width=2.0)
            ellipse((10, 10, 14, 14), width=1.7)
            for angle in range(0, 360, 45):
                import math
                a = math.radians(angle)
                x1, y1 = 12 + math.cos(a) * 7.4, 12 + math.sin(a) * 7.4
                x2, y2 = 12 + math.cos(a) * 10, 12 + math.sin(a) * 10
                line([(x1, y1), (x2, y2)], 2.0)
        elif name == "search":
            ellipse((3, 3, 16, 16), width=2.0)
            line([(14.5, 14.5), (22, 22)], 2.2)
        elif name == "user":
            ellipse((8, 3, 16, 11), width=1.6)
            arc((4, 11, 20, 23), 205, 335, 1.8)
        elif name == "logout":
            draw.rounded_rectangle((pt(3), pt(3), pt(12), pt(21)), radius=pt(1.5),
                                   outline=color, width=stroke)
            line([(10, 12), (22, 12)], 2)
            line([(17, 7), (22, 12), (17, 17)], 2)
        elif name == "calendar":
            draw.rounded_rectangle((pt(3), pt(5), pt(21), pt(21)), radius=pt(2),
                                   outline=color, width=stroke)
            line([(3, 10), (21, 10)], 1.6)
            line([(8, 3), (8, 7)], 1.8)
            line([(16, 3), (16, 7)], 1.8)
        elif name == "edge":
            # Recognizable Edge-inspired brand swirl: layered cyan, blue and green ribbons.
            draw.ellipse((pt(2), pt(2), pt(22), pt(22)), fill="#0B4DA8")
            draw.pieslice((pt(2), pt(2), pt(22), pt(22)), start=205, end=25, fill="#20B7D2")
            draw.pieslice((pt(4), pt(4), pt(22), pt(22)), start=5, end=220, fill="#0878D1")
            draw.pieslice((pt(5), pt(7), pt(21), pt(22)), start=195, end=350, fill="#20A66B")
            draw.ellipse((pt(7), pt(8), pt(18), pt(18)), fill="#123F91")
            draw.pieslice((pt(7), pt(10), pt(22), pt(22)), start=190, end=345, fill="#22B9D2")
            draw.pieslice((pt(8), pt(13), pt(22), pt(21)), start=195, end=350, fill="#0878D1")
        elif name == "compat":
            # Windows application compatibility mark: four crisp blue panes.
            colors = ("#36A3F4", "#1683D8", "#0872C6", "#59B8F6")
            boxes = ((3, 3, 11, 11), (13, 3, 21, 11), (3, 13, 11, 21), (13, 13, 21, 21))
            for box, fill in zip(boxes, colors):
                draw.rounded_rectangle(tuple(pt(v) for v in box), radius=pt(1.0), fill=fill)
        elif name == "guest":
            # A real guest-computer display, distinct from a fake app sandbox.
            draw.rounded_rectangle((pt(2), pt(3), pt(22), pt(17)), radius=pt(2.0),
                                   fill="#164c83", outline="#82c5ff", width=stroke)
            draw.rectangle((pt(5), pt(6), pt(19), pt(14)), fill="#0a1c31")
            draw.line([(pt(12), pt(17)), (pt(12), pt(21))], fill=color, width=stroke)
            draw.line([(pt(7), pt(22)), (pt(17), pt(22))], fill=color, width=stroke)
        else:
            ellipse((5, 5, 19, 19), width=1.7)
        image = image.resize((size, size), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(image)
        self._icon_cache[key] = photo
        self._icon_refs.append(photo)
        return photo

    def _bind_canvas_action(self, tag: str, callback) -> None:
        self.canvas.tag_bind(tag, "<Button-1>", lambda _event: callback())
        self.canvas.tag_bind(tag, "<Enter>", lambda _event: self.canvas.configure(cursor="hand2"))
        self.canvas.tag_bind(tag, "<Leave>", lambda _event: self.canvas.configure(cursor=""))

    def _build_corner_controls(self) -> None:
        """Large, wallpaper-matched hit targets with crisp antialiased icons."""
        for record in self._corner_widgets:
            try:
                record["widget"].destroy()
            except tk.TclError:
                pass
        self._corner_widgets.clear()
        s = self.scale
        y = self.height - int(38 * s)
        right = self.width - int(48 * s)
        button_size = max(40, int(46 * s))
        icon_size = max(29, int(34 * s))
        # Sign-in screen follows the familiar Windows lock-screen tray:
        # network, accessibility and power. The desktop taskbar has the full
        # Wi-Fi / speaker / battery percentage / clock tray after login.
        controls = [
            ("wifi", right - int(96 * s), self._show_network_status),
            ("access", right - int(48 * s), self._show_accessibility),
            ("power", right, self._request_shutdown),
        ]
        for name, center_x, callback in controls:
            widget = tk.Canvas(self.window, width=button_size, height=button_size,
                               highlightthickness=0, bd=0, cursor="hand2")
            widget.place(x=center_x - button_size // 2, y=y - button_size // 2,
                         width=button_size, height=button_size)
            bg_item = widget.create_image(0, 0, anchor="nw")
            icon = self._make_icon_photo(name, icon_size)
            icon_item = widget.create_image(button_size // 2, button_size // 2, image=icon)
            widget.bind("<Button-1>", lambda _e, cb=callback: cb())
            widget.bind("<Enter>", lambda _e, w=widget: w.configure(cursor="hand2"))
            widget.bind("<Leave>", lambda _e, w=widget: w.configure(cursor=""))
            self._corner_widgets.append({
                "widget": widget, "name": name, "callback": callback,
                "center_x": center_x, "center_y": y,
                "size": button_size, "bg_item": bg_item, "bg_photo": None,
                "icon_item": icon_item, "icon_photo": icon,
            })
        self._refresh_corner_controls()

    def _refresh_corner_controls(self) -> None:
        if not self._corner_widgets or self.destroyed:
            return
        source = self._background_for_stage()
        for record in self._corner_widgets:
            try:
                size = record["size"]
                half = size // 2
                cx, cy = record["center_x"], record["center_y"]
                crop = source.crop((cx - half, cy - half, cx - half + size, cy - half + size))
                if crop.size != (size, size):
                    crop = ImageOps.fit(crop, (size, size), method=Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(crop)
                record["bg_photo"] = photo
                record["widget"].itemconfigure(record["bg_item"], image=photo)
            except tk.TclError:
                pass

    def _show_network_status(self) -> None:
        messagebox.showinfo(
            "Сеть Project AI",
            "Экран сети пока показывает состояние интерфейса Project AI. "
            "Собственный сетевой адаптер виртуальной ОС ещё не реализован.",
            parent=self.window,
        )

    @staticmethod
    def _battery_percent_text() -> str:
        """Read the host laptop battery percentage without changing host power settings."""
        try:
            import ctypes
            class SYSTEM_POWER_STATUS(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_ubyte),
                    ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte),
                    ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]
            status = SYSTEM_POWER_STATUS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
                if status.BatteryLifePercent != 255:
                    return f"{int(status.BatteryLifePercent)}%"
        except Exception:
            pass
        return "--%"

    def _show_volume_status(self) -> None:
        messagebox.showinfo(
            "Звук Project AI",
            "Значок звука подключён. Собственная аудиоподсистема гостевой ОС пока не реализована; громкость Windows-хоста не изменяется.",
            parent=self.window,
        )

    def _show_battery_status(self) -> None:
        messagebox.showinfo(
            "Батарея",
            f"Уровень заряда хост-компьютера: {self._battery_percent_text()}\nЭто индикатор питания компьютера, а не виртуальная батарея гостевой ОС.",
            parent=self.window,
        )

    def _show_accessibility(self) -> None:
        messagebox.showinfo(
            "Специальные возможности",
            "Экранный диктор, контрастные темы и масштабирование будут добавлены в следующих версиях.",
            parent=self.window,
        )

    def _create_icon_item(self, x: int, y: int, name: str, size: int, tag: str,
                          callback=None, color: str = "#f5f8ff") -> int:
        photo = self._make_icon_photo(name, size, color)
        item = self.canvas.create_image(x, y, image=photo, tags=(tag, "interactive_icon"))
        if callback is not None:
            self._bind_canvas_action(tag, callback)
        return item

    def _refresh_taskbar_background(self) -> None:
        if self.taskbar_bg_item is None or self.destroyed:
            return
        try:
            crop = self.visible_image.crop((0, self.taskbar_y, self.width, self.height)).convert("RGB")
            tint = Image.new("RGB", crop.size, "#0b172a")
            crop = Image.blend(crop, tint, 0.62)
            self.taskbar_strip_image = crop
            self.taskbar_bg_photo = ImageTk.PhotoImage(crop)
            self.canvas.itemconfigure(self.taskbar_bg_item, image=self.taskbar_bg_photo)
            for record in self._taskbar_buttons:
                self._refresh_taskbar_button_image(record)
        except (tk.TclError, ValueError):
            pass

    def _refresh_taskbar_button_image(self, record: dict) -> None:
        if self.taskbar_strip_image is None:
            return
        try:
            width, height = record["width"], record["height"]
            x0 = int(round(record["x"] - width / 2))
            y0 = int(round(record["center_y"] - height / 2 - self.taskbar_y))
            patch = self.taskbar_strip_image.crop((x0, y0, x0 + width, y0 + height))
            if patch.size != (width, height):
                patch = ImageOps.fit(patch, (width, height), method=Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(patch)
            record["photo"] = photo
            self.canvas.itemconfigure(record["bg_item"], image=photo)
        except tk.TclError:
            pass

    def _draw_taskbar_button(self, x: int, label: str, icon_name: str, tag: str,
                             callback, width: int = 46) -> int:
        bar_h = self.height - self.taskbar_y
        cy = self.taskbar_y + bar_h / 2
        button_w = max(36, int(width * self.scale))
        button_h = max(34, min(bar_h - int(8 * self.scale), int(44 * self.scale)))
        initial = Image.new("RGB", (button_w, button_h), "#0b172a")
        bg_photo = ImageTk.PhotoImage(initial)
        bg_item = self.canvas.create_image(x, cy, image=bg_photo,
                                           tags=(tag, "taskbar_button", "taskbar_hitbox"))
        hover = self._round_rect(self.canvas, x - button_w / 2, cy - button_h / 2,
                                 x + button_w / 2, cy + button_h / 2,
                                 int(9 * self.scale), fill="#365171", outline="",
                                 tags=(tag, "taskbar_hover"))
        self.canvas.itemconfigure(hover, state="hidden")
        self._create_icon_item(x, cy, icon_name, max(27, int(32 * self.scale)), tag, callback)
        record = {"x": x, "center_y": cy, "width": button_w, "height": button_h,
                  "bg_item": bg_item, "photo": bg_photo, "hover_item": hover}
        self._taskbar_buttons.append(record)
        self._refresh_taskbar_button_image(record)
        self.canvas.tag_bind(tag, "<Button-1>", lambda _e, cb=callback: cb())
        self.canvas.tag_bind(tag, "<Enter>", lambda _e, b=hover: (self.canvas.itemconfigure(b, state="normal"), self.canvas.configure(cursor="hand2")))
        self.canvas.tag_bind(tag, "<Leave>", lambda _e, b=hover: (self.canvas.itemconfigure(b, state="hidden"), self.canvas.configure(cursor="")))
        return bg_item

    def _draw_desktop(self, account_name: str) -> None:
        self.canvas.delete("center")
        self.canvas.delete("corner")
        for record in self._corner_widgets:
            try:
                record["widget"].destroy()
            except tk.TclError:
                pass
        self._corner_widgets.clear()
        self.canvas.delete("account_add")
        self.canvas.delete("desktop")
        self.canvas.delete("taskbar")
        self.canvas.delete("start_menu")
        self._taskbar_buttons.clear()
        self._desktop_records.clear()
        self._desktop_selected.clear()
        self._desktop_selection_rect = None
        self._desktop_drag_record = None
        if self.account_canvas is not None:
            try:
                self.account_canvas.destroy()
            except tk.TclError:
                pass
            self.account_canvas = None
        self._clear_form()
        self.account_display_name = account_name or "User"
        self.stage = "desktop"
        self.start_menu_open = False
        self.window.title(f"Project AI — {self.account_display_name}")

        layout = {}
        try:
            if self.desktop_layout_provider is not None:
                layout = self.desktop_layout_provider() or {}
        except Exception:
            layout = {}
        if not isinstance(layout, dict):
            layout = {}

        apps = [
            {"key": "app:notepad", "name": "Блокнот", "icon": "notepad", "app": "notepad"},
            {"key": "app:explorer", "name": "Проводник", "icon": "folder", "app": "explorer"},
            {"key": "app:terminal", "name": "Терминал", "icon": "terminal", "app": "terminal"},
            {"key": "app:settings", "name": "Параметры", "icon": "settings", "app": "settings"},
        ]
        extra_items = []
        try:
            if self.desktop_items_provider is not None:
                extra_items = self.desktop_items_provider() or []
        except Exception:
            extra_items = []
        if not isinstance(extra_items, (list, tuple)):
            extra_items = []
        if self._desktop_sort == "type":
            extra_items = sorted(extra_items, key=lambda x: (str(x.get("type", "")), str(x.get("name", "")).casefold()))
        elif self._desktop_sort == "name":
            extra_items = sorted(extra_items, key=lambda x: str(x.get("name", "")).casefold())

        icon_size = max(28, int((44 if self._desktop_icon_size == "large" else 34 if self._desktop_icon_size == "small" else 40) * self.scale))
        left_x = int(76 * self.scale)
        top_y = int(68 * self.scale)
        cell_x = int(112 * self.scale)
        cell_y = int(104 * self.scale)
        visible_top = int(56 * self.scale)
        max_rows = max(1, int((self.height - max(62, int(62 * self.scale)) - visible_top) / cell_y))

        def add_desktop_item(item: dict, index: int, default_col: int, default_row: int):
            key = str(item.get("key") or item.get("app") or f"item:{index}")
            saved = layout.get(key)
            try:
                x, y = int(saved[0]), int(saved[1])
            except Exception:
                x = left_x + default_col * cell_x
                y = top_y + default_row * cell_y
            x = max(int(38 * self.scale), min(x, self.width - int(38 * self.scale)))
            y = max(int(42 * self.scale), min(y, self.taskbar_y - int(45 * self.scale)))
            tag = f"desktop_item_{len(self._desktop_records)}"
            icon_name = str(item.get("icon") or ("folder" if item.get("type") == "folder" else "shortcut" if item.get("type") == "shortcut" else "document"))
            selection = self.canvas.create_rectangle(
                x - int(43 * self.scale), y - int(30 * self.scale),
                x + int(43 * self.scale), y + int(54 * self.scale),
                fill="#2a5b88", stipple="gray25", outline="#65aeef",
                width=max(1, int(self.scale)), state="hidden", tags=("desktop", tag, "desktop_selection"),
            )
            icon_item = self._create_icon_item(x, y, icon_name, icon_size, tag)
            text_item = self.canvas.create_text(
                x, y + int(34 * self.scale), text=str(item.get("name", "Объект")),
                fill="#f4f7ff", font=("Segoe UI", max(8, int(9 * self.scale))),
                anchor="n", width=int(92 * self.scale), justify="center",
                tags=("desktop", tag),
            )
            record = {**item, "key": key, "tag": tag, "x": x, "y": y,
                      "selection": selection, "canvas_items": [selection, icon_item, text_item]}
            self._desktop_records.append(record)
            self.canvas.tag_bind(tag, "<Enter>", lambda _e: self.canvas.configure(cursor="hand2"))
            self.canvas.tag_bind(tag, "<Leave>", lambda _e: self.canvas.configure(cursor=""))
            self.canvas.tag_bind(tag, "<Double-Button-1>", lambda _e, rec=record: self._open_desktop_record(rec))
            self.canvas.tag_bind(tag, "<Button-3>", lambda e, rec=record: self._show_desktop_context_menu(e, rec))

        for index, app in enumerate(apps):
            add_desktop_item(app, index, 0, index)
        for index, item in enumerate(extra_items):
            if not isinstance(item, dict):
                continue
            row = (index + len(apps)) % max_rows
            col = 1 + (index + len(apps)) // max_rows
            add_desktop_item(dict(item), index, col, row)

        # Context menu is created per click so file/folder/shortcut actions can
        # be added without leaving stale commands from the previous selection.
        self.desktop_context_menu = None
        self.canvas.bind("<Button-3>", lambda e: self._show_desktop_context_menu(e, None))

        # Bottom taskbar.
        bar_h = max(54, int(62 * self.scale))
        self.taskbar_y = self.height - bar_h
        self.taskbar_bg_photo = None
        self.taskbar_bg_item = self.canvas.create_image(0, self.taskbar_y, anchor="nw", tags=("taskbar", "taskbar_background"))
        self._refresh_taskbar_background()
        self.canvas.create_line(0, self.taskbar_y, self.width, self.taskbar_y,
                                fill="#7890b1", width=max(1, int(self.scale)), tags=("taskbar",))
        cy = self.taskbar_y + bar_h / 2
        self._draw_taskbar_button(int(38*self.scale), "Пуск", "start", "taskbar_start", self._toggle_start_menu, width=int(48*self.scale))
        self._draw_taskbar_button(int(98*self.scale), "Проводник", "folder", "taskbar_files", self._open_files)
        self._draw_taskbar_button(int(148*self.scale), "Блокнот", "notepad", "taskbar_notepad", self._open_notepad)
        self._draw_taskbar_button(int(198*self.scale), "Терминал", "terminal", "taskbar_terminal", self._open_terminal)
        self._draw_taskbar_button(int(248*self.scale), "Параметры", "settings", "taskbar_settings", self._open_settings)

        clock_x = self.width - int(260 * self.scale)
        self.desktop_clock_item = self.canvas.create_text(
            clock_x, cy, text="", fill="#f5f8ff",
            font=("Segoe UI", max(9, int(10 * self.scale))), anchor="center",
            justify="center", tags=("taskbar", "taskbar_clock"),
        )
        self._draw_taskbar_button(self.width - int(196*self.scale), "Сеть", "wifi", "taskbar_wifi", self._show_network_status, width=int(42*self.scale))
        self._draw_taskbar_button(self.width - int(148*self.scale), "Звук", "volume", "taskbar_volume", self._show_volume_status, width=int(42*self.scale))
        self._draw_taskbar_button(self.width - int(100*self.scale), "Батарея", "battery", "taskbar_battery", self._show_battery_status, width=int(42*self.scale))
        self.battery_percent_item = self.canvas.create_text(
            self.width - int(68*self.scale), cy, text=self._battery_percent_text(),
            fill="#f5f8ff", font=("Segoe UI", max(8, int(9*self.scale))), anchor="center",
            tags=("taskbar", "taskbar_battery_text"),
        )
        self._draw_taskbar_button(self.width - int(28*self.scale), "Питание", "power", "taskbar_power", self._request_shutdown, width=int(42*self.scale))
        self._tick_clock_text()
        self.canvas.tag_bind("taskbar_clock", "<Button-1>", lambda _e: messagebox.showinfo(
            "Дата и время", self._ru_date(datetime.now()) + "\n" + datetime.now().strftime("%H:%M:%S"), parent=self.window))
        self.canvas.tag_bind("taskbar_clock", "<Enter>", lambda _e: self.canvas.configure(cursor="hand2"))
        self.canvas.tag_bind("taskbar_clock", "<Leave>", lambda _e: self.canvas.configure(cursor=""))
        self.canvas.bind("<Button-1>", self._desktop_click, add="+")
        self.canvas.bind("<ButtonPress-1>", self._desktop_mouse_down, add="+")
        self.canvas.bind("<B1-Motion>", self._desktop_mouse_move, add="+")
        self.canvas.bind("<ButtonRelease-1>", self._desktop_mouse_up, add="+")

    def _open_desktop_record(self, record: dict) -> None:
        if self.is_paused or self.stage != "desktop":
            return
        app = record.get("app")
        if app:
            if app == "notepad": self._open_notepad()
            elif app == "explorer": self._open_files()
            elif app == "terminal": self._open_terminal()
            elif app == "settings": self._open_settings()
            return
        if self.on_open_desktop_item is not None:
            try:
                self.on_open_desktop_item(record)
            except Exception as exc:
                messagebox.showerror("Рабочий стол", str(exc), parent=self.window)

    def _selected_desktop_record(self) -> dict | None:
        return next((r for r in self._desktop_records if r.get("key") in self._desktop_selected), None)

    def _update_desktop_selection_visuals(self) -> None:
        for record in self._desktop_records:
            selected = record.get("key") in self._desktop_selected
            try:
                self.canvas.itemconfigure(record["selection"], state="normal" if selected else "hidden")
            except tk.TclError:
                pass

    def _desktop_mouse_down(self, event=None):
        if self.stage != "desktop" or event is None or event.y >= self.taskbar_y:
            return
        tags = set(self.canvas.gettags("current"))
        if "start_menu" in tags or "taskbar" in tags or "taskbar_button" in tags:
            return
        record = next((r for r in self._desktop_records if r["tag"] in tags), None)
        if record is not None:
            ctrl = bool(event.state & 0x0004)
            if ctrl:
                if record["key"] in self._desktop_selected:
                    self._desktop_selected.remove(record["key"])
                else:
                    self._desktop_selected.add(record["key"])
            elif record["key"] not in self._desktop_selected:
                self._desktop_selected = {record["key"]}
            self._update_desktop_selection_visuals()
            self._desktop_drag_record = record
            self._desktop_drag_last = (event.x, event.y)
            self._desktop_drag_moved = False
            return
        self._desktop_selected.clear()
        self._update_desktop_selection_visuals()
        self._desktop_drag_record = None
        self._desktop_drag_last = (event.x, event.y)
        self._desktop_drag_moved = False
        self._desktop_selection_rect = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y, fill="#4b91d2", stipple="gray25",
            outline="#8bc6ff", width=max(1, int(self.scale)), tags=("desktop", "selection_marquee"),
        )

    def _desktop_mouse_move(self, event=None):
        if self.stage != "desktop" or event is None or self._desktop_drag_last is None:
            return
        last_x, last_y = self._desktop_drag_last
        dx, dy = event.x - last_x, event.y - last_y
        if abs(dx) + abs(dy) < 1:
            return
        if self._desktop_drag_record is not None:
            self._desktop_drag_moved = True
            for record in self._desktop_records:
                if record.get("key") in self._desktop_selected:
                    old_x, old_y = record["x"], record["y"]
                    new_x = max(int(38 * self.scale), min(int(old_x + dx), self.width - int(38 * self.scale)))
                    new_y = max(int(42 * self.scale), min(int(old_y + dy), self.taskbar_y - int(45 * self.scale)))
                    actual_dx, actual_dy = new_x - old_x, new_y - old_y
                    if actual_dx or actual_dy:
                        self.canvas.move(record["tag"], actual_dx, actual_dy)
                        record["x"], record["y"] = new_x, new_y
        elif self._desktop_selection_rect is not None:
            self.canvas.coords(self._desktop_selection_rect, self._desktop_drag_last[0],
                               self._desktop_drag_last[1], event.x, event.y)
        self._desktop_drag_last = (event.x, event.y)

    def _desktop_mouse_up(self, event=None):
        if self.stage != "desktop" or event is None:
            return
        if self._desktop_selection_rect is not None:
            rect = self.canvas.coords(self._desktop_selection_rect)
            if len(rect) == 4:
                x1, y1, x2, y2 = rect
                left, right = sorted((x1, x2)); top, bottom = sorted((y1, y2))
                selected = set()
                for record in self._desktop_records:
                    # Stable hit rectangle around the visible icon + caption.
                    # Canvas bbox can include the hidden selection background on
                    # some Tk builds, producing unexpectedly large selections.
                    cx, cy = int(record.get("x", 0)), int(record.get("y", 0))
                    bx1, by1 = cx - int(48 * self.scale), cy - int(32 * self.scale)
                    bx2, by2 = cx + int(48 * self.scale), cy + int(58 * self.scale)
                    if bx2 >= left and bx1 <= right and by2 >= top and by1 <= bottom:
                        selected.add(record["key"])
                self._desktop_selected = selected
            self.canvas.delete(self._desktop_selection_rect)
            self._desktop_selection_rect = None
            self._update_desktop_selection_visuals()
        if self._desktop_drag_record is not None and self._desktop_drag_moved:
            layout = {}
            for record in self._desktop_records:
                layout[record["key"]] = [int(record["x"]), int(record["y"])]
            if self.on_save_desktop_layout is not None:
                try:
                    self.on_save_desktop_layout(layout)
                except Exception as exc:
                    messagebox.showerror("Рабочий стол", f"Не удалось сохранить расположение значков: {exc}", parent=self.window)
        self._desktop_drag_record = None
        self._desktop_drag_last = None
        self._desktop_drag_moved = False

    def _show_desktop_context_menu(self, event=None, record=None):
        if self.stage != "desktop" or event is None:
            return "break"
        if record is not None:
            self._desktop_selected = {record.get("key")}
            self._update_desktop_selection_visuals()
        self._close_start_menu()
        menu = tk.Menu(
            self.window, tearoff=0, bg="#242424", fg="#f5f5f5",
            activebackground="#343d49", activeforeground="#ffffff",
            disabledforeground="#777777", bd=0, relief="flat",
            font=("Segoe UI", max(9, int(9 * self.scale))),
        )
        if record is not None:
            menu.add_command(label="Открыть", command=lambda r=record: self._open_desktop_record(r))
            if record.get("type") == "shortcut" and self.on_delete_desktop_item is not None:
                menu.add_command(label="Удалить ярлык", command=lambda r=record: self.on_delete_desktop_item(r))
            elif record.get("path") and self.on_delete_desktop_item is not None:
                menu.add_command(label="Удалить", command=lambda r=record: self.on_delete_desktop_item(r))
            menu.add_separator()

        view_menu = tk.Menu(menu, tearoff=0, bg="#242424", fg="#f5f5f5",
                            activebackground="#343d49", activeforeground="#ffffff", bd=0,
                            font=("Segoe UI", max(9, int(9 * self.scale))))
        view_menu.add_command(label="Крупные значки", command=lambda: self._set_desktop_icon_size("large"))
        view_menu.add_command(label="Обычные значки", command=lambda: self._set_desktop_icon_size("medium"))
        view_menu.add_command(label="Мелкие значки", command=lambda: self._set_desktop_icon_size("small"))
        sort_menu = tk.Menu(menu, tearoff=0, bg="#242424", fg="#f5f5f5",
                            activebackground="#343d49", activeforeground="#ffffff", bd=0,
                            font=("Segoe UI", max(9, int(9 * self.scale))))
        sort_menu.add_command(label="По имени", command=lambda: self._set_desktop_sort("name"))
        sort_menu.add_command(label="По типу", command=lambda: self._set_desktop_sort("type"))
        create_menu = tk.Menu(menu, tearoff=0, bg="#242424", fg="#f5f5f5",
                              activebackground="#343d49", activeforeground="#ffffff", bd=0,
                              font=("Segoe UI", max(9, int(9 * self.scale))))
        create_menu.add_command(label="Папку", command=self._create_desktop_folder)
        create_menu.add_command(label="Ярлык", command=self._create_desktop_shortcut)
        menu.add_cascade(label="Вид", menu=view_menu)
        menu.add_cascade(label="Сортировка", menu=sort_menu)
        menu.add_command(label="Обновить", command=self._refresh_desktop)
        menu.add_separator()
        menu.add_cascade(label="Создать", menu=create_menu)
        menu.add_separator()
        menu.add_command(label="Параметры экрана", command=self._open_settings)
        menu.add_command(label="Персонализация", command=self._open_settings)
        menu.add_separator()
        menu.add_command(label="Открыть в Терминале", command=self._open_terminal)
        self.desktop_context_menu = menu
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _create_desktop_folder(self) -> None:
        name = simpledialog.askstring("Создать папку", "Имя новой папки:", parent=self.window)
        if name is None:
            return
        if self.on_create_desktop_folder is not None:
            try:
                self.on_create_desktop_folder(name)
                self._refresh_desktop()
            except Exception as exc:
                messagebox.showerror("Создать папку", str(exc), parent=self.window)

    def _create_desktop_shortcut(self) -> None:
        name = simpledialog.askstring("Создать ярлык", "Имя ярлыка:", initialvalue="Новый ярлык", parent=self.window)
        if name is None:
            return
        target = simpledialog.askstring(
            "Цель ярлыка", "Цель: app:notepad, app:explorer, app:terminal, app:settings\nили относительный путь файла в профиле:",
            initialvalue="app:notepad", parent=self.window,
        )
        if target is None:
            return
        if self.on_create_desktop_shortcut is not None:
            try:
                self.on_create_desktop_shortcut(name, target)
                self._refresh_desktop()
            except Exception as exc:
                messagebox.showerror("Создать ярлык", str(exc), parent=self.window)

    def _set_desktop_sort(self, mode: str) -> None:
        self._desktop_sort = mode if mode in {"name", "type"} else "name"
        self._refresh_desktop()

    def _set_desktop_icon_size(self, size: str) -> None:
        self._desktop_icon_size = size if size in {"small", "medium", "large"} else "medium"
        self._refresh_desktop()

    def _desktop_click(self, event=None):
        if self.stage != "desktop" or not self.start_menu_open or event is None:
            return
        current_tags = set(self.canvas.gettags("current"))
        if "start_menu" not in current_tags and "taskbar_start" not in current_tags:
            self._close_start_menu()

    def _toggle_start_menu(self) -> None:
        if self.is_paused or self.stage != "desktop" or self.destroyed:
            return
        if self.start_menu_open:
            self._close_start_menu()
        else:
            self._open_start_menu()

    def _open_start_menu(self) -> None:
        if self.is_paused or self.stage != "desktop" or self.start_menu_open:
            return
        self.start_menu_open = True
        s = self.scale
        width = min(int(370*s), self.width - int(32*s))
        height = min(int(470*s), self.taskbar_y - int(28*s))
        x = int(18*s)
        y = self.taskbar_y - height - int(10*s)
        self._round_rect(self.canvas, x, y, x + width, y + height, int(18*s),
                         fill="#102039", outline="#7189aa", width=max(1, int(s)),
                         tags=("start_menu", "start_menu_bg"))
        self.canvas.create_text(x + int(24*s), y + int(25*s), text="Project AI",
                                fill="#f6f8ff", font=("Segoe UI", max(15, int(18*s)), "bold"),
                                anchor="w", tags=("start_menu",))
        self.canvas.create_text(x + int(24*s), y + int(54*s), text="Закреплённые приложения",
                                fill="#b9c9df", font=("Segoe UI", max(9, int(10*s))),
                                anchor="w", tags=("start_menu",))
        items = [
            ("Блокнот", "notepad", self._open_notepad, "start_menu_notepad"),
            ("Проводник", "folder", self._open_files, "start_menu_files"),
            ("Терминал", "terminal", self._open_terminal, "start_menu_terminal"),
            ("Параметры", "settings", self._open_settings, "start_menu_settings"),
        ]
        row_y = y + int(100*s)
        row_h = int(58*s)
        for title, icon_name, callback, tag in items:
            self._round_rect(self.canvas, x + int(12*s), row_y - int(22*s),
                             x + width - int(12*s), row_y + int(22*s), int(9*s),
                             fill="#162b49", outline="", tags=("start_menu", tag))
            self._create_icon_item(x + int(42*s), row_y, icon_name,
                                   max(24, int(28*s)), tag, callback)
            self.canvas.addtag_withtag("start_menu", tag)
            self.canvas.create_text(x + int(72*s), row_y, text=title,
                                    fill="#f5f8ff", font=("Segoe UI", max(10, int(12*s))),
                                    anchor="w", tags=("start_menu", tag))
            row_y += row_h
            self._bind_canvas_action(tag, callback)
        footer_y = y + height - int(42*s)
        self.canvas.create_line(x + int(16*s), footer_y - int(20*s),
                                x + width - int(16*s), footer_y - int(20*s),
                                fill="#3b506e", tags=("start_menu",))
        self.canvas.create_text(x + int(22*s), footer_y, text=self.account_display_name,
                                fill="#dce7f7", font=("Segoe UI", max(9, int(10*s))),
                                anchor="w", tags=("start_menu",))
        logout_tag = "start_menu_logout"
        self._create_icon_item(x + width - int(145*s), footer_y, "logout",
                               max(16, int(18*s)), logout_tag, self._logout_user)
        self.canvas.addtag_withtag("start_menu", logout_tag)
        self.canvas.create_text(x + width - int(105*s), footer_y, text="Сменить",
                                fill="#dce7f7", font=("Segoe UI", max(8, int(9*s))),
                                anchor="w", tags=("start_menu", logout_tag))
        self._bind_canvas_action(logout_tag, self._logout_user)

    def _close_start_menu(self) -> None:
        if not self.start_menu_open:
            return
        self.canvas.delete("start_menu")
        self.start_menu_open = False

    def _open_files(self) -> None:
        self._close_start_menu()
        if self.on_open_files is not None:
            self.on_open_files()
        else:
            messagebox.showinfo("Проводник", "Сначала войди в учётную запись Project AI.", parent=self.window)

    def _open_notepad(self) -> None:
        self._close_start_menu()
        if self.on_open_notepad is not None:
            self.on_open_notepad()
        else:
            messagebox.showinfo("Блокнот", "Блокнот доступен после входа в профиль.", parent=self.window)

    def _open_terminal(self) -> None:
        self._close_start_menu()
        if self.on_open_terminal is not None:
            self.on_open_terminal()
        else:
            messagebox.showinfo("Терминал", "Терминал Project AI пока пуст.", parent=self.window)

    def _open_settings(self) -> None:
        self._close_start_menu()
        if self.on_open_settings is not None:
            self.on_open_settings()
        else:
            messagebox.showinfo("Параметры", "Параметры Project AI пока пусты.", parent=self.window)

    def _import_files(self):
        self._close_start_menu()
        if self.on_import_files is not None:
            self.on_import_files()
        else:
            messagebox.showinfo("Импорт", "Импорт файлов будет подключён вместе с файловым менеджером.", parent=self.window)

    def _import_folder(self):
        self._close_start_menu()
        if self.on_import_folder is not None:
            self.on_import_folder()
        else:
            messagebox.showinfo("Импорт", "Импорт папок будет подключён вместе с файловым менеджером.", parent=self.window)

    def _open_compatibility(self):
        self._close_start_menu()
        if self.on_open_compatibility is not None:
            self.on_open_compatibility()
        else:
            messagebox.showinfo(
                "Совместимость Windows",
                "Центр совместимости будет доступен после входа в профиль.",
                parent=self.window,
            )

    def _launch_guest(self):
        self._close_start_menu()
        callback = self.on_launch_guest or self.on_launch_edge
        if callback is not None:
            callback()
        else:
            messagebox.showinfo("Гостевая ОС", "Сначала подключи QEMU и установи операционную систему на системный диск этой виртуальной машины.", parent=self.window)

    def _launch_edge(self):
        # Edge must be opened from the guest OS, never as a host-process bridge.
        self._launch_guest()

    def _refresh_desktop(self):
        self._close_start_menu()
        if self.stage == "desktop":
            self._draw_desktop(self.account_display_name)

    def _logout_user(self) -> None:
        self._close_start_menu()
        if self.on_logout is not None:
            self.on_logout()
        else:
            self.show_login()

    def _show_project_ai_info(self) -> None:
        self._close_start_menu()
        messagebox.showinfo("Project AI", "Рабочий стол Project AI\\n\\nЭто стартовая оболочка виртуального ПК. Собственный процессорный движок ОС ещё разрабатывается.", parent=self.window)

    def _show_settings_info(self) -> None:
        self._open_settings()

    def show_desktop(self, account_name: str) -> None:
        if self.destroyed:
            return
        self._draw_desktop(account_name)
        self.window.lift()
        try:
            self.window.focus_force()
        except tk.TclError:
            pass

    def _visible_account_rows(self) -> float:
        return max(1.0, self.account_view_height / max(1, self.account_row_height))

    def _max_account_scroll(self) -> float:
        return max(0.0, len(self.accounts) - self._visible_account_rows())

    def _on_list_wheel(self, event):
        delta = float(getattr(event, "delta", 0) or 0)
        if delta:
            steps = -delta / 120.0 if abs(delta) >= 120 else -delta
            self._scroll_accounts(steps)
        return "break"

    def _scroll_accounts(self, amount: float) -> None:
        if not self.accounts:
            return
        self._account_scroll_target = max(0.0, min(self._max_account_scroll(),
                                                   self._account_scroll_target + float(amount)))
        if self._account_scroll_after is None:
            self._animate_account_scroll()

    def _animate_account_scroll(self) -> None:
        self._account_scroll_after = None
        if self.destroyed or self.account_canvas is None:
            return
        difference = self._account_scroll_target - self.account_scroll
        if abs(difference) < 0.015:
            self.account_scroll = self._account_scroll_target
        else:
            self.account_scroll += difference * 0.30
        self._draw_account_rows()
        if abs(self._account_scroll_target - self.account_scroll) >= 0.015:
            self._account_scroll_after = self.window.after(16, self._animate_account_scroll)

    def _on_scrollbar_press(self, event) -> str:
        canvas = self.account_canvas
        if canvas is None:
            return "break"
        item = canvas.find_withtag("current")
        if item and "account_scroll_thumb" in canvas.gettags(item[0]):
            box = canvas.bbox(item[0])
            self._account_scroll_drag_offset = float(event.y) - (box[1] if box else float(event.y))
        else:
            self._account_scroll_drag_offset = 10.0
        self._set_scroll_from_pointer(float(event.y) - self._account_scroll_drag_offset)
        return "break"

    def _on_scrollbar_drag(self, event) -> str:
        self._set_scroll_from_pointer(float(event.y) - self._account_scroll_drag_offset)
        return "break"

    def _set_scroll_from_pointer(self, thumb_top: float) -> None:
        if self.account_canvas is None:
            return
        track_top = 5.0
        track_bottom = float(self.account_view_height - 5)
        thumb_h = self._scrollbar_thumb_height()
        travel = max(1.0, track_bottom - track_top - thumb_h)
        ratio = max(0.0, min(1.0, (thumb_top - track_top) / travel))
        self._account_scroll_target = self._max_account_scroll() * ratio
        self.account_scroll = self._account_scroll_target
        if self._account_scroll_after is not None:
            try:
                self.window.after_cancel(self._account_scroll_after)
            except tk.TclError:
                pass
            self._account_scroll_after = None
        self._draw_account_rows()

    def _scrollbar_thumb_height(self) -> float:
        track_h = max(1.0, float(self.account_view_height - 10))
        if not self.accounts:
            return track_h
        return min(track_h, max(24.0 * self.scale,
                                track_h * self._visible_account_rows() / len(self.accounts)))

    def _draw_account_rows(self) -> None:
        canvas = self.account_canvas
        if canvas is None or self.destroyed:
            return
        canvas.delete("account")
        canvas.delete("account_scrollbar")
        s = self.scale
        row_h = float(self.account_row_height)
        first = int(self.account_scroll)
        fraction = self.account_scroll - first
        width = self.account_list_w
        # An extra row allows the list to move by fractional row increments.
        for visible_index in range(5):
            index = first + visible_index
            if index >= len(self.accounts):
                break
            account = self.accounts[index]
            y = int(5 * s) + (visible_index - fraction) * row_h + row_h / 2
            if y + row_h / 2 < 0 or y - row_h / 2 > self.account_view_height:
                continue
            tag = "account_" + account["id"]
            selected = account["id"] == self.selected_account_id
            radius = int(14 * s)
            avatar_x = int(19 * s)
            if selected:
                self._round_rect(canvas, int(3*s), y-row_h/2+1, width-int(10*s), y+row_h/2-1,
                                 int(9*s), fill="#d9e8ff", outline="", tags=("account",tag))
            canvas.create_oval(avatar_x-radius, y-radius, avatar_x+radius, y+radius,
                               fill="#e6eefb", outline="#9fc8ff" if selected else "#f4f7ff",
                               width=2 if selected else 1, tags=("account", tag))
            icon_name = "guest" if account.get("kind") == "guest" else "user"
            avatar_photo = self._make_icon_photo(icon_name, max(16, int(19*s)), "#18304f")
            canvas.create_image(avatar_x, y, image=avatar_photo, tags=("account", tag))
            label = str(account.get("name", "User"))
            if account.get("kind") == "guest":
                label = "Guest  ·  Гость"
            canvas.create_text(int(44*s), y, text=label,
                               fill="#10233d" if selected else "#eef3fb", anchor="w",
                               font=("Segoe UI", max(9, int(11*s)), "bold" if selected else "normal"),
                               tags=("account", tag))
            canvas.tag_bind(tag, "<Button-1>", lambda _e, aid=account["id"]: self.select_account(aid))
            canvas.tag_bind(tag, "<Enter>", lambda _e: canvas.configure(cursor="hand2"))
            canvas.tag_bind(tag, "<Leave>", lambda _e: canvas.configure(cursor=""))
        if len(self.accounts) > self._visible_account_rows():
            track_top, track_bottom = 5.0, float(self.account_view_height - 5)
            track_x = float(width - max(5, int(7*s)))
            canvas.create_line(track_x, track_top, track_x, track_bottom,
                               fill="#9aabc1", width=max(2, int(2*s)),
                               capstyle="round", tags=("account_scrollbar",))
            thumb_h = self._scrollbar_thumb_height()
            travel = max(1.0, track_bottom - track_top - thumb_h)
            ratio = self.account_scroll / max(1e-9, self._max_account_scroll())
            thumb_y = track_top + travel * ratio
            thumb = self._round_rect(canvas, track_x-2.5*s, thumb_y,
                                     track_x+2.5*s, thumb_y+thumb_h,
                                     3*s, fill="#f1f6ff", outline="", tags=("account_scrollbar", "account_scroll_thumb"))
            canvas.tag_bind("account_scrollbar", "<Button-1>", self._on_scrollbar_press)
            canvas.tag_bind("account_scroll_thumb", "<B1-Motion>", self._on_scrollbar_drag)
            canvas.tag_bind("account_scroll_thumb", "<Enter>", lambda _e: canvas.configure(cursor="hand2"))
            canvas.tag_bind("account_scroll_thumb", "<Leave>", lambda _e: canvas.configure(cursor=""))
        self._refresh_account_canvas_background()

    def _focus_account_list(self) -> None:
        if self.account_canvas is not None:
            self.account_canvas.focus_set()
        for entry in (self.password_entry, self.session_entry):
            if entry is not None:
                entry.delete(0, "end")

    def refresh_accounts(self, keep_scroll: bool = False) -> None:
        if self.stage not in {"login", "create"} or self.account_canvas is None:
            return
        self.accounts = [a for a in self.accounts_provider()
                         if a.get("kind") not in {"system", "guest-backup"}]
        self.accounts.sort(key=lambda a: (0 if a.get("kind") == "guest" else 1,
                                          str(a.get("name", "")).casefold()))
        ids = {a["id"] for a in self.accounts}
        if self.selected_account_id not in ids:
            if self.last_account_id in ids:
                self.selected_account_id = self.last_account_id
            else:
                self.selected_account_id = next((a["id"] for a in self.accounts if a.get("kind") == "guest"),
                                                self.accounts[0]["id"] if self.accounts else None)
        if not keep_scroll:
            selected_index = next((i for i,a in enumerate(self.accounts)
                                   if a["id"] == self.selected_account_id), 0)
            self.account_scroll = float(min(max(0, selected_index - 2),
                                            max(0.0, self._max_account_scroll())))
            self._account_scroll_target = self.account_scroll
        self._draw_account_rows()
        self._update_selected_account()

    def select_account(self, account_id: str) -> None:
        self.selected_account_id = account_id
        self.stage = "login"
        self._build_login_center()
        self._update_selected_account()
        if self.password_entry is not None:
            self.password_entry.focus_set()

    def _update_selected_account(self) -> None:
        selected = next((a for a in self.accounts if a["id"] == self.selected_account_id), None)
        if self.stage == "login":
            target_kind = "guest" if selected and selected.get("kind") == "guest" else "user"
            if target_kind != self._login_form_kind:
                self._build_login_center()
                return
            self.canvas.itemconfigure(self.account_name_item,
                                      text=selected.get("name", "User") if selected else "Добавь учётную запись")
            state = "normal" if selected else "disabled"
            for entry in (self.password_entry, self.session_entry):
                if entry is not None:
                    entry.configure(state=state)
            if self.login_button is not None:
                self.canvas.itemconfigure(self.login_button, fill="#f4f7ff" if selected else "#8794a8")
        if self.account_canvas is not None:
            self.account_canvas.configure(cursor="")

    def _add_account(self) -> None:
        if self.destroyed or self.is_paused or self.stage == "create":
            return
        self.stage = "create"
        self._build_create_center()
        self._refresh_account_canvas_background()

    def _build_create_center(self) -> None:
        self._clear_form()
        self.stage = "create"
        s = self.scale
        cx = self.width * 0.5
        avatar_y = int(self.height * 0.205)
        self._draw_avatar(int(cx), avatar_y, int(43 * s))
        self.canvas.create_text(cx, avatar_y + int(67 * s), text="Добавить учётную запись",
                                fill="#f7f9ff", font=("Segoe UI", max(15, int(21 * s)), "bold"),
                                anchor="center", tags=("center",))
        field_w = int(350 * s)
        field_h = max(32, int(36 * s))
        x = int(cx - field_w / 2)
        first_y = avatar_y + int(112 * s)
        self.name_entry = self._make_input("Имя", x, first_y, field_w, field_h, password=False, default="User")
        self.password_entry = self._make_input("Пароль", x, first_y + int(77 * s), field_w, field_h, password=True)
        self.session_entry = self._make_input("Пароль сессии", x, first_y + int(154 * s), field_w, field_h, password=True)
        action_y = first_y + int(215 * s)
        create_item = self.canvas.create_text(cx - int(66*s), action_y, text="Создать  →",
                                              fill="#f4f7ff", font=("Segoe UI", max(11, int(14*s)), "bold"),
                                              anchor="center", tags=("center", "create_action"))
        cancel_item = self.canvas.create_text(cx + int(75*s), action_y, text="Отмена",
                                              fill="#d5e0ef", font=("Segoe UI", max(10, int(13*s))),
                                              anchor="center", tags=("center", "cancel_action"))
        self.canvas.tag_bind("create_action", "<Button-1>", lambda _e: self._create_account())
        self.canvas.tag_bind("cancel_action", "<Button-1>", lambda _e: self._cancel_create())
        for tag in ("create_action", "cancel_action"):
            self.canvas.tag_bind(tag, "<Enter>", lambda _e: self.canvas.configure(cursor="hand2"))
            self.canvas.tag_bind(tag, "<Leave>", lambda _e: self.canvas.configure(cursor=""))
        self.name_entry.focus_set()
        self.name_entry.selection_range(0, "end")

    def _cancel_create(self) -> None:
        self.stage = "login"
        self._build_login_center()
        self.refresh_accounts()

    def _create_account(self) -> None:
        if self.is_paused:
            return
        name = self.name_entry.get().strip() if self.name_entry else ""
        password = self.password_entry.get() if self.password_entry else ""
        session_password = self.session_entry.get() if self.session_entry else ""
        if not name:
            messagebox.showwarning("Новая учётная запись", "Укажи имя учётной записи.", parent=self.window)
            self.name_entry.focus_set()
            return
        if name.casefold() == "guest":
            messagebox.showwarning("Новая учётная запись", "Имя Guest зарезервировано для постоянной гостевой учётной записи.", parent=self.window)
            self.name_entry.focus_set()
            return
        if len(password) < 8:
            messagebox.showwarning("Новая учётная запись", "Пароль должен содержать не менее 8 символов.", parent=self.window)
            self.password_entry.focus_set()
            return
        if len(session_password) < 8:
            messagebox.showwarning("Новая учётная запись", "Пароль сессии должен содержать не менее 8 символов.", parent=self.window)
            self.session_entry.focus_set()
            return
        if password == session_password:
            messagebox.showwarning("Новая учётная запись", "Пароль и пароль сессии должны отличаться.", parent=self.window)
            self.session_entry.focus_set()
            return
        try:
            created_id = self.on_add_account(name, password, session_password)
            if not created_id:
                return
            self.selected_account_id = created_id
            self.stage = "login"
            self._build_login_center()
            self.refresh_accounts()
        except Exception as exc:
            messagebox.showerror("Новая учётная запись", str(exc), parent=self.window)

    def _attempt_login(self) -> None:
        if self.is_paused or not self.selected_account_id:
            return
        selected = next((a for a in self.accounts if a["id"] == self.selected_account_id), None)
        is_guest = bool(selected and selected.get("kind") == "guest")
        password = self.password_entry.get() if self.password_entry else ""
        session_password = self.session_entry.get() if self.session_entry else ""
        if not is_guest and (not password or not session_password):
            messagebox.showwarning("Вход", "Введи пароль и пароль сессии.", parent=self.window)
            return
        try:
            success = self.on_login(self.selected_account_id, password, session_password)
            if success:
                self.last_account_id = self.selected_account_id
                account = next((a for a in self.accounts_provider() if a.get("id") == self.selected_account_id), None)
                account_name = str(account.get("name", "User")) if account else "User"
                self.show_desktop(account_name)
        except Exception as exc:
            messagebox.showerror("Вход не выполнен", str(exc), parent=self.window)
            if self.password_entry:
                self.password_entry.delete(0, "end")
                self.password_entry.focus_set()
            if self.session_entry:
                self.session_entry.delete(0, "end")

    def _request_shutdown(self) -> None:
        if self.destroyed:
            return
        self.on_shutdown()

    def destroy(self) -> None:
        if self.destroyed:
            return
        self.destroyed = True
        for task in (self._clock_after, self._transition_after, self._resize_after, self._account_scroll_after):
            if task is not None:
                try:
                    self.window.after_cancel(task)
                except tk.TclError:
                    pass
        if self.pause_overlay is not None:
            try:
                self.pause_overlay.destroy()
            except tk.TclError:
                pass
            self.pause_overlay = None
        try:
            self.window.destroy()
        except tk.TclError:
            pass
