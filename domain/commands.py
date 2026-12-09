"""Expose sample operational, replay and lineage commands to CLI and HTTP."""
from domain import events, exports, features, labeler, monthly_review, rentals, windows

VIEW = ("viewer","operator","admin")
OPERATE = ("operator","admin")
CONTROL = ("admin",)

OPERATIONS = {
    "instrument-request":(rentals.create_request,OPERATE),
    "record-quote-exposure":(rentals.expose,OPERATE),
    "cancel-rental-request":(rentals.cancel_request,OPERATE),
    "quote-history":(rentals.quote_history,VIEW),
    "activate-feature-contract":(features.activate,CONTROL),
    "append-feature-point":(features.add_point,OPERATE),
    "quote-features":(features.quote_features,VIEW),
    "feature-contract-history":(features.profile_history,VIEW),
    "append-equipment-event":(events.append,OPERATE),
    "equipment-timeline":(events.exposure_timeline,OPERATE),
    "review-late-arrivals":(events.review_lane,OPERATE),
    "replay-monthly-review":(monthly_review.replay,OPERATE),
    "monthly-review-replay":(monthly_review.replay,OPERATE),
    "replay-monthly-batches":(monthly_review.replay,OPERATE),
    "replay-monthly-exports":(monthly_review.replay,OPERATE),
    "monthly-export-replay":(monthly_review.replay,OPERATE),
    "monthly-review":(monthly_review.replay,OPERATE),
    "review-monthly":(monthly_review.replay,OPERATE),
    "monthly-review-summary":(monthly_review.open_summary,VIEW),
    "monthly-review-versions":(monthly_review.list_versions,VIEW),
    "advance-watermark":(windows.advance,CONTROL),
    "watermark-book":(windows.visible_boundaries,VIEW),
    "quote-training-label":(labeler.inspect,VIEW),
    "preview-sample-export":(exports.preview,OPERATE),
    "freeze-training-export":(exports.freeze,CONTROL),
    "download-training-export":(exports.download,OPERATE),
    "download-training-matrix":(exports.training_matrix,OPERATE),
    "compare-training-exports":(exports.difference,OPERATE),
    "sample-correction-queue":(exports.corrections,OPERATE),
}

NO_REPLAY = frozenset({
    "quote-history","quote-features","feature-contract-history","equipment-timeline","review-late-arrivals","watermark-book","quote-training-label",
    "preview-sample-export","download-training-export","download-training-matrix","compare-training-exports","sample-correction-queue",
    "monthly-review-summary","monthly-review-versions",
})

worker_once = exports.detect_drift
