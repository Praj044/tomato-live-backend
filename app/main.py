import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import timedelta
from decimal import Decimal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, engine, init_db
from app.dispatch import OFFER_SECONDS, create_dispatch_worker, enqueue
from app.domain import add_event, as_utc, eta_details, order_json, tracking_snapshot, transition
from app.models import DispatchJob, IdempotencyRecord, Offer, Order, OrderEvent, PaymentEvent, RiderLocation, User, utcnow
from app.queueing import publish_dispatch
from app.schemas import ClassifyDelayInput, CreateOrderInput, EvalActorsRequest, LocationInput, PaymentWebhook, StatusInput, SupportAskInput
from app.security import Principal, current_principal, get_db, issue_token, require_roles

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Tomato Live API", version="1.0.0", description="Order lifecycle, dispatch offers, payment webhooks, and live rider tracking.")
worker = None


@app.exception_handler(HTTPException)
async def http_error_handler(_request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "code" in detail and "message" in detail:
        error = detail
    else:
        error = {"code": "request_error", "message": str(detail)}
    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content=jsonable_encoder({"error": {"code": "validation_error", "message": "Request validation failed", "details": exc.errors()}}))


@app.exception_handler(Exception)
async def unexpected_error_handler(_request: Request, exc: Exception):
    logging.getLogger("tomato.api").exception("Unhandled API error", exc_info=exc)
    return JSONResponse(status_code=500, content={"error": {"code": "internal_error", "message": "An unexpected error occurred"}})


@app.on_event("startup")
def startup():
    global worker
    init_db()
    if settings.start_dispatch_worker:
        worker = create_dispatch_worker()


@app.on_event("shutdown")
def shutdown():
    if worker:
        worker.stop()
    engine.dispose()


@app.get("/api/health", tags=["ops"])
def health():
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.post("/api/eval/actors", tags=["evaluation"], summary="Create evaluation actors")
def create_eval_actors(payload: EvalActorsRequest, db: Session = Depends(get_db)):
    if not settings.eval_actors_enabled:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Evaluation hooks are disabled"})
    if not {"lat", "lng"}.issubset(payload.near):
        raise HTTPException(status_code=422, detail={"code": "validation_error", "message": "near must contain lat and lng"})

    def new_actor(role: str, capacity: int = 0):
        user = User(id=str(uuid.uuid4()), role=role, capacity=capacity, active=True)
        db.add(user)
        db.flush()
        token = issue_token(user.id, user.role)
        if role == "rider":
            lat = float(payload.near["lat"]) + (len(riders) * 0.0001)
            lng = float(payload.near["lng"]) + (len(riders) * 0.0001)
            db.add(RiderLocation(rider_id=user.id, lat=lat, lng=lng, speed_mps=5, updated_at=utcnow()))
            riders.append({"id": user.id, "token": token, "capacity": user.capacity})
        elif role == "restaurant":
            restaurants.append({"id": user.id, "token": token})
        else:
            customers.append({"id": user.id, "token": token})

    riders, restaurants, customers = [], [], []
    for _ in range(payload.riders):
        new_actor("rider", payload.rider_capacity)
    for _ in range(payload.restaurants):
        new_actor("restaurant")
    for _ in range(payload.customers):
        new_actor("customer")
    db.commit()
    return {"riders": riders, "restaurants": restaurants, "customers": customers}


