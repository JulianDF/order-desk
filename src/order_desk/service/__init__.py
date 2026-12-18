"""Use cases: ingest, draft, clerk actions, handoff, confirmation and ERP sync.

Each use case is a function taking `Deps` first and opening its own database session.
Rules are never re-implemented here; they are called from `order_desk.rules`.
"""
