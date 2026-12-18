"""Pausing and resuming a channel or the ERP, as in the Connections dialog.

A paused ERP is not called at all. A paused channel sends nothing; its webhook still
accepts and queues incoming messages, so no customer order is lost while it is paused.
"""

from order_desk.service.deps import Blocked, Deps, NotFound
from order_desk.store import repo


def set_paused(deps: Deps, name: str, paused: bool) -> None:
    if name not in repo.CONNECTION_NAMES:
        raise NotFound(f"Unknown connection {name}")
    if name != "erp" and name not in deps.channels:
        raise Blocked(f"{deps.channel_labels.get(name, name)} is not configured.")
    with deps.session() as session:
        row = repo.connection(session, name)
        if row.paused != paused:
            row.paused = paused
            label = "ERP" if name == "erp" else deps.channel_labels.get(name, name)
            repo.add_event(
                session, deps.clock(), f"{label} {'paused' if paused else 'reconnected'}"
            )
        session.commit()
