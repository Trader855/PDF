import base64
import binascii
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import fitz
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

if __package__:
    from . import text_groups
    from .native_text import selection_context, remove_outlined_words
    from .scan_digits import ScanPreservationError, prepare_digit_corrections, apply_digit_corrections
    from .native_text import (
        NativeEditError, target as native_target, glyphs as native_glyphs, check_redaction, cid_word_edit,
        drawing_content, outlined_words, remove_outlined_word,
    )
else:
    import text_groups
    from native_text import selection_context, remove_outlined_words
    from scan_digits import ScanPreservationError, prepare_digit_corrections, apply_digit_corrections
    from native_text import (
        NativeEditError, target as native_target, glyphs as native_glyphs, check_redaction, cid_word_edit,
        drawing_content, outlined_words, remove_outlined_word,
    )


app = FastAPI(title="Tomorrow Now PDF Editor Backend", docs_url=None, redoc_url=None, openapi_url=None)
OCR_INSPECTION_CACHE: Dict[Tuple[str, int, int, int], List[Dict[str, Any]]] = {}
API_TOKEN = ""
SESSION_DIRECTORY: Optional[Path] = None
SESSION_ID = ""
MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_PAGES = 1000
MAX_REQUEST_BYTES = 36 * 1024 * 1024
MAX_RENDER_PIXELS = 12_000_000

BUNDLED_FONT_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "liberation-sans",
        "family": "Liberation Sans",
        "aliases": (
            "Arial", "Arial MT", "Helvetica", "Helvetica Neue", "Aptos",
            "Franklin Gothic", "Franklin Gothic Book", "Univers", "Verdana",
        ),
        "files": {
            "regular": "liberation/LiberationSans-Regular.ttf",
            "bold": "liberation/LiberationSans-Bold.ttf",
            "italic": "liberation/LiberationSans-Italic.ttf",
            "bold_italic": "liberation/LiberationSans-BoldItalic.ttf",
        },
    },
    {
        "id": "liberation-serif",
        "family": "Liberation Serif",
        "aliases": ("Times", "Times New Roman", "Times Roman", "Georgia"),
        "files": {
            "regular": "liberation/LiberationSerif-Regular.ttf",
            "bold": "liberation/LiberationSerif-Bold.ttf",
            "italic": "liberation/LiberationSerif-Italic.ttf",
            "bold_italic": "liberation/LiberationSerif-BoldItalic.ttf",
        },
    },
    {
        "id": "liberation-mono",
        "family": "Liberation Mono",
        "aliases": ("Courier", "Courier New", "Menlo", "Monaco"),
        "files": {
            "regular": "liberation/LiberationMono-Regular.ttf",
            "bold": "liberation/LiberationMono-Bold.ttf",
            "italic": "liberation/LiberationMono-Italic.ttf",
            "bold_italic": "liberation/LiberationMono-BoldItalic.ttf",
        },
    },
    {
        "id": "carlito",
        "family": "Carlito",
        "aliases": ("Calibri",),
        "files": {
            "regular": "carlito/Carlito-Regular.ttf",
            "bold": "carlito/Carlito-Bold.ttf",
            "italic": "carlito/Carlito-Italic.ttf",
            "bold_italic": "carlito/Carlito-BoldItalic.ttf",
        },
    },
    {
        "id": "caladea",
        "family": "Caladea",
        "aliases": ("Cambria",),
        "files": {
            "regular": "caladea/Caladea-Regular.ttf",
            "bold": "caladea/Caladea-Bold.ttf",
            "italic": "caladea/Caladea-Italic.ttf",
            "bold_italic": "caladea/Caladea-BoldItalic.ttf",
        },
    },
]

FONT_STYLE_LABELS = {
    "regular": "",
    "bold": " Bold",
    "italic": " Italic",
    "bold_italic": " Bold Italic",
}


def local_scan_fonts() -> List[Dict[str, Any]]:
    """Font già installati: non vengono copiati o distribuiti con l'app."""
    if sys.platform == "darwin":
        directory = Path("/System/Library/Fonts/Supplemental")
        files = ("Comic Sans MS.ttf", "Comic Sans MS Bold.ttf")
    elif sys.platform == "win32":
        directory = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        files = ("comic.ttf", "comicbd.ttf")
    else:
        return []
    fonts = []
    for style, filename in zip(("regular", "bold"), files):
        path = directory / filename
        if path.is_file():
            fonts.append({
                "id": f"device-comic-sans-ms-{style}",
                "family": "Comic Sans MS",
                "style": style,
                "label": "Comic Sans MS" + FONT_STYLE_LABELS[style],
                "path": path,
            })
    return fonts


def local_font_match(name: str) -> Optional[Dict[str, Any]]:
    return next((font for font in local_scan_fonts() if normalize_font_name(font["label"]) == normalize_font_name(name)), None)

@app.middleware("http")
async def require_local_session_token(request: Request, call_next):
    """Solo il processo principale conosce il token, ricevuto attraverso stdin."""
    if not API_TOKEN:
        return JSONResponse(status_code=503, content={"detail": "Sessione locale non inizializzata"})
    authorization = request.headers.get("authorization", "")
    scheme, _, supplied_token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not secrets.compare_digest(supplied_token.encode("utf-8"), API_TOKEN.encode("utf-8")):
        return JSONResponse(status_code=401, content={"detail": "Sessione locale non autorizzata"})
    if request.method == "POST":
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_REQUEST_BYTES:
                return JSONResponse(status_code=413, content={"detail": "Richiesta troppo grande"})
        request._body = bytes(body)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return JSONResponse(status_code=400, content={"detail": "Richiesta JSON non valida"})
        if not isinstance(payload, dict) or payload.get("output_path") is not None:
            return JSONResponse(status_code=403, content={"detail": "Destinazione esterna non consentita"})
    return await call_next(request)


class InspectRequest(BaseModel):
    file_path: str
    page_num: int = 0


class SearchTextRequest(BaseModel):
    file_path: str
    query: str = Field(min_length=1, max_length=200)
    max_results: int = Field(default=2000, ge=1, le=5000)


class EditTextRequest(BaseModel):
    scope: Literal["fragment", "line", "paragraph"] = "fragment"
    file_path: str
    output_path: Optional[str] = None
    page_num: int = 0
    bbox: Tuple[float, float, float, float]
    origin: Tuple[float, float]
    new_text: str
    font: str = "Helvetica"
    font_resource: Optional[str] = None
    size: float = Field(default=11, gt=0, le=500)
    color: int = 0
    source: str = "native"
    background_color: int = 0xFFFFFF
    confirm_font_substitution: bool = False
    confirmed_substitute_font: Optional[str] = Field(default=None, max_length=256)
    preserve_scan_digits: bool = False
    original_text: str = Field(default="", max_length=2000)


class FindRepeatedTextRequest(BaseModel):
    file_path: str
    text: str = Field(min_length=1, max_length=2000)
    include_ocr: bool = False


class BatchTextChange(BaseModel):
    page_num: int = Field(ge=0)
    bbox: Tuple[float, float, float, float]
    origin: Tuple[float, float]
    font: str = "Helvetica"
    font_resource: Optional[str] = None
    size: float = Field(default=11, gt=0, le=500)
    color: int = 0
    source: str = "native"
    background_color: int = 0xFFFFFF
    confirm_font_substitution: bool = False
    confirmed_substitute_font: Optional[str] = Field(default=None, max_length=256)


class BatchEditTextRequest(BaseModel):
    file_path: str
    output_path: Optional[str] = None
    old_text: str = Field(min_length=1, max_length=2000)
    new_text: str = Field(max_length=2000)
    changes: List[BatchTextChange] = Field(min_length=1, max_length=500)


class AddTextRequest(BaseModel):
    file_path: str
    output_path: Optional[str] = None
    page_num: int = 0
    origin: Tuple[float, float]
    new_text: str
    font: str = "Helvetica"
    font_resource: Optional[str] = None
    size: float = Field(default=11, gt=0, le=500)
    color: int = 0


class PdfInfoRequest(BaseModel):
    file_path: str


class UnlockPdfRequest(BaseModel):
    file_path: str
    password: str
    output_path: Optional[str] = None


class ReorderPagesRequest(BaseModel):
    file_path: str
    order: List[int]
    output_path: Optional[str] = None


class InsertPdfRequest(BaseModel):
    file_path: str
    insert_file_path: str
    insert_at: int
    insert_password: Optional[str] = None
    output_path: Optional[str] = None


class AddImageRequest(BaseModel):
    file_path: str
    page_num: int = 0
    rect: Tuple[float, float, float, float]
    image_data: str
    output_path: Optional[str] = None


class PageOperationRequest(BaseModel):
    file_path: str
    page_num: int = 0
    action: str
    output_path: Optional[str] = None


class AnnotationRequest(BaseModel):
    file_path: str
    page_num: int = 0
    kind: str
    rect: Optional[Tuple[float, float, float, float]] = None
    points: List[Tuple[float, float]] = Field(default_factory=list)
    color: Tuple[float, float, float] = (1.0, 0.8, 0.0)
    opacity: float = Field(default=0.45, ge=0.05, le=1.0)
    width: float = Field(default=2.0, ge=0.5, le=30)
    output_path: Optional[str] = None


class FillFormsRequest(BaseModel):
    file_path: str
    values: Dict[str, Any]
    output_path: Optional[str] = None


class CreateFormFieldRequest(BaseModel):
    file_path: str
    page_num: int = 0
    field_type: str = "text"
    name: str
    label: Optional[str] = None
    rect: Tuple[float, float, float, float]
    choices: List[str] = Field(default_factory=list)
    output_path: Optional[str] = None


class CompressRequest(BaseModel):
    file_path: str
    quality: str = "balanced"
    output_path: Optional[str] = None


class OcrRequest(BaseModel):
    file_path: str
    page_nums: Optional[List[int]] = None
    force: bool = False
    output_path: Optional[str] = None


def normalize_font_name(name: str) -> str:
    """Normalizza nomi come ABCDEF+Helvetica-Bold per confrontare le risorse."""
    without_subset = re.sub(r"^[A-Z]{6}\+", "", name or "")
    return re.sub(r"[^a-z0-9]", "", without_subset.lower())


