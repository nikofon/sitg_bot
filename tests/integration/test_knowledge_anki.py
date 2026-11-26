"""Anki interchange: staged review, approval quotas, export and AI classification."""

import asyncio
import base64
import zipfile
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer
from conftest import create_player
from sqlalchemy import select
from test_training_knowledge import application
from test_website import ORIGIN, auth_service, login_data

from sitg_bot.application.gateway import ApplicationGateway
from sitg_bot.miniapp_http import MiniAppHttpServer
from sitg_bot.services.analysis_jobs import (
    AnalysisFeatureDisabledError,
    AnalysisQuotaExceededError,
)
from sitg_bot.services.anki_apkg import build_package, escape_text, read_package
from sitg_bot.services.knowledge_anki import fact_guid
from sitg_bot.services.training_ai import ProviderSettings
from sitg_bot.services.training_knowledge import KnowledgeApplication
from sitg_bot.storage.models import (
    KnowledgeFactRecord,
    KnowledgeImageRecord,
    KnowledgeImportRecord,
    PlatformAdministratorRecord,
    TrainingAnalysisRequestRecord,
    TrainingPolicyStateRecord,
    TrainingUsagePeriodRecord,
)

pytestmark = pytest.mark.integration


def package(*notes, media=()):
    """Build an import package from (title, body, tags, images) tuples."""
    from sitg_bot.services.anki_apkg import ExportNote

    export_notes = []
    created = 1700000000000
    for title, body, tags, images in notes:
        back = escape_text(body or "")
        for source in images:
            back += f'<br><img src="{source}">'
        export_notes.append(
            ExportNote(
                guid=f"g{len(export_notes)}",
                front_html=escape_text(title),
                back_html=back,
                sort_text=title,
                tags=tuple(tags),
                created_ms=created + len(export_notes),
                media=tuple(media),
            )
        )
    return base64.b64encode(build_package(tuple(export_notes), "Deck")).decode("ascii")


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aG2kAAAAASUVORK5CYII="
)


async def stage(app, actor, data, key=None):
    return await app.anki.import_package(actor, data, creation_key=key)


async def run_analysis(app):
    """Drain queued analysis jobs directly, as the server worker would."""
    from sitg_bot.services.reliable_delivery import DurableJobWorker

    worker = DurableJobWorker(
        app.analysis.jobs, {"training.analysis": app.analysis_job},
        kinds=("training.analysis",),
    )
    await worker.run_once()


async def import_review(app, actor, notes, media=(), key="import-key"):
    staged = await stage(app, actor, package(*notes, media=media), key)
    review_id = staged["import_id"]
    detail = await app.reviews.detail(actor, review_id)
    return staged, review_id, detail


def all_candidates(detail):
    return [
        value for values in detail["sections"].values() for value in values
    ]


async def test_import_stages_owner_private_review_without_provider_calls(database):
    actor = await create_player(database, 7901, "anki-importer")
    app = await application(database, actor)
    staged, review_id, detail = await import_review(
        app,
        actor,
        [
            ("Battle of Austerlitz", "1805, Napoleon", ("history", "Europe"), ()),
            ("Empty", "", (), ()),
            ("Too long title " * 20, "Body", (), ()),
            ("Only one field", None, (), ()),
        ],
    )
    assert staged["status"] == "pending"
    assert staged["skipped_count"] == 3
    reasons = {item["reason"]: item["count"] for item in staged["skipped_details"]}
    assert reasons["invalid_notes"] == 3
    candidates = all_candidates(detail)
    assert len(candidates) == 1
    assert candidates[0]["title"] == "Battle of Austerlitz"
    assert candidates[0]["description"] == "1805, Napoleon"
    assert candidates[0]["tag_names"] == ["history", "europe"]
    assert detail["ai_classification"] is None
    assert detail["type"] == "anki"
    async with app.database.transaction() as session:
        row = await session.get(KnowledgeImportRecord, review_id)
        assert row.owner_id == actor and row.creator_id == actor
    # Plain import works with AI entirely unconfigured.
    unconfigured = KnowledgeApplication(
        database, settings=ProviderSettings("openai", "unconfigured")
    )
    staged2 = await stage(
        unconfigured, actor, package(("Plain", "works", ("history",), ())), "second-key"
    )
    assert staged2["status"] == "pending"
    detail2 = await unconfigured.reviews.detail(actor, staged2["import_id"])
    await unconfigured.reviews.decide(
        actor, import_id=staged2["import_id"], decision="approve",
        selected_candidate_ids=[value["id"] for value in all_candidates(detail2)],
    )
    assert (await unconfigured.facts(actor))["total"] == 1
    assert not app.analysis.provider.classification_calls
    assert not app.analysis.provider.extract_calls
    assert not app.analysis.provider.knowledge_calls
    assert not app.analysis.provider.buzz_calls


