"""Routines (#304): stored prompts the worker runs as read-only chat turns on a schedule.

``schedule`` validates a schedule and computes its planned times, ``service`` validates what the
owner stores, and ``worker`` plans the due runs and executes them in a lane of its own, apart from
the mail jobs. A routine turn goes through the ordinary turn path (``resolve_context`` and
``run_turn_events``) with a context marked by the run, which is what keeps it from executing
anything: see ``docs/agents/chat.md``.
"""
