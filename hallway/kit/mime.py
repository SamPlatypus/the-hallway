"""What kind of data a file contains, by its name and its content.

The module ``mimetypes`` of the standard library also reads the tables of the
system, which differ from phone to phone, and takes longer to import.
"""

from __future__ import annotations

_TYPES = {
    "text/plain": "txt text log ini conf cfg properties org rst tex",
    "text/markdown": "md markdown",
    "text/csv": "csv",
    "text/tab-separated-values": "tsv",
    "text/html": "html htm",
    "text/css": "css",
    "text/javascript": "js mjs",
    "text/x-python": "py",
    "text/x-shellscript": "sh bash",
    "text/x-java": "java",
    "text/x-kotlin": "kt",
    "text/x-c": "c h cpp hpp",
    "text/calendar": "ics",
    "text/vcard": "vcf",
    "text/vtt": "vtt",
    "application/x-subrip": "srt",
    "application/json": "json geojson",
    "application/jsonl": "jsonl ndjson",
    "application/xml": "xml gpx kml",
    "application/yaml": "yaml yml",
    "application/toml": "toml",
    "application/sql": "sql",
    "image/svg+xml": "svg",
    "image/jpeg": "jpg jpeg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/avif": "avif",
    "image/heic": "heic",
    "image/bmp": "bmp",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/ogg": "ogg opus oga",
    "audio/flac": "flac",
    "audio/wav": "wav",
    "audio/aac": "aac",
    "audio/amr": "amr",
    "video/mp4": "mp4 m4v",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/3gpp": "3gp",
    "video/quicktime": "mov",
    "application/pdf": "pdf",
    "application/epub+zip": "epub",
    "application/zip": "zip",
    "application/gzip": "gz tgz",
    "application/x-tar": "tar",
    "application/x-7z-compressed": "7z",
    "application/vnd.android.package-archive": "apk",
    "application/vnd.sqlite3": "db sqlite sqlite3",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.oasis.opendocument.text": "odt",
    "application/vnd.oasis.opendocument.spreadsheet": "ods",
    "application/octet-stream": "bin gguf so dex",
}
_BY_ENDING = {ending: kind for kind, endings in _TYPES.items() for ending in endings.split()}
_BEGINNINGS = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF8": "image/gif",
    b"OggS": "audio/ogg",
    b"ID3": "audio/mpeg",
    b"\xff\xfb": "audio/mpeg",
    b"fLaC": "audio/flac",
    b"%PDF-": "application/pdf",
}
#: Types that are text although their name does not begin with ``text/``.
_TEXT = ("json", "jsonl", "xml", "yaml", "toml", "sql", "x-subrip", "javascript")
#: How much of a file decides whether it is text.
_HEAD = 8192


def by_name(name: str) -> str | None:
    """The type that belongs to the ending of a file name."""
    return _BY_ENDING.get(name.rpartition(".")[2].lower()) if "." in name else None


def by_content(data: bytes) -> str | None:
    """The type of data that begins like this, if it is a picture, a sound or a PDF."""
    for start, kind in _BEGINNINGS.items():
        if data.startswith(start):
            return kind
    if data[:4] == b"RIFF":
        return {b"WEBP": "image/webp", b"WAVE": "audio/wav"}.get(data[8:12])
    return None


def is_text(mime_type: str) -> bool:
    """Whether data of this type can be read as text."""
    kind, _, name = mime_type.partition(";")[0].strip().lower().partition("/")
    return kind == "text" or name in _TEXT or name.endswith(("+json", "+xml", "+yaml"))


def decode(data: bytes, *, partial: bool = False) -> str | None:
    """The text in a file, or None if it is something else.

    ``partial`` says that the data may end in the middle of a character.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    head = data[:_HEAD]
    if b"\0" in head:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if partial and exc.reason == "unexpected end of data":
            return data[: exc.start].decode("utf-8-sig")
    # Either an old text file or binary data, which has many control characters.
    odd = sum(byte < 32 and byte not in b"\t\n\f\r\x1b" for byte in head)
    return None if odd * 50 > len(head) else data.decode("cp1252", "replace")
