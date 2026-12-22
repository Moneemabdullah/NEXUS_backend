"""Phase 6 document import: Telegram photos/PDFs/text → normalized schedule rows.

The pipeline (download → sniff → extract → validate → normalize → dedupe → store) runs
inside the request that received the document; nothing outlives it. Raw bytes and extracted
text are never stored: only the normalized rows in ``document_imports`` /
``document_import_items`` survive. Everything that came out of a document is untrusted data.
"""
