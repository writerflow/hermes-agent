"""Verify the host's retained marker receipt and prefix."""

from .dispatcher_cut import bound_identity, clean_status, prepare
from .marker_cut import live_cut, valid_marker


def _marker_events(events):
    return type(events) is dict and all(
        type(label) is str and type(group) is dict and group.keys() == {"fork", "exec"}
        and all(type(key) is list and len(key) == 3 and all(type(part) is int for part in key)
                for key in group.values())
        for label, group in events.items()
    )


def verify_marker_receipt(raw, facts, request, recorder, receipt, *, declared_labels, received_at,
                          receive_deadline, before, after, daemon):
    """Compare independently retained bytes and same-boot guest monotonic observations."""
    if (type(request) is not dict or type(receipt) is not dict
            or type(received_at) is not int or type(receive_deadline) is not int
            or not received_at < receive_deadline
            or type(receipt.get("byte_count")) is not int or not _marker_events(receipt.get("events"))):
        return False
    if (type(declared_labels) is not tuple or not declared_labels
            or not all(type(label) is str and label for label in declared_labels)
            or len(set(declared_labels)) != len(declared_labels)
            or type(facts) is not tuple or not all(valid_marker(fact) for fact in facts)
            or tuple(fact.label for fact in facts) != declared_labels):
        return False
    boot = request.get("boot")
    if (not bound_identity(receipt.get("recorder"), boot) or not bound_identity(daemon, boot)
            or not clean_status(before, daemon) or not clean_status(after, daemon)):
        return False
    sealed_at = receipt.get("sealed_at")
    if type(sealed_at) is not int or not before["observed_at"] < sealed_at <= received_at < after["observed_at"]:
        return False
    return prepare(raw, facts, request, recorder, sealed_at, select_cut=live_cut) == (raw, receipt)
