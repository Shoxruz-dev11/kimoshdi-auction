from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import func, select

from app.auction_service import as_utc, buy_now, place_bid, set_auto_bid, settle_auction
from app.auth import JWT_ALGORITHM, JWT_SECRET, create_access_token
from app.database import get_db
from app.main import app
from app.models import Auction, AutoBid, Bid, LedgerEntry, User


def test_only_one_of_fifty_same_price_bids_is_accepted(auction_db):
    factory, (auction_id, _, bidder_ids) = auction_db

    def bid(user_id):
        with factory() as db:
            try:
                place_bid(db, auction_id, user_id, 110)
                return "accepted"
            except HTTPException as error:
                return error.status_code

    with ThreadPoolExecutor(max_workers=50) as pool:
        outcomes = list(pool.map(bid, bidder_ids))

    assert outcomes.count("accepted") == 1
    assert outcomes.count(400) == 49
    with factory() as db:
        assert db.scalar(select(func.count(Bid.id)).where(Bid.auction_id == auction_id)) == 1


def test_sale_releases_escrow_to_seller_without_changing_coin_supply(auction_db):
    factory, (auction_id, seller_id, bidder_ids) = auction_db
    bidder_id = bidder_ids[0]
    with factory() as db:
        supply_before = db.scalar(select(func.sum(User.balance)))
    with factory() as db:
        place_bid(db, auction_id, bidder_id, 200)

    with factory.begin() as db:
        auction = db.get(Auction, auction_id)
        auction.ends_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    with factory() as db:
        settle_auction(db, auction_id)

    with factory() as db:
        auction = db.get(Auction, auction_id)
        seller = db.get(User, seller_id)
        bidder = db.get(User, bidder_id)
        supply_after = db.scalar(select(func.sum(User.balance)))
        assert auction.status == "sold"
        assert seller.balance == 1_000_200
        assert bidder.balance == 999_800
        assert supply_after == supply_before
        assert db.scalar(select(func.sum(LedgerEntry.amount))) == 0


def test_idempotent_retry_does_not_create_another_bid(auction_db):
    factory, (auction_id, _, bidder_ids) = auction_db
    bidder_id = bidder_ids[0]
    with factory() as db:
        first, _, _ = place_bid(db, auction_id, bidder_id, 110, "request-123")
    with factory() as db:
        retry, _, _ = place_bid(db, auction_id, bidder_id, 999, "request-123")
        count = db.scalar(select(func.count(Bid.id)).where(Bid.auction_id == auction_id))
    assert retry.id == first.id
    assert retry.amount == 110
    assert count == 1


def test_auto_bid_raises_only_enough_to_take_the_lead(auction_db):
    factory, (auction_id, _, bidder_ids) = auction_db
    auto_bidder, manual_bidder = bidder_ids[:2]
    with factory() as db:
        set_auto_bid(db, auction_id, auto_bidder, 500)
    with factory() as db:
        place_bid(db, auction_id, manual_bidder, 200)
    with factory() as db:
        auction = db.get(Auction, auction_id)
        automatic = db.scalar(
            select(Bid).where(Bid.auction_id == auction_id, Bid.is_automatic.is_(True))
        )
        assert auction.leader_id == auto_bidder
        assert auction.current_price == 210
        assert automatic.amount == 210
        assert db.scalar(
            select(func.count(AutoBid.id)).where(AutoBid.auction_id == auction_id, AutoBid.active.is_(True))
        ) == 1


def test_reserve_not_met_returns_held_coins_and_marks_unsold(auction_db):
    factory, (auction_id, _, bidder_ids) = auction_db
    bidder_id = bidder_ids[0]
    with factory.begin() as db:
        auction = db.get(Auction, auction_id)
        auction.reserve_price = 500
    with factory() as db:
        supply_before = db.scalar(select(func.sum(User.balance)))
    with factory() as db:
        place_bid(db, auction_id, bidder_id, 200)
    with factory.begin() as db:
        db.get(Auction, auction_id).ends_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    with factory() as db:
        settle_auction(db, auction_id)
    with factory() as db:
        assert db.get(Auction, auction_id).status == "unsold"
        assert db.get(User, bidder_id).balance == 1_000_000
        assert db.scalar(select(func.sum(User.balance))) == supply_before


