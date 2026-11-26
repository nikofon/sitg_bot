"""Bounded Anki deck-package (.apkg) codec.

Reads and writes the legacy Anki package layout, targeting compatible Anki importers:
a ZIP archive whose ``collection.anki2``/``collection.anki21`` entry is a SQLite
schema-11 collection, plus a JSON-object ``media`` manifest mapping numeric zip
entry names to media filenames. The schema DDL and manifest shape mirror the
Ankitects Anki public source (``anki/storage.py`` schema 11; legacy media map).
No Anki server, plugin or new dependency is involved; archives, databases,
HTML and media are untrusted data and are never executed, rendered or fetched.
"""

import hashlib
import html
import io
import json
import re
import sqlite3
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser

# Bounds shared by import and export; honest rejections, never silent truncation.
MAX_PACKAGE_BYTES = 4 * 1024 * 1024
MAX_COLLECTION_BYTES = 64 * 1024 * 1024
MAX_MEDIA_ENTRY_BYTES = 8 * 1024 * 1024
MAX_MEDIA_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_MEDIA_TOTAL_BYTES = 32 * 1024 * 1024
MAX_IMPORT_NOTES = 2000
MAX_EXPORT_NOTES = 10000
MAX_EXPORT_PACKAGE_BYTES = 32 * 1024 * 1024

# Legacy2 exports may include an intentionally dummy Legacy1 collection.
SUPPORTED_COLLECTIONS = ("collection.anki21", "collection.anki2")
UNSUPPORTED_COLLECTIONS = ("collection.anki21b",)
SOUND_TAG = re.compile(r"\[sound:[^\]]*\]")


class AnkiPackageError(ValueError):
    """Stable, user-facing package failure; never carries archive content."""

    def __init__(self, message: str, *, reason: str = "invalid_package") -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ParsedNote:
    """One imported note: plain field texts, tags and package media references."""

    guid: str
    fields: tuple[str, ...]
    tags: tuple[str, ...]
    sound_count: int
    field_names: tuple[str, ...] = ()
    image_sources: tuple[str, ...] = ()
    links: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class AnkiPackage:
    """Parsed legacy package content; media bytes are read on demand, bounded."""

    notes: tuple[ParsedNote, ...]
    skipped: dict[str, int] = field(default_factory=dict)
    media: dict[str, str] = field(default_factory=dict)
    _archive: zipfile.ZipFile | None = None
    _media_indices: dict[str, str] = field(default_factory=dict)

    def media_bytes(self, name: str, limit: int = MAX_MEDIA_ENTRY_BYTES) -> bytes | None:
        """Return bounded media bytes for a manifest filename, or None when absent."""
        if self._archive is None:
            return None
        index = self._media_indices.get(name)
        if index is None:
            return None
        try:
            info = self._archive.getinfo(index)
            if info.file_size > limit:
                return None
            with self._archive.open(index) as handle:
                data = handle.read(limit + 1)
        except (
            KeyError, zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError, zlib.error,
        ):
            return None
        return data if len(data) <= limit else None


class _TextExtractor(HTMLParser):
    """Convert untrusted Anki field HTML to plain text; nothing is executed."""

    BLOCK_TAGS = {
        "p", "div", "br", "li", "tr", "table", "section", "article", "blockquote",
        "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "dl", "dd", "dt", "figure",
        "figcaption",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)

    def text(self) -> str:
        lines = [line.strip() for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line)


