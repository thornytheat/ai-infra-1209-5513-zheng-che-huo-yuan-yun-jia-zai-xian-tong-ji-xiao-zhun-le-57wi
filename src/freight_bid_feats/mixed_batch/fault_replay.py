"""Deterministic concurrent fault replay for the version-switch incident.

The replay keeps accepting and processing quotes on a thread pool while the
main thread drives a switch sequence containing:

1. a clean commit to a new peak edition;
2. an explicit rollback to the base edition;
3. a post-commit injected failure whose candidate is automatically rolled back;
4. a stale-CAS rejection;
5. an overlapping-window rejection;
6. a final clean commit and rollback back to base.

Afterwards it proves:

* every accepted quote completed without worker error;
* no ``bid_quotes`` pin and no ``haul_audit_log`` row references any aborted
  or rejected candidate version;
* every persisted quote result still matches a fresh evaluation under its
  acceptance-pinned edition (features + OOD decision).
"""

from __future__ import annotations

import concurrent.futures
import time
from typing import Any

from freight_bid_feats.haul_schema_registry.contracts import SchemaPublishRequest
from freight_bid_feats.mixed_batch.generator import generate_mixed_requests

BASE_EDITION_ID = "freight_schema_v2_base"


def _peak_req(
    edition_id: str,
    expected_revision: int,
    *,
    valid_from: str,
    valid_until: str,
    bins: tuple[float, ...] = (0.0, 200.0, 600.0, 1200.0, 2400.0, 4500.0),
    tonnage_scale: float = 35.0,
    toll_multiplier: float = 1.15,
    ood_z_threshold: float = 2.8,
    allow_overlap: bool = False,
) -> SchemaPublishRequest:
    return SchemaPublishRequest(
        edition_id=edition_id,
        expected_revision=expected_revision,
        valid_from_utc=valid_from,
        valid_until_utc=valid_until,
        corridor_bins=bins,
        tonnage_scale=tonnage_scale,
        toll_multiplier=toll_multiplier,
        ood_z_threshold=ood_z_threshold,
        allow_overlap_override=allow_overlap,
    )


def _current_rev(engine: Any) -> int:
    cursor = engine.registry.current_cursor()
    return int(cursor.revision_num) if cursor is not None else 0


def _submit_quote_chunk(engine: Any, specs: list[dict[str, Any]], id_offset: int) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    for j, basis in enumerate(specs):
        qid = f"FR-Q-{id_offset + j:05d}"
        started = time.perf_counter()
        try:
            res = engine.quote_intake.submit(basis, quote_id=qid)
            outcomes.append(
                {
                    "quote_id": qid,
                    "ok": True,
                    "pinned": res["ticket"]["pinned_edition_id"],
                    "config_hash": res["ticket"]["pinned_config_hash"],
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                    "ood_rejected": res["result"]["fallback_reports"][0]["ood_rejected"],
                }
            )
        except Exception as exc:  # captured for the report
            outcomes.append(
                {
                    "quote_id": qid,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                }
            )
    return outcomes


