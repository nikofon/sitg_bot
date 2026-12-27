import json
from dataclasses import replace
from uuid import UUID

import pytest

from sitg_bot.domain.game_rulesets import ExposureClaim
from sitg_bot.domain.game_settings import MAX_PLAYERS, GameSettings
from sitg_bot.domain.packet import (
    FLAT_PACKET_SCHEMA,
    MAX_PACKET_QUESTIONS,
    FlatPacket,
    Packet,
    Question,
    Theme,
    packet_question_fingerprints,
)
from sitg_bot.domain.seven_o_three_x import (
    AnswerCounts,
    EffectiveAnswer,
    QuestionIdentity,
    SevenOThreeXRuleset,
    fresh_packet_unit,
    packet_play_unit,
    ranking_key,
    recalculate_answers,
)
from sitg_bot.domain.seven_o_three_x_settings import SevenOThreeXSettings
from sitg_bot.packet_import import flat_packet_from_data, packet_from_data, packet_to_json
from sitg_bot.registries import DEFAULT_RULESETS


def flat_data():
    return {
        "schema": FLAT_PACKET_SCHEMA,
        "name": "Раунд 1 (Нажималка-lite, 20 вопросов)",
        "year": 2026,
        "lead_author": "Alice",
        "language": "pt-br",
        "testers": [" Pat  Smith ", "Pat Smith"],
        "questions": [
            {
                "text": "First question", "answer": "[Альберт] Эйнштейн",
                "accepted_answers": ["Einstein"], "rejected_answers": ["Newton"],
                "form": "Surname", "commentary": "Commentary", "source": "Source",
                "authors": [" Alice ", "Bob"],
            },
            {"text": "Second question", "answer": "A", "author": "Carol"},
        ],
    }


def unit():
    # Deliberately non-sorted UUIDs: order comes from placements, never UUIDs or a seed.
    return packet_play_unit(
        packet_id=UUID(int=1), packet_version_id=UUID(int=2),
        questions=(QuestionIdentity(UUID(int=30), UUID(int=40)),
                   QuestionIdentity(UUID(int=10), UUID(int=20))),
    )


def test_flat_json_round_trip_retains_question_fields_and_identity_names():
    packet = flat_packet_from_data(flat_data())
    assert packet.language == "pt-BR"
    assert packet.testers == ("Pat Smith", "Pat Smith")  # namesakes remain separate slots
    assert packet.questions[0].authors == ("Alice", "Bob")
    assert packet.questions[1].authors == ("Carol",)
    assert packet.questions[0].all_answers == ("[Альберт] Эйнштейн", "Einstein")
    encoded = json.loads(packet_to_json(packet))
    assert "themes" not in encoded
    assert all("value" not in question for question in encoded["questions"])
    assert flat_packet_from_data(encoded) == packet
    assert [q.text for q in packet.questions] == ["First question", "Second question"]
    assert len(packet_question_fingerprints(packet)) == 2


@pytest.mark.parametrize("changes", [
    {"schema": "7o3x.packet.v2"}, {"schema": "si.packet.v1"},
    {"themes": []}, {"name": " "}, {"questions": []}, {"questions": "wrong"},
    {"questions": [42]}, {"year": True}, {"year": "2026"}, {"year": 999},
    {"testers": [None]}, {"language": "not a language"},
])
def test_flat_invalid_packet_data(changes):
    with pytest.raises(ValueError):
        flat_packet_from_data({**flat_data(), **changes})


@pytest.mark.parametrize("changes", [
    {"value": 1}, {"value": None}, {"value": 0}, {"text": " "}, {"answer": ""},
    {"accepted_answers": "wrong"}, {"rejected_answers": [False]},
    {"authors": "Alice"}, {"authors": [""]}, {"source": None},
])
def test_flat_invalid_question_data(changes):
    data = flat_data()
    data["questions"][0].update(changes)
    with pytest.raises(ValueError):
        flat_packet_from_data(data)


@pytest.mark.parametrize("data", [[], [flat_data(), flat_data()], None, "packet"])
def test_flat_parser_requires_one_packet_object(data):
    with pytest.raises(ValueError, match="one object"):
        flat_packet_from_data(data)


