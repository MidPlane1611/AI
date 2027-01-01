from __future__ import annotations

import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

TEXT_EXTENSIONS = {
    ".txt", ".md", ".rst", ".log", ".py", ".gd", ".tscn", ".tres",
    ".lua", ".luau", ".cs", ".cpp", ".h", ".hpp", ".c", ".go", ".rs",
    ".java", ".xml", ".html", ".css", ".sql", ".ps1", ".bat", ".json",
    ".yaml", ".yml",
}
IGNORED_DIRECTORIES = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", "build", "dist", ".godot"
}
EXCLUDED_NAME_WORDS = {
    "validation", "validations", "valid", "test", "tests", "metadata", "manifest",
    "readme", "license", "changelog",
}
EXCLUDED_REFERENCE_WORDS = {"metadata", "manifest", "readme", "license", "changelog"}
MAX_ARCHIVE_FILES = 20_000
MAX_ARCHIVE_FILE_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 1024 * 1024 * 1024


def _name_tokens(name: str) -> set[str]:
    return {part for part in re.split(r"[^a-z0-9]+", name.lower()) if part}


def _is_excluded_reference_name(name: str) -> bool:
    return bool(_name_tokens(name) & EXCLUDED_REFERENCE_WORDS)


@dataclass(frozen=True)
class TrainingFile:
    path: Path
    kind: str
    note: str = ""


