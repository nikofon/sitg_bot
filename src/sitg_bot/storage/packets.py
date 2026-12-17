from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA, FlatPacket, Packet, Question, Theme
from sitg_bot.storage.authorship import packet_author_ids
from sitg_bot.storage.models import (
    AuthorRecord,
    FlatPacketQuestionRecord,
    PacketQuestionRecord,
    PacketVersionRecord,
    PacketVersionTesterRecord,
    QuestionRevisionRecord,
    TesterRecord,
    ThemeRevisionRecord,
)


@dataclass(frozen=True, slots=True)
class StoredPacket:
    version_id: UUID
    logical_id: UUID
    version_number: int
    packet: Packet | FlatPacket

    @property
    def content_schema(self) -> str:
        return FLAT_PACKET_SCHEMA if isinstance(self.packet, FlatPacket) else "si.packet.v1"


class PostgresPacketRepository:
    async def get(
        self, session: AsyncSession, version_id: UUID | None = None
    ) -> StoredPacket | None:
        version_query = select(PacketVersionRecord)
        if version_id is None:
            version_query = version_query.where(PacketVersionRecord.state == "published").order_by(
                PacketVersionRecord.published_at.desc()
            ).limit(1)
        else:
            version_query = version_query.where(PacketVersionRecord.id == version_id)
        version = await session.scalar(version_query)
        if version is None:
            return None
        if version.content_schema not in ("si.packet.v1", FLAT_PACKET_SCHEMA):
            raise ValueError(f"Unsupported packet content schema: {version.content_schema}")

        names = dict((await session.execute(
            select(AuthorRecord.id, AuthorRecord.display_name).where(
                AuthorRecord.id.in_(packet_author_ids(version.id))
            )
        )).all())

        def question(revision, value=None):
            return Question(
                text=revision.text, answer=revision.answer, commentary=revision.commentary,
                value=value, accepted_answers=tuple(revision.accepted_answers),
                rejected_answers=tuple(revision.rejected_answers), form=revision.form,
                source=revision.source,
                authors=() if revision.inherits_theme_authors else tuple(
                    names[author_id] for author_id in revision.author_ids
                ),
            )

        metadata = dict(
            year=version.year,
            lead_author=(await session.scalar(
                select(AuthorRecord.display_name).where(AuthorRecord.id == version.lead_author_id)
            )) if version.lead_author_id else "",
            language=version.language,
            testers=tuple(await session.scalars(
                select(TesterRecord.display_name).join(
                    PacketVersionTesterRecord,
                    PacketVersionTesterRecord.tester_id == TesterRecord.id,
                ).where(PacketVersionTesterRecord.packet_version_id == version.id)
                .order_by(PacketVersionTesterRecord.position)
            )),
        )
        if version.content_schema == FLAT_PACKET_SCHEMA:
            rows = (await session.scalars(
                select(QuestionRevisionRecord).join(
                    FlatPacketQuestionRecord,
                    FlatPacketQuestionRecord.question_revision_id == QuestionRevisionRecord.id,
                ).where(FlatPacketQuestionRecord.packet_version_id == version.id)
                .order_by(FlatPacketQuestionRecord.position)
            )).all()
            if len({row.question_id for row in rows}) != len(rows):
                raise ValueError("Flat packet repeats a logical question")
            packet = FlatPacket(version.name, tuple(question(row) for row in rows), **metadata)
        else:
            themes = []
            for theme in await session.scalars(
                select(ThemeRevisionRecord)
                .where(ThemeRevisionRecord.packet_version_id == version.id)
                .order_by(ThemeRevisionRecord.position)
            ):
                rows = (await session.execute(
                    select(PacketQuestionRecord, QuestionRevisionRecord).join(
                        QuestionRevisionRecord,
                        QuestionRevisionRecord.id == PacketQuestionRecord.question_revision_id,
                    ).where(
                        PacketQuestionRecord.packet_version_id == version.id,
                        PacketQuestionRecord.theme_revision_id == theme.id,
                    ).order_by(PacketQuestionRecord.position)
                )).all()
                themes.append(Theme(
                    name=theme.name,
                    questions=tuple(question(revision, placement.value)
                                    for placement, revision in rows),
                    authors=tuple(names[author_id] for author_id in theme.author_ids),
                    commentary=theme.commentary,
                ))
            packet = Packet(version.name, tuple(themes), **metadata)
        return StoredPacket(version.id, version.packet_id, version.version_number, packet)
