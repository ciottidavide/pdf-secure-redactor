"""Conservative raster reconstruction for PDF/A-2b archival candidates.

The internal validator in this module verifies the deliberately small PDF
feature set emitted by :func:`convert_to_pdfa_2b`.  It is not a substitute for
an ISO 19005-2 validator such as veraPDF; the result model keeps that
distinction explicit.
"""

from __future__ import annotations

import os
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

import fitz
import pikepdf
from PIL import ImageCms

PDFA_PROFILE = "PDF/A-2b"
PDFA_PART = "2"
PDFA_CONFORMANCE = "B"
_PDFA_ID_NS = "http://www.aiim.org/pdfa/ns/id/"
_PERMITTED_FILTERS = {
    "/ASCII85Decode",
    "/ASCIIHexDecode",
    "/CCITTFaxDecode",
    "/DCTDecode",
    "/FlateDecode",
    "/JBIG2Decode",
    "/JPXDecode",
    "/RunLengthDecode",
}
_PROHIBITED_KEYS = {
    "/AA",
    "/AcroForm",
    "/AF",
    "/Collection",
    "/EmbeddedFiles",
    "/EF",
    "/JS",
    "/JavaScript",
    "/Launch",
    "/OC",
    "/OCProperties",
    "/OpenAction",
    "/PieceInfo",
    "/RichMedia",
    "/RichMediaContent",
}
_PROHIBITED_ACTIONS = {
    "/ImportData",
    "/JavaScript",
    "/Launch",
    "/Movie",
    "/ResetForm",
    "/RichMediaExecute",
    "/Sound",
}
_PROHIBITED_TYPES = {
    "/EmbeddedFile",
    "/Filespec",
}
_PROHIBITED_SUBTYPES = {
    "/3D",
    "/FileAttachment",
    "/Movie",
    "/RichMedia",
    "/Screen",
    "/Sound",
}
_LIMITATION = (
    "I controlli interni verificano struttura, profilo dichiarato e il "
    "sottoinsieme raster prodotto dal motore; non certificano da soli la "
    "conformita ISO 19005-2. Validare il file finale con veraPDF, profilo 2b."
)

ProgressCallback = Callable[[int, str], None]


@dataclass(frozen=True, slots=True)
class PdfAValidationCheck:
    """One reusable internal PDF/A structural check."""

    key: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PdfAValidationResult:
    """Internal validation outcome, deliberately separate from certification."""

    path: Path
    checks: tuple[PdfAValidationCheck, ...]
    parser_messages: tuple[str, ...] = ()
    profile: str = PDFA_PROFILE
    validator: str = "internal-structural"
    externally_validated: bool = False
    external_validator: str | None = None
    limitations: tuple[str, ...] = (_LIMITATION,)

    @property
    def is_structurally_valid(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    @property
    def verified_conformance(self) -> bool:
        """True only when a future external validator has verified the file."""

        return self.is_structurally_valid and self.externally_validated

    @property
    def failed_checks(self) -> tuple[PdfAValidationCheck, ...]:
        return tuple(check for check in self.checks if not check.passed)

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(check.detail for check in self.failed_checks)

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "profile": self.profile,
            "validator": self.validator,
            "is_structurally_valid": self.is_structurally_valid,
            "verified_conformance": self.verified_conformance,
            "externally_validated": self.externally_validated,
            "external_validator": self.external_validator,
            "checks": [check.to_dict() for check in self.checks],
            "parser_messages": list(self.parser_messages),
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True, slots=True)
class PdfAConversionResult:
    """Result of a lossless RGB raster reconstruction and PDF/A packaging."""

    output_path: Path
    page_count: int
    dpi: int
    validation: PdfAValidationResult
    warnings: tuple[str, ...] = field(default_factory=lambda: (_LIMITATION,))

    def to_dict(self) -> dict[str, object]:
        return {
            "output_path": str(self.output_path),
            "page_count": self.page_count,
            "dpi": self.dpi,
            "validation": self.validation.to_dict(),
            "warnings": list(self.warnings),
        }