async def test_authenticated_anki_review_approval_and_binary_export_bridge(database):
    """Bind HTTP payloads to real owner-private review, quota and export services."""
    owner = await create_player(database, 7950, "anki-http-owner")
    admin = await create_player(database, 7951, "anki-http-admin")
    await create_player(database, 7952, "anki-http-peer")
    # Keep the importing owner on managed policies, not the fixture's custom category.
    app = await application(database, admin)
    await app.initialize()
    async with database.transaction() as session:
        session.add(PlatformAdministratorRecord(player_id=admin))
    auth = auth_service(database)
    credentials = [await auth.create_website_session(login_data(identity), origin=ORIGIN)
                   for identity in (7950, 7951, 7952)]
    owner_session, admin_session, peer_session = credentials
    http = MiniAppHttpServer(
        auth, ApplicationGateway(database, knowledge=app), website_origins={ORIGIN},
    )
    async with TestClient(TestServer(http.application, host="127.0.0.1")) as client:
        async def request(method, path, body=None, *, actor=owner_session, status=200, key=None):
            headers = {"Origin": ORIGIN, "Cookie": f"__Host-sitg_session={actor.session_token}"}
            if method == "POST":
                headers.update({"X-CSRF-Token": actor.csrf_token,
                                "X-Idempotency-Key": key or str(uuid4())})
            response = await client.request(
                method, "/api/miniapp/" + path, headers=headers, json=body,
            )
            assert response.status == status, await response.text()
            if response.content_type == "application/octet-stream":
                assert response.headers["Cache-Control"] == "no-store"
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["Content-Disposition"] == (
                    'attachment; filename="sitg-knowledge-library.apkg"'
                )
                return await response.read()
            return await response.json()

        settings = await request("GET", "admin/ai/settings", actor=admin_session)
        saved = await request("POST", "admin/ai/settings", {
            "expected_version": settings["version"], "dissection_enabled": False,
            "best_buzz_enabled": False, "anki_import_enabled": True, "anki_import_limit": 1,
            "anki_tagging_enabled": True, "reset_period": "day",
            "free": {"dissection": 0, "best_buzz": 0, "anki_tagging": 0},
            "premium": {"dissection": None, "best_buzz": None, "anki_tagging": None},
        }, actor=admin_session)
        await request("POST", "admin/ai/tier", {"player_id": str(owner), "tier": "no_ai"},
                      actor=admin_session)
        body = {"source_base64": package(("Selected", "Saved body", (), ()),
                                         ("Unselected", "Not saved", (), ())),
                "filename": "legacy.apkg"}
        staged = await request("POST", "knowledge/anki_import", body, key="http-stage")
        assert staged["status"] == "pending" and staged["imported_count"] == 0
        assert await request("POST", "knowledge/anki_import", body, key="http-stage") == staged
        identity = staged["import_id"]
        detail = await request("GET", f"knowledge/imports/{identity}")
        assert detail["type"] == "anki" and detail["ai_classification"] is None
        assert not (await request("GET", "knowledge/imports", actor=peer_session))["items"]
        denied = await request("GET", f"knowledge/imports/{identity}",
                               actor=peer_session, status=404)
        assert denied["error"]["code"] == "not_found"
        await request("GET", "knowledge/tags")
        denied = await request("POST", "knowledge/anki_classify", {"import_id": identity},
                               status=403)
        assert denied["error"]["code"] == "feature_disabled"
        selected = next(value["id"] for value in all_candidates(detail)
                        if value["title"] == "Selected")
        approval = {"import_id": identity, "decision": "approve",
                    "selected_candidate_ids": [selected]}
        approved = await request("POST", "knowledge/import_decide", approval, key="http-approve")
        assert approved["approved_count"] == 1
        assert await request("POST", "knowledge/import_decide", approval,
                             key="http-approve") == approved
        exported = read_package(await request("GET", "knowledge/anki_export"))
        assert [(note.fields[0], note.fields[1]) for note in exported.notes] == [
            ("Selected", "Saved body"),
        ]
        denied = await request("GET", "knowledge/anki_export", actor=peer_session, status=400)
        assert denied["error"]["code"] == "validation_failed"
        # AI generation reset cannot free the independent newly-approved-fact quota.
        await request("POST", "admin/ai/reset", {
            "expected_version": saved["version"], "confirm": True,
        }, actor=admin_session)
        await request("POST", "admin/ai/tier", {"player_id": str(owner), "tier": "free"},
                      actor=admin_session)
        repeated = await request("POST", "knowledge/anki_import", body)
        denied = await request("POST", "knowledge/anki_classify",
                               {"import_id": repeated["import_id"]}, status=429)
        assert denied["error"]["code"] == "quota_exceeded"
        detail = await request("GET", "knowledge/imports/" + repeated["import_id"])
        approval = {"import_id": repeated["import_id"], "decision": "approve",
                    "selected_candidate_ids": [value["id"] for value in all_candidates(detail)]}
        denied = await request("POST", "knowledge/import_decide", approval, status=429)
        assert denied["error"]["code"] == "quota_exceeded"
        approval["selected_candidate_ids"] = [value["id"] for value in all_candidates(detail)
                                              if value["title"] == "Selected"]
        duplicate = await request("POST", "knowledge/import_decide", approval)
        assert duplicate["approved_count"] == 0 and duplicate["skipped_count"] == 1
    provider = app.analysis.provider
    assert not (provider.classification_calls or provider.extract_calls
                or provider.knowledge_calls or provider.buzz_calls)


