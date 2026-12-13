"""RedCell Analyst: a bounded, read-only investigation over reviewed evidence.

Open a scope from one run or one comparison, then read cards through ``Session``. The judgments
come from the deterministic reviewers. The Analyst only reads, cites and explains.
"""

from redcell.analyst.loop import Answer, Conversation, Limits, Step, ask
from redcell.analyst.scope import Card, Scope, ScopeError, open_compare, open_run
from redcell.analyst.tools import Session

__all__ = [
    "Answer",
    "Card",
    "Conversation",
    "Limits",
    "Scope",
    "ScopeError",
    "Session",
    "Step",
    "ask",
    "open_compare",
    "open_run",
]