class PdfAConversionError(ValueError):
    """Raised when the generated archival candidate fails internal checks."""

    def __init__(self, validation: PdfAValidationResult) -> None:
        self.validation = validation
        details = "; ".join(validation.errors) or "errore non specificato"
        super().__init__(
            f"Il candidato PDF/A-2b non ha superato la validazione interna: {details}"
        )


def _notify(
    callback: ProgressCallback | None,
    value: int,
    message: str,
) -> None:
    if callback is not None:
        callback(max(0, min(100, int(value))), message)


def _save_raster_document(document: fitz.Document, destination: Path) -> None:
    """Write a clean, non-incremental intermediate PDF."""

    document.save(
        destination,
        garbage=4,
        clean=True,
        deflate=True,
        deflate_images=True,
        incremental=False,
        encryption=fitz.PDF_ENCRYPT_NONE,
    )


def _raster_reconstruct(
    source: Path,
    destination: Path,
    *,
    dpi: int,
    maximum_pixels_per_page: int,
    progress_callback: ProgressCallback | None,
) -> int:
    rebuilt = fitz.open()
    try:
        with fitz.open(source) as original:
            if original.needs_pass:
                raise PermissionError("Il PDF sorgente e protetto da password")
            if original.page_count < 1:
                raise ValueError("Il PDF sorgente non contiene pagine")

            total = original.page_count
            for page_index in range(total):
                page = original.load_page(page_index)
                width, height = page.rect.width, page.rect.height
                if not (3 <= width <= 14_400 and 3 <= height <= 14_400):
                    raise ValueError(
                        f"Pagina {page_index + 1} fuori dai limiti PDF/A "
                        "(3-14400 punti per lato)"
                    )
                pixel_count = width * dpi / 72 * height * dpi / 72
                if pixel_count > maximum_pixels_per_page:
                    raise ValueError(
                        f"Pagina {page_index + 1} troppo grande per la "
                        f"rasterizzazione a {dpi} DPI "
                        f"({round(pixel_count):,} pixel)"
                    )

                pixmap = page.get_pixmap(
                    dpi=dpi,
                    colorspace=fitz.csRGB,
                    alpha=False,
                    annots=True,
                )
                image_data = pixmap.tobytes("png")
                target = rebuilt.new_page(width=width, height=height)
                target.insert_image(
                    target.rect,
                    stream=image_data,
                    keep_proportion=False,
                    overlay=True,
                )
                _notify(
                    progress_callback,
                    round((page_index + 1) * 100 / total),
                    f"Ricostruzione raster pagina {page_index + 1}/{total}",
                )

        rebuilt.set_metadata({})
        _save_raster_document(rebuilt, destination)
        return rebuilt.page_count
    finally:
        rebuilt.close()


def _srgb_profile_bytes() -> bytes:
    """Create the LittleCMS built-in sRGB monitor profile as ICC bytes."""

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    data = profile.tobytes()
    if (
        len(data) < 128
        or int.from_bytes(data[0:4], "big") != len(data)
        or data[12:16] not in {b"mntr", b"prtr"}
        or data[16:20] != b"RGB "
        or data[36:40] != b"acsp"
        or data[8] >= 5
    ):
        raise RuntimeError("Pillow non ha prodotto un profilo sRGB ICC valido")
    return data


def _remove_nonarchival_structures(pdf: pikepdf.Pdf) -> None:
    root = pdf.Root
    for key in (
        "/AA",
        "/AcroForm",
        "/AF",
        "/Collection",
        "/DSS",
        "/Extensions",
        "/Metadata",
        "/Names",
        "/OCProperties",
        "/OpenAction",
        "/Outlines",
        "/PageLabels",
        "/Perms",
        "/PieceInfo",
        "/StructTreeRoot",
        "/Threads",
        "/URI",
    ):
        if key in root:
            del root[key]

    for page in pdf.pages:
        page_object = page.obj
        for key in (
            "/AA",
            "/Annots",
            "/B",
            "/Dur",
            "/Metadata",
            "/PieceInfo",
            "/PresSteps",
            "/Thumb",
            "/Trans",
        ):
            if key in page_object:
                del page_object[key]

    for key in list(pdf.docinfo.keys()):
        del pdf.docinfo[key]