async def test_import_replays_identical_idempotency_key(database):
    actor = await create_player(database, 7902, "anki-replay")
    app = await application(database, actor)
    data = package(("Fact", "Body", ("history",), ()))
    first = await stage(app, actor, data, "same-key")
    second = await stage(app, actor, data, "same-key")
    assert first["import_id"] == second["import_id"]
    third = await stage(app, actor, data, "other-key")
    assert third["import_id"] != first["import_id"]


async def test_approval_creates_facts_with_tags_links_and_images(database):
    actor = await create_player(database, 7903, "anki-approver")
    app = await application(database, actor)
    media = (("img.png", PNG),)
    staged, review_id, detail = await import_review(
        app,
        actor,
        [("With media", "Body", ("history",), ("img.png",))],
        media=media,
    )
    candidate = all_candidates(detail)[0]
    assert candidate["images"][0]["content_type"] == "image/png"
    selected = [candidate["id"]]
    result = await app.reviews.decide(
        actor, import_id=review_id, decision="approve", selected_candidate_ids=selected
    )
    assert result["approved_count"] == 1 and result["skipped_count"] == 0
    facts = (await app.facts(actor))["items"]
    assert facts[0]["title"] == "With media"
    assert list(facts[0]["tag_names"]) == ["history"]
    assert facts[0]["images"][0]["content_type"] == "image/png"
    async with app.database.transaction() as session:
        row = await session.get(KnowledgeFactRecord, facts[0]["fact_id"])
        assert row.provenance["origin"] == "anki"
        assert await session.get(
            KnowledgeImageRecord, UUID(str(facts[0]["images"][0]["id"]))
        ) is not None
    retry = await app.reviews.decide(
        actor, import_id=review_id, decision="approve", selected_candidate_ids=selected
    )
    assert retry["approved_count"] == 1  # terminal decision replays identically


async def test_deleted_default_tags_never_reseed_through_import(database):
    actor = await create_player(database, 7904, "anki-defaults")
    app = await application(database, actor)
    await app.tags(actor)  # seeds the default palette once
    removed = next(
        item for item in (await app.tags(actor))["items"] if item["name"] == "history"
    )
    await app.mutate(actor, "tag_delete", {"tag_id": removed["tag_id"]})
    staged, review_id, detail = await import_review(
        app, actor, [("Fact", "Body", ("history", "custom"), ())]
    )
    candidate = all_candidates(detail)[0]
    assert set(candidate["tag_names"]) == {"custom", "history"}
    await app.reviews.decide(
        actor, import_id=review_id, decision="approve",
        selected_candidate_ids=[candidate["id"]],
    )
    names = {item["name"] for item in (await app.tags(actor))["items"]}
    assert "custom" in names and "history" not in names
    fact = (await app.facts(actor))["items"][0]
    assert list(fact["tag_names"]) == ["custom"]


async def test_import_quota_is_server_enforced_and_rejections_are_free(database):
    actor = await create_player(database, 7905, "anki-quota")
    app = await application(database, actor)
    await app.initialize()
    async with app.database.transaction() as session:
        state = await session.get(TrainingPolicyStateRecord, 1)
        state.admin_features = {
            "reset_period": "day",
            "anki": {"import_enabled": True, "import_limit": 1},
        }
    staged, review_id, detail = await import_review(
        app, actor, [("First", "B", (), ()), ("Second", "B", (), ())]
    )
    candidates = all_candidates(detail)
    with pytest.raises(AnalysisQuotaExceededError):
        await app.reviews.decide(
            actor, import_id=review_id, decision="approve",
            selected_candidate_ids=[value["id"] for value in candidates],
        )
    result = await app.reviews.decide(
        actor, import_id=review_id, decision="approve",
        selected_candidate_ids=[candidates[0]["id"]],
    )
    assert result["approved_count"] == 1
    # Raising the limit admits the previously blocked candidate; re-importing
    # the same content deduplicates through durable claims.
    async with app.database.transaction() as session:
        state = await session.get(TrainingPolicyStateRecord, 1)
        state.admin_features = {
            "reset_period": "day",
            "anki": {"import_enabled": True, "import_limit": 5},
        }
    staged2, review_id2, detail2 = await import_review(
        app, actor, [("First", "B", (), ()), ("Second", "B", (), ())], key="again"
    )
    result2 = await app.reviews.decide(
        actor, import_id=review_id2, decision="approve",
        selected_candidate_ids=[value["id"] for value in all_candidates(detail2)],
    )
    assert result2["approved_count"] == 1 and result2["skipped_count"] == 1
    rejected = await import_review(app, actor, [("Third", "B", (), ())], key="rejected")
    await app.reviews.decide(
        actor, import_id=rejected[1], decision="reject", selected_candidate_ids=[],
    )
    async with app.database.transaction() as session:
        count = len(
            list(
                await session.scalars(
                    select(KnowledgeFactRecord).where(
                        KnowledgeFactRecord.owner_id == actor,
                        KnowledgeFactRecord.provenance["origin"].astext == "anki",
                    )
                )
            )
        )
    assert count == 2


