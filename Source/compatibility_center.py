from __future__ import annotations

import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import PurePosixPath

from compat_engine import CompatibilityEngine, PEFormatError, UnsupportedImageError


class CompatibilityCenter:
    """Inspect PE files and run only the explicitly supported x64 subset in guest memory."""

    def __init__(self, parent, session, engine: CompatibilityEngine | None = None,
                 initial_path: str | None = None):
        self.parent = parent
        self.session = session
        self.engine = engine or CompatibilityEngine()
        self.initial_path = initial_path
        self.paths: list[str] = []
        self.current_report = None
        self.current_process = None
        self.current_data: bytes | None = None

        self.window = tk.Toplevel(parent)
        self.window.transient(parent)
        self.window.title("Project AI — Совместимость Windows")
        self.window.geometry("980x650")
        self.window.minsize(820, 540)
        self.window.configure(bg="#0b172a")

        header = ttk.Frame(self.window, padding=(16, 14))
        header.pack(fill="x")
        ttk.Label(header, text="Совместимость Windows", font=("Segoe UI", 17, "bold")).pack(anchor="w")
        ttk.Label(
            header,
            text="Анализ PE-файлов и подготовка к запуску внутри Project AI OS. Файлы не запускаются через Windows.",
            wraplength=900,
        ).pack(anchor="w", pady=(5, 0))

        body = ttk.Panedwindow(self.window, orient="horizontal")
        body.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        left = ttk.Frame(body, padding=8)
        right = ttk.Frame(body, padding=8)
        body.add(left, weight=1)
        body.add(right, weight=3)

        ttk.Label(left, text="Программы в профиле", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 8))
        self.file_list = tk.Listbox(left, bg="#101f35", fg="#edf4ff", selectbackground="#245a91",
                                    activestyle="none", borderwidth=0, highlightthickness=1,
                                    highlightbackground="#405877", font=("Segoe UI", 10))
        self.file_list.pack(fill="both", expand=True)
        self.file_list.bind("<<ListboxSelect>>", self._on_select)
        ttk.Button(left, text="Обновить список", command=self._refresh_paths).pack(fill="x", pady=(8, 0))

        self.status = ttk.Label(right, text="Выбери EXE или DLL из зашифрованного профиля.", wraplength=650)
        self.status.pack(anchor="w", pady=(0, 8))
        self.details = tk.Text(right, bg="#0e1c30", fg="#e7effb", insertbackground="#ffffff",
                               relief="flat", wrap="word", font=("Consolas", 10), padx=10, pady=10,
                               height=22, state="disabled")
        self.details.pack(fill="both", expand=True)
        buttons = ttk.Frame(right)
        buttons.pack(fill="x", pady=(10, 0))
        self.analyze_button = ttk.Button(buttons, text="Проверить совместимость", command=self.analyze_selected)
        self.analyze_button.pack(side="left")
        self.prepare_button = ttk.Button(buttons, text="Подготовить образ", command=self.prepare_selected, state="disabled")
        self.prepare_button.pack(side="left", padx=(8, 0))
        self.run_button = ttk.Button(buttons, text="Запустить в тестовом CPU", command=self.run_restricted, state="disabled")
        self.run_button.pack(side="right")

        self._refresh_paths()
        if initial_path and initial_path in self.paths:
            index = self.paths.index(initial_path)
            self.file_list.selection_set(index)
            self.file_list.see(index)
            self.analyze_selected()

    def _refresh_paths(self) -> None:
        self.paths = [
            item["path"] for item in self.session.list_items()
            if item.get("type") == "file" and PurePosixPath(item["path"]).suffix.casefold() in {".exe", ".dll"}
        ]
        self.file_list.delete(0, "end")
        for path in self.paths:
            self.file_list.insert("end", path)
        self.current_report = None
        self.current_data = None
        self.prepare_button.configure(state="disabled")
        self.run_button.configure(state="disabled")
        if not self.paths:
            self._set_details(
                "В этом профиле пока нет EXE или DLL.\n\n"
                "Добавь программу или библиотеку через Проводник. После импорта выбери её здесь для анализа.\n\n"
                "Совместимость постепенно расширяется; наличие файла в списке ещё не означает, что он уже может запускаться."
            )

    def _selected_path(self) -> str | None:
        selected = self.file_list.curselection()
        if not selected:
            return None
        index = int(selected[0])
        return self.paths[index] if 0 <= index < len(self.paths) else None

    def _on_select(self, _event=None) -> None:
        self.current_report = None
        self.current_data = None
        self.prepare_button.configure(state="disabled")
        self.run_button.configure(state="disabled")
        path = self._selected_path()
        if path:
            self.status.configure(text=f"Выбран файл: {path}")
            self._set_details("Нажми «Проверить совместимость», чтобы разобрать PE-заголовки, архитектуру и импорты.")

    def analyze_selected(self) -> None:
        path = self._selected_path()
        if not path:
            messagebox.showinfo("Совместимость Windows", "Сначала выбери EXE или DLL в списке.", parent=self.window)
            return
        try:
            data = self.session.read_file(path)
            report = self.engine.analyze(data, PurePosixPath(path).name)
        except (PEFormatError, OSError, ValueError) as exc:
            self.current_report = None
            self.current_data = None
            self.prepare_button.configure(state="disabled")
            self.run_button.configure(state="disabled")
            self.status.configure(text="Файл не прошёл проверку PE.")
            self._set_details(f"АНАЛИЗ НЕ ПРОЙДЕН\n\n{exc}\n\nФайл не запускался и не передавался Windows.")
            return
        self.current_report = report
        self.current_data = data
        image = report.image
        self.status.configure(text=f"PE обнаружен · {image.architecture} · {image.subsystem_name}")
        lines = [
            f"ФАЙЛ: {image.filename}",
            f"Архитектура: {image.architecture} (Machine 0x{image.machine:04X})",
            f"Формат: {'PE32+' if image.optional_magic == 0x20B else 'PE32'}",
            f"Тип: {'DLL' if image.is_dll else 'EXE'}",
            f"Подсистема: {image.subsystem_name}",
            f"ImageBase: 0x{image.image_base:X}",
            f"EntryPoint RVA: 0x{image.entry_point_rva:X}",
            f"Размер образа: {image.image_size:,} байт",
            f"Секций: {len(image.sections)}",
            f"Импортируемых функций: {len(image.imports)}",
            "Экспериментальный CPU: ограниченный x86-64 интерпретатор в гостевой памяти; Win32 API пока не реализован.",
            f"Таблица релокаций: {'есть' if image.has_relocations else 'нет'}",
            f"TLS callbacks: {'есть' if image.has_tls else 'нет'}",
            f"Delay imports: {'есть' if image.has_delay_imports else 'нет'}",
            f"CLR/.NET header: {'есть' if image.has_clr_header else 'нет'}",
            "",
            "СЕКЦИИ",
        ]
        lines.extend(f"  {s.name:<9} RVA=0x{s.virtual_address:08X} size={max(s.virtual_size, s.raw_size):>9,} flags={self.engine.loader._permissions(s)}" for s in image.sections)
        lines.extend(["", "ИМПОРТИРУЕМЫЕ DLL"])
        lines.extend(f"  {name}" for name in image.imported_modules)
        lines.extend(["", f"API, для которых подготовлен каталог (но реализация ещё не готова): {len(report.planned_apis)}"])
        lines.extend(f"  {api}" for api in report.planned_apis[:80])
        if len(report.planned_apis) > 80:
            lines.append(f"  … ещё {len(report.planned_apis) - 80}")
        lines.extend(["", "НЕИЗВЕСТНЫЕ ИМПОРТЫ"])
        lines.extend(f"  {api}" for api in report.unknown_apis[:80])
        if len(report.unknown_apis) > 80:
            lines.append(f"  … ещё {len(report.unknown_apis) - 80}")
        lines.extend(["", "БЛОКЕРЫ ЗАПУСКА"])
        lines.extend(f"  • {item}" for item in report.blockers)
        lines.extend([
            "",
            ("ИТОГ: доступен ограниченный запуск в гостевом CPU (без DLL/API)." if report.execution_ready else
             "ИТОГ: файл можно анализировать и подготавливать; запуск в текущем ограниченном профиле недоступен."),
            "Файл не запускается через Windows-хост и не создаёт временную расшифрованную копию.",
        ])
        self._set_details("\n".join(lines))
        self.prepare_button.configure(state="normal" if image.machine in {0x14C, 0x8664} else "disabled")
        self.run_button.configure(state="normal" if report.execution_ready else "disabled")
        if report.execution_ready:
            self.status.configure(text=f"{image.architecture} · подходит для ограниченного тестового запуска")

    def prepare_selected(self) -> None:
        path = self._selected_path()
        if not path or self.current_data is None or self.current_report is None:
            self.analyze_selected()
            if self.current_data is None:
                return
        try:
            process = self.engine.prepare(self.current_data, PurePosixPath(path).name)
        except (PEFormatError, UnsupportedImageError, ValueError) as exc:
            self.status.configure(text="Подготовка образа не выполнена.")
            self._set_details(self._read_details() + f"\n\nПОДГОТОВКА НЕ ВЫПОЛНЕНА\n{exc}")
            return
        self.current_process = process
        self.status.configure(text=f"Образ подготовлен · гостевой PID {process.process_id} · запуск отключён")
        self._set_details(self._read_details() +
                          f"\n\nГОСТЕВОЙ ПРОЦЕСС СОЗДАН\nPID: {process.process_id}\nСостояние: {process.state.value}\n{process.reason}")

    def run_restricted(self) -> None:
        path = self._selected_path()
        if not path or self.current_data is None or self.current_report is None:
            self.analyze_selected()
            if self.current_data is None or self.current_report is None:
                return
        if not self.current_report.execution_ready:
            messagebox.showwarning("Ограниченный запуск", "Этот файл не подходит для текущего набора x86-64 инструкций и ограничений безопасности.", parent=self.window)
            return
        if not messagebox.askyesno(
            "Запустить в гостевом CPU?",
            "Файл будет выполнен только ограниченным интерпретатором внутри гостевой памяти.\n\n"
            "Не поддерживаются DLL, Win32 API, графические окна, файловый ввод-вывод и сеть.\n"
            "Неподдерживаемая инструкция или превышение лимита остановит программу.\n\nПродолжить?",
            parent=self.window,
        ):
            return
        path = self._selected_path()
        try:
            result = self.engine.run_restricted(self.current_data, PurePosixPath(path).name, max_instructions=100_000)
        except Exception as exc:
            self.status.configure(text="Ограниченное выполнение остановлено")
            self._set_details(self._read_details() + f"\n\nОШИБКА ГОСТЕВОГО ЗАПУСКА\n{type(exc).__name__}: {exc}")
            return
        self.status.configure(text=f"Гостевой CPU остановлен · {result.reason} · {result.instructions} инструкций")
        exit_text = f"0x{result.exit_code:08X} ({result.exit_code})" if result.exit_code is not None else "нет"
        self._set_details(self._read_details() +
                          f"\n\nРЕЗУЛЬТАТ ОГРАНИЧЕННОГО ГОСТЕВОГО ЗАПУСКА\n"
                          f"Причина остановки: {result.reason}\n"
                          f"Выполнено инструкций: {result.instructions}\n"
                          f"RIP: 0x{result.rip:X}\n"
                          f"Код возврата (RAX): {exit_text}\n"
                          f"Сообщение: {result.message or 'нет'}\n\n"
                          "Запуск выполнялся внутренним интерпретатором. Процесс Windows на хосте не создавался.")

    def _set_details(self, text: str) -> None:
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")

    def _read_details(self) -> str:
        return self.details.get("1.0", "end-1c")
