"""Bounded Anki .apkg codec: schema conformance, mapping and honest rejections."""

import hashlib
import io
import json
import sqlite3
import zipfile

import pytest

from sitg_bot.services.anki_apkg import (
    MAX_IMPORT_NOTES,
    AnkiPackageError,
    ExportNote,
    build_package,
    escape_text,
    read_package,
)


def note(guid="guid", title="Title", body="Body", tags=("history",), created_ms=1700000000000):
    return ExportNote(
        guid=guid,
        front_html=escape_text(title),
        back_html=escape_text(body),
        sort_text=title,
        tags=tags,
        created_ms=created_ms,
    )


def package_bytes(notes, deck="SITG Knowledge Library"):
    return build_package(tuple(notes), deck)


def open_collection(package: bytes) -> sqlite3.Connection:
    archive = zipfile.ZipFile(io.BytesIO(package))
    connection = sqlite3.connect(":memory:")
    connection.deserialize(archive.read("collection.anki2"))
    return connection


def test_export_conforms_to_anki_schema_11_and_legacy_media_manifest():
    data = package_bytes(
        [note(), note("guid2", "Second", "Body two", ("russia", "usa"), 1700000000001)]
    )
    archive = zipfile.ZipFile(io.BytesIO(data))
    assert archive.namelist() == ["collection.anki2", "media"]
    manifest = json.loads(archive.read("media"))
    assert manifest == {}
    connection = open_collection(data)
    col = connection.execute("select * from col").fetchone()
    assert col[4] == 11  # ver
    models = json.loads(col[9])
    model = next(iter(models.values()))
    assert model["name"] == "SITG Fact"
    assert [field["name"] for field in model["flds"]] == ["Front", "Back"]
    assert model["tmpls"][0]["qfmt"] == "{{Front}}"
    decks = json.loads(col[10])
    assert sorted(item["name"] for item in decks.values()) == ["Default", "SITG Knowledge Library"]
    notes = connection.execute("select guid, tags, flds, sfld, csum from notes").fetchall()

    assert notes[0][1] == " history "
    assert notes[0][2] == "Title\x1fBody"
    assert notes[0][3] == "Title"
    assert notes[0][4] == int(hashlib.sha1(b"Title").hexdigest()[:8], 16)
    cards = connection.execute("select nid, did, ord, queue, type from cards").fetchall()
    assert all(row[1] != 1 and row[2] == 0 and row[3] == 0 and row[4] == 0 for row in cards)
    tables = {
        row[0]
        for row in connection.execute("select name from sqlite_master where type='table'")
    }
    assert {"col", "notes", "cards", "revlog", "graves"} <= tables


def test_roundtrip_preserves_text_tags_links_and_media():
    image = b"\x89PNG\r\n\x1a\n" + b"payload" * 4
    data = build_package(
        (
            ExportNote(
                guid="g",
                front_html=escape_text("Capital & <City>"),
                back_html=escape_text("Line one\nLine & two")
                + '<br><a href="https://example.org/x">Docs</a>'
                + '<br><img src="sitg-1.png">',
                sort_text="Capital & <City>",
                tags=("History", "RUSSIA"),
                created_ms=1700000000000,
                media=(("sitg-1.png", image),),
            ),
        ),
        "SITG Knowledge Library",
    )
    archive = zipfile.ZipFile(io.BytesIO(data))
    assert json.loads(archive.read("media")) == {"0": "sitg-1.png"}
    assert archive.read("0") == image
    package = read_package(data)
    assert len(package.notes) == 1
    parsed = package.notes[0]
    assert parsed.fields[0] == "Capital & <City>"
    assert parsed.fields[1] == "Line one\nLine & two\nDocs"
    assert parsed.tags == ("History", "RUSSIA")
    assert parsed.links == (("https://example.org/x", "Docs"),)
    assert parsed.image_sources == ("sitg-1.png",)
    assert package.media_bytes("sitg-1.png") == image