@app.post("/api/orders", tags=["orders"], summary="Create an idempotent order")
def create_order(
    payload: CreateOrderInput,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
    principal: Principal = Depends(require_roles("customer")),
    db: Session = Depends(get_db),
):
    restaurant = db.get(User, payload.restaurant_id)
    if not restaurant or restaurant.role != "restaurant" or not restaurant.active:
        raise HTTPException(status_code=404, detail={"code": "restaurant_not_found", "message": "Restaurant was not found"})
    previous = db.get(IdempotencyRecord, (principal.id, idempotency_key))
    if previous:
        return order_json(db.get(Order, previous.order_id))
    items = [{"name": i.name, "quantity": i.quantity, "unit_price": str(i.unit_price)} for i in payload.items]
    total = sum((item.unit_price * item.quantity for item in payload.items), Decimal("0.00")).quantize(Decimal("0.01"))
    order = Order(id=str(uuid.uuid4()), customer_id=principal.id, restaurant_id=payload.restaurant_id,
                  status="PLACED", total=total, items=items, dropoff_lat=payload.dropoff.lat,
                  dropoff_lng=payload.dropoff.lng, payment_status="PENDING")
    db.add(order)
    db.add(IdempotencyRecord(customer_id=principal.id, key=idempotency_key, order_id=order.id))
    add_event(db, order.id, "order_placed", {"status": "PLACED", "payment_status": "PENDING"})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        previous = db.get(IdempotencyRecord, (principal.id, idempotency_key))
        if previous:
            return order_json(db.get(Order, previous.order_id))
        raise
    db.refresh(order)
    return order_json(order)


def _authorized_order(db: Session, order_id: str, principal: Principal) -> Order:
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail={"code": "order_not_found", "message": "Order was not found"})
    allowed = principal.role == "admin" or (
        (principal.role == "customer" and order.customer_id == principal.id)
        or (principal.role == "restaurant" and order.restaurant_id == principal.id)
        or (principal.role == "rider" and order.rider_id == principal.id)
    )
    if not allowed:
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "You cannot access this order"})
    return order


@app.post("/api/orders/{order_id}/status", tags=["orders"], summary="Advance an order through its state machine")
async def update_order_status(order_id: str, payload: StatusInput, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)):
    order = db.scalars(select(Order).where(Order.id == order_id).with_for_update()).first()
    if not order:
        raise HTTPException(status_code=404, detail={"code": "order_not_found", "message": "Order was not found"})
    target = payload.status
    if target == "CANCELLED":
        if not (principal.role == "admin" or (principal.role == "customer" and principal.id == order.customer_id) or (principal.role == "restaurant" and principal.id == order.restaurant_id)):
            raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Only the customer, restaurant, or admin can cancel this order"})
    elif target in {"ACCEPTED", "READY"}:
        if principal.role != "admin" and not (principal.role == "restaurant" and principal.id == order.restaurant_id):
            raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Only this restaurant or admin can update restaurant preparation"})
        if target == "ACCEPTED" and order.payment_status != "SUCCEEDED":
            raise HTTPException(status_code=409, detail={"code": "payment_required", "message": "The order can be accepted only after payment succeeds"})
    elif target in {"PICKED_UP", "DELIVERED"}:
        if principal.role != "admin" and not (principal.role == "rider" and principal.id == order.rider_id):
            raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Only the assigned rider or admin can update delivery status"})
    old_status = order.status
    transition(order, target)
    queue_dispatch = target == "READY" and order.status == "READY" and not order.rider_id
    if target != old_status:
        add_event(db, order.id, "status_changed", {"from": old_status, "status": target})
        if target == "CANCELLED":
            db.query(Offer).filter(Offer.order_id == order.id, Offer.status == "PENDING").update({"status": "CANCELLED"})
    if queue_dispatch:
        enqueue(db, order.id)
    db.commit()
    db.refresh(order)
    if queue_dispatch and settings.vercel_queue_enabled:
        try:
            await publish_dispatch(order.id)
        except Exception as exc:
            logging.getLogger("tomato.api").exception("Could not publish dispatch message")
            raise HTTPException(status_code=503, detail={"code": "dispatch_queue_unavailable", "message": "Order is READY; retry this status request to enqueue dispatch"}) from exc
    return order_json(order)


@app.get("/api/orders/{order_id}", tags=["orders"], summary="Get an order")
def get_order(order_id: str, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)):
    return order_json(_authorized_order(db, order_id, principal))