def _attach_pdfa_metadata(pdf: pikepdf.Pdf) -> None:
    profile = pdf.make_stream(_srgb_profile_bytes())
    profile["/N"] = 3
    output_intent = pdf.make_indirect(
        pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/OutputIntent"),
                "/S": pikepdf.Name("/GTS_PDFA1"),
                "/OutputConditionIdentifier": pikepdf.String("sRGB IEC61966-2.1"),
                "/Info": pikepdf.String(
                    "sRGB IEC61966-2.1-compatible RGB output profile"
                ),
                "/RegistryName": pikepdf.String("http://www.color.org"),
                "/DestOutputProfile": profile,
            }
        )
    )
    pdf.Root["/OutputIntents"] = pikepdf.Array([output_intent])

    with pdf.open_metadata(
        set_pikepdf_as_editor=False,
        update_docinfo=False,
    ) as metadata:
        metadata.clear()
        metadata["dc:format"] = "application/pdf"
        metadata["pdf:Producer"] = "PDF Secure Redactor"
        metadata["pdfaid:part"] = PDFA_PART
        metadata["pdfaid:conformance"] = PDFA_CONFORMANCE


def _package_pdfa_candidate(source: Path, destination: Path) -> None:
    try:
        pdf = pikepdf.open(
            source,
            suppress_warnings=False,
            attempt_recovery=False,
        )
    except (pikepdf.PdfError, OSError) as exc:
        raise ValueError(f"Intermedio raster non leggibile: {exc}") from exc

    with pdf:
        _remove_nonarchival_structures(pdf)
        _attach_pdfa_metadata(pdf)
        try:
            pdf.remove_unreferenced_resources()
        except (AttributeError, RuntimeError):
            pass
        try:
            pdf.save(
                destination,
                preserve_pdfa=True,
                force_version="1.7",
                fix_metadata_version=True,
                object_stream_mode=pikepdf.ObjectStreamMode.disable,
                compress_streams=True,
                recompress_flate=True,
                normalize_content=True,
                linearize=False,
                encryption=False,
            )
        except (pikepdf.PdfError, OSError, ValueError) as exc:
            raise ValueError(
                f"Creazione del candidato PDF/A-2b non riuscita: {exc}"
            ) from exc


def _check(
    checks: list[PdfAValidationCheck],
    key: str,
    passed: bool,
    success: str,
    failure: str,
) -> None:
    checks.append(
        PdfAValidationCheck(
            key=key,
            passed=bool(passed),
            detail=success if passed else failure,
        )
    )


def _xmp_value(root: ET.Element, namespace: str, name: str) -> str:
    qualified = f"{{{namespace}}}{name}"
    for element in root.iter():
        if qualified in element.attrib:
            return element.attrib[qualified].strip()
        if element.tag == qualified:
            return (element.text or "").strip()
    return ""


def _filter_names(stream: pikepdf.Stream) -> set[str]:
    value = stream.get("/Filter")
    if value is None:
        return set()
    if isinstance(value, pikepdf.Array):
        return {str(item) for item in value}
    return {str(value)}


