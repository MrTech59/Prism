import io
from pathlib import Path

MAX_EXTRACT_CHARS = 50_000

TEXT_MIMES = {
    "text/plain", "text/markdown", "text/csv", "text/html", "text/xml",
    "application/json", "application/xml", "application/javascript",
    "application/x-yaml", "application/yaml", "application/toml",
}
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".csv", ".json", ".py", ".js", ".ts",
    ".tsx", ".jsx", ".html", ".htm", ".css", ".xml", ".yaml", ".yml",
    ".log", ".env", ".ini", ".cfg", ".sh", ".sql",
}
PDF_MIMES = {"application/pdf"}


def is_pdf(mime: str | None, filename: str | None) -> bool:
    return (mime or "").lower() == "application/pdf" or Path(filename or "").suffix.lower() == ".pdf"


def is_text(mime: str | None, filename: str | None) -> bool:
    mime = (mime or "").lower()
    ext = Path(filename or "").suffix.lower()
    return mime in TEXT_MIMES or mime.startswith("text/") or ext in TEXT_EXTS


def is_document(mime: str | None, filename: str | None) -> bool:
    return is_pdf(mime, filename) or is_text(mime, filename)


def extract_text(data: bytes, mime: str | None, filename: str | None) -> str | None:
    """Extract plain text from a document. Returns None if nothing extractable."""
    if is_pdf(mime, filename):
        return _extract_pdf(data)
    if is_text(mime, filename):
        text = data.decode("utf-8", errors="replace")
        return text[:MAX_EXTRACT_CHARS] if text.strip() else None
    return None


def _extract_pdf(data: bytes) -> str | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return "[PDF support unavailable: pypdf not installed]"
    try:
        reader = PdfReader(io.BytesIO(data))
        parts = []
        total = 0
        for i, page in enumerate(reader.pages):
            if total >= MAX_EXTRACT_CHARS:
                parts.append(f"\n[... truncated after page {i} ...]")
                break
            text = page.extract_text() or ""
            parts.append(f"--- Page {i + 1} ---\n{text}")
            total += len(text)
        result = "\n".join(parts).strip()
        return result[: MAX_EXTRACT_CHARS * 2] if result else "[PDF contains no extractable text — likely a scanned document]"
    except Exception as exc:
        return f"[Failed to extract PDF text: {exc}]"
