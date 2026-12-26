# API guide

Start the API with the [local development guide](local-development.md) and
open [Swagger UI](http://127.0.0.1:8000/docs). Use synthetic accounts and
products for the walkthrough.

## Access

| Access | Routes |
| --- | --- |
| Public | `GET /v1/products`, `GET /v1/products/{product_id}` |
| Account | `POST /v1/auth/register`, `POST /v1/auth/login`, `GET /v1/auth/me` |
| Customer | `POST /v1/orders`, `GET /v1/orders`, `GET /v1/orders/{order_id}`, `POST /v1/orders/{order_id}/checkout`, `POST /v1/orders/{order_id}/cancel`, `GET /v1/orders/{order_id}/invoice` |
| Administrator | `POST /v1/admin/products`, `PATCH /v1/admin/products/{product_id}`, `POST /v1/admin/products/{product_id}/stock-adjustments`, `GET /v1/admin/orders`, `GET /v1/admin/orders/{order_id}`, `POST /v1/admin/orders/{order_id}/fulfill` |
| Payment simulator | `POST /v1/webhooks/simulator` accepts signed events from the local simulator. |

## Try an order

1. Run `python -m app.bootstrap_admin admin@example.com` and choose a local
   password of at least 15 characters. Log in through `POST /v1/auth/login`.
   Copy the response's access token into the Swagger **Authorize** dialog.
2. Create a product with `sku`, `name`, and `price_paise` through the admin
   endpoint. A price of `19950` is ₹199.50. Add stock through the
   stock-adjustments endpoint with a `delta`, `reason`, and a UUID in the
   `Idempotency-Key` header.
3. Register a separate customer and authorize Swagger with the customer's
   token. Call `POST /v1/orders` with one or more entries in `items`. Each
   entry has a `product_id` and a `quantity`. Supply a new UUID in
   `Idempotency-Key`. For a retry of the same request, reuse that key.
4. Open checkout for the new order. In PowerShell, set `$orderId` to its ID
   and run the simulator and payment processor.

```powershell
python -m app.simulate_payment $orderId
python -m app.process_payments
```

If the [jobs stack](local-development.md#background-jobs) is running, check the
invoice endpoint and Mailpit for the customer's confirmation. Sign in as the
administrator to fulfill the paid order.

## Responses to expect

- **401** for missing or invalid credentials and **403** when the active role cannot use an endpoint.
- **404** when a customer requests an order they cannot access.
- **409** for unavailable stock, an invalid order transition, or an idempotency key reused with changed input.
- **202** for an accepted simulator event or an invoice still being generated.
