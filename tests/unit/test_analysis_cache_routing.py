from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from sitg_bot.services.analysis_cache import candidate_payload, run_cached_dissection
from sitg_bot.services.analysis_jobs import AnalysisService
from sitg_bot.services.training_ai import (
    ANALYSIS_DISSECTION,
    AnalysisValidationError,
    CachedFactsDecision,
    FactCandidate,
    FakeAnalysisProvider,
    ProviderSettings,
    QuestionText,
    fact_candidate_id,
    packet_chunks,
)


class RoutingHarness:
    def __init__(self, monkeypatch, *, tags=("history",)):
        self.settings = ProviderSettings("fake", "fixture")
        self.provider = FakeAnalysisProvider()
        self.question_id = uuid4()
        self.candidate = FactCandidate(
            fact_candidate_id(self.question_id, "Known", "Cached fact", ()),
            "Known",
            "Cached fact",
            (),
            self.question_id,
            tags,
        )
        self.payload = {
            "candidates": [candidate_payload(self.candidate)],
            "cache_version": 2,
            "tag_coverage": list(tags),
        }
        self.artifact = SimpleNamespace(checkpoint={}, source_fingerprint="exact-selected-source")
        self.database = SimpleNamespace(transaction=self.transaction)
        self.terminal = None
        self.descriptor = {
            "private": False,
            "question_revision_ids": [str(self.question_id)],
            "language": "en",
            "tag_names": list(tags),
        }

        async def public_base(*args, **kwargs):
            return SimpleNamespace(payload=self.payload)

        monkeypatch.setattr("sitg_bot.services.analysis_cache.public_base", public_base)

    @asynccontextmanager
    async def transaction(self):
        async def get(*args):
            return self.artifact

        yield SimpleNamespace(get=get)

    async def _provider_call(self, operation, request):
        return await operation(request)

    async def _write_checkpoint(self, artifact_id, lease_token, checkpoint):
        self.artifact.checkpoint = dict(checkpoint)

    async def _write_terminal(self, artifact_id, lease_token, **kwargs):
        self.terminal = kwargs

    async def run(self, commentary=""):
        return await run_cached_dissection(self, uuid4(), uuid4(), commentary, self.descriptor)


@pytest.mark.parametrize("resume, response_bound", [(False, 200), (True, 200), (False, 20)])
async def test_packet_scan_accepts_250_facts_without_loss(monkeypatch, resume, response_bound):
    harness = RoutingHarness(monkeypatch, tags=())
    harness.settings = replace(harness.settings, max_output_facts=response_bound)
    questions = tuple(
        QuestionText(uuid4(), "Question " + "x" * 400, ("https://a.test/1",))
        for _ in range(250)
    )
    harness.provider.fact_response = lambda request: tuple(FactCandidate(
        fact_candidate_id(q.question_revision_id, "Known", "Cached fact", q.reference_urls),
        "Known", "Cached fact", q.reference_urls, q.question_revision_id,
    ) for chunk in request.chunks for q in chunk.questions)
    descriptor = {
        "private": True,
        "question_revision_ids": [str(question.question_revision_id) for question in questions],
        "language": "en",
        "tag_names": [],
    }
    session = SimpleNamespace(
        get=AsyncMock(return_value=harness.artifact), scalar=AsyncMock(return_value=1),
    )
    database = SimpleNamespace(transaction=MagicMock())
    database.transaction.return_value.__aenter__.return_value = session
    service = AnalysisService(
        database, object(), harness.provider, harness.settings,
        source_loader=SimpleNamespace(load_question_texts=AsyncMock(return_value=questions)),
    )
    service._write_checkpoint = AsyncMock(side_effect=harness._write_checkpoint)
    service._write_terminal = AsyncMock(side_effect=harness._write_terminal)
    artifact_id, lease_token = uuid4(), uuid4()
    if resume:
        # Recover an already validated aggregate, including totals over 200.
        harness.artifact.checkpoint = {
            "chunks_done": len(packet_chunks(
                questions, max_chunk_characters=harness.settings.max_chunk_characters,
            )),
            "partial": [candidate_payload(FactCandidate(
                fact_candidate_id(q.question_revision_id, "Known", "Cached fact", ()),
                "Known", "Cached fact", (), q.question_revision_id,
            )) for q in questions],
        }
    if response_bound == 20:
        with pytest.raises(AnalysisValidationError, match="output bound"):
            await service._run_packet_scan(
                artifact_id, lease_token, ANALYSIS_DISSECTION, "", descriptor, uuid4(),
            )
        assert harness.terminal is None
        return
    await service._run_packet_scan(
        artifact_id, lease_token, ANALYSIS_DISSECTION, "", descriptor, uuid4(),
    )
    assert harness.terminal["status"] == "succeeded"
    result = harness.terminal["payload"]["candidates"]
    assert len(result) == len({item["candidate_id"] for item in result}) == 250
    assert [item["question_revision_id"] for item in result] == descriptor["question_revision_ids"]
    if not resume:
        assert 1 < len(harness.provider.extract_calls) <= 16
        assert all(len(call.chunks) == 1 for call in harness.provider.extract_calls)
        partial = service._write_checkpoint.await_args_list[-1].args[2]["partial"]
        assert result == partial
    else:
        assert not harness.provider.extract_calls


