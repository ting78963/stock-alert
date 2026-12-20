"""Transport-independent, bounded Surface receipt retrieval.

A future private relay supplies fetch() and acknowledge(); the receiver does
not expose a server or request any market data. No network client here.
"""
from contextlib import closing

from money_flow_handoff_v1 import receive, validate
from money_flow_signal_archive_v1 import Archive
from money_flow_surface_storage_v1 import local_app, root_path


def pull_pending(root, fetch, acknowledge, *, limit=20):
    """Persist before ACK. A failed fetch, import or ACK stops the batch.

    fetch() returns exactly one pending envelope, or None for empty.
    acknowledge(ack) must return the same ACK only after durable relay
    acknowledgement. Relay must hold the item until the exact ACK succeeds.
    Callbacks must enforce private authenticated transport and bounded timeouts.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("pull limit must be 1..100")
    root = root_path(root)
    local_app(root)  # require initialized research DB before contacting relay
    handled = 0
    seen = set()
    with closing(Archive(root / "research.sqlite")) as archive:
        for _ in range(limit):
            envelope = fetch()
            if envelope is None:
                return {"status": "EMPTY", "acknowledged": handled}
            envelope = validate(envelope)
            identity = envelope["transfer_id"]
            if identity in seen:
                raise ValueError("relay repeated an acknowledged item")
            result = receive(archive, envelope)
            # Do not mark remote delivery on a failed local write. A lost
            # remote ACK response is retried; receive retains availability.
            response = acknowledge(dict(result))
            if response != result:
                raise ValueError("relay did not confirm exact acknowledgement")
            seen.add(identity)
            handled += 1
    return {"status": "LIMIT", "acknowledged": handled}
