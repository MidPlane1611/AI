from __future__ import annotations

"""Page-based guest address space for Project AI OS.

This is an in-process model used by the experimental guest CPU backend. It does
not allocate host virtual addresses and never exposes pointers to host APIs.
"""

from dataclasses import dataclass

PAGE_SIZE = 4096
MAX_GUEST_MEMORY = 16 * 1024 * 1024 * 1024


class GuestMemoryError(RuntimeError):
    pass


@dataclass
class GuestPage:
    data: bytearray
    permissions: str
    label: str


class GuestAddressSpace:
    def __init__(self, *, page_size: int = PAGE_SIZE, max_bytes: int = MAX_GUEST_MEMORY):
        if page_size <= 0 or page_size & (page_size - 1):
            raise ValueError("Page size must be a positive power of two.")
        self.page_size = page_size
        self.max_bytes = max_bytes
        self._pages: dict[int, GuestPage] = {}

    @property
    def mapped_bytes(self) -> int:
        return len(self._pages) * self.page_size

    @property
    def mapped_pages(self) -> int:
        return len(self._pages)

    @staticmethod
    def _validate_permissions(permissions: str) -> str:
        if not isinstance(permissions, str) or any(c not in "rwx-" for c in permissions):
            raise ValueError("Permissions must contain only r, w, x or -.")
        return "".join(c if c in permissions else "-" for c in "rwx")

    def map(self, address: int, size: int, *, permissions: str = "rw-", initial: bytes = b"", label: str = "region") -> None:
        if address < 0 or size <= 0 or address % self.page_size or size % self.page_size:
            raise GuestMemoryError("Guest mapping address and size must be page-aligned and size positive.")
        if len(initial) > size:
            raise GuestMemoryError("Initial data exceeds guest mapping size.")
        start_page = address // self.page_size
        page_count = size // self.page_size
        if self.mapped_bytes + size > self.max_bytes:
            raise GuestMemoryError("Guest address-space memory limit exceeded.")
        if any(start_page + i in self._pages for i in range(page_count)):
            raise GuestMemoryError("Guest mapping overlaps an existing region.")
        perms = self._validate_permissions(permissions)
        for i in range(page_count):
            chunk = initial[i * self.page_size:(i + 1) * self.page_size]
            page_data = bytearray(self.page_size)
            if chunk:
                page_data[:len(chunk)] = chunk
            self._pages[start_page + i] = GuestPage(page_data, perms, label)

    def unmap(self, address: int, size: int) -> None:
        self._require_aligned(address, size)
        start_page = address // self.page_size
        page_count = size // self.page_size
        if any(start_page + i not in self._pages for i in range(page_count)):
            raise GuestMemoryError("Cannot unmap an unmapped guest page.")
        for i in range(page_count):
            del self._pages[start_page + i]

    def protect(self, address: int, size: int, permissions: str) -> None:
        self._require_aligned(address, size)
        start_page = address // self.page_size
        page_count = size // self.page_size
        pages = [self._pages.get(start_page + i) for i in range(page_count)]
        if any(page is None for page in pages):
            raise GuestMemoryError("Cannot protect an unmapped guest page.")
        perms = self._validate_permissions(permissions)
        for page in pages:
            page.permissions = perms

    def read(self, address: int, size: int, *, execute: bool = False) -> bytes:
        return self._transfer(address, size, None, required="x" if execute else "r")

    def write(self, address: int, data: bytes | bytearray | memoryview) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("Guest writes require bytes-like data.")
        self._transfer(address, len(data), bytes(data), required="w")

    def read_u64(self, address: int) -> int:
        return int.from_bytes(self.read(address, 8), "little")

    def write_u64(self, address: int, value: int) -> None:
        self.write(address, (value & 0xFFFFFFFFFFFFFFFF).to_bytes(8, "little"))

    def _transfer(self, address: int, size: int, payload: bytes | None, *, required: str):
        if address < 0 or size < 0:
            raise GuestMemoryError("Negative guest address or size.")
        if size == 0:
            return b"" if payload is None else None
        result = bytearray() if payload is None else None
        offset = 0
        while offset < size:
            current = address + offset
            page_number, in_page = divmod(current, self.page_size)
            page = self._pages.get(page_number)
            if page is None:
                raise GuestMemoryError(f"Guest page 0x{page_number * self.page_size:X} is not mapped.")
            if required not in page.permissions:
                raise GuestMemoryError(f"Guest page 0x{page_number * self.page_size:X} denies {required} access.")
            count = min(size - offset, self.page_size - in_page)
            if payload is None:
                result.extend(page.data[in_page:in_page + count])
            else:
                page.data[in_page:in_page + count] = payload[offset:offset + count]
            offset += count
        return bytes(result) if result is not None else None

    def _require_aligned(self, address: int, size: int) -> None:
        if address < 0 or size <= 0 or address % self.page_size or size % self.page_size:
            raise GuestMemoryError("Address and size must be page-aligned and size positive.")
