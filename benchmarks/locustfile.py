import os
from random import choice

from locust import HttpUser, constant_throughput, task

PRODUCT_IDS = os.environ["ORDERLY_BENCH_PRODUCT_IDS"].split(",")


class CatalogReader(HttpUser):
    wait_time = constant_throughput(float(os.environ["ORDERLY_BENCH_USER_RPS"]))

    @task
    def read_public_product(self) -> None:
        product_id = choice(PRODUCT_IDS)
        with self.client.get(
            f"/v1/products/{product_id}",
            name="/v1/products/{product_id}",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"Unexpected HTTP status {response.status_code}.")
            else:
                product = response.json()
                if product.get("id") != product_id or product.get("currency") != "INR":
                    response.failure("Product data did not match the request.")