async def test_admin_settings_control_import_availability_and_limits(database):
    actor = await create_player(database, 7906, "anki-disabled")
    app = await application(database, actor)
    from sitg_bot.services.ai_administration import AIAdministrationService

    admin = await create_player(database, 7907, "anki-admin")
    async with app.database.transaction() as session:
        from sitg_bot.storage.models import PlatformAdministratorRecord

        session.add(PlatformAdministratorRecord(player_id=admin))
    service = AIAdministrationService(database, settings=app.settings)
    await app.initialize()
    settings = await service.read(admin)
    updated = await service.update(
        admin,
        expected_version=settings["version"],
        dissection_enabled=True,
        best_buzz_enabled=False,
        anki_tagging_enabled=True,
        anki_import_enabled=False,
        anki_import_limit=5,
        free={"dissection": 10, "best_buzz": 20, "anki_tagging": 3},
        premium={"dissection": None, "best_buzz": 40, "anki_tagging": 30},
        reset_period="day",
    )
    assert updated["anki_import_enabled"] is False
    assert updated["anki_import_limit"] == 5
    assert updated["anki_tagging_enabled"] is True
    assert updated["free"]["anki_tagging"] == 3
    with pytest.raises(AnalysisFeatureDisabledError):
        await stage(app, actor, package(("Fact", "B", (), ())), "blocked")


async def test_export_round_trips_owner_library_with_media_and_tags(database):
    actor = await create_player(database, 7908, "anki-exporter")
    app = await application(database, actor)
    from sitg_bot.services.knowledge_images import KnowledgeImageService

    image = await KnowledgeImageService(database).upload(
        actor, base64.b64encode(PNG).decode()
    )
    await app.mutate(
        actor, "create", {
            "title": "Exported fact", "description": "Line one\nLine two",
            "author": "Anne Author", "tag_names": ["history"],
            "links": [{"url": "https://example.org/a", "title": "Docs"}],
            "image_ids": [image["id"]],
        }
    )
    await app.mutate(actor, "create", {"title": "Second", "description": "B"})
    other = await create_player(database, 7940, "anki-export-foreign")
    await app.mutate(other, "create", {"title": "Foreign private fact", "description": "Secret"})
    async with database.transaction() as session:
        row = await session.scalar(select(KnowledgeFactRecord).where(
            KnowledgeFactRecord.owner_id == actor,
            KnowledgeFactRecord.title == "Exported fact",
        ))
        row.provenance = {"origin": "dissection", "private_packet": "PRIVATE_SENTINEL_7940"}
        exported_id = row.id
    exported = await app.anki.export_library(actor)
    data = base64.b64decode(exported)
    archive = zipfile.ZipFile(BytesIO(data))
    assert len(json_manifest(archive)) == 1
    parsed = read_package(data)
    by_title = {note.fields[0]: note for note in parsed.notes}
    assert "Exported fact" in by_title and "Second" in by_title
    exported_note = by_title["Exported fact"]
    assert exported_note.tags == ("history",)
    assert exported_note.guid == fact_guid(exported_id)
    assert exported_note.links == (("https://example.org/a", "Docs"),)
    assert exported_note.image_sources and all(
        source in parsed.media.values() for source in exported_note.image_sources
    )
    assert "Anne Author" in exported_note.fields[1]
    assert "Line one\nLine two" in exported_note.fields[1]
    # Private packet metadata and foreign-owner facts never enter the package.
    assert b"PRIVATE_SENTINEL_7940" not in archive.read("collection.anki2")
    assert {value.fields[0] for value in parsed.notes} == {"Exported fact", "Second"}


