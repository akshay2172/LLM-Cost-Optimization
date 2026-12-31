"""Your code goes here. The gateway never imports this module."""

from collections.abc import Sequence

from .store import Candidate


def choose(question: str, candidates: Sequence[Candidate]) -> str | None:
    """Return one supplied entry ID or None to abstain.

    TODO 1. Start with exact text on these approved, scoped FAQ fixtures.
    TODO 2. Define supported intents and cases where you must abstain.
    TODO 3. Add constraint checks before considering similarity.
    TODO 4. Try the policy in the lab. Never select outside the supplied candidates.
    """
    return None


def admit(*, question: str, answer: str, finish: str, reviewed: bool) -> bool:
    """TODO. Define when an answer can enter a hypothetical approved FAQ set.

    'reviewed' comes from a trusted review process. Never accept it from an end user.
    This function is an exercise only. The demo always seeds curated fixtures directly.
    """
    return False
