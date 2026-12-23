"""订单错误协议。只有明确未下发的暂时性错误允许用原请求重试。"""

from typing import Any

from fastapi import HTTPException

_RETRYABLE = {"NO_AVAILABLE_VEHICLE", "VEHICLE_OFFLINE", "ROUTE_QUERY_FAILED", "KERNEL_UNAVAILABLE"}
_STATE_CODES = {
    "FINISHED": "ORDER_ALREADY_FINISHED",
    "WITHDRAWN": "ORDER_WITHDRAWN",
    "FAILED": "ORDER_FAILED",
    "UNROUTABLE": "ORDER_FAILED",
    "WITHDRAWING": "ORDER_WITHDRAWING",
    "RECONCILING": "ORDER_RESULT_UNKNOWN",
}


def order_fields(code: str, order: str | None, state: str | None = None) -> dict[str, Any]:
    if code == "DISPATCH_GUARD_UNAVAILABLE":
        # Existing ERP clients recognize this as a definite pre-submission rejection.
        return {**order_fields("KERNEL_UNAVAILABLE", order), "reason": code}
    return {"code": code, "order": order, "state": state, "retryable": code in _RETRYABLE}


def state_fields(order: str, state: str) -> dict[str, Any]:
    # 未取得内核回执时，不能把旧账本中的 CREATED 等开放状态当作已确认。
    if state not in _STATE_CODES:
        state = "RECONCILING"
    return order_fields(_STATE_CODES[state], order, state)


class OrderError(HTTPException):
    def __init__(self, status: int, detail: str, fields: dict[str, Any]) -> None:
        super().__init__(
            status_code=status,
            detail=detail,
            headers={"X-Order-State": fields["state"]} if fields["state"] else None,
        )
        self.fields = fields
