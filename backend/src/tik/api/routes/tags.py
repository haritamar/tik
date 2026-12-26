"""Portfolio tags: labels a manager puts on securities (a theme, a goal), per portfolio. A security
may carry several, so tags can overlap. Reads for every member; writes for managers."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.access import lock_portfolio
from tik.api.deps import PortfolioDep, SessionDep, WritablePortfolioDep, WritableSessionDep
from tik.api.errors import ApiError, not_found
from tik.api.guard import NoRebuild
from tik.api.routes.securities import _security
from tik.api.schemas import Id, TagIn, TagOut, TagsIn
from tik.db.models import Portfolio, PortfolioTag, SecurityTag
from tik.text import normalize_text

router = APIRouter(tags=["tags"])

TAG_NAME_MAX = 50


def _clean(name: str) -> tuple[str, str]:
    """The tag's name as kept and the key that makes names unique (case-insensitive)."""
    name = normalize_text(name)
    key = name.casefold()  # can be longer than the name ("ß" folds to "ss")
    if not name or len(name) > TAG_NAME_MAX or len(key) > TAG_NAME_MAX:
        raise ApiError(422, "bad_tag_name", f"a tag's name is 1 to {TAG_NAME_MAX} characters")
    return name, key


def _tags(session: Session, portfolio: Portfolio) -> list[TagOut]:
    tags = list(
        session.scalars(
            select(PortfolioTag)
            .where(PortfolioTag.portfolio_id == portfolio.id)
            .order_by(PortfolioTag.name_key, PortfolioTag.id)
        )
    )
    links: dict[int, list[int]] = {t.id: [] for t in tags}
    for tag_id, security_id in session.execute(
        select(SecurityTag.portfolio_tag_id, SecurityTag.security_id)
        .where(SecurityTag.portfolio_tag_id.in_(list(links)))
        .order_by(SecurityTag.security_id)
    ):
        links[tag_id].append(security_id)
    return [TagOut(id=t.id, name=t.name, security_ids=links[t.id]) for t in tags]


def _tag(session: Session, portfolio: Portfolio, tag_id: int) -> PortfolioTag:
    tag = session.get(PortfolioTag, tag_id)
    if tag is None or tag.portfolio_id != portfolio.id:
        raise not_found("tag", tag_id)
    return tag


def _taken(session: Session, portfolio: Portfolio, key: str, ignore: int | None = None) -> bool:
    found = session.scalars(
        select(PortfolioTag.id).where(
            PortfolioTag.portfolio_id == portfolio.id, PortfolioTag.name_key == key
        )
    ).first()
    return found is not None and found != ignore


