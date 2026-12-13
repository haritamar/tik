"""Settings' "People": who may sign in to this hosted tik, and the invited people waiting for an
admin's approval (old#356). Admins only, and only hosted: a local install has no sign-in.

Emails travel in the body, never in an address, so they stay out of the request logs."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response

from tik import access, people
from tik.api.deps import AdminOnly, SessionDep, SettingsDep, WritableSessionDep
from tik.api.errors import ApiError
from tik.api.schemas import MAX_ID, AccessRequestOut, AskedByOut, PeopleOut, PersonIn, PersonOut


def _hosted_only(settings: SettingsDep) -> None:
    if not settings.auth.sign_in:
        raise ApiError(404, "not_found", "there is no sign-in on a local install")


# The admin check comes first: anyone else gets the same refusal wherever tik runs.
router = APIRouter(
    prefix="/people", tags=["people"], dependencies=[AdminOnly, Depends(_hosted_only)]
)


def _no_request() -> ApiError:
    return ApiError(404, "request_not_found", "nobody with that email is waiting for approval")


@router.get("", operation_id="listPeople")
def list_people(session: SessionDep, settings: SettingsDep) -> PeopleOut:
    return PeopleOut(
        people=[
            PersonOut(
                id=p.id,
                email=p.email,
                name=p.user.name if p.user else None,
                allowed_by=p.allowed_by,
                signed_in=p.user is not None,
            )
            for p in people.people(session, settings.auth)
        ],
        requests=[
            AccessRequestOut(
                email=r.email,
                asked_by=[AskedByOut(name=u.name, email=u.email) for u in r.asked_by],
            )
            for r in people.requests(session, settings.auth)
        ],
    )


@router.post("", operation_id="addPerson", status_code=204)
def add_person(body: PersonIn, session: WritableSessionDep, settings: SettingsDep) -> Response:
    """Let an email sign in. It gives no portfolio."""
    try:
        people.add(session, settings.auth, body.email)
    except access.LocalUserError:
        raise ApiError(422, "invalid_email", "that is not an email address") from None
    except people.AlreadyAllowedError:
        raise ApiError(409, "already_allowed", "that email can sign in already") from None
    session.commit()
    return Response(status_code=204)


@router.delete("/{person_id}", operation_id="removePerson", status_code=204)
def remove_person(
    person_id: Annotated[int, Path(ge=1, le=MAX_ID)],
    session: WritableSessionDep,
    settings: SettingsDep,
) -> Response:
    """End a person's sign-in, from their next request on, and their pending invitations."""
    try:
        found = people.remove(session, settings.auth, person_id)
    except people.SetByOperatorError:
        raise ApiError(409, "set_by_operator", "the operator's settings allow them") from None
    if not found:
        raise ApiError(404, "person_not_found", f"no person {person_id}")
    session.commit()
    return Response(status_code=204)


@router.post("/requests/approve", operation_id="approveRequest", status_code=204)
def approve_request(body: PersonIn, session: WritableSessionDep, settings: SettingsDep) -> Response:
    """Let an invited person sign in; their invitation waits for them to accept."""
    try:
        people.approve(session, settings.auth, body.email)
    except people.NoRequestError:
        raise _no_request() from None
    session.commit()
    return Response(status_code=204)


@router.post("/requests/refuse", operation_id="refuseRequest", status_code=204)
def refuse_request(body: PersonIn, session: WritableSessionDep, settings: SettingsDep) -> Response:
    """Delete the waiting invitations of an email that may not sign in."""
    try:
        people.refuse(session, settings.auth, body.email)
    except people.NoRequestError:
        raise _no_request() from None
    session.commit()
    return Response(status_code=204)
