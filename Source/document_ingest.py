from __future__ import annotations

import hashlib
import html
import json
import posixpath
import re
import stat
import unicodedata
from urllib.parse import unquote
import zipfile
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Callable
from xml.etree import ElementTree as ET

MAX_DOCUMENT_BYTES = 512 * 1024 * 1024
MAX_EPUB_ENTRIES = 20_000
MAX_EPUB_TOTAL_BYTES = 512 * 1024 * 1024
MAX_EPUB_ITEM_BYTES = 64 * 1024 * 1024
MAX_PDF_PAGES = 100_000
MAX_EXTRACTED_CHARS = 50_000_000


def pdf_parser_available() -> bool:
    """Return whether a supported local PDF text extractor is installed."""
    return pdf_parser_name() is not None


def pdf_parser_name() -> str | None:
    try:
        import fitz
        if callable(getattr(fitz, "open", None)):
            return "PyMuPDF"
    except Exception:
        pass
    try:
        import pypdf  # noqa: F401
        return "pypdf"
    except Exception:
        return None


@dataclass(frozen=True)
class DocumentResult:
    source: str
    output: str
    format: str
    title: str
    author: str
    units: int
    extracted_chars: int
    sha256: str
    parser: str
    cached: bool = False


class _XHTMLTextExtractor(HTMLParser):
    """Small standard-library XHTML reader that keeps headings, paragraphs and code."""

    BLOCK_TAGS = {
        "address", "article", "blockquote", "div", "dl", "dt", "dd", "figcaption",
        "figure", "h1", "h2", "h3", "h4", "h5", "h6", "li", "main", "ol",
        "p", "pre", "section", "table", "tr", "ul",
    }
    SKIP_TAGS = {"script", "style", "svg", "noscript", "iframe", "object", "nav"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.pre_depth = 0

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "pre":
            if self.pre_depth == 0:
                self._newline()
                self.parts.append("```text\n")
            self.pre_depth += 1
        elif tag in self.BLOCK_TAGS or tag in {"br", "hr"}:
            self._newline()
        if tag == "br":
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag == "pre" and self.pre_depth:
            self.pre_depth -= 1
            if self.pre_depth == 0:
                self.parts.append("\n```\n")
        elif tag in self.BLOCK_TAGS:
            self._newline()

    def handle_data(self, data: str) -> None:
        if self.skip_depth or not data:
            return
        if self.pre_depth:
            self.parts.append(data.replace("\r\n", "\n").replace("\r", "\n"))
        else:
            cleaned = re.sub(r"\s+", " ", data)
            if cleaned:
                self.parts.append(cleaned)

    def get_text(self) -> str:
        raw = "".join(self.parts)
        compact: list[str] = []
        blank = False
        in_code = False
        for raw_line in raw.splitlines():
            marker = raw_line.strip()
            if marker == "```text":
                if compact and compact[-1] != "":
                    compact.append("")
                compact.append("```")
                in_code = True
                blank = False
                continue
            if marker == "```" and in_code:
                compact.append("```")
                in_code = False
                blank = False
                continue
            line = raw_line.rstrip() if in_code else re.sub(r"[ \t\f\v]+", " ", raw_line).strip()
            if in_code:
                compact.append(line)
                continue
            if not line:
                if compact and not blank:
                    compact.append("")
                blank = True
            else:
                compact.append(line)
                blank = False
        return "\n".join(compact).strip()


def _normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    value = value.replace("\x00", "")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\u00a0", " ").replace("\u200b", "")
    value = "\n".join(line.rstrip() for line in value.split("\n"))
    value = re.sub(r"\n{4,}", "\n\n\n", value)
    return value.strip()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_epub_name(name: str) -> str:
    normalized = name.replace("\\", "/")
    member = PurePosixPath(normalized)
    if member.is_absolute() or not member.parts or ".." in member.parts or any(":" in part for part in member.parts):
        raise ValueError(f"EPUB содержит небезопасный путь: {name}")
    return posixpath.normpath(normalized)


def _check_epub_archive(archive: zipfile.ZipFile) -> None:
    infos = archive.infolist()
    if len(infos) > MAX_EPUB_ENTRIES:
        raise ValueError(f"В EPUB слишком много элементов: {len(infos)}")
    total = 0
    for info in infos:
        _safe_epub_name(info.filename)
        if info.file_size > MAX_EPUB_ITEM_BYTES:
            raise ValueError(f"Элемент EPUB превышает лимит 256 МБ: {info.filename}")
        total += info.file_size
        if total > MAX_EPUB_TOTAL_BYTES:
            raise ValueError("Распакованный размер EPUB превышает лимит 1 ГБ")
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ValueError(f"EPUB содержит символическую ссылку: {info.filename}")


def _xml_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return " ".join(part.strip() for part in element.itertext() if part and part.strip())


def _extract_epub(path: Path) -> tuple[str, str, int, str]:
    with zipfile.ZipFile(path, "r") as archive:
        _check_epub_archive(archive)
        names = { _safe_epub_name(info.filename): info for info in archive.infolist() if not info.is_dir() }
        container_name = "META-INF/container.xml"
        if container_name not in names:
            raise ValueError("В EPUB отсутствует META-INF/container.xml")
        try:
            container = ET.fromstring(archive.read(container_name))
        except ET.ParseError as exc:
            raise ValueError(f"Повреждён container.xml в EPUB: {exc}") from exc
        rootfile = next((node for node in container.iter() if node.tag.rsplit("}", 1)[-1] == "rootfile"), None)
        opf_name = (rootfile.attrib.get("full-path", "") if rootfile is not None else "").strip()
        opf_name = _safe_epub_name(opf_name)
        if opf_name not in names:
            raise ValueError("В EPUB не найден основной OPF-файл книги")
        try:
            package = ET.fromstring(archive.read(opf_name))
        except ET.ParseError as exc:
            raise ValueError(f"Повреждён OPF-файл EPUB: {exc}") from exc

        metadata = next((node for node in package.iter() if node.tag.rsplit("}", 1)[-1] == "metadata"), None)
        title = author = ""
        if metadata is not None:
            for node in metadata.iter():
                local = node.tag.rsplit("}", 1)[-1].lower()
                if local == "title" and not title:
                    title = _xml_text(node)
                elif local == "creator" and not author:
                    author = _xml_text(node)

        manifest_node = next((node for node in package.iter() if node.tag.rsplit("}", 1)[-1] == "manifest"), None)
        spine_node = next((node for node in package.iter() if node.tag.rsplit("}", 1)[-1] == "spine"), None)
        manifest: dict[str, tuple[str, str]] = {}
        if manifest_node is not None:
            for item in manifest_node:
                if item.tag.rsplit("}", 1)[-1] != "item":
                    continue
                item_id = item.attrib.get("id", "")
                href = item.attrib.get("href", "")
                media = item.attrib.get("media-type", "").lower()
                if item_id and href:
                    href_path = unquote(href.split("#", 1)[0].split("?", 1)[0])
                    resolved = _safe_epub_name(posixpath.join(posixpath.dirname(opf_name), href_path))
                    manifest[item_id] = (resolved, media)

        spine: list[str] = []
        if spine_node is not None:
            for ref in spine_node:
                if ref.tag.rsplit("}", 1)[-1] != "itemref":
                    continue
                item_id = ref.attrib.get("idref", "")
                if item_id in manifest:
                    href, media = manifest[item_id]
                    if media in ("application/xhtml+xml", "text/html") or Path(href).suffix.lower() in (".xhtml", ".html", ".htm"):
                        if href not in spine:
                            spine.append(href)
        if not spine:
            spine = sorted(
                href for href, media in manifest.values()
                if media in ("application/xhtml+xml", "text/html") or Path(href).suffix.lower() in (".xhtml", ".html", ".htm")
            )
        if not spine:
            raise ValueError("В EPUB не найдены главы XHTML/HTML")

        output: list[str] = []
        processed = 0
        extracted_chars = 0
        for index, chapter in enumerate(spine, 1):
            if chapter not in names:
                continue
            payload = archive.read(chapter)
            try:
                markup = payload.decode("utf-8-sig")
            except UnicodeDecodeError:
                markup = payload.decode("utf-8", errors="replace")
            parser = _XHTMLTextExtractor()
            try:
                parser.feed(markup)
                parser.close()
            except Exception as exc:
                raise ValueError(f"Не удалось разобрать главу EPUB {chapter}: {exc}") from exc
            text = _normalize_text(parser.get_text())
            if text:
                extracted_chars += len(text)
                if extracted_chars > MAX_EXTRACTED_CHARS:
                    raise ValueError("Извлечённый текст EPUB превышает лимит 50 млн символов")
                chapter_title = Path(chapter).stem.replace("_", " ")
                output.append(f"\n## Глава {index}: {chapter_title}\n\n{text}\n")
                processed += 1

        combined = _normalize_text("\n".join(output))
        if len(combined) < 80:
            raise ValueError("В EPUB извлечено слишком мало текста. Проверьте структуру книги или формат EPUB.")
        if len(combined) > MAX_EXTRACTED_CHARS:
            raise ValueError("Извлечённый текст EPUB превышает допустимый размер")
        return combined, title or path.stem, processed, author


def _extract_pdf(path: Path) -> tuple[str, str, int, str]:
    parser_name = pdf_parser_name()
    if parser_name is None:
        raise RuntimeError("Для PDF нужен PyMuPDF или pypdf. Открой «Компоненты» и установи поддержку PDF.")
    pieces: list[str] = []
    nonempty_pages = 0
    page_count = 0
    extracted_chars = 0
    if parser_name == "PyMuPDF":
        import fitz
        document = fitz.open(str(path))
        try:
            if document.is_encrypted and not document.authenticate(""):
                raise ValueError("PDF зашифрован паролем и не может быть обработан")
            page_count = len(document)
            if page_count > MAX_PDF_PAGES:
                raise ValueError(f"В PDF слишком много страниц: {page_count}")
            metadata = document.metadata or {}
            title = str(metadata.get("title") or path.stem).strip()
            author = str(metadata.get("author") or "").strip()
            for index, page in enumerate(document, 1):
                text = _normalize_text(page.get_text("text", sort=True))
                if text:
                    extracted_chars += len(text)
                    if extracted_chars > MAX_EXTRACTED_CHARS:
                        raise ValueError("Извлечённый текст PDF превышает лимит 50 млн символов")
                    pieces.append(f"\n## Страница {index}\n\n{text}\n")
                    nonempty_pages += 1
        finally:
            document.close()
    else:
        from pypdf import PdfReader
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted:
            try:
                if reader.decrypt("") == 0:
                    raise ValueError("PDF зашифрован паролем и не может быть обработан")
            except Exception as exc:
                raise ValueError("PDF зашифрован паролем и не может быть обработан") from exc
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            raise ValueError(f"В PDF слишком много страниц: {page_count}")
        metadata = reader.metadata
        title = str(getattr(metadata, "title", None) or path.stem).strip()
        author = str(getattr(metadata, "author", None) or "").strip()
        for index, page in enumerate(reader.pages, 1):
            text = _normalize_text(page.extract_text() or "")
            if text:
                extracted_chars += len(text)
                if extracted_chars > MAX_EXTRACTED_CHARS:
                    raise ValueError("Извлечённый текст PDF превышает лимит 50 млн символов")
                pieces.append(f"\n## Страница {index}\n\n{text}\n")
                nonempty_pages += 1
    combined = _normalize_text("\n".join(pieces))
    if nonempty_pages == 0 or len(combined) < 20:
        raise ValueError("В PDF не найден извлекаемый текст. Возможно, это скан; OCR пока не поддерживается.")
    if len(combined) > MAX_EXTRACTED_CHARS:
        raise ValueError("Извлечённый текст PDF превышает допустимый размер")
    return combined, title or path.stem, page_count, author


def extract_document(path: str | Path, output_dir: str | Path) -> DocumentResult:
    source = Path(path).expanduser().resolve()
    if not source.is_file() or source.is_symlink():
        raise FileNotFoundError(f"Документ не найден или является символической ссылкой: {source}")
    if source.stat().st_size > MAX_DOCUMENT_BYTES:
        raise ValueError(f"Файл {source.name} превышает лимит 512 МБ")
    suffix = source.suffix.lower()
    if suffix not in (".pdf", ".epub"):
        raise ValueError(f"Неизвестный формат документа: {source.suffix}")
    digest = _sha256_file(source)
    output_root = Path(output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r"[^\w.-]+", "_", source.stem, flags=re.UNICODE).strip("._") or "document"
    output = output_root / f"{safe_stem}_{digest[:16]}.txt"
    metadata_path = output.with_suffix(".json")
    if output.is_file() and metadata_path.is_file():
        try:
            cached_meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            if cached_meta.get("source_sha256") == digest and output.stat().st_size > 0:
                return DocumentResult(
                    source=str(source), output=str(output), format=suffix[1:].upper(),
                    title=str(cached_meta.get("title", source.stem)), author=str(cached_meta.get("author", "")),
                    units=int(cached_meta.get("units", 0)), extracted_chars=int(cached_meta.get("extracted_chars", 0)),
                    sha256=digest, parser=str(cached_meta.get("parser", "cache")), cached=True,
                )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    if suffix == ".pdf":
        text, title, units, author = _extract_pdf(source)
        parser = pdf_parser_name() or "unknown"
    else:
        text, title, units, author = _extract_epub(source)
        parser = "Python standard library"
    header = (
        f"# Источник: {source.name}\n"
        f"# Название: {title}\n"
        f"# Автор: {author or 'не указан'}\n"
        f"# Формат: {suffix[1:].upper()}\n"
        f"# SHA-256 исходного файла: {digest}\n\n"
    )
    complete = header + text + "\n"
    if len(complete) > MAX_EXTRACTED_CHARS:
        raise ValueError("Подготовленный текст превышает допустимый размер")
    temporary = output.with_suffix(".txt.tmp")
    temporary.write_text(complete, encoding="utf-8", newline="\n")
    temporary.replace(output)
    metadata = {
        "source": str(source), "source_sha256": digest, "format": suffix[1:].upper(),
        "title": title, "author": author, "units": units, "extracted_chars": len(text),
        "parser": parser, "output": str(output),
    }
    temporary_meta = metadata_path.with_suffix(".json.tmp")
    temporary_meta.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary_meta.replace(metadata_path)
    return DocumentResult(
        source=str(source), output=str(output), format=suffix[1:].upper(), title=title,
        author=author, units=units, extracted_chars=len(text), sha256=digest, parser=parser, cached=False,
    )


def prepare_training_sources(
    sources: list[str | Path],
    output_dir: str | Path,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[Path], list[DocumentResult]]:
    """Convert PDF/EPUB books to provenance-preserving UTF-8 text files for pretraining."""
    prepared: list[Path] = []
    results: list[DocumentResult] = []
    for index, raw in enumerate(sources, 1):
        path = Path(raw).expanduser().resolve()
        if path.suffix.lower() not in (".pdf", ".epub"):
            prepared.append(path)
            continue
        if progress:
            progress(f"Извлечение {path.name} ({index}/{len(sources)})…")
        result = extract_document(path, output_dir)
        results.append(result)
        prepared.append(Path(result.output))
        if progress:
            progress(
                f"Готово: {path.name} · разделов/страниц: {result.units} · "
                f"символов: {result.extracted_chars:,}" + (" · использован кэш" if result.cached else "")
            )
    return prepared, results