def bundled_fonts_directory() -> Path:
    configured = os.environ.get("TOMORROW_NOW_PDF_FONTS_DIR") or os.environ.get("MAC_PDF_EDITOR_FONTS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parent.parent / "assets" / "fonts"


def normalized_font_family(name: str) -> str:
    normalized = normalize_font_name(name)
    for token in (
        "bolditalic", "boldoblique", "semibolditalic", "semibold",
        "demibold", "extrabold", "ultrabold", "bold", "italic",
        "oblique", "regular", "roman", "book", "medium", "light",
        "thin", "mt", "ps",
    ):
        normalized = normalized.replace(token, "")
    return normalized


def requested_font_style(name: str) -> str:
    normalized = normalize_font_name(name)
    is_bold = any(token in normalized for token in ("bold", "semibold", "demibold", "demi"))
    is_italic = any(token in normalized for token in ("italic", "oblique"))
    if is_bold and is_italic:
        return "bold_italic"
    if is_bold:
        return "bold"
    if is_italic:
        return "italic"
    return "regular"


def bundled_font_match(name: str, default_family: Optional[str] = None) -> Optional[Dict[str, Any]]:
    wanted = normalized_font_family(name)
    best: Optional[Tuple[int, Dict[str, Any]]] = None

    for family in BUNDLED_FONT_CATALOG:
        candidates = (family["family"], *family["aliases"])
        for candidate in candidates:
            normalized_candidate = normalized_font_family(candidate)
            score = 0
            if wanted and wanted == normalized_candidate:
                score = 100
            elif wanted and len(wanted) >= 4 and (
                wanted in normalized_candidate or normalized_candidate in wanted
            ):
                score = 60
            if score and (best is None or score > best[0]):
                best = (score, family)

    if best is None and default_family:
        best = next(
            (
                (1, family)
                for family in BUNDLED_FONT_CATALOG
                if family["family"] == default_family
            ),
            None,
        )
    if best is None:
        return None

    family = best[1]
    style = requested_font_style(name)
    relative_file = family["files"].get(style) or family["files"]["regular"]
    font_path = bundled_fonts_directory() / relative_file
    if not font_path.is_file():
        return None
    return {
        "id": f"{family['id']}-{style.replace('_', '-')}",
        "family": family["family"],
        "style": style,
        "label": f"{family['family']}{FONT_STYLE_LABELS[style]}",
        "path": font_path,
    }


def register_bundled_font(
    page: fitz.Page,
    requested_name: str,
    default_family: Optional[str] = None,
    text: str = "",
) -> Optional[Tuple[str, str]]:
    selected = bundled_font_match(requested_name, default_family=default_family)
    if not selected:
        return None
    if text and not font_file_supports_text(selected["path"], text):
        return None
    resource_name = "MPF" + re.sub(r"[^A-Za-z0-9]", "", selected["id"])
    page.insert_font(fontname=resource_name, fontfile=str(selected["path"]))
    return resource_name, selected["label"]


def font_resource_is_insertable(font: Tuple[Any, ...]) -> bool:
    """Evita CMap CID/Identity-H che mostrano quadratini per i nuovi caratteri."""
    font_type = str(font[2] or "").casefold()
    encoding = str(font[5] or "").casefold()
    return font_type != "type0" and "identity" not in encoding


BASE14_FONT_NAMES = {
    "helvetica": "helv",
    "helveticabold": "hebo",
    "helveticaoblique": "heit",
    "helveticaboldoblique": "hebi",
    "timesroman": "tiro",
    "timesbold": "tibo",
    "timesitalic": "tiit",
    "timesbolditalic": "tibi",
    "courier": "cour",
    "courierbold": "cobo",
    "courieroblique": "coit",
    "courierboldoblique": "cobi",
}


def font_object_supports_text(font: fitz.Font, text: str) -> bool:
    """Rifiuta un font se anche un solo carattere visibile non ha un glifo."""
    return all(
        character.isspace() or font.has_glyph(ord(character)) != 0
        for character in text
    )


def font_file_supports_text(font_path: Path, text: str) -> bool:
    if not text:
        return True
    try:
        return font_object_supports_text(
            fitz.Font(fontbuffer=font_path.read_bytes()),
            text,
        )
    except Exception:
        return False


def base14_font_supports_text(font_name: str, text: str) -> bool:
    if not text:
        return True
    try:
        return font_object_supports_text(fitz.Font(fontname=font_name), text)
    except Exception:
        return False


def font_resource_supports_text(
    page: fitz.Page,
    font: Tuple[Any, ...],
    text: str,
) -> bool:
    """Controlla i glifi reali nel subset incorporato prima di riutilizzarlo."""
    if not font_resource_is_insertable(font):
        return False
    if not text:
        return True

    try:
        xref = int(font[0])
        if xref <= 0:
            return False
        extracted = page.parent.extract_font(xref)
        font_buffer = extracted[3]
        if font_buffer:
            checked_font = fitz.Font(fontbuffer=font_buffer)
        else:
            base14_name = BASE14_FONT_NAMES.get(normalize_font_name(font[3]))
            if not base14_name:
                return False
            checked_font = fitz.Font(fontname=base14_name)
        return font_object_supports_text(checked_font, text)
    except Exception:
        # Se la copertura non è dimostrabile, usa un font integrato completo.
        return False


def span_font_name_candidates(page: fitz.Page, span_name: str) -> set:
    """Exact and MuPDF-clipped names both compete; an exact hit is not proof."""
    wanted = normalize_font_name(span_name)
    names = {str(font[3]) for font in page.get_fonts(full=True)}
    candidates = {name for name in names if normalize_font_name(name) == wanted
                  or len(name.encode("utf-8")) > 31
                  and normalize_font_name(name.encode("utf-8")[:31].decode("utf-8", "ignore")) == wanted}
    return {re.sub(r"^[A-Z]{6}\+", "", name) for name in candidates}


def font_resource_for_span(
    page: fitz.Page,
    span_font: str,
    text: str = "",
) -> Optional[str]:
    if len(span_font_name_candidates(page, span_font)) > 1:
        return None
    wanted = normalize_font_name(span_font)
    candidates: List[Tuple[int, str]] = []

    for font in page.get_fonts(full=True):
        # xref, ext, type, basefont, resource-name, encoding, referencer
        base_font = normalize_font_name(font[3])
        resource_name = font[4]
        exact_match = bool(wanted and base_font == wanted)
        if not exact_match or not font_resource_supports_text(page, font, text):
            continue

        encoding = str(font[5] or "").casefold()
        font_type = str(font[2] or "").casefold()
        score = 100
        if "winansi" in encoding:
            score += 30
        if font_type in {"truetype", "type1"}:
            score += 20
        candidates.append((score, resource_name))

    return max(candidates, default=(0, None))[1]


def requested_font_resource(
    page: fitz.Page,
    resource_name: Optional[str],
    text: str = "",
    expected_name: Optional[str] = None,
) -> Optional[str]:
    if not resource_name or expected_name is not None and len(span_font_name_candidates(page, expected_name)) > 1:
        return None
    return next(
        (
            font[4]
            for font in page.get_fonts(full=True)
            if font[4] == resource_name
            and (expected_name is None or bool(normalize_font_name(expected_name))
                 and normalize_font_name(font[3]) == normalize_font_name(expected_name))
            and font_resource_supports_text(page, font, text)
        ),
        None,
    )


def resolve_text_font(
    page: fitz.Page,
    requested_name: str,
    requested_resource: Optional[str],
    text: str,
    allow_original_resource: bool = True,
    allow_font_substitution: bool = True,
) -> Tuple[str, str]:
    """Sceglie un font solo dopo aver verificato tutti i glifi richiesti."""
    if allow_original_resource:
        resource = requested_font_resource(page, requested_resource, text, expected_name=requested_name)
        if not resource:
            resource = font_resource_for_span(page, requested_name, text)
        if resource:
            actual_name = next(font[3] for font in page.get_fonts(full=True) if font[4] == resource)
            return resource, re.sub(r"^[A-Z]{6}\+", "", actual_name)

    local = local_font_match(requested_name)
    if local and font_file_supports_text(local["path"], text):
        resource = "MPF" + re.sub(r"[^A-Za-z0-9]", "", local["id"])
        page.insert_font(fontname=resource, fontfile=str(local["path"]))
        return resource, local["label"]

    bundled = register_bundled_font(
        page,
        requested_name,
        default_family="Liberation Sans" if allow_font_substitution else None,
        text=text,
    )
    if bundled:
        return bundled

    if allow_font_substitution and base14_font_supports_text("helv", text):
        return "helv", "Helvetica"

    raise HTTPException(
        status_code=422,
        detail=(
            "Nessun font disponibile contiene tutti i caratteri inseriti. "
            "Il testo originale non è stato modificato."
        ),
    )


def resolve_edit_text_font(page: fitz.Page, requested_name: str, requested_resource: Optional[str],
                           text: str, confirmed: bool, confirmed_font: Optional[str]) -> Tuple[str, str]:
    """Un font diverso richiede consenso sul nome effettivamente proposto."""
    resource, actual_name = resolve_text_font(page, requested_name, requested_resource, text)
    if normalize_font_name(actual_name) != normalize_font_name(requested_name):
        if not confirmed or normalize_font_name(confirmed_font or "") != normalize_font_name(actual_name):
            raise HTTPException(status_code=409, detail={
                "status": "font_substitution_required",
                "substitutions": [{"index": 0, "requested_font": requested_name, "proposed_font": actual_name}],
            })
    return resource, actual_name


def require_scan_font_choice(font: str, confirmed: bool, new_text: str) -> None:
    if not new_text:
        return
    if not confirmed:
        raise HTTPException(status_code=422, detail=(
            "Il testo originale è una scansione: il font non è incorporato nel PDF. "
            "Seleziona un carattere disponibile per riscriverlo; lo stile potrebbe differire. "
            "Il documento originale non è stato modificato."
        ))
    if not (local_font_match(font) or bundled_font_match(font)):
        raise HTTPException(status_code=422, detail="Seleziona un carattere disponibile nel catalogo prima di riscrivere la scansione.")


def fitted_scan_font_size(page: fitz.Page, resource: str, text: str, size: float, rect: fitz.Rect,
                          origin: Tuple[float, float], *, outlined: bool = False) -> float:
    """La dimensione OCR è una stima: non lasciare che la riga esca dall'area."""
    if len(text.splitlines()) > 1:
        raise HTTPException(status_code=422, detail="Modifica il testo senza aggiungere ritorni a capo.")
    if not page.rect.contains(fitz.Point(origin)):
        raise HTTPException(status_code=422, detail="La posizione del testo è fuori dalla pagina.")
    available_width = min(rect.width, page.rect.x1 - origin[0])
    font_info = next(font for font in page.get_fonts(full=True) if font[4] == resource)
    buffer = page.parent.extract_font(font_info[0])[3]
    font = fitz.Font(fontbuffer=buffer)
    width = font.text_length(text, fontsize=size)
    available_height = min(rect.height, page.rect.y1 - origin[1])
    fitted = min(size, available_height / max(.5, font.ascender - font.descender))
    if width > 0:
        fitted = min(fitted, size * available_width / width)
    if fitted < 5 or available_width <= 0:
        area = "della parola" if outlined else "della scansione"
        raise HTTPException(status_code=422, detail=f"Il nuovo testo non entra nel riquadro {area} a una dimensione leggibile. Accorcialo oppure usa il documento sorgente.")
    return fitted


def validate_document(file_path: str, page_num: int) -> Tuple[Path, fitz.Document]:
    path, document = open_pdf_path(file_path)

    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Il PDF è protetto da password")

    if page_num < 0 or page_num >= document.page_count:
        document.close()
        raise HTTPException(status_code=400, detail="Numero pagina non valido")

    return path, document


def upright_text_rotation(page: fitz.Page) -> int:
    """Compensa /Rotate affinché il testo inserito sia leggibile nel viewer."""
    return int(page.rotation) % 360


def temporary_output_path(source: Path) -> Path:
    original_stem = re.sub(
        r"(?:-modificato-[0-9a-f]{32})+$",
        "",
        source.stem,
        flags=re.IGNORECASE,
    )
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", original_stem).strip("-") or "documento"
    safe_stem = safe_stem[:96].rstrip("-._") or "documento"
    directory = SESSION_DIRECTORY or Path(tempfile.gettempdir())
    return directory / f"{safe_stem}-modificato-{uuid.uuid4().hex}.pdf"


def resolved_output_path(source: Path, requested: Optional[str]) -> Path:
    if SESSION_DIRECTORY is not None and requested is not None:
        raise HTTPException(status_code=403, detail="Destinazione esterna non consentita")
    output_path = Path(requested).expanduser().resolve() if requested else temporary_output_path(source)
    if output_path == source.resolve():
        raise HTTPException(status_code=403, detail="Il documento originale non può essere sovrascritto dal backend")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    return output_path


def atomic_save(document: fitz.Document, output_path: Path, **options) -> None:
    save_path = output_path.with_name(f".{output_path.stem}-{uuid.uuid4().hex}.tmp.pdf")
    try:
        document.save(save_path, garbage=4, deflate=True, **options)
        document.close()
        os.replace(save_path, output_path)
    finally:
        if not document.is_closed:
            document.close()
        save_path.unlink(missing_ok=True)


def open_pdf_path(file_path: str, not_found_message: str = "File PDF non trovato") -> Tuple[Path, fitz.Document]:
    path = Path(file_path).expanduser()
    if path.is_symlink() or path.suffix.casefold() != ".pdf":
        raise HTTPException(status_code=400, detail="Seleziona un PDF, non un collegamento")
    if not path.is_file():
        raise HTTPException(status_code=404, detail=not_found_message)
    path = path.resolve()
    if path.stat().st_size > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="Il PDF supera il limite di 100 MB")
    try:
        document = fitz.open(path)
    except Exception as error:
        raise HTTPException(status_code=400, detail="PDF non leggibile o danneggiato") from error
    if not document.is_pdf or (not document.needs_pass and document.page_count > MAX_PAGES):
        document.close()
        raise HTTPException(status_code=413, detail="Formato non PDF o documento oltre 1000 pagine")
    return path, document


