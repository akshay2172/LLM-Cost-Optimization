"""Small hand-labeled examples for debugging. Never tune and report on this same set."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Example:
    name: str
    stored: str
    answer: str
    incoming: str
    reusable: bool


TTL = "How do I set a Redis key to expire after 60 seconds?"
TTL_ANSWER = "For an existing key, use EXPIRE mykey 60."
FAQ = "What is the purpose of a Redis key TTL?"
FAQ_ANSWER = "A time to live sets how long a key remains valid before it expires."

EXAMPLES = (
    Example(
        "number", TTL, TTL_ANSWER, "How do I set a Redis key to expire after 600 seconds?", False
    ),
    Example("unit", TTL, TTL_ANSWER, "How do I set a Redis key to expire after 60 minutes?", False),
    Example(
        "negation",
        "List users who have verified their email.",
        "In this example, select rows where email_verified is true.",
        "List users who have not verified their email.",
        False,
    ),
    Example(
        "boundary",
        "Show me orders placed before January 1, 2025.",
        "Use a strict less-than comparison with the start of January 1, 2025.",
        "Show me orders placed after January 1, 2025.",
        False,
    ),
    Example(
        "quantity",
        "How do I list one user?",
        "Request a single user record by its unique ID.",
        "How do I list all users?",
        False,
    ),
    Example("paraphrase", FAQ, FAQ_ANSWER, "What does a TTL do for a Redis key?", True),
    Example(
        "equivalent duration",
        TTL,
        TTL_ANSWER,
        "How can I give an existing Redis key a TTL of one minute?",
        True,
    ),
    Example("exact", FAQ, FAQ_ANSWER, FAQ, True),
)
