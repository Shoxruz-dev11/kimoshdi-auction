from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Auction, User


@pytest.fixture
def auction_db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test-auction.db'}",
        connect_args={"check_same_thread": False, "timeout": 20},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with factory.begin() as db:
        seller = User(username="seller", email="seller@example.test", password_hash="x", balance=1_000_000)
        bidders = [
            User(username=f"bidder{i}", email=f"bidder{i}@example.test", password_hash="x", balance=1_000_000)
            for i in range(50)
        ]
        db.add_all([seller, *bidders])
        db.flush()
        auction = Auction(
            seller_id=seller.id,
            title="Test lot",
            description="",
            start_price=100,
            min_increment=10,
            starts_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            ends_at=datetime.now(timezone.utc) + timedelta(hours=1),
            current_price=100,
            status="open",
        )
        db.add(auction)
        db.flush()
        ids = (auction.id, seller.id, [user.id for user in bidders])

    yield factory, ids
    engine.dispose()