class _LinkExtractor(HTMLParser):
    """Collect bounded http(s) anchors and image sources from untrusted HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.images: list[str] = []
        self._seen_links: set[str] = set()
        self._href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a":
            self._href = attributes.get("href") or ""
            self._link_text = []
        elif tag == "img":
            source = attributes.get("src") or ""
            if source and not any(character.isspace() for character in source):
                self.images.append(source)
        elif tag == "br" and self._href is not None:
            self._link_text.append(" ")

    def handle_data(self, data):
        if self._href is not None:
            self._link_text.append(data)

    def handle_endtag(self, tag):
        if tag != "a" or self._href is None:
            return
        text = " ".join("".join(self._link_text).split())
        href = self._href
        self._href = None
        if (
            href.startswith(("http://", "https://"))
            and len(href) <= 2000
            and not any(character.isspace() for character in href)
        ) and href not in self._seen_links:
            self._seen_links.add(href)
            self.links.append((href, text))


def _field_parts(value: str) -> tuple[str, tuple[tuple[str, str], ...], tuple[str, ...], int]:
    """Return plain text, anchors, image sources and stripped sound count for a field."""
    sound_count = len(SOUND_TAG.findall(value))
    stripped = SOUND_TAG.sub(" ", value)
    text_parser = _TextExtractor()
    text_parser.feed(stripped)
    link_parser = _LinkExtractor()
    link_parser.feed(stripped)
    return (
        text_parser.text(),
        tuple(link_parser.links),
        tuple(link_parser.images),
        sound_count,
    )


def read_package(data: bytes) -> AnkiPackage:
    """Parse a legacy package; corrupt compression/CRC errors are safe user failures."""
    try:
        return _read_package(data)
    except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError, zlib.error) as error:
        raise AnkiPackageError("Anki package archive is malformed") from error


def _read_package(data: bytes) -> AnkiPackage:
    if not 1 <= len(data) <= MAX_PACKAGE_BYTES:
        raise AnkiPackageError("Anki package must be between 1 byte and 4 MiB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, RuntimeError, OSError) as error:
        raise AnkiPackageError("File is not a valid Anki package archive") from error
    if any(info.flag_bits & 0x1 for info in archive.infolist()):
        raise AnkiPackageError("Encrypted Anki packages are not supported")
    names = archive.namelist()
    if len(set(names)) != len(names):
        raise AnkiPackageError("Anki package has ambiguous duplicate entries")
    if any(name in UNSUPPORTED_COLLECTIONS for name in names):
        raise AnkiPackageError(
            "This package uses the newest Anki format; re-export it with "
            "'support older Anki versions'", reason="unsupported",
        )
    collection = next((name for name in SUPPORTED_COLLECTIONS if name in names), None)
    if collection is None:
        raise AnkiPackageError("Anki package does not contain a supported collection")
    info = archive.getinfo(collection)
    if info.file_size > MAX_COLLECTION_BYTES:
        raise AnkiPackageError("Anki package collection is too large")
    with archive.open(collection) as handle:
        database = handle.read(MAX_COLLECTION_BYTES + 1)
    if len(database) > MAX_COLLECTION_BYTES:
        raise AnkiPackageError("Anki package collection is too large")
    notes, models = _read_collection(database)
    media = _read_media_manifest(archive)
    parsed: list[ParsedNote] = []
    skipped: dict[str, int] = {}
    for note in notes:
        if not all(
            isinstance(note[index], str) and "\x00" not in note[index] for index in (1, 5, 6)
        ):
            skipped["invalid_notes"] = skipped.get("invalid_notes", 0) + 1
            continue
        model = models.get(note[2])
        if model is None:
            skipped["unknown_model_notes"] = skipped.get("unknown_model_notes", 0) + 1
            continue
        fields = tuple(note[6].split("\x1f"))
        parts = tuple(_field_parts(value) for value in fields)
        # Cloze markup stays literal text; template semantics never apply on import.
        images = list(dict.fromkeys(source for _, _, sources, _ in parts for source in sources))
        links: list[tuple[str, str]] = []
        seen_links: set[str] = set()
        for _, anchors, _, _ in parts:
            for url, title in anchors:
                if url not in seen_links:
                    seen_links.add(url)
                    links.append((url, title))
        parsed.append(
            ParsedNote(
                guid=note[1],
                fields=tuple(part[0] for part in parts),
                tags=tuple(tag for tag in note[5].replace("\u3000", " ").split(" ") if tag),
                sound_count=sum(part[3] for part in parts),
                field_names=tuple(value.get("name", "") for value in model.get("flds", [])),
                image_sources=tuple(images),
                links=tuple(links),
            )
        )
    if not parsed and not notes:
        raise AnkiPackageError("Anki package contains no notes")
    return AnkiPackage(
        tuple(parsed), {key: value for key, value in skipped.items() if value},
        media, archive, {filename: index for index, filename in media.items()},
    )


def _read_media_manifest(archive: zipfile.ZipFile) -> dict[str, str]:
    if "media" not in archive.namelist():
        return {}
    info = archive.getinfo("media")
    if info.file_size > MAX_MEDIA_MANIFEST_BYTES:
        raise AnkiPackageError("Anki package media manifest is too large")
    with archive.open("media") as handle:
        raw = handle.read(MAX_MEDIA_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MEDIA_MANIFEST_BYTES:
        raise AnkiPackageError("Anki package media manifest is too large")
    try:
        manifest = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise AnkiPackageError("Anki package media manifest is malformed") from error
    if not isinstance(manifest, dict):
        raise AnkiPackageError("Anki package media manifest is malformed")
    media: dict[str, str] = {}
    filenames: set[str] = set()
    for index, filename in manifest.items():
        if not isinstance(index, str) or not index.isdigit() or not isinstance(filename, str):
            raise AnkiPackageError("Anki package media manifest is malformed")
        if filename in filenames:
            raise AnkiPackageError("Anki package media manifest has duplicate filenames")
        filenames.add(filename)
        media[index] = filename
    return media


def _read_collection(database: bytes) -> tuple[list[tuple], dict[int, dict]]:
    """Read notes and models from a schema-11 collection, read-only."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.deserialize(database)
        connection.execute("PRAGMA query_only = ON")
        # Only concrete tables are accepted: uploaded views/triggers are not a query API.
        tables = dict(connection.execute(
            "SELECT name, type FROM sqlite_master WHERE name IN ('col', 'notes')"
        ))
        if tables != {"col": "table", "notes": "table"}:
            raise AnkiPackageError("Anki package collection is malformed")
        connection.set_progress_handler(lambda: 1, 1_000_000)
        header = connection.execute("select ver, models from col").fetchone()
        if header is None or header[0] != 11:
            raise AnkiPackageError("Anki collection schema is unsupported", reason="unsupported")
        rows = connection.execute(
            "select id, guid, mid, mod, usn, tags, flds, sfld, csum, flags, data from notes "
            "LIMIT ?", (MAX_IMPORT_NOTES + 1,),
        ).fetchall()
        if len(rows) > MAX_IMPORT_NOTES:
            raise AnkiPackageError(
                f"Anki package has more than {MAX_IMPORT_NOTES} notes; split the deck"
            )
        models_json = header[1]
    except sqlite3.DatabaseError as error:
        raise AnkiPackageError("Anki package collection is malformed") from error
    finally:
        connection.close()
    try:
        models = json.loads(models_json) if models_json else {}
    except (ValueError, TypeError, RecursionError) as error:
        raise AnkiPackageError("Anki package collection is malformed") from error
    if not isinstance(models, dict):
        raise AnkiPackageError("Anki package collection is malformed")
    try:
        validated = {}
        for key, model in models.items():
            if not isinstance(model, dict) or not isinstance(model.get("flds", []), list):
                raise ValueError("Invalid model")
            if any(
                not isinstance(value, dict) or not isinstance(value.get("name", ""), str)
                for value in model.get("flds", [])
            ):
                raise ValueError("Invalid field")
            for value in model.get("flds", []):
                name = value.get("name", "")
                if "\x00" in name:
                    raise ValueError("Invalid field")
                name.encode("utf-8")
            validated[int(key)] = model
    except (ValueError, TypeError) as error:
        raise AnkiPackageError("Anki package collection is malformed") from error
    return rows, validated