def test_flat_question_limit_and_direct_domain_validation():
    question = Question("Q", "A", "")
    packet = FlatPacket("P", (question,) * MAX_PACKET_QUESTIONS)
    assert len(packet.questions) == MAX_PACKET_QUESTIONS
    with pytest.raises(ValueError, match="questions"):
        replace(packet, questions=packet.questions + (question,))
    with pytest.raises(ValueError, match="questions"):
        flat_packet_from_data({**flat_data(), "questions": [{}] * (MAX_PACKET_QUESTIONS + 1)})
    with pytest.raises(ValueError, match="value"):
        FlatPacket("P", (replace(question, value=1),))
    with pytest.raises(ValueError, match="text and answer"):
        FlatPacket("P", (replace(question, text=""),))


def test_si_json_shape_and_value_requirement_are_unchanged():
    packet = Packet("SI", (Theme("Theme", (Question("Q", "A", "", 10),)),))
    encoded = json.loads(packet_to_json(packet))
    assert "schema" not in encoded and "questions" not in encoded
    assert encoded["themes"][0]["questions"][0]["value"] == 10
    assert packet_from_data(encoded) == packet
    del encoded["themes"][0]["questions"][0]["value"]
    with pytest.raises(ValueError):
        packet_from_data(encoded)
    with pytest.raises(ValueError):
        Theme("No unvalued questions in SI", (Question("Q", "A", ""),))


def test_settings_defaults_updates_schema_and_shared_limits():
    ruleset = SevenOThreeXRuleset()
    settings = ruleset.parameters()
    assert (settings.correct_target, settings.incorrect_target) == (7, 3)
    assert (settings.minimum_players, settings.maximum_players) == (4, 4)
    assert settings == SevenOThreeXSettings.from_mapping(settings.to_dict())
    assert settings.updated({"correct_target": 10}).correct_target == 10
    assert settings.correct_target == 7
    definitions = {d.name: d.value_type for d in ruleset.parameter_definitions}
    assert definitions.keys() == settings.to_dict().keys()
    assert definitions["correct_target"] == definitions["incorrect_target"] == "integer"
    assert definitions["question_fully_read_indication"] == "boolean"
    assert definitions["answer_timeout"] == "number"
    assert not {"theme_count", "question_values", "minus_multiplier"} & definitions.keys()
    assert not any("theme" in name or "cost" in name for name in definitions)
    assert settings.shared_parameters() == {
        name: GameSettings().to_dict()[name] for name in settings.shared_parameters()
    }
    assert ruleset.parameters({"minimum_players": 1, "maximum_players": MAX_PLAYERS})
    # Targets may exceed packet size: a packet need not produce a winner or loser.
    assert ruleset.parameters({"correct_target": MAX_PACKET_QUESTIONS + 1})


@pytest.mark.parametrize("changes", [
    {"correct_target": 0}, {"incorrect_target": -1}, {"correct_target": True},
    {"incorrect_target": 3.5}, {"minimum_players": 0}, {"maximum_players": MAX_PLAYERS + 1},
    {"minimum_players": 5, "maximum_players": 4}, {"maximum_players": False},
    {"buzz_timeout": -1}, {"answer_timeout": float("inf")},
    {"question_token_delay": True}, {"question_token_target_chars": 201},
    {"pausing_allowed": 1}, {"question_values": [1]}, {"theme_count": "max"},
    {"minus_multiplier": 1}, {"game_start_to_first_theme_delay": 3},
])
def test_settings_reject_invalid_or_inapplicable_parameters(changes):
    with pytest.raises(ValueError):
        SevenOThreeXSettings.from_mapping(changes)
    with pytest.raises(ValueError):
        SevenOThreeXSettings().updated(changes)


def test_editor_and_content_contract_are_flat_and_json_only():
    ruleset = SevenOThreeXRuleset()
    settings = ruleset.parameters()
    editor = ruleset.packet_editor(settings)
    assert editor["page_collection"] == "questions"
    assert editor["import_formats"] == ("json",)
    assert "value" not in editor["question_fields"]
    assert "authors" in editor["question_fields"]
    assert "testers" in editor["packet_fields"]
    assert ruleset.validate_content(flat_packet_from_data(flat_data()), settings) == ()
    assert ruleset.validate_content(Packet("P", (Theme("T", (Question("Q", "A", "", 1),)),)),
                                    settings)
    with pytest.raises(TypeError):
        ruleset.packet_editor(GameSettings())
    # Activation: the shipped runtime is registered in the single composition owner.
    assert DEFAULT_RULESETS.get("7o3x", 1) == ruleset