async def test_export_includes_legitimate_copied_attachments_not_only_uploaders(database):
    from sitg_bot.services.knowledge_images import KnowledgeImageService

    sender = await create_player(database, 7945, "anki-image-sender")
    recipient = await create_player(database, 7946, "anki-image-recipient")
    app = await application(database, sender)
    image = await KnowledgeImageService(database).upload(sender, base64.b64encode(PNG).decode())
    await app.mutate(sender, "create", {
        "title": "Copied image fact", "description": "Body", "image_ids": [image["id"]],
    })
    shared = await app.mutate(sender, "grant", {"recipient": str(recipient)})
    identity = UUID(str(shared["import_id"]))
    detail = await app.reviews.detail(recipient, identity)
    await app.reviews.decide(
        recipient, import_id=identity, decision="approve",
        selected_candidate_ids=[value["id"] for value in all_candidates(detail)],
    )
    parsed = read_package(base64.b64decode(await app.anki.export_library(recipient)))
    assert parsed.notes[0].image_sources
    assert parsed.media_bytes(parsed.notes[0].image_sources[0]) == PNG


async def test_repeated_deck_with_images_is_deduplicated_after_deletion(database):
    actor = await create_player(database, 7941, "anki-media-dedupe")
    app = await application(database, actor)
    notes = [("Image fact", "Body", (), ("img.png",))]
    for index in range(2):
        _, identity, detail = await import_review(
            app, actor, notes, media=(("img.png", PNG),), key=f"media-{index}",
        )
        result = await app.reviews.decide(
            actor, import_id=identity, decision="approve",
            selected_candidate_ids=[all_candidates(detail)[0]["id"]],
        )
        assert result["approved_count"] == (1 if index == 0 else 0)
        if index == 0:
            fact = (await app.facts(actor))["items"][0]
            await app.mutate(actor, "delete", {
                "fact_id": fact["fact_id"], "confirm_dissection_origin": False,
            })
    assert (await app.facts(actor))["total"] == 0
    assert not app.analysis.provider.classification_calls


def json_manifest(archive):
    import json

    return json.loads(archive.read("media"))


async def test_export_is_owner_scoped_and_empty_libraries_are_rejected(database):
    actor = await create_player(database, 7909, "anki-empty")
    other = await create_player(database, 7910, "anki-other")
    app = await application(database, actor)
    await app.mutate(other, "create", {"title": "Foreign", "description": "B"})
    with pytest.raises(ValueError, match="Nothing to export"):
        await app.anki.export_library(actor)


async def test_classification_applies_only_palette_tags_and_never_creates(database):
    actor = await create_player(database, 7911, "anki-classify")
    app = await application(database, actor)
    provider = app.analysis.provider
    staged, review_id, detail = await import_review(
        app,
        actor,
        [("Battle of Austerlitz", "Napoleon, 1805", (), ()),
         ("Speed of light", "299792458 m/s", (), ())],
    )
    palette = {item["name"] for item in (await app.tags(actor))["items"]}
    assert "history" in palette and "physics" in palette

    def respond(request):
        from sitg_bot.services.training_ai import FactClassification

        return tuple(
            FactClassification(candidate.candidate_id, ("history",))
            if "Austerlitz" in candidate.title
            else FactClassification(candidate.candidate_id, ())
            for candidate in request.candidates
        )

    provider.classification_response = respond
    result = await app.anki.classify(actor, review_id)
    assert result["status"] == "queued"
    await run_analysis(app)
    detail = await app.reviews.detail(actor, review_id)
    assert detail["ai_classification"]["status"] == "succeeded"
    by_title = {value["title"]: value for value in all_candidates(detail)}
    assert by_title["Battle of Austerlitz"]["suggested_tag_names"] == ["history"]
    assert by_title["Speed of light"]["suggested_tag_names"] == []
    # Deleting the suggested tag removes the suggestion without creating anything.
    removed = next(
        item for item in (await app.tags(actor))["items"] if item["name"] == "history"
    )
    await app.mutate(actor, "tag_delete", {"tag_id": removed["tag_id"]})
    detail = await app.reviews.detail(actor, review_id)
    assert all(value["suggested_tag_names"] == [] for value in all_candidates(detail))
    # ... and re-adding it restores the suggestion from the durable artifact.
    await app.mutate(actor, "tag_create", {"name": "history"})
    detail = await app.reviews.detail(actor, review_id)
    by_title = {value["title"]: value for value in all_candidates(detail)}
    assert by_title["Battle of Austerlitz"]["suggested_tag_names"] == ["history"]
    await app.mutate(actor, "tag_delete", {
        "tag_id": next(
            item["tag_id"] for item in (await app.tags(actor))["items"] if item["name"] == "history"
        )
    })
    await app.reviews.decide(
        actor, import_id=review_id, decision="approve",
        selected_candidate_ids=[value["id"] for value in all_candidates(detail)],
    )
    facts = {fact["title"]: fact for fact in (await app.facts(actor))["items"]}
    assert not facts["Battle of Austerlitz"]["tag_names"]


