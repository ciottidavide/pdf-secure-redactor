"""PDF analysis and irreversible transformation primitives."""

from pdf_secure_redactor.pdf.analyzer import analyze_document
from pdf_secure_redactor.pdf.detector import detect_redactions
from pdf_secure_redactor.pdf.pdfa import (
    PdfAConversionError,
    PdfAConversionResult,
    PdfAValidationCheck,
    PdfAValidationResult,
    convert_to_pdfa_2b,
    validate_pdfa_2b_structure,
)
from pdf_secure_redactor.pdf.redactor import redact_document

__all__ = [
    "PdfAConversionError",
    "PdfAConversionResult",
    "PdfAValidationCheck",
    "PdfAValidationResult",
    "analyze_document",
    "convert_to_pdfa_2b",
    "detect_redactions",
    "redact_document",
    "validate_pdfa_2b_structure",
]
