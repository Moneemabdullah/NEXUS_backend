"""Central, server-side permission policy. The model cannot influence these decisions."""

from dataclasses import dataclass
from enum import StrEnum

from app.agent.tools.base import PermissionLevel, ToolSpec
from app.models import AutonomyLevel


class Decision(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


@dataclass(frozen=True)
class PolicyDecision:
    decision: Decision
    reason: str


class PermissionPolicy:
    """Rules, in order:

    1. ADMIN tools are never run by the agent.
    2. SENSITIVE tools always need an explicit user approval.
    3. Tools flagged ``requires_approval`` need approval.
    4. WRITE tools need approval when the user's autonomy level is SUGGEST_ONLY.
    5. WRITE tools need approval at every autonomy level once untrusted external content
       (an email body, Classroom, Calendar or document text) has entered the turn: the call
       may follow instructions planted in that content rather than the user's request.
       That includes titles of tasks, schedule items, plan blocks and reminders (they may
       come from those sources): tools flagged ``returns_untrusted``, a proactive NEXUS
       notice in the context window, and a reply note quoting item titles.
       AUTONOMOUS opts out of routine approvals, not this one.
    6. Everything else (READ, and WRITE at ASK_BEFORE_ACTING/AUTONOMOUS) runs, because the
       user asked for it in this conversation.
    """

    def evaluate(
        self, tool: ToolSpec, autonomy: AutonomyLevel, *, untrusted_content: bool = False
    ) -> PolicyDecision:
        if tool.permission is PermissionLevel.ADMIN:
            return PolicyDecision(
                Decision.DENY, "Administrative actions are not available to the assistant."
            )
        if tool.permission is PermissionLevel.SENSITIVE:
            return PolicyDecision(
                Decision.REQUIRE_APPROVAL, "Sensitive actions need your approval."
            )
        if tool.requires_approval:
            return PolicyDecision(Decision.REQUIRE_APPROVAL, "This action needs your approval.")
        if tool.permission is PermissionLevel.WRITE and autonomy is AutonomyLevel.SUGGEST_ONLY:
            return PolicyDecision(
                Decision.REQUIRE_APPROVAL, "Your autonomy setting requires approval for changes."
            )
        # External content (email, documents, ...) must never steer a write without the owner,
        # whatever the autonomy level: AUTONOMOUS opts out of routine approvals, not this one.
        if tool.permission is PermissionLevel.WRITE and untrusted_content:
            return PolicyDecision(
                Decision.REQUIRE_APPROVAL,
                "Changes made after reading external content need your approval.",
            )
        return PolicyDecision(Decision.ALLOW, "Allowed.")
