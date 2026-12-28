import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Auction, AutoBid, Bid, LedgerEntry, User


logger = logging.getLogger(__name__)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _lock_auction(db: Session, auction_id: int) -> Auction:
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    auction = db.scalar(
        select(Auction).where(Auction.id == auction_id).with_for_update()
    )
    if auction is None:
        raise HTTPException(status_code=404, detail="Auction not found")
    return auction


def _lock_user(db: Session, user_id: int) -> User:
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def _ledger(db: Session, user_id: int, auction_id: int, amount: int, reason: str, bid_id: int | None = None) -> None:
    db.add(
        LedgerEntry(
            user_id=user_id,
            auction_id=auction_id,
            bid_id=bid_id,
            amount=amount,
            reason=reason,
        )
    )


def _replace_leader(
    db: Session,
    auction: Auction,
    bidder_id: int,
    amount: int,
    is_automatic: bool,
    idempotency_key: str | None = None,
) -> tuple[Bid, int | None]:
    previous_id = auction.leader_id
    previous_amount = auction.current_price if previous_id is not None else 0
    locked_users = {
        user.id: user
        for user in (
            _lock_user(db, user_id)
            for user_id in sorted({uid for uid in (previous_id, bidder_id) if uid is not None})
        )
    }
    previous_user = locked_users.get(previous_id)
    bidder = locked_users[bidder_id]

    if previous_user is not None:
        previous_user.balance += previous_amount
        _ledger(db, previous_user.id, auction.id, previous_amount, "bid_refund")

    if bidder.balance < amount:
        raise HTTPException(status_code=400, detail="Insufficient available coins")
    bidder.balance -= amount
    bid = Bid(
        auction_id=auction.id,
        bidder_id=bidder_id,
        amount=amount,
        is_automatic=is_automatic,
        idempotency_key=idempotency_key,
    )
    db.add(bid)
    db.flush()
    _ledger(db, bidder_id, auction.id, -amount, "bid_reserve", bid.id)
    auction.current_price = amount
    auction.leader_id = bidder_id
    return bid, previous_id if previous_id != bidder_id else None


def _run_proxy_bids(db: Session, auction: Auction) -> list[int]:
    if auction.leader_id is None:
        return []

    auto_bids = db.scalars(
        select(AutoBid)
        .where(AutoBid.auction_id == auction.id, AutoBid.active.is_(True))
        .order_by(AutoBid.max_amount.desc(), AutoBid.created_at, AutoBid.user_id)
    ).all()
    held = auction.current_price
    available_by_user: dict[int, int] = {}
    for auto in auto_bids:
        user = db.scalar(select(User).where(User.id == auto.user_id))
        if user is not None:
            available_by_user[auto.user_id] = user.balance + (
                held if auto.user_id == auction.leader_id else 0
            )

    contenders: list[tuple[int, datetime, int]] = []
    for auto in auto_bids:
        available = available_by_user.get(auto.user_id, 0)
        effective_cap = min(auto.max_amount, available)
        contenders.append((effective_cap, auto.created_at, auto.user_id))
    if not any(item[2] == auction.leader_id for item in contenders):
        contenders.append((auction.current_price, now_utc(), auction.leader_id))
    contenders.sort(key=lambda item: (-item[0], item[1], item[2]))
    if not contenders:
        return []

    winner_cap, _, winner_id = contenders[0]
    if winner_id == auction.leader_id:
        return []

    minimum = auction.current_price + auction.min_increment
    if winner_cap < minimum:
        return []
    runner_up_cap = contenders[1][0] if len(contenders) > 1 else auction.current_price
    amount = min(winner_cap, max(minimum, runner_up_cap + auction.min_increment))
    if amount < minimum:
        return []

    _, outbid_user_id = _replace_leader(db, auction, winner_id, amount, True)
    return [outbid_user_id] if outbid_user_id is not None else []


def place_bid(
    db: Session,
    auction_id: int,
    bidder_id: int,
    amount: int,
    idempotency_key: str | None = None,
) -> tuple[Bid, Auction, list[int]]:
    with db.begin():
        auction = _lock_auction(db, auction_id)
        if idempotency_key:
            existing = db.scalar(
                select(Bid).where(
                    Bid.bidder_id == bidder_id,
                    Bid.idempotency_key == idempotency_key,
                )
            )
            if existing is not None:
                if existing.auction_id != auction_id:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency key was used for another auction",
                    )
                return existing, auction, []

        current_time = now_utc()
        if auction.seller_id == bidder_id:
            raise HTTPException(status_code=400, detail="You cannot bid on your own auction")
        if auction.status != "open" or as_utc(auction.starts_at) > current_time:
            raise HTTPException(status_code=409, detail="Auction is not open")
        if as_utc(auction.ends_at) <= current_time:
            raise HTTPException(status_code=409, detail="Auction has ended")
        if amount < auction.current_price + auction.min_increment:
            raise HTTPException(
                status_code=400,
                detail=f"Minimum next bid is {auction.current_price + auction.min_increment}",
            )

        db.execute(
            select(AutoBid)
            .where(AutoBid.auction_id == auction.id, AutoBid.user_id == bidder_id)
            .with_for_update()
        )
        own_auto = db.scalar(
            select(AutoBid).where(AutoBid.auction_id == auction.id, AutoBid.user_id == bidder_id)
        )
        if own_auto is not None:
            own_auto.active = False
            db.flush()

        manual_bid, outbid_id = _replace_leader(
            db, auction, bidder_id, amount, False, idempotency_key
        )
        outbid_users = [outbid_id] if outbid_id is not None else []
        outbid_users.extend(_run_proxy_bids(db, auction))
        if (as_utc(auction.ends_at) - current_time).total_seconds() < 30:
            auction.ends_at = current_time + timedelta(seconds=30)
        db.flush()
        db.refresh(manual_bid)
        return manual_bid, auction, outbid_users


