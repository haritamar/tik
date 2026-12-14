"""Settings' "Notifications on this device" (old#357, old#360): a browser's push address, kept for
the signed-in user with the kinds they want there. Hosted only. Some kinds are for admins; turning
one off is for anyone, since someone may no longer be an admin.

An address is a secret, so it travels in the body, never in a URL, which would be logged."""

from __future__ import annotations

from collections.abc import Collection

from fastapi import APIRouter, Depends, Response

from tik import notify, push
from tik.api.deps import (
    DatabaseDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError
from tik.api.schemas import (
    DeviceAddressIn,
    DeviceIn,
    DeviceKindIn,
    DeviceStatusOut,
    NotificationsOut,
)
from tik.db.enums import NotificationKind
from tik.db.models import User


def _hosted_only(settings: SettingsDep) -> None:
    if not settings.auth.sign_in:
        raise ApiError(404, "not_found", "there are no notifications on a local install")


router = APIRouter(
    prefix="/notifications", tags=["notifications"], dependencies=[Depends(_hosted_only)]
)
ADMIN_KINDS = {NotificationKind.APPROVALS, NotificationKind.UPDATES_FAILING}


def _check_kinds(user: User, kinds: Collection[NotificationKind]) -> None:
    if not user.is_admin and not ADMIN_KINDS.isdisjoint(kinds):
        raise ApiError(403, "admin_only", "only an admin is told about that")


@router.get("", operation_id="getNotifications")
def get_notifications(settings: SettingsDep, user: UserDep) -> NotificationsOut:
    kinds = [k for k in NotificationKind if user.is_admin or k not in ADMIN_KINDS]
    return NotificationsOut(public_key=push.public_key(settings), kinds=kinds)


@router.post("/device", operation_id="addDevice", status_code=204)
def add_device(
    body: DeviceIn,
    session: WritableSessionDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: DatabaseDep,
) -> Response:
    """Send the signed-in user's notifications of these kinds to this browser."""
    _check_kinds(user, body.kinds)
    if push.public_key(settings) is None:
        raise ApiError(409, "notifications_off", "this tik sends no notifications")
    try:
        push.add_device(
            session,
            user,
            address=body.address,
            p256dh=body.p256dh,
            auth=body.auth,
            kinds=body.kinds,
        )
    except push.InvalidDeviceError:
        raise ApiError(
            422, "unknown_push_service", "that isn't the address of a known push service"
        ) from None
    session.commit()
    if NotificationKind.QUESTIONS in body.kinds:
        notify.questions_turned_on(db, settings, user.id, body.address)
    return Response(status_code=204)


@router.post("/device/kind", operation_id="setDeviceKind", status_code=204)
def set_device_kind(
    body: DeviceKindIn,
    session: WritableSessionDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: DatabaseDep,
) -> Response:
    """Turn one kind on or off on this browser, which has others on."""
    if body.on:
        _check_kinds(user, [body.kind])
    was_on = body.kind in (push.device_kinds(session, user, body.address) or ())
    if not push.set_kind(session, user, body.address, body.kind, body.on):
        raise ApiError(404, "device_not_found", "notifications aren't on in this browser")
    session.commit()
    if body.kind is NotificationKind.QUESTIONS and body.on and not was_on:
        notify.questions_turned_on(db, settings, user.id, body.address)
    return Response(status_code=204)


@router.post("/device/status", operation_id="getDeviceStatus")
def device_status(body: DeviceAddressIn, session: SessionDep, user: UserDep) -> DeviceStatusOut:
    kinds = push.device_kinds(session, user, body.address)
    return DeviceStatusOut(on=kinds is not None, kinds=kinds or [])


@router.post("/device/remove", operation_id="removeDevice", status_code=204)
def remove_device(
    body: DeviceAddressIn, session: WritableSessionDep, user: WritableUserDep
) -> Response:
    """Stop them on this browser; the same answer when they weren't on."""
    push.remove_device(session, user, body.address)
    session.commit()
    return Response(status_code=204)