# Export side
######################################################################

SCHEMA_11_DDL = """
create table if not exists col (
    id              integer primary key,
    crt             integer not null,
    mod             integer not null,
    scm             integer not null,
    ver             integer not null,
    dty             integer not null,
    usn             integer not null,
    ls              integer not null,
    conf            text not null,
    models          text not null,
    decks           text not null,
    dconf           text not null,
    tags            text not null
);

create table if not exists notes (
    id              integer primary key,   /* 0 */
    guid            text not null,         /* 1 */
    mid             integer not null,      /* 2 */
    mod             integer not null,      /* 3 */
    usn             integer not null,      /* 4 */
    tags            text not null,         /* 5 */
    flds            text not null,         /* 6 */
    sfld            integer not null,      /* 7 */
    csum            integer not null,      /* 8 */
    flags           integer not null,      /* 9 */
    data            text not null          /* 10 */
);

create table if not exists cards (
    id              integer primary key,   /* 0 */
    nid             integer not null,      /* 1 */
    did             integer not null,      /* 2 */
    ord             integer not null,      /* 3 */
    mod             integer not null,      /* 4 */
    usn             integer not null,      /* 5 */
    type            integer not null,      /* 6 */
    queue           integer not null,      /* 7 */
    due             integer not null,      /* 8 */
    ivl             integer not null,      /* 9 */
    factor          integer not null,      /* 10 */
    reps            integer not null,      /* 11 */
    lapses          integer not null,      /* 12 */
    left            integer not null,      /* 13 */
    odue            integer not null,      /* 14 */
    odid            integer not null,      /* 15 */
    flags           integer not null,      /* 16 */
    data            text not null          /* 17 */
);

create table if not exists revlog (
    id              integer primary key,
    cid             integer not null,
    usn             integer not null,
    ease            integer not null,
    ivl             integer not null,
    lastIvl         integer not null,
    factor          integer not null,
    time            integer not null,
    type            integer not null
);

create table if not exists graves (
    usn             integer not null,
    oid             integer not null,
    type            integer not null
);
"""

