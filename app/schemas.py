from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Actor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    token: str


class RiderActor(Actor):
    capacity: int


class EvalActorsRequest(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=100)
    customers: int = Field(ge=0, le=500)
    near: dict[str, float]
    rider_capacity: int = Field(default=2, ge=1, le=20)


class ItemInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=1, le=100)
    unit_price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)


class DropoffInput(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class CreateOrderInput(BaseModel):
    restaurant_id: str
    items: list[ItemInput] = Field(min_length=1, max_length=50)
    dropoff: DropoffInput


class StatusInput(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class LocationInput(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    speed_mps: float | None = Field(default=None, ge=0, le=100)


class PaymentData(BaseModel):
    order_id: str
    amount: Decimal = Field(ge=0)


class PaymentWebhook(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["payment.succeeded"]
    data: PaymentData


class SupportAskInput(BaseModel):
    question: str = Field(min_length=2, max_length=1000)
    order_id: str | None = None


class ClassifyDelayInput(BaseModel):
    order_id: str