def bounded_pixmap(page: fitz.Page):
    area = page.rect.width * page.rect.height
    if not math.isfinite(area) or area <= 0:
        raise HTTPException(status_code=422, detail="Dimensioni della pagina non valide")
    scale = min(2.0, math.sqrt(MAX_RENDER_PIXELS / area) * 0.99)
    if scale < 0.05:
        raise HTTPException(status_code=413, detail="Pagina troppo grande per l’OCR")
    return page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)


def decode_image_data(image_data: str) -> bytes:
    encoded = image_data.split(",", 1)[1] if image_data.startswith("data:") and "," in image_data else image_data
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as error:
        raise HTTPException(status_code=400, detail="Dati immagine non validi") from error
    if not raw:
        raise HTTPException(status_code=400, detail="L'immagine è vuota")
    if len(raw) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="L'immagine supera il limite di 25 MB")
    return raw


@app.get("/health")
def health():
    return {"status": "ok", "pymupdf": fitz.VersionBind, "session_id": SESSION_ID}


@app.get("/fonts")
def list_bundled_fonts():
    fonts: List[Dict[str, Any]] = []
    for family in BUNDLED_FONT_CATALOG:
        for style in ("regular", "bold", "italic", "bold_italic"):
            selected = bundled_font_match(
                f"{family['family']}{FONT_STYLE_LABELS[style]}"
            )
            if not selected:
                continue
            fonts.append(
                {
                    "id": selected["id"],
                    "family": selected["family"],
                    "style": selected["style"],
                    "label": selected["label"],
                    "aliases": list(family["aliases"]),
                    "source": "bundled",
                }
            )
    for font in local_scan_fonts():
        fonts.append({**{key: value for key, value in font.items() if key != "path"}, "aliases": [], "source": "device"})
    return {"fonts": fonts}


@app.get("/font-file/{font_id}")
def bundled_font_file(font_id: str):
    selected = next(
        (
            bundled_font_match(f"{family['family']}{FONT_STYLE_LABELS[style]}")
            for family in BUNDLED_FONT_CATALOG
            for style in ("regular", "bold", "italic", "bold_italic")
            if f"{family['id']}-{style.replace('_', '-')}" == font_id
        ),
        None,
    )
    if not selected:
        selected = next((font for font in local_scan_fonts() if font["id"] == font_id), None)
    if not selected:
        raise HTTPException(status_code=404, detail="Font non disponibile")
    return FileResponse(selected["path"], media_type="font/ttf", filename=selected["path"].name)


@app.post("/page-operation")
def page_operation(req: PageOperationRequest):
    source_path, document = validate_document(req.file_path, req.page_num)
    output_path = resolved_output_path(source_path, req.output_path)
    try:
        if req.action == "rotate":
            page = document[req.page_num]
            page.set_rotation((page.rotation + 90) % 360)
            next_page = req.page_num
        elif req.action == "delete":
            if document.page_count <= 1:
                raise HTTPException(status_code=400, detail="Non puoi eliminare l'unica pagina del documento")
            document.delete_page(req.page_num)
            next_page = min(req.page_num, document.page_count - 1)
        elif req.action == "duplicate":
            copied = fitz.open()
            copied.insert_pdf(document, from_page=req.page_num, to_page=req.page_num)
            document.insert_pdf(copied, start_at=req.page_num + 1)
            copied.close()
            next_page = req.page_num + 1
        elif req.action == "extract":
            extracted = fitz.open()
            extracted.insert_pdf(document, from_page=req.page_num, to_page=req.page_num)
            document.close()
            atomic_save(extracted, output_path)
            return {"status": "ok", "output_path": str(output_path), "page_count": 1, "page_num": 0}
        else:
            raise HTTPException(status_code=400, detail="Operazione pagina non riconosciuta")

        page_count = document.page_count
        atomic_save(document, output_path)
        return {"status": "ok", "output_path": str(output_path), "page_count": page_count, "page_num": next_page}
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Operazione pagina non riuscita: {error}") from error


@app.post("/add-annotation")
def add_annotation(req: AnnotationRequest):
    source_path, document = validate_document(req.file_path, req.page_num)
    output_path = resolved_output_path(source_path, req.output_path)
    try:
        page = document[req.page_num]
        color = tuple(max(0.0, min(1.0, component)) for component in req.color)
        if req.kind in {"highlight", "rectangle"}:
            if not req.rect:
                raise HTTPException(status_code=400, detail="Disegna prima un'area sulla pagina")
            rect = fitz.Rect(req.rect)
            if rect.is_empty or not page.rect.contains(rect):
                raise HTTPException(status_code=400, detail="Area dell'annotazione non valida")
            if req.kind == "highlight":
                annotation = page.add_highlight_annot(rect)
                annotation.set_colors(stroke=color)
            else:
                annotation = page.add_rect_annot(rect)
                annotation.set_colors(stroke=color)
                annotation.set_border(width=req.width)
        elif req.kind == "arrow":
            if len(req.points) < 2:
                raise HTTPException(status_code=400, detail="Traccia prima la freccia sulla pagina")
            start, end = fitz.Point(req.points[0]), fitz.Point(req.points[-1])
            if not page.rect.contains(start) or not page.rect.contains(end):
                raise HTTPException(status_code=400, detail="Coordinate della freccia non valide")
            annotation = page.add_line_annot(start, end)
            annotation.set_line_ends(fitz.PDF_ANNOT_LE_NONE, fitz.PDF_ANNOT_LE_CLOSED_ARROW)
            annotation.set_colors(stroke=color)
            annotation.set_border(width=req.width)
        elif req.kind == "ink":
            if len(req.points) < 2:
                raise HTTPException(status_code=400, detail="Disegna prima un tratto sulla pagina")
            points = [[float(point[0]), float(point[1])] for point in req.points]
            if any(not page.rect.contains(fitz.Point(point)) for point in points):
                raise HTTPException(status_code=400, detail="Coordinate del disegno non valide")
            annotation = page.add_ink_annot([points])
            annotation.set_colors(stroke=color)
            annotation.set_border(width=req.width)
        else:
            raise HTTPException(status_code=400, detail="Tipo di annotazione non riconosciuto")

        annotation.set_opacity(req.opacity)
        annotation.update()
        atomic_save(document, output_path)
        return {"status": "ok", "output_path": str(output_path)}
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Annotazione non riuscita: {error}") from error


