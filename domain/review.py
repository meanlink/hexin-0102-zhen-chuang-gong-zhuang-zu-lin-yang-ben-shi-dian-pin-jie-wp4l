"""Compatibility entry point for the monthly sample review replay.

The implementation lives in :mod:`domain.monthly_review`; this module keeps
the short ``domain.review`` import path working for callers and tests.
"""
from domain.monthly_review import (  # noqa: F401
    DESTINATIONS,
    atomic_write_json,
    batch_check,
    build_plan,
    classify_quote,
    compute_plan,
    list_versions,
    load_latest,
    load_summary,
    open_summary,
    publish_summary,
    read_json_document,
    read_latest,
    replay,
    resolve_request,
    review_directory,
    review_root,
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

review = replay
replay_review = replay
monthly_review_replay = replay
run_monthly_review = replay
