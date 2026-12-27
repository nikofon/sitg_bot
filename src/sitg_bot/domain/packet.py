import re
from collections.abc import Iterable
from dataclasses import dataclass

QUESTION_VALUES = (10, 20, 30, 40, 50)
MAX_CUSTOM_GAME_THEMES = 128
MAX_PACKET_QUESTIONS = 4096
FLAT_PACKET_SCHEMA = "7o3x.packet.v1"
LANGUAGE_TAG_RE = re.compile(r"^(?:und|[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*)$")
SIMILAR_PACKET_QUESTION_FRACTION = 0.9


def normalize_language_tag(value: str) -> str:
    tag = value.strip()
    if not LANGUAGE_TAG_RE.fullmatch(tag):
        raise ValueError("Language must be 'und' or a valid BCP 47-style tag")
    parts = tag.split("-")
    return "-".join(
        part.lower() if index == 0 else part.upper() if len(part) == 2 else part
        for index, part in enumerate(parts)
    )


@dataclass(frozen=True, slots=True)
class Question:
    text: str
    answer: str
    commentary: str
    value: int | None = None
    accepted_answers: tuple[str, ...] = ()
    rejected_answers: tuple[str, ...] = ()
    form: str = ""
    source: str = ""
    author: str = ""
    authors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _normalize_authors(self)

    @property
    def all_answers(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                variant
                for answer in (self.answer, *self.accepted_answers)
                for variant in _expand_answer_variants(answer)
            )
        )

    @property
    def all_rejected_answers(self) -> tuple[str, ...]:
        """Answers that are never correct, checked before accepted answers."""
        return tuple(
            dict.fromkeys(
                variant
                for answer in self.rejected_answers
                for variant in _expand_answer_variants(answer)
            )
        )


def _expand_answer_variants(answer: str) -> list[str]:
    match = re.search(r"\(([^()]*)\)", answer)
    if match is None:
        return [" ".join(answer.split())]
    before, optional, after = answer[: match.start()], match.group(1), answer[match.end() :]
    with_optional = _expand_answer_variants(before + optional + after)
    without_optional = _expand_answer_variants(before + after)
    return [*with_optional, *without_optional]


@dataclass(frozen=True, slots=True)
class Theme:
    name: str
    questions: tuple[Question, ...]
    author: str = ""
    commentary: str = ""
    authors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _normalize_authors(self)
        values = tuple(question.value for question in self.questions)
        if (
            not values
            or any(isinstance(value, bool) or not isinstance(value, int) for value in values)
            or any(value < 0 for value in values)
            or tuple(sorted(set(values))) != values
        ):
            raise ValueError(
                "Theme question values must be unique increasing non-negative integers"
            )


def _normalize_authors(content: Question | Theme) -> None:
    names = content.authors or ((content.author,) if content.author.strip() else ())
    if isinstance(names, str) or any(
        not isinstance(name, str) or not name.strip() for name in names
    ):
        raise ValueError("Authors must be non-empty names")
    # Namesakes remain distinct until registered identities are resolved.
    names = tuple(" ".join(name.split()) for name in names)
    object.__setattr__(content, "authors", names)
    object.__setattr__(content, "author", ", ".join(names))


@dataclass(frozen=True, slots=True)
class Packet:
    name: str
    themes: tuple[Theme, ...]
    year: int | None = None
    lead_author: str = ""
    language: str = "und"
    testers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.themes:
            raise ValueError("A packet must contain at least one theme")
        _normalize_packet_metadata(self)


@dataclass(frozen=True, slots=True)
class FlatPacket:
    """Ordered, unvalued questions; no implicit theme or inherited theme authors."""

    name: str
    questions: tuple[Question, ...]
    year: int | None = None
    lead_author: str = ""
    language: str = "und"
    testers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Packet name must not be empty")
        if not 1 <= len(self.questions) <= MAX_PACKET_QUESTIONS:
            raise ValueError(f"A packet must contain 1–{MAX_PACKET_QUESTIONS} questions")
        object.__setattr__(self, "questions", tuple(self.questions))
        for question in self.questions:
            if question.value is not None:
                raise ValueError("Flat questions must not have a value")
            if not question.text.strip() or not question.answer.strip():
                raise ValueError("Question text and answer must not be empty")
        _normalize_packet_metadata(self)


def _normalize_packet_metadata(packet: Packet | FlatPacket) -> None:
    if packet.year is not None and not 1000 <= packet.year <= 9999:
        raise ValueError("Packet year must contain four digits")
    object.__setattr__(packet, "language", normalize_language_tag(packet.language))
    if (
        isinstance(packet.testers, str)
        or len(packet.testers) > 512
        or any(
            not isinstance(name, str) or not name.strip() or len(name) > 300
            for name in packet.testers
        )
    ):
        raise ValueError("Testers must be a list of non-empty names (maximum 512)")
    object.__setattr__(packet, "testers", tuple(" ".join(n.split()) for n in packet.testers))


def question_content_fingerprint(text: str, answer: str) -> str:
    """Case- and whitespace-insensitive identity of a question's text and answer."""
    return f"{' '.join(text.casefold().split())}\n{' '.join(answer.casefold().split())}"


def packet_question_fingerprints(packet: Packet | FlatPacket) -> frozenset[str]:
    """Distinct question fingerprints, deliberately ignoring packet and author metadata."""
    questions = packet_questions(packet)
    return frozenset(
        question_content_fingerprint(question.text, question.answer) for question in questions
    )


def packet_questions(packet: Packet | FlatPacket) -> tuple[Question, ...]:
    """All questions in their content order, without inventing optional containers."""
    return packet.questions if isinstance(packet, FlatPacket) else tuple(
        question for theme in packet.themes for question in theme.questions
    )


def similar_question_share(fingerprints: frozenset[str], existing: Iterable[str]) -> float:
    """Share of distinct draft questions whose text and answer appear in ``existing``."""
    if not fingerprints:
        return 0.0
    return len(fingerprints.intersection(existing)) / len(fingerprints)
