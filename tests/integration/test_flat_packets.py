"""Flat packet backend on explicitly injected registries (identical to the defaults)."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from test_initial_schema import assert_schema
from test_lobby_architecture import database_url as database_url
from test_lobby_architecture import tournament_fixture
from test_packet_management import edit, save

from sitg_bot.domain.game_rulesets import GameRulesetRegistry, SIGameRuleset
from sitg_bot.domain.packet import FLAT_PACKET_SCHEMA, FlatPacket, Question
from sitg_bot.domain.seven_o_three_x import SevenOThreeXRuleset
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings
from sitg_bot.packet_export import library_docx
from sitg_bot.packet_import import packet_data, packet_to_json
from sitg_bot.services.author_links import AuthorLinkService
from sitg_bot.services.author_profiles import AuthorProfileService
from sitg_bot.services.concurrency import StaleWriteError
from sitg_bot.services.library import PacketLibraryService
from sitg_bot.services.packets import PacketAdminService
from sitg_bot.services.ruleset_content import (
    PacketSelection,
    RulesetContentRegistry,
    SevenOThreeXContentAdapter,
    SIContentAdapter,
)
from sitg_bot.services.testers import TesterService as PrivateTesterService
from sitg_bot.storage.database import Database
from sitg_bot.storage.models import (
    AuthorRecord,
    FlatPacketQuestionRecord,
    GamePacketVersionRecord,
    GameRecord,
    GameRulesetVersionRecord,
    LogicalQuestionRecord,
    OutboxEventRecord,
    PacketVersionRecord,
    PlatformAdministratorRecord,
    PlayerExposureClaimRecord,
    PlayerPacketBlockRecord,
    QuestionRevisionRecord,
    ThemeRevisionRecord,
    TournamentPacketAssignmentRecord,
    TournamentPolicyVersionRecord,
    TournamentRecord,
)
from sitg_bot.storage.packets import PostgresPacketRepository

pytestmark = pytest.mark.integration
RULESETS = GameRulesetRegistry((SIGameRuleset(), SevenOThreeXRuleset()))
ADAPTERS = RulesetContentRegistry((SIContentAdapter(), SevenOThreeXContentAdapter()))


def flat_packet():
    unique = uuid4().hex
    return FlatPacket(
        f"Flat {unique}",
        tuple(Question(f"Question {unique} {i}", f"Answer {i}", "", authors=("Flat Author",))
              for i in range(3)),
        lead_author="Flat Lead", testers=(f"Tester {unique}", f"Tester {unique}"),
    )


async def flat_fixture(database, *, player_count=4):
    # Reuse the established identity/tournament fixture, then privately pin the
    # registered descriptor and flat parameters. This is not a product compatibility
    # choice: classic/SI tournaments are never rewritten.
    fixture = await tournament_fixture(database, player_count=player_count)
    async with database.transaction() as session:
        ruleset = await session.scalar(select(GameRulesetVersionRecord).where(
            GameRulesetVersionRecord.key == "7o3x", GameRulesetVersionRecord.version == 1,
        ))
        if ruleset is None:
            ruleset = GameRulesetVersionRecord(
                key="7o3x", version=1, name="Test only", active=False,
            )
            session.add(ruleset)
            await session.flush()
        tournament = await session.get(TournamentRecord, fixture.tournament_id)
        tournament.game_ruleset_version_id = ruleset.id
        policy = await session.scalar(select(TournamentPolicyVersionRecord).where(
            TournamentPolicyVersionRecord.tournament_id == tournament.id,
        ))
        policy.default_parameters = SevenOThreeXSettings().to_dict()
        policy.player_mutable_parameters = []
        policy.policies = {**policy.policies, "member_uploads": True}
        assignment = await session.scalar(select(TournamentPacketAssignmentRecord).where(
            TournamentPacketAssignmentRecord.packet_id == fixture.packet_id,
        ))
        assignment.status = "retired"
    return fixture, PacketAdminService(database, rulesets=RULESETS)


async def publish_flat(database, fixture, service, content=None, *, uploader=None):
    content = content or flat_packet()
    summary = await service.import_upload(
        packet_to_json(content).encode(), source_filename="flat.json",
        uploader_id=uploader or fixture.manager.id, tournament_id=fixture.tournament_id,
    )
    stored = await service.publish(UUID(summary["draft_id"]), administrator_id=fixture.manager.id)
    async with database.sessions() as session:
        assignment = await session.scalar(select(TournamentPacketAssignmentRecord).where(
            TournamentPacketAssignmentRecord.packet_id == stored.logical_id,
        ))
    return stored, assignment


async def identities(session, version_id):
    return (await session.execute(select(
        QuestionRevisionRecord.question_id, QuestionRevisionRecord.id,
    ).join(FlatPacketQuestionRecord,
           FlatPacketQuestionRecord.question_revision_id == QuestionRevisionRecord.id)
      .where(FlatPacketQuestionRecord.packet_version_id == version_id)
      .order_by(FlatPacketQuestionRecord.position))).all()


async def burns(session, player_id):
    return set((await session.execute(select(
        PlayerExposureClaimRecord.claim_namespace, PlayerExposureClaimRecord.claim_id,
    ).where(PlayerExposureClaimRecord.player_id == player_id,
            PlayerExposureClaimRecord.state == "burnt"))).all())


async def test_schema_parity_and_legacy_default(database_url):
    await assert_schema(database_url, seeds=False)
    database = Database(database_url)
    try:
        fixture = await tournament_fixture(database, player_count=1)
        async with database.sessions() as session:
            version = await session.scalar(select(PacketVersionRecord).where(
                PacketVersionRecord.packet_id == fixture.packet_id,
            ))
            assert version.content_schema == "si.packet.v1"
    finally:
        await database.close()


async def test_flat_intake_json_batches_validation_authorization_and_prompts(database_url):
    database = Database(database_url)
    try:
        fixture, service = await flat_fixture(database)
        packet = flat_packet()
        eligibility = await service.upload_eligibility(fixture.tournament_id, fixture.manager.id)
        assert eligibility["accepted_extensions"] == [".json"]
        assert FLAT_PACKET_SCHEMA in eligibility["upload_prompt"]
        args = dict(uploader_id=fixture.manager.id, tournament_id=fixture.tournament_id)
        for extension in ("docx", "pdf"):
            summary = await service.import_upload(
                b"not parsed", source_filename=f"flat.{extension}", **args,
            )
            assert summary["status"] == "validation_failed"
            assert "JSON only" in summary["errors"][0]
            assert "themes_missing" not in summary
            editor = await service.editable_draft(UUID(summary["draft_id"]), fixture.manager.id)
            assert editor["packet"]["schema"] == FLAT_PACKET_SCHEMA
            assert "themes" not in editor["packet"]
        for invalid in (
            {**packet_data(packet), "schema": "unknown"},
            {**packet_data(packet), "questions": []},
            {**packet_data(packet), "themes": []},
            {**packet_data(packet), "questions": [{"text": "Q", "answer": "A", "value": None}]},
        ):
            summary = await service.import_upload(json.dumps(invalid).encode(),
                                                  source_filename="flat.json", **args)
            assert not summary["can_publish"] and summary["errors"]
        batch = await service.import_upload(json.dumps([
            packet_data(packet), packet_data(replace(packet, name="Second flat packet")),
        ]).encode(), source_filename="batch.json", **args)
        assert [s["packet_name"] for s in batch["drafts"]] == [packet.name, "Second flat packet"]
        assert all(s["question_count"] == 3 and s["theme_count"] is None for s in batch["drafts"])
        assert all(not any("theme" in w.lower() for w in s["warnings"]) for s in batch["drafts"])
        draft_id = UUID(batch["drafts"][0]["draft_id"])
        with pytest.raises(PermissionError):
            await service.editable_draft(draft_id, fixture.players[0].id)
        with pytest.raises(StaleWriteError):
            await service.publish(draft_id, administrator_id=fixture.manager.id, expected_version=9)
        stored = await service.publish(draft_id, administrator_id=fixture.manager.id,
                                       expected_version=1)
        assert stored.packet == replace(packet, testers=(packet.testers[0],))
        duplicate = await service.import_upload(packet_to_json(packet).encode(),
                                                source_filename="copy.json", **args)
        assert any(str(stored.logical_id) in w for w in duplicate["warnings"])
    finally:
        await database.close()


async def test_flat_bindings_publication_and_permanent_tester_author_manager_burns(database_url):
    database = Database(database_url)
    try:
        fixture, service = await flat_fixture(database)
        packet = flat_packet()
        uploader, tester_player, late_tester, author_player = fixture.players
        args = dict(source_filename="namesakes.json", uploader_id=uploader.id,
                    tournament_id=fixture.tournament_id)
        summary = await service.import_upload(packet_to_json(packet).encode(), **args)
        draft_id = UUID(summary["draft_id"])
        name = packet.testers[0]
        # Explicit registration separates namesakes; repeated saves retain both slots.
        testers = [await service.create_tester(
            draft_id, uploader.id, first_name="Tester", surname=name.split()[-1],
            second_name=None, telegram_link=None,
        ) for _ in range(2)]
        author = await service.create_author(
            draft_id, uploader.id, first_name="Flat", surname="Author", second_name=None,
            telegram_link=None,
        )
        async with database.transaction() as session:
            session.add(PlatformAdministratorRecord(player_id=fixture.manager.id))
        author_links = AuthorLinkService(database)
        link = await author_links.create_request(author_player.id, UUID(author["author_id"]))
        await author_links.decide_request(link.request_id, fixture.manager.id, approve=True)
        edited = await service.update_draft(
            draft_id, uploader.id, expected_version=1, content=packet_data(packet),
            author_bindings={"Flat Author": UUID(author["author_id"])},
            tester_bindings={str(i): UUID(t["tester_id"]) for i, t in enumerate(testers)},
        )
        again = await service.update_draft(draft_id, uploader.id, expected_version=2,
                                          content=edited["packet"])
        assert again["tester_bindings"] == edited["tester_bindings"]
        assert len(again["associated_testers"]) == 2
        stored = await service.publish(draft_id, administrator_id=uploader.id, expected_version=3)
        with pytest.raises(PermissionError):
            await service.editable_draft(draft_id, uploader.id)
        private = PrivateTesterService(database)
        request = await private.create_request(tester_player.id, UUID(testers[1]["tester_id"]))
        await private.decide_request(UUID(request["request_id"]), fixture.manager.id, approve=True)
        async with database.sessions() as session:
            ids = await identities(session, stored.version_id)
            expected = {("question", logical_id) for logical_id, _ in ids}
            assert len(ids) == 3
            assert not await session.scalar(select(func.count()).select_from(ThemeRevisionRecord)
                                            .where(ThemeRevisionRecord.packet_version_id
                                                   == stored.version_id))
            for player in (uploader, fixture.manager, tester_player, author_player):
                assert expected <= await burns(session, player.id)
            assignment = await session.scalar(select(TournamentPacketAssignmentRecord).where(
                TournamentPacketAssignmentRecord.packet_id == stored.logical_id,
            ))
        with pytest.raises(PermissionError):
            await service.management_editor(fixture.tournament_id, assignment.id, uploader.id)
        editor = await edit(service, fixture, assignment)
        assert editor["packet"]["testers"] == (name, name)
        assert "questions.0.authors" in editor["field_author_ids"]
        editor["packet"]["questions"][0]["text"] = "Replacement"
        editor["packet"]["testers"] = ()
        await save(service, fixture, assignment, editor,
                   {"questions.0.text": "substitution", "testers": "correction"})
        current = await edit(service, fixture, assignment)
        assert current["packet"]["testers"] == ()
        late = await private.create_request(late_tester.id, UUID(testers[1]["tester_id"]))
        await private.decide_request(UUID(late["request_id"]), fixture.manager.id, approve=True)
        async with database.sessions() as session:
            for player in (tester_player, late_tester):
                assert len(await burns(session, player.id)) == 4
            logical = await session.get(LogicalQuestionRecord, ids[1][0])
            assert logical.author_ids == (UUID(author["author_id"]),)
        # Shared identities do not feed flat question counts into the SI catalogue.
        profile = await AuthorProfileService(database).profile(UUID(author["author_id"]))
        assert profile["author"]["question_count"] == 0
        assert profile["author"]["tournament_count"] == 0
    finally:
        await database.close()


async def test_flat_author_question_scope_and_logical_attribution_correction(database_url):
    database = Database(database_url)
    try:
        fixture, service = await flat_fixture(database)
        suffix = uuid4().hex
        old_name, new_name, lead_name = (f"{kind} {suffix}" for kind in ("Old", "New", "Lead"))
        content = replace(flat_packet(), lead_author=lead_name, testers=())
        content = replace(content, questions=tuple(
            replace(q, authors=(old_name,) if i == 0 else ())
            for i, q in enumerate(content.questions)
        ))
        stored, assignment = await publish_flat(database, fixture, service, content)
        async with database.transaction() as session:
            session.add(PlatformAdministratorRecord(player_id=fixture.manager.id))
            replacement = AuthorRecord(display_name=new_name)
            session.add(replacement)
            await session.flush()
            replacement_id = replacement.id
            old_id = await session.scalar(select(AuthorRecord.id).where(
                AuthorRecord.display_name == old_name,
            ))
            lead_id = await session.scalar(select(AuthorRecord.id).where(
                AuthorRecord.display_name == lead_name,
            ))
            ids = await identities(session, stored.version_id)
        links = AuthorLinkService(database)
        for player, author_id in zip(
            fixture.players[:3], (old_id, replacement_id, lead_id), strict=True,
        ):
            request = await links.create_request(player.id, author_id)
            await links.decide_request(request.request_id, fixture.manager.id, approve=True)
        async with database.sessions() as session:
            assert await burns(session, fixture.players[0].id) == {("question", ids[0][0])}
            assert not await burns(session, fixture.players[1].id)
            assert await burns(session, fixture.players[2].id) == {
                ("question", logical) for logical, _ in ids
            }
        editor = await edit(service, fixture, assignment)
        editor["packet"]["questions"][0]["authors"] = [new_name]
        editor["field_author_ids"]["questions.0.authors"] = [str(replacement_id)]
        await save(service, fixture, assignment, editor, {"questions.0.authors": "correction"})
        async with database.sessions() as session:
            logical = await session.get(LogicalQuestionRecord, ids[0][0])
            retained = await session.get(QuestionRevisionRecord, ids[0][1])
            assert logical.author_ids == (replacement_id,)
            assert retained.author_ids == (old_id,)
            for player in fixture.players[:2]:
                assert await burns(session, player.id) == {("question", ids[0][0])}
        projection = await links.player_authorship_projection(fixture.players[1].id)
        assert projection.authors[0].authorship.packet_count == 1
        assert projection.authors[0].authorship.theme_count == 0
        assert projection.authors[0].authorship.question_count == 1
    finally:
        await database.close()


async def test_whole_packet_order_freshness_transactional_claims_and_blocks(database_url):
    database = Database(database_url)
    try:
        fixture, service = await flat_fixture(database)
        stored, _ = await publish_flat(database, fixture, service)
        adapter = SevenOThreeXContentAdapter()
        selections = [PacketSelection(stored.version_id, 7)]
        async with database.transaction() as session:
            ids = await identities(session, stored.version_id)
            assert await adapter.play_unit_count(session, stored.version_id) == 1
            units = await adapter.available_play_units(
                session, selections, [p.id for p in fixture.players],
            )
            assert len(units) == 1
            assert units[0].question_revision_ids == tuple(revision for _, revision in ids)
            assert units[0].packet_order == 7
            assert [(c.namespace, c.identity) for c in units[0].claims] == [
                ("question", logical) for logical, _ in ids
            ]
            claim = PlayerExposureClaimRecord(
                player_id=fixture.players[-1].id, packet_version_id=stored.version_id,
                claim_namespace="question", claim_id=ids[1][0], state="reserved",
            )
            session.add(claim)
            await session.flush()
            assert not await adapter.available_play_units(session, selections,
                                                           [p.id for p in fixture.players])
            claim.state = "released"
            await session.flush()
            assert len(await adapter.available_play_units(session, selections,
                                                          [p.id for p in fixture.players])) == 1
            session.add(PlayerPacketBlockRecord(player_id=fixture.players[0].id,
                                                 packet_id=stored.logical_id))
            await session.flush()
            assert not await adapter.available_play_units(session, selections,
                                                           [fixture.players[0].id])
            assert len(await adapter.available_play_units(session, selections,
                                                          [fixture.players[1].id])) == 1
            assert not await adapter.available_play_units(session, selections, [fixture.manager.id])
        new_manager = fixture.players[1].id
        await service.tournaments.add_manager(fixture.tournament_id, new_manager,
                                               granted_by_id=fixture.manager.id)
        await service.tournaments.remove_manager(fixture.tournament_id, new_manager,
                                                  removed_by_id=fixture.manager.id)
        async with database.sessions() as session:
            assert await burns(session, new_manager) == {
                ("question", logical) for logical, _ in ids
            }
    finally:
        await database.close()


async def test_flat_library_access_confirmation_reservations_export_and_download(database_url):
    database = Database(database_url)
    try:
        fixture, service = await flat_fixture(database)
        stored, assignment = await publish_flat(database, fixture, service)
        library = PacketLibraryService(database, rulesets=RULESETS, content_adapters=ADAPTERS)
        player = fixture.players[0]
        args = dict(request_key=uuid4().hex)
        with pytest.raises(PermissionError):
            await library.access(player.id, stored.version_id, **args)
        async with database.transaction() as session:
            row = await session.get(TournamentPacketAssignmentRecord, assignment.id)
            row.content_visible_by_members = True
            row.library_viewing_rule = "anytime"
            version = await session.get(PacketVersionRecord, stored.version_id)
            version.library_released_at = datetime.now(UTC)
        confirmation = await library.access(player.id, stored.version_id, **args)
        assert confirmation == {"confirmation_required": True, "fresh_unit_count": 1}
        async with database.transaction() as session:
            ids = await identities(session, stored.version_id)
            claim = PlayerExposureClaimRecord(
                player_id=player.id, packet_version_id=stored.version_id,
                claim_namespace="question", claim_id=ids[0][0], state="reserved",
            )
            session.add(claim)
            await session.flush()
            claim_id = claim.id
        with pytest.raises(PermissionError, match="reserved"):
            await library.access(player.id, stored.version_id, confirm=True, **args)
        async with database.transaction() as session:
            claim = await session.get(PlayerExposureClaimRecord, claim_id)
            claim.state = "released"
        view = await library.access(player.id, stored.version_id, confirm=True, **args)
        assert view["content_schema"] == FLAT_PACKET_SCHEMA
        assert view["ruleset_key"] == "7o3x" and view["statistics"] == {}
        (page,) = view["pages"]
        assert "title" not in page
        assert [q["position"] for q in page["questions"]] == [1, 2, 3]
        assert all("value" not in q for q in page["questions"])
        assert [q["id"] for q in page["questions"]] == [str(revision) for _, revision in ids]
        assert library_docx(view["name"], view["pages"], view["testers"]).startswith(b"PK")
        await library.access(player.id, stored.version_id, download=True, **args)
        async with database.sessions() as session:
            assert await burns(session, player.id) == {("question", logical) for logical, _ in ids}
            outbox = await session.scalar(select(OutboxEventRecord).where(
                OutboxEventRecord.deduplication_key == f"library:{player.id}:{args['request_key']}",
            ))
            assert outbox.payload["pages"] == json.loads(json.dumps(view["pages"]))
        card = (await library.list_packets(player.id))["items"][0]
        assert card["total_play_unit_count"] == 1 and card["fresh_play_unit_count"] == 0
        assert card["content_schema"] == FLAT_PACKET_SCHEMA
        assert card["question_count"] == 3
        with pytest.raises(PermissionError):
            await library.access(fixture.players[1].id, stored.version_id, administrator=True,
                                 request_key="not-admin", confirm=True)
        admin = fixture.players[1].id
        async with database.transaction() as session:
            session.add(PlatformAdministratorRecord(player_id=admin))
            session.add(PlayerExposureClaimRecord(
                player_id=admin, packet_version_id=stored.version_id,
                claim_namespace="question", claim_id=ids[1][0], state="reserved",
            ))
        admin_view = await library.access(admin, stored.version_id, administrator=True,
                                          request_key="admin-read", confirm=True)
        assert admin_view["pages"] == view["pages"]
        async with database.sessions() as session:
            assert await burns(session, admin) == {("question", logical) for logical, _ in ids}
    finally:
        await database.close()


async def test_correction_reupload_substitution_and_pinned_snapshot_identities(database_url):
    database = Database(database_url)
    try:
        fixture, service = await flat_fixture(database)
        original, assignment = await publish_flat(database, fixture, service)
        async with database.transaction() as session:
            old_ids = await identities(session, original.version_id)
            context = await service.tournaments.context(session, fixture.tournament_id)
            # Pin the foundation plan's identities, without inventing SI materialization.
            game = GameRecord(
                tournament_id=fixture.tournament_id,
                tournament_type_version_id=context.type_version_id,
                game_ruleset_version_id=context.game_ruleset_version_id,
                tournament_policy_version_id=context.policy_version_id,
                host_player_id=fixture.players[0].id,
                assignment_plan={
                    "question_revision_ids": [str(revision) for _, revision in old_ids],
                },
            )
            session.add(game)
            await session.flush()
            session.add(GamePacketVersionRecord(game_id=game.id,
                                                 packet_version_id=original.version_id,
                                                 assignment_id=assignment.id, selection_order=1))
            game_id = game.id
            session.add(PlayerExposureClaimRecord(
                player_id=fixture.players[0].id, packet_version_id=original.version_id,
                claim_namespace="question", claim_id=old_ids[0][0], state="burnt",
            ))
        editor = await edit(service, fixture, assignment)
        editor["packet"]["questions"][0]["text"] = "Corrected typo"
        await save(service, fixture, assignment, editor, {"questions.0.text": "correction"})
        with pytest.raises(StaleWriteError):
            await save(service, fixture, assignment, editor, {"questions.0.text": "correction"})
        prepared = await service.prepare_reupload(fixture.tournament_id, assignment.id,
                                                  fixture.manager.id, expected_version=2)
        draft_id = UUID(prepared["draft_id"])
        current = await edit(service, fixture, assignment)
        current["packet"]["questions"][1]["text"] = "Bulk corrected"
        bad = {**current["packet"], "questions": current["packet"]["questions"][:1]}
        with pytest.raises(ValueError, match="question count"):
            await service.import_reupload(draft_id, fixture.manager.id, json.dumps(bad).encode(),
                                          source_filename="bad.json")
        summary = await service.import_reupload(draft_id, fixture.manager.id,
                                                json.dumps(current["packet"]).encode(),
                                                source_filename="bulk.json")
        corrected = await service.publish(draft_id, administrator_id=fixture.manager.id,
                                           expected_version=summary["version"])
        async with database.sessions() as session:
            corrected_ids = await identities(session, corrected.version_id)
            assert [logical for logical, _ in corrected_ids] == [logical for logical, _ in old_ids]
            assert all(old != new for (_, old), (_, new)
                       in zip(old_ids, corrected_ids, strict=True))
            pinned = await session.get(GameRecord, game_id)
            assert pinned.assignment_plan["question_revision_ids"] == [str(r) for _, r in old_ids]
            retained = await PostgresPacketRepository().get(session, original.version_id)
            assert retained.packet == original.packet
            assert not await SevenOThreeXContentAdapter().available_play_units(
                session, [PacketSelection(corrected.version_id, 1)], [fixture.players[0].id],
            )
        editor = await edit(service, fixture, assignment)
        editor["packet"]["questions"][0]["answer"] = "New substantive answer"
        await save(service, fixture, assignment, editor, {"questions.0.answer": "substitution"})
        async with database.sessions() as session:
            adopted = await session.get(TournamentPacketAssignmentRecord, assignment.id)
            substituted_ids = await identities(session, adopted.adopted_version_id)
            assert substituted_ids[0][0] != old_ids[0][0]
            assert [logical for logical, _ in substituted_ids[1:]] == [
                logical for logical, _ in old_ids[1:]
            ]
            # Only the replaced identity was burnt for this player: substitution restores
            # the entire packet, never a partial fresh subset.
            units = await SevenOThreeXContentAdapter().available_play_units(
                session, [PacketSelection(adopted.adopted_version_id, 1)], [fixture.players[0].id],
            )
            assert len(units) == 1 and len(units[0].question_revision_ids) == 3
    finally:
        await database.close()