@app.post("/inspect-forms")
def inspect_forms(req: InspectRequest):
    _, document = validate_document(req.file_path, req.page_num)
    try:
        fields = []
        for widget in document[req.page_num].widgets() or []:
            fields.append({
                "name": widget.field_name or f"field-{widget.xref}",
                "label": widget.field_label or widget.field_name or "Campo",
                "type": widget.field_type_string or "Unknown",
                "type_id": widget.field_type,
                "value": widget.field_value,
                "choices": list(widget.choice_values or []),
                "on_state": widget.on_state() if widget.field_type in {fitz.PDF_WIDGET_TYPE_CHECKBOX, fitz.PDF_WIDGET_TYPE_RADIOBUTTON} else None,
                "rect": list(widget.rect),
                "xref": widget.xref,
            })
        return {"page_num": req.page_num, "fields": fields}
    finally:
        document.close()


@app.post("/create-form-field")
def create_form_field(req: CreateFormFieldRequest):
    source_path, document = validate_document(req.file_path, req.page_num)
    output_path = resolved_output_path(source_path, req.output_path)
    field_name = req.name.strip()
    if not field_name:
        document.close()
        raise HTTPException(status_code=400, detail="Inserisci un nome per il nuovo campo")

    allowed_types = {
        "text": fitz.PDF_WIDGET_TYPE_TEXT,
        "multiline": fitz.PDF_WIDGET_TYPE_TEXT,
        "checkbox": fitz.PDF_WIDGET_TYPE_CHECKBOX,
        "combobox": fitz.PDF_WIDGET_TYPE_COMBOBOX,
    }
    if req.field_type not in allowed_types:
        document.close()
        raise HTTPException(status_code=400, detail="Tipo di campo modulo non riconosciuto")

    try:
        for page in document:
            if any(widget.field_name == field_name for widget in page.widgets() or []):
                raise HTTPException(status_code=409, detail=f"Esiste già un campo chiamato '{field_name}'")

        page = document[req.page_num]
        rect = fitz.Rect(req.rect)
        if rect.is_empty or rect.is_infinite or not page.rect.contains(rect) or rect.width < 8 or rect.height < 8:
            raise HTTPException(status_code=400, detail="Disegna un'area valida per il nuovo campo")
        choices = [str(choice).strip() for choice in req.choices if str(choice).strip()]
        if req.field_type == "combobox" and not choices:
            raise HTTPException(status_code=400, detail="Inserisci almeno un'opzione per il menu a scelta")

        widget = fitz.Widget()
        widget.field_name = field_name
        widget.field_label = (req.label or field_name).strip() or field_name
        widget.field_type = allowed_types[req.field_type]
        widget.rect = rect
        widget.border_color = (0.23, 0.44, 0.96)
        widget.border_width = 1
        widget.fill_color = (1, 1, 1)
        widget.text_color = (0.08, 0.1, 0.14)
        widget.text_font = "Helv"
        widget.text_fontsize = max(8, min(14, rect.height * 0.58))
        if req.field_type == "multiline":
            widget.field_flags = fitz.PDF_TX_FIELD_IS_MULTILINE
            widget.field_value = ""
        elif req.field_type == "checkbox":
            widget.field_value = "Off"
        elif req.field_type == "combobox":
            widget.choice_values = choices
            widget.field_value = choices[0]
        else:
            widget.field_value = ""
        page.add_widget(widget)
        atomic_save(document, output_path)
        return {
            "status": "ok",
            "output_path": str(output_path),
            "name": field_name,
            "field_type": req.field_type,
        }
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Creazione campo non riuscita: {error}") from error


@app.post("/fill-forms")
def fill_forms(req: FillFormsRequest):
    source_path, document = open_pdf_path(req.file_path)
    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Sblocca il PDF prima di compilare i moduli")
    output_path = resolved_output_path(source_path, req.output_path)
    updated = 0
    try:
        for page in document:
            for widget in page.widgets() or []:
                if widget.field_name not in req.values:
                    continue
                value = req.values[widget.field_name]
                if widget.field_type == fitz.PDF_WIDGET_TYPE_RADIOBUTTON:
                    on_state = widget.on_state() or "Yes"
                    widget.field_value = on_state if str(value) == on_state else "Off"
                elif widget.field_type == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                    widget.field_value = (widget.on_state() or "Yes") if bool(value) else "Off"
                else:
                    widget.field_value = "" if value is None else str(value)
                widget.update()
                updated += 1
        if not updated:
            raise HTTPException(status_code=400, detail="Nessun campo del modulo è stato aggiornato")
        atomic_save(document, output_path)
        return {"status": "ok", "output_path": str(output_path), "updated": updated}
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Compilazione modulo non riuscita: {error}") from error


@app.post("/compress-pdf")
def compress_pdf(req: CompressRequest):
    source_path, document = open_pdf_path(req.file_path)
    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Sblocca il PDF prima di comprimerlo")
    output_path = resolved_output_path(source_path, req.output_path)
    settings = {"quality": (82, 0), "balanced": (65, 0), "small": (48, 1)}
    if req.quality not in settings:
        document.close()
        raise HTTPException(status_code=400, detail="Livello di compressione non valido")
    jpeg_quality, shrink = settings[req.quality]
    replaced = 0
    visited = set()
    try:
        for page in document:
            for image in page.get_images(full=True):
                xref = image[0]
                if xref in visited:
                    continue
                visited.add(xref)
                try:
                    # Do not flatten transparency, convert CMYK, or decode huge images.
                    if image[1] or image[2] * image[3] > MAX_RENDER_PIXELS or image[5] != "DeviceRGB":
                        continue
                    pixmap = fitz.Pixmap(document, xref)
                    if pixmap.width * pixmap.height < 40_000 or pixmap.colorspace is None:
                        continue
                    if pixmap.alpha or pixmap.n > 3:
                        continue
                    if shrink and min(pixmap.width, pixmap.height) >= 600:
                        pixmap.shrink(shrink)
                    compressed = pixmap.tobytes("jpeg", jpg_quality=jpeg_quality)
                    page.replace_image(xref, stream=compressed)
                    replaced += 1
                except Exception:
                    continue
        original_size = source_path.stat().st_size
        atomic_save(document, output_path, clean=True)
        return {
            "status": "ok",
            "output_path": str(output_path),
            "original_size": original_size,
            "final_size": output_path.stat().st_size,
            "images_recompressed": replaced,
        }
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Compressione non riuscita: {error}") from error


def ocr_helper_path() -> Optional[Path]:
    project_root = Path(__file__).resolve().parent.parent
    if sys.platform == "win32":
        candidates = [
            Path(sys.executable).resolve().parent / "windows_pdf_ocr.ps1",
            project_root / "scripts" / "windows_pdf_ocr.ps1",
        ]
    else:
        candidates = [
            Path(sys.executable).resolve().parent / "mac-pdf-ocr",
            project_root / "dist" / "mac-pdf-ocr",
        ]
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def ocr_helper_command(helper: Path, image_path: Path, languages: str) -> List[str]:
    if helper.suffix.casefold() == ".ps1":
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            raise RuntimeError("PowerShell non disponibile per il motore OCR locale")
        return [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(helper),
            str(image_path),
            languages,
        ]
    return [str(helper), str(image_path), languages]


def run_ocr_helper(helper: Path, image_path: Path, languages: str = "it-IT,en-US") -> List[Dict[str, Any]]:
    subprocess_options: Dict[str, Any] = {}
    if sys.platform == "win32":
        subprocess_options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.run(
        ocr_helper_command(helper, image_path, languages),
        # The parent stdin is a long-lived Electron lifecycle pipe. PowerShell
        # must not inherit it: the helper only reads the image file argument.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
        **subprocess_options,
    )
    if process.returncode != 0:
        raise RuntimeError(process.stderr.strip() or "OCR non riuscito")
    try:
        observations = json.loads(process.stdout or "[]")
    except json.JSONDecodeError as error:
        raise RuntimeError("Risposta OCR locale non valida") from error
    if not isinstance(observations, list):
        raise RuntimeError("Risposta OCR locale non valida")
    return observations


def int_to_pdf_color(value: int) -> Tuple[float, float, float]:
    color = max(0, min(0xFFFFFF, int(value)))
    return ((color >> 16 & 255) / 255, (color >> 8 & 255) / 255, (color & 255) / 255)