def test_read_rejects_non_zip_and_unsupported_packages():
    with pytest.raises(AnkiPackageError):
        read_package(b"not a zip at all")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("collection.anki21b", b"zstd data")
        archive.writestr("collection.anki2", b"dummy older-client warning")
        archive.writestr("media", "{}")
    with pytest.raises(AnkiPackageError, match="newest Anki format"):
        read_package(buffer.getvalue())
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("unrelated.txt", "no collection")
    with pytest.raises(AnkiPackageError, match="supported collection"):
        read_package(buffer.getvalue())


def test_read_rejects_encrypted_entries_and_oversized_packages(monkeypatch):
    data = package_bytes([note()])
    original = zipfile.ZipFile.infolist

    def encrypted_infolist(self):
        entries = original(self)
        for entry in entries:
            entry.flag_bits |= 0x1
        return entries

    monkeypatch.setattr(zipfile.ZipFile, "infolist", encrypted_infolist)
    with pytest.raises(AnkiPackageError, match="Encrypted"):
        read_package(data)
    with pytest.raises(AnkiPackageError, match="4 MiB"):
        read_package(b"x" * (4 * 1024 * 1024 + 1))


def test_read_rejects_note_count_above_import_bound():
    data = package_bytes([note(f"g{i}", f"T{i}", "B", (), 1700000000000 + i)
                          for i in range(MAX_IMPORT_NOTES)])
    parsed = read_package(data)
    assert len(parsed.notes) == MAX_IMPORT_NOTES
    more = package_bytes(
        [note(f"g{i}", f"T{i}", "B", (), 1700000000000 + i)
         for i in range(MAX_IMPORT_NOTES + 1)]
    )
    with pytest.raises(AnkiPackageError, match="split the deck"):
        read_package(more)


def test_html_conversion_keeps_structure_and_reports_sounds_and_cloze_markup():
    data = build_package(
        (
            ExportNote(
                guid="c",
                front_html="What year was {{c1::1848}}?",
                back_html="Line<br>two &amp; more<div>[sound:a.mp3] tail</div>",
                sort_text="What year was {{c1::1848}}?",
                tags=(),
                created_ms=1700000000000,
            ),
        ),
        "d",
    )
    parsed = read_package(data)
    assert parsed.notes[0].fields[0] == "What year was {{c1::1848}}?"
    assert parsed.notes[0].fields[1] == "Line\ntwo & more\ntail"
    assert parsed.notes[0].sound_count == 1


def test_export_rejects_empty_and_oversized_note_sets():
    with pytest.raises(AnkiPackageError, match="Nothing to export"):
        build_package((), "d")
    with pytest.raises(AnkiPackageError, match="10000"):
        build_package(tuple(note(f"g{i}", f"T{i}", "B") for i in range(10001)), "d")


def test_note_and_card_ids_stay_unique_for_colliding_creation_times():
    data = package_bytes([note(f"g{i}", f"T{i}", "B", (), 1700000000000) for i in range(50)])
    connection = open_collection(data)
    note_ids = [row[0] for row in connection.execute("select id from notes")]
    card_ids = [row[0] for row in connection.execute("select id from cards")]
    assert len(set(note_ids)) == 50 and len(set(card_ids)) == 50
    assert not set(note_ids) & set(card_ids)


@pytest.mark.parametrize("collection", ["collection.anki2", "collection.anki21"])
def test_independent_legacy_notetype_extra_fields_and_dummy_collection(collection):
    # Minimal independently constructed schema-11 note table, not our export writer.
    connection = sqlite3.connect(":memory:")
    connection.executescript("""
        CREATE TABLE col (ver integer, models text);
        CREATE TABLE notes (id integer, guid text, mid integer, mod integer, usn integer,
                            tags text, flds text, sfld text, csum integer,
                            flags integer, data text);
    """)
    connection.execute("INSERT INTO col VALUES (11, ?)", (json.dumps({"42": {
        "name": "Three fields", "flds": [{"name": "Question"}, {"name": "Answer"},
                                            {"name": "Explanation"}],
    }}),))
    connection.execute("INSERT INTO notes VALUES (1,'external',42,0,0,?,?,'',0,0,'')",
                       (" science geography::europe ", "Capital?\x1fParis\x1fFrance"))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(collection, connection.serialize())
        if collection == "collection.anki21":
            archive.writestr("collection.anki2", b"dummy older-client warning")
    connection.close()
    parsed = read_package(buffer.getvalue())
    assert parsed.notes[0].fields == ("Capital?", "Paris", "France")
    assert parsed.notes[0].field_names == ("Question", "Answer", "Explanation")
    assert parsed.notes[0].tags == ("science", "geography::europe")