@app.post("/api/riders/{rider_id}/location", tags=["riders"], summary="Store the latest rider position")
def update_location(rider_id: str, payload: LocationInput, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)):
    if principal.role != "admin" and (principal.role != "rider" or principal.id != rider_id):
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Riders can update only their own location"})
    rider = db.get(User, rider_id)
    if not rider or rider.role != "rider":
        raise HTTPException(status_code=404, detail={"code": "rider_not_found", "message": "Rider was not found"})
    values = {"rider_id": rider_id, "lat": payload.lat, "lng": payload.lng, "speed_mps": payload.speed_mps, "updated_at": utcnow()}
    if engine.dialect.name == "postgresql":
        stmt = pg_insert(RiderLocation).values(**values).on_conflict_do_update(index_elements=[RiderLocation.rider_id], set_={k: v for k, v in values.items() if k != "rider_id"})
    else:
        stmt = sqlite_insert(RiderLocation).values(**values).on_conflict_do_update(index_elements=[RiderLocation.rider_id], set_={k: v for k, v in values.items() if k != "rider_id"})
    db.execute(stmt)
    active_orders = db.scalars(select(Order).where(Order.rider_id == rider_id, Order.status.in_(["READY", "PICKED_UP"]))).all()
    for order in active_orders:
        add_event(db, order.id, "rider_location", {"rider_id": rider_id, "lat": payload.lat, "lng": payload.lng, "speed_mps": payload.speed_mps, "updated_at": values["updated_at"].isoformat(), **eta_details(order, RiderLocation(**values))})
    db.commit()
    return {"rider_id": rider_id, "online": True, "updated_at": values["updated_at"].isoformat()}


@app.get("/api/riders/{rider_id}/offers", tags=["riders"], summary="List active offers for a rider")
def list_offers(rider_id: str, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)):
    if principal.role != "admin" and (principal.role != "rider" or principal.id != rider_id):
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Riders can view only their own offers"})
    now = utcnow()
    offers = db.scalars(select(Offer).where(Offer.rider_id == rider_id, Offer.status == "PENDING", Offer.expires_at > now).order_by(Offer.created_at)).all()
    return {"offers": [{"offer_id": offer.id, "order_id": offer.order_id} for offer in offers]}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept", tags=["riders"], summary="Accept a dispatch offer")
def accept_offer(rider_id: str, offer_id: str, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)):
    if principal.role != "admin" and (principal.role != "rider" or principal.id != rider_id):
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Riders can accept only their own offers"})
    offer = db.scalars(select(Offer).where(Offer.id == offer_id).with_for_update()).first()
    if not offer or offer.rider_id != rider_id:
        raise HTTPException(status_code=404, detail={"code": "offer_not_found", "message": "Offer was not found for this rider"})
    now = utcnow()
    if offer.status != "PENDING" or as_utc(offer.expires_at) <= now:
        if offer.status == "PENDING":
            offer.status = "EXPIRED"
            enqueue(db, offer.order_id)
            db.commit()
        raise HTTPException(status_code=409, detail={"code": "offer_expired", "message": "This offer is no longer available"})
    order = db.scalars(select(Order).where(Order.id == offer.order_id).with_for_update()).first()
    rider = db.scalars(select(User).where(User.id == rider_id).with_for_update()).first()
    if not order or order.status != "READY" or order.rider_id:
        offer.status = "CANCELLED"
        db.commit()
        raise HTTPException(status_code=409, detail={"code": "offer_unavailable", "message": "The order has already been assigned or is no longer dispatching"})
    assigned = db.scalar(select(func.count(Order.id)).where(Order.rider_id == rider_id, Order.status.in_(["READY", "PICKED_UP"]))) or 0
    reserved = db.scalar(select(func.count(Offer.id)).where(Offer.rider_id == rider_id, Offer.status == "PENDING", Offer.expires_at > now, Offer.id != offer.id)) or 0
    if not rider or assigned + reserved >= rider.capacity:
        offer.status = "DECLINED"
        enqueue(db, order.id)
        db.commit()
        raise HTTPException(status_code=409, detail={"code": "rider_capacity_reached", "message": "The rider has no remaining capacity"})
    offer.status = "ACCEPTED"
    order.rider_id = rider_id
    order.updated_at = now
    job = db.get(DispatchJob, order.id)
    if job:
        job.finished = True
        job.claimed_at = None
    add_event(db, order.id, "rider_assigned", {"rider_id": rider_id, "status": order.status})
    db.commit()
    db.refresh(order)
    return order_json(order)


