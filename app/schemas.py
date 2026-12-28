from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, EmailStr, Field, HttpUrl, model_validator


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: int
    username: str
    email: EmailStr
    balance: int
    model_config = ConfigDict(from_attributes=True)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class AuctionCreate(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=10_000)
    image_url: HttpUrl | None = None
    start_price: int = Field(gt=0)
    min_increment: int = Field(gt=0)
    starts_at: datetime
    ends_at: datetime
    reserve_price: int | None = Field(default=None, gt=0)
    buy_now_price: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_auction_window(self):
        starts_at = self.starts_at
        ends_at = self.ends_at
        if starts_at.tzinfo is None:
            starts_at = starts_at.replace(tzinfo=timezone.utc)
        if ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=timezone.utc)
        if ends_at <= starts_at:
            raise ValueError("ends_at must be later than starts_at")
        if self.buy_now_price is not None and self.buy_now_price < self.start_price:
            raise ValueError("buy_now_price must be at least the start price")
        if self.reserve_price is not None and self.reserve_price < self.start_price:
            raise ValueError("reserve_price must be at least the start price")
        if (
            self.reserve_price is not None
            and self.buy_now_price is not None
            and self.reserve_price > self.buy_now_price
        ):
            raise ValueError("reserve_price cannot exceed buy_now_price")
        return self


class AuctionOut(BaseModel):
    id: int
    seller_id: int
    seller_username: str
    title: str
    description: str
    image_url: str | None
    start_price: int
    min_increment: int
    buy_now_price: int | None
    starts_at: datetime
    ends_at: datetime
    current_price: int
    leader_id: int | None
    leader_username: str | None
    status: str
    created_at: datetime


class BidCreate(BaseModel):
    amount: int = Field(gt=0)


class AutoBidCreate(BaseModel):
    max_amount: int = Field(gt=0)


class BidOut(BaseModel):
    id: int
    bidder_id: int
    bidder_username: str
    amount: int
    is_automatic: bool
    created_at: datetime