def test_bid_in_final_thirty_seconds_extends_auction(auction_db):
    factory, (auction_id, _, bidder_ids) = auction_db
    with factory.begin() as db:
        auction = db.get(Auction, auction_id)
        auction.ends_at = datetime.now(timezone.utc) + timedelta(seconds=20)
    with factory() as db:
        before = as_utc(db.get(Auction, auction_id).ends_at)
    with factory() as db:
        place_bid(db, auction_id, bidder_ids[0], 110)
    bid_finished_at = datetime.now(timezone.utc)
    with factory() as db:
        after = as_utc(db.get(Auction, auction_id).ends_at)
    assert after > before
    assert (after - bid_finished_at).total_seconds() > 28


def test_buy_now_settles_once_and_preserves_coin_supply(auction_db):
    factory, (auction_id, seller_id, bidder_ids) = auction_db
    buyer_id = bidder_ids[0]
    with factory.begin() as db:
        db.get(Auction, auction_id).buy_now_price = 250
    with factory() as db:
        supply_before = db.scalar(select(func.sum(User.balance)))
    with factory() as db:
        buy_now(db, auction_id, buyer_id)
    with factory() as db:
        assert db.get(Auction, auction_id).status == "sold"
        assert db.get(User, seller_id).balance == 1_000_250
        assert db.get(User, buyer_id).balance == 999_750
        assert db.scalar(select(func.sum(User.balance))) == supply_before
        assert db.scalar(select(func.count(LedgerEntry.id)).where(LedgerEntry.reason == "auction_sale")) == 1


def test_registration_login_and_hidden_reserve_api(auction_db):
    factory, _ = auction_db

    def override_db():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        registered = client.post(
            "/auth/register",
            json={
                "username": "new_seller",
                "email": "new-seller@example.com",
                "password": "a-secure-test-password",
            },
        )
        assert registered.status_code == 201
        assert registered.json()["balance"] == 1_000_000
        token = client.post(
            "/auth/login",
            data={"username": "new-seller@example.com", "password": "a-secure-test-password"},
        ).json()["access_token"]
        now = datetime.now(timezone.utc)
        response = client.post(
            "/auctions",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "title": "Private reserve",
                "start_price": 100,
                "min_increment": 10,
                "starts_at": (now - timedelta(minutes=1)).isoformat(),
                "ends_at": (now + timedelta(minutes=5)).isoformat(),
                "reserve_price": 500,
            },
        )
        assert response.status_code == 201
        assert "reserve_price" not in response.json()
        auction_id = response.json()["id"]

        assert client.post(
            "/auth/register",
            json={
                "username": "new_bidder",
                "email": "new-bidder@example.com",
                "password": "another-secure-test-password",
            },
        ).status_code == 201
        bidder_email_login = client.post(
            "/auth/login",
            data={"username": "new-bidder@example.com", "password": "another-secure-test-password"},
        )
        assert bidder_email_login.status_code == 200
        bidder_username_login = client.post(
            "/auth/login",
            data={"username": "new_bidder", "password": "another-secure-test-password"},
        )
        assert bidder_username_login.status_code == 200
        bidder_token = bidder_username_login.json()["access_token"]
        bid_response = client.post(
            f"/auctions/{auction_id}/bids",
            headers={
                "Authorization": f"Bearer {bidder_token}",
                "Idempotency-Key": "api-bid-1",
            },
            json={"amount": 110},
        )
        assert bid_response.status_code == 201
        balance = client.get("/me", headers={"Authorization": f"Bearer {bidder_token}"})
        assert balance.json()["balance"] == 999_890
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_login_token_is_long_lived_for_remembered_sessions():
    token = create_access_token(1)
    expires_at = datetime.fromtimestamp(
        jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])["exp"],
        tz=timezone.utc,
    )
    assert expires_at > datetime.now(timezone.utc) + timedelta(days=29)
