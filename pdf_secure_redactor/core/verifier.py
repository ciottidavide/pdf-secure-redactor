"""Independent post-processing checks and weighted Security Score."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any, Iterator, Sequence

import fitz
import pikepdf

from pdf_secure_redactor.models import (
    DocumentAnalysis,
    RedactionArea,
    SecurityCheck,
    SecurityReport,
)
from pdf_secure_redactor.pdf.pdfa import validate_pdfa_2b_structure
from pdf_secure_redactor.pdf.safe_annotations import iter_safe_annotations


_CHECK_GUIDANCE: dict[str, tuple[str, str, str]] = {
    "recoverable_text_in_redactions": (
        "Verifica che nelle coordinate coperte non restino parole, immagini "
        "originali o contenuti non ispezionabili.",
        "Correggi o allarga le aree indicate e ripeti la Verifica preliminare.",
        "Aree di omissis indicate nei dettagli",
    ),
    "pdf_search_copy": (
        "Confronta impronte non reversibili del testo sorgente con il PDF "
        "prodotto: una corrispondenza significa che il testo è ancora "
        "ricercabile o copiabile.",
        "Controlla l'area indicata, assicurati che copra tutto il testo e "
        "ripeti la Verifica preliminare.",
        "Testo estraibile delle pagine indicate",
    ),
    "pdfa_2b_conformance": (
        "Controlla struttura raster, metadati XMP, identificazione PDF/A-2b "
        "e profilo colore richiesti per l'archiviazione.",
        "Ripeti il salvataggio PDF/A. Se l'errore resta, apri il report e "
        "verifica il requisito PDF/A indicato.",
        "Catalogo PDF, XMP e profilo colore",
    ),
    "residual_annotations": (
        "Annotazioni e campi modulo possono conservare contenuto modificabile "
        "o non visibile nella pagina.",
        "Ripeti il salvataggio: l'app deve appiattire o rimuovere tutte le "
        "annotazioni prima della distribuzione.",
        "Pagine del documento e struttura /Annots",
    ),
    "optional_layers": (
        "I livelli opzionali possono nascondere contenuti che un lettore PDF "
        "può riattivare.",
        "Attiva Sicurezza Massima e ripeti il salvataggio.",
        "Catalogo /OCProperties e risorse delle pagine",
    ),
    "javascript_actions": (
        "JavaScript e azioni automatiche possono eseguire operazioni "
        "all'apertura o all'interazione con il PDF.",
        "Non distribuire il file; ripeti il salvataggio sanificato.",
        "Catalogo, pagine e azioni del documento",
    ),
    "embedded_files": (
        "Gli allegati incorporati possono contenere copie del materiale "
        "originale o altri dati non verificati.",
        "Rimuovi gli allegati oppure ripeti il salvataggio sanificato.",
        "Catalogo /Names, /AF e oggetti EmbeddedFile",
    ),
    "incremental_revisions": (
        "Una revisione incrementale può lasciare nel file versioni precedenti "
        "degli oggetti modificati.",
        "Esegui una riscrittura completa, non un salvataggio incrementale.",
        "Trailer PDF e catena /Prev",
    ),
    "sensitive_metadata": (
        "Autore, applicazione, date e metadati personalizzati possono "
        "rivelare informazioni non visibili sulla pagina.",
        "Rimuovi i campi indicati e rigenera il PDF/A.",
        "Info dictionary, XMP e metadati raggiungibili",
    ),
    "structural_integrity": (
        "Verifica page tree, cross-reference e oggetti non raggiungibili, che "
        "potrebbero conservare contenuto precedente.",
        "Rigenera il documento con una riscrittura completa e ripeti il controllo.",
        "Struttura globale del PDF",
    ),
    "invalidated_signatures": (
        "Una firma riferita al documento precedente non deve essere presentata "
        "come valida dopo la modifica.",
        "Rimuovi le firme residue e firma nuovamente solo il PDF redatto finale.",
        "Campi firma e dizionari /Sig",
    ),
    "qpdf_structure": (
        "Controlla che catalogo, pagine e riferimenti siano leggibili da un "
        "parser compatibile con i comuni lettori PDF.",
        "Rigenera il PDF e verifica il report strutturale.",
        "Catalogo, page tree e cross-reference",
    ),
    "mupdf_sample_rendering": (
        "Esegue il rendering di pagine campione per individuare risorse o "
        "contenuti non visualizzabili.",
        "Rigenera il PDF; controlla in particolare prima e ultima pagina.",
        "Prima e ultima pagina",
    ),
    "page_box_geometry": (
        "Controlla che le dimensioni pagina siano finite e coerenti.",
        "Correggi le page box non valide e rigenera il documento.",
        "MediaBox/CropBox di tutte le pagine",
    ),
}


def _area_location(area: RedactionArea) -> str:
    x0, y0, x1, y1 = area.rect
    return (
        f"Pagina {area.page_number}, area x={x0:.1f}, y={y0:.1f}, "
        f"larghezza={x1 - x0:.1f}, altezza={y1 - y0:.1f} pt"
    )


def _enrich_check(check: SecurityCheck) -> SecurityCheck:
    explanation, remediation, default_location = _CHECK_GUIDANCE.get(
        check.key,
        (
            "Controllo di sicurezza del documento prodotto.",
            "Consulta i dettagli, correggi il documento e ripeti la verifica.",
            "Documento PDF",
        ),
    )
    if not check.explanation:
        check.explanation = explanation
    if not check.remediation:
        check.remediation = remediation
    if not check.locations and not check.passed:
        check.locations = [default_location]
    return check


def _normalise_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _object_identity(value: Any) -> tuple[int, int] | None:
    try:
        objgen = value.objgen
        if objgen != (0, 0):
            return objgen
    except (AttributeError, ValueError):
        pass
    return None


def _reachable_containers(root: Any) -> Iterator[Any]:
    """Yield semantic containers reachable from a catalog-like root once."""

    pending = [root]
    visited_indirect: set[tuple[int, int]] = set()
    # Retain direct wrappers strongly: using only id() would allow CPython to
    # recycle an id after a wrapper is popped, incorrectly skipping a later
    # page/resource container.
    visited_direct: dict[int, Any] = {}
    while pending:
        value = pending.pop()
        if not isinstance(
            value,
            (pikepdf.Dictionary, pikepdf.Stream, pikepdf.Array),
        ):
            continue

        identity = _object_identity(value)
        if identity is not None:
            if identity in visited_indirect:
                continue
            visited_indirect.add(identity)
        else:
            direct_identity = id(value)
            if direct_identity in visited_direct:
                continue
            visited_direct[direct_identity] = value

        yield value
        if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
            keys = sorted(value.keys(), key=str)
            children = [value[key] for key in keys]
        else:
            children = list(value)
        pending.extend(reversed(children))


def _reachable_metadata_markers(pdf: pikepdf.Pdf) -> list[str]:
    """Return privacy-safe markers for reachable metadata structures."""

    markers: set[str] = set()
    catalog_metadata = pdf.Root.get("/Metadata")
    catalog_metadata_identity = _object_identity(catalog_metadata)

    def is_required_pdfa_xmp(value: Any) -> bool:
        if not isinstance(value, pikepdf.Stream):
            return False
        identity = _object_identity(value)
        if catalog_metadata_identity is not None:
            if identity != catalog_metadata_identity:
                return False
        elif value is not catalog_metadata:
            return False
        if (
            str(value.get("/Type", "")) != "/Metadata"
            or str(value.get("/Subtype", "")) != "/XML"
        ):
            return False
        try:
            payload = value.read_bytes()
        except (pikepdf.PdfError, RuntimeError):
            return False
        return (
            b"pdfaid:part" in payload
            and b"pdfaid:conformance" in payload
            and b"PDF Secure Redactor" in payload
        )

    for value in _reachable_containers(pdf.Root):
        if not isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
            continue
        if "/PieceInfo" in value:
            markers.add("/PieceInfo")
        if "/Metadata" in value and not is_required_pdfa_xmp(value["/Metadata"]):
            markers.add("/Metadata")
        if str(value.get("/Type", "")) == "/Metadata" and not is_required_pdfa_xmp(
            value
        ):
            markers.add("/Metadata")
    return sorted(markers)


def _reachable_image_xrefs(pdf: pikepdf.Pdf) -> set[int]:
    """Return xrefs of reachable Image XObjects, excluding storage streams."""

    xrefs: set[int] = set()
    for value in _reachable_containers(pdf.Root):
        if not isinstance(value, pikepdf.Stream):
            continue
        if str(value.get("/Subtype", "")) != "/Image":
            continue
        identity = _object_identity(value)
        if identity is not None and identity[0] > 0:
            xrefs.add(identity[0])
    return xrefs


def _scan_active_content(pdf: pikepdf.Pdf) -> tuple[int, int]:
    """Return counts of JavaScript/actions and embedded-file structures."""

    active = 0
    attachments = 0
    visited: set[tuple[int, int]] = set()

    def walk(value: Any) -> None:
        nonlocal active, attachments
        identity = _object_identity(value)
        if identity is not None:
            if identity in visited:
                return
            visited.add(identity)
        if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
            for key, child in value.items():
                key_name = str(key)
                if key_name in {"/JS", "/JavaScript", "/AA", "/OpenAction"}:
                    active += 1
                if key_name in {"/EmbeddedFiles", "/EmbeddedFile", "/EF", "/AF"}:
                    attachments += 1
                if key_name == "/S" and str(child) in {
                    "/JavaScript",
                    "/Launch",
                    "/SubmitForm",
                    "/ImportData",
                }:
                    active += 1
                walk(child)
        elif isinstance(value, pikepdf.Array):
            for child in value:
                walk(child)

    walk(pdf.Root)
    # A full rewrite should have removed unreachable dangerous objects as well.
    for obj in pdf.objects:
        walk(obj)
    return active, attachments


def _has_signatures(pdf: pikepdf.Pdf) -> bool:
    for obj in pdf.objects:
        if isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            if str(obj.get("/FT", "")) == "/Sig" or str(obj.get("/Type", "")) == "/Sig":
                return True
    return False


def _scan_optional_content(pdf: pikepdf.Pdf) -> int:
    count = 0
    for obj in pdf.objects:
        if not isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            continue
        if str(obj.get("/Type", "")) in {"/OCG", "/OCMD"}:
            count += 1
        count += sum(
            1
            for key in obj.keys()
            if str(key) in {"/OC", "/OCGs", "/OCMD", "/OCProperties"}
        )
    return count


def _orphan_objects(pdf: pikepdf.Pdf) -> list[Any]:
    """Return indirect objects not reachable from the current trailer graph."""

    reachable: set[tuple[int, int]] = set()

    def walk(value: Any) -> None:
        try:
            objgen = value.objgen
        except (AttributeError, ValueError):
            objgen = (0, 0)
        if objgen != (0, 0):
            if objgen in reachable:
                return
            reachable.add(objgen)

        if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
            for child in value.values():
                walk(child)
        elif isinstance(value, pikepdf.Array):
            for child in value:
                walk(child)

    walk(pdf.trailer)
    all_objects: dict[tuple[int, int], Any] = {}
    for obj in pdf.objects:
        objgen = getattr(obj, "objgen", (0, 0))
        if objgen == (0, 0):
            continue
        # Object and xref streams are storage infrastructure referenced by the
        # cross-reference table itself, not by the semantic trailer graph.
        object_type = (
            str(obj.get("/Type", ""))
            if isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream))
            else ""
        )
        if object_type in {"/ObjStm", "/XRef"}:
            continue
        all_objects[objgen] = obj
    return [all_objects[objgen] for objgen in all_objects.keys() - reachable]


def _orphan_object_count(pdf: pikepdf.Pdf) -> int:
    return len(_orphan_objects(pdf))


def _image_digests(
    document: fitz.Document,
    pdf: pikepdf.Pdf | None = None,
) -> tuple[set[bytes], int]:
    """Hash displayed images and every reachable indirect Image XObject."""

    digests: set[bytes] = set()
    displayed_xrefs: set[int] = set()
    for page in document:
        for info in page.get_image_info(hashes=True, xrefs=True):
            digest = info.get("digest")
            if digest:
                digests.add(bytes(digest))
            xref = info.get("xref")
            if isinstance(xref, int) and xref > 0:
                displayed_xrefs.add(xref)

    unreadable = 0
    if pdf is not None:
        for xref in sorted(_reachable_image_xrefs(pdf) - displayed_xrefs):
            try:
                pixmap = fitz.Pixmap(document, xref)
                digest = pixmap.digest
                if digest:
                    digests.add(bytes(digest))
                else:
                    unreadable += 1
            except (RuntimeError, ValueError, TypeError):
                unreadable += 1
    return digests, unreadable


def _image_materially_involves_area(
    image_rect: fitz.Rect,
    area_rect: fitz.Rect,
    *,
    minimum_coverage: float = 0.25,
) -> bool:
    """Return whether an image is materially involved in a redaction area.

    A mere edge contact is not enough: either rectangle's center must lie in
    the other, or their intersection must cover a meaningful fraction of one
    rectangle. Invalid geometry is treated as involved so verification fails
    closed instead of silently accepting an uncheckable image.
    """

    coordinates = (
        image_rect.x0,
        image_rect.y0,
        image_rect.x1,
        image_rect.y1,
        area_rect.x0,
        area_rect.y0,
        area_rect.x1,
        area_rect.y1,
    )
    if (
        not all(math.isfinite(value) for value in coordinates)
        or image_rect.is_empty
        or area_rect.is_empty
        or image_rect.is_infinite
        or area_rect.is_infinite
    ):
        return True

    overlap = image_rect & area_rect
    if overlap.is_empty:
        return False

    area_center = fitz.Point(
        (area_rect.x0 + area_rect.x1) / 2,
        (area_rect.y0 + area_rect.y1) / 2,
    )
    image_center = fitz.Point(
        (image_rect.x0 + image_rect.x1) / 2,
        (image_rect.y0 + image_rect.y1) / 2,
    )
    if area_center in image_rect or image_center in area_rect:
        return True

    overlap_area = overlap.get_area()
    area_coverage = overlap_area / area_rect.get_area()
    image_coverage = overlap_area / image_rect.get_area()
    return area_coverage >= minimum_coverage or image_coverage >= minimum_coverage


def _target_text_checks(
    input_path: Path | None,
    output_document: fitz.Document,
    areas: Sequence[RedactionArea],
    output_pdf: pikepdf.Pdf | None = None,
) -> tuple[SecurityCheck, SecurityCheck, list[str]]:
    region_evidence: list[str] = []
    search_evidence: list[str] = []
    region_locations: list[str] = []
    search_locations: list[str] = []
    warnings: list[str] = []
    region_failures = 0
    search_failures = 0
    compared = 0
    searched = 0
    source_document: fitz.Document | None = None

    if input_path is not None and input_path.is_file():
        try:
            source_document = fitz.open(input_path)
        except (fitz.FileDataError, RuntimeError):
            warnings.append(
                "Impossibile aprire il sorgente per il confronto del contenuto."
            )

    try:
        try:
            output_image_digests, unreadable_images = _image_digests(
                output_document,
                output_pdf,
            )
            if unreadable_images:
                region_failures += unreadable_images
                region_evidence.append(
                    f"{unreadable_images} immagini raggiungibili non verificabili"
                )
        except (RuntimeError, ValueError, TypeError):
            output_image_digests = set()
            region_failures += 1
            region_evidence.append("ispezione delle immagini di output non riuscita")

        for area in areas:
            if area.page_index >= output_document.page_count:
                region_failures += 1
                search_failures += 1
                region_evidence.append(
                    f"{_area_location(area)}: pagina mancante nell'output."
                )
                region_locations.append(_area_location(area))
                search_locations.append(_area_location(area))
                continue
            rect = fitz.Rect(area.rect)
            output_page = output_document.load_page(area.page_index)
            try:
                output_words = output_page.get_text("words", clip=rect)
                output_text = _normalise_text(output_page.get_text("text"))
                compared += 1
            except (RuntimeError, ValueError):
                region_failures += 1
                search_failures += 1
                region_evidence.append(
                    f"{_area_location(area)}: il contenuto di output non è "
                    "stato possibile verificare."
                )
                region_locations.append(_area_location(area))
                search_locations.append(_area_location(area))
                continue
            if output_words:
                region_failures += 1
                region_evidence.append(
                    f"{_area_location(area)}: {len(output_words)} parole sono "
                    "ancora estraibili nell'area oscurata."
                )
                region_locations.append(_area_location(area))

            if source_document is None or area.page_index >= source_document.page_count:
                search_failures += 1
                search_evidence.append(
                    f"{_area_location(area)}: confronto con il sorgente non disponibile."
                )
                search_locations.append(_area_location(area))
                continue
            source_page = source_document.load_page(area.page_index)
            try:
                source_words = [
                    str(word[4])
                    for word in source_page.get_text("words", clip=rect)
                    if len(word) > 4 and str(word[4]).strip()
                ]
                source_images = source_page.get_image_info(hashes=True, xrefs=True)
                searched += 1
            except (RuntimeError, ValueError, TypeError):
                search_failures += 1
                region_failures += 1
                search_evidence.append(
                    f"{_area_location(area)}: lettura del contenuto sorgente non riuscita."
                )
                search_locations.append(_area_location(area))
                region_locations.append(_area_location(area))
                continue

            for image in source_images:
                image_rect = fitz.Rect(image.get("bbox", (0, 0, 0, 0)))
                digest = image.get("digest")
                if (
                    digest
                    and _image_materially_involves_area(image_rect, rect)
                    and bytes(digest) in output_image_digests
                ):
                    region_failures += 1
                    region_evidence.append(
                        f"{_area_location(area)}: un'immagine del sorgente è "
                        "ancora recuperabile nell'output."
                    )
                    region_locations.append(_area_location(area))

            phrase = _normalise_text(" ".join(source_words))
            targets: set[str] = set()
            if len(phrase) >= 8:
                targets.add(phrase)
            for word in source_words:
                normalised = _normalise_text(word)
                if len(normalised) >= 8 or any(char.isdigit() for char in normalised):
                    targets.add(normalised)
            for target in targets:
                if target and target in output_text:
                    search_failures += 1
                    search_evidence.append(
                        f"{_area_location(area)}: impronta {_fingerprint(target)} "
                        "trovata; il testo coperto è ancora ricercabile o copiabile."
                    )
                    search_locations.append(_area_location(area))
    finally:
        if source_document is not None:
            source_document.close()

    region_skipped = compared == 0 or not areas
    region_check = SecurityCheck(
        key="recoverable_text_in_redactions",
        title="Testo recuperabile nelle aree oscurate",
        passed=region_failures == 0 and not region_skipped,
        weight=23,
        detail=(
            "Nessun testo estraibile nelle aree confermate."
            if region_failures == 0 and not region_skipped
            else (
                "Nessuna area disponibile per il confronto."
                if region_skipped
                else f"Contenuto recuperabile o non verificabile: {region_failures} rilievi."
            )
        ),
        severity="critical",
        evidence=region_evidence,
        locations=list(dict.fromkeys(region_locations)),
        skipped=region_skipped,
    )
    search_skipped = source_document is None or searched == 0 or not areas
    search_check = SecurityCheck(
        key="pdf_search_copy",
        title="Ricerca PDF e copia/incolla del testo bersaglio",
        passed=search_failures == 0 and not search_skipped,
        weight=8,
        detail=(
            "Nessuna impronta testuale bersaglio trovata nell'output."
            if search_failures == 0 and not search_skipped
            else (
                "Confronto sorgente non disponibile."
                if search_skipped
                else f"{search_failures} impronte testuali ancora ricercabili."
            )
        ),
        severity="critical",
        evidence=search_evidence,
        locations=list(dict.fromkeys(search_locations)),
        skipped=search_skipped,
    )
    return region_check, search_check, warnings


def _reader_primitives_checks(
    path: Path,
    fitz_document: fitz.Document | None,
    pike_document: pikepdf.Pdf | None,
) -> list[SecurityCheck]:
    structure_ok = pike_document is not None and len(pike_document.pages) > 0
    structure_detail = (
        "Catalogo, page tree e cross-reference leggibili dal parser qpdf."
        if structure_ok
        else "Struttura PDF non leggibile dal parser qpdf."
    )

    render_ok = False
    if fitz_document is not None and fitz_document.page_count > 0:
        try:
            page_indices = {0, fitz_document.page_count - 1}
            render_ok = all(
                (
                    (
                        pixmap := fitz_document[index].get_pixmap(
                            matrix=fitz.Matrix(0.25, 0.25),
                            alpha=False,
                            annots=False,
                        )
                    ).width
                    > 0
                    and pixmap.height > 0
                )
                for index in page_indices
            )
        except (RuntimeError, ValueError):
            render_ok = False

    geometry_ok = False
    if fitz_document is not None:
        try:
            geometry_ok = fitz_document.page_count > 0 and all(
                not page.rect.is_infinite
                and not page.rect.is_empty
                and math.isfinite(page.rect.width * page.rect.height)
                for page in fitz_document
            )
        except (RuntimeError, ValueError):
            geometry_ok = False

    return [
        SecurityCheck(
            key="qpdf_structure",
            title="Lettura della struttura con qpdf",
            passed=structure_ok,
            weight=4,
            detail=structure_detail,
            severity="critical",
            locations=[] if structure_ok else ["Catalogo, page tree e cross-reference"],
        ),
        SecurityCheck(
            key="mupdf_sample_rendering",
            title="Rendering campione con MuPDF",
            passed=render_ok,
            weight=4,
            detail=(
                "Pagine campione renderizzate correttamente con MuPDF."
                if render_ok
                else "Rendering delle pagine campione non riuscito."
            ),
            severity="critical",
            locations=[] if render_ok else ["Prima e ultima pagina"],
        ),
        SecurityCheck(
            key="page_box_geometry",
            title="Geometria delle pagine",
            passed=geometry_ok,
            weight=4,
            detail=(
                "Page box finite e coerenti su tutte le pagine."
                if geometry_ok
                else "Page box mancanti o non valide."
            ),
            severity="critical",
            locations=[] if geometry_ok else ["MediaBox/CropBox delle pagine"],
        ),
    ]


def verify_pdf(
    output_path: Path | str,
    *,
    input_path: Path | str | None = None,
    areas: Sequence[RedactionArea] = (),
    source_analysis: DocumentAnalysis | None = None,
) -> SecurityReport:
    """Run the security battery and return a weighted report from 0 to 100."""

    output = Path(output_path).expanduser().resolve()
    source = Path(input_path).expanduser().resolve() if input_path is not None else None
    if not output.is_file():
        raise FileNotFoundError(output)

    checks: list[SecurityCheck] = []
    warnings: list[str] = []
    fitz_document: fitz.Document | None = None
    pike_document: pikepdf.Pdf | None = None
    fitz_error = ""

    try:
        fitz_document = fitz.open(output)
        if fitz_document.needs_pass:
            fitz_error = "Il documento risultante è cifrato."
            fitz_document.close()
            fitz_document = None
    except (fitz.FileDataError, RuntimeError) as exc:
        fitz_error = type(exc).__name__

    try:
        pike_document = pikepdf.open(output)
    except (pikepdf.PdfError, OSError):
        pass

    no_redaction_workflow = (
        not areas
        and source is not None
        and source.is_file()
        and source_analysis is not None
    )
    if fitz_document is not None and no_redaction_workflow:
        region_check = SecurityCheck(
            key="recoverable_text_in_redactions",
            title="Testo recuperabile nelle aree oscurate",
            passed=True,
            weight=23,
            detail="Non applicabile: il piano non contiene aree di omissis.",
            severity="critical",
            skipped=True,
        )
        search_check = SecurityCheck(
            key="pdf_search_copy",
            title="Ricerca PDF e copia/incolla del testo bersaglio",
            passed=True,
            weight=8,
            detail="Non applicabile: nessun testo bersaglio da confrontare.",
            severity="critical",
            skipped=True,
        )
        target_warnings = []
    elif fitz_document is not None:
        region_check, search_check, target_warnings = _target_text_checks(
            source,
            fitz_document,
            areas,
            pike_document,
        )
    else:
        region_check = SecurityCheck(
            key="recoverable_text_in_redactions",
            title="Testo recuperabile nelle aree oscurate",
            passed=False,
            weight=23,
            detail=f"Output non analizzabile: {fitz_error}",
            severity="critical",
        )
        search_check = SecurityCheck(
            key="pdf_search_copy",
            title="Ricerca PDF e copia/incolla del testo bersaglio",
            passed=False,
            weight=8,
            detail="Output non analizzabile.",
            severity="critical",
        )
        target_warnings = []
    checks.extend((region_check, search_check))
    warnings.extend(target_warnings)

    annotation_count = 0
    annotation_locations: list[str] = []
    layer_count = 0
    if fitz_document is not None:
        annotation_issues: list[str] = []
        for page_index, page in enumerate(fitz_document):
            page_annotations = 0
            for _xref, _annotation in iter_safe_annotations(
                page,
                annotation_issues,
            ):
                annotation_count += 1
                page_annotations += 1
            try:
                widgets = len(list(page.widgets() or []))
                annotation_count += widgets
                page_annotations += widgets
            except (RuntimeError, ValueError):
                annotation_count += 1
                annotation_issues.append(
                    f"Campi modulo non verificabili a pagina {page_index + 1}."
                )
            if page_annotations:
                annotation_locations.append(
                    f"Pagina {page_index + 1}: "
                    f"{page_annotations} annotazioni o campi modulo"
                )
        if annotation_issues:
            annotation_count += len(annotation_issues)
            annotation_locations.extend(annotation_issues)
        try:
            layer_count = len(fitz_document.get_ocgs() or {})
        except (RuntimeError, AttributeError):
            layer_count = 0

    active_count = 0
    attachment_count = 0
    sensitive_metadata: list[str] = []
    structural_messages: list[str] = []
    orphan_count = 0
    signature_residue = False
    if pike_document is not None:
        active_count, attachment_count = _scan_active_content(pike_document)
        layer_count += _scan_optional_content(pike_document)
        if "/Annots" in pike_document.Root:
            annotation_count += 1
        sensitive_metadata = [
            str(key)
            for key, value in pike_document.docinfo.items()
            if str(value).strip()
        ]
        metadata_scan_failed = False
        try:
            sensitive_metadata.extend(_reachable_metadata_markers(pike_document))
        except (pikepdf.PdfError, RuntimeError, AttributeError, ValueError):
            metadata_scan_failed = True
            sensitive_metadata.append("/metadata-scan-failed")
        try:
            checker = getattr(pike_document, "check_pdf_syntax", None)
            structural_messages = list(checker()) if callable(checker) else []
            structural_messages.extend(pike_document.get_warnings())
        except (pikepdf.PdfError, RuntimeError) as exc:
            structural_messages = [type(exc).__name__]
        if metadata_scan_failed:
            structural_messages.append("metadata-scan-failed")
        try:
            orphan_count = _orphan_object_count(pike_document)
        except (pikepdf.PdfError, RuntimeError, AttributeError, ValueError):
            orphan_count = 1
            structural_messages.append("orphan-check-failed")
        signature_residue = _has_signatures(pike_document)
        try:
            attachment_count += len(pike_document.attachments)
        except (AttributeError, TypeError):
            pass
    else:
        active_count = attachment_count = 1
        structural_messages = ["parser-qpdf-non-disponibile"]
        orphan_count = 1

    revision_count = (
        2 if pike_document is not None and "/Prev" in pike_document.trailer else 1
    )
    expected_pages = source_analysis.page_count if source_analysis is not None else None
    page_count_ok = (
        fitz_document is not None
        and fitz_document.page_count > 0
        and (expected_pages is None or fitz_document.page_count == expected_pages)
    )
    pdfa_validation = None
    try:
        pdfa_validation = validate_pdfa_2b_structure(output)
        pdfa_ok = pdfa_validation.is_structurally_valid
        pdfa_evidence = [check.detail for check in pdfa_validation.failed_checks[:5]]
    except Exception as exc:
        pdfa_ok = False
        pdfa_evidence = [f"validazione non eseguibile: {type(exc).__name__}"]

    checks.extend(
        [
            SecurityCheck(
                key="pdfa_2b_conformance",
                title="PDF/A-2b (controllo strutturale interno)",
                passed=pdfa_ok,
                weight=8,
                detail=(
                    "Profilo dichiarato, struttura raster, XMP e profilo "
                    "colore verificati internamente."
                    if pdfa_ok
                    else "Il file non supera il controllo strutturale PDF/A-2b."
                ),
                severity="critical",
                evidence=pdfa_evidence,
                locations=[] if pdfa_ok else ["XMP, OutputIntent e pagine raster"],
            ),
            SecurityCheck(
                key="residual_annotations",
                title="Annotazioni residue",
                passed=annotation_count == 0,
                weight=6,
                detail=(
                    "Nessuna annotazione o widget residuo."
                    if annotation_count == 0
                    else f"{annotation_count} annotazioni o widget residui."
                ),
                evidence=annotation_locations,
                locations=annotation_locations,
            ),
            SecurityCheck(
                key="optional_layers",
                title="Layer opzionali",
                passed=layer_count == 0,
                weight=5,
                detail=(
                    "Nessun layer opzionale residuo."
                    if layer_count == 0
                    else f"{layer_count} strutture layer residue."
                ),
                evidence=(
                    [f"Strutture di livello opzionale rilevate: {layer_count}"]
                    if layer_count
                    else []
                ),
                locations=[]
                if layer_count == 0
                else ["Catalogo /OCProperties e risorse pagina"],
            ),
            SecurityCheck(
                key="javascript_actions",
                title="JavaScript e azioni automatiche",
                passed=active_count == 0,
                weight=9,
                detail=(
                    "Nessun contenuto attivo rilevato."
                    if active_count == 0
                    else f"{active_count} strutture attive rilevate."
                ),
                severity="critical",
                evidence=(
                    [f"Strutture JavaScript o azioni rilevate: {active_count}"]
                    if active_count
                    else []
                ),
                locations=[]
                if active_count == 0
                else ["Catalogo, pagine e dizionari azione"],
            ),
            SecurityCheck(
                key="embedded_files",
                title="Allegati incorporati",
                passed=attachment_count == 0,
                weight=8,
                detail=(
                    "Nessun allegato incorporato."
                    if attachment_count == 0
                    else f"{attachment_count} riferimenti ad allegati rilevati."
                ),
                severity="critical",
                evidence=(
                    [f"Riferimenti a file incorporati: {attachment_count}"]
                    if attachment_count
                    else []
                ),
                locations=[]
                if attachment_count == 0
                else ["Catalogo /Names, /AF e oggetti EmbeddedFile"],
            ),
            SecurityCheck(
                key="incremental_revisions",
                title="Revisioni incrementali",
                passed=revision_count == 1,
                weight=7,
                detail=(
                    "Un'unica revisione PDF riscritta integralmente."
                    if revision_count == 1
                    else "È presente una catena incrementale /Prev."
                ),
                evidence=[]
                if revision_count == 1
                else [
                    "Il trailer contiene /Prev: possono esistere revisioni precedenti."
                ],
                locations=[] if revision_count == 1 else ["Trailer PDF /Prev"],
            ),
            SecurityCheck(
                key="sensitive_metadata",
                title="Metadata sensibili",
                passed=not sensitive_metadata,
                weight=5,
                detail=(
                    "Nessun metadata sensibile rilevato."
                    if not sensitive_metadata
                    else f"{len(set(sensitive_metadata))} campi sensibili residui."
                ),
                evidence=(
                    [
                        "Campi o strutture metadata valorizzati: "
                        f"{len(set(sensitive_metadata))}",
                        *[
                            f"Campo/struttura: {name}"
                            for name in sorted(set(sensitive_metadata))[:12]
                        ],
                    ]
                    if sensitive_metadata
                    else []
                ),
                locations=[
                    f"Metadata documento: {name}"
                    for name in sorted(set(sensitive_metadata))[:12]
                ],
            ),
            SecurityCheck(
                key="structural_integrity",
                title="Integrità e oggetti orfani",
                passed=not structural_messages and orphan_count == 0 and page_count_ok,
                weight=6,
                detail=(
                    "Struttura coerente, page tree valido e nessun errore qpdf."
                    if not structural_messages and orphan_count == 0 and page_count_ok
                    else "Sono presenti errori strutturali o pagine mancanti."
                ),
                severity="critical",
                evidence=(
                    (
                        [f"segnalazioni qpdf: {len(structural_messages)}"]
                        if structural_messages
                        else []
                    )
                    + (
                        [f"oggetti non raggiungibili: {orphan_count}"]
                        if orphan_count
                        else []
                    )
                    + (
                        [
                            "Numero pagine diverso dal piano previsto "
                            f"({fitz_document.page_count if fitz_document else 0}/"
                            f"{expected_pages})."
                        ]
                        if not page_count_ok and expected_pages is not None
                        else []
                    )
                ),
                locations=(
                    ["Cross-reference e oggetti PDF"]
                    if structural_messages or orphan_count
                    else []
                )
                + (["Page tree"] if not page_count_ok else []),
            ),
            SecurityCheck(
                key="invalidated_signatures",
                title="Firme invalidate",
                passed=not signature_residue,
                weight=3,
                detail=(
                    "Nessuna firma residua presentata come valida."
                    if not signature_residue
                    else "Sono ancora presenti strutture di firma dopo la modifica."
                ),
                evidence=[]
                if not signature_residue
                else ["Rilevato almeno un campo o dizionario firma /Sig."],
                locations=[]
                if not signature_residue
                else ["Campi firma e dizionari /Sig"],
            ),
        ]
    )

    if source_analysis is not None and source_analysis.is_signed:
        warnings.append(
            "La firma del sorgente è stata rimossa: firmare nuovamente il PDF redatto."
        )
    if pdfa_ok:
        warnings.append(
            "PDF/A-2b: controllo strutturale interno superato; la validazione "
            "ISO indipendente con veraPDF non è stata eseguita dall'applicazione."
        )

    checks.extend(_reader_primitives_checks(output, fitz_document, pike_document))
    checks = [_enrich_check(check) for check in checks]
    score = sum(check.awarded_points for check in checks)
    report = SecurityReport(
        score=score,
        checks=checks,
        threshold=95,
        output_path=output,
        warnings=warnings,
        stats={
            "page_count": fitz_document.page_count if fitz_document is not None else 0,
            "file_size_bytes": output.stat().st_size,
            "checks_executed": sum(not check.skipped for check in checks),
            "sha256": _file_sha256(output),
            "pdfa_profile": "PDF/A-2b",
            "pdfa_structural_valid": pdfa_ok,
            "pdfa_validator": (
                pdfa_validation.validator
                if pdfa_validation is not None
                else "non-disponibile"
            ),
            "pdfa_externally_validated": (
                pdfa_validation.externally_validated
                if pdfa_validation is not None
                else False
            ),
            "pdfa_verified_conformance": (
                pdfa_validation.verified_conformance
                if pdfa_validation is not None
                else False
            ),
        },
    )

    if fitz_document is not None:
        fitz_document.close()
    if pike_document is not None:
        pike_document.close()
    return report
