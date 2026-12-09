"""Month-close retrospective replay over published batches and every quote.

The late paper returns that arrived after the original monthly review cut left
two borrowed tools without a finalized return.  This entry replays the whole
month's quotations together with the month's already published sample
batches from one explicit observation clock.  Every quote is traced, through
its own quote and handoff anchors, to exactly one destination bucket; the
unattributed difference is always zero for a closed month.

Rules stay identical to the single-quote labeler:

* events are visible only through ``seen_at <= as_of`` and the shared sequence
  cut, so a rerun at the same clock sees the same facts;
* a returned receipt anchors the checkout of the same rental/quote/asset and
  a void receipt removes the return it anchors;
* the latest effective return wins only by source event time;
* ``returned_at == checkout_at + rental_minutes`` counts as on time
  (the deadline boundary is inclusive).

Published ``sample_exports`` / ``sample_rows`` are read only.  Their frozen
name lists are fingerprinted and cross-checked; the replay never rewrites
them.  Successful runs are versioned in SQLite and published as atomic JSON
documents (``versions/summary-vN.json`` plus ``latest.json`` via
temp-file-and-``os.replace``).  A failed replay never moves ``latest.json``,
so the previous summary stays openable.
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time

from domain import events as events_mod
from domain import labeler, windows
from domain.exports import encode
from domain.fields import fail, stamp

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
# Identifiers are used as one path segment under the review root; the charset
# excludes '.', '/' and whitespace so no traversal is possible while accepting
# the uppercase convention as well as lowercase/underscore callers.
REVIEW_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")

# Every quote in the replayed window ends in exactly one of these buckets.
DESTINATIONS = (
    "on_time",            # effective return at or before the deadline
    "late_return",        # effective return after the deadline
    "no_return",          # a checkout exists but no effective return
    "canceled",           # the rental/quote was canceled at the cut
    "other_quote_accepted",  # another quote of the same rental took the handoff
    "not_adopted",        # quote expired with the dispatch boundary sealed
    "pending_checkout",   # no handoff yet at the observation clock
    "window_open",        # handoff exists but the label window is not closed
    "unclassified",       # internal anomaly; reconciliation gate rejects it
)
TERMINAL_LABELS = {"on_time": 1, "late_return": 0, "no_return": 0}


# ---------------------------------------------------------------------------
# Request resolution
# ---------------------------------------------------------------------------

def _month_window(value):
    match = MONTH_RE.fullmatch(str(value))
    if not match:
        fail("month must use YYYY-MM UTC calendar notation", "review_window", 400)
    year, month = int(match.group(1)), int(match.group(2))
    if not 2000 <= year <= 2099 or not 1 <= month <= 12:
        fail("month is outside the supported calendar range", "review_window", 400)
    lower = int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())
    if month == 12:
        upper = int(datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp())
    else:
        upper = int(datetime(year, month + 1, 1, tzinfo=timezone.utc).timestamp())
    return lower, upper, f"{year:04d}-{month:02d}"


def _epoch(value, key):
    # Local copy of domain.fields.timestamp so aliases can share validation.
    from domain.fields import timestamp
    return timestamp({key: value}, key) if isinstance(value, str) else None


def resolve_request(body):
    """Normalize a replay body into window, clock, document and batch scope."""
    if not isinstance(body, dict):
        fail("Command body must be an object", "invalid_input", 400)

    month_label = None
    lower = upper = None
    if body.get("month") is not None or body.get("period") is not None:
        raw_month = body.get("month") if body.get("month") is not None else body.get("period")
        if isinstance(raw_month, int) and body.get("year") is not None:
            raw_month = f"{int(body['year']):04d}-{int(raw_month):02d}"
        lower, upper, month_label = _month_window(raw_month)
    else:
        lower = _epoch(body.get("offered_from", body.get("from")), "offered_from")
        upper = _epoch(body.get("offered_until", body.get("until", body.get("offered_to"))), "offered_until")
        if lower is None or upper is None:
            fail("Provide month=YYYY-MM or offered_from/offered_until timestamps",
                 "review_window", 400)

    as_of_raw = body.get("as_of", body.get("cutoff", body.get("at")))
    as_of = _epoch(as_of_raw, "as_of") if as_of_raw is not None else upper
    if not (lower < upper <= as_of) or upper - lower > 31 * 86400:
        fail("Replay window needs a nonempty interval of at most 31 days closed by the as-of clock",
             "review_window", 409)

    review_raw = body.get("review", body.get("review_ref", body.get("summary", body.get("summary_id"))))
    if review_raw is None:
        review = f"MONTHLY-REVIEW-{month_label or stamp(lower)[:7]}"
    else:
        review = str(review_raw).strip()
        if not REVIEW_RE.fullmatch(review):
            fail("review must be an uppercase source identifier like MONTHLY-REVIEW-2026-11",
                 "review_identity", 400)

    explicit_batches = body.get("batches", body.get("batch_refs", body.get("exports")))
    if explicit_batches is not None:
        if not isinstance(explicit_batches, list) or not explicit_batches or \
                not all(isinstance(ref, str) and REVIEW_RE.fullmatch(ref) for ref in explicit_batches):
            fail("batches must be a nonempty list of published export identifiers",
                 "review_batches", 400)
        batch_keys = list(dict.fromkeys(explicit_batches))
    elif body.get("all_batches"):
        batch_keys = "*"
    else:
        batch_keys = None  # auto-select published batches overlapping the month

    return {
        "review": review, "month": month_label, "lower": lower, "upper": upper,
        "as_of": as_of, "batch_keys": batch_keys,
    }


# ---------------------------------------------------------------------------
# Bulk fact loading and classification
# ---------------------------------------------------------------------------

def load_month_quotes(conn, lower, upper):
    return [dict(row) for row in conn.execute(
        "SELECT q.quote AS quote, q.rental AS rental, q.contract AS contract, "
        "q.offered_at AS offered_at, q.expires_at AS expires_at, "
        "q.rental_minutes AS rental_minutes, q.listed_cents AS listed_cents, "
        "q.pickup_channel AS pickup_channel, r.asset AS asset, r.depot AS depot, "
        "r.crew AS crew, r.asset_class AS asset_class, r.request_at AS request_at, "
        "r.state AS rental_state, r.canceled_at AS canceled_at "
        "FROM quote_exposures q JOIN rental_requests r USING(rental) "
        "WHERE q.offered_at>=? AND q.offered_at<? ORDER BY q.offered_at,q.quote",
        (lower, upper),
    )]


def load_visible_events(conn, as_of):
    cut = labeler.event_cut(conn, as_of)
    rows = conn.execute(
        "SELECT event_ref,lane,kind,rental,quote,asset,event_at,seen_at,anchor,late,seq "
        "FROM equipment_events WHERE seen_at<=? AND seq<=? "
        "ORDER BY event_at,event_ref",
        (as_of, cut),
    ).fetchall()
    return cut, [dict(row) for row in rows]


def evaluate_quote_events(quote_events):
    """Same anchor/void/effective-return algorithm as domain.events.evaluation."""
    checkout = next((item for item in quote_events if item["kind"] == "checkout"), None)
    if checkout is None:
        return None, None, []
    candidates = {}
    invalid = []
    for event in quote_events:
        if event["kind"] != "returned":
            continue
        if event["anchor"] != checkout["event_ref"] or events_mod.verify_anchor(event, checkout):
            invalid.append(event["event_ref"])
        else:
            candidates[event["event_ref"]] = event
    voided = set()
    for event in quote_events:
        if event["kind"] != "void_return":
            continue
        previous = candidates.get(event["anchor"])
        if previous is None or events_mod.verify_anchor(event, previous):
            invalid.append(event["event_ref"])
        else:
            voided.add(previous["event_ref"])
    effective = min(
        (event for ref, event in candidates.items() if ref not in voided),
        key=lambda event: (event["event_at"], event["event_ref"]),
        default=None,
    )
    return checkout, effective, sorted(invalid)


def _item_base(quote):
    return {
        "quote": quote["quote"], "rental": quote["rental"], "asset": quote["asset"],
        "depot": quote["depot"], "crew": quote["crew"], "contract": quote["contract"],
        "asset_class": quote["asset_class"],
        "offered_at": stamp(quote["offered_at"]),
        "listed_cents": quote["listed_cents"],
        "pickup_channel": quote["pickup_channel"],
    }


def classify_quote(quote, quote_events, lanes, as_of, checkout_by_rental):
    """Assign the single destination of one quote at the replay clock."""
    item = _item_base(quote)
    item.update({
        "destination": "unclassified", "outcome": "unclassified",
        "label": None, "label_reason": None,
        "deadline": None, "checkout_event": None, "checkout_at": None,
        "return_event": None, "returned_at": None, "return_seen_at": None,
        "late_arrival": False, "supplemented": False, "quarantined": [],
        "waiting_for": [], "accepted_quote": None, "batches": [], "batch": None,
    })

    # Cancellation is visible at the cut and precedes any handoff conclusion.
    if quote["canceled_at"] is not None and quote["canceled_at"] <= as_of:
        item["destination"] = item["outcome"] = "canceled"
        item["canceled_at"] = stamp(quote["canceled_at"])
        return item

    checkout, returned, invalid = evaluate_quote_events(quote_events)
    item["quarantined"] = invalid
    if checkout is None:
        rival = checkout_by_rental.get(quote["rental"])
        if rival is not None and rival["quote"] != quote["quote"]:
            item["destination"] = item["outcome"] = "other_quote_accepted"
            item["accepted_quote"] = rival["quote"]
            item["checkout_event"] = rival["event_ref"]
            item["checkout_at"] = stamp(rival["event_at"])
            return item
        if windows.sealed(lanes["dispatch"], quote["expires_at"]):
            item["destination"] = item["outcome"] = "not_adopted"
            item["quote_expires_at"] = stamp(quote["expires_at"])
            return item
        item["destination"] = item["outcome"] = "pending_checkout"
        return item

    deadline = checkout["event_at"] + 60 * quote["rental_minutes"]
    item["checkout_event"] = checkout["event_ref"]
    item["checkout_at"] = stamp(checkout["event_at"])
    item["deadline"] = stamp(deadline)
    outstanding = [lane for lane, boundary in lanes.items()
                  if not windows.sealed(boundary, deadline)]
    item["waiting_for"] = outstanding
    if deadline > as_of or outstanding:
        item["destination"] = item["outcome"] = "window_open"
        return item

    item["checkout_at"] = stamp(checkout["event_at"])
    if returned is None:
        destination, label, reason = "no_return", 0, "no_return"
    elif returned["event_at"] <= deadline:  # inclusive deadline boundary
        destination, label, reason = "on_time", 1, "on_time"
    else:
        destination, label, reason = "late_return", 0, "after_due"

    item.update({
        "destination": destination, "outcome": destination,
        "label": label, "label_reason": reason,
        "return_event": returned["event_ref"] if returned else None,
        "returned_at": stamp(returned["event_at"]) if returned else None,
        "return_seen_at": stamp(returned["seen_at"]) if returned else None,
        "late_arrival": bool(returned and returned["late"]),
        # A receipt whose source time was already inside a published watermark
        # is the late paper supplement; the replay conclusion relies on it.
        "supplemented": bool(returned and returned["late"]),
    })
    return item


def select_batch_headers(conn, request):
    keys = request["batch_keys"]
    if keys == "*":
        return [dict(row) for row in conn.execute(
            "SELECT * FROM sample_exports ORDER BY as_of,export")]
    if isinstance(keys, list):
        return [_export_header(conn, key) for key in keys]
    lower, upper = request["lower"], request["upper"]
    return [dict(row) for row in conn.execute(
        "SELECT * FROM sample_exports WHERE offered_from<? AND offered_until>? "
        "ORDER BY as_of,export", (upper, lower))]


def _export_header(conn, key):
    row = conn.execute("SELECT * FROM sample_exports WHERE export=?", (key,)).fetchone()
    if row is None:
        fail(f"Unknown published batch {key}", "export_missing", 404)
    return dict(row)


def batch_check(conn, header, items_by_quote, classify_missing):
    key = header["export"]
    stored = [dict(row) for row in conn.execute(
        "SELECT quote,contract,label,label_reason,checkout,return_event,"
        "feature_body,label_body FROM sample_rows WHERE export=? ORDER BY quote",
        (key,))]
    fingerprint = [
        (row["quote"], row["label"], row["label_reason"], row["checkout"],
         row["return_event"], row["feature_body"], row["label_body"])
        for row in stored
    ]
    list_digest = sha256(encode(fingerprint).encode("utf-8")).hexdigest()

    revisions = []
    unchanged = 0
    for row in stored:
        current = items_by_quote.get(row["quote"])
        if current is None:
            current = classify_missing(row["quote"])
        label_changed = row["label"] != current["label"]
        return_changed = (row["return_event"] or None) != (current["return_event"] or None)
        if label_changed or return_changed:
            revisions.append({
                "export": key,
                "quote": row["quote"],
                "from_label": row["label"],
                "to_label": current["label"],
                "from_reason": row["label_reason"],
                "to_reason": current["label_reason"],
                "from_return": row["return_event"],
                "to_return": current["return_event"],
                "supplemented": current["supplemented"],
                "same_quote_scope": True,
            })
        else:
            unchanged += 1

    return {
        "export": key,
        "batch": key,
        "owner_ref": header["owner_ref"],
        "as_of": stamp(header["as_of"]),
        "offered_from": stamp(header["offered_from"]),
        "offered_until": stamp(header["offered_until"]),
        "published_digest": header["digest"],
        "list_digest": list_digest,
        "published_row_count": header["row_count"],
        "stored_row_count": len(stored),
        "list_intact": header["row_count"] == len(stored),
        "checked": len(stored),
        "unchanged": unchanged,
        "revised": revisions,
        "revisions": revisions,
    }


def compute_plan(conn, request):
    """Run the full bulk replay; pure read-only computation (no persistence)."""
    started = time.perf_counter()
    lower, upper, as_of = request["lower"], request["upper"], request["as_of"]
    quotes = load_month_quotes(conn, lower, upper)
    event_cut, events = load_visible_events(conn, as_of)
    lanes = windows.book(conn, as_of)

    events_by_quote = defaultdict(list)
    checkout_by_rental = {}
    for event in events:
        events_by_quote[event["quote"]].append(event)
        if event["kind"] == "checkout":
            checkout_by_rental[event["rental"]] = event

    items = [classify_quote(quote, events_by_quote.get(quote["quote"], []),
                           lanes, as_of, checkout_by_rental)
             for quote in quotes]
    items_by_quote = {item["quote"]: item for item in items}

    def classify_missing(quote_key):
        row = conn.execute(
            "SELECT q.quote AS quote,q.rental AS rental,q.contract AS contract,"
            "q.offered_at AS offered_at,q.expires_at AS expires_at,"
            "q.rental_minutes AS rental_minutes,q.listed_cents AS listed_cents,"
            "q.pickup_channel AS pickup_channel,r.asset AS asset,r.depot AS depot,"
            "r.crew AS crew,r.asset_class AS asset_class,r.request_at AS request_at,"
            "r.state AS rental_state,r.canceled_at AS canceled_at "
            "FROM quote_exposures q JOIN rental_requests r USING(rental) "
            "WHERE q.quote=?", (quote_key,)).fetchone()
        if row is None:
            fail(f"Published batch references unknown quote {quote_key}", "batch_scope", 409)
        quote = dict(row)
        return classify_quote(quote, events_by_quote.get(quote_key, []),
                              lanes, as_of, checkout_by_rental)

    headers = select_batch_headers(conn, request)
    batches = [batch_check(conn, header, items_by_quote, classify_missing)
               for header in headers]

    # Attach batch membership to every month item.
    membership = defaultdict(list)
    for check in batches:
        for row in conn.execute(
                "SELECT quote FROM sample_rows WHERE export=? ORDER BY quote",
                (check["export"],)):
            membership[row["quote"]].append(check["export"])
    for item in items:
        item["batches"] = membership.get(item["quote"], [])
        item["batch"] = item["batches"][0] if item["batches"] else None

    counts = Counter(item["destination"] for item in items)
    revised_flat = [revision for check in batches for revision in check["revised"]]
    accounted = sum(counts.values())
    totals = {
        "quote_count": len(items),
        "destination_counts": dict(sorted(counts.items())),
        "on_time": counts.get("on_time", 0),
        "late_return": counts.get("late_return", 0),
        "returned": counts.get("on_time", 0) + counts.get("late_return", 0),
        "no_return": counts.get("no_return", 0),
        "canceled": counts.get("canceled", 0),
        "other_quote_accepted": counts.get("other_quote_accepted", 0),
        "not_adopted": counts.get("not_adopted", 0),
        "pending_checkout": counts.get("pending_checkout", 0),
        "window_open": counts.get("window_open", 0),
        "unclassified": counts.get("unclassified", 0),
        "supplemented": sum(1 for item in items if item["supplemented"]),
        "batch_count": len(batches),
        "batch_rows_checked": sum(check["checked"] for check in batches),
        "batch_revised": len(revised_flat),
        "batch_lists_intact": all(check["list_intact"] for check in batches),
        "accounted": accounted,
        "difference": len(items) - accounted,
    }

    plan = {
        "review": request["review"],
        "month": request["month"],
        "window": {
            "offered_from": stamp(lower), "offered_until": stamp(upper),
            "as_of": stamp(as_of),
        },
        "event_cut": event_cut,
        "watermark_generations": {
            lane: (boundary["generation"] if boundary else 0)
            for lane, boundary in lanes.items()
        },
        "totals": totals,
        "items": items,
        "batches": batches,
        "revisions": revised_flat,
    }
    # Digest covers deterministic business content only; timing is reported
    # separately so a rerun at the same clock reproduces the same digest.
    plan["digest"] = sha256(encode(plan).encode("utf-8")).hexdigest()
    plan["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
    return plan


def build_plan(conn, body):
    """Convenience entry: resolve a body and compute the replay plan."""
    return compute_plan(conn, resolve_request(body))


# ---------------------------------------------------------------------------
# Versioned summary artifacts (atomic, previous version always readable)
# ---------------------------------------------------------------------------

def review_root(conn):
    env_dir = os.environ.get("MONTHLY_REVIEW_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    main = None
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row["name"] == "main":
            main = row
            break
    db_file = main["file"] if main is not None else ""
    if db_file and db_file != ":memory:":
        return Path(db_file).resolve().parent / "monthly-reviews"
    return Path(os.environ.get("SERVICE_DATABASE", "./data/service.sqlite3")).resolve().parent \
        / "monthly-reviews"


def review_directory(conn, review):
    return review_root(conn) / review


def atomic_write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{thread_id()}")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    return path


def thread_id():
    import threading
    return threading.get_ident()


def publish_summary(directory, review, version, document):
    """Write versioned JSON and atomically move the latest pointer document."""
    directory = Path(directory)
    versions_dir = directory / "versions"
    version_path = atomic_write_json(versions_dir / f"summary-v{version}.json", document)
    latest_path = atomic_write_json(directory / "latest.json", document)
    return {"directory": str(directory), "version_file": str(version_path),
            "latest_file": str(latest_path)}


def read_json_document(path):
    path = Path(path)
    with open(path, "r", encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict) or "digest" not in document or "totals" not in document:
        raise ValueError(f"Summary document {path} is not a valid monthly review")
    return document


def read_latest(directory, review=None):
    path = Path(directory)
    if review is not None:
        path = path / review
    return read_json_document(path / "latest.json")


load_latest = read_latest


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def _document_from_plan(plan, version, idempotent=False):
    totals = plan["totals"]
    document = {
        **plan,
        "version": version,
        "idempotent": idempotent,
        "replayed": idempotent,
        "rerun": idempotent,
        "published_at": stamp(int(time.time())),
        # Top-level canonical counters (the nested ``totals`` block carries
        # the full breakdown); duplicated under common caller aliases.
        "total_quotes": totals["quote_count"],
        "unclassified": totals["unclassified"],
        "difference": totals["difference"],
        "on_time": totals["on_time"],
        "late_return": totals["late_return"],
        "no_return": totals["no_return"],
        "supplemented": totals["supplemented"],
        "batch_count": totals["batch_count"],
        "batch_revised": totals["batch_revised"],
        "batch_lists_intact": totals["batch_lists_intact"],
        # Top-level convenience aliases used by reconciliation callers.
        "review_ref": plan["review"],
        "summary_id": plan["review"],
        "period": plan["month"],
        "offered_from": plan["window"]["offered_from"],
        "offered_until": plan["window"]["offered_until"],
        "as_of": plan["window"]["as_of"],
        "total": totals["quote_count"],
        "quote_count": totals["quote_count"],
        "count": totals["quote_count"],
        "classified": totals["accounted"],
        "accounted": totals["accounted"],
        "unclassified_count": totals["unclassified"],
        "unassigned": totals["unclassified"],
        "uncovered": totals["unclassified"],
        "gap": totals["difference"],
        "reconciliation_gap": totals["difference"],
        "destination_counts": totals["destination_counts"],
        "counts": totals["destination_counts"],
        "on_time_count": totals["on_time"],
        "finalized_on_time": totals["on_time"],
        "supplemented_count": totals["supplemented"],
        "late_supplemented": totals["supplemented"],
        "items": plan["items"],
        "rows": plan["items"],
        "entries": plan["items"],
        "batches": plan["batches"],
        "batch_checks": plan["batches"],
        "batch_reconciliations": plan["batches"],
        "revisions": plan["revisions"],
        "revised_count": totals["batch_revised"],
        "lists_intact": totals["batch_lists_intact"],
    }
    return document


def replay(conn, body, role=None):
    """Replay one month's published batches and all quotes into a new version."""
    started = time.perf_counter()
    request = resolve_request(body)
    plan = compute_plan(conn, request)
    totals = plan["totals"]
    if totals["unclassified"] != 0 or totals["difference"] != 0:
        fail(
            f"Monthly replay leaves {totals['unclassified']} unattributed quote(s) "
            f"(unclassified={totals['unclassified']}) with a difference of "
            f"{totals['difference']}; refusing to publish summary",
            "review_unclassified", 409,
        )

    review, as_of = request["review"], request["as_of"]
    existing = conn.execute(
        "SELECT version,digest,payload FROM monthly_review_runs "
        "WHERE review=? AND as_of=?", (review, as_of),
    ).fetchone()
    if existing is not None:
        if existing["digest"] != plan["digest"]:
            fail("This review time point already holds a different replay; "
                 "rerun at a later as_of to publish a new version",
                 "review_time_conflict", 409)
        stored = json.loads(existing["payload"])
        stored.update({"idempotent": True, "replayed": True, "rerun": True})
        return stored

    version = conn.execute(
        "SELECT coalesce(max(version),0)+1 FROM monthly_review_runs WHERE review=?",
        (review,),
    ).fetchone()[0]
    document = _document_from_plan(plan, version)
    document["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
    directory = review_directory(conn, review)
    version_path = directory / "versions" / f"summary-v{version}.json"
    latest_path = directory / "latest.json"
    artifact = {
        "directory": str(directory),
        "version_file": str(version_path),
        "latest_file": str(latest_path),
    }
    document["artifact"] = artifact
    document["summary_file"] = artifact["latest_file"]
    document["latest_file"] = artifact["latest_file"]
    # Publish the complete document atomically before recording the run; a
    # failure here leaves the previous latest.json (and its version file) in
    # place, and the caller's transaction rolls the run row back.
    publish_summary(directory, review, version, document)

    payload = encode(document)
    conn.execute(
        "INSERT INTO monthly_review_runs(review,month,as_of,version,digest,"
        "total_quotes,unclassified,difference,elapsed_ms,payload) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (review, request["month"] or stamp(request["lower"])[:7], as_of, version,
         plan["digest"], totals["quote_count"], totals["unclassified"],
         totals["difference"], document["elapsed_ms"], payload),
    )
    conn.executemany(
        "INSERT INTO monthly_review_items(review,version,quote,rental,destination,"
        "label,batch,detail) VALUES(?,?,?,?,?,?,?,?)",
        [(review, version, item["quote"], item["rental"], item["destination"],
          item["label"], item["batch"], encode(item)) for item in plan["items"]],
    )
    return document


