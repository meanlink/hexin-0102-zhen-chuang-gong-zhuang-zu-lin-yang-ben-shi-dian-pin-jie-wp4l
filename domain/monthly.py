"""Compatibility entry point for the monthly quotation replay.

The implementation lives in :mod:`domain.monthly_review`; this module keeps
the short ``domain.monthly`` import path working for callers and tests.
"""
from domain.monthly_review import (  # noqa: F401
    DESTINATIONS,
    build_plan,
    compute_plan,
    list_versions,
    load_summary,
    open_summary,
    publish_summary,
    read_latest,
    replay,
    resolve_request,
    run,
    run_replay,
    review_month,
    review_monthly,
    replay_month,
    monthly_replay,
    monthly_review_run,
    execute_monthly_review,
    replay_monthly_review,
    review_versions,
)

monthly_review = replay
replay_monthly = replay
review = replay
run_monthly = replay
