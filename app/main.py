import asyncio
import json
import logging
import os
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Annotated

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from jose import JWTError, jwt
from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auction_service
from app.auth import (
    JWT_ALGORITHM,
    JWT_SECRET,
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.database import SessionLocal, get_db
from app.models import Auction, Bid, LedgerEntry, User, utcnow
from app.schemas import (
    AuctionCreate,
    AuctionOut,
    AutoBidCreate,
    BidCreate,
    BidOut,
    TokenOut,
    UserCreate,
    UserOut,
)


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)
REDIS_URL = os.getenv("REDIS_URL")
REDIS_CHANNEL = "auction_events"
INSTANCE_ID = str(uuid.uuid4())
STATIC_DIR = Path(__file__).parent / "static"


class ConnectionManager:
    def __init__(self) -> None:
        self.rooms: dict[int, set[WebSocket]] = defaultdict(set)

    async def connect(self, auction_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self.rooms[auction_id].add(websocket)

    def disconnect(self, auction_id: int, websocket: WebSocket) -> None:
        self.rooms[auction_id].discard(websocket)
        if not self.rooms[auction_id]:
            self.rooms.pop(auction_id, None)

    async def send_room(self, auction_id: int, event: dict) -> None:
        failed: list[WebSocket] = []
        for socket in list(self.rooms.get(auction_id, ())):
            try:
                await socket.send_json(event)
            except Exception:
                logger.info("Removing disconnected websocket from auction %s", auction_id)
                failed.append(socket)
        for socket in failed:
            self.disconnect(auction_id, socket)


manager = ConnectionManager()
redis_client: Redis | None = None
redis_task: asyncio.Task | None = None
scheduler: AsyncIOScheduler | None = None


class BidRateLimiter:
    def __init__(self, limit: int = 20, window_seconds: int = 60) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.requests: dict[int, deque[float]] = defaultdict(deque)
        self.lock = Lock()

    def check(self, user_id: int) -> None:
        current = time.monotonic()
        with self.lock:
            recent = self.requests[user_id]
            while recent and current - recent[0] >= self.window_seconds:
                recent.popleft()
            if len(recent) >= self.limit:
                raise HTTPException(status_code=429, detail="Bid rate limit exceeded")
            recent.append(current)


bid_limiter = BidRateLimiter()


def _auction_payload(db: Session, auction: Auction) -> dict:
    seller = db.get(User, auction.seller_id)
    leader = db.get(User, auction.leader_id) if auction.leader_id is not None else None
    return {
        "id": auction.id,
        "seller_id": auction.seller_id,
        "seller_username": seller.username if seller else "unknown",
        "title": auction.title,
        "description": auction.description,
        "image_url": auction.image_url,
        "start_price": auction.start_price,
        "min_increment": auction.min_increment,
        "buy_now_price": auction.buy_now_price,
        "starts_at": auction_service.as_utc(auction.starts_at).isoformat(),
        "ends_at": auction_service.as_utc(auction.ends_at).isoformat(),
        "current_price": auction.current_price,
        "leader_id": auction.leader_id,
        "leader_username": leader.username if leader else None,
        "status": auction.status,
        "created_at": auction_service.as_utc(auction.created_at).isoformat(),
    }


def _event(db: Session, auction: Auction, outbid_user_ids: list[int] | None = None) -> dict:
    return {
        "type": "auction.update",
        "auction": _auction_payload(db, auction),
        "outbid_user_ids": outbid_user_ids or [],
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


async def broadcast_auction(
    db: Session,
    auction: Auction,
    outbid_user_ids: list[int] | None = None,
) -> None:
    payload = _event(db, auction, outbid_user_ids)
    payload["origin"] = INSTANCE_ID
    await manager.send_room(auction.id, payload)
    if redis_client is not None:
        try:
            await redis_client.publish(REDIS_CHANNEL, json.dumps(payload))
        except Exception:
            logger.exception("Could not publish auction %s update to Redis", auction.id)


async def _redis_listener(client: Redis) -> None:
    while True:
        try:
            async with client.pubsub() as pubsub:
                await pubsub.subscribe(REDIS_CHANNEL)
                async for message in pubsub.listen():
                    if message["type"] != "message":
                        continue
                    payload = json.loads(message["data"])
                    if payload.get("origin") != INSTANCE_ID:
                        await manager.send_room(payload["auction"]["id"], payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Redis pub/sub listener failed; retrying in one second")
            await asyncio.sleep(1)


def _advance_due_auctions() -> list[tuple[int, str]]:
    changes: list[tuple[int, str]] = []
    with SessionLocal() as db:
        now = auction_service.now_utc()
        with db.begin():
            scheduled_ids = db.scalars(
                select(Auction.id).where(Auction.status == "scheduled", Auction.starts_at <= now)
            ).all()
            due_ids = db.scalars(
                select(Auction.id).where(Auction.status == "open", Auction.ends_at <= now)
            ).all()

    for auction_id in scheduled_ids:
        with SessionLocal() as db:
            with db.begin():
                auction = auction_service._lock_auction(db, auction_id)
                if auction.status == "scheduled" and auction_service.as_utc(auction.starts_at) <= now:
                    auction.status = "open"
                    changes.append((auction.id, "open"))

    for auction_id in due_ids:
        with SessionLocal() as db:
            auction = auction_service.settle_auction(db, auction_id)
            if auction is not None and auction.status in ("sold", "unsold"):
                changes.append((auction.id, auction.status))
    return changes


async def _scheduler_tick() -> None:
    changes = await asyncio.to_thread(_advance_due_auctions)
    if not changes:
        return
    with SessionLocal() as db:
        for auction_id, state in changes:
            auction = db.get(Auction, auction_id)
            if auction is not None:
                event = _event(db, auction)
                event["type"] = "auction." + state
                event["origin"] = INSTANCE_ID
                await manager.send_room(auction_id, event)
                if redis_client is not None:
                    try:
                        await redis_client.publish(REDIS_CHANNEL, json.dumps(event))
                    except Exception:
                        logger.exception("Could not publish auction %s state", auction_id)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global redis_client, redis_task, scheduler
    if REDIS_URL:
        redis_client = Redis.from_url(REDIS_URL, decode_responses=True)
        try:
            await redis_client.ping()
            redis_task = asyncio.create_task(_redis_listener(redis_client))
        except Exception:
            logger.exception("Redis is unavailable; websocket updates are local to this process")
            await redis_client.aclose()
            redis_client = None
    scheduler = AsyncIOScheduler()
    scheduler.add_job(_scheduler_tick, "interval", seconds=1, max_instances=1, coalesce=True)
    scheduler.start()
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        if redis_task is not None:
            redis_task.cancel()
            try:
                await redis_task
            except asyncio.CancelledError:
                pass
        if redis_client is not None:
            await redis_client.aclose()
        redis_client = None


app = FastAPI(title="Jonli Kimoshdi", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/auth/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(payload: UserCreate, db: Annotated[Session, Depends(get_db)]):
    user = User(
        username=payload.username,
        email=payload.email.lower(),
        password_hash=hash_password(payload.password),
        balance=1_000_000,
    )
    try:
        with db.begin():
            db.add(user)
            db.flush()
            db.add(LedgerEntry(user_id=user.id, amount=1_000_000, reason="welcome_grant"))
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Username or email is already registered")
    db.refresh(user)
    return user


@app.post("/auth/login", response_model=TokenOut)
def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[Session, Depends(get_db)],
):
    identifier = form.username.strip()
    user = db.scalar(
        select(User).where(
            or_(
                User.email == identifier.lower(),
                func.lower(User.username) == identifier.lower(),
            )
        )
    )
    if user is None or not verify_password(form.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect email or password")
    return TokenOut(access_token=create_access_token(user.id))


@app.get("/me", response_model=UserOut)
def me(current_user: Annotated[User, Depends(get_current_user)]):
    return current_user


@app.get("/me/ledger")
def my_ledger(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    entries = db.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.user_id == current_user.id)
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .limit(100)
    ).all()
    return [
        {
            "id": item.id,
            "auction_id": item.auction_id,
            "bid_id": item.bid_id,
            "amount": item.amount,
            "reason": item.reason,
            "created_at": auction_service.as_utc(item.created_at).isoformat(),
        }
        for item in entries
    ]


@app.post("/auctions", response_model=AuctionOut, status_code=status.HTTP_201_CREATED)
async def create_auction(
    payload: AuctionCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    starts_at = auction_service.as_utc(payload.starts_at)
    ends_at = auction_service.as_utc(payload.ends_at)
    auction = Auction(
        seller_id=current_user.id,
        title=payload.title,
        description=payload.description,
        image_url=str(payload.image_url) if payload.image_url else None,
        start_price=payload.start_price,
        min_increment=payload.min_increment,
        reserve_price=payload.reserve_price,
        buy_now_price=payload.buy_now_price,
        starts_at=starts_at,
        ends_at=ends_at,
        current_price=payload.start_price,
        status="open" if starts_at <= auction_service.now_utc() else "scheduled",
    )
    db.add(auction)
    db.commit()
    db.refresh(auction)
    return _auction_payload(db, auction)


@app.get("/auctions", response_model=list[AuctionOut])
def list_auctions(
    db: Annotated[Session, Depends(get_db)],
    state: Annotated[str | None, Query(alias="status")] = None,
):
    query = select(Auction).order_by(Auction.created_at.desc())
    if state:
        query = query.where(Auction.status == state)
    auctions = db.scalars(query.limit(100)).all()
    return [_auction_payload(db, auction) for auction in auctions]


@app.get("/auctions/{auction_id}", response_model=AuctionOut)
def get_auction(auction_id: int, db: Annotated[Session, Depends(get_db)]):
    auction = db.get(Auction, auction_id)
    if auction is None:
        raise HTTPException(status_code=404, detail="Auction not found")
    return _auction_payload(db, auction)


@app.get("/auctions/{auction_id}/bids", response_model=list[BidOut])
def list_bids(auction_id: int, db: Annotated[Session, Depends(get_db)]):
    if db.get(Auction, auction_id) is None:
        raise HTTPException(status_code=404, detail="Auction not found")
    bids = db.scalars(
        select(Bid).where(Bid.auction_id == auction_id).order_by(Bid.created_at, Bid.id)
    ).all()
    return [
        {
            "id": bid.id,
            "bidder_id": bid.bidder_id,
            "bidder_username": db.get(User, bid.bidder_id).username,
            "amount": bid.amount,
            "is_automatic": bid.is_automatic,
            "created_at": auction_service.as_utc(bid.created_at),
        }
        for bid in bids
    ]


@app.post("/auctions/{auction_id}/bids", response_model=BidOut, status_code=201)
async def create_bid(
    auction_id: int,
    payload: BidCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    bid_limiter.check(current_user.id)
    if idempotency_key is not None and (not idempotency_key or len(idempotency_key) > 100):
        raise HTTPException(status_code=400, detail="Idempotency-Key must be 1-100 characters")
    bidder_id = current_user.id
    db.rollback()
    bid, auction, outbid_users = auction_service.place_bid(
        db, auction_id, bidder_id, payload.amount, idempotency_key
    )
    await broadcast_auction(db, auction, outbid_users)
    return {
        "id": bid.id,
        "bidder_id": bid.bidder_id,
        "bidder_username": current_user.username,
        "amount": bid.amount,
        "is_automatic": bid.is_automatic,
        "created_at": auction_service.as_utc(bid.created_at),
    }


@app.put("/auctions/{auction_id}/autobid", response_model=AuctionOut)
async def create_auto_bid(
    auction_id: int,
    payload: AutoBidCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    bid_limiter.check(current_user.id)
    bidder_id = current_user.id
    db.rollback()
    auction, outbid_users = auction_service.set_auto_bid(
        db, auction_id, bidder_id, payload.max_amount
    )
    await broadcast_auction(db, auction, outbid_users)
    return _auction_payload(db, auction)


@app.post("/auctions/{auction_id}/buy", response_model=AuctionOut)
async def buy_now(
    auction_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    bid_limiter.check(current_user.id)
    buyer_id = current_user.id
    db.rollback()
    auction, outbid_users = auction_service.buy_now(db, auction_id, buyer_id)
    await broadcast_auction(db, auction, outbid_users)
    return _auction_payload(db, auction)


@app.websocket("/ws/auctions/{auction_id}")
async def auction_websocket(websocket: WebSocket, auction_id: int, token: str = Query(...)):
    try:
        claims = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = int(claims["sub"])
    except (JWTError, KeyError, TypeError, ValueError):
        await websocket.close(code=1008, reason="Invalid access token")
        return
    with SessionLocal() as db:
        auction = db.get(Auction, auction_id)
        if auction is None:
            await websocket.close(code=1008, reason="Auction not found")
            return
        await manager.connect(auction_id, websocket)
        await websocket.send_json(
            {
                "type": "auction.snapshot",
                "auction": _auction_payload(db, auction),
                "user_id": user_id,
                "server_time": datetime.now(timezone.utc).isoformat(),
            }
        )
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(auction_id, websocket)