async def test_classification_is_quota_metered_and_refunded_on_failure(database):
    actor = await create_player(database, 7912, "anki-ai-quota")
    app = await application(database, actor, limit=2)
    provider = app.analysis.provider
    staged, review_id, detail = await import_review(
        app, actor, [("Fact one", "Body", (), ())]
    )
    await app.tags(actor)  # Classification uses an explicitly initialized palette.
    from sitg_bot.services.training_ai import ProviderOutcomeUncertain

    provider.classification_failures.append(ProviderOutcomeUncertain(
        "provider exploded", provider_request_id="fixture-uncertain-call",
    ))
    result = await app.anki.classify(actor, review_id)
    await run_analysis(app)
    async with app.database.transaction() as session:
        request = await session.scalar(
            select(TrainingAnalysisRequestRecord).where(
                TrainingAnalysisRequestRecord.request_id == result["request_id"]
            )
        )
        assert request.status == "failed"
        period = await session.scalar(
            select(TrainingUsagePeriodRecord).where(
                TrainingUsagePeriodRecord.player_id == actor,
                TrainingUsagePeriodRecord.feature == "anki_tag_classification",
            )
        )
        assert period is None or (period.settled, period.reserved) == (0, 0)
    retry = await app.anki.classify(actor, review_id)
    assert retry["request_id"] != result["request_id"]
    provider.classification_response = lambda request: ()
    await run_analysis(app)
    async with app.database.transaction() as session:
        request = await session.scalar(
            select(TrainingAnalysisRequestRecord).where(
                TrainingAnalysisRequestRecord.request_id == retry["request_id"]
            )
        )
        assert request.status == "succeeded"
        period = await session.scalar(
            select(TrainingUsagePeriodRecord).where(
                TrainingUsagePeriodRecord.player_id == actor,
                TrainingUsagePeriodRecord.feature == "anki_tag_classification",
            )
        )
        assert period.settled == 1 and period.reserved == 0


async def test_classification_requires_pending_anki_import_and_ai_availability(database):
    actor = await create_player(database, 7913, "anki-ai-boundaries")
    app = await application(database, actor)
    staged, review_id, detail = await import_review(app, actor, [("Fact", "B", (), ())])
    with pytest.raises(ValueError, match="No tags"):
        await app.anki.classify(actor, review_id)
    await app.tags(actor)
    await app.anki.classify(actor, review_id)
    await run_analysis(app)
    await app.reviews.decide(
        actor, import_id=review_id, decision="reject", selected_candidate_ids=[],
    )
    with pytest.raises(ValueError, match="not ready"):
        await app.anki.classify(actor, review_id)
    peer = await create_player(database, 7914, "anki-peer")
    collection = await app.mutate(actor, "grant", {"recipient": str(peer)})
    with pytest.raises(ValueError, match="Only Anki"):
        await app.anki.classify(peer, UUID(str(collection["import_id"])))
    # Unconfigured provider denies classification while import keeps working.
    unconfigured = KnowledgeApplication(
        database, settings=ProviderSettings("openai", "unconfigured")
    )
    unconfigured.entitlements = app.entitlements
    staged, review_id, detail = await import_review(
        unconfigured, actor, [("Another", "B", (), ())], key="no-ai"
    )
    await unconfigured.tags(actor)
    with pytest.raises(AnalysisFeatureDisabledError):
        await unconfigured.anki.classify(actor, review_id)


async def test_no_ai_tier_blocks_classification_but_not_plain_import(database):
    from sitg_bot.storage.models import TrainingAITierRecord

    actor = await create_player(database, 7915, "anki-no-ai")
    app = await application(database, actor)
    async with app.database.transaction() as session:
        session.add(TrainingAITierRecord(player_id=actor, tier="no_ai"))
    staged, review_id, detail = await import_review(app, actor, [("Fact", "B", (), ())])
    await app.tags(actor)
    with pytest.raises(AnalysisFeatureDisabledError):
        await app.anki.classify(actor, review_id)
    await app.reviews.decide(
        actor, import_id=review_id, decision="approve",
        selected_candidate_ids=[value["id"] for value in all_candidates(detail)],
    )
    assert (await app.facts(actor))["total"] == 1
    assert not app.analysis.provider.classification_calls
    assert not app.analysis.provider.extract_calls


async def test_concurrent_classification_admission_reuses_one_run(database):
    actor = await create_player(database, 7920, "anki-concurrent-ai")
    app = await application(database, actor, limit=1)
    await app.tags(actor)
    _, review_id, _ = await import_review(app, actor, [("Fact", "B", (), ())])
    results = await asyncio.gather(
        app.anki.classify(actor, review_id), app.anki.classify(actor, review_id),
        return_exceptions=True,
    )
    assert all(isinstance(value, dict) for value in results), results
    assert results[0]["request_id"] == results[1]["request_id"]
    await run_analysis(app)
    repeated = await app.anki.classify(actor, review_id)
    assert repeated["request_id"] == results[0]["request_id"]
    assert len(app.analysis.provider.classification_calls) == 1


