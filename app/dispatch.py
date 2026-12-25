import logging
import math
import threading
import time
import uuid
from datetime import timedelta

from sqlalchemy import func, or_, select

from app.config import settings
from app.db import SessionLocal
from app.domain import add_event, as_utc, haversine_km
from app.models import DispatchJob, Offer, Order, RiderLocation, User, utcnow

log = logging.getLogger("tomato.dispatch")
OFFER_SECONDS = 30
ACTIVE_ORDER_STATUSES = ("READY", "PICKED_UP")


def enqueue(db, order_id: str, delay_seconds: int = 0) -> None:
    job = db.get(DispatchJob, order_id)
    when = utcnow() + timedelta(seconds=delay_seconds)
    if job:
        job.available_at = when
        job.claimed_at = None
        job.finished = False
    else:
        db.add(DispatchJob(order_id=order_id, available_at=when, finished=False))


class DispatchWorker:
    """A queue consumer. Jobs are durable rows, created transactionally with READY events."""

    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="tomato-dispatch", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=2)

    def _run(self):
        while not self.stop_event.is_set():
            try:
                did_work = self.run_once()
            except Exception:
                log.exception("Dispatch worker iteration failed")
                did_work = False
            self.stop_event.wait(0.15 if did_work else 0.75)

    def _expire_offers(self):
        now = utcnow()
        with SessionLocal() as db:
            expired = db.scalars(
                select(Offer).where(Offer.status == "PENDING", Offer.expires_at <= now).with_for_update(skip_locked=True)
            ).all()
            changed = False
            for offer in expired:
                offer.status = "EXPIRED"
                order = db.get(Order, offer.order_id)
                if order and order.status == "READY" and not order.rider_id:
                    enqueue(db, order.id)
                    add_event(db, order.id, "offer_expired", {"offer_id": offer.id})
                changed = True
            if changed:
                db.commit()

    def run_once(self) -> bool:
        self._expire_offers()
        now = utcnow()
        with SessionLocal() as db:
            stale = now - timedelta(seconds=30)
            query = (
                select(DispatchJob)
                .where(DispatchJob.finished.is_(False), DispatchJob.available_at <= now,
                       or_(DispatchJob.claimed_at.is_(None), DispatchJob.claimed_at < stale))
                .order_by(DispatchJob.available_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            job = db.scalars(query).first()
            if not job:
                return False
            order_id = job.order_id
            job.claimed_at = now
            db.commit()
        self._dispatch(order_id)
        return True

    def _dispatch(self, order_id: str) -> dict:
        now = utcnow()
        with SessionLocal() as db:
            order = db.scalars(select(Order).where(Order.id == order_id).with_for_update()).first()
            job = db.scalars(select(DispatchJob).where(DispatchJob.order_id == order_id).with_for_update()).first()
            if not job:
                return {"state": "done"}
            if not order or order.status != "READY" or order.rider_id:
                job.finished = True
                job.claimed_at = None
                db.commit()
                return {"state": "done"}
            expired = db.scalars(
                select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING", Offer.expires_at <= now).with_for_update(skip_locked=True)
            ).all()
            for offer in expired:
                offer.status = "EXPIRED"
                add_event(db, order.id, "offer_expired", {"offer_id": offer.id})
            active_offer = db.scalars(select(Offer.id).where(Offer.order_id == order.id, Offer.status == "PENDING", Offer.expires_at > now)).first()
            if active_offer:
                offer = db.get(Offer, active_offer)
                job.finished = True
                job.claimed_at = None
                db.commit()
                return {"state": "offered", "offer_id": offer.id, "expires_at": as_utc(offer.expires_at).isoformat()}
            excluded = set(db.scalars(select(Offer.rider_id).where(Offer.order_id == order.id)).all())
            radius = settings.dispatch_radius_km
            lat, lng = float(order.dropoff_lat), float(order.dropoff_lng)
            lat_delta = radius / 110.574
            lng_delta = radius / max(1, 111.320 * abs(math.cos(math.radians(lat))))
            online_after = now - timedelta(seconds=60)
            candidates = db.execute(
                select(RiderLocation, User)
                .join(User, User.id == RiderLocation.rider_id)
                .where(User.role == "rider", User.active.is_(True), RiderLocation.updated_at >= online_after,
                       RiderLocation.lat.between(lat - lat_delta, lat + lat_delta),
                       RiderLocation.lng.between(lng - lng_delta, lng + lng_delta))
            ).all()
            ranked = sorted(
                ((haversine_km(lat, lng, float(loc.lat), float(loc.lng)), loc, rider) for loc, rider in candidates
                 if rider.id not in excluded), key=lambda entry: entry[0]
            )
            for distance, location, _rider in ranked:
                # Lock the capacity row so concurrent jobs cannot reserve this rider twice.
                rider = db.scalars(select(User).where(User.id == location.rider_id).with_for_update()).first()
                if not rider:
                    continue
                assigned = db.scalar(select(func.count(Order.id)).where(Order.rider_id == rider.id, Order.status.in_(ACTIVE_ORDER_STATUSES))) or 0
                reserved = db.scalar(select(func.count(Offer.id)).where(Offer.rider_id == rider.id, Offer.status == "PENDING", Offer.expires_at > now)) or 0
                if assigned + reserved >= rider.capacity:
                    continue
                offer = Offer(id=str(uuid.uuid4()), order_id=order.id, rider_id=rider.id,
                              status="PENDING", created_at=now, expires_at=now + timedelta(seconds=OFFER_SECONDS))
                db.add(offer)
                add_event(db, order.id, "offer_sent", {"order_id": order.id, "offer_id": offer.id, "expires_at": offer.expires_at.isoformat(), "distance_km": round(distance, 3)})
                job.finished = True
                job.claimed_at = None
                job.attempts += 1
                db.commit()
                return {"state": "offered", "offer_id": offer.id, "expires_at": as_utc(offer.expires_at).isoformat()}
            job.available_at = now + timedelta(seconds=settings.dispatch_retry_seconds)
            job.claimed_at = None
            job.attempts += 1
            db.commit()
            return {"state": "retry", "attempt": job.attempts}


def dispatch_order(order_id: str) -> dict:
    """Process one order from an external push queue such as Vercel Queues."""
    return DispatchWorker()._dispatch(order_id)


def create_dispatch_worker() -> DispatchWorker | None:
    if not settings.start_dispatch_worker:
        return None
    worker = DispatchWorker()
    worker.start()
    return worker