def run_fault_replay(
    engine: Any,
    quotes: int = 160,
    workers: int = 8,
    seed: int = 2611,
) -> dict[str, Any]:
    quotes = max(8, int(quotes))
    workers = max(1, min(int(workers), quotes))
    cohort = generate_mixed_requests(quotes, seed=seed, prefix="FR")

    switch_sequence: list[dict[str, Any]] = []
    forbidden_edition_ids: list[str] = []
    forbidden_hashes: list[str] = []

    # Background intake: split the cohort across worker threads.
    chunks: list[list[dict[str, Any]]] = [[] for _ in range(workers)]
    for i, spec in enumerate(cohort):
        chunks[i % workers].append(spec)
    offsets = [sum(len(c) for c in chunks[:w]) for w in range(workers)]

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fr-quote") as pool:
        futures = [
            pool.submit(_submit_quote_chunk, engine, chunks[w], offsets[w])
            for w in range(workers)
        ]

        # ---- Switch sequence on the main thread while intake is running ----
        # 1) clean commit of peak edition A
        rev = _current_rev(engine)
        req_a = _peak_req("freight_schema_v3_peak", rev, valid_from="2027-01-01T00:00:00Z",
                          valid_until="2028-01-01T00:00:00Z")
        res_a = engine.switch_schema_edition(req_a)
        switch_sequence.append({"step": "commit_peak_a", "ok": res_a["ok"], "edition": "freight_schema_v3_peak",
                                "revision": res_a["edition"]["revision_num"]})

        # 2) explicit rollback to base
        rev = _current_rev(engine)
        rb = engine.rollback_schema_edition(BASE_EDITION_ID, expected_revision=rev, reason="fault-replay step 2")
        switch_sequence.append({"step": "rollback_base", "ok": rb["ok"],
                                "edition": rb["edition"]["edition_id"], "revision": rb["edition"]["revision_num"]})

        # 3) post-commit injected failure -> automatic rollback
        rev = _current_rev(engine)
        req_b = _peak_req("freight_schema_v4_bad_switch", rev,
                          valid_from="2028-01-01T00:00:00Z", valid_until="2029-01-01T00:00:00Z",
                          bins=(0.0, 180.0, 520.0, 1100.0, 2300.0, 4200.0),
                          tonnage_scale=33.0, toll_multiplier=1.22, ood_z_threshold=2.6)
        hash_b = req_b.compute_config_hash()
        forbidden_edition_ids.append(req_b.edition_id)
        forbidden_hashes.append(hash_b)
        res_b = engine.switch_schema_edition(req_b, fault="post_commit")
        switch_sequence.append({
            "step": "post_commit_fault_auto_rollback",
            "ok": res_b["ok"],
            "rolled_back": res_b.get("rolled_back"),
            "aborted": res_b.get("aborted_edition", {}).get("edition_id"),
            "restored": (res_b.get("restored_edition") or {}).get("edition_id"),
        })

        # 4) stale CAS rejection (never commits)
        stale_req = _peak_req("freight_schema_v5_stale_cas", 0,
                              valid_from="2029-01-01T00:00:00Z", valid_until="2030-01-01T00:00:00Z")
        hash_c = stale_req.compute_config_hash()
        forbidden_edition_ids.append(stale_req.edition_id)
        forbidden_hashes.append(hash_c)
        try:
            engine.switch_schema_edition(stale_req)
            switch_sequence.append({"step": "stale_cas", "rejected": False})
        except Exception as exc:
            switch_sequence.append({"step": "stale_cas", "rejected": True,
                                     "error_code": getattr(exc, "code", type(exc).__name__)})

        # 5) overlapping window rejection (never commits)
        rev = _current_rev(engine)
        overlap_req = _peak_req("freight_schema_v6_overlap", rev,
                                valid_from="2026-06-01T00:00:00Z", valid_until="2026-07-01T00:00:00Z")
        hash_d = overlap_req.compute_config_hash()
        forbidden_edition_ids.append(overlap_req.edition_id)
        forbidden_hashes.append(hash_d)
        try:
            engine.switch_schema_edition(overlap_req)
            switch_sequence.append({"step": "overlap_window", "rejected": False})
        except Exception as exc:
            switch_sequence.append({"step": "overlap_window", "rejected": True,
                                     "error_code": getattr(exc, "code", type(exc).__name__)})

        # 6) final clean commit of A again, then rollback to base for a stable end state
        rev = _current_rev(engine)
        req_a2 = _peak_req("freight_schema_v3_peak", rev, valid_from="2027-01-01T00:00:00Z",
                           valid_until="2028-01-01T00:00:00Z")
        res_a2 = engine.switch_schema_edition(req_a2)
        switch_sequence.append({"step": "recommit_peak_a", "ok": res_a2["ok"],
                                "revision": res_a2["edition"]["revision_num"]})
        rev = _current_rev(engine)
        engine.rollback_schema_edition(BASE_EDITION_ID, expected_revision=rev, reason="fault-replay cleanup")
        switch_sequence.append({"step": "final_rollback_base", "ok": True})

        all_outcomes: list[dict[str, Any]] = []
        for fut in concurrent.futures.as_completed(futures):
            all_outcomes.extend(fut.result())

    worker_errors = [o for o in all_outcomes if not o.get("ok")]
    completed = [o for o in all_outcomes if o.get("ok")]

    # ---- Version audit: aborted/rejected versions must be absent everywhere ----
    audit = engine.audit_quote_versions(
        forbidden_edition_ids=forbidden_edition_ids,
        forbidden_config_hashes=forbidden_hashes,
    )

    # ---- Re-verify every persisted quote against its pinned edition ----
    equivalence_mismatches: list[dict[str, Any]] = []
    checked = 0
    for o in completed:
        qid = o["quote_id"]
        record = engine.get_quote(qid)
        if record is None or record.get("latest_result") is None:
            equivalence_mismatches.append({"quote_id": qid, "field": "missing_record"})
            continue
        pinned_id = record["ticket"]["pinned_edition_id"]
        basis = record["basis"]
        edition = engine.registry.get_edition(pinned_id)
        fresh = engine.mixed_batch.evaluate_one(basis, edition, quote_id=qid)
        stored_row = record["latest_result"]["frame"]["rows"][0]
        checked += 1
        for idx, (fv, sv) in enumerate(zip(fresh.feature_vector, stored_row["feature_vector"])):
            if abs(float(fv) - float(sv)) > 1e-9:
                equivalence_mismatches.append(
                    {"quote_id": qid, "field": f"feature[{idx}]", "fresh": fv, "stored": sv}
                )
        stored_fb = record["latest_result"]["fallback_reports"][0]
        if bool(fresh.ood_rejected) != bool(stored_fb["ood_rejected"]):
            equivalence_mismatches.append(
                {"quote_id": qid, "field": "ood_rejected",
                 "fresh": fresh.ood_rejected, "stored": stored_fb["ood_rejected"]}
            )
        if fresh.config_hash != record["ticket"]["pinned_config_hash"]:
            equivalence_mismatches.append({"quote_id": qid, "field": "pin_hash"})

    state = engine.switch_state()
    rolled_back_count = sum(
        1 for ev in state["recent_events"] if ev["state"] == "FAILED_ROLLED_BACK"
    )
    passed = (
        not worker_errors
        and audit["clean"]
        and not equivalence_mismatches
        and rolled_back_count >= 1
        and len(completed) == quotes
    )
    return {
        "scenario": "concurrent_switch_fault_replay",
        "seed": seed,
        "quotes_total": quotes,
        "workers": workers,
        "quotes_completed": len(completed),
        "worker_errors": worker_errors[:20],
        "switch_sequence": switch_sequence,
        "forbidden_editions": forbidden_edition_ids,
        "forbidden_config_hashes": forbidden_hashes,
        "aborted_records": engine.switch_coordinator.aborted_editions,
        "version_audit": audit,
        "equivalence_checked": checked,
        "equivalence_mismatches": equivalence_mismatches[:20],
        "coordinator_status": {
            "state": state["state"],
            "active_cursor": state["active_cursor"],
            "counters": state["counters"],
            "in_flight_quotes": state["in_flight_quotes"],
        },
        "passed": passed,
    }
