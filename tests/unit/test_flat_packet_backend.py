import io
import json
from copy import deepcopy
from uuid import uuid4
from zipfile import ZipFile

import pytest

from sitg_bot.domain.packet import FlatPacket, Question
from sitg_bot.packet_export import library_docx
from sitg_bot.packet_import import (
    content_packet_from_data,
    packet_data,
    packet_from_json,
    packet_to_json,
    packets_from_document_bytes,
)
from sitg_bot.registries import DEFAULT_CONTENT_ADAPTERS, DEFAULT_RULESETS
from sitg_bot.services.packets import PacketAdminService


def flat():
    return FlatPacket("Flat", (Question("Text", "Answer", "", authors=("Author",)),))


def test_flat_projection_roundtrips_without_values_or_fake_containers():
    content = packet_data(flat())
    assert content_packet_from_data(content) == flat()
    assert "themes" not in content
    assert "value" not in content["questions"][0]
    assert json.loads(packet_to_json(flat())) == json.loads(json.dumps(content))
    assert PacketAdminService._packet_from_content(content) == flat()
    assert PacketAdminService._detected_authors(flat()) == ("Author",)
    errors, warnings = PacketAdminService.validate(flat())
    assert not errors
    assert not any("theme" in warning.casefold() for warning in warnings)


def test_flat_json_file_roundtrip(tmp_path):
    path = tmp_path / "flat.json"
    path.write_text(packet_to_json(flat()), encoding="utf-8")
    assert packet_from_json(path) == flat()


def test_flat_json_batch_dispatch_preserves_array_order():
    data = packet_data(flat())
    packets = packets_from_document_bytes(json.dumps([data, {**data, "name": "Second"}]).encode(),
                                          "batch.json", ruleset_key="7o3x")
    assert [packet.name for packet in packets] == ["Flat", "Second"]
    assert packets_from_document_bytes(packet_to_json(flat()).encode(), "flat.json") == (flat(),)


@pytest.mark.parametrize("extension", ["docx", "pdf"])
def test_flat_document_rejection_happens_before_si_converter(extension):
    with pytest.raises(ValueError, match="7o3x accepts JSON only"):
        packets_from_document_bytes(b"not a document", f"packet.{extension}", ruleset_key="7o3x")


@pytest.mark.parametrize("data", [
    [], {"schema": "unknown"}, {"schema": "7o3x.packet.v1", "name": "Empty", "questions": []},
])
def test_invalid_dispatch_never_falls_back_to_fake_si(data):
    with pytest.raises(ValueError):
        content_packet_from_data(data)


@pytest.mark.parametrize("field", ["text", "answer", "accepted_answers", "rejected_answers"])
@pytest.mark.parametrize("kind", ["correction", "substitution"])
def test_flat_question_change_classifications(field, kind):
    before = packet_data(flat())
    after = deepcopy(before)
    after["questions"][0][field] = ["Changed"] if field.endswith("answers") else "Changed"
    PacketAdminService._validate_changes(before, after, {}, {}, {f"questions.0.{field}": kind})


@pytest.mark.parametrize("field", ["authors", "form", "commentary", "source"])
def test_flat_noncontent_fields_are_correction_only(field):
    before = packet_data(flat())
    after = deepcopy(before)
    after["questions"][0][field] = ("New Author",) if field == "authors" else "Changed"
    path = f"questions.0.{field}"
    PacketAdminService._validate_changes(before, after, {}, {}, {path: "correction"})
    with pytest.raises(ValueError, match="Substitution is only"):
        PacketAdminService._validate_changes(before, after, {}, {}, {path: "substitution"})


def test_flat_structure_and_namesake_identity_changes_require_classification():
    before = packet_data(flat())
    after = {**before, "questions": ()}
    with pytest.raises(ValueError, match="structure"):
        PacketAdminService._validate_changes(before, after, {}, {}, {})
    path = "questions.0.authors"
    PacketAdminService._validate_changes(before, before, {path: (uuid4(),)}, {path: (uuid4(),)},
                                         {path: "correction"})
    with pytest.raises(ValueError, match="Every enabled field"):
        PacketAdminService._validate_changes(before, before, {}, {}, {path: "correction"})


def test_flat_reupload_requires_same_content_shape():
    packet = flat()
    PacketAdminService._require_reupload_shape(packet, packet)
    with pytest.raises(ValueError, match="question count"):
        PacketAdminService._require_reupload_shape(
            packet, FlatPacket("Flat", (*packet.questions, *packet.questions)),
        )


def test_flat_docx_export_numbers_positions_without_themes_or_values():
    content = packet_data(flat())
    output = library_docx("Flat", [{"kind": "questions", "questions": content["questions"]}])
    with ZipFile(io.BytesIO(output)) as archive:
        document = archive.read("word/document.xml").decode()
    assert "1) Text" in document
    assert "None" not in document and "Heading2" not in document
    assert "Author" in document and "Answer" in document


def test_default_registries_activate_flat_ruleset_and_keep_si_isolated():
    # One composition owner (sitg_bot.registries) registers both shipped rulesets;
    # every default-constructed consumer sees the identical activated registries.
    assert DEFAULT_RULESETS.get("7o3x", 1).key == "7o3x"
    assert DEFAULT_CONTENT_ADAPTERS.get("7o3x", 1).key == "7o3x"
    assert DEFAULT_RULESETS.get("si", 1).key == "si"
    assert DEFAULT_CONTENT_ADAPTERS.get("si", 1).key == "si"
    # SI stays exactly versioned: no reinterpreted or extra SI registrations.
    for registry in (DEFAULT_RULESETS, DEFAULT_CONTENT_ADAPTERS):
        with pytest.raises(LookupError):
            registry.get("si", 2)
        with pytest.raises(LookupError):
            registry.get("7o3x", 2)
        with pytest.raises(LookupError):
            registry.get("classic", 1)
