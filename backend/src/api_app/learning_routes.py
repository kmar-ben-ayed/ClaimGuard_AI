"""HTTP routes for learning from reviewer overrides (docs/LEARNING.md) and the copilot's hints.

Every response holds ids, statuses, categories, field paths and counts: never a claim's values,
a patient or member id, or anyone's free text. Reading needs a role that reads claims; deciding
a proposal is for administrators, and a confirmed revision still goes through rule authoring.
"""

import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from api_app.schemas import RULE_ID_PATTERN, LearningDraftRequest
from api_app.security import acting_admin, require_admin, require_role
from learning.service import LearningService

router = APIRouter(prefix="/api/v1", tags=["learning"])

ProposalId = Annotated[str, Path(pattern=r"^lp-[0-9a-f]{32}$")]
Page = Literal["dashboard", "claims", "claim-review", "runs", "audit", "ingest", "rules", "admin", "analytics", "profile"]


def _service(request: Request) -> LearningService:
    return request.app.state.learning


def _reader(request: Request) -> str:
    return require_role(request, "auditor", "reviewer", "administrator").role


@router.get("/learning/fixes")
def fix_patterns(request: Request, rule_id: Annotated[str, Query(pattern=RULE_ID_PATTERN, max_length=32)],
                 _role: str = Depends(_reader)):
    return {"rule_id": rule_id, "min_sample": _service(request).settings.fix_min_sample,
            "patterns": _service(request).fix_patterns(rule_id)}


@router.get("/learning/stats")
def learning_stats(request: Request, _role: str = Depends(_reader)):
    return _service(request).stats()


@router.get("/learning/proposals", dependencies=[Depends(require_admin)])
def list_proposals(request: Request):
    return {"proposals": _service(request).proposals()}


@router.post("/learning/proposals/{proposal_id}/draft")
def draft_proposal(payload: LearningDraftRequest, request: Request, proposal_id: ProposalId,
                   actor: str = Depends(acting_admin)):
    """Start the revision draft of a proposal: again, after an implementation draft could not
    start, or with the administrator's new rule text for a policy proposal."""
    return _service(request).start_draft(proposal_id, actor, logic=payload.logic)


@router.post("/learning/proposals/{proposal_id}/reject")
def reject_proposal(request: Request, proposal_id: ProposalId, actor: str = Depends(acting_admin)):
    return _service(request).reject(proposal_id, actor)


@router.get("/copilot/hints")
def copilot_hints(request: Request, page: Page,
                  rule_id: Annotated[str | None, Query(pattern=RULE_ID_PATTERN, max_length=32)] = None,
                  rule_ids: Annotated[str | None, Query(max_length=400)] = None,
                  role: str = Depends(_reader)):
    """rule_ids: the rules of the findings on the page (comma separated), for Claim review."""
    listed = [item for item in (rule_ids or "").split(",") if item]
    if len(listed) > 30 or any(not re.fullmatch(RULE_ID_PATTERN, item) for item in listed):
        raise HTTPException(status_code=422, detail="rule_ids must be up to 30 rule ids, comma separated")
    return {"page": page, "hints": _service(request).hints(page, role, rule_id, listed)}