def _object_scan(pdf: pikepdf.Pdf) -> dict[str, object]:
    prohibited: set[str] = set()
    bad_filters: set[str] = set()
    metadata_objects: set[tuple[int, int]] = set()
    font_objects = 0
    form_xobjects = 0
    visited: set[tuple[str, int, int] | tuple[str, int]] = set()

    def visit(obj: Any) -> None:
        nonlocal font_objects, form_xobjects
        if not isinstance(
            obj,
            (pikepdf.Array, pikepdf.Dictionary, pikepdf.Stream),
        ):
            return
        try:
            objgen = obj.objgen
        except (AttributeError, ValueError):
            objgen = (0, 0)
        identity: tuple[str, int, int] | tuple[str, int]
        if objgen != (0, 0):
            identity = ("indirect", objgen[0], objgen[1])
        else:
            identity = ("direct", id(obj))
        if identity in visited:
            return
        visited.add(identity)

        if isinstance(obj, pikepdf.Array):
            for child in obj:
                visit(child)
            return

        keys = {str(key) for key in obj.keys()}
        prohibited.update(keys & _PROHIBITED_KEYS)
        object_type = str(obj.get("/Type", ""))
        subtype = str(obj.get("/Subtype", ""))
        action = str(obj.get("/S", ""))
        if object_type in _PROHIBITED_TYPES:
            prohibited.add(f"/Type {object_type}")
        if subtype in _PROHIBITED_SUBTYPES:
            prohibited.add(f"/Subtype {subtype}")
        if action in _PROHIBITED_ACTIONS:
            prohibited.add(f"/S {action}")
        if object_type == "/Font":
            font_objects += 1
        if object_type == "/XObject" and subtype == "/Form":
            form_xobjects += 1
        if object_type == "/Metadata":
            metadata_objects.add(obj.objgen)
        if isinstance(obj, pikepdf.Stream):
            external_keys = keys & {"/F", "/FDecodeParms", "/FFilter"}
            prohibited.update(external_keys)
            bad_filters.update(_filter_names(obj) - _PERMITTED_FILTERS)
        for child in obj.values():
            visit(child)

    visit(pdf.trailer)

    return {
        "prohibited": prohibited,
        "bad_filters": bad_filters,
        "metadata_objects": metadata_objects,
        "font_objects": font_objects,
        "form_xobjects": form_xobjects,
    }


def _validate_file_envelope(
    path: Path,
    checks: list[PdfAValidationCheck],
) -> None:
    data = path.read_bytes()
    lines = data.splitlines()
    header_ok = bool(lines) and lines[0] == b"%PDF-1.7"
    _check(
        checks,
        "pdf_version",
        header_ok,
        "Header PDF 1.7 presente al byte zero",
        "Il file non inizia esattamente con un header PDF 1.7",
    )

    binary_ok = (
        len(lines) > 1
        and lines[1].startswith(b"%")
        and len(lines[1]) >= 5
        and all(value > 127 for value in lines[1][1:5])
    )
    _check(
        checks,
        "binary_header",
        binary_ok,
        "Commento binario PDF valido",
        "Manca il commento binario richiesto dopo l'header PDF",
    )
    eof_ok = data.rstrip(b"\r\n").endswith(b"%%EOF")
    _check(
        checks,
        "eof",
        eof_ok,
        "Marcatore EOF terminale valido",
        "Il marcatore %%EOF non e terminale",
    )


