"""Container-independent placement queries; revision and logical identities stay shared."""

from sqlalchemy import select

from sitg_bot.storage.models import FlatPacketQuestionRecord, PacketQuestionRecord


def question_placements():
    return select(
        PacketQuestionRecord.packet_version_id,
        PacketQuestionRecord.question_revision_id,
    ).union_all(select(
        FlatPacketQuestionRecord.packet_version_id,
        FlatPacketQuestionRecord.question_revision_id,
    )).subquery()
