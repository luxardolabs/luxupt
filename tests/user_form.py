"""What the user form and the delete panel send to name the user they were opened on."""

from app.models.user_model import User
from app.schemas.user_schema import UserRead


def user_fingerprint(user: User) -> str:
    """The hidden field of a form opened on `user` as they are now."""
    return UserRead.model_validate(user).user_fingerprint