def _validate_xmp_and_output_intent(
    pdf: pikepdf.Pdf,
    checks: list[PdfAValidationCheck],
) -> None:
    metadata = pdf.Root.get("/Metadata")
    metadata_ok = (
        isinstance(metadata, pikepdf.Stream)
        and str(metadata.get("/Type", "")) == "/Metadata"
        and str(metadata.get("/Subtype", "")) == "/XML"
    )
    _check(
        checks,
        "xmp_stream",
        metadata_ok,
        "Catalogo con stream XMP /Metadata /XML",
        "Stream XMP di catalogo assente o non tipizzato correttamente",
    )

    xmp_valid = False
    claim_valid = False
    if metadata_ok:
        try:
            xmp_bytes = metadata.read_bytes()
            xmp_text = xmp_bytes.decode("utf-8-sig", errors="strict")
            packet_match = re.search(r"<\?xpacket\s+([^?]*)\?>", xmp_text)
            packet_attributes = packet_match.group(1) if packet_match else ""
            no_deprecated_attributes = not re.search(
                r"\b(?:bytes|encoding)\s*=",
                packet_attributes,
            )
            xmp_root = ET.fromstring(xmp_text)
            xmp_valid = no_deprecated_attributes
            claim_valid = (
                _xmp_value(xmp_root, _PDFA_ID_NS, "part") == PDFA_PART
                and _xmp_value(xmp_root, _PDFA_ID_NS, "conformance") == PDFA_CONFORMANCE
            )
        except (UnicodeDecodeError, ET.ParseError, ValueError):
            xmp_valid = False
            claim_valid = False
    _check(
        checks,
        "xmp_serialization",
        xmp_valid,
        "XMP UTF-8 ben formato senza attributi packet deprecati",
        "XMP non valido, non UTF-8 o con attributi packet deprecati",
    )
    _check(
        checks,
        "pdfa_identification",
        claim_valid,
        "XMP dichiara pdfaid:part=2 e pdfaid:conformance=B",
        "Dichiarazione XMP PDF/A-2b assente o incoerente",
    )

    output_intents = pdf.Root.get("/OutputIntents")
    intent = None
    if isinstance(output_intents, pikepdf.Array) and len(output_intents) == 1:
        intent = output_intents[0]
    intent_ok = (
        isinstance(intent, pikepdf.Dictionary)
        and str(intent.get("/Type", "")) == "/OutputIntent"
        and str(intent.get("/S", "")) == "/GTS_PDFA1"
        and bool(str(intent.get("/OutputConditionIdentifier", "")))
    )
    _check(
        checks,
        "output_intent",
        intent_ok,
        "OutputIntent PDF/A sRGB unico e identificato",
        "OutputIntent PDF/A unico /GTS_PDFA1 assente o incompleto",
    )

    icc_ok = False
    if intent_ok:
        profile = intent.get("/DestOutputProfile")
        if isinstance(profile, pikepdf.Stream):
            try:
                icc = profile.read_bytes()
                icc_ok = (
                    len(icc) >= 128
                    and int.from_bytes(icc[0:4], "big") == len(icc)
                    and icc[8] < 5
                    and icc[12:16] in {b"mntr", b"prtr"}
                    and icc[16:20] == b"RGB "
                    and icc[36:40] == b"acsp"
                    and int(profile.get("/N", 0)) == 3
                )
            except (TypeError, ValueError, pikepdf.PdfError):
                icc_ok = False
    _check(
        checks,
        "icc_profile",
        icc_ok,
        "Profilo ICC RGB valido, versione < 5, con tre componenti",
        "DestOutputProfile ICC RGB assente o con header non valido",
    )


def _validate_raster_subset(
    pdf: pikepdf.Pdf,
    scan: dict[str, object],
    checks: list[PdfAValidationCheck],
) -> None:
    page_resources_ok = len(pdf.pages) > 0
    for page in pdf.pages:
        page_object = page.obj
        resources = page_object.get("/Resources")
        if not isinstance(resources, pikepdf.Dictionary):
            page_resources_ok = False
            continue
        if "/Font" in resources or "/Annots" in page_object:
            page_resources_ok = False
        xobjects = resources.get("/XObject")
        if not isinstance(xobjects, pikepdf.Dictionary) or not xobjects:
            page_resources_ok = False
            continue
        for image in xobjects.values():
            color_space = (
                image.get("/ColorSpace") if isinstance(image, pikepdf.Stream) else None
            )
            rgb_color_space = str(color_space) == "/DeviceRGB"
            if (
                isinstance(color_space, pikepdf.Array)
                and len(color_space) == 2
                and str(color_space[0]) == "/ICCBased"
                and isinstance(color_space[1], pikepdf.Stream)
            ):
                rgb_color_space = int(color_space[1].get("/N", 0)) == 3
            if (
                not isinstance(image, pikepdf.Stream)
                or str(image.get("/Subtype", "")) != "/Image"
                or not rgb_color_space
                or int(image.get("/BitsPerComponent", 0)) != 8
                or "/SMask" in image
                or "/Mask" in image
            ):
                page_resources_ok = False

    raster_ok = (
        page_resources_ok and scan["font_objects"] == 0 and scan["form_xobjects"] == 0
    )
    _check(
        checks,
        "raster_subset",
        raster_ok,
        "Pagine raster RGB a 8 bit, senza font, form XObject o trasparenza",
        "Il documento non appartiene al sottoinsieme raster RGB atteso",
    )


