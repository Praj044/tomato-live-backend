import math
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Order, OrderEvent, RiderLocation, utcnow


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def add_event(db: Session, order_id: str, event_type: str, payload: dict) -> None:
    db.add(OrderEvent(order_id=order_id, event_type=event_type, payload=payload))


def transition(order: Order, target: str) -> None:
    legal = {
        "PLACED": {"ACCEPTED", "CANCELLED"},
        "ACCEPTED": {"READY", "CANCELLED"},
        "READY": {"PICKED_UP", "CANCELLED"},
        "PICKED_UP": {"DELIVERED"},
        "DELIVERED": set(),
        "CANCELLED": set(),
    }
    if target == order.status:
        return
    if target not in legal.get(order.status, set()):
        raise HTTPException(status_code=409, detail={"code": "illegal_transition", "message": f"Cannot move an order from {order.status} to {target}"})
    order.status = target
    order.updated_at = utcnow()


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0088
    a1, a2 = math.radians(lat1), math.radians(lat2)
    dlat, dlng = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    h = math.sin(dlat / 2) ** 2 + math.cos(a1) * math.cos(a2) * math.sin(dlng / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(h))


def order_json(order: Order) -> dict:
    return {
        "id": order.id,
        "status": order.status,
        "total": float(Decimal(order.total).quantize(Decimal("0.01"))),
        "payment_status": order.payment_status,
        "restaurant_id": order.restaurant_id,
        "customer_id": order.customer_id,
        "rider_id": order.rider_id,
        "items": order.items,
        "dropoff": {"lat": float(order.dropoff_lat), "lng": float(order.dropoff_lng)},
        "created_at": as_utc(order.created_at).isoformat(),
        "updated_at": as_utc(order.updated_at).isoformat(),
    }


def eta_details(order: Order, location: RiderLocation | None) -> dict:
    if not location:
        return {"eta_seconds": None, "eta_at": None}
    km = haversine_km(float(location.lat), float(location.lng), float(order.dropoff_lat), float(order.dropoff_lng))
    speed = float(location.speed_mps or 0)
    if speed < 1:
        speed = 5.0
    seconds = max(0, round(km * 1000 / speed))
    if order.status != "PICKED_UP":
        seconds += 120
    eta_at = utcnow().timestamp() + seconds
    return {"eta_seconds": seconds, "eta_at": datetime.fromtimestamp(eta_at, timezone.utc).isoformat()}


def tracking_snapshot(db: Session, order: Order) -> dict:
    location = db.get(RiderLocation, order.rider_id) if order.rider_id else None
    data = {"order_id": order.id, "status": order.status, "rider_id": order.rider_id, **eta_details(order, location)}
    if location:
        data["rider_location"] = {"lat": float(location.lat), "lng": float(location.lng), "updated_at": as_utc(location.updated_at).isoformat()}
    else:
        data["rider_location"] = None
    return data
