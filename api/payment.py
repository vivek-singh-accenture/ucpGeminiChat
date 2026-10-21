import json

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from core.session import store
from transport import mcp_bridge

router = APIRouter()


class PaymentConfirmRequest(BaseModel):
    conversationId: str
    checkoutId: str


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.post("/payment/confirm")
async def confirm_payment(body: PaymentConfirmRequest):
    state = store.get(body.conversationId)
    if not state:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not state.mcp_endpoint:
        raise HTTPException(status_code=400, detail="No merchant connected")

    async def event_stream():
        try:
            result = await mcp_bridge.call_tool(
                state.mcp_endpoint,
                "complete_checkout",
                {"id": body.checkoutId},
            )

            # Support both spec (flat) and ucpAdaptor (nested under "checkout"/"order" keys).
            nested_checkout = result.get("checkout", {})
            nested_order = result.get("order", {})

            # Status: nested first (ucpAdaptor), then top-level (spec)
            status = nested_checkout.get("status") or result.get("status")
            if status == "completed":
                state.checkout_status = "completed"

            # Extract order ID
            order_id = (
                nested_order.get("id")
                or result.get("order_id")
                or nested_checkout.get("order_id")
                or nested_checkout.get("orderId")
                or "N/A"
            )

            def _find_total(totals):
                if isinstance(totals, list):
                    return next((t for t in totals if t.get("type") == "total"), {})
                if isinstance(totals, dict):
                    return totals.get("total") or {}
                return {}

            # Try spec top-level totals, then nested order/checkout totals
            total_obj = (
                _find_total(result.get("totals", []))
                or _find_total(nested_order.get("totals", []))
                or _find_total(nested_checkout.get("totals", []))
            )
            total_amount = total_obj.get("amount") or state.checkout_total_minor or 0
            total_currency = (
                result.get("currency")
                or nested_order.get("currency")
                or nested_checkout.get("currency")
                or state.checkout_currency
                or "USD"
            )

            # Use the resolved nested objects for downstream normalization
            checkout = nested_checkout
            order = nested_order

            if status == "completed":
                total_display = f"${total_amount / 100:.2f} {total_currency}"
                state.history.append({
                    "role": "model",
                    "parts": [{"text": f"Your order has been placed! Order ID: {order_id}. Total: {total_display}. Thank you for shopping!"}],
                })

            # Emit normalized payload the frontend can reliably read
            normalized = {
                **result,
                "checkout": {
                    **checkout,
                    "status": status,
                    "orderId": order_id,
                    "total": {"amount": total_amount, "currency": total_currency},
                },
                "order": {
                    **order,
                    "id": order_id,
                },
            }
            yield _sse("order_confirmed", normalized)
        except Exception as exc:
            yield _sse("order_confirmed", {"error": str(exc)})

        yield _sse("done", {})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
