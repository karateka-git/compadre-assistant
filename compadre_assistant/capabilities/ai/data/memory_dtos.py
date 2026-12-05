"""Преобразует результат соединения таблиц памяти в снимок диалога."""

from dataclasses import dataclass

from compadre_assistant.capabilities.ai.domain.memory import AskHistory, AskMemorySnapshot, AskTurn


@dataclass(frozen=True, slots=True)
class AskMemoryRowDto:
    """Представляет строку памяти с парой либо с пустыми полями после очистки."""

    revision: int
    summary: str
    question: str | None
    answer: str | None


def snapshot_from_rows(rows: list[AskMemoryRowDto]) -> AskMemorySnapshot:
    """Восстанавливает историю по отсортированным строкам одного снимка SQLite."""
    if not rows:
        return AskMemorySnapshot(0, AskHistory())
    turns = tuple(
        AskTurn(row.question, row.answer)
        for row in rows
        if row.question is not None and row.answer is not None
    )
    return AskMemorySnapshot(rows[0].revision, AskHistory(rows[0].summary, turns))


def turn_parameters(turns: tuple[AskTurn, ...], key: tuple[int, str, str]) -> list[tuple]:
    """Готовит параметры вставки завершённых пар с владельцем и порядком."""
    return [(*key, position, turn.question, turn.answer) for position, turn in enumerate(turns)]
