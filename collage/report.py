"""Optional progress listener. Every call is a no-op unless one is attached.

The pipeline runs standalone: ``python pipeline.py <case>`` attaches nothing and
behaves exactly as before. A host process (service, benchmark harness, GUI) may
attach a callable with ``attach()`` to observe what the run is doing.

Events
------
``log``        stage, message          One log line the pipeline emitted.
``stage_done`` stage, ok, seconds      A timed stage finished.
``artifact``   files, stage, meta      Some outputs are ready and can be consumed
                                       before the run ends (two-phase delivery).

Only ``artifact`` listeners may raise: a host that already stopped accepting
outputs has nothing to gain from the run continuing. Exceptions from every other
event are swallowed, because observing must never break the pipeline itself.

Per-task isolation (a server running several cases in one process) is the host's
concern: attach/detach around your own entry point and keep your own context.
"""

from __future__ import annotations

#: The attached listener, or None.
_listener = None

#: Events whose listener may not break the run.
_SWALLOWED = ("log", "stage_done")


def attach(listener=None):
    """Install a listener (``callable(event, **payload)``), or clear it with None."""
    global _listener
    _listener = listener


def attached() -> bool:
    return _listener is not None


def emit(event, **payload):
    """Send one event. No-op when nothing is attached."""
    listener = _listener
    if listener is None:
        return
    if event in _SWALLOWED:
        try:
            listener(event, **payload)
        except Exception:  # noqa: BLE001 - observing must never break the run
            pass
        return
    listener(event, **payload)