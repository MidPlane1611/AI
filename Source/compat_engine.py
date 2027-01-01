from __future__ import annotations

"""Project AI Windows compatibility foundation.

This module parses and prepares PE images without executing them. The separately
implemented experimental x86-64 interpreter is a small instruction subset and is
not yet wired to PE process startup or a Win32 subsystem. This module never calls
CreateProcess, LoadLibrary, ctypes.WinDLL, or the host shell.
"""

from dataclasses import dataclass, field
from enum import Enum
import struct
from typing import Iterable

from guest_memory import GuestAddressSpace, GuestMemoryError, PAGE_SIZE
from x86_64_cpu import X86_64Cpu, CpuStopReason


MAX_IMAGE_BYTES = 256 * 1024 * 1024
MAX_SECTIONS = 96
MAX_IMPORTS = 8192
MAX_IMPORT_NAME = 512

IMAGE_FILE_MACHINE_I386 = 0x014C
IMAGE_FILE_MACHINE_AMD64 = 0x8664
IMAGE_FILE_MACHINE_ARM64 = 0xAA64
IMAGE_NT_OPTIONAL_HDR32_MAGIC = 0x10B
IMAGE_NT_OPTIONAL_HDR64_MAGIC = 0x20B
IMAGE_SCN_MEM_EXECUTE = 0x20000000
IMAGE_SCN_MEM_READ = 0x40000000
IMAGE_SCN_MEM_WRITE = 0x80000000
IMAGE_FILE_DLL = 0x2000
IMAGE_SUBSYSTEM_WINDOWS_GUI = 2
IMAGE_SUBSYSTEM_WINDOWS_CUI = 3


class PEFormatError(ValueError):
    """The selected file is not a valid or safely parseable PE image."""


class UnsupportedImageError(PEFormatError):
    """The image is structurally valid but outside this loader's target."""


class ProcessState(str, Enum):
    INSPECTED = "inspected"
    PREPARED = "prepared"
    READY = "ready"
    RUNNING = "running"
    EXITED = "exited"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class PESection:
    name: str
    virtual_address: int
    virtual_size: int
    raw_offset: int
    raw_size: int
    characteristics: int

    @property
    def executable(self) -> bool:
        return bool(self.characteristics & IMAGE_SCN_MEM_EXECUTE)

    @property
    def readable(self) -> bool:
        return bool(self.characteristics & IMAGE_SCN_MEM_READ)

    @property
    def writable(self) -> bool:
        return bool(self.characteristics & IMAGE_SCN_MEM_WRITE)


@dataclass(frozen=True)
class PEImport:
    module: str
    name: str | None
    ordinal: int | None
    iat_rva: int


@dataclass(frozen=True)
class PEImage:
    filename: str
    machine: int
    architecture: str
    optional_magic: int
    image_base: int
    entry_point_rva: int
    image_size: int
    headers_size: int
    section_alignment: int
    file_alignment: int
    subsystem: int
    characteristics: int
    sections: tuple[PESection, ...]
    imports: tuple[PEImport, ...]
    has_relocations: bool
    has_tls: bool
    has_delay_imports: bool
    has_clr_header: bool
    has_exception_table: bool

    @property
    def is_dll(self) -> bool:
        return bool(self.characteristics & IMAGE_FILE_DLL)

    @property
    def subsystem_name(self) -> str:
        return {
            IMAGE_SUBSYSTEM_WINDOWS_GUI: "Windows GUI",
            IMAGE_SUBSYSTEM_WINDOWS_CUI: "Windows Console",
        }.get(self.subsystem, f"Subsystem {self.subsystem}")

    @property
    def imported_modules(self) -> tuple[str, ...]:
        return tuple(sorted({item.module for item in self.imports}, key=str.casefold))


@dataclass(frozen=True)
class SectionMapping:
    name: str
    guest_address: int
    size: int
    permissions: str


@dataclass
class PreparedImage:
    image: PEImage
    load_base: int
    entry_point: int
    mapped_image: bytearray
    mappings: tuple[SectionMapping, ...]
    unresolved_imports: tuple[PEImport, ...]


@dataclass
class GuestProcess:
    process_id: int
    image_name: str
    architecture: str
    state: ProcessState
    image: PreparedImage | None = None
    reason: str = ""


# This is a compatibility inventory, not a list of working API implementations.
# Status values are intentionally explicit so the UI cannot imply APIs are ready.
WIN32_API_INVENTORY: dict[str, tuple[str, ...]] = {
    "kernel32.dll": (
        "CloseHandle", "CreateFileW", "CreateProcessW", "ExitProcess", "GetCommandLineW",
        "GetCurrentProcessId", "GetLastError", "GetModuleHandleW", "GetProcAddress",
        "GetProcessHeap", "HeapAlloc", "HeapFree", "ReadFile", "SetLastError",
        "VirtualAlloc", "VirtualFree", "WriteFile",
    ),
    "ntdll.dll": (
        "NtAllocateVirtualMemory", "NtClose", "NtFreeVirtualMemory", "NtProtectVirtualMemory",
        "NtQueryInformationProcess", "NtTerminateProcess", "RtlAllocateHeap", "RtlFreeHeap",
        "RtlGetVersion", "RtlZeroMemory",
    ),
    "user32.dll": (
        "CreateWindowExW", "DefWindowProcW", "DispatchMessageW", "GetMessageW",
        "MessageBoxW", "PostQuitMessage", "RegisterClassExW", "TranslateMessage",
    ),
    "gdi32.dll": ("BitBlt", "CreateCompatibleDC", "CreateFontW", "CreateSolidBrush", "DeleteObject", "TextOutW"),
    "advapi32.dll": ("RegCloseKey", "RegCreateKeyExW", "RegOpenKeyExW", "RegQueryValueExW", "RegSetValueExW"),
    "ws2_32.dll": ("accept", "bind", "closesocket", "connect", "recv", "send", "socket", "WSAStartup"),
    "ole32.dll": ("CoCreateInstance", "CoInitializeEx", "CoUninitialize"),
    "shell32.dll": ("CommandLineToArgvW", "SHGetFolderPathW", "ShellExecuteW"),
    "ucrtbase.dll": ("calloc", "free", "malloc", "memcpy", "memset", "realloc"),
    "vcruntime140.dll": ("__C_specific_handler", "__CxxFrameHandler3", "memcpy", "memset"),
    "mscoree.dll": ("_CorDllMain", "_CorExeMain"),
    "d3d11.dll": ("D3D11CreateDevice", "D3D11CreateDeviceAndSwapChain"),
    "dxgi.dll": ("CreateDXGIFactory", "CreateDXGIFactory1", "CreateDXGIFactory2"),
}


class PEParser:
    """Bounds-checked PE32/PE32+ metadata parser."""

    def __init__(self, data: bytes | bytearray | memoryview, filename: str = "program.exe"):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("PE input must be bytes-like")
        if len(data) < 0x40:
            raise PEFormatError("Файл слишком короткий для DOS/PE заголовка.")
        if len(data) > MAX_IMAGE_BYTES:
            raise PEFormatError(f"Файл больше безопасного лимита {MAX_IMAGE_BYTES // (1024*1024)} МБ.")
        self.data = memoryview(data)
        self.filename = str(filename)

    def _range(self, offset: int, size: int, label: str) -> memoryview:
        if offset < 0 or size < 0 or offset > len(self.data) or size > len(self.data) - offset:
            raise PEFormatError(f"Повреждённый PE: {label} выходит за границы файла.")
        return self.data[offset:offset + size]

    def _u16(self, offset: int, label: str = "field") -> int:
        return struct.unpack("<H", self._range(offset, 2, label))[0]

    def _u32(self, offset: int, label: str = "field") -> int:
        return struct.unpack("<I", self._range(offset, 4, label))[0]

    def _u64(self, offset: int, label: str = "field") -> int:
        return struct.unpack("<Q", self._range(offset, 8, label))[0]

    def _cstring(self, offset: int, maximum: int = MAX_IMPORT_NAME, label: str = "string") -> str:
        if offset < 0 or offset >= len(self.data):
            raise PEFormatError(f"Повреждённый PE: неверное смещение {label}.")
        end = min(len(self.data), offset + maximum)
        raw = bytes(self.data[offset:end])
        zero = raw.find(b"\0")
        if zero < 0:
            raise PEFormatError(f"Повреждённый PE: строка {label} не завершена.")
        try:
            return raw[:zero].decode("ascii", errors="strict")
        except UnicodeDecodeError as exc:
            raise PEFormatError(f"Повреждённый PE: строка {label} не ASCII.") from exc

    def parse(self) -> PEImage:
        if bytes(self._range(0, 2, "DOS signature")) != b"MZ":
            raise PEFormatError("Отсутствует сигнатура MZ: это не Windows PE-файл.")
        nt_offset = self._u32(0x3C, "e_lfanew")
        if bytes(self._range(nt_offset, 4, "PE signature")) != b"PE\0\0":
            raise PEFormatError("Отсутствует сигнатура PE\\0\\0.")
        coff = nt_offset + 4
        machine, section_count, _timestamp, _sym_ptr, _sym_count, optional_size, characteristics = struct.unpack(
            "<HHIIIHH", self._range(coff, 20, "COFF header")
        )
        if section_count == 0 or section_count > MAX_SECTIONS:
            raise PEFormatError(f"Недопустимое количество секций: {section_count}.")
        optional = coff + 20
        self._range(optional, optional_size, "optional header")
        magic = self._u16(optional, "optional header magic")
        if magic == IMAGE_NT_OPTIONAL_HDR64_MAGIC:
            image_base = self._u64(optional + 24, "ImageBase")
            number_dirs_offset, dirs_offset, thunk_width = 108, 112, 8
            architecture = "x86-64"
        elif magic == IMAGE_NT_OPTIONAL_HDR32_MAGIC:
            image_base = self._u32(optional + 28, "ImageBase")
            number_dirs_offset, dirs_offset, thunk_width = 92, 96, 4
            architecture = "x86"
        else:
            raise PEFormatError(f"Неподдерживаемый формат PE optional header: 0x{magic:04X}.")
        machine_name = {
            IMAGE_FILE_MACHINE_I386: "x86",
            IMAGE_FILE_MACHINE_AMD64: "x86-64",
            IMAGE_FILE_MACHINE_ARM64: "ARM64",
        }.get(machine, f"unknown-0x{machine:04X}")
        # Machine and optional-header kind must agree; this catches malformed hybrid files.
        if (machine == IMAGE_FILE_MACHINE_I386 and magic != IMAGE_NT_OPTIONAL_HDR32_MAGIC) or (
            machine in {IMAGE_FILE_MACHINE_AMD64, IMAGE_FILE_MACHINE_ARM64} and magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC
        ):
            raise PEFormatError("Архитектура COFF не соответствует формату PE optional header.")
        entry_rva = self._u32(optional + 16, "AddressOfEntryPoint")
        section_alignment = self._u32(optional + 32, "SectionAlignment")
        file_alignment = self._u32(optional + 36, "FileAlignment")
        image_size = self._u32(optional + 56, "SizeOfImage")
        headers_size = self._u32(optional + 60, "SizeOfHeaders")
        subsystem = self._u16(optional + 68, "Subsystem")
        number_dirs = self._u32(optional + number_dirs_offset, "NumberOfRvaAndSizes")
        dirs_available = max(0, min(number_dirs, (optional_size - dirs_offset) // 8))
        directories = []
        for index in range(dirs_available):
            rva, size = struct.unpack("<II", self._range(optional + dirs_offset + index * 8, 8, f"data directory {index}"))
            directories.append((rva, size))
        if image_size <= 0 or image_size > MAX_IMAGE_BYTES:
            raise PEFormatError("SizeOfImage выходит за безопасный диапазон.")
        if headers_size <= 0 or headers_size > len(self.data) or headers_size > image_size:
            raise PEFormatError("Недопустимый SizeOfHeaders.")
        if not section_alignment or not file_alignment:
            raise PEFormatError("Неверное выравнивание секций PE.")
        section_offset = optional + optional_size
        sections: list[PESection] = []
        for index in range(section_count):
            raw = self._range(section_offset + index * 40, 40, f"section header {index}")
            name_bytes = bytes(raw[:8]).split(b"\0", 1)[0]
            name = name_bytes.decode("ascii", errors="replace") or f"section_{index}"
            virtual_size, virtual_address, raw_size, raw_offset = struct.unpack("<IIII", raw[8:24])
            section_characteristics = struct.unpack("<I", raw[36:40])[0]
            mapped_size = max(virtual_size, raw_size)
            if virtual_address > image_size or mapped_size > image_size - virtual_address:
                raise PEFormatError(f"Секция {name} выходит за пределы SizeOfImage.")
            if raw_size:
                self._range(raw_offset, raw_size, f"section {name} raw data")
            sections.append(PESection(name, virtual_address, virtual_size, raw_offset, raw_size, section_characteristics))
        # Reject overlapping virtual ranges before allocating guest image memory.
        ranges = sorted((s.virtual_address, s.virtual_address + max(s.virtual_size, s.raw_size), s.name) for s in sections)
        for previous, current in zip(ranges, ranges[1:]):
            if current[0] < previous[1]:
                raise PEFormatError(f"Перекрываются виртуальные диапазоны секций {previous[2]} и {current[2]}.")

        def rva_to_file(rva: int, size: int, label: str) -> int:
            if rva < headers_size and size <= headers_size - rva:
                self._range(rva, size, label)
                return rva
            for section in sections:
                start = section.virtual_address
                available = section.raw_size
                if start <= rva and rva - start <= available and size <= available - (rva - start):
                    offset = section.raw_offset + (rva - start)
                    self._range(offset, size, label)
                    return offset
            raise PEFormatError(f"RVA 0x{rva:X} ({label}) не отображается в данные файла.")

        def read_rva_u16(rva: int, label: str) -> int:
            return struct.unpack("<H", self._range(rva_to_file(rva, 2, label), 2, label))[0]

        def read_rva_u32(rva: int, label: str) -> int:
            return struct.unpack("<I", self._range(rva_to_file(rva, 4, label), 4, label))[0]

        def read_rva_string(rva: int, label: str) -> str:
            offset = rva_to_file(rva, 1, label)
            return self._cstring(offset, label=label)

        imports: list[PEImport] = []
        import_rva, import_size = directories[1] if len(directories) > 1 else (0, 0)
        if import_rva and import_size:
            if import_size < 20:
                raise PEFormatError("Таблица импортов слишком мала.")
            descriptor_count = min(import_size // 20, MAX_IMPORTS)
            terminated = False
            for desc_index in range(descriptor_count):
                desc_rva = import_rva + desc_index * 20
                desc_off = rva_to_file(desc_rva, 20, "import descriptor")
                oft, _timestamp, _chain, name_rva, first_thunk = struct.unpack("<IIIII", self._range(desc_off, 20, "import descriptor"))
                if not any((oft, name_rva, first_thunk)):
                    terminated = True
                    break
                module = read_rva_string(name_rva, "import module")
                thunk_rva = oft or first_thunk
                thunk_index = 0
                ordinal_mask = (1 << (thunk_width * 8 - 1))
                while thunk_index < MAX_IMPORTS:
                    current_rva = thunk_rva + thunk_index * thunk_width
                    file_off = rva_to_file(current_rva, thunk_width, "import thunk")
                    value = int.from_bytes(self._range(file_off, thunk_width, "import thunk"), "little")
                    if value == 0:
                        break
                    iat_rva = first_thunk + thunk_index * thunk_width
                    if value & ordinal_mask:
                        imports.append(PEImport(module, None, value & 0xFFFF, iat_rva))
                    else:
                        import_name_rva = value & (0x7FFFFFFF if thunk_width == 4 else 0x7FFFFFFFFFFFFFFF)
                        import_name_off = rva_to_file(import_name_rva, 2, "hint/name")
                        symbol = read_rva_string(import_name_rva + 2, "import symbol")
                        _hint = read_rva_u16(import_name_rva, "import hint")
                        imports.append(PEImport(module, symbol, None, iat_rva))
                    if len(imports) > MAX_IMPORTS:
                        raise PEFormatError("Слишком много импортируемых функций.")
                    thunk_index += 1
                else:
                    raise PEFormatError("Таблица thunk не завершена в безопасном лимите.")
            if not terminated and descriptor_count < MAX_IMPORTS:
                raise PEFormatError("Таблица импортов не содержит завершающий дескриптор.")

        def has_directory(index: int) -> bool:
            return len(directories) > index and directories[index][0] != 0 and directories[index][1] != 0

        return PEImage(
            filename=self.filename,
            machine=machine,
            architecture=machine_name if machine_name != f"unknown-0x{machine:04X}" else machine_name,
            optional_magic=magic,
            image_base=image_base,
            entry_point_rva=entry_rva,
            image_size=image_size,
            headers_size=headers_size,
            section_alignment=section_alignment,
            file_alignment=file_alignment,
            subsystem=subsystem,
            characteristics=characteristics,
            sections=tuple(sections),
            imports=tuple(imports),
            has_relocations=has_directory(5),
            has_tls=has_directory(9),
            has_delay_imports=has_directory(13),
            has_clr_header=has_directory(14),
            has_exception_table=has_directory(3),
        )


class PELoader:
    """Prepares a guest image mapping. It does not execute guest instructions."""

    def __init__(self, preferred_base: int | None = None):
        self.preferred_base = preferred_base

    @staticmethod
    def _permissions(section: PESection) -> str:
        return "".join(("r" if section.readable else "-", "w" if section.writable else "-", "x" if section.executable else "-"))

    def prepare(self, data: bytes, filename: str = "program.exe") -> PreparedImage:
        parser = PEParser(data, filename)
        image = parser.parse()
        if image.machine not in {IMAGE_FILE_MACHINE_I386, IMAGE_FILE_MACHINE_AMD64}:
            raise UnsupportedImageError(f"Архитектура {image.architecture} пока не входит в целевой набор x86/x86-64.")
        load_base = self.preferred_base or image.image_base
        if load_base != image.image_base and not image.has_relocations:
            raise UnsupportedImageError("Образ нельзя переместить: в PE отсутствует таблица релокаций.")
        mapped = bytearray(image.image_size)
        mapped[:image.headers_size] = parser._range(0, image.headers_size, "headers")
        mappings: list[SectionMapping] = []
        for section in image.sections:
            if section.raw_size:
                mapped[section.virtual_address:section.virtual_address + section.raw_size] = parser._range(
                    section.raw_offset, section.raw_size, f"section {section.name}"
                )
            permissions = self._permissions(section)
            mappings.append(SectionMapping(section.name, load_base + section.virtual_address,
                                            max(section.virtual_size, section.raw_size), permissions))
        if load_base != image.image_base:
            self._apply_relocations(parser, image, mapped, load_base - image.image_base)
        if image.entry_point_rva:
            entry_section = next((s for s in image.sections if s.virtual_address <= image.entry_point_rva <
                                  s.virtual_address + max(s.virtual_size, s.raw_size)), None)
            if entry_section is None or not entry_section.executable:
                raise PEFormatError("Точка входа не находится в исполняемой секции.")
        imports = image.imports
        return PreparedImage(image, load_base, load_base + image.entry_point_rva, mapped,
                             tuple(mappings), tuple(imports))

    @staticmethod
    def _apply_relocations(parser: PEParser, image: PEImage, mapped: bytearray, delta: int) -> None:
        optional = parser._u32(0x3C, "e_lfanew") + 4 + 20
        optional_size = parser._u16(optional - 4, "SizeOfOptionalHeader")
        magic = parser._u16(optional, "optional header magic")
        dirs_offset = 112 if magic == IMAGE_NT_OPTIONAL_HDR64_MAGIC else 96
        reloc_rva, reloc_size = struct.unpack("<II", parser._range(optional + dirs_offset + 5 * 8, 8, "relocation directory"))
        if not reloc_rva or not reloc_size:
            raise UnsupportedImageError("Нет relocation directory для выбранной базы загрузки.")
        # Translate RVA to raw file offset and parse blocks; patch the guest image at RVAs.
        sections = image.sections
        def rva_file(rva: int, size: int) -> int:
            if rva < image.headers_size and size <= image.headers_size - rva:
                return rva
            for s in sections:
                if s.virtual_address <= rva and rva - s.virtual_address <= s.raw_size and size <= s.raw_size - (rva - s.virtual_address):
                    return s.raw_offset + rva - s.virtual_address
            raise PEFormatError("Некорректная RVA в relocation directory.")
        cursor = 0
        width = 8 if magic == IMAGE_NT_OPTIONAL_HDR64_MAGIC else 4
        while cursor + 8 <= reloc_size:
            block_off = rva_file(reloc_rva + cursor, 8)
            page_rva, block_size = struct.unpack("<II", parser._range(block_off, 8, "relocation block"))
            if block_size < 8 or block_size % 2 or cursor + block_size > reloc_size:
                raise PEFormatError("Некорректный блок PE relocations.")
            entries_count = (block_size - 8) // 2
            entries_off = rva_file(reloc_rva + cursor + 8, entries_count * 2) if entries_count else block_off + 8
            for idx in range(entries_count):
                entry = struct.unpack("<H", parser._range(entries_off + idx * 2, 2, "relocation entry"))[0]
                kind, offset = entry >> 12, entry & 0x0FFF
                if kind == 0:  # IMAGE_REL_BASED_ABSOLUTE padding
                    continue
                expected_kind = 10 if width == 8 else 3
                if kind != expected_kind:
                    raise UnsupportedImageError(f"Тип relocation {kind} пока не поддерживается.")
                target_rva = page_rva + offset
                if target_rva > len(mapped) - width:
                    raise PEFormatError("PE relocation выходит за пределы образа.")
                old = int.from_bytes(mapped[target_rva:target_rva + width], "little")
                value = (old + delta) & ((1 << (width * 8)) - 1)
                mapped[target_rva:target_rva + width] = value.to_bytes(width, "little", signed=False)
            cursor += block_size


class GuestProcessManager:
    """Tracks prepared guest processes. Scheduling remains disabled until a CPU exists."""

    def __init__(self):
        self._next_pid = 100
        self._processes: dict[int, GuestProcess] = {}

    def prepare_process(self, prepared: PreparedImage) -> GuestProcess:
        process = GuestProcess(self._next_pid, prepared.image.filename, prepared.image.architecture,
                               ProcessState.PREPARED, prepared,
                               "Образ PE подготовлен; экспериментальное CPU-подмножество пока не связано с PE startup и Win32 runtime.")
        self._next_pid += 1
        self._processes[process.process_id] = process
        return process

    def get(self, process_id: int) -> GuestProcess | None:
        return self._processes.get(int(process_id))

    def list_processes(self) -> tuple[GuestProcess, ...]:
        return tuple(self._processes.values())

    def start(self, process_id: int) -> GuestProcess:
        process = self.get(process_id)
        if process is None:
            raise KeyError(process_id)
        process.state = ProcessState.BLOCKED
        process.reason = "Запуск запрещён: полный CPU backend, PE process startup и Win32 subsystem ещё не готовы."
        return process


class Win32ApiResolver:
    """Resolves imported API names to a manifest status, never to host functions."""

    def resolve(self, module: str, symbol: str | None, ordinal: int | None = None) -> str:
        key = module.casefold()
        known = WIN32_API_INVENTORY.get(key)
        if known is None:
            return "unknown-module"
        if ordinal is not None:
            return "known-module-ordinal-unmapped"
        if symbol is None:
            return "invalid-import"
        if symbol in known:
            return "planned-not-implemented"
        return "unknown-api"


@dataclass(frozen=True)
class CompatibilityReport:
    image: PEImage
    known_modules: tuple[str, ...]
    unknown_modules: tuple[str, ...]
    planned_apis: tuple[str, ...]
    unknown_apis: tuple[str, ...]
    blockers: tuple[str, ...]
    execution_ready: bool = False
    execution_mode: str = "disabled"


@dataclass(frozen=True)
class GuestExecutionResult:
    filename: str
    reason: str
    instructions: int
    rip: int
    exit_code: int | None
    message: str = ""


class CompatibilityEngine:
    """High-level analyzer and safe image preparation entry point."""

    def __init__(self):
        self.loader = PELoader()
        self.processes = GuestProcessManager()
        self.api_resolver = Win32ApiResolver()

    @staticmethod
    def restricted_execution_blockers(image: PEImage) -> tuple[str, ...]:
        """Return blockers for the tiny no-import x86-64 console execution profile.

        This is NOT a general Windows compatibility layer. It only permits a
        PE image with no external imports and a console entry point, then runs
        it using the isolated interpreter's currently implemented instruction
        subset. No host syscalls, libraries, files, or network APIs are exposed.
        """
        blockers: list[str] = []
        if image.machine != IMAGE_FILE_MACHINE_AMD64 or image.optional_magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC:
            blockers.append("Ограниченный запуск пока поддерживает только PE32+ x86-64.")
        if image.is_dll:
            blockers.append("DLL нельзя запускать как самостоятельную программу.")
        if image.subsystem != IMAGE_SUBSYSTEM_WINDOWS_CUI:
            blockers.append("Пока поддерживаются только консольные EXE; графические окна Win32 ещё не реализованы.")
        if image.entry_point_rva == 0:
            blockers.append("У EXE отсутствует точка входа.")
        if image.imports:
            blockers.append(f"У EXE есть {len(image.imports)} импортов DLL/API; Win32 runtime ещё не подключён.")
        if image.has_tls:
            blockers.append("TLS callbacks ещё не поддерживаются.")
        if image.has_delay_imports:
            blockers.append("Delay imports ещё не поддерживаются.")
        if image.has_clr_header:
            blockers.append("Для .NET-программ требуется CLR runtime.")
        if image.has_exception_table:
            blockers.append("Таблица x64 exception/unwind пока не поддерживается.")
        if image.image_size > 32 * 1024 * 1024:
            blockers.append("Размер образа превышает лимит экспериментального запуска 32 МБ.")
        if not any(section.executable and section.virtual_address <= image.entry_point_rva <
                   section.virtual_address + max(section.virtual_size, section.raw_size)
                   for section in image.sections):
            blockers.append("Точка входа не находится в исполняемой секции.")
        # The current CPU subset deliberately supports register-only operations.
        blockers.append("Поддерживается только небольшое подмножество x86-64 инструкций; неподдерживаемая инструкция остановит программу.")
        return tuple(blockers)

    def analyze(self, data: bytes, filename: str = "program.exe") -> CompatibilityReport:
        image = PEParser(data, filename).parse()
        known_modules = tuple(module for module in image.imported_modules if module.casefold() in WIN32_API_INVENTORY)
        unknown_modules = tuple(module for module in image.imported_modules if module.casefold() not in WIN32_API_INVENTORY)
        planned: list[str] = []
        unknown: list[str] = []
        for item in image.imports:
            state = self.api_resolver.resolve(item.module, item.name, item.ordinal)
            label = f"{item.module.casefold()}!{item.name if item.name is not None else f'#{item.ordinal}'}"
            if state == "planned-not-implemented":
                planned.append(label)
            else:
                unknown.append(label)
        blockers: list[str] = []
        if image.machine not in {IMAGE_FILE_MACHINE_I386, IMAGE_FILE_MACHINE_AMD64}:
            blockers.append(f"Архитектура {image.architecture} пока не входит в целевой набор x86/x86-64.")
        if image.has_clr_header:
            blockers.append("Обнаружен CLR header: для .NET нужен отдельный CLR runtime.")
        if image.has_tls:
            blockers.append("Обнаружена TLS directory: TLS callbacks пока не реализованы.")
        if image.has_delay_imports:
            blockers.append("Обнаружены delay imports: отложенная загрузка DLL пока не реализована.")
        if unknown_modules:
            blockers.append("Есть DLL вне текущего каталога совместимости.")
        if unknown:
            blockers.append("Есть импортируемые функции, отсутствующие в каталоге API.")
        restricted = self.restricted_execution_blockers(image)
        # The last item is a capability note, not a structural blocker.
        structural = tuple(item for item in restricted if not item.startswith("Поддерживается только"))
        execution_ready = not structural
        if execution_ready:
            blockers.append("Доступен только ограниченный гостевой запуск без DLL/API; это не общая совместимость Windows.")
            blockers.append("Неподдерживаемые инструкции, обращения к памяти, системные вызовы и превышение бюджета остановят выполнение внутри гостевого интерпретатора.")
        else:
            blockers.extend(structural)
        return CompatibilityReport(
            image, known_modules, unknown_modules, tuple(planned), tuple(unknown), tuple(blockers),
            execution_ready, "restricted-x86-64" if execution_ready else "analysis-only"
        )

    def prepare(self, data: bytes, filename: str = "program.exe") -> GuestProcess:
        prepared = self.loader.prepare(data, filename)
        return self.processes.prepare_process(prepared)

    def run_restricted(self, data: bytes, filename: str = "program.exe", *,
                       max_instructions: int = 100_000) -> GuestExecutionResult:
        """Run only a no-import x64 console PE in the isolated subset interpreter.

        This path never invokes the host shell, CreateProcess, LoadLibrary,
        Win32 APIs, or host syscalls. Unsupported opcodes/traps terminate the
        guest run. The instruction budget prevents an infinite loop.
        """
        report = self.analyze(data, filename)
        if not report.execution_ready:
            raise UnsupportedImageError("Этот EXE пока нельзя запустить в ограниченном режиме: " + " ".join(report.blockers))
        prepared = self.loader.prepare(data, filename)
        image = prepared.image
        memory = GuestAddressSpace(max_bytes=64 * 1024 * 1024)

        def align(value: int) -> int:
            return (value + PAGE_SIZE - 1) & ~(PAGE_SIZE - 1)

        # Map headers read-only. PE images use page-aligned section RVAs.
        header_size = align(max(PAGE_SIZE, image.headers_size))
        memory.map(prepared.load_base, header_size, permissions="r--",
                   initial=bytes(prepared.mapped_image[:header_size]), label="PE headers")
        for section in image.sections:
            raw_size = max(section.virtual_size, section.raw_size)
            if raw_size <= 0:
                continue
            if section.virtual_address % PAGE_SIZE:
                raise UnsupportedImageError(f"Секция {section.name} не выровнена по странице.")
            region_size = align(raw_size)
            begin = section.virtual_address
            end = min(len(prepared.mapped_image), begin + region_size)
            initial = bytes(prepared.mapped_image[begin:end])
            permissions = self.loader._permissions(section)
            memory.map(prepared.load_base + begin, region_size, permissions=permissions,
                       initial=initial, label=f"PE section {section.name}")

        stack_base = 0x00007FFF00000000
        stack_size = 0x10000
        memory.map(stack_base, stack_size, permissions="rw-", label="guest stack")
        return_sentinel = 0xFFFFFFFFFFFFFFF0
        stack_pointer = stack_base + stack_size - 8
        memory.write_u64(stack_pointer, return_sentinel)
        cpu = X86_64Cpu(memory, entry_point=prepared.entry_point, stack_pointer=stack_pointer,
                        return_sentinel=return_sentinel)
        result = cpu.run(max_instructions=max_instructions)
        exit_code = cpu.reg("rax") & 0xFFFFFFFF if result.reason == CpuStopReason.HALTED else None
        return GuestExecutionResult(filename, result.reason.value, result.instructions, result.rip,
                                    exit_code, result.message)

    def request_start(self, process_id: int) -> GuestProcess:
        # General process scheduling stays blocked; the restricted runner is a
        # separate explicit capability for the tiny no-import PE profile only.
        return self.processes.start(process_id)