@pytest.mark.parametrize("damage", ["schema", "models", "notes_view", "wrong_types", "nul_text"])
def test_untrusted_sqlite_metadata_is_validated(damage):
    connection = open_collection(package_bytes([note()]))
    if damage == "schema":
        connection.execute("UPDATE col SET ver=18")
    elif damage == "models":
        connection.execute("UPDATE col SET models=?", ('{"bad-key": []}',))
    elif damage == "notes_view":
        connection.execute("ALTER TABLE notes RENAME TO hidden_notes")
        connection.execute("CREATE VIEW notes AS SELECT * FROM hidden_notes")
    elif damage == "nul_text":
        connection.execute("UPDATE notes SET flds=?", ("Null\x00title\x1fBody",))
    else:
        connection.execute("UPDATE notes SET flds=123")  # TEXT affinity coerces this safely
        connection.execute("UPDATE notes SET flds=X'0001'")  # actual untrusted BLOB
    connection.commit()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("collection.anki2", connection.serialize())
    connection.close()
    if damage in ("wrong_types", "nul_text"):
        parsed = read_package(buffer.getvalue())
        assert not parsed.notes and parsed.skipped == {"invalid_notes": 1}
    else:
        with pytest.raises(AnkiPackageError):
            read_package(buffer.getvalue())


def test_collection_and_manifest_and_export_media_bounds(monkeypatch):
    import sitg_bot.services.anki_apkg as codec

    data = package_bytes([note()])
    monkeypatch.setattr(codec, "MAX_COLLECTION_BYTES", 10)
    with pytest.raises(AnkiPackageError, match="collection is too large"):
        read_package(data)
    monkeypatch.setattr(codec, "MAX_COLLECTION_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(codec, "MAX_MEDIA_MANIFEST_BYTES", 1)
    with pytest.raises(AnkiPackageError, match="manifest is too large"):
        read_package(data)
    monkeypatch.setattr(codec, "MAX_MEDIA_TOTAL_BYTES", 1)
    from dataclasses import replace

    with pytest.raises(AnkiPackageError, match="media exceeds"):
        build_package((replace(note(), media=(("a.png", b"too big"),)),), "d")
    monkeypatch.setattr(codec, "MAX_EXPORT_PACKAGE_BYTES", 1)
    with pytest.raises(AnkiPackageError, match="32 MiB"):
        build_package((note(),), "d")


def test_export_uses_current_modification_time_for_reimported_edits(monkeypatch):
    monkeypatch.setattr("sitg_bot.services.anki_apkg.time.time", lambda: 1900000000)
    connection = open_collection(package_bytes([note()]))
    assert connection.execute("SELECT mod FROM notes").fetchone()[0] == 1900000000
    connection.close()


def test_ambiguous_zip_and_bad_collection_crc_are_safe_failures():
    data = package_bytes([note()])
    collection = zipfile.ZipFile(io.BytesIO(data)).read("collection.anki2")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("collection.anki2", collection)
        with pytest.warns(UserWarning, match="Duplicate"):
            archive.writestr("collection.anki2", collection)
    with pytest.raises(AnkiPackageError, match="duplicate"):
        read_package(buffer.getvalue())
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("collection.anki2", collection)
    corrupted = bytearray(buffer.getvalue())
    position = corrupted.index(b"SQLite format 3")
    corrupted[position] ^= 1
    with pytest.raises(AnkiPackageError, match="archive is malformed"):
        read_package(bytes(corrupted))