SCHEMA_11_INDEXES = """
create index if not exists ix_notes_usn on notes (usn);
create index if not exists ix_cards_usn on cards (usn);
create index if not exists ix_revlog_usn on revlog (usn);
create index if not exists ix_cards_nid on cards (nid);
create index if not exists ix_cards_sched on cards (did, queue, due);
create index if not exists ix_revlog_cid on revlog (cid);
create index if not exists ix_notes_csum on notes (csum);
"""

COLLECTION_CONF = {
    "activeDecks": [1],
    "curDeck": 1,
    "newSpread": 0,
    "collapseTime": 1200,
    "timeLim": 0,
    "estTimes": True,
    "dueCounts": True,
    "curModel": None,
    "nextPos": 1,
    "sortType": "noteFld",
    "sortBackwards": False,
    "addToCur": True,
    "dayLearnFirst": False,
}

DEFAULT_DECK_CONFIG = {
    "name": "Default",
    "new": {"delays": [1, 10], "ints": [1, 4, 7], "initialFactor": 2500,
            "separate": True, "order": 0, "perDay": 20, "bury": False},
    "lapse": {"delays": [10], "mult": 0, "minInt": 1, "leechFails": 8, "leechAction": 0},
    "rev": {"perDay": 200, "ease4": 1.3, "fuzz": 0.05, "minSpace": 1, "ivlFct": 1,
            "maxIvl": 36500, "bury": False, "hardFactor": 1.2},
    "maxTaken": 60,
    "timer": 0,
}

MODEL_CSS = (
    ".card {\n font-family: arial;\n font-size: 20px;\n text-align: center;\n"
    " color: black;\n background-color: white;\n}\n"
)


def export_model(model_id: int, now_seconds: int) -> dict:
    """A Basic-style model with Front/Back fields; matches Anki's legacy shape."""
    return {
        "id": model_id,
        "name": "SITG Fact",
        "type": 0,
        "mod": now_seconds,
        "usn": 0,
        "sortf": 0,
        "did": 1,
        "tmpls": [{
            "name": "Card 1", "ord": 0, "qfmt": "{{Front}}",
            "afmt": "{{FrontSide}}\n\n<hr id=answer>\n\n{{Back}}",
            "bqfmt": "", "bafmt": "", "id": None,
        }],
        "flds": [
            {"name": "Front", "ord": 0, "sticky": False, "rtl": False,
             "font": "Arial", "size": 20, "media": []},
            {"name": "Back", "ord": 1, "sticky": False, "rtl": False,
             "font": "Arial", "size": 20, "media": []},
        ],
        "css": MODEL_CSS,
        "latexPre": (
            "\\documentclass[12pt]{article}\n\\special{papersize=3in,5in}\n"
            "\\usepackage[utf8]{inputenc}\n\\usepackage{amssymb,amsmath}\n"
            "\\pagestyle{empty}\n\\setlength{\\parindent}{0in}\n\\begin{document}\n"
        ),
        "latexPost": "\\end{document}",
        "req": [[0, "any", [0]]],
        "tags": [],
        "vers": [],
    }


@dataclass(frozen=True, slots=True)
class ExportNote:
    """One exported note: rendered field HTML, plain sort text, tags and media."""

    guid: str
    front_html: str
    back_html: str
    sort_text: str
    tags: tuple[str, ...]
    created_ms: int
    media: tuple[tuple[str, bytes], ...] = ()


