import http.client
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import URL, Engine, create_engine, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.auth import Registration, create_user
from app.models import (
    InventoryMovement,
    Invoice,
    Order,
    OutboxJob,
    PaymentEvent,
    Product,
)

ROOT = Path(__file__).resolve().parents[1]


def require(condition: object, detail: str) -> None:
    if not condition:
        raise RuntimeError(detail)


class Stack:
    def __init__(self, project: str, directory: Path) -> None:
        self.env = {
            **os.environ,
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": "5432",
            "POSTGRES_DB": "orderly",
            "POSTGRES_USER": "orderly",
            "POSTGRES_PASSWORD": secrets.token_hex(24),
            "AUTH_JWT_SECRET": secrets.token_hex(32),
            "PAYMENT_WEBHOOK_SECRET": secrets.token_hex(32),
            "INVOICE_DIRECTORY": (directory / "invoices").as_posix(),
            "COMPOSE_PROGRESS": "plain",
        }
        Path(self.env["INVOICE_DIRECTORY"]).mkdir()
        self.compose_command = [
            "docker",
            "compose",
            "-p",
            project,
            "--env-file",
            ".env.example",
            "-f",
            "compose.yaml",
            "-f",
            "scripts/compose.release.yaml",
            "--profile",
            "jobs",
            "--profile",
            "performance",
        ]

    def run(self, command: list[str], timeout: int = 120) -> str:
        result = subprocess.run(
            command,
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()[-1600:]
            raise RuntimeError(
                f"{command[0]} exited with status {result.returncode}. {detail}"
            )
        return result.stdout.strip()

    def compose(self, *arguments: str, timeout: int = 120) -> str:
        return self.run([*self.compose_command, *arguments], timeout=timeout)

    def python(self, module: str, *arguments: str) -> str:
        return self.run([sys.executable, "-B", "-m", module, *arguments])

    def port(self, service: str, internal: str) -> int:
        host, port = self.compose("port", service, internal).rsplit(":", 1)
        require(host == "127.0.0.1", f"Expected a loopback port for {service}.")
        return int(port)

    @contextmanager
    def database(self, name: str = "orderly"):
        engine = create_engine(
            URL.create(
                "postgresql+psycopg",
                username=self.env["POSTGRES_USER"],
                password=self.env["POSTGRES_PASSWORD"],
                host="127.0.0.1",
                port=int(self.env["POSTGRES_PORT"]),
                database=name,
            ),
            connect_args={"connect_timeout": 2},
        )
        try:
            yield engine
        finally:
            engine.dispose()


class LocalAPI:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(
        self,
        method: str,
        path: str,
        *,
        data: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        request_headers = dict(headers or {})
        body = None
        if data is not None:
            request_headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            with connection.getresponse() as response:
                return response.status, response.read()
        finally:
            connection.close()

    def expect(self, method: str, path: str, status: int = 200, **kwargs) -> bytes:
        actual, body = self.request(method, path, **kwargs)
        require(
            actual == status,
            f"{method} {path} returned HTTP {actual}, expected {status}.",
        )
        return body

    def login(self, credentials: dict[str, str]) -> dict[str, str]:
        response = json.loads(self.expect("POST", "/v1/auth/login", data=credentials))
        return {"Authorization": f"Bearer {response['access_token']}"}


def credentials(email: str) -> dict[str, str]:
    return {"email": email, "password": secrets.token_hex(20)}


def wait_for_database(engine: Engine) -> None:
    for _ in range(40):
        try:
            with engine.connect():
                return
        except OperationalError:
            time.sleep(0.5)
    raise RuntimeError("The disposable PostgreSQL database did not start.")


def wait_for_api(api: LocalAPI) -> None:
    for _ in range(40):
        try:
            if api.request("GET", "/health/ready")[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("The disposable API did not become ready.")


def prepare_order(
    api: LocalAPI, engine: Engine
) -> tuple[dict[str, str], dict[str, str], UUID, UUID]:
    admin_login = credentials("admin@example.com")
    with Session(engine) as session, session.begin():
        require(
            create_user(session, Registration(**admin_login), role="admin"),
            "Demo admin could not be created.",
        )
    admin = api.login(admin_login)
    customer_login = credentials("buyer@example.com")
    other_login = credentials("other@example.com")
    for person in (customer_login, other_login):
        api.expect("POST", "/v1/auth/register", 201, data=person)
    customer = api.login(customer_login)
    other = api.login(other_login)

    product = json.loads(
        api.expect(
            "POST",
            "/v1/admin/products",
            201,
            headers=admin,
            data={"sku": "DEMO-MUG", "name": "Ceramic mug", "price_paise": 19950},
        )
    )
    product_id = UUID(product["id"])
    product_path = f"/v1/products/{product_id}"
    api.expect(
        "POST",
        f"/v1/admin/products/{product_id}/stock-adjustments",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        data={"delta": 5, "reason": "Opening demo stock"},
    )
    api.expect("GET", product_path)
    api.expect("GET", product_path)
    metrics = api.expect("GET", "/metrics")
    require(
        b'orderly_catalog_cache_reads_total{outcome="hit"}' in metrics,
        "Cache hit missing.",
    )

    items = {"items": [{"product_id": str(product_id), "quantity": 2}]}
    creation_headers = {**customer, "Idempotency-Key": str(uuid4())}
    order = api.expect("POST", "/v1/orders", 201, headers=creation_headers, data=items)
    replay = api.expect("POST", "/v1/orders", 201, headers=creation_headers, data=items)
    require(
        json.loads(order) == json.loads(replay),
        "Order creation replay changed the result.",
    )
    order_id = UUID(json.loads(order)["id"])
    api.expect("GET", f"/v1/orders/{order_id}", 404, headers=other)
    api.expect("GET", "/v1/admin/orders", 403, headers=customer)
    api.expect("POST", f"/v1/admin/orders/{order_id}/fulfill", 409, headers=admin)
    return customer, admin, order_id, product_id


def pay_order(
    stack: Stack, api: LocalAPI, customer: dict[str, str], order_id: UUID
) -> UUID:
    path = f"/v1/orders/{order_id}"
    checkout = api.expect("POST", path + "/checkout", headers=customer)
    repeated = api.expect("POST", path + "/checkout", headers=customer)
    require(
        json.loads(checkout) == json.loads(repeated), "Checkout session was duplicated."
    )
    event_id = uuid4()
    for _ in range(2):
        delivery = stack.python(
            "app.simulate_payment",
            str(order_id),
            "--event-id",
            str(event_id),
            "--port",
            str(api.port),
        )
        require("HTTP 202" in delivery, "Payment webhook was not accepted.")
    require(
        "Events examined: 1" in stack.python("app.process_payments"),
        "Payment replay did not reconcile as one event.",
    )
    paid = json.loads(api.expect("GET", path, headers=customer))
    require(
        paid["status"] == "paid" and paid["total_paise"] == 39900,
        "Payment total differs.",
    )
    return event_id


def job_statuses(session: Session, order_id: UUID) -> dict[str, str]:
    return dict(
        session.execute(
            select(OutboxJob.kind, OutboxJob.status).where(
                OutboxJob.order_id == order_id
            )
        ).all()
    )


def verify_delivery(
    api: LocalAPI,
    mailpit: LocalAPI,
    engine: Engine,
    customer: dict[str, str],
    order_id: UUID,
) -> bytes:
    path = f"/v1/orders/{order_id}/invoice"
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        status, pdf = api.request("GET", path, headers=customer)
        require(status in {200, 202}, f"Invoice download returned HTTP {status}.")
        try:
            inbox = json.loads(mailpit.expect("GET", "/api/v1/messages"))
        except OSError:
            time.sleep(1)
            continue
        require(
            len(inbox["messages"]) <= 1, "Mailpit received duplicate confirmations."
        )
        with Session(engine) as session:
            jobs = job_statuses(session, order_id)
        if (
            status == 200
            and len(inbox["messages"]) == 1
            and all(
                jobs.get(kind) == "succeeded" for kind in ("invoice", "confirmation")
            )
        ):
            require(pdf.startswith(b"%PDF-"), "Invoice download was not a PDF.")
            return pdf
        time.sleep(1)
    raise RuntimeError("Invoice and email did not arrive within 45 seconds.")


def verify_fulfillment(api: LocalAPI, admin: dict[str, str], order_id: UUID) -> None:
    path = f"/v1/admin/orders/{order_id}/fulfill"
    fulfilled = json.loads(api.expect("POST", path, headers=admin))
    replay = json.loads(api.expect("POST", path, headers=admin))
    require(
        fulfilled == replay and fulfilled["status"] == "fulfilled",
        "Fulfillment replay failed.",
    )


def order_snapshot(
    engine: Engine, order_id: UUID, product_id: UUID, event_id: UUID
) -> dict:
    with Session(engine) as session:
        order = session.get_one(Order, order_id)
        product = session.get_one(Product, product_id)
        event = session.get_one(PaymentEvent, event_id)
        invoice = session.get_one(Invoice, order_id)
        jobs = job_statuses(session, order_id)
        stock_movements = session.scalar(
            select(func.count())
            .select_from(InventoryMovement)
            .where(
                InventoryMovement.order_id == order_id,
                InventoryMovement.kind == "payment_confirmed",
            )
        )
        return {
            "order_status": order.status,
            "total_paise": order.total_paise,
            "on_hand": product.on_hand,
            "reserved": product.reserved,
            "payment_attempts_to_process": event.attempts,
            "paid_stock_movements": stock_movements,
            "invoice_key": invoice.storage_key,
            "jobs": jobs,
        }


def verify_restore(
    stack: Stack, snapshot: dict, order_id: UUID, product_id: UUID, event_id: UUID
) -> None:
    stack.compose(
        "exec",
        "-T",
        "postgres",
        "pg_dump",
        "-U",
        "orderly",
        "-d",
        "orderly",
        "-Fc",
        "-f",
        "/tmp/orderly-release.dump",
    )
    stack.compose(
        "exec", "-T", "postgres", "createdb", "-U", "orderly", "orderly_restore"
    )
    stack.compose(
        "exec",
        "-T",
        "postgres",
        "pg_restore",
        "-U",
        "orderly",
        "-d",
        "orderly_restore",
        "--exit-on-error",
        "/tmp/orderly-release.dump",
    )
    with stack.database("orderly_restore") as restored_db:
        restored = order_snapshot(restored_db, order_id, product_id, event_id)
    require(restored == snapshot, "The restored order state differs from the original.")


def run_demo(stack: Stack, directory: Path) -> dict:
    print("Building the local release image.", flush=True)
    stack.compose("config", "--quiet")
    stack.compose("build", "api-observed", timeout=600)
    stack.compose("up", "-d", "postgres")
    stack.env["POSTGRES_PORT"] = str(stack.port("postgres", "5432"))
    with stack.database() as engine:
        wait_for_database(engine)
        stack.python("alembic", "upgrade", "head")
        stack.python("alembic", "check")
        stack.compose(
            "up",
            "-d",
            "--no-build",
            "api-observed",
            "jobs-worker",
            "jobs-dispatcher",
            timeout=300,
        )
        api = LocalAPI(stack.port("api-observed", "8000"))
        mailpit = LocalAPI(stack.port("mailpit", "8025"))
        wait_for_api(api)
        print(
            "Verifying checkout, payment replay, invoices, email, and fulfillment.",
            flush=True,
        )
        customer, admin, order_id, product_id = prepare_order(api, engine)
        event_id = pay_order(stack, api, customer, order_id)
        pdf = verify_delivery(api, mailpit, engine, customer, order_id)
        verify_fulfillment(api, admin, order_id)
        snapshot = order_snapshot(engine, order_id, product_id, event_id)
        require(
            (
                snapshot["on_hand"],
                snapshot["reserved"],
                snapshot["paid_stock_movements"],
            )
            == (3, 0, 1),
            "Inventory settlement was not applied once.",
        )
        require(
            snapshot["payment_attempts_to_process"] == 1,
            "Payment event ran more than once.",
        )
        require(
            snapshot["jobs"] == {"invoice": "succeeded", "confirmation": "succeeded"},
            "Delivery jobs did not complete.",
        )
        print(
            "Restoring the PostgreSQL backup into a separate demo database.", flush=True
        )
        verify_restore(stack, snapshot, order_id, product_id, event_id)

    (directory / "invoice.pdf").write_bytes(pdf)
    return {
        "order_id": str(order_id),
        "order_creation_reused": True,
        "checkout_session_reused": True,
        "webhook_deliveries": [202, 202],
        "mailpit_messages": 1,
        "catalog_cache_hit": True,
        "database_restore_verified": True,
        "invoice_pdf_bytes": len(pdf),
        **snapshot,
    }


def main() -> None:
    now = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    suffix = uuid4().hex[:8]
    directory = ROOT / ".orderly-data" / "release" / f"{now}-{suffix}"
    directory.mkdir(parents=True)
    stack = Stack(f"orderly-release-{suffix}", directory)
    try:
        results = run_demo(stack, directory)
    finally:
        print("Removing the disposable demo containers and volumes.", flush=True)
        stack.compose("down", "--volumes")

    (directory / "summary.json").write_text(
        json.dumps(results, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Release demo passed. Evidence saved to {directory}.")


if __name__ == "__main__":
    main()
