"""Anki deck-package interchange for the private knowledge library.

Owner-only export of saved facts and import through the existing durable
owner-private review flow. Plain import makes zero provider calls and works
without configured AI; the optional tag classification is a durable analysis
request that may only assign the importer's own existing palette tags.
"""

import base64
import binascii
import hashlib
import html
import json
from copy import deepcopy
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import func, select

from sitg_bot.domain.knowledge import (
    FACT_DESCRIPTION_MAX,
    FACT_LINKS_MAX,
    FACT_TAGS_MAX,
    FACT_TITLE_MAX,
    SourceLink,
    normalize_tag_name,
)
from sitg_bot.services.analysis_jobs import (
    AnalysisFeatureDisabledError,
)
from sitg_bot.services.anki_apkg import (
    MAX_EXPORT_NOTES,
    MAX_MEDIA_TOTAL_BYTES,
    MAX_PACKAGE_BYTES,
    AnkiPackageError,
    ExportNote,
    build_package,
    escape_text,
    read_package,
)
from sitg_bot.services.knowledge_images import MAX_IMAGE_BYTES, raster_content_type
from sitg_bot.services.training_access import require_trainee
from sitg_bot.storage.models import (
    KnowledgeFactRecord,
    KnowledgeFactTagRecord,
    KnowledgeImageRecord,
    KnowledgeImportRecord,
    KnowledgeTagRecord,
    TrainingAnalysisArtifactRecord,
    TrainingAnalysisRequestRecord,
    TrainingPolicyStateRecord,
)

#: Plain-import administration defaults, stored in training_policy_state.admin_features.
DEFAULT_IMPORT_ENABLED = True
DEFAULT_IMPORT_LIMIT = 1000
#: Classification palette and payload bounds.
MAX_CLASSIFICATION_TAGS = 200
CLASSIFICATION_BATCH_CANDIDATES = 40
CLASSIFICATION_BATCH_CHARACTERS = 12000
CLASSIFICATION_MAX_BATCHES = 32

CLASSIFY_REQUEST_PREFIX = "anki_classify"
IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def anki_admin_settings(state):
    """Read the admin-managed Anki import settings; absent values keep defaults."""
    features = state.admin_features or {} if state is not None else {}
    anki = features.get("anki")
    if not isinstance(anki, dict):
        anki = {}
    enabled = anki.get("import_enabled", DEFAULT_IMPORT_ENABLED)
    return {
        "import_enabled": enabled is not False,
        "import_limit": anki.get("import_limit", DEFAULT_IMPORT_LIMIT),
        "reset_period": features.get("reset_period") or "day",
    }


