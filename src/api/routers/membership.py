"""Only status and redemption are exposed to browsers. Issuance is operator-only."""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.api.deps import get_current_user, get_session
from src.services.membership import (MembershipError, MembershipStatus,
                                     RedemptionResult, redeem, status)

router = APIRouter()


class RedeemRequest(BaseModel, extra="forbid"):
    code: str = Field(min_length=1, max_length=96, repr=False)


@router.get("")
def membership(
    response: Response,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> MembershipStatus:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return status(db, user_id)
    except MembershipError as exc:
        raise HTTPException(401, str(exc)) from exc


@router.post("/redeem")
def activate(
    req: RedeemRequest,
    response: Response,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> RedemptionResult:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        with db.begin():
            return redeem(db, user_id, req.code)
    except MembershipError as exc:
        raise HTTPException(400, str(exc)) from exc