def _validate_with_fitz(
    path: Path,
    expected_pages: int,
    checks: list[PdfAValidationCheck],
) -> None:
    dual_parser_ok = False
    raster_render_ok = False
    try:
        with fitz.open(path) as document:
            dual_parser_ok = (
                not document.needs_pass
                and not document.is_repaired
                and document.page_count == expected_pages
            )
            raster_render_ok = dual_parser_ok
            for page in document:
                if page.first_annot is not None or page.get_text().strip():
                    raster_render_ok = False
                if not page.get_images(full=True):
                    raster_render_ok = False
                pixmap = page.get_pixmap(
                    matrix=fitz.Matrix(0.25, 0.25),
                    colorspace=fitz.csRGB,
                    alpha=False,
                    annots=True,
                )
                if pixmap.width < 1 or pixmap.height < 1:
                    raster_render_ok = False
    except (RuntimeError, ValueError):
        dual_parser_ok = False
        raster_render_ok = False

    _check(
        checks,
        "independent_parser",
        dual_parser_ok,
        "Apertura integra con PyMuPDF come secondo parser",
        "PyMuPDF non apre il file senza riparazioni o rileva pagine incoerenti",
    )
    _check(
        checks,
        "renderability",
        raster_render_ok,
        "Tutte le pagine raster sono renderizzabili e prive di testo/annotazioni",
        "Una o piu pagine non sono raster pure o non sono renderizzabili",
    )


def validate_pdfa_2b_structure(
    path: Path | str,
) -> PdfAValidationResult:
    """Validate the narrow archival subset emitted by this module.

    Passing this function means that the file is a structurally sound
    PDF/A-2b *candidate*.  It does not mean that an ISO conformance validator
    has certified it.
    """

    source = Path(path).expanduser().resolve()
    checks: list[PdfAValidationCheck] = []
    parser_messages: tuple[str, ...] = ()
    if not source.is_file():
        _check(
            checks,
            "file",
            False,
            "",
            f"File non trovato: {source}",
        )
        return PdfAValidationResult(source, tuple(checks))

    try:
        _validate_file_envelope(source, checks)
    except OSError as exc:
        _check(checks, "file_read", False, "", f"Lettura non riuscita: {exc}")
        return PdfAValidationResult(source, tuple(checks))

    try:
        pdf = pikepdf.open(
            source,
            suppress_warnings=False,
            attempt_recovery=False,
        )
    except (pikepdf.PdfError, OSError) as exc:
        _check(
            checks,
            "pikepdf_parser",
            False,
            "",
            f"pikepdf non apre il documento senza recupero: {exc}",
        )
        return PdfAValidationResult(source, tuple(checks))

    with pdf:
        syntax_messages = tuple(str(item) for item in pdf.check_pdf_syntax())
        parser_messages = syntax_messages
        _check(
            checks,
            "pdf_syntax",
            not syntax_messages,
            "Sintassi PDF verificata da qpdf/pikepdf",
            "qpdf/pikepdf segnala anomalie sintattiche: " + "; ".join(syntax_messages),
        )
        _check(
            checks,
            "not_encrypted",
            not pdf.is_encrypted and "/Encrypt" not in pdf.trailer,
            "Documento non cifrato",
            "La cifratura non e ammessa in PDF/A",
        )
        identifiers = pdf.trailer.get("/ID")
        id_ok = False
        if isinstance(identifiers, pikepdf.Array) and len(identifiers) == 2:
            try:
                id_ok = all(len(bytes(item)) > 0 for item in identifiers)
            except (TypeError, ValueError):
                id_ok = False
        _check(
            checks,
            "file_identifier",
            id_ok,
            "Trailer con due identificatori file non vuoti",
            "Trailer /ID assente, incompleto o vuoto",
        )

        _validate_xmp_and_output_intent(pdf, checks)
        scan = _object_scan(pdf)
        prohibited = sorted(scan["prohibited"])
        _check(
            checks,
            "prohibited_features",
            not prohibited,
            "Nessuna struttura attiva, allegato, layer o azione proibita",
            "Strutture non ammesse rilevate: " + ", ".join(prohibited),
        )
        bad_filters = sorted(scan["bad_filters"])
        _check(
            checks,
            "stream_filters",
            not bad_filters,
            "Tutti i filtri stream appartengono al set PDF/A consentito",
            "Filtri stream non consentiti: " + ", ".join(bad_filters),
        )
        root_metadata = pdf.Root.get("/Metadata")
        metadata_objgen = (
            root_metadata.objgen if isinstance(root_metadata, pikepdf.Stream) else None
        )
        metadata_objects = scan["metadata_objects"]
        metadata_scope_ok = metadata_objgen is not None and metadata_objects == {
            metadata_objgen
        }
        _check(
            checks,
            "metadata_scope",
            metadata_scope_ok,
            "Unico stream Metadata raggiungibile: quello del catalogo",
            "Sono presenti stream Metadata aggiuntivi o non collegati al catalogo",
        )
        _validate_raster_subset(pdf, scan, checks)
        page_count = len(pdf.pages)

    _validate_with_fitz(source, page_count, checks)
    return PdfAValidationResult(
        path=source,
        checks=tuple(checks),
        parser_messages=parser_messages,
    )