def sampled_image_colors(pixmap: fitz.Pixmap, rect: fitz.Rect, page_rect: fitz.Rect) -> Tuple[int, int]:
    """Stima sfondo e testo di una riga OCR usando i pixel più rappresentativi."""
    scale_x = pixmap.width / page_rect.width
    scale_y = pixmap.height / page_rect.height
    x0 = max(0, min(pixmap.width - 1, int(rect.x0 * scale_x)))
    y0 = max(0, min(pixmap.height - 1, int(rect.y0 * scale_y)))
    x1 = max(x0 + 1, min(pixmap.width, int(rect.x1 * scale_x)))
    y1 = max(y0 + 1, min(pixmap.height, int(rect.y1 * scale_y)))
    step_x = max(1, (x1 - x0) // 120)
    step_y = max(1, (y1 - y0) // 24)
    samples = pixmap.samples
    components = pixmap.n
    colors: Counter[Tuple[int, int, int]] = Counter()
    exact_colors: Dict[Tuple[int, int, int], Counter] = {}
    for y in range(y0, y1, step_y):
        for x in range(x0, x1, step_x):
            offset = (y * pixmap.width + x) * components
            red, green, blue = samples[offset:offset + 3]
            bucket = (red // 16 * 16, green // 16 * 16, blue // 16 * 16)
            colors[bucket] += 1
            exact_colors.setdefault(bucket, Counter())[(red, green, blue)] += 1
    if not colors:
        return 0xFFFFFF, 0x000000
    background_bucket, background_count = colors.most_common(1)[0]
    background = exact_colors[background_bucket].most_common(1)[0][0]
    candidates = [item for item in colors.most_common(32) if item[1] >= max(2, background_count // 250)]
    foreground_bucket = max(
        candidates,
        key=lambda item: sum((item[0][channel] - background[channel]) ** 2 for channel in range(3)),
    )[0]
    # I bucket servono solo per aggregare il rumore, non sono colori da disegnare:
    # 255 (bianco) appartiene al bucket 240, che produrrebbe una fascia grigia.
    foreground = exact_colors[foreground_bucket].most_common(1)[0][0]
    distance = sum((foreground[channel] - background[channel]) ** 2 for channel in range(3)) ** 0.5
    if distance < 70:
        foreground = (0, 0, 0) if sum(background) > 380 else (255, 255, 255)
    to_int = lambda rgb: (rgb[0] << 16) | (rgb[1] << 8) | rgb[2]
    return to_int(background), to_int(foreground)


def ocr_spans_inside_images(source_path: Path, page_num: int, page: fitz.Page, native_spans: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    helper = ocr_helper_path()
    if not helper:
        return []
    stat = source_path.stat()
    cache_key = (str(source_path), stat.st_mtime_ns, stat.st_size, page_num)
    if cache_key in OCR_INSPECTION_CACHE:
        return OCR_INSPECTION_CACHE[cache_key]

    rect_area = lambda rect: max(0.0, rect.width) * max(0.0, rect.height)
    page_area = rect_area(page.rect)
    image_rects = [
        fitz.Rect(info["bbox"])
        for info in page.get_image_info(xrefs=True)
        if rect_area(fitz.Rect(info["bbox"])) >= page_area * 0.015
    ]
    if not image_rects:
        OCR_INSPECTION_CACHE[cache_key] = []
        return []

    pixmap = bounded_pixmap(page)
    directory = Path(tempfile.mkdtemp(prefix="pdf-inspect-", dir=SESSION_DIRECTORY))
    try:
        image_path = directory / f"page-{page_num + 1}.png"
        pixmap.save(image_path)
        try:
            observations = run_ocr_helper(helper, image_path)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            # No document text, path, credentials or OCR result in diagnostics.
            print(f"OCR locale non disponibile: {type(error).__name__}", file=sys.stderr, flush=True)
            return []
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    if not observations:
        return []

    native_rects = [fitz.Rect(span["bbox"]) for span in native_spans if span.get("text", "").strip()]
    recognized: List[Dict[str, Any]] = []
    for observation in observations:
        text = str(observation.get("text", "")).strip()
        bbox = observation.get("bbox", [])
        if not text or len(bbox) != 4:
            continue
        x, y, width, height = map(float, bbox)
        rect = fitz.Rect(
            x * page.rect.width,
            (1 - y - height) * page.rect.height,
            (x + width) * page.rect.width,
            (1 - y) * page.rect.height,
        )
        center = fitz.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
        if not any(image_rect.contains(center) for image_rect in image_rects):
            continue
        if any((rect_area(rect & native_rect) / max(rect_area(rect), 1)) > 0.45 for native_rect in native_rects):
            continue
        background, foreground = sampled_image_colors(pixmap, rect, page.rect)
        words = []
        for word in observation.get("words", [])[:300]:
            word_bbox = word.get("bbox", [])
            if len(word_bbox) != 4:
                continue
            wx, wy, ww, wh = map(float, word_bbox)
            word_rect = fitz.Rect(wx * page.rect.width, (1 - wy - wh) * page.rect.height,
                                  (wx + ww) * page.rect.width, (1 - wy) * page.rect.height)
            if word_rect.is_empty or not page.rect.contains(word_rect):
                continue
            words.append({"text": str(word.get("text", "")), "bbox": list(word_rect)})
        font_size = max(5.0, min(72.0, rect.height * 0.82))
        recognized.append({
            "text": text,
            "bbox": list(rect),
            "origin": [rect.x0, rect.y1 - max(0.8, rect.height * 0.12)],
            "font": "",
            "font_resource": None,
            "font_identified": False,
            "size": font_size,
            "color": foreground,
            "background_color": background,
            "ascender": 1.0,
            "descender": -0.2,
            "source": "ocr",
            "confidence": float(observation.get("confidence", 0)),
            "words": words,
        })

    if len(OCR_INSPECTION_CACHE) >= 48:
        OCR_INSPECTION_CACHE.pop(next(iter(OCR_INSPECTION_CACHE)))
    OCR_INSPECTION_CACHE[cache_key] = recognized
    return recognized


def visible_text_span(span: Dict[str, Any]) -> bool:
    # PyMuPDF 1.26.5 separates ignored OCR text via alpha / paint flags.
    # Filled and stroked text remain selectable, including artificial bold.
    return span.get("alpha", 255) > 0 and (
        "char_flags" not in span or bool(span["char_flags"] & (16 | 32))
    )


def hidden_text_intersects(page: fitz.Page, rect: fitz.Rect) -> bool:
    return any((trace["type"] == 3 or trace.get("opacity", 1) == 0)
               and not (fitz.Rect(trace["bbox"]) & rect).is_empty
               for trace in page.get_texttrace())


def require_visible_native_target(page: fitz.Page, rect: fitz.Rect) -> None:
    def overlap_ratio(bbox) -> float:
        overlap = fitz.Rect(bbox) & rect
        area = max(0.0, overlap.width) * max(0.0, overlap.height)
        return area / max(rect.width * rect.height, 1)

    hidden = hidden_text_intersects(page, rect)
    if hidden and not any(overlap_ratio(span["bbox"]) > .45
                          for span in native_text_spans(page)):
        raise HTTPException(status_code=422, detail=(
            "Questo è un livello OCR invisibile, non il testo visibile della pagina. "
            "Seleziona di nuovo il testo per usare la modalità scansione. Nessuna modifica salvata."
        ))


def canonical_span_font_name(page: fitz.Page, span_name: str) -> str:
    # MuPDF 1.26.5 clips the raw PDF font name to 31 bytes before stripping the
    # subset prefix in text extraction. Match that exact representation only;
    # never infer a font from an arbitrary family-name prefix or ambiguous set.
    full_names = span_font_name_candidates(page, span_name)
    return next(iter(full_names)) if len(full_names) == 1 else span_name


def native_text_spans(page: fitz.Page) -> List[Dict[str, Any]]:
    spans: List[Dict[str, Any]] = []
    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]:
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                if not visible_text_span(span) or not span["text"].strip():
                    continue
                font_name = canonical_span_font_name(page, span["font"])
                spans.append({
                    "text": span["text"],
                    "bbox": span["bbox"],
                    "origin": span["origin"],
                    "font": font_name,
                    "font_resource": font_resource_for_span(page, font_name),
                    "size": span["size"],
                    "color": span["color"],
                    "ascender": span.get("ascender"),
                    "descender": span.get("descender"),
                    "horizontal": (line.get("dir") == (1., 0.) and not line.get("wmode")
                                   and not span.get("bidi") and span.get("alpha", 255) == 255),
                    "source": "native",
                })
    return spans


def page_text_spans(
    source_path: Path,
    page_num: int,
    page: fitz.Page,
    include_ocr: bool = True,
) -> Tuple[List[Dict[str, Any]], int]:
    spans = native_text_spans(page)
    ocr_spans = ocr_spans_inside_images(source_path, page_num, page, spans) if include_ocr else []
    spans.extend(ocr_spans)
    return spans, len(ocr_spans)


def normalized_repeated_text(value: str) -> str:
    return " ".join(str(value or "").split())


def text_match_context(page: fitz.Page, span: Dict[str, Any]) -> str:
    if span.get("source") == "ocr":
        return normalized_repeated_text(span.get("text", ""))
    rect = fitz.Rect(span["bbox"])
    line_rect = fitz.Rect(
        0,
        max(0, rect.y0 - max(4, rect.height * 0.4)),
        page.rect.width,
        min(page.rect.height, rect.y1 + max(4, rect.height * 0.4)),
    )
    context = normalized_repeated_text(page.get_textbox(line_rect))
    return context[:180] if context else normalized_repeated_text(span.get("text", ""))


@app.post("/ocr-pdf")
def ocr_pdf(req: OcrRequest):
    source_path, document = open_pdf_path(req.file_path)
    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Sblocca il PDF prima di eseguire l'OCR")
    helper = ocr_helper_path()
    if not helper:
        document.close()
        raise HTTPException(status_code=503, detail="Motore OCR locale non disponibile")
    output_path = resolved_output_path(source_path, req.output_path)
    page_nums = req.page_nums if req.page_nums is not None else list(range(document.page_count))
    if not page_nums or any(page_num < 0 or page_num >= document.page_count for page_num in page_nums):
        document.close()
        raise HTTPException(status_code=400, detail="Pagine OCR non valide")

    recognized = 0
    skipped = 0
    if len(page_nums) > 12:
        document.close()
        raise HTTPException(status_code=413, detail="Esegui l’OCR su un massimo di 12 pagine per volta")
    temp_dir = Path(tempfile.mkdtemp(prefix="pdf-editor-ocr-", dir=SESSION_DIRECTORY))
    try:
        for page_num in page_nums:
            page = document[page_num]
            if not req.force and len(page.get_text().strip()) >= 20:
                skipped += 1
                continue
            image_path = temp_dir / f"page-{page_num + 1}.png"
            bounded_pixmap(page).save(image_path)
            try:
                observations = run_ocr_helper(helper, image_path)
            except subprocess.TimeoutExpired as error:
                raise HTTPException(status_code=408, detail="OCR scaduto su una pagina") from error
            except (OSError, RuntimeError) as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            for observation in observations:
                text = str(observation.get("text", "")).strip()
                bbox = observation.get("bbox", [])
                if not text or len(bbox) != 4:
                    continue
                x, y, width, height = map(float, bbox)
                rect = fitz.Rect(
                    x * page.rect.width,
                    (1 - y - height) * page.rect.height,
                    (x + width) * page.rect.width,
                    (1 - y) * page.rect.height,
                )
                font_size = max(4.0, min(36.0, rect.height * 0.78))
                bundled_font = register_bundled_font(
                    page,
                    "Liberation Sans",
                    default_family="Liberation Sans",
                    text=text,
                )
                font_name = bundled_font[0] if bundled_font else "helv"
                if not bundled_font and not base14_font_supports_text(font_name, text):
                    continue
                result = page.insert_textbox(
                    rect, text, fontsize=font_size, fontname=font_name,
                    render_mode=3, overlay=True,
                )
                if result < 0:
                    page.insert_text(
                        rect.bl, text, fontsize=font_size, fontname=font_name,
                        render_mode=3, overlay=True,
                    )
                recognized += 1
        atomic_save(document, output_path)
        return {
            "status": "ok",
            "output_path": str(output_path),
            "recognized": recognized,
            "skipped_pages": skipped,
            "processed_pages": len(page_nums) - skipped,
        }
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"OCR non riuscito: {error}") from error
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/pdf-info")
def pdf_info(req: PdfInfoRequest):
    _, document = open_pdf_path(req.file_path)
    try:
        return {
            "needs_password": bool(document.needs_pass),
            "is_encrypted": bool(document.is_encrypted),
            "page_count": 0 if document.needs_pass else document.page_count,
        }
    finally:
        document.close()


@app.post("/unlock-pdf")
def unlock_pdf(req: UnlockPdfRequest):
    source_path, document = open_pdf_path(req.file_path)
    output_path = resolved_output_path(source_path, req.output_path)
    try:
        if document.needs_pass and not document.authenticate(req.password):
            raise HTTPException(status_code=401, detail="Password non corretta")
        page_count = document.page_count
        if page_count > MAX_PAGES:
            raise HTTPException(status_code=413, detail="Il PDF supera il limite di 1000 pagine")
        atomic_save(document, output_path, encryption=fitz.PDF_ENCRYPT_NONE)
        return {"status": "ok", "output_path": str(output_path), "page_count": page_count}
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Sblocco non riuscito: {error}") from error


@app.post("/reorder-pages")
def reorder_pages(req: ReorderPagesRequest):
    source_path, document = open_pdf_path(req.file_path)
    output_path = resolved_output_path(source_path, req.output_path)
    try:
        if document.needs_pass:
            raise HTTPException(status_code=423, detail="Sblocca il PDF prima di organizzare le pagine")
        expected = list(range(document.page_count))
        if len(req.order) != document.page_count or sorted(req.order) != expected:
            raise HTTPException(status_code=400, detail="L'ordine delle pagine non è valido")
        document.select(req.order)
        atomic_save(document, output_path)
        return {"status": "ok", "output_path": str(output_path), "page_count": len(req.order)}
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Riordino non riuscito: {error}") from error


@app.post("/insert-pdf")
def insert_pdf(req: InsertPdfRequest):
    source_path, document = open_pdf_path(req.file_path)
    _, inserted = open_pdf_path(req.insert_file_path, "PDF da inserire non trovato")
    output_path = resolved_output_path(source_path, req.output_path)
    try:
        if document.needs_pass:
            raise HTTPException(status_code=423, detail="Sblocca il PDF principale prima di inserire pagine")
        if inserted.needs_pass and not inserted.authenticate(req.insert_password or ""):
            raise HTTPException(status_code=401, detail="Il PDF da inserire richiede una password")
        if req.insert_at < 0 or req.insert_at > document.page_count:
            raise HTTPException(status_code=400, detail="Posizione di inserimento non valida")
        inserted_count = inserted.page_count
        if document.page_count + inserted_count > MAX_PAGES:
            raise HTTPException(status_code=413, detail="L’unione supererebbe il limite di 1000 pagine")
        document.insert_pdf(inserted, start_at=req.insert_at)
        final_page_count = document.page_count
        inserted.close()
        atomic_save(document, output_path)
        return {
            "status": "ok",
            "output_path": str(output_path),
            "inserted_count": inserted_count,
            "page_count": final_page_count,
        }
    except HTTPException:
        if not document.is_closed:
            document.close()
        if not inserted.is_closed:
            inserted.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        if not inserted.is_closed:
            inserted.close()
        raise HTTPException(status_code=500, detail=f"Inserimento non riuscito: {error}") from error


@app.post("/add-image")
def add_image(req: AddImageRequest):
    source_path, document = validate_document(req.file_path, req.page_num)
    output_path = resolved_output_path(source_path, req.output_path)
    try:
        page = document[req.page_num]
        rect = fitz.Rect(req.rect)
        if rect.is_empty or rect.is_infinite or not page.rect.contains(rect):
            raise HTTPException(status_code=400, detail="Posizione o dimensione dell'immagine non valida")
        image_bytes = decode_image_data(req.image_data)
        try:
            with fitz.open(stream=image_bytes) as image_document:
                image_page = image_document[0]
                if image_page.rect.width * image_page.rect.height > MAX_RENDER_PIXELS:
                    raise HTTPException(status_code=413, detail="Immagine troppo grande")
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(status_code=422, detail="Formato immagine non supportato") from error
        try:
            page.insert_image(rect, stream=image_bytes, keep_proportion=False, overlay=True)
        except Exception as error:
            raise HTTPException(status_code=422, detail=f"Formato immagine non supportato: {error}") from error
        atomic_save(document, output_path)
        return {"status": "ok", "output_path": str(output_path)}
    except HTTPException:
        if not document.is_closed:
            document.close()
        raise
    except Exception as error:
        if not document.is_closed:
            document.close()
        raise HTTPException(status_code=500, detail=f"Inserimento immagine non riuscito: {error}") from error


@app.post("/inspect-text")
def inspect_text(req: InspectRequest):
    source_path, document = validate_document(req.file_path, req.page_num)
    try:
        page = document[req.page_num]
        text_spans, ocr_count = page_text_spans(source_path, req.page_num, page)
        outline_targets, _ = outlined_words(page)
        text_spans.extend(target.span for target in outline_targets)

        return {
            "page_num": req.page_num,
            "page_width": page.rect.width,
            "page_height": page.rect.height,
            "spans": text_spans,
            "text_groups": text_groups.groups(page, text_spans),
            "ocr_spans": ocr_count,
        }
    finally:
        document.close()


@app.post("/search-text")
def search_text(req: SearchTextRequest):
    query = " ".join(req.query.split())
    if not query:
        raise HTTPException(status_code=400, detail="Inserisci il testo da cercare")

    _, document = open_pdf_path(req.file_path)
    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Sblocca il PDF prima della ricerca")

    matches: List[Dict[str, Any]] = []
    truncated = False
    try:
        for page_num in range(document.page_count):
            page = document[page_num]
            for rect in page.search_for(query):
                matches.append({
                    "page_num": page_num,
                    "bbox": [rect.x0, rect.y0, rect.x1, rect.y1],
                })
                if len(matches) >= req.max_results:
                    truncated = True
                    break
            if truncated:
                break
        return {
            "status": "ok",
            "query": query,
            "page_count": document.page_count,
            "matches": matches,
            "truncated": truncated,
        }
    finally:
        document.close()


@app.post("/find-repeated-text")
def find_repeated_text(req: FindRepeatedTextRequest):
    query = normalized_repeated_text(req.text)
    if not query:
        raise HTTPException(status_code=400, detail="Seleziona un testo da cercare")

    source_path, document = open_pdf_path(req.file_path)
    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Sblocca il PDF prima della ricerca")

    matches: List[Dict[str, Any]] = []
    try:
        for page_num in range(document.page_count):
            page = document[page_num]
            spans, _ = page_text_spans(
                source_path,
                page_num,
                page,
                include_ocr=req.include_ocr,
            )
            for span in spans:
                if normalized_repeated_text(span.get("text", "")) != query:
                    continue
                matches.append({
                    **span,
                    "page_num": page_num,
                    "context": text_match_context(page, span),
                })
        return {
            "status": "ok",
            "query": query,
            "page_count": document.page_count,
            "matches": matches,
        }
    finally:
        document.close()


@app.post("/batch-edit-text")
def batch_edit_text(req: BatchEditTextRequest):
    source_path, document = open_pdf_path(req.file_path)
    if document.needs_pass:
        document.close()
        raise HTTPException(status_code=423, detail="Sblocca il PDF prima della modifica")

    output_path = resolved_output_path(source_path, req.output_path)
    save_path = output_path.with_name(f".{output_path.stem}-{uuid.uuid4().hex}.tmp.pdf")

    prepared_by_page: Dict[int, List[Tuple[BatchTextChange, Optional[str], str]]] = {}
    native_targets_by_page = {}
    native_rects_by_location = {}
    seen_locations = set()
    try:
        # Tutti i font vengono verificati prima della prima redazione: se una
        # sola sostituzione non è rappresentabile, il PDF originale resta intatto.
        substitutions = []
        for change_index, change in enumerate(req.changes):
            if change.page_num >= document.page_count:
                raise HTTPException(status_code=400, detail="Una pagina selezionata non esiste più")
            page = document[change.page_num]
            rect = fitz.Rect(change.bbox)
            if rect.is_empty or rect.is_infinite or not page.rect.intersects(rect):
                raise HTTPException(status_code=400, detail="Coordinate di una corrispondenza non valide")

            location_key = (
                change.page_num,
                *(round(float(value), 2) for value in change.bbox),
                change.source,
            )
            if location_key in seen_locations:
                raise HTTPException(status_code=400, detail="La stessa corrispondenza è stata selezionata due volte")
            seen_locations.add(location_key)

            font_resource = None
            font_used = change.font
            if change.source == "ocr":
                require_scan_font_choice(change.font, change.confirm_font_substitution, req.new_text)
                background, _ = sampled_image_colors(bounded_pixmap(page), rect, page.rect)
                change = change.model_copy(update={"background_color": background})
            else:
                require_visible_native_target(page, rect)
                native_selection = native_target(page, change.bbox)
                native_targets_by_page.setdefault(change.page_num, []).append(native_selection)
                native_rects_by_location[(change.page_num, tuple(change.bbox))] = native_selection.rect
            if req.new_text:
                if change.source == "ocr":
                    font_resource, font_used = resolve_text_font(
                        page, change.font, change.font_resource, req.new_text,
                        allow_original_resource=False, allow_font_substitution=False,
                    )
                else:
                    try:
                        font_resource, font_used = resolve_edit_text_font(
                            page, change.font, change.font_resource, req.new_text,
                            change.confirm_font_substitution, change.confirmed_substitute_font,
                        )
                    except HTTPException as error:
                        if error.status_code != 409 or not isinstance(error.detail, dict):
                            raise
                        substitutions.append({**error.detail["substitutions"][0], "index": change_index})
                        continue
                if change.source == "ocr":
                    change = change.model_copy(update={"size": fitted_scan_font_size(page, font_resource, req.new_text, change.size, rect, change.origin)})
            prepared_by_page.setdefault(change.page_num, []).append(
                (change, font_resource, font_used)
            )

        if substitutions:
            raise HTTPException(status_code=409, detail={"status": "font_substitution_required", "substitutions": substitutions})

        fonts_used = set()
        for page_num, prepared_changes in prepared_by_page.items():
            page = document[page_num]
            native_before = native_glyphs(page) if native_targets_by_page.get(page_num) else None
            redact_images = any(change.source == "ocr" for change, _, _ in prepared_changes)
            for change, _, _ in prepared_changes:
                page.add_redact_annot(
                    (native_rects_by_location[(page_num, tuple(change.bbox))] if change.source != "ocr" else fitz.Rect(change.bbox)),
                    fill=(
                        int_to_pdf_color(change.background_color)
                        if change.source == "ocr"
                        else None
                    ),
                    cross_out=False,
                )
            page.apply_redactions(images=2 if redact_images else 0, graphics=0, text=0)
            if native_before is not None:
                check_redaction(page, native_before, native_targets_by_page[page_num])

            if req.new_text:
                for change, font_resource, font_used in prepared_changes:
                    try:
                        # Redaction may prune fonts registered during preflight.
                        if change.source == "ocr":
                            font_resource, font_used = resolve_text_font(
                                page, change.font, font_resource, req.new_text,
                                allow_original_resource=False, allow_font_substitution=False,
                            )
                        else:
                            font_resource, font_used = resolve_edit_text_font(
                                page, change.font, font_resource, req.new_text,
                                change.confirm_font_substitution, change.confirmed_substitute_font,
                            )
                        page.insert_text(
                            fitz.Point(change.origin),
                            req.new_text,
                            fontname=font_resource,
                            fontsize=change.size,
                            color=fitz.sRGB_to_pdf(change.color),
                            rotate=upright_text_rotation(page),
                            overlay=True,
                        )
                        fonts_used.add(font_used)
                    except HTTPException as error:
                        if error.status_code == 409:
                            raise HTTPException(status_code=422, detail=(
                                "Le risorse font sono cambiate durante la modifica multipla. "
                                "Scegli un carattere dal catalogo e riprova. Nessuna modifica salvata."
                            )) from error
                        raise
                    except Exception as error:
                        raise HTTPException(
                            status_code=422,
                            detail=f"Una sostituzione non può usare il font originale: {error}",
                        ) from error

        document.save(save_path, garbage=4, deflate=True, preserve_metadata=True)
        document.close()
        os.replace(save_path, output_path)

        return {
            "status": "ok",
            "output_path": str(output_path),
            "changed_count": len(req.changes),
            "fonts_used": sorted(fonts_used),
        }
    except NativeEditError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"Modifica coerente non riuscita: {error}") from error
    finally:
        if not document.is_closed:
            document.close()
        save_path.unlink(missing_ok=True)


def edit_outlined_word(page: fitz.Page, req: EditTextRequest, save_path: Path) -> Dict[str, Any]:
    targets, drawings = outlined_words(page)
    matches = [target for target in targets if target.span["text"] == req.original_text
               and max(abs(a - b) for a, b in zip(target.span["bbox"], req.bbox)) < .05]
    if len(matches) != 1:
        raise NativeEditError("La parola in tracciati non è verificabile. Selezionala di nuovo.")
    target = matches[0]
    origin = target.span["origin"]
    if req.preserve_scan_digits or max(abs(a - b) for a, b in zip(origin, req.origin)) > .05:
        raise NativeEditError("La parola in tracciati si può riscrivere nella sua posizione originale.")

    font_resource = None
    font_used = req.font
    size_used = req.size
    if req.new_text:
        if not req.confirm_font_substitution or not (local_font_match(req.font) or bundled_font_match(req.font)):
            raise NativeEditError("Scegli un font dal catalogo per riscrivere la parola in tracciati.")
        font_resource, font_used = resolve_text_font(
            page, req.font, None, req.new_text, allow_original_resource=False, allow_font_substitution=False,
        )
        size_used = fitted_scan_font_size(page, font_resource, req.new_text, req.size,
                                         fitz.Rect(target.span["bbox"]), origin, outlined=True)

    remaining, remaining_drawings = remove_outlined_word(page, target, drawings)
    if font_resource:
        # Redaction can strip an unused font resource inserted during preflight.
        font_resource, font_used = resolve_text_font(
            page, req.font, None, req.new_text, allow_original_resource=False, allow_font_substitution=False,
        )
        if not page.insert_text(fitz.Point(origin), req.new_text, fontname=font_resource, fontsize=size_used,
                                color=fitz.sRGB_to_pdf(target.span["color"]), overlay=True):
            raise NativeEditError("Il font scelto non ha prodotto testo. Nessuna modifica salvata.")

    page.parent.save(save_path, garbage=4, deflate=True, preserve_metadata=True)
    with fitz.open(save_path) as verified:
        checked = verified[req.page_num]
        after = native_glyphs(checked)
        if remaining - after or drawing_content(checked.get_drawings(extended=True)) != remaining_drawings:
            raise NativeEditError("La modifica toccherebbe altri caratteri o elementi grafici. Nessuna modifica salvata.")
        inserted = after - remaining
        replacement = "".join(entry[0][0] for entry in sorted(inserted.elements(), key=lambda item: item[0][1]))
        if normalized_repeated_text(replacement) != normalized_repeated_text(req.new_text):
            raise NativeEditError("Il nuovo testo non è verificabile. Nessuna modifica salvata.")
    return {"font_used": font_used, "font_resource": font_resource, "size_used": size_used, "edit_mode": "outline"}


def edit_text_group(page, req, save_path):
    outlines, drawings = outlined_words(page)
    spans = native_text_spans(page) + [item.span for item in outlines]
    rows = text_groups.selected_rows(page, spans, req)
    first = rows[0][0]
    outlined = first["source"] == "outline"
    if req.preserve_scan_digits or req.size > first["size"] + .05:
        raise NativeEditError("Non aumentare la dimensione oltre quella delle righe selezionate.")
    if len(req.new_text) > 2000:
        raise NativeEditError("Seleziona un testo di massimo 2000 caratteri.")
    text = req.new_text.replace("\n", "")

    def resolve():
        if outlined:
            if not req.confirm_font_substitution or not (local_font_match(req.font) or bundled_font_match(req.font)):
                raise NativeEditError("Scegli un font dal catalogo per riscrivere il testo in tracciati.")
            return resolve_text_font(page, req.font, None, text, allow_original_resource=False,
                                     allow_font_substitution=False)
        return resolve_edit_text_font(page, req.font, req.font_resource, text,
                                      req.confirm_font_substitution, req.confirmed_substitute_font)

    resource, used = None, req.font
    font = None
    if text.strip():
        resource, used = resolve()
        info = next(f for f in page.get_fonts(full=True) if f[4] == resource)
        buffer = page.parent.extract_font(info[0])[3]
        font = fitz.Font(fontbuffer=buffer) if buffer else fitz.Font(
            fontname=BASE14_FONT_NAMES[normalize_font_name(info[3])])
    original = req.original_text.split("\n")
    restyle = abs(req.size-first["size"]) > .01 or (
        not outlined and normalize_font_name(req.font) != normalize_font_name(first["font"]))
    lines, size = text_groups.layout(rows, req.new_text, font, req.size,
                                     unchanged=None if restyle else original)
    changes = [(row, lines[i] if i < len(lines) else "") for i, row in enumerate(rows)
               if i >= len(lines) or lines[i] != original[i] or restyle]
    if not changes:
        raise NativeEditError("Il testo selezionato non è cambiato.")
    parts = [s for row, _ in changes for s in row]
    if outlined:
        before = native_glyphs(page)
        by_span = {id(item.span): item for item in outlines}
        remaining, graphics = remove_outlined_words(page, [by_span[id(s)] for s in parts], drawings)
    else:
        hidden = [fitz.Rect(t["bbox"]) for t in page.get_texttrace()
                  if t["type"] == 3 or t.get("opacity", 1) == 0]
        for row, _ in changes:
            x, y = row[0]["origin"]
            region = fitz.Rect(x, y-first["size"]*.8, row[-1]["bbox"][2], y+first["size"]*.15)
            if any(region.intersects(box) for box in hidden):
                raise NativeEditError("Un livello di testo invisibile attraversa la riga.")
        context = selection_context(page)
        before = context[1]
        if len(parts) * sum(before.values()) > 2_000_000:
            raise NativeEditError("Pagina molto complessa. Modifica una sola riga o un frammento.")
        targets = [native_target(page, s["bbox"], context=context) for s in parts]
        for target in targets:
            page.add_redact_annot(target.rect, fill=None, cross_out=False)
        page.apply_redactions(images=0, graphics=0, text=0)
        check_redaction(page, context[1], targets)
        remaining = native_glyphs(page)

    if resource:
        resource, resolved_name = resolve()
        if resolved_name != used:
            raise NativeEditError("Il carattere è cambiato durante la selezione. Nessuna modifica salvata.")
    for row, replacement in changes:
        if replacement and not page.insert_text(row[0]["origin"], replacement, fontsize=size,
                                                fontname=resource, color=fitz.sRGB_to_pdf(first["color"])):
            raise NativeEditError("Non è stato possibile inserire la frase.")

    page.parent.save(save_path, garbage=4, deflate=True, preserve_metadata=True)
    with fitz.open(save_path) as saved:
        checked = saved[req.page_num]
        after = native_glyphs(checked)
        if remaining - after or (outlined and drawing_content(checked.get_drawings(extended=True)) != graphics):
            raise NativeEditError("La modifica toccherebbe altri elementi della pagina.")
        inserted = list((after - remaining).elements())
        removed = before - remaining
        for row, replacement in changes:
            x, y = row[0]["origin"]
            actual = sorted((g for g in inserted if abs(g[0][2]-y) < .05), key=lambda g: g[0][1])
            original_boxes = [g[7] for g in removed if abs(g[0][2]-y) <= first["size"]*.1]
            if not original_boxes:
                raise NativeEditError("Non è possibile verificare l'altezza della riga.")
            margin = .04 * first["size"]
            top = max(0, min(b[1] for b in original_boxes)-margin)
            bottom = min(checked.rect.height, max(b[3] for b in original_boxes)+margin)
            if ("".join(g[0][0] for g in actual) != replacement or
                    any(g[5] != 0 or g[6] <= 0 or g[7][0] < x-.2 or g[7][2] > row[-1]["bbox"][2]+.2
                        or g[7][1] < top or g[7][3] > bottom for g in actual)):
                raise NativeEditError("Testo o ingombro della riga non verificabile. Nessuna modifica salvata.")
        if len(inserted) != sum(len(line) for _, line in changes):
            raise NativeEditError("Il testo salvato non corrisponde alla selezione.")
    return {"font_used": used, "font_resource": resource, "size_used": size, "edit_mode": req.scope}


@app.post("/edit-text")
def edit_text(req: EditTextRequest):
    source_path, document = validate_document(req.file_path, req.page_num)
    output_path = resolved_output_path(source_path, req.output_path)
    save_path = output_path.with_name(f".{output_path.stem}-{uuid.uuid4().hex}.tmp.pdf")

    try:
        page = document[req.page_num]
        rect = fitz.Rect(req.bbox)
        if rect.is_empty or rect.is_infinite or not page.rect.intersects(rect):
            raise HTTPException(status_code=400, detail="Coordinate del testo non valide")

        if req.scope != "fragment" or req.source == "outline":
            edit = edit_text_group if req.scope != "fragment" else edit_outlined_word
            result = edit(page, req, save_path)
            document.close()
            os.replace(save_path, output_path)
            return {"status": "ok", "output_path": str(output_path), **result}

        is_ocr_text = req.source == "ocr"
        native_selection = None
        word_plan = None
        if not is_ocr_text:
            require_visible_native_target(page, rect)
            native_selection = native_target(page, req.bbox)
            if req.original_text and req.original_text != ''.join(c['c'] for c in native_selection.span['chars']):
                raise NativeEditError('Il testo originale è cambiato. Selezionalo nuovamente.')
            if not req.confirm_font_substitution:
                word_plan = cid_word_edit(page, req.bbox, req.font, req.origin, req.size, req.color, req.new_text)
            if word_plan is not None:
                native_selection = word_plan.target
        if req.preserve_scan_digits:
            if not is_ocr_text or req.confirm_font_substitution:
                raise HTTPException(status_code=422, detail="Modalità scansione conservativa non valida")
            if hidden_text_intersects(page, rect):
                raise HTTPException(status_code=422, detail=(
                    "La correzione conservativa non è disponibile su questo livello OCR invisibile: "
                    "il vecchio valore resterebbe ricercabile. Scegli un font dal catalogo per "
                    "riscrivere il testo oppure usa una scansione senza livello OCR. Nessuna modifica salvata."
                ))
            spans, _ = page_text_spans(source_path, req.page_num, page)
            target = next((span for span in spans if span.get("source") == "ocr"
                           and span["text"] == req.original_text
                           and max(abs(a - b) for a, b in zip(span["bbox"], req.bbox)) < .5), None)
            if target is None:
                raise HTTPException(status_code=422, detail="Testo della scansione cambiato o non verificabile: selezionalo di nuovo.")
            if max(abs(a - b) for a, b in zip(target["origin"], req.origin)) > .1 or abs(target["size"] - req.size) > .1:
                raise HTTPException(status_code=422, detail="La modalità conservativa non sposta o ridimensiona il testo.")
            try:
                plans = prepare_digit_corrections(page, spans, target, req.new_text)
            except ScanPreservationError as error:
                raise HTTPException(status_code=422, detail=f"Scansione non modificata. {error}") from error
            apply_digit_corrections(page, plans)
            document.save(save_path, garbage=4, deflate=True, preserve_metadata=True)
            # A mislabeled/touching OCR component must never be handed to the
            # user as a successful number correction. Reread the saved pixels.
            with fitz.open(save_path) as verified:
                verified_spans, _ = page_text_spans(save_path, req.page_num, verified[req.page_num])
            if not any(span.get("source") == "ocr" and span.get("confidence", 0) >= .8
                       and normalized_repeated_text(span["text"]) == normalized_repeated_text(req.new_text)
                       and max(abs(a - b) for a, b in zip(span["bbox"], req.bbox)) < 5
                       for span in verified_spans):
                raise HTTPException(status_code=422, detail="Scansione non modificata: la verifica OCR non conferma le nuove cifre.")
            document.close()
            os.replace(save_path, output_path)
            return {"status": "ok", "output_path": str(output_path), "edit_mode": "scan_digits",
                    "font_used": "cifre della scansione originale", "font_resource": None,
                    "size_used": target["size"], "changed_digits": len(plans)}
        background_color = req.background_color
        if is_ocr_text:
            require_scan_font_choice(req.font, req.confirm_font_substitution, req.new_text)
            background_color, _ = sampled_image_colors(bounded_pixmap(page), rect, page.rect)
        font_resource = None
        font_used = req.font
        size_used = req.size
        if req.new_text:
            # Preflight prima della redazione: un glifo mancante non deve mai
            # cancellare il contenuto originale lasciando il riquadro vuoto.
            if word_plan is not None:
                font_resource, font_used = word_plan.font[4], req.font
            elif is_ocr_text:
                font_resource, font_used = resolve_text_font(
                    page, req.font, req.font_resource, req.new_text,
                    allow_original_resource=False, allow_font_substitution=False,
                )
            else:
                font_resource, font_used = resolve_edit_text_font(
                    page, req.font, req.font_resource, req.new_text,
                    req.confirm_font_substitution, req.confirmed_substitute_font,
                )
            if is_ocr_text:
                size_used = fitted_scan_font_size(page, font_resource, req.new_text, req.size, rect, req.origin)

        # Per testo nativo elimina solo i glifi. Per testo dentro un'immagine
        # ricostruisce invece i pixel della piccola area usando lo sfondo stimato.
        native_before = native_glyphs(page) if native_selection is not None else None
        page.add_redact_annot(
            native_selection.rect if native_selection is not None else rect,
            fill=int_to_pdf_color(background_color) if is_ocr_text else None,
            cross_out=False,
        )
        page.apply_redactions(images=2 if is_ocr_text else 0, graphics=0, text=0)
        if native_selection is not None:
            check_redaction(page, native_before, [native_selection])

        if req.new_text:
            try:
                if word_plan is not None:
                    word_plan.insert(page)
                elif is_ocr_text:
                    font_resource, font_used = resolve_text_font(
                        page, req.font, font_resource, req.new_text,
                        allow_original_resource=False, allow_font_substitution=False,
                    )
                else:
                    font_resource, font_used = resolve_edit_text_font(
                        page, req.font, font_resource, req.new_text,
                        req.confirm_font_substitution, req.confirmed_substitute_font,
                    )
                if word_plan is None:
                    page.insert_text(
                        fitz.Point(req.origin),
                        req.new_text,
                        fontname=font_resource,
                        fontsize=size_used,
                        color=fitz.sRGB_to_pdf(req.color),
                        rotate=upright_text_rotation(page),
                        overlay=True,
                    )
            except HTTPException:
                raise
            except Exception as error:
                raise HTTPException(
                    status_code=422,
                    detail=f"Il font originale non può rappresentare il nuovo testo: {error}",
                ) from error

        document.save(save_path, garbage=4, deflate=True, preserve_metadata=True)
        if native_selection is not None:
            with fitz.open(save_path) as verified:
                checked = verified[req.page_num]
                remaining = native_before - (word_plan.replaced if word_plan is not None else native_selection.removed)
                if remaining - native_glyphs(checked) or word_plan is not None and not word_plan.verified(checked):
                    raise NativeEditError('Il risultato non conserva il testo originale. Nessuna modifica salvata.')
        document.close()
        os.replace(save_path, output_path)

        return {
            "status": "ok",
            "output_path": str(output_path),
            "font_used": font_used,
            "font_resource": font_resource,
            "size_used": size_used,
            "edit_mode": "native_word" if word_plan is not None else "text",
        }
    except NativeEditError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"Modifica non riuscita: {error}") from error
    finally:
        if not document.is_closed:
            document.close()
        if save_path.exists():
            save_path.unlink(missing_ok=True)


@app.post("/add-text")
def add_text(req: AddTextRequest):
    if not req.new_text:
        raise HTTPException(status_code=400, detail="Inserisci il testo da aggiungere")

    source_path, document = validate_document(req.file_path, req.page_num)
    output_path = resolved_output_path(source_path, req.output_path)
    save_path = output_path.with_name(f".{output_path.stem}-{uuid.uuid4().hex}.tmp.pdf")

    try:
        page = document[req.page_num]
        origin = fitz.Point(req.origin)
        if not page.rect.contains(origin):
            raise HTTPException(status_code=400, detail="Il punto di inserimento è fuori dalla pagina")

        font_resource, font_used = resolve_text_font(
            page,
            req.font,
            req.font_resource,
            req.new_text,
        )

        try:
            page.insert_text(
                origin,
                req.new_text,
                fontname=font_resource,
                fontsize=req.size,
                color=fitz.sRGB_to_pdf(req.color),
                rotate=upright_text_rotation(page),
                overlay=True,
            )
        except Exception as error:
            raise HTTPException(
                status_code=422,
                detail=f"Il font scelto non può rappresentare il nuovo testo: {error}",
            ) from error

        document.save(save_path, garbage=4, deflate=True, preserve_metadata=True)
        document.close()
        os.replace(save_path, output_path)

        return {
            "status": "ok",
            "output_path": str(output_path),
            "font_used": font_used,
            "font_resource": font_resource,
        }
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"Inserimento non riuscito: {error}") from error
    finally:
        if not document.is_closed:
            document.close()
        if save_path.exists():
            save_path.unlink(missing_ok=True)


if __name__ == "__main__":
    import uvicorn
    # Credentials never appear in environment variables, arguments or HTTP discovery.
    config = json.loads(sys.stdin.readline(8192))
    API_TOKEN = config["token"]
    SESSION_ID = config["session_id"]
    SESSION_DIRECTORY = Path(config["directory"]).resolve(strict=True)
    if not re.fullmatch(r"[0-9a-f]{64}", API_TOKEN) or not SESSION_DIRECTORY.name.startswith("session-"):
        raise SystemExit("Configurazione sessione non valida")
    os.umask(0o077)

    def watch_parent():
        # Pipe EOF also occurs on a main-process crash, not only normal shutdown.
        sys.stdin.read()
        server.should_exit = True
        # A stuck native PDF operation must not keep an orphan alive indefinitely.
        def force_exit():
            shutil.rmtree(SESSION_DIRECTORY, ignore_errors=True)
            os._exit(0)
        timer = threading.Timer(5, force_exit)
        timer.daemon = True
        timer.start()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, limit_concurrency=4))
    # Uvicorn replays captured signals after shutdown; avoid bypassing our finally.
    signal.signal(signal.SIGTERM, lambda *_args: setattr(server, "should_exit", True))
    with os.fdopen(3, "w", closefd=False) as ready_pipe:
        ready_pipe.write(json.dumps({"port": sock.getsockname()[1], "session_id": SESSION_ID}) + "\n")
        ready_pipe.flush()
    threading.Thread(target=watch_parent, daemon=True).start()
    try:
        server.run(sockets=[sock])
    finally:
        sock.close()
        shutil.rmtree(SESSION_DIRECTORY, ignore_errors=True)