async def test_distinct_classifications_cannot_overreserve_quota(database):
    actor = await create_player(database, 7943, "anki-ai-cap")
    app = await application(database, actor, limit=1)
    await app.tags(actor)
    reviews = [await import_review(app, actor, [(f"Fact {i}", "B", (), ())], key=f"ai-{i}")
               for i in range(2)]
    results = await asyncio.gather(*(
        app.anki.classify(actor, value[1]) for value in reviews
    ), return_exceptions=True)
    assert sum(isinstance(value, AnalysisQuotaExceededError) for value in results) == 1
    assert sum(isinstance(value, dict) for value in results) == 1
    assert not app.analysis.provider.classification_calls


async def test_classification_resumes_completed_batches_without_repeating_calls(database):
    from sitg_bot.services.training_ai import FactClassification
    from sitg_bot.storage.models import TrainingAnalysisArtifactRecord

    actor = await create_player(database, 7944, "anki-ai-checkpoint")
    app = await application(database, actor)
    await app.tags(actor)
    _, review_id, _ = await import_review(
        app, actor, [(f"Fact {i}", "Body", (), ()) for i in range(41)],
    )
    result = await app.anki.classify(actor, review_id)
    calls = 0

    def respond(request):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient fixture failure before second checkpoint")
        return tuple(FactClassification(value.candidate_id, ("history",))
                     for value in request.candidates)

    app.analysis.provider.classification_response = respond
    async with database.transaction() as session:
        request = await session.scalar(select(TrainingAnalysisRequestRecord).where(
            TrainingAnalysisRequestRecord.request_id == result["request_id"],
        ))
        artifact_id = request.artifact_id
    payload = {"artifact_id": str(artifact_id), "generation": 1}
    with pytest.raises(RuntimeError, match="transient fixture"):
        await app.analysis.execute_job(payload)
    async with database.transaction() as session:
        artifact = await session.get(TrainingAnalysisArtifactRecord, artifact_id)
        assert artifact.checkpoint["chunks_done"] == 1
    await app.analysis.execute_job(payload)
    sizes = [len(value.candidates) for value in app.analysis.provider.classification_calls]
    assert sizes == [40, 1, 1]
    detail = await app.reviews.detail(actor, review_id)
    assert detail["ai_classification"]["status"] == "succeeded"
    assert all(value["suggested_tag_names"] == ["history"] for value in all_candidates(detail))


async def test_import_switch_rechecked_at_approval_and_concurrent_quota(database):
    actor = await create_player(database, 7921, "anki-concurrent-import")
    app = await application(database, actor)
    await app.initialize()
    first = await import_review(app, actor, [("One", "B", (), ())], key="one")
    second = await import_review(app, actor, [("Two", "B", (), ())], key="two")
    async with database.transaction() as session:
        state = await session.get(TrainingPolicyStateRecord, 1)
        state.admin_features = {"anki": {"import_enabled": False, "import_limit": 1}}
    with pytest.raises(AnalysisFeatureDisabledError):
        await app.reviews.decide(
            actor, import_id=first[1], decision="approve",
            selected_candidate_ids=[all_candidates(first[2])[0]["id"]],
        )
    async with database.transaction() as session:
        state = await session.get(TrainingPolicyStateRecord, 1)
        state.admin_features = {"anki": {"import_enabled": True, "import_limit": 1}}
    results = await asyncio.gather(*(
        app.reviews.decide(
            actor, import_id=value[1], decision="approve",
            selected_candidate_ids=[all_candidates(value[2])[0]["id"]],
        ) for value in (first, second)
    ), return_exceptions=True)
    assert sum(isinstance(value, AnalysisQuotaExceededError) for value in results) == 1
    assert sum(isinstance(value, dict) for value in results) == 1
    assert (await app.facts(actor))["total"] == 1
    # The failed approval rolled back fingerprint claims and remains retryable.
    async with database.transaction() as session:
        state = await session.get(TrainingPolicyStateRecord, 1)
        state.admin_features = {"anki": {"import_enabled": True, "import_limit": None}}
    failed = (first, second)[next(
        index for index, value in enumerate(results) if isinstance(value, Exception)
    )]
    await app.reviews.decide(
        actor, import_id=failed[1], decision="approve",
        selected_candidate_ids=[all_candidates(failed[2])[0]["id"]],
    )
    assert (await app.facts(actor))["total"] == 2


