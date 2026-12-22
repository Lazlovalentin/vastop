"""The label that marks a Vast.ai rental as created by one VastInstance.

``vastop/<name>/<uid>/<operation>``: the UID says which object owns the
rental, the operation id says which create call made it. The name is only
there for people reading the Vast.ai console and is never matched on, so a
rental with a similar name is not ours.
"""

from __future__ import annotations

PREFIX = "vastop"
MAX_NAME = 40


def rental_label(name: str, uid: str, operation_id: str) -> str:
    return f"{PREFIX}/{name[:MAX_NAME]}/{uid}/{operation_id}"


def owner_uid(label: object) -> str | None:
    """UID of the VastInstance that created the rental, None for a foreign label."""
    if not isinstance(label, str):
        return None
    parts = label.split("/")
    if len(parts) != 4 or parts[0] != PREFIX or not parts[2] or not parts[3]:
        return None
    return parts[2]


def operation_id(label: object) -> str | None:
    """The create call that made the rental, None for a foreign label."""
    return str(label).split("/")[3] if owner_uid(label) else None
