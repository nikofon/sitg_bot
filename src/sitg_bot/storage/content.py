"""Container-independent placement queries; revision and logical identities stay shared."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA
from sitg_bot.storage.models import (
    FlatPacketQuestionRecord,
    PacketQuestionRecord,
    PacketVersionRecord,
)


def question_placements():
    return select(
        PacketQuestionRecord.packet_version_id,
        PacketQuestionRecord.question_revision_id,
    ).union_all(select(
        FlatPacketQuestionRecord.packet_version_id,
        FlatPacketQuestionRecord.question_revision_id,
    )).subquery()


async def flat_question_counts(
    session: AsyncSession, version_ids: Sequence[UUID]
) -> dict[UUID, int]:
    """Actual ordered question counts of flat versions; SI versions are absent.

    A flat play unit is the entire packet, so card projections must not present
    its single play unit as a question count.
    """
    if not version_ids:
        return {}
    rows = await session.execute(
        select(
            FlatPacketQuestionRecord.packet_version_id,
            func.count().label("question_count"),
        )
        .join(
            PacketVersionRecord,
            PacketVersionRecord.id == FlatPacketQuestionRecord.packet_version_id,
        )
        .where(
            FlatPacketQuestionRecord.packet_version_id.in_(list(version_ids)),
            PacketVersionRecord.content_schema == FLAT_PACKET_SCHEMA,
        )
        .group_by(FlatPacketQuestionRecord.packet_version_id)
    )
    return {version_id: int(count) for version_id, count in rows}