async def test_migration_refuses_live_classification_and_roundtrips_terminal_data(database):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.exc import DBAPIError

    actor = await create_player(database, 7942, "anki-migration")
    app = await application(database, actor)
    await app.tags(actor)
    await app.mutate(actor, "create", {"title": "Keep saved fact", "description": "Body"})
    _, review_id, _ = await import_review(app, actor, [("Fact", "Body", (), ())])
    result = await app.anki.classify(actor, review_id)
    await database.close()
    with pytest.raises(DBAPIError, match="Cancel active Anki"):
        await asyncio.to_thread(command.downgrade, Config("alembic.ini"),
                                "0032_play_history_revision_index")
    async with database.transaction() as session:
        request = await session.scalar(select(TrainingAnalysisRequestRecord).where(
            TrainingAnalysisRequestRecord.request_id == result["request_id"],
        ))
        assert request.status == "queued"
    await app.analysis.cancel(owner_player_id=actor, request_id=result["request_id"])
    await database.close()
    await asyncio.to_thread(command.downgrade, Config("alembic.ini"),
                            "0032_play_history_revision_index")
    await asyncio.to_thread(command.upgrade, Config("alembic.ini"), "head")
    assert (await app.facts(actor))["total"] == 1
    async with database.transaction() as session:
        assert await session.get(KnowledgeImportRecord, review_id) is None
        period = await session.scalar(select(TrainingUsagePeriodRecord).where(
            TrainingUsagePeriodRecord.player_id == actor,
            TrainingUsagePeriodRecord.feature == "anki_tag_classification",
        ))
        assert period.reserved == period.settled == 0


async def test_foreign_import_is_not_readable_classifiable_or_approvable(database):
    owner = await create_player(database, 7922, "anki-owner")
    other = await create_player(database, 7923, "anki-intruder")
    app = await application(database, owner)
    _, review_id, detail = await import_review(app, owner, [("Private", "B", (), ())])
    await app.tags(other)
    assert not (await app.reviews.list(other))["items"]
    with pytest.raises(LookupError):
        await app.reviews.detail(other, review_id)
    with pytest.raises(LookupError):
        await app.anki.classify(other, review_id)
    with pytest.raises(LookupError):
        await app.reviews.decide(
            other, import_id=review_id, decision="approve",
            selected_candidate_ids=[all_candidates(detail)[0]["id"]],
        )
    assert not app.analysis.provider.classification_calls


@pytest.mark.parametrize("invalid", ["foreign_tag", "foreign_candidate", "duplicate"])
async def test_invalid_model_assignments_fail_and_refund(database, invalid):
    from sitg_bot.services.training_ai import FactClassification

    actor = await create_player(database, 7924, "anki-hallucination")
    app = await application(database, actor, limit=1)
    await app.tags(actor)
    _, review_id, _ = await import_review(app, actor, [("Fact", "Body", (), ())])

    def respond(request):
        identity = request.candidates[0].candidate_id
        if invalid == "foreign_candidate":
            return (FactClassification("not-this-review", ("history",)),)
        if invalid == "foreign_tag":
            return (FactClassification(identity, ("invented",)),)
        return (FactClassification(identity, ("history", "history")),)

    app.analysis.provider.classification_response = respond
    result = await app.anki.classify(actor, review_id)
    await run_analysis(app)
    detail = await app.reviews.detail(actor, review_id)
    assert detail["ai_classification"]["status"] == "failed"
    assert not all_candidates(detail)[0]["suggested_tag_names"]
    assert "invented" not in {value["name"] for value in (await app.tags(actor))["items"]}
    app.analysis.provider.classification_response = None
    retry = await app.anki.classify(actor, review_id)  # refunded single-unit allowance
    assert retry["request_id"] != result["request_id"]
    await run_analysis(app)
    detail = await app.reviews.detail(actor, review_id)
    assert detail["ai_classification"]["status"] == "succeeded"


@pytest.mark.parametrize("finish_review", [False, True])
async def test_cancellation_or_terminal_review_refunds_without_ai_call(database, finish_review):
    actor = await create_player(database, 7925, "anki-cancel")
    app = await application(database, actor, limit=1)
    await app.tags(actor)
    _, review_id, _ = await import_review(app, actor, [("Fact", "B", (), ())])
    result = await app.anki.classify(actor, review_id)
    if finish_review:
        await app.reviews.decide(actor, import_id=review_id, decision="reject")
    else:
        assert await app.analysis.cancel(owner_player_id=actor, request_id=result["request_id"])
    await run_analysis(app)
    assert not app.analysis.provider.classification_calls
    async with database.transaction() as session:
        period = await session.scalar(select(TrainingUsagePeriodRecord).where(
            TrainingUsagePeriodRecord.player_id == actor,
            TrainingUsagePeriodRecord.feature == "anki_tag_classification",
        ))
        assert period.reserved == period.settled == 0
        request = await session.scalar(select(TrainingAnalysisRequestRecord).where(
            TrainingAnalysisRequestRecord.request_id == result["request_id"],
        ))
        assert request.status == "cancelled"