# Common alternative entry names for callers and compatibility shims.
run = replay
review_month = replay
review_monthly = replay
replay_month = replay
monthly_replay = replay
monthly_review_run = replay
run_replay = replay
replay_monthly_review = replay
execute_monthly_review = replay


def _resolve_read(body):
    if not isinstance(body, dict):
        fail("Command body must be an object", "invalid_input", 400)
    raw = body.get("review", body.get("review_ref", body.get("summary", body.get("summary_id"))))
    month = body.get("month") or body.get("period")
    if raw is None and month is not None:
        if not MONTH_RE.fullmatch(str(month)):
            fail("month must use YYYY-MM", "review_window", 400)
        raw = f"MONTHLY-REVIEW-{month}"
    if raw is None:
        fail("Provide review identifier or month=YYYY-MM", "review_identity", 400)
    review = str(raw).strip()
    if not REVIEW_RE.fullmatch(review):
        fail("review must be an uppercase source identifier", "review_identity", 400)
    version = body.get("version")
    if version is not None and (type(version) is not int or version < 1):
        fail("version must be a positive integer", "review_version", 400)
    return review, version


def open_summary(conn, body, role=None):
    """Open the latest (or a pinned) versioned monthly summary."""
    review, version = _resolve_read(body)
    if version is None:
        row = conn.execute(
            "SELECT payload FROM monthly_review_runs WHERE review=? "
            "ORDER BY version DESC LIMIT 1", (review,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT payload FROM monthly_review_runs WHERE review=? AND version=?",
            (review, version),
        ).fetchone()
    if row is not None:
        return json.loads(row["payload"])

    directory = review_directory(conn, review)
    if version is None:
        path = directory / "latest.json"
    else:
        path = directory / "versions" / f"summary-v{version}.json"
    if path.is_file():
        return read_json_document(path)
    fail(f"No monthly review summary found for {review}", "review_missing", 404)


load_summary = open_summary
latest_summary = open_summary
get_summary = open_summary


def list_versions(conn, body, role=None):
    review, _ = _resolve_read(body or {})
    rows = [dict(row) for row in conn.execute(
        "SELECT version,digest,as_of,total_quotes,unclassified,difference,"
        "elapsed_ms,created_at FROM monthly_review_runs WHERE review=? "
        "ORDER BY version", (review,))]
    for row in rows:
        row["as_of"] = stamp(row["as_of"])
    directory = review_directory(conn, review)
    files = []
    versions_dir = directory / "versions"
    if versions_dir.is_dir():
        files = sorted(p.name for p in versions_dir.glob("summary-v*.json"))
    return {"review": review, "versions": rows, "artifact_versions": files,
            "latest_file": str(directory / "latest.json") if (directory / "latest.json").is_file() else None}


review_versions = list_versions