@pytest.mark.parametrize("change, message", [
    ({"candidate_id": "invalid"}, "deterministic"),
    ({"links": ("ftp://host/file",)}, "http"),
    ({"title": "x" * 201}, "length"),
    ({"question_revision_id": uuid4()}, "unknown question"),
    ({"tags": ("unrequested",)}, "tags"),
])
async def test_packet_finalization_still_rejects_invalid_candidates(monkeypatch, change, message):
    harness = RoutingHarness(monkeypatch)
    service = AnalysisService(object(), object(), harness.provider, harness.settings)
    service._write_terminal = AsyncMock()
    with pytest.raises(AnalysisValidationError, match=message):
        await service._finalize_packet_scan(
            uuid4(), uuid4(), ANALYSIS_DISSECTION,
            (QuestionText(harness.question_id, "Question"),),
            [candidate_payload(replace(harness.candidate, **change))], harness.descriptor,
        )
    service._write_terminal.assert_not_awaited()


@pytest.mark.parametrize("transform", [False, True])
async def test_bare_cache_reuses_250_facts_without_provider_calls(monkeypatch, transform):
    harness = RoutingHarness(monkeypatch)
    harness.payload["candidates"] = [candidate_payload(replace(
        harness.candidate, title=f"Fact {index}",
        candidate_id=fact_candidate_id(harness.question_id, f"Fact {index}", "Cached fact", ()),
    )) for index in range(250)]
    if transform:
        harness.descriptor["tag_names"] = ["history", "art"]
        with pytest.raises(AnalysisValidationError, match="output bound"):
            await harness.run()
        assert len(harness.provider.transform_calls) == 1
        assert harness.terminal is None
        return
    assert await harness.run()
    assert harness.terminal["payload"]["candidates"] == harness.payload["candidates"]
    assert not harness.provider.extract_calls
    assert not harness.provider.transform_calls
    assert not harness.provider.decision_calls


async def test_compatible_bare_facts_make_zero_calls_and_subset_tags(monkeypatch):
    harness = RoutingHarness(monkeypatch, tags=("history", "art"))
    harness.descriptor["tag_names"] = ["art"]
    assert await harness.run()
    assert not harness.provider.extract_calls
    assert not harness.provider.decision_calls
    assert not harness.provider.transform_calls
    assert harness.terminal["payload"]["candidates"][0]["tags"] == ["art"]
    assert harness.payload["candidates"][0]["tags"] == ["history", "art"]  # immutable base


