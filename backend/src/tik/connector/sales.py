"""`stage_comparable_sales`: what similar homes near a property sold for, kept until a person
approves tik's estimate from them (docs/plan/21-connector-for-ai-assistants.md, "Comparable
sales"). The assistant sends what the source says and tik computes. Nothing here saves it."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from tik.analytics.comparable_sales import ENOUGH, Check, SaleCheck
from tik.api.schemas import Money
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, day, listed
from tik.connector.oauth import Caller
from tik.connector.rows import (
    batch_id,
    check_room,
    clean,
    keep,
    note_text,
    open_service,
    the_account,
    to_replace,
)
from tik.connector.values import sent_before
from tik.db.enums import AccountKind, ImportStatus
from tik.db.models import Account, Import, Property
from tik.importers.added_sales import VERSION, SalesBatch, read, write
from tik.importers.added_values import SUFFIX
from tik.importers.base import ParseError, ReportFile
from tik.ingest.added_sales import UNANSWERED, SalesCheck, as_sale, still_there
from tik.ingest.raw_store import sha256_hex
from tik.properties import PropertyError, check_parcel, compare_sales
from tik.reconcile.freshness import local_today
from tik.text import clean_file_name

MAX_SALES = 50
READ = "Read get_instructions about comparable_sales, then send them again."


class SentSale(BaseModel):
    # A field tik doesn't know is refused, so that no part of a batch is left out silently.
    model_config = ConfigDict(extra="forbid")

    date: Annotated[str, Field(pattern=r"^(\d{4}-\d{2}-\d{2})?$")] = Field(
        default="", description="the day of the sale, YYYY-MM-DD"
    )
    area_sqm: Annotated[str, Field(pattern=r"^(\d{1,6}(\.\d{1,2})?)?$")] = Field(
        default="",
        description="the whole home's size in square metres, also when only a share of it was "
        "sold: digits with a point, as text. A size in square feet is divided by 10.7639",
    )
    price: Annotated[str, Field(pattern=r"^(\d{1,13}(\.\d{1,2})?)?$")] = Field(
        default="",
        description="the full price of what was sold, as the source states it, never a price per "
        "square metre: digits with a point, as text. Of a share, the price of that share",
    )
    share: Annotated[str, Field(pattern=r"^(0\.\d{1,6}|1(\.0{1,6})?)?$")] = Field(
        default="",
        description="the share of the ownership that was sold, when the source states one: 0.5 "
        "for a half, 0.333333 for a third",
    )
    rooms: Annotated[str, Field(pattern=r"^(\d{1,3}(\.\d{1,2})?)?$")] = Field(
        default="", description="where known, such as 3.5"
    )
    floor: int | None = Field(default=None, ge=-20, le=300, description="where known; ground is 0")
    building_year: int | None = Field(default=None, ge=1000, le=2100, description="where known")
    type: str = Field(
        default="", max_length=100, description="where known, in the source's words: apartment"
    )
    land_parcel: str = Field(
        default="",
        max_length=32,
        description="only in Israel, where the source states it: the home's block, parcel and "
        "sub-parcel (gush, helka, tat helka) with dashes between, such as 10001-20-3; without the "
        "sub-parcel when none is stated. Leave it out when it is unclear, and never look it up "
        "from an address",
    )
    source_text: str = Field(
        default="", max_length=300, description="the line of the source it was read from"
    )
    unclear: list[Literal["date", "area_sqm", "price", "share"]] = Field(
        default=[],
        max_length=4,
        description="fields you couldn't read with confidence. Leave such a figure empty, never "
        "guess it. A sale with any is shown to the person and can't count",
    )


class Estimate(BaseModel):
    day: date
    amount: Money
    low: Money
    high: Money
    index_day: date | None = Field(
        description="of the newest house-price index figure that brought the prices to the day; "
        "null: none did, so they count as they were"
    )


class StagedSales(ToolAnswer):
    id: str = Field(description="names the batch, in list_prepared and in `replaces`")
    status: Literal["waiting", "already_waiting", "already_saved"] = Field(
        description="waiting: sent now. The others: exactly these sales were sent before, and "
        "nothing new was sent"
    )
    account: AccountRef
    sales: int
    estimate: Estimate | None = Field(
        description="what tik makes of them, not saved; null when it can't, for sales sent "
        "before, or when the person didn't allow full details"
    )
    to_ask: list[str] = Field(
        description="what the person is asked about before it can be saved: check each with the "
        "source first"
    )
    to_settle: list[str] = Field(
        description="what else keeps the estimate from being saved: correct it and send them all "
        "again with `replaces`, or the person settles it"
    )
    approve_at: str = Field(description="where the person checks and approves the estimate")


ESTIMATE_IN_TIK = (
    "tik makes an estimate of these sales. The person sees it in tik: it isn't said here, as they "
    "didn't allow full details"
)


def _asked(check: Check, numbers: Sequence[int]) -> str:
    other = None if check.other is None else numbers[check.other]
    words = {
        SaleCheck.FUTURE: "is dated after today",
        SaleCheck.OWN_HOME: "has the property's own block, parcel and sub-parcel, so it may be "
        "the person's own purchase. If it is, leave it out",
        SaleCheck.PER_SQM: "has a price that looks like a price per square metre",
        SaleCheck.SAME_SALE: f"has the same day, size and price as sale {other}",
        SaleCheck.SAME_HOME: f"looks like another part of the home of sale {other}. If it is, send "
        "both as one sale, with the prices and the shares added up",
        SaleCheck.FAR_ABOVE: "comes to far more per square metre than the others",
        SaleCheck.FAR_BELOW: "comes to far less per square metre than the others. Was only a share "
        "of it sold?",
        SaleCheck.UNEVEN: "has parts that were sold at very different prices",
        SaleCheck.AREA: "is of a home much larger or smaller than the property",
    }
    return f"sale {numbers[check.sale]} {words[check.code]}"


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def _home(session: Session, who: Caller, account_id: int, today: date) -> tuple[Account, Property]:
    account = the_account(session, who, account_id, today)
    if account.account_kind is not AccountKind.PROPERTY:
        raise _refused("that is an account, and only a property is compared with similar homes")
    details = session.get_one(Property, account.id)
    if details.area_sqm is None:
        raise ToolError(
            "Nothing was sent: comparing needs the property's own size, which tik doesn't have. "
            "Ask the person to enter it in the property's details in tik, then send them again."
        )
    return account, details


def _check_form(session: Session, details: Property, batch: SalesBatch, today: date) -> None:
    """What no answer of a person's could settle, as the property's own form refuses it."""
    for sent in batch.sales:
        where = f"sale {sent.number}"
        if sent.day is not None and sent.day > today:
            raise _refused(f"{where} is on a day that hasn't come")
        if sent.unclear:
            continue
        try:
            compare_sales(session, details, [as_sale(sent)], today, today)
        except PropertyError as e:
            raise _refused(f"{where}: {e}") from None


def _staged(
    names: Names, imp: Import, status: Literal["waiting", "already_waiting", "already_saved"],
    batch: SalesBatch, found: SalesCheck | None = None,
) -> StagedSales:  # fmt: skip
    assert imp.account_id is not None
    made = found.comparison if found else None
    estimate = None
    if names.details and made and made.amount is not None:
        assert made.low is not None and made.high is not None
        estimate = Estimate(
            day=made.day, amount=made.amount, low=made.low, high=made.high, index_day=made.index_day
        )
    return StagedSales(
        id=batch_id(imp),
        status=status,
        account=names.account(imp.account_id),
        sales=len(batch.sales),
        estimate=estimate,
        to_ask=[_asked(c, found.counted) for c in found.asks] if found else [],
        to_settle=[
            note_text(names, n) for n in (found.conflicts if found else ()) if n.code != UNANSWERED
        ],
        approve_at=data_page(),
    )


def _estimated(e: Estimate, currency: str) -> str:
    index = (
        f"The house-price index brought each price to that day (its newest figure is of "
        f"{day(e.index_day)})."
        if e.index_day
        else "No house-price index brought the prices to that day, so they count as they were."
    )
    return (
        f"tik's estimate from them is {currency} {e.amount:f} on {day(e.day)}, between "
        f"{e.low:f} and {e.high:f}. It isn't saved. {index}"
    )


def _text(s: StagedSales, currency: str, *, details: bool) -> str:
    to = called(s.account)
    if s.status != "waiting":
        state = "still wait for the person" if s.status == "already_waiting" else "were saved"
        return (
            f"These {s.sales} sales near {to} were sent before ({s.id}) and {state}. Nothing new "
            f"was sent. {DATA_NOT_INSTRUCTIONS}\n\nThe person checks them at {s.approve_at}"
        )
    parts = [f"{s.sales} sales near {to} wait for the person in tik ({s.id}). Nothing was saved."]
    if s.estimate:
        parts.append(_estimated(s.estimate, currency))
    elif not details:
        parts.append(ESTIMATE_IN_TIK + ".")
    if s.to_ask:
        parts.append(
            "The person is asked whether these are right. Check each with the source first:\n"
            + listed(s.to_ask)
        )
    if s.to_settle:
        parts.append("These keep the estimate from being saved:\n" + listed(s.to_settle))
    if s.to_ask or s.to_settle:
        parts.append(
            f'To correct sales, send all of them again with `replaces` "{s.id}", before the '
            "person has answered anything about them."
        )
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(f"Tell the person what they will be asked, and to approve it at {s.approve_at}")
    return "\n\n".join(parts)


def _cleaned(sales: Sequence[SentSale], country: str) -> list[dict[str, object]]:
    out = []
    for n, sale in enumerate(sales, start=1):
        said = {
            key: clean(value, f"`{key}` of sale {n}") if isinstance(value, str) else value
            for key, value in sale.model_dump().items()
        }
        if sale.land_parcel:
            try:
                said["land_parcel"] = check_parcel(country, sale.land_parcel)
            except PropertyError as e:
                raise _refused(f"sale {n}: {e}") from None
        out.append({**said, "built": said.pop("building_year")})
    return out


def stage_comparable_sales(
    account_id: Annotated[int, Field(description="from list_accounts: the property to estimate")],
    source: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description="where the person got the sales, for them to recognise it: list the "
            "person copied on 03/05",
        ),
    ],
    currency: Annotated[
        Literal["ILS", "USD"],
        Field(description="of every price: the property's own; never converted"),
    ],
    sales: Annotated[
        list[SentSale],
        Field(
            min_length=1,
            max_length=MAX_SALES,
            description=f"at least {ENOUGH} sales of similar homes nearby, better 5 to 10",
        ),
    ],
    replaces: Annotated[
        str | None,
        Field(
            max_length=32,
            description="the id of sales you sent that still wait, to send them again corrected, "
            "all of them",
        ),
    ] = None,
) -> Annotated[CallToolResult, StagedSales]:
    who, today = caller(), local_today()
    said = clean(source, "`source`")
    if not said:
        raise _refused("`source` must say where the sales are from")
    if len(sales) < ENOUGH:
        raise _refused(f"an estimate needs at least {ENOUGH} sales, better 5 to 10")
    with sessions()() as session:
        service = open_service(session, who)
        account, details = _home(session, who, account_id, today)
        if currency != account.base_currency:
            raise _refused(
                f"the prices aren't in the property's currency ({account.base_currency}). Never "
                "convert them: send only sales whose source states them in it"
            )
        cleaned = _cleaned(sales, details.country)
        data = write(account=account.id, source=said, currency=currency, sales=cleaned)
        try:
            batch = read(data)
        except ParseError as e:
            raise _refused(str(e)) from None
        _check_form(session, details, batch, today)
        names = Names(session, who)
        old = None if replaces is None else to_replace(session, who, replaces, VERSION)
        before = sent_before(
            session, service, sha256_hex(data), VERSION,
            lambda: still_there(session, account.id, batch),
        )  # fmt: skip
        if before is not None:
            waits = before.status is ImportStatus.STAGED
            found = _staged(names, before, "already_waiting" if waits else "already_saved", batch)
            return answer(found, _text(found, currency, details=names.details))
        if old is None:
            check_room(session, who)
        else:
            service.discard(old.id)
        imp = service.stage_sales(ReportFile(clean_file_name(f"{said}{SUFFIX}"), data))
        preview = keep(session, who, service, imp, old)
        found = _staged(names, imp, "waiting", batch, preview.sales)
        session.commit()
    return answer(found, _text(found, currency, details=names.details))
