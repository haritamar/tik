"""The signed-in user: their name and language, which follow them to any browser."""

from __future__ import annotations

from typing import Literal, get_args

from fastapi import APIRouter

from tik import user_keys
from tik.api.deps import SessionDep, SettingsDep, UserDep, WritableSessionDep, WritableUserDep
from tik.api.errors import ApiError
from tik.api.guard import NoRebuild
from tik.api.schemas import KeysIn, KeyStatusOut, UserOut, UserPatch
from tik.config import Settings, connector_enabled
from tik.connector import address
from tik.db.models import User

router = APIRouter(tags=["users"])


def user_out(user: User, settings: Settings) -> UserOut:
    return UserOut(id=user.id, email=user.email, name=user.name, locale=user.locale,
                   is_local=user.is_local, is_admin=user.is_admin,
                   direct_upload_max_bytes=settings.direct_upload_max_bytes,
                   connector_address=address(settings.auth)
                   if connector_enabled(settings.auth) else None)  # fmt: skip


@router.get("/me", operation_id="getMe")
def get_me(user: UserDep, settings: SettingsDep) -> UserOut:
    return user_out(user, settings)


@router.patch("/me", dependencies=[NoRebuild], operation_id="updateMe")
def update_me(
    body: UserPatch, session: WritableSessionDep, user: WritableUserDep, settings: SettingsDep
) -> UserOut:
    """Change the user's name or language."""
    if body.name is not None:
        user.name = body.name
    if body.locale is not None:
        user.locale = body.locale
    session.commit()
    return user_out(user, settings)


# ---------------------------------------------------------------------------------------------
# The user's API keys for fetching (hosted): saved encrypted, never returned.

Kind = Literal["kraken", "ibkr"]


def _hosted(user: User) -> None:
    if not user_keys.uses_stored_keys(user):
        raise ApiError(409, "keys_local", "on this machine the keys are read from the .env file")


def _status(session: SessionDep, settings: SettingsDep, user: User, kind: Kind) -> KeyStatusOut:
    updated = user_keys.stored(session, user.id).get(kind)
    readable = True
    if updated is not None:
        try:
            user_keys.load(session, settings, user.id, kind)
        except user_keys.KeysError:
            readable = False
    return KeyStatusOut(kind=kind, set=updated is not None, updated_at=updated, readable=readable)


@router.get("/me/keys", operation_id="listKeys")
def list_keys(session: SessionDep, settings: SettingsDep, user: UserDep) -> list[KeyStatusOut]:
    """Which sources the user has saved keys for, and when (never the keys)."""
    _hosted(user)
    return [_status(session, settings, user, kind) for kind in get_args(Kind)]


@router.put("/me/keys/{kind}", dependencies=[NoRebuild], operation_id="saveKeys")
def save_keys(
    kind: Kind,
    body: KeysIn,
    session: WritableSessionDep,
    settings: SettingsDep,
    user: WritableUserDep,
) -> KeyStatusOut:
    """Save (or replace) the user's keys for a source."""
    _hosted(user)
    try:
        user_keys.save(session, settings, user, kind, body.model_dump(exclude_none=True))
    except user_keys.InvalidKeys as e:
        raise ApiError(
            422, "invalid_keys", f"{e.field} {e.reason}", {"field": e.field, "reason": e.reason}
        ) from None
    except user_keys.EncryptionNotConfigured as e:
        raise ApiError(409, "encryption_not_configured", str(e)) from None
    session.commit()
    return _status(session, settings, user, kind)


@router.delete(
    "/me/keys/{kind}", dependencies=[NoRebuild], operation_id="removeKeys", status_code=204
)
def remove_keys(kind: Kind, session: WritableSessionDep, user: WritableUserDep) -> None:
    """Delete the user's keys for a source (nothing happens if there are none)."""
    _hosted(user)
    user_keys.remove(session, user.id, kind)
    session.commit()