def convert_to_pdfa_2b(
    input_path: Path | str,
    output_path: Path | str,
    *,
    dpi: int = 300,
    maximum_pixels_per_page: int = 60_000_000,
    progress_callback: ProgressCallback | None = None,
) -> PdfAConversionResult:
    """Rebuild a PDF as a lossless RGB raster PDF/A-2b candidate atomically."""

    source = Path(input_path).expanduser().resolve()
    destination = Path(output_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    if source == destination:
        raise ValueError("Il PDF sorgente non puo essere sovrascritto")
    try:
        dpi = int(dpi)
        maximum_pixels_per_page = int(maximum_pixels_per_page)
    except (TypeError, ValueError) as exc:
        raise ValueError("DPI e limite pixel devono essere interi") from exc
    if not 72 <= dpi <= 600:
        raise ValueError("I DPI devono essere compresi tra 72 e 600")
    if maximum_pixels_per_page < 1_000_000:
        raise ValueError("Il limite pixel per pagina e troppo basso")

    destination.parent.mkdir(parents=True, exist_ok=True)
    _notify(progress_callback, 0, "Preparazione conversione PDF/A-2b")
    stages: list[Path] = []
    for label in ("raster", "candidate"):
        descriptor, stage_name = tempfile.mkstemp(
            prefix=f".{destination.stem}.pdfa-{label}-",
            suffix=".pdf",
            dir=destination.parent,
        )
        os.close(descriptor)
        stage = Path(stage_name)
        stage.unlink()
        stages.append(stage)
    raster_stage, candidate_stage = stages
    try:
        page_count = _raster_reconstruct(
            source,
            raster_stage,
            dpi=dpi,
            maximum_pixels_per_page=maximum_pixels_per_page,
            progress_callback=lambda value, message: _notify(
                progress_callback,
                4 + round(value * 0.70),
                message,
            ),
        )
        _notify(progress_callback, 77, "Inserimento XMP e OutputIntent sRGB")
        _package_pdfa_candidate(raster_stage, candidate_stage)
        _notify(progress_callback, 90, "Validazione strutturale PDF/A-2b")
        validation = validate_pdfa_2b_structure(candidate_stage)
        if not validation.is_structurally_valid:
            raise PdfAConversionError(validation)

        os.replace(candidate_stage, destination)
        validation = replace(validation, path=destination)
        _notify(
            progress_callback,
            100,
            "Candidato PDF/A-2b creato; validazione ISO esterna richiesta",
        )
        return PdfAConversionResult(
            output_path=destination,
            page_count=page_count,
            dpi=dpi,
            validation=validation,
        )
    finally:
        raster_stage.unlink(missing_ok=True)
        candidate_stage.unlink(missing_ok=True)