def _assign_note_ids(notes: tuple[ExportNote, ...]) -> list[int]:
    """Unique increasing note ids from creation times, by deck position."""
    order = sorted(range(len(notes)), key=lambda index: (notes[index].created_ms, index))
    ids = [0] * len(notes)
    current = 0
    for index in order:
        current = max(current + 2, max(notes[index].created_ms, 1))
        ids[index] = current
    return ids


def build_package(notes: tuple[ExportNote, ...], deck_name: str) -> bytes:
    """Write a schema-11 Legacy1 (.apkg) deck package; client acceptance is separate."""
    if not notes:
        raise AnkiPackageError("Nothing to export")
    if len(notes) > MAX_EXPORT_NOTES:
        raise AnkiPackageError(f"Export accepts at most {MAX_EXPORT_NOTES} facts")
    # Re-exported edited notes must have a current modification time, not their birth time.
    now_ms = int(time.time() * 1000)
    now_seconds = now_ms // 1000
    model_id = 1607392311691
    deck_id = 1794433994000
    model = export_model(model_id, now_seconds)

    def deck(identity: int, name: str) -> dict:
        return {
            "id": identity, "name": name, "mod": now_seconds, "usn": 0,
            "lrnToday": [0, 0], "revToday": [0, 0], "newToday": [0, 0],
            "timeToday": [0, 0], "collapsed": False, "browserCollapsed": False,
            "desc": "", "dyn": 0, "conf": 1, "extendNew": 10, "extendRev": 50,
        }

    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(SCHEMA_11_DDL)
        connection.execute("PRAGMA legacy_file_format = 0")
        connection.execute(
            "insert into col values (1, ?, ?, ?, 11, 0, 0, 0, ?, ?, ?, ?, '{}')",
            (
                now_seconds - now_seconds % 86400,
                now_seconds,
                now_ms,
                json.dumps(COLLECTION_CONF),
                json.dumps({str(model_id): model}),
                json.dumps({"1": deck(1, "Default"), str(deck_id): deck(deck_id, deck_name)}),
                json.dumps({"1": DEFAULT_DECK_CONFIG}),
            ),
        )
        manifest: dict[str, str] = {}
        media_entries: list[tuple[str, bytes]] = []
        media_filenames: set[str] = set()
        media_bytes = 0
        note_ids = _assign_note_ids(notes)
        for position, note in enumerate(notes):
            note_id = note_ids[position]
            connection.execute(
                "insert into notes values (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    note_id, note.guid, model_id, now_seconds, 0,
                    (" " + " ".join(note.tags) + " ") if note.tags else "",
                    "\x1f".join((note.front_html, note.back_html)),
                    note.sort_text,
                    int(hashlib.sha1(note.sort_text.encode()).hexdigest()[:8], 16),
                    0, "",
                ),
            )
            connection.execute(
                "insert into cards values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (note_id + 1, note_id, deck_id, 0, now_seconds, 0, 0, 0,
                 position + 1, 0, 0, 0, 0, 0, 0, 0, 0, ""),
            )
            for filename, data in note.media:
                if filename in media_filenames:
                    continue
                media_filenames.add(filename)
                media_bytes += len(data)
                if media_bytes > MAX_MEDIA_TOTAL_BYTES:
                    raise AnkiPackageError("Exported media exceeds the 32 MiB limit")
                index = str(len(manifest))
                manifest[index] = filename
                media_entries.append((index, data))
        connection.executescript(SCHEMA_11_INDEXES)
        database = connection.serialize()
    finally:
        connection.close()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        archive.writestr("collection.anki2", database)
        archive.writestr("media", json.dumps(manifest))
        for index, data in media_entries:
            archive.writestr(index, data)
            if buffer.tell() > MAX_EXPORT_PACKAGE_BYTES:
                raise AnkiPackageError("Exported package exceeds the 32 MiB limit")
    package = buffer.getvalue()
    if len(package) > MAX_EXPORT_PACKAGE_BYTES:
        raise AnkiPackageError("Exported package exceeds the 32 MiB limit")
    return package


def escape_text(text: str) -> str:
    """Render fact text as HTML without ever interpreting it as markup."""
    return html.escape(text).replace("\n", "<br>")
