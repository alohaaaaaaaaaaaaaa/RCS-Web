"""Evidence used to distinguish queued cancellations from execution failures."""

from typing import Any

QUEUED = ("RAW", "ACTIVE", "DISPATCHABLE")
_PROGRESS_EVENTS = {"tcs:history:orderAssignedToVehicle", "tcs:history:orderFinishedDriveOrder"}


def has_execution_history(order: dict[str, Any]) -> bool:
    history = order.get("history")
    entries = history.get("entries") if isinstance(history, dict) else None
    return isinstance(entries, list) and any(
        isinstance(e, dict) and e.get("eventCode") in _PROGRESS_EVENTS for e in entries
    )


def unassigned(order: dict[str, Any]) -> bool:
    return not order.get("processingVehicle") and not has_execution_history(order)


def queued_failure(order: dict[str, Any], receipt: dict[str, Any]) -> bool:
    """Only a final read of the same, never-assigned kernel order can confirm the receipt."""
    if order.get("state") != "FAILED" or not unassigned(order):
        return False
    if receipt.get("kernel_state") not in QUEUED:
        return False
    created = receipt.get("creation_time")
    if not created or created != order.get("creationTime"):
        return False
    history = order.get("history")
    entries = history.get("entries") if isinstance(history, dict) else None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return False
    events = {e.get("eventCode") for e in entries}
    return {"tcs:history:orderCreated", "tcs:history:orderReachedFinalState"} <= events