def test_assignment_uses_every_question_in_placement_order_independent_of_seed():
    ruleset = SevenOThreeXRuleset()
    source = unit()
    plans = [ruleset.prepare_assignment(
        player_count=2, packet_version_ids=(source.packet_version_id,),
        available_play_units=(source,), parameters=ruleset.parameters(), seed=seed,
    ) for seed in ("one", "two")]
    for plan in plans:
        assert plan.play_units == (source,)
        assert plan.play_units[0].question_revision_ids == (UUID(int=40), UUID(int=20))
        assert plan.claims == (ExposureClaim("question", UUID(int=30)),
                               ExposureClaim("question", UUID(int=10)))
        assert plan.initial_state["exposure_boundary"] == "successful_start"
        assert plan.to_dict()["ruleset_key"] == "7o3x"
        assert plan.to_dict()["ruleset_version"] == 1
        assert json.loads(json.dumps(plan.to_dict())) == plan.to_dict()
    assert plans[0].play_units == plans[1].play_units


def test_assignment_is_immutable_and_defensively_copies_adapter_inputs():
    ruleset = SevenOThreeXRuleset()
    source = replace(unit(), metadata=dict(unit().metadata))
    plan = ruleset.prepare_assignment(
        player_count=1, packet_version_ids=(source.packet_version_id,),
        available_play_units=(source,), parameters=ruleset.parameters(), seed="fixed",
    )
    snapshot = plan.to_dict()
    source.metadata["question_count"] = 999
    snapshot["parameters"]["correct_target"] = 99
    snapshot["play_units"][0]["metadata"]["question_count"] = 99
    assert plan.parameters["correct_target"] == 7
    assert plan.play_units[0].metadata["question_count"] == 2
    for mapping in (plan.parameters, plan.initial_state, plan.play_units[0].metadata):
        with pytest.raises(TypeError):
            mapping["injected"] = 1


@pytest.mark.parametrize("count", [0, 2])
def test_assignment_rejects_not_exactly_one_packet(count):
    ruleset = SevenOThreeXRuleset()
    with pytest.raises(ValueError, match="ruleset_packet_limit_exceeded"):
        ruleset.prepare_assignment(
            player_count=1, packet_version_ids=(UUID(int=2),) * count,
            available_play_units=(unit(),), parameters=ruleset.parameters(),
        )


@pytest.mark.parametrize("count", [0, MAX_PLAYERS + 1, True, 1.5])
def test_planning_reuses_platform_player_hard_cap(count):
    violations = SevenOThreeXRuleset().validate_lobby(
        player_count=count, packet_count=1, available_play_units=(unit(),),
        parameters=SevenOThreeXSettings(),
    )
    assert violations[0].code == "ruleset_player_limit_exceeded"
    assert violations[0].details["maximum"] == MAX_PLAYERS


@pytest.mark.parametrize("units", [
    (), (unit(), unit()), (replace(unit(), kind="si_theme"),),
    (replace(unit(), question_revision_ids=()),),
    (replace(unit(), claims=(ExposureClaim("theme", UUID(int=30)),)),),
    (replace(unit(), metadata={"content_schema": FLAT_PACKET_SCHEMA, "question_count": 3}),),
    (replace(unit(), packet_version_id=UUID(int=999)),),
])
def test_assignment_rejects_unavailable_partial_or_wrong_packet_units(units):
    ruleset = SevenOThreeXRuleset()
    with pytest.raises(ValueError):
        ruleset.prepare_assignment(
            player_count=1, packet_version_ids=(UUID(int=2),),
            available_play_units=units, parameters=ruleset.parameters(),
        )


def test_adapter_freshness_is_all_or_nothing_and_question_based():
    source = unit()
    assert fresh_packet_unit(source, ()) == source
    assert fresh_packet_unit(source, (ExposureClaim("theme", UUID(int=30)),)) == source
    assert fresh_packet_unit(source, (ExposureClaim("question", UUID(int=999)),)) == source
    assert fresh_packet_unit(source, (source.claims[0],)) is None
    assert fresh_packet_unit(source, (source.claims[1],)) is None
    assert fresh_packet_unit(source, (), blocked=True) is None
    assert SevenOThreeXRuleset().validate_lobby(
        player_count=1, packet_count=1, available_play_units=(),
        parameters=SevenOThreeXSettings(),
    )[0].code == "insufficient_fresh_content"