def set_auto_bid(db: Session, auction_id: int, user_id: int, max_amount: int) -> tuple[Auction, list[int]]:
    with db.begin():
        auction = _lock_auction(db, auction_id)
        now = now_utc()
        if auction.seller_id == user_id:
            raise HTTPException(status_code=400, detail="You cannot bid on your own auction")
        if auction.status != "open" or as_utc(auction.starts_at) > now or as_utc(auction.ends_at) <= now:
            raise HTTPException(status_code=409, detail="Auction is not open")
        if max_amount < auction.current_price + auction.min_increment:
            raise HTTPException(status_code=400, detail="Auto-bid limit must cover the minimum next bid")
        user = db.get(User, user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        available = user.balance + (auction.current_price if auction.leader_id == user_id else 0)
        if available < auction.current_price + auction.min_increment:
            raise HTTPException(status_code=400, detail="Insufficient available coins for auto-bidding")
        auto = db.scalar(
            select(AutoBid).where(AutoBid.auction_id == auction_id, AutoBid.user_id == user_id)
        )
        if auto is None:
            auto = AutoBid(auction_id=auction_id, user_id=user_id, max_amount=max_amount)
            db.add(auto)
        auto.max_amount = max_amount
        auto.active = True
        db.flush()
        old_price = auction.current_price
        outbid_users = _run_proxy_bids(db, auction)
        if auction.current_price != old_price and (as_utc(auction.ends_at) - now).total_seconds() < 30:
            auction.ends_at = now + timedelta(seconds=30)
        db.flush()
        return auction, outbid_users


def settle_auction(db: Session, auction_id: int) -> Auction | None:
    with db.begin():
        auction = _lock_auction(db, auction_id)
        now = now_utc()
        if auction.status not in ("open", "scheduled"):
            return None
        if as_utc(auction.ends_at) > now or as_utc(auction.starts_at) > now:
            return None

        if auction.leader_id is not None:
            user_ids = sorted({auction.leader_id, auction.seller_id})
            users = {user_id: _lock_user(db, user_id) for user_id in user_ids}
            winner = users[auction.leader_id]
            if auction.reserve_price is not None and auction.current_price < auction.reserve_price:
                winner.balance += auction.current_price
                _ledger(db, winner.id, auction.id, auction.current_price, "reserve_release")
                auction.status = "unsold"
            else:
                seller = users[auction.seller_id]
                seller.balance += auction.current_price
                _ledger(db, seller.id, auction.id, auction.current_price, "auction_sale")
                auction.status = "sold"
        else:
            auction.status = "unsold"
        auction.settled_at = now
        return auction


def buy_now(db: Session, auction_id: int, buyer_id: int) -> tuple[Auction, list[int]]:
    with db.begin():
        auction = _lock_auction(db, auction_id)
        now = now_utc()
        if auction.buy_now_price is None:
            raise HTTPException(status_code=400, detail="This auction has no buy-now price")
        if auction.seller_id == buyer_id:
            raise HTTPException(status_code=400, detail="You cannot buy your own auction")
        if auction.status != "open" or as_utc(auction.starts_at) > now or as_utc(auction.ends_at) <= now:
            raise HTTPException(status_code=409, detail="Auction is not open")
        if auction.buy_now_price < auction.current_price:
            raise HTTPException(status_code=409, detail="Buy-now price has already been exceeded")

        for user_id in sorted({auction.leader_id, buyer_id, auction.seller_id} - {None}):
            _lock_user(db, user_id)
        _, outbid_id = _replace_leader(
            db, auction, buyer_id, auction.buy_now_price, False
        )
        auction.ends_at = now
        users = {
            user_id: _lock_user(db, user_id)
            for user_id in sorted({buyer_id, auction.seller_id})
        }
        seller = users[auction.seller_id]
        seller.balance += auction.current_price
        _ledger(db, seller.id, auction.id, auction.current_price, "auction_sale")
        auction.status = "sold"
        auction.settled_at = now
        return auction, [outbid_id] if outbid_id is not None else []
