import uuid

from vercel.queue import Topic, send

DISPATCH_TOPIC = Topic[dict[str, str]]("tomato-dispatch")


async def publish_dispatch(order_id: str) -> None:
    """Publish a small pointer; PostgreSQL remains the source of dispatch state."""
    await send(
        DISPATCH_TOPIC,
        {"order_id": order_id},
        idempotency_key=f"dispatch:{order_id}:{uuid.uuid4()}",
    )
