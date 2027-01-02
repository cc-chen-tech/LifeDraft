"""Account capability for hands-free daily narration, independent of voice settings."""

import os
from typing import Optional

from sqlalchemy.orm import Session

from src.database.models import User
from src.services.membership import premium_available


def sleep_mode_available(db: Session, user_id: Optional[int]) -> bool:
    if premium_available(db, user_id):
        return True
    members = {
        value.strip() for value in os.getenv("STORY_SLEEP_MEMBER_PUBLIC_IDS", "").split(",")
        if value.strip()
    }
    if user_id is None or not members:
        return False
    public_id = db.query(User.public_id).filter(User.user_id == user_id).scalar()
    return bool(public_id and public_id in members)