def classification_digest(candidates):
    """Content-only digest of review candidates; tags never change the identity."""
    payload = json.dumps(
        [
            {
                "id": value["id"],
                "content": {
                    key: content
                    for key, content in value["content"].items()
                    if key != "image_ids"
                },
            }
            for value in candidates
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def fact_guid(fact_id):
    """Stable note GUID per fact, so Anki re-imports update rather than duplicate."""
    return hashlib.sha1(("sitg-fact:" + str(fact_id)).encode()).hexdigest()[:10]


def _view_dict(result):
    from dataclasses import asdict

    return asdict(result)


class KnowledgeAnkiService:
    """Application-facing Anki import/export/classification flows."""

    def __init__(self, application):
        self.app = application
        self.database = application.database

    async def import_package(self, actor, source_base64, creation_key=None):
        """Parse an .apkg and stage an owner-private review; zero provider calls."""
        if len(source_base64) > 4 * ((MAX_PACKAGE_BYTES + 2) // 3):
            raise AnkiPackageError("Anki package exceeds the 4 MiB upload limit")
        try:
            data = base64.b64decode(source_base64, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("Anki package is not valid base64") from error
        package = read_package(data)
        key_hash = (
            hashlib.sha256(("anki_import:" + creation_key).encode()).hexdigest()
            if creation_key
            else None
        )
        async with self.database.transaction() as session:
            await require_trainee(session, actor, lock=True)
            state = await session.get(
                TrainingPolicyStateRecord, 1, with_for_update={"read": True}
            )
            settings = anki_admin_settings(state)
            if not settings["import_enabled"]:
                raise AnalysisFeatureDisabledError("Anki import is disabled")
            if key_hash:
                existing = await session.scalar(
                    select(KnowledgeImportRecord).where(
                        KnowledgeImportRecord.owner_id == actor,
                        KnowledgeImportRecord.creator_id == actor,
                        KnowledgeImportRecord.creation_key_hash == key_hash,
                    )
                )
                if existing is not None:
                    return {
                        "import_id": existing.id,
                        "status": existing.status,
                        "imported_count": 0,
                        "skipped_count": (existing.decision or {}).get("skipped_count", 0),
                        "skipped_details": [],
                    }
            candidates, skipped = await self._candidates(session, actor, package)
            review = KnowledgeImportRecord(
                id=uuid4(),
                owner_id=actor,
                creator_id=actor,
                type="anki",
                status="pending",
                creation_key_hash=key_hash,
                candidates=candidates,
            )
            session.add(review)
            await session.flush()
            return {
                "import_id": review.id,
                "status": "pending",
                "imported_count": 0,
                "skipped_count": sum(
                    count for reason, count in skipped.items() if reason.endswith("_notes")
                ),
                "skipped_details": [
                    {"reason": reason, "count": count}
                    for reason, count in sorted(skipped.items())
                    if count
                ],
            }

    async def _candidates(self, session, actor, package):
        skipped: dict[str, int] = dict(package.skipped)
        images: dict[str, UUID] = {}
        media_names = set(package.media.values())
        candidates = []
        media_bytes = 0
        for note in package.notes:
            title = " ".join(note.fields[0].split())
            description_lines = [note.fields[1].strip()] if len(note.fields) > 1 else []
            for index, value in enumerate(note.fields[2:], start=2):
                if value.strip():
                    label = (
                        note.field_names[index] if index < len(note.field_names)
                        else f"Field {index + 1}"
                    )
                    description_lines.append(f"{label}: {value.strip()}")
            description = "\n".join(line for line in description_lines if line)
            if not title or len(title) > FACT_TITLE_MAX:
                skipped["invalid_notes"] = skipped.get("invalid_notes", 0) + 1
                continue
            if not description or len(description) > FACT_DESCRIPTION_MAX:
                skipped["invalid_notes"] = skipped.get("invalid_notes", 0) + 1
                continue
            links = []
            for position, (url, link_title) in enumerate(note.links):
                if len(links) >= FACT_LINKS_MAX or len(link_title) > 200:
                    skipped["links"] = skipped.get("links", 0) + 1
                    continue
                try:
                    links.append(SourceLink(url, link_title, position))
                except ValueError:
                    skipped["links"] = skipped.get("links", 0) + 1
            image_ids = []
            for source in note.image_sources:
                if source not in media_names:
                    skipped["media"] = skipped.get("media", 0) + 1
                    continue
                if len(image_ids) >= 8:
                    skipped["images"] = skipped.get("images", 0) + 1
                    continue
                if source in images:
                    identity = images[source]
                else:
                    data = package.media_bytes(source, MAX_IMAGE_BYTES)
                    if data is None:
                        skipped["media"] = skipped.get("media", 0) + 1
                        continue
                    try:
                        content_type = raster_content_type(data)
                    except ValueError:
                        skipped["media"] = skipped.get("media", 0) + 1
                        continue
                    media_bytes += len(data)
                    if media_bytes > MAX_MEDIA_TOTAL_BYTES:
                        raise AnkiPackageError("Imported media exceeds the 32 MiB limit")
                    # Repeated decks must retain editable-content equality, including images.
                    identity = uuid5(
                        NAMESPACE_URL, f"sitg-anki-image:{actor}:{hashlib.sha256(data).hexdigest()}"
                    )
                    if await session.get(KnowledgeImageRecord, identity) is None:
                        session.add(
                            KnowledgeImageRecord(
                                id=identity,
                                owner_id=actor,
                                content_type=content_type,
                                data=data,
                            )
                        )
                    images[source] = identity
                if identity in image_ids:
                    continue
                image_ids.append(identity)
            if note.sound_count:
                skipped["audio"] = skipped.get("audio", 0) + note.sound_count
            tag_names = []
            for tag in note.tags:
                try:
                    name = normalize_tag_name(tag)
                except ValueError:
                    skipped["tags"] = skipped.get("tags", 0) + 1
                    continue
                if name in tag_names:
                    continue
                if len(tag_names) >= FACT_TAGS_MAX:
                    skipped["tags"] = skipped.get("tags", 0) + 1
                    continue
                tag_names.append(name)
            candidates.append(
                {
                    "id": uuid4().hex,
                    "guid": note.guid,
                    "content": {
                        "title": title,
                        "description": description,
                        "author": "",
                        "links": [
                            {"url": link.url, "title": link.title, "position": link.position}
                            for link in links
                        ],
                        "image_ids": [str(identity) for identity in image_ids],
                    },
                    "tag_names": tag_names,
                    "suggested_tag_names": [],
                }
            )
        return candidates, skipped

    async def export_library(self, actor):
        """Build a Legacy1 .apkg of the owner's saved facts; no private metadata."""
        async with self.database.transaction() as session:
            await require_trainee(session, actor)
            total = await session.scalar(
                select(func.count()).select_from(KnowledgeFactRecord).where(
                    KnowledgeFactRecord.owner_id == actor,
                    KnowledgeFactRecord.deleted_at.is_(None),
                )
            )
            if not total:
                raise ValueError("Nothing to export")
            if total > MAX_EXPORT_NOTES:
                raise ValueError(f"Export accepts at most {MAX_EXPORT_NOTES} facts")
            rows = list(
                await session.scalars(
                    select(KnowledgeFactRecord)
                    .where(
                        KnowledgeFactRecord.owner_id == actor,
                        KnowledgeFactRecord.deleted_at.is_(None),
                    )
                    .order_by(KnowledgeFactRecord.created_at, KnowledgeFactRecord.id)
                )
            )
            tag_rows = await session.execute(
                select(KnowledgeFactTagRecord.fact_id, KnowledgeTagRecord.name)
                .join(
                    KnowledgeTagRecord,
                    KnowledgeTagRecord.id == KnowledgeFactTagRecord.tag_id,
                )
                .join(KnowledgeFactRecord, KnowledgeFactRecord.id == KnowledgeFactTagRecord.fact_id)
                .where(
                    KnowledgeFactRecord.owner_id == actor,
                    KnowledgeFactRecord.deleted_at.is_(None),
                    KnowledgeTagRecord.owner_id == actor,
                )
                .order_by(KnowledgeTagRecord.name)
            )
            tags: dict[UUID, list[str]] = {}
            for fact_id, name in tag_rows:
                tags.setdefault(fact_id, []).append(name)
            image_ids = sorted({UUID(value) for row in rows for value in row.image_ids})
            images = {}
            media_bytes = 0
            for offset in range(0, len(image_ids), 16):
                batch = image_ids[offset:offset + 16]
                for image in await session.scalars(
                    # References come exclusively from this owner's saved facts.
                    # Permanent copies retain images uploaded by their original sender.
                    select(KnowledgeImageRecord).where(KnowledgeImageRecord.id.in_(batch))
                ):
                    media_bytes += len(image.data)
                    if media_bytes > MAX_MEDIA_TOTAL_BYTES:
                        raise AnkiPackageError("Exported media exceeds the 32 MiB limit")
                    images[image.id] = image
            notes = tuple(self._export_note(row, tags.get(row.id, []), images) for row in rows)
        package = build_package(notes, "SITG Knowledge Library")
        return base64.b64encode(package).decode("ascii")

    def _export_note(self, row, tag_names, images):
        media = []
        body = escape_text(row.description)
        for value in row.links:
            title = value.get("title") or value["url"]
            body += '<br><a href="' + html.escape(value["url"], quote=True) + '">'
            body += escape_text(title) + "</a>"
        for identity in row.image_ids:
            image = images.get(UUID(identity))
            if image is None:
                continue
            filename = f"sitg-{image.id.hex}.{IMAGE_EXTENSIONS[image.content_type]}"
            media.append((filename, image.data))
            body += f'<br><img src="{filename}">'
        if row.author:
            body += "<br>" + escape_text(row.author)
        return ExportNote(
            guid=fact_guid(row.id),
            front_html=escape_text(row.title),
            back_html=body,
            sort_text=row.title,
            tags=tuple(name.replace(" ", "_") for name in tag_names),
            created_ms=max(int(row.created_at.timestamp() * 1000), 1),
            media=tuple(media),
        )

    async def classify(self, actor, import_id):
        """Request LLM tag classification for a pending Anki import review."""
        async with self.database.transaction() as session:
            player = await require_trainee(session, actor, lock=True)
            row = await session.get(
                KnowledgeImportRecord, import_id, with_for_update=True, populate_existing=True
            )
            if row is None or row.owner_id != actor:
                raise LookupError("Import not found")
            if row.type != "anki":
                raise ValueError("Only Anki imports can be classified")
            if row.status != "pending":
                raise ValueError("Import is not ready for classification")
            if not self.app.provider_ready:
                raise AnalysisFeatureDisabledError("Training AI provider is not configured")
            tags = list(
                await session.scalars(
                    select(KnowledgeTagRecord.name)
                    .where(KnowledgeTagRecord.owner_id == actor)
                    .order_by(KnowledgeTagRecord.name)
                )
            )
            if not tags:
                raise ValueError("No tags are available for classification")
            if len(tags) > MAX_CLASSIFICATION_TAGS:
                raise ValueError(
                    f"Classification supports at most {MAX_CLASSIFICATION_TAGS} tags"
                )
            digest = classification_digest(row.candidates)
            prefix = f"{CLASSIFY_REQUEST_PREFIX}:{import_id}:"
            existing = await self._classification_request(session, row)
            if existing is not None:
                artifact = await session.get(TrainingAnalysisArtifactRecord, existing.artifact_id)
                if artifact is not None and existing.status in ("queued", "running"):
                    from datetime import UTC, datetime

                    await self.app.analysis._reconcile_artifact(
                        session, artifact, datetime.now(UTC)
                    )
                    await session.refresh(existing)
                if existing.status in ("queued", "running") or (
                    existing.status == "succeeded"
                    and existing.source.get("candidate_digest") == digest
                    and existing.source.get("tag_names") == tags
                ):
                    policy = await self.app.entitlements.policy_for(
                        session, actor, "anki_tag_classification"
                    )
                    if not policy.enabled:
                        raise AnalysisFeatureDisabledError("Anki classification is disabled")
                    return {
                        **_view_dict(self.app.analysis._view(existing, artifact=artifact)),
                        "import_id": import_id,
                    }
            from sitg_bot.services.training_ai import AnkiTagClassificationSource

            result = await self.app.analysis.request(
                session,
                owner_player_id=actor,
                source=AnkiTagClassificationSource(
                    import_id,
                    digest,
                    language=player.preferred_locale,
                    tag_names=tuple(tags),
                ),
                instructions="",
                idempotency_key=f"{prefix}{uuid4().hex}",
                private=True,
                units=1,
            )
            return {**_view_dict(result), "import_id": import_id}

    async def _classification_request(self, session, row):
        """Exact owner/import lookup; no bounded history or wildcard identity."""
        return await session.scalar(
            select(TrainingAnalysisRequestRecord)
            .where(
                TrainingAnalysisRequestRecord.owner_player_id == row.owner_id,
                TrainingAnalysisRequestRecord.kind == "anki_tag_classification",
                TrainingAnalysisRequestRecord.source["import_id"].astext == str(row.id),
            )
            .order_by(TrainingAnalysisRequestRecord.created_at.desc())
            .limit(1)
        )

    async def classification_state(self, session, row):
        """Latest classification request for one import, with sanitized error text."""
        request = await self._classification_request(session, row)
        if request is None:
            return None
        return {
            "request_id": request.request_id, "status": request.status,
            "error": "classification_failed" if request.error else None,
        }

    async def reconcile_classification(self, session, row):
        """Apply a succeeded classification to a still-pending review, palette-filtered.

        Suggestions are stored separately from plain Anki note tags and are
        re-filtered against the current palette at read and approval time, so
        the model never creates or resurrects tags.
        """
        if row.type != "anki" or row.status != "pending" or not row.candidates:
            return
        state = await self.classification_state(session, row)
        if state is None or state["status"] not in ("succeeded", "partially_succeeded"):
            return
        artifact = await session.scalar(
            select(TrainingAnalysisArtifactRecord)
            .where(
                TrainingAnalysisArtifactRecord.id
                == select(TrainingAnalysisRequestRecord.artifact_id)
                .where(TrainingAnalysisRequestRecord.request_id == state["request_id"])
                .scalar_subquery()
            )
        )
        if artifact is None or not artifact.payload:
            return
        payload = artifact.payload
        if payload.get("digest") != classification_digest(row.candidates):
            return
        assignments = payload.get("assignments") or {}
        palette = set(
            await session.scalars(
                select(KnowledgeTagRecord.name).where(
                    KnowledgeTagRecord.owner_id == row.owner_id
                )
            )
        )
        changed = False
        candidates = deepcopy(row.candidates)
        for candidate in candidates:
            suggested = [
                name
                for name in assignments.get(candidate["id"], [])
                if name in palette and name not in candidate.get("tag_names", [])
            ]
            suggested = list(dict.fromkeys(suggested))[:FACT_TAGS_MAX]
            if suggested != candidate.get("suggested_tag_names", []):
                candidate["suggested_tag_names"] = suggested
                changed = True
        if changed:
            row.candidates = candidates
            await session.flush()