class TrainingLibrary:
    """One-folder training inbox with explicit successful-completion archival."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.to_learn = self.root / "ToLearn"
        self.learned = self.root / "Learned"
        self.processed = self.root / "Processed"
        self.ensure()

    def ensure(self) -> None:
        self.to_learn.mkdir(parents=True, exist_ok=True)
        self.learned.mkdir(parents=True, exist_ok=True)
        self.processed.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def classify(path: Path) -> TrainingFile:
        suffix = path.suffix.lower()
        name_tokens = _name_tokens(path.stem)
        if suffix in (".pdf", ".epub"):
            label = "PDF" if suffix == ".pdf" else "EPUB"
            return TrainingFile(path, "pretrain", f"Книга {label} → извлечение текста с сохранением страниц/глав и предобучение")
        if suffix == ".jsonl":
            if name_tokens & EXCLUDED_NAME_WORDS:
                return TrainingFile(path, "excluded", "Проверочный или служебный JSONL — не отправляется в обучение")
            return TrainingFile(path, "sft", "Диалоговые пары → обучение ответам")
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(path, "r") as archive:
                    entries = TrainingLibrary._safe_archive_entries(archive)
                if entries:
                    return TrainingFile(path, "archive", "Архив будет распакован с фильтрацией служебных и проверочных файлов")
                return TrainingFile(path, "unsupported", "В ZIP нет поддерживаемых текстовых, кодовых или диалоговых файлов")
            except (OSError, zipfile.BadZipFile, ValueError):
                return TrainingFile(path, "unsupported", "ZIP повреждён или содержит небезопасные пути")
        if suffix in TEXT_EXTENSIONS:
            if _is_excluded_reference_name(path.stem):
                return TrainingFile(path, "excluded", "Справочный или служебный файл не включается в обучение")
            return TrainingFile(path, "pretrain", "Текст / документация / исходный код → предобучение")
        return TrainingFile(path, "unsupported", "Формат пока не поддерживается")

    @staticmethod
    def _safe_archive_entries(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, str]]:
        entries: list[tuple[zipfile.ZipInfo, str]] = []
        total_bytes = 0
        for info in archive.infolist():
            if info.is_dir():
                continue
            if len(entries) >= MAX_ARCHIVE_FILES:
                raise ValueError(f"В архиве больше {MAX_ARCHIVE_FILES} файлов")
            member = PurePosixPath(info.filename.replace("\\", "/"))
            if (
                member.is_absolute()
                or not member.parts
                or ".." in member.parts
                or any(":" in part for part in member.parts)
            ):
                raise ValueError(f"Небезопасный путь в ZIP: {info.filename}")

            unix_mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(unix_mode)
            if stat.S_ISLNK(unix_mode) or (file_type not in (0, stat.S_IFREG)):
                raise ValueError(f"ZIP содержит ссылку или специальный файл: {info.filename}")

            if info.file_size > MAX_ARCHIVE_FILE_BYTES:
                raise ValueError(f"Файл в архиве больше 512 МБ: {info.filename}")
            total_bytes += info.file_size
            if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError("Общий распакованный размер архива превышает 1 ГБ")

            virtual_path = Path(*member.parts)
            classified = TrainingLibrary.classify(virtual_path)
            if classified.kind in ("pretrain", "sft"):
                entries.append((info, classified.kind))
        return entries

    def _unique_path(self, destination: Path) -> Path:
        if not destination.exists():
            return destination
        parent, stem, suffix = destination.parent, destination.stem, destination.suffix
        index = 2
        while True:
            candidate = parent / f"{stem} ({index}){suffix}"
            if not candidate.exists():
                return candidate
            index += 1

    def _import_archive(self, archive_path: Path, destination_parent: Path) -> list[Path]:
        """Safely copy supported text/code/JSONL members out of a ZIP into ToLearn."""
        imported: list[Path] = []
        target_root: Path | None = None
        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                entries = self._safe_archive_entries(archive)
                if not entries:
                    raise ValueError("В архиве нет поддерживаемых обучающих файлов")
                target_root = self._unique_path(destination_parent / archive_path.stem)
                target_root.mkdir(parents=True, exist_ok=False)
                for info, _kind in entries:
                    member = PurePosixPath(info.filename.replace("\\", "/"))
                    destination = target_root.joinpath(*member.parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    written = 0
                    with archive.open(info, "r") as source, destination.open("wb") as output:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_ARCHIVE_FILE_BYTES:
                                raise ValueError(f"Распакованный файл превысил лимит: {info.filename}")
                            output.write(chunk)
                    if written != info.file_size:
                        raise ValueError(f"Размер распакованного файла не совпал: {info.filename}")
                    imported.append(destination)
        except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as exc:
            if target_root is not None:
                shutil.rmtree(target_root, ignore_errors=True)
            raise ValueError(f"Не удалось безопасно добавить ZIP {archive_path.name}: {exc}") from exc
        return imported

    def expand_pending_archives(self) -> tuple[int, list[str]]:
        """Expand safe ZIP files manually placed in ToLearn and remove the copied archive on success."""
        expanded_files = 0
        errors: list[str] = []
        for item in self.scan():
            if item.kind != "archive":
                continue
            try:
                extracted = self._import_archive(item.path, item.path.parent)
                if not extracted:
                    raise ValueError("В архиве не найдено поддерживаемых материалов")
                item.path.unlink()
                expanded_files += len(extracted)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        return expanded_files, errors

    def scan(self) -> list[TrainingFile]:
        self.ensure()
        found: list[TrainingFile] = []
        for path in self.to_learn.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                relative = path.relative_to(self.to_learn)
            except ValueError:
                continue
            if any(part.lower() in IGNORED_DIRECTORIES for part in relative.parts[:-1]):
                continue
            found.append(self.classify(path))
        return sorted(found, key=lambda item: str(item.path).casefold())

    def pending_groups(self) -> tuple[list[Path], list[Path], list[TrainingFile]]:
        items = self.scan()
        pretrain = [item.path for item in items if item.kind == "pretrain"]
        sft = [item.path for item in items if item.kind == "sft"]
        ignored = [item for item in items if item.kind in ("excluded", "unsupported", "archive")]
        return pretrain, sft, ignored

    def add_sources(self, sources: list[str | Path]) -> tuple[list[Path], list[str]]:
        self.ensure()
        added: list[Path] = []
        errors: list[str] = []
        ignored = set(IGNORED_DIRECTORIES)

        for raw in sources:
            raw_source = Path(raw).expanduser()
            if raw_source.is_symlink():
                errors.append(f"Символические ссылки не импортируются: {raw_source}")
                continue
            source = raw_source.resolve()
            if not source.exists():
                errors.append(f"Источник не найден: {source}")
                continue
            if source == self.root or self.root in source.parents:
                errors.append(f"Нельзя повторно импортировать саму библиотеку: {source}")
                continue

            try:
                if source.is_file():
                    if source.suffix.lower() == ".zip":
                        added.extend(self._import_archive(source, self.to_learn))
                        continue
                    classified = self.classify(source)
                    if classified.kind not in ("pretrain", "sft"):
                        errors.append(f"Пропущен {source.name}: {classified.note}")
                        continue
                    target = self._unique_path(self.to_learn / source.name)
                    shutil.copy2(source, target)
                    added.append(target)

                elif source.is_dir():
                    target_root = self._unique_path(self.to_learn / source.name)
                    target_root.mkdir(parents=True, exist_ok=False)
                    before_count = len(added)
                    for item in source.rglob("*"):
                        if item.is_symlink():
                            continue
                        relative = item.relative_to(source)
                        if any(part.lower() in ignored for part in relative.parts):
                            continue
                        destination_parent = target_root / relative.parent
                        if item.is_dir():
                            destination_parent.mkdir(parents=True, exist_ok=True)
                            continue
                        if not item.is_file():
                            continue
                        destination_parent.mkdir(parents=True, exist_ok=True)
                        if item.suffix.lower() == ".zip":
                            try:
                                added.extend(self._import_archive(item, destination_parent))
                            except ValueError as exc:
                                errors.append(str(exc))
                            continue
                        classified = self.classify(item)
                        if classified.kind not in ("pretrain", "sft"):
                            continue
                        destination = self._unique_path(destination_parent / item.name)
                        shutil.copy2(item, destination)
                        added.append(destination)
                    if len(added) == before_count:
                        shutil.rmtree(target_root, ignore_errors=True)
                        errors.append(f"В папке нет поддерживаемых файлов: {source}")

            except (OSError, ValueError) as exc:
                errors.append(f"{source}: {exc}")

        return added, errors

    def move_to_learned(self, sources: list[str | Path]) -> list[Path]:
        moved: list[Path] = []
        self.learned.mkdir(parents=True, exist_ok=True)
        for raw in sources:
            source = Path(raw).expanduser().resolve()
            if not source.is_file() or source.is_symlink():
                continue
            try:
                relative = source.relative_to(self.to_learn)
            except ValueError:
                continue
            target = self._unique_path(self.learned / relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved.append(target)
            parent = source.parent
            while parent != self.to_learn and self.to_learn in parent.parents:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        return moved
