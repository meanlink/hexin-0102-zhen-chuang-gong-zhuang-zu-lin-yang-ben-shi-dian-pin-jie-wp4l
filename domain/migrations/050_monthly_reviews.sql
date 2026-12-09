-- Versioned month-close replay summaries. One run per (review, as_of) clock;
-- later observation clocks create higher versions without rewriting history.
CREATE TABLE monthly_review_runs(
    review TEXT NOT NULL,
    month TEXT NOT NULL,
    as_of INTEGER NOT NULL,
    version INTEGER NOT NULL CHECK(version>0),
    digest TEXT NOT NULL,
    total_quotes INTEGER NOT NULL CHECK(total_quotes>=0),
    unclassified INTEGER NOT NULL CHECK(unclassified>=0),
    difference INTEGER NOT NULL,
    elapsed_ms REAL NOT NULL CHECK(elapsed_ms>=0),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(review,version)
) WITHOUT ROWID;

CREATE UNIQUE INDEX monthly_review_timepoint ON monthly_review_runs(review,as_of);

-- One traced destination per quote for each published summary version.
CREATE TABLE monthly_review_items(
    review TEXT NOT NULL,
    version INTEGER NOT NULL,
    quote TEXT NOT NULL REFERENCES quote_exposures(quote),
    rental TEXT NOT NULL REFERENCES rental_requests(rental),
    destination TEXT NOT NULL CHECK(destination IN (
        'on_time','late_return','no_return','canceled','other_quote_accepted',
        'not_adopted','pending_checkout','window_open','unclassified')),
    label INTEGER CHECK(label IN (0,1)),
    batch TEXT,
    detail TEXT NOT NULL,
    PRIMARY KEY(review,version,quote),
    FOREIGN KEY(review,version) REFERENCES monthly_review_runs(review,version)
) WITHOUT ROWID;

CREATE INDEX monthly_review_item_destination
    ON monthly_review_items(review,version,destination);
CREATE INDEX monthly_review_item_quote ON monthly_review_items(quote);
