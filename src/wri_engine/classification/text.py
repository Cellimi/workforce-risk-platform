"""Getting the words out: from a column of the client's export, a Word file or a PDF.

The classifier reads what a discipline record says in words: the charge, a case note, a
decision letter. This module turns each of those into plain text, and turns plain text into
the normalized words the keyword rules and the trained model both read.

* **A column** of the client's export is already text.
* **A Word file** (.docx) is read from its document part, paragraph by paragraph, table
  cells included. Nothing in it is run.
* **A PDF** is read for the text it carries. A scanned letter carries none: it is not
  guessed at: it is reported, with the reason, and the record is coded from whatever
  other words it has, or as "Unclassified" if none (version 1 reads no images, as the
  owner's spec says).

What comes out is the client's material. It is read at intake, used to propose a code, and
never written to the database (CLAUDE.md rule 12).
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree

#: A letter is a few pages. Past these a file is not read, so a hostile file cannot fill
#: memory or take the server's time.
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 50
#: Fewer characters than this from a PDF means there is no text layer: it was scanned.
MIN_READABLE_CHARACTERS = 20

READABLE_SUFFIXES = (".docx", ".pdf", ".txt")

_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass(frozen=True)
class Extracted:
    """The text of one document, or why there is none."""

    name: str
    text: str
    readable: bool
    reason: str = ""


def extract(name: str, content: bytes) -> Extracted:
    """The text of a .docx, .pdf or .txt file. Never raises on a bad file: it says why."""
    suffix = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    if len(content) > MAX_DOCUMENT_BYTES:
        return Extracted(name, "", False, "the file is larger than a letter can be")
    try:
        if suffix == "docx":
            text = _docx_text(content)
        elif suffix == "pdf":
            text = _pdf_text(content)
            if len(text.strip()) < MIN_READABLE_CHARACTERS:
                return Extracted(
                    name,
                    "",
                    False,
                    "the PDF carries no text, so it is probably a scan",
                )
        elif suffix == "txt":
            text = content.decode("utf-8", errors="replace")
        else:
            return Extracted(name, "", False, f"a .{suffix} file is not read")
    except Exception as exc:  # a damaged file: say so, never stop the intake
        return Extracted(name, "", False, f"the file could not be read ({type(exc).__name__})")
    text = _tidy(text)
    if not text:
        return Extracted(name, "", False, "the file has no text")
    return Extracted(name, text, True)


def _tidy(text: str) -> str:
    lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _docx_text(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > MAX_DOCUMENT_BYTES:
            raise ValueError("document part too large")
        xml = archive.read(info)
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise ValueError("a Word document part does not declare entities")
    root = ElementTree.fromstring(xml)
    lines = []
    for paragraph in root.iter(f"{_WORD}p"):
        lines.append("".join(t.text or "" for t in paragraph.iter(f"{_WORD}t")))
    return "\n".join(lines)


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    pages = reader.pages[:MAX_PDF_PAGES]
    return "\n".join(page.extract_text() or "" for page in pages)


# ---------------------------------------------------------------------------
# normalized words
# ---------------------------------------------------------------------------
_EDGE = '.,;:!?()[]{}"“”‘’*'
_NOT_WORD = re.compile(r"[^a-z0-9'\- ]+")


def normalize(text: str, abbreviations: dict[str, str]) -> str:
    """Lowercase, abbreviations spelled out, punctuation dropped, one space between words.

    "EE was AWOL 2 hrs, supv could not reach" -> "employee was absent without leave 2 hours
    supervisor could not reach". The rules and the model read the same normalized words, so
    neither is favored by the clean-up.
    """
    words = []
    for token in text.lower().split():
        core = token.strip(_EDGE)
        words.append(abbreviations.get(core, core))
    flat = _NOT_WORD.sub(" ", " ".join(words))
    return " ".join(w.strip("'-") for w in flat.split() if w.strip("'-"))


def words(text: str, abbreviations: dict[str, str]) -> list[str]:
    return normalize(text, abbreviations).split()
