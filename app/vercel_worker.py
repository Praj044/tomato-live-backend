from datetime import datetime, timezone

from starlette.concurrency import run_in_threadpool
from vercel.queue import Message, send, subscribe

from app.config import settings
from app.dispatch import dispatch_order
from app.queueing import DISPATCH_TOPIC


@subscribe(topic=DISPATCH_TOPIC, consumer_group="tomato-dispatch")
async def dispatch_message(message: Message[dict[str, str]]) -> None:
    order_id = message.payload.get("order_id")
    if not order_id:
        return
    outcome = await run_in_threadpool(dispatch_order, order_id)
    if outcome["state"] == "retry":
        await send(
            DISPATCH_TOPIC,
            {"order_id": order_id},
            delay=settings.dispatch_retry_seconds,
            idempotency_key=f"dispatch-retry:{order_id}:{outcome['attempt']}",
        )
    elif outcome["state"] == "offered":
        expires_at = datetime.fromisoformat(outcome["expires_at"])
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        delay = max(0, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
        await send(
            DISPATCH_TOPIC,
            {"order_id": order_id},
            delay=delay,
            idempotency_key=f"offer-timeout:{outcome['offer_id']}",
        )
