from enum import StrEnum


class ImportPreviewState(StrEnum):
    NEW = "NEW"
    SAME = "SAME"
    CONFLICT = "CONFLICT"
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"
    # Bundle v2 per-artifact payload integrity failure (SHA-256 mismatch against
    # manifest.json). The archive structure is intact and every other artifact
    # stays importable, so this state must not block them like UNKNOWN/ERROR.
    INVALID = "INVALID"


class ImportIntakeMode(StrEnum):
    UPLOAD = "upload"
    INCOMING = "incoming"