def _save(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError as e:  # a request with the same name got in between
        session.rollback()
        raise ApiError(409, "tag_exists", "the portfolio already has a tag with this name") from e


def _new_tag(session: Session, portfolio: Portfolio, given: str) -> PortfolioTag:
    name, key = _clean(given)
    if _taken(session, portfolio, key):
        raise ApiError(409, "tag_exists", "the portfolio already has a tag with this name")
    tag = PortfolioTag(
        portfolio_id=portfolio.id, name=name, name_key=key, created_at=datetime.now(UTC)
    )
    session.add(tag)
    return tag


def _set_tags(session: Session, security_id: int, own: set[int], wanted: set[int]) -> None:
    """`own`: the portfolio's tags, so that no other portfolio's are touched."""
    session.execute(
        delete(SecurityTag).where(
            SecurityTag.security_id == security_id, SecurityTag.portfolio_tag_id.in_(own)
        )
    )
    session.add_all(
        SecurityTag(portfolio_tag_id=t, security_id=security_id) for t in sorted(wanted)
    )


def tag_names(names: list[str]) -> dict[str, str]:
    """The names as kept, by the key that makes each unique."""
    return {key: name for name, key in map(_clean, names)}


def add_tags(session: Session, portfolio: Portfolio, security_id: int, names: list[str]) -> None:
    """Put tags on a security beside those it has, making those the portfolio doesn't have yet:
    what approving an assistant's suggestion does. Doesn't commit."""
    security = _security(session, portfolio, security_id)
    tags = {t.name_key: t for t in session.scalars(
        select(PortfolioTag).where(PortfolioTag.portfolio_id == portfolio.id))}  # fmt: skip
    for key, name in tag_names(names).items():
        if key not in tags:
            tags[key] = _new_tag(session, portfolio, name)
    session.flush()
    own = {t.id for t in tags.values()}
    has = set(
        session.scalars(
            select(SecurityTag.portfolio_tag_id).where(
                SecurityTag.security_id == security.id, SecurityTag.portfolio_tag_id.in_(own)
            )
        )
    )
    _set_tags(session, security.id, own, has | {tags[k].id for k in tag_names(names)})
    session.flush()


def new_name(
    session: Session, portfolio: Portfolio, tag: PortfolioTag, given: str
) -> tuple[str, str]:
    """The name `given` to the tag, as kept, and its key. Errors: as `rename_tag`."""
    name, key = _clean(given)
    if _taken(session, portfolio, key, ignore=tag.id):
        raise ApiError(409, "tag_exists", "the portfolio already has a tag with this name")
    return name, key


@router.get("/tags", operation_id="listTags")
def list_tags(session: SessionDep, portfolio: PortfolioDep) -> list[TagOut]:
    """The portfolio's tags by name, each with the securities it labels."""
    return _tags(session, portfolio)


@router.post("/tags", dependencies=[NoRebuild], status_code=201, operation_id="createTag")
def create_tag(body: TagIn, session: WritableSessionDep, portfolio: WritablePortfolioDep) -> TagOut:
    """A new tag. Errors: bad_tag_name (blank, or over 50 characters), tag_exists (409: the
    name, ignoring case, is taken)."""
    tag = _new_tag(session, portfolio, body.name)
    _save(session)
    return TagOut(id=tag.id, name=tag.name, security_ids=[])


@router.patch("/tags/{tag_id}", dependencies=[NoRebuild], operation_id="renameTag")
def rename_tag(
    tag_id: Id, body: TagIn, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> TagOut:
    """Rename a tag. Errors: bad_tag_name, tag_exists (409)."""
    lock_portfolio(session, portfolio)  # as an approval of a proposed name does
    session.expire_all()
    tag = _tag(session, portfolio, tag_id)
    tag.name, tag.name_key = new_name(session, portfolio, tag, body.name)
    _save(session)
    return next(t for t in _tags(session, portfolio) if t.id == tag_id)


@router.delete(
    "/tags/{tag_id}", dependencies=[NoRebuild], status_code=204, operation_id="deleteTag"
)
def delete_tag(tag_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep) -> None:
    """Delete a tag and take it off its securities."""
    lock_portfolio(session, portfolio)  # an approval may be giving it another name
    session.expire_all()
    tag = _tag(session, portfolio, tag_id)
    session.execute(delete(SecurityTag).where(SecurityTag.portfolio_tag_id == tag.id))
    session.delete(tag)
    session.commit()


@router.put(
    "/securities/{security_id}/tags", dependencies=[NoRebuild], operation_id="setSecurityTags"
)
def set_security_tags(
    security_id: Id,
    body: TagsIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
) -> list[TagOut]:
    """Set the portfolio's tags on a security (replacing its earlier ones; an empty list clears
    them). A 404 when the portfolio doesn't hold the security; unknown_tag (422) for a tag id that
    isn't this portfolio's; tags_conflict (409) when another request changed them meanwhile.
    Returns the portfolio's tags."""
    security = _security(session, portfolio, security_id)
    own = {t.id for t in _tags(session, portfolio)}
    wanted = set(body.tag_ids)
    if not wanted <= own:
        raise ApiError(422, "unknown_tag", "a tag isn't one of this portfolio's")
    _set_tags(session, security.id, own, wanted)
    try:
        session.commit()
    except IntegrityError as e:  # a tag deleted, or the same link set, by another request
        session.rollback()
        raise ApiError(409, "tags_conflict", "the tags changed at the same time: try again") from e
    return _tags(session, portfolio)
