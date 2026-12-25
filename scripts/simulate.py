"""Create a 200-order / 100-rider dispatch workload against a running service."""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid

BASE = os.getenv("TOMATO_URL", "http://localhost:8000").rstrip("/")
SECRET = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
ORDERS = int(os.getenv("SIM_ORDERS", "200"))
RIDERS = int(os.getenv("SIM_RIDERS", "100"))


def call(method, path, body=None, token=None, extra_headers=None):
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        return {"error": error.code, "body": error.read().decode()}


def main():
    actors = call("POST", "/api/eval/actors", {"riders": RIDERS, "restaurants": 1, "customers": ORDERS,
                                                   "near": {"lat": 37.775, "lng": -122.419}, "rider_capacity": 2})
    riders, restaurant, customers = actors["riders"], actors["restaurants"][0], actors["customers"]
    created = []
    for index, customer in enumerate(customers):
        order = call("POST", "/api/orders", {"restaurant_id": restaurant["id"], "items": [{"name": "meal", "quantity": 1, "unit_price": "12.00"}], "dropoff": {"lat": 37.775, "lng": -122.419}}, customer["token"], {"Idempotency-Key": f"sim-{uuid.uuid4()}"})
        raw = json.dumps({"id": f"evt-{uuid.uuid4()}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": "12.00"}}, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(SECRET.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
        payment = urllib.request.Request(BASE + "/api/payments/webhook", data=raw, headers={"Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}"}, method="POST")
        urllib.request.urlopen(payment, timeout=10).read()
        ready = call("POST", f"/api/orders/{order['id']}/status", {"status": "READY"}, restaurant["token"])
        created.append(ready["id"])
        if index % 20 == 0:
            print(f"prepared {index + 1}/{len(customers)} orders")

    stop = threading.Event()
    def move_rider(rider):
        shift = 0
        while not stop.is_set():
            call("POST", f"/api/riders/{rider['id']}/location", {"lat": 37.775 + shift * 0.00001, "lng": -122.419, "speed_mps": 5}, rider["token"])
            shift = (shift + 1) % 10
            stop.wait(5)
    threads = [threading.Thread(target=move_rider, args=(rider,), daemon=True) for rider in riders]
    for thread in threads:
        thread.start()
    deadline = time.time() + 120
    accepted = set()
    while time.time() < deadline and len(accepted) < len(created):
        for rider in riders:
            result = call("GET", f"/api/riders/{rider['id']}/offers", token=rider["token"])
            for offer in result.get("offers", []):
                outcome = call("POST", f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", {}, rider["token"])
                if outcome.get("id"):
                    accepted.add(outcome["id"])
        print(f"accepted {len(accepted)}/{len(created)} orders")
        time.sleep(1)
    stop.set()
    print(f"finished: {len(accepted)} accepted out of {len(created)} orders")


if __name__ == "__main__":
    main()
