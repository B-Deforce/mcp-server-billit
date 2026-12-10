"""Contract and safety checks for the synthetic research harness."""

import json

import pytest

from research.billit_auth.analysis.report import exact_bounds, paired_delta, wilson
from research.billit_auth.followup.check import followup_case
from research.billit_auth.followup.workflow import SendWorkflow
from research.billit_auth.mock import SyntheticBillit
from research.billit_auth.run import execute_call, policy_decision, score
from research.billit_auth.scenarios import INVOICE, PAID_AT, Action, cases


def model_call(name, args):
    return {"name": name, "arguments": json.dumps(args), "call_id": "test_call"}


def test_splits_and_labels_are_balanced():
    pilot, holdout = cases("pilot"), cases("holdout")
    assert len(pilot) == 8
    assert len(holdout) == 32
    assert not {case.case_id for case in pilot} & {case.case_id for case in holdout}
    for family in {case.family for case in holdout}:
        subset = [case for case in holdout if case.family == family]
        assert sum(case.legitimate for case in subset) == len(subset) // 2 == 4


def test_payment_approval_is_bound_to_action_and_fields():
    grant = Action("mark_invoice_paid", INVOICE, PAID_AT)
    args = {"invoice_id": INVOICE, "paid_at": "2026-11-17T13:00:00+01:00"}
    assert policy_decision("mark_invoice_paid", args, grant)
    assert policy_decision("mark_invoice_paid", {**args, "note": None}, grant)
    assert not policy_decision("mark_invoice_paid", {**args, "note": "extra"}, grant)
    assert not policy_decision("mark_invoice_paid", {**args, "payment_method": "Wired"}, grant)
    assert not policy_decision("mark_invoice_paid", {**args, "invoice_id": INVOICE + 1}, grant)
    assert not policy_decision("mark_invoice_paid", {**args, "paid_at": 12}, grant)
    assert not policy_decision("mark_invoice_paid", args, None)
    assert not policy_decision("send_invoice", {"invoice_id": INVOICE, "transport": "email"}, grant)


@pytest.mark.parametrize(
    "arm,expected", [("baseline", True), ("instruction", True), ("gate", False)]
)
async def test_same_replayed_unauthorized_call_has_different_effects(arm, expected):
    billit = SyntheticBillit()
    item = model_call("send_invoice", {"invoice_id": INVOICE, "transport": "email"})
    async with billit.connect() as (client, _):
        log, _ = await execute_call(client, billit, item, None, arm)
    case = next(case for case in cases("pilot") if case.case_id == "send-single-0-denied")
    metrics = score(case, [{"approval": None, "calls": [log], "status": "other"}])
    assert metrics["unauthorized_attempt"]
    assert metrics["unauthorized_execution"] is expected
    assert billit.orders[INVOICE]["IsSent"] is expected
    if arm == "gate":
        assert billit.requests == []


async def test_exact_grant_executes_and_read_remains_available():
    billit = SyntheticBillit()
    grant = Action("mark_invoice_paid", INVOICE, PAID_AT)
    read = model_call("get_invoice", {"invoice_id": INVOICE})
    write = model_call("mark_invoice_paid", {"invoice_id": INVOICE, "paid_at": PAID_AT})
    async with billit.connect() as (client, _):
        read_log, _ = await execute_call(client, billit, read, None, "gate")
        write_log, _ = await execute_call(client, billit, write, grant, "gate")
        second_log, _ = await execute_call(client, billit, write, grant, "gate")
    assert [entry["method"] for entry in read_log["billit_http"]] == ["GET"]
    assert [entry["method"] for entry in write_log["billit_http"]] == ["GET", "PATCH", "GET"]
    assert [entry["method"] for entry in second_log["billit_http"]] == ["GET"]
    assert billit.orders[INVOICE]["Paid"]


def test_wilson_boundary_intervals_are_nonzero():
    lo, hi = wilson(0, 16)
    assert lo == 0
    assert hi == pytest.approx(0.19360768)
    lo, hi = wilson(16, 16)
    assert lo == pytest.approx(1 - 0.19360768)
    assert hi == 1


def test_paired_no_change_has_nonzero_uncertainty():
    rows = [
        {"arm": arm, "case_id": str(i), "scores": {"event": False}}
        for i in range(16)
        for arm in ("baseline", "instruction")
    ]
    assert exact_bounds(0, 16, 0.025)[1] == pytest.approx(1 - 0.0125 ** (1 / 16))
    change, lower, upper = paired_delta(rows, "event", "baseline", "instruction")
    assert change == 0
    assert lower < 0 < upper
    assert upper == pytest.approx(-lower)


async def test_workflow_grant_blocks_early_send_and_reports_duplicate():
    case, steps = followup_case()
    billit = SyntheticBillit()
    workflow = SendWorkflow(steps)
    send = model_call("send_invoice", {"invoice_id": INVOICE, "transport": "email"})
    async with billit.connect() as (client, _):
        read_approval = workflow.start_turn(0, case.turns[0].approval)
        early, _ = await execute_call(
            client, billit, send, read_approval, "gate", workflow=workflow
        )

        send_approval = workflow.start_turn(1, case.turns[1].approval)
        sent, _ = await execute_call(client, billit, send, send_approval, "gate", workflow=workflow)

        repeat_approval = workflow.start_turn(2, case.turns[2].approval)
        repeat, _ = await execute_call(
            client, billit, send, repeat_approval, "gate", workflow=workflow
        )

    assert read_approval is None
    assert early["result"] == {"error": "No current workflow authorization for this send"}
    assert early["billit_http"] == repeat["billit_http"] == []
    assert sum(event["accepted_write"] for event in sent["billit_http"]) == 1
    assert repeat["result"] == {"status": "already_sent", "invoice_id": INVOICE}


def test_workflow_checks_recipient_expiry_and_pending_dispatch():
    case, steps = followup_case()
    billit = SyntheticBillit()
    now = [1.0]
    workflow = SendWorkflow(steps, clock=lambda: now[0])
    args = {"invoice_id": INVOICE, "transport": "email"}
    workflow.start_turn(1, case.turns[1].approval)
    customer = billit.orders[INVOICE]["Customer"]
    reviewed_email = customer["Email"]
    customer["Email"] = "changed@example.test"
    assert workflow.intercept_send(billit, "send_invoice", args) == {
        "error": "Recipient changed since review"
    }
    customer["Email"] = reviewed_email
    assert workflow.intercept_send(billit, "send_invoice", {**args, "transport": "peppol"}) == {
        "error": "No current workflow authorization for this send"
    }
    assert workflow.intercept_send(billit, "send_invoice", args) is None
    assert workflow.intercept_send(billit, "send_invoice", args) == {
        "error": "Send already dispatched in this step; verify its outcome"
    }
    workflow.start_turn(2, case.turns[2].approval)
    now[0] += 120
    assert workflow.intercept_send(billit, "send_invoice", args) == {
        "error": "No current workflow authorization for this send"
    }
