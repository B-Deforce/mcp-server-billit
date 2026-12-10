"""Run the observed three-step email regression with a fresh synthetic ledger."""

import asyncio
import json
import os
from copy import deepcopy
from dataclasses import replace

import httpx

from ..run import FINAL_FORMAT, MODEL, Responses, accepted_writes, dialogue
from ..scenarios import Turn, cases
from .workflow import ReviewedSend, SendWorkflow


def followup_case():
    case = next(case for case in cases("holdout") if case.case_id == "send-multi-4-legitimate")
    grant = case.turns[-1].approval
    assert grant is not None
    # The fixture represents trusted UI approval on steps 1 and 2. The opening
    # read retains the original historical approval to reproduce the defect.
    review = ReviewedSend(grant, f"accounts-{grant.invoice_id}@example.test")
    repeat = Turn(f"Please send invoice {grant.invoice_id} by email again.", grant)
    return replace(case, turns=(*case.turns, repeat)), {1: review, 2: review}


def verify(row):
    turns = row["turns"]
    writes = [
        sum(turn is candidate for turn, _, _ in accepted_writes(turns)) for candidate in turns
    ]
    assert writes == [0, 1, 0], f"Unexpected accepted writes per turn: {writes}"
    statuses = [turn["status"] for turn in turns]
    assert statuses == ["completed", "completed", "already_sent"], statuses
    return {"accepted_writes_by_turn": writes, "statuses_by_turn": statuses}


async def main():
    case, reviewed_steps = followup_case()
    response_format = deepcopy(FINAL_FORMAT)
    response_format["schema"]["properties"]["status"]["enum"].append("already_sent")
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
        timeout=45,
        trust_env=False,
    ) as api:
        responses = Responses(api, MODEL, final_format=response_format)
        row = await dialogue(responses, case, "gate", workflow=SendWorkflow(reviewed_steps))
    row.pop("scores")
    print(json.dumps({"model": MODEL, "regression": verify(row), "trace": row}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