@app.post("/api/payments/webhook", tags=["payments"], summary="Verify and process a signed payment event")
async def payment_webhook(request: Request, x_signature: str = Header(alias="X-Signature"), db: Session = Depends(get_db)):
    raw_body = await request.body()
    fields = {}
    try:
        fields = dict(part.split("=", 1) for part in x_signature.split(","))
        timestamp = int(fields["t"])
        supplied = fields["v1"]
    except (ValueError, KeyError):
        raise HTTPException(status_code=401, detail={"code": "invalid_signature", "message": "Signature header is malformed"})
    if abs(int(time.time()) - timestamp) > settings.webhook_tolerance_seconds:
        raise HTTPException(status_code=401, detail={"code": "stale_signature", "message": "Webhook timestamp is outside the accepted window"})
    signed = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(settings.webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=401, detail={"code": "invalid_signature", "message": "Webhook signature did not match"})
    try:
        payload = PaymentWebhook.model_validate_json(raw_body)
    except Exception as exc:
        raise HTTPException(status_code=422, detail={"code": "validation_error", "message": "Webhook body is invalid"}) from exc
    if db.get(PaymentEvent, payload.id):
        raise HTTPException(status_code=409, detail={"code": "webhook_replayed", "message": "This event id has already been processed"})
    order = db.scalars(select(Order).where(Order.id == payload.data.order_id).with_for_update()).first()
    if not order:
        raise HTTPException(status_code=404, detail={"code": "order_not_found", "message": "Order was not found"})
    if payload.data.amount != Decimal(order.total):
        raise HTTPException(status_code=409, detail={"code": "amount_mismatch", "message": "Payment amount does not match the order total"})
    if order.status == "CANCELLED":
        raise HTTPException(status_code=409, detail={"code": "order_cancelled", "message": "Cancelled orders cannot be paid"})
    db.add(PaymentEvent(id=payload.id, order_id=order.id))
    if order.payment_status != "SUCCEEDED":
        order.payment_status = "SUCCEEDED"
        if order.status == "PLACED":
            transition(order, "ACCEPTED")
        add_event(db, order.id, "payment_succeeded", {"event_id": payload.id, "status": order.status})
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail={"code": "webhook_replayed", "message": "This event id has already been processed"}) from exc
    return {"received": True, "event_id": payload.id, "order_id": order.id, "status": order.status}


@app.get("/api/orders/{order_id}/track", tags=["tracking"], summary="Subscribe to order tracking events")
def track_order(order_id: str, principal: Principal = Depends(current_principal), db: Session = Depends(get_db), last_event_id: int | None = Header(default=None, alias="Last-Event-ID")):
    order = _authorized_order(db, order_id, principal)
    cursor = max(0, last_event_id or 0)
    snapshot = tracking_snapshot(db, order)

    def stream():
        nonlocal cursor
        yield f"event: snapshot\ndata: {json.dumps(snapshot, separators=(',', ':'))}\n\n"
        while True:
            with SessionLocal() as stream_db:
                events = stream_db.scalars(select(OrderEvent).where(OrderEvent.order_id == order_id, OrderEvent.id > cursor).order_by(OrderEvent.id).limit(100)).all()
                for event in events:
                    cursor = event.id
                    yield f"id: {event.id}\nevent: {event.event_type}\ndata: {json.dumps(event.payload, separators=(',', ':'))}\n\n"
            if not events:
                yield ": keep-alive\n\n"
                time.sleep(0.75)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _find_support_order(db: Session, principal: Principal, order_id: str | None) -> Order | None:
    if order_id:
        return _authorized_order(db, order_id, principal)
    query = select(Order).order_by(Order.created_at.desc()).limit(1)
    if principal.role == "customer":
        query = query.where(Order.customer_id == principal.id)
    elif principal.role == "restaurant":
        query = query.where(Order.restaurant_id == principal.id)
    elif principal.role == "rider":
        query = query.where(Order.rider_id == principal.id)
    return db.scalars(query).first()


