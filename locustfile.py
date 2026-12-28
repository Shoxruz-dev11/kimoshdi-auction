import os
import uuid

from locust import HttpUser, between, task


AUCTION_ID = os.getenv("AUCTION_ID")


class AuctionBidder(HttpUser):
    wait_time = between(2, 6)

    def on_start(self):
        suffix = uuid.uuid4().hex[:12]
        email = f"load-{suffix}@example.test"
        password = f"Load-test-{suffix}-pass"
        response = self.client.post(
            "/auth/register",
            json={"username": f"load_{suffix}", "email": email, "password": password},
        )
        if response.status_code != 201:
            self.environment.runner.quit()
            return
        response = self.client.post(
            "/auth/login",
            data={"username": email, "password": password},
        )
        if response.status_code != 200:
            self.environment.runner.quit()
            return
        self.client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"

    @task
    def read_market_and_bid(self):
        if not AUCTION_ID:
            self.client.get("/auctions")
            return
        response = self.client.get(f"/auctions/{AUCTION_ID}")
        if response.status_code != 200:
            return
        auction = response.json()
        if auction["status"] != "open":
            return
        self.client.post(
            f"/auctions/{AUCTION_ID}/bids",
            json={"amount": auction["current_price"] + auction["min_increment"]},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