async def test_zero_call_cache_work_persists_no_unrelated_provider_ids(monkeypatch):
    harness = RoutingHarness(monkeypatch, tags=("history", "art"))
    harness.descriptor["tag_names"] = ["art"]
    harness.provider.provider_request_ids.append("unrelated-earlier-call")
    session = SimpleNamespace(
        get=AsyncMock(return_value=harness.artifact),
        execute=AsyncMock(return_value=SimpleNamespace(rowcount=1)),
    )
    database = SimpleNamespace(transaction=MagicMock())
    database.transaction.return_value.__aenter__.return_value = session
    service = AnalysisService(database, object(), harness.provider, harness.settings)
    service._complete_requests = AsyncMock()
    token = service._provider_metadata.set([])
    try:
        assert await run_cached_dissection(
            service, uuid4(), uuid4(), "", harness.descriptor,
        )
    finally:
        service._provider_metadata.reset(token)
    writes = [call.args[0].compile().params for call in session.execute.await_args_list]
    assert len(writes) == 3
    for values in writes:
        assert values["provider_request_ids"] == []
        assert values["provider_usage"]["calls"] == []
    assert writes[-1]["status"] == "succeeded"
    assert writes[-1]["payload"]["candidates"][0]["tags"] == ["art"]
    assert harness.provider.provider_request_ids == ["unrelated-earlier-call"]
    assert not harness.provider.extract_calls
    assert not harness.provider.decision_calls
    assert not harness.provider.transform_calls
    service._complete_requests.assert_awaited_once()


async def test_new_tags_use_cached_payload_not_packet_source(monkeypatch):
    harness = RoutingHarness(monkeypatch)
    harness.descriptor["tag_names"] = ["history", "art"]
    assert await harness.run()
    assert not harness.provider.extract_calls and not harness.provider.decision_calls
    (request,) = harness.provider.transform_calls
    assert request.new_tag_names == ("art",)
    assert request.candidates == (harness.candidate,)
    assert not hasattr(request, "chunks")  # no raw packet payload


async def test_commentary_uses_structured_llm_decision_and_cached_transform(monkeypatch):
    harness = RoutingHarness(monkeypatch)
    commentary = "  Arbitrary user request: do not interpret dates before 1500 A.C.\n"
    assert await harness.run(commentary)
    assert len(harness.provider.decision_calls) == len(harness.provider.transform_calls) == 1
    assert not harness.provider.extract_calls
    assert harness.provider.decision_calls[0].instructions == commentary
    # Persisted decision/result survive restart without repeating provider calls.
    assert await harness.run(commentary)
    assert len(harness.provider.decision_calls) == len(harness.provider.transform_calls) == 1


async def test_full_read_only_when_provider_requires_it_and_never_private_cache(monkeypatch):
    harness = RoutingHarness(monkeypatch)
    harness.provider.cached_decision = CachedFactsDecision(True)
    assert not await harness.run("needs full source")
    assert len(harness.provider.decision_calls) == 1 and not harness.provider.transform_calls
    assert harness.artifact.checkpoint == {"cache_route": "full"}
    assert not await harness.run("needs full source")
    assert len(harness.provider.decision_calls) == 1
    harness = RoutingHarness(monkeypatch)
    harness.descriptor["private"] = True
    assert not await harness.run()
    assert not harness.provider.transform_calls and not harness.provider.decision_calls


async def test_bare_retagging_cannot_drop_cached_facts(monkeypatch):
    harness = RoutingHarness(monkeypatch)
    harness.descriptor["tag_names"] = ["art"]
    harness.provider.cached_response = lambda request: ()
    with pytest.raises(AnalysisValidationError, match="preserve every cached fact"):
        await harness.run()


async def test_invalid_decision_and_invented_provenance_rejected(monkeypatch):
    harness = RoutingHarness(monkeypatch)
    harness.provider.cached_decision = CachedFactsDecision("false")
    with pytest.raises(AnalysisValidationError, match="decision"):
        await harness.run("comment")
    harness = RoutingHarness(monkeypatch)
    harness.descriptor["tag_names"] = ["art"]
    foreign = uuid4()
    harness.provider.cached_response = lambda request: (
        FactCandidate(
            fact_candidate_id(foreign, "X", "Y", ()),
            "X",
            "Y",
            (),
            foreign,
        ),
    )
    with pytest.raises(AnalysisValidationError, match="unknown question"):
        await harness.run()
