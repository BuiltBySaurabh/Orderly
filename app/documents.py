import smtplib
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID
from xml.sax.saxutils import escape

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import JobSettings
from app.db import SessionDep, get_engine
from app.models import Invoice, Order, OutboxJob, User
from app.orders import Customer
from app.outbox import Work

router = APIRouter(prefix="/v1/orders", tags=["invoices"])


def format_inr(paise: int) -> str:
    rupees, remainder = divmod(paise, 100)
    return f"INR {rupees}.{remainder:02d}"


def invoice_name(order_id: UUID) -> str:
    return f"{order_id}.pdf"


def render_invoice(order: Order) -> bytes:
    output = BytesIO()
    styles = getSampleStyleSheet()
    story = [
        Paragraph("Orderly invoice", styles["Title"]),
        Paragraph(f"Order {order.id}", styles["Normal"]),
        Paragraph(f"Payment confirmed {order.paid_at:%Y-%m-%d} UTC", styles["Normal"]),
        Spacer(1, 18),
    ]
    rows = [["SKU", "Product", "Qty", "Unit price", "Line total"]]
    for item in order.items:
        rows.append(
            [
                Paragraph(escape(item.sku), styles["Normal"]),
                Paragraph(escape(item.name), styles["Normal"]),
                str(item.quantity),
                format_inr(item.unit_price_paise),
                format_inr(item.unit_price_paise * item.quantity),
            ]
        )
    table = Table(rows, colWidths=[73, 131, 35, 86, 90], repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ]
        )
    )
    story.extend([table, Spacer(1, 18)])
    story.append(
        Paragraph(f"Total paid: {format_inr(order.total_paise)}", styles["Heading2"])
    )
    SimpleDocTemplate(output, title="Orderly invoice").build(story)
    return output.getvalue()


def write_invoice(order: Order, directory: Path) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    key = invoice_name(order.id)
    target = directory / key
    with NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as temp:
        temporary_path = Path(temp.name)
    try:
        temporary_path.write_bytes(render_invoice(order))
        temporary_path.replace(target)
    finally:
        temporary_path.unlink(missing_ok=True)
    return key


def send_confirmation(order: Order, recipient: str, settings: JobSettings) -> None:
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = recipient
    message["Subject"] = f"Orderly payment confirmation for {order.id}"
    message["Message-ID"] = f"<orderly-confirmation-{order.id}@orderly.example>"
    message.set_content(
        f"Payment of {format_inr(order.total_paise)} was confirmed.\n"
        f"Order: {order.id}\n"
        "Your invoice will be available from your Orderly account.\n"
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=5) as smtp:
        smtp.send_message(message)


def perform_job(work: Work, settings: JobSettings) -> str | None:
    with Session(get_engine()) as session:
        order = session.scalar(
            select(Order)
            .where(Order.id == work.order_id, Order.status.in_(("paid", "fulfilled")))
            .options(selectinload(Order.items))
        )
        if order is None or order.paid_at is None:
            raise LookupError("Paid order could not be loaded.")
        recipient = session.scalar(
            select(User.email).where(User.id == order.customer_id)
        )
        if recipient is None:
            raise LookupError("Confirmation recipient could not be loaded.")

    if work.kind == "invoice":
        return write_invoice(order, settings.invoice_directory)
    if work.kind == "confirmation":
        send_confirmation(order, recipient, settings)
        return None
    raise ValueError("Unrecognized job type.")


@router.get(
    "/{order_id}/invoice",
    response_model=None,
    responses={
        200: {"content": {"application/pdf": {}}, "description": "Order invoice PDF."},
        202: {"description": "Invoice is being generated."},
    },
)
def download_invoice(
    order_id: UUID, session: SessionDep, customer: Customer
) -> Response:
    order = session.scalar(
        select(Order).where(Order.id == order_id, Order.customer_id == customer.id)
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    if order.status not in {"paid", "fulfilled"}:
        raise HTTPException(status_code=409, detail="Invoice requires a paid order.")

    private_headers = {"Cache-Control": "private, no-store"}
    invoice = session.get(Invoice, order_id)
    if invoice is None:
        job = session.scalar(
            select(OutboxJob).where(
                OutboxJob.order_id == order_id, OutboxJob.kind == "invoice"
            )
        )
        if job is None or job.status == "failed":
            raise HTTPException(
                status_code=503, detail="Invoice generation needs attention."
            )
        return JSONResponse(
            status_code=202,
            content={"status": "pending"},
            headers={**private_headers, "Retry-After": "2"},
        )

    key = invoice_name(order_id)
    file_path = JobSettings().invoice_directory / key
    if invoice.storage_key != key or not file_path.is_file():
        raise HTTPException(status_code=503, detail="Invoice file is unavailable.")
    return FileResponse(
        file_path, media_type="application/pdf", filename=key, headers=private_headers
    )