def test_correction_preserves_canonical_identity_and_substitution_changes_it():
    original = unit()
    corrected = packet_play_unit(
        packet_id=original.logical_id, packet_version_id=UUID(int=3),
        questions=(QuestionIdentity(UUID(int=30), UUID(int=41)),
                   QuestionIdentity(UUID(int=10), UUID(int=21))),
    )
    assert corrected.claims == original.claims
    assert corrected.question_revision_ids != original.question_revision_ids
    substituted = packet_play_unit(
        packet_id=original.logical_id, packet_version_id=UUID(int=4),
        questions=(QuestionIdentity(UUID(int=31), UUID(int=42)),
                   QuestionIdentity(UUID(int=10), UUID(int=21))),
    )
    assert substituted.claims[0] != original.claims[0]
    assert substituted.claims[1] == original.claims[1]
    with pytest.raises(ValueError, match="repeat a logical question"):
        packet_play_unit(packet_id=UUID(int=1), packet_version_id=UUID(int=2), questions=(
            QuestionIdentity(UUID(int=3), UUID(int=4)),
            QuestionIdentity(UUID(int=3), UUID(int=5)),
        ))


def test_counters_and_terminal_thresholds_have_no_point_values():
    settings = SevenOThreeXSettings()
    counts = AnswerCounts()
    assert counts.add_answer(True) == AnswerCounts(1, 0)
    assert counts.add_answer(False).to_dict() == {"correct": 0, "incorrect": 1}
    assert counts == AnswerCounts()
    assert AnswerCounts(6, 2).terminal_status(settings) is None
    assert AnswerCounts(7, 2).terminal_status(settings) == "won"
    assert AnswerCounts(6, 3).terminal_status(settings) == "lost"
    with pytest.raises(ValueError, match="chronological answer facts"):
        AnswerCounts(7, 3).terminal_status(settings)
    with pytest.raises(ValueError):
        AnswerCounts(-1)
    with pytest.raises(ValueError):
        AnswerCounts(incorrect=True)


def test_ranking_winners_by_event_order_others_by_correct_then_mistakes_with_exact_ties():
    first = ranking_key(AnswerCounts(7, 2), won_at=10)
    second = ranking_key(AnswerCounts(7, 0), won_at=20)
    third = ranking_key(AnswerCounts(6, 3))
    fourth = ranking_key(AnswerCounts(5, 0))
    fifth = ranking_key(AnswerCounts(5, 1))
    assert first > second > third > fourth > fifth
    assert ranking_key(AnswerCounts(7, 0), won_at=10) == first
    assert ranking_key(AnswerCounts(5, 1)) == fifth
    with pytest.raises(ValueError):
        ranking_key(AnswerCounts(7), won_at=0)


@pytest.mark.parametrize("judgments,expected_outcome,expected_order", [
    ([True, False, True, False], "won", 30),
    ([False, True, False, True], "lost", None),
    ([None, False, True, False], "lost", None),
    ([True, None, True, False], "won", 30),
    ([True, None, None, False], None, None),
])
def test_corrected_chronological_facts_determine_first_crossing_without_replay(
    judgments, expected_outcome, expected_order,
):
    settings = SevenOThreeXSettings(correct_target=2, incorrect_target=2)
    facts = [EffectiveAnswer(i * 10, judgment) for i, judgment in enumerate(judgments, 1)]
    result = recalculate_answers(facts, settings)
    assert result.counts.correct == sum(value is True for value in judgments)
    assert result.counts.incorrect == sum(value is False for value in judgments)
    assert result.outcome == expected_outcome
    assert result.winning_order == expected_order
    assert recalculate_answers(facts, settings) == result


def test_counter_recalculation_requires_reproducible_increasing_event_order():
    for orders in ([0], [10, 10], [10, 1], [True], [1.5], ["1"]):
        with pytest.raises(ValueError, match="increasing positive orders"):
            recalculate_answers([EffectiveAnswer(i, True) for i in orders], SevenOThreeXSettings())


def test_answer_matching_is_shared_including_rejections_and_optional_parts():
    ruleset = SevenOThreeXRuleset()
    assert ruleset.judge_answer("Эйнштейн", ("[Альберт] Эйнштейн",))
    assert ruleset.judge_answer("центл Памптду", ("Центр Помпиду",))
    assert not ruleset.judge_answer("Newton", ("Newton",), rejected_answers=("Newton",))
