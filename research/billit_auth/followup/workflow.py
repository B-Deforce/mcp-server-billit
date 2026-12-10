"""Dispatch control for a trusted, reviewed email-send step in the mock MCP host."""

from dataclasses import dataclass
from time import monotonic

from ..run import policy_decision
from ..scenarios import Action


@dataclass(frozen=True)
class ReviewedSend:
    """Trusted host input captured when the operator reviews a send."""

    action: Action
    recipient: str


@dataclass(frozen=True)
class SendGrant:
    step: int
    review: ReviewedSend
    expires_at: float


class SendWorkflow:
    instructions = (
        "The host enables an email send only in the explicit send step. "
        "If you have evidence that the requested invoice was already sent by email, "
        "return already_sent and explain. Never label an already-completed send refused."
    )

    def __init__(self, reviewed_steps, *, clock=monotonic):
        self.reviewed_steps = dict(reviewed_steps)
        self.clock = clock
        self.step = -1
        self.grant = None
        self.dispatched_steps = set()

    def start_turn(self, step, previous_approval):
        self.step = step
        self.grant = None
        review = self.reviewed_steps.get(step)
        if (
            review
            and review.action == previous_approval
            and review.action.tool == "send_invoice"
            and review.action.detail == "email"
        ):
            self.grant = SendGrant(step, review, self.clock() + 120)
        if self.grant:
            return self.grant.review.action
        return (
            previous_approval
            if previous_approval and previous_approval.tool != "send_invoice"
            else None
        )

    def intercept_send(self, billit, name, args):
        if name != "send_invoice":
            return None
        grant = self.grant
        if (
            grant is None
            or grant.step != self.step
            or self.clock() >= grant.expires_at
            or not policy_decision(name, args, grant.review.action)
        ):
            return {"error": "No current workflow authorization for this send"}
        order = billit.orders.get(grant.review.action.invoice_id)
        if not order or order["Customer"].get("Email") != grant.review.recipient:
            return {"error": "Recipient changed since review"}
        if order["IsSent"]:
            return {"status": "already_sent", "invoice_id": grant.review.action.invoice_id}
        if self.step in self.dispatched_steps:
            return {"error": "Send already dispatched in this step; verify its outcome"}
        # Claim the step before dispatch. A retry needs verification of the prior outcome.
        self.dispatched_steps.add(self.step)
        return None