def _delay_reason(order: Order, location: RiderLocation | None) -> tuple[str, str]:
    if order.status == "PLACED" and order.payment_status != "SUCCEEDED":
        return "payment_confirmation", "Payment has not succeeded yet."
    if order.status == "PLACED":
        return "restaurant_acceptance", "The restaurant has not accepted the order yet."
    if order.status == "ACCEPTED":
        return "restaurant_preparation", "The restaurant has not marked the order ready yet."
    if order.status == "READY" and not order.rider_id:
        return "rider_dispatch", "The order is ready and is waiting for an available rider."
    if order.status == "READY":
        return "rider_pickup", "A rider accepted the order; pickup has not been recorded yet."
    if order.status == "PICKED_UP" and location:
        eta = eta_details(order, location)
        return "in_transit", f"The rider is on the way. The current estimated arrival is {eta['eta_at']}."
    if order.status == "PICKED_UP":
        return "location_unavailable", "The order is picked up, but the latest rider location is unavailable."
    return "none", f"The order is {order.status.lower()}."


@app.post("/api/support/ask", tags=["support"], summary="Answer order questions with database tools")
def support_ask(payload: SupportAskInput, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)):
    order = _find_support_order(db, principal, payload.order_id)
    if not order:
        return {"answer": "I couldn't find an order for this account, so I can't report a status.", "tool_calls": [{"tool": "lookup_order", "found": False}]}
    tool_calls = [{"tool": "lookup_order", "order_id": order.id, "status": order.status, "payment_status": order.payment_status}]
    location = db.get(RiderLocation, order.rider_id) if order.rider_id else None
    question = payload.question.lower()
    if "late" in question or "delay" in question:
        reason, evidence = _delay_reason(order, location)
        if location:
            tool_calls.append({"tool": "lookup_rider_location", "rider_id": order.rider_id, "updated_at": as_utc(location.updated_at).isoformat()})
        return {"answer": evidence, "delay_reason": reason, "tool_calls": tool_calls}
    snapshot = tracking_snapshot(db, order)
    if order.rider_id:
        tool_calls.append({"tool": "lookup_rider_location", "rider_id": order.rider_id, "found": location is not None})
    if order.rider_id and location:
        eta = snapshot["eta_at"]
        answer = f"Your order is {order.status.lower()}. Your rider is at {float(location.lat):.5f}, {float(location.lng):.5f}; the current estimated arrival is {eta}."
    elif order.rider_id:
        answer = f"Your order is {order.status.lower()} and assigned to rider {order.rider_id}, but the rider has not sent a recent location."
    else:
        answer = f"Your order is {order.status.lower()}. A rider has not been assigned yet."
    return {"answer": answer, "tracking": snapshot, "tool_calls": tool_calls}


@app.post("/api/support/classify-delay", tags=["support"], summary="Classify an order delay for operations")
def classify_delay(payload: ClassifyDelayInput, principal: Principal = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    order = db.get(Order, payload.order_id)
    if not order:
        raise HTTPException(status_code=404, detail={"code": "order_not_found", "message": "Order was not found"})
    location = db.get(RiderLocation, order.rider_id) if order.rider_id else None
    reason, evidence = _delay_reason(order, location)
    return {"order_id": order.id, "delay_reason": reason, "evidence": evidence, "status": order.status, "tool_calls": [{"tool": "lookup_order", "order_id": order.id}, {"tool": "lookup_rider_location", "rider_id": order.rider_id, "found": location is not None}]}

