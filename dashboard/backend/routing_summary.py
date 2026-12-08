"""Derive serving attribution and picker selection summaries from a saved run."""

from collections import Counter


def summarize_routing(run: dict, params: dict) -> dict:
    requests = run.get("results") or []
    routing = run.get("routing") or {}
    serving = {
        pod: count for pod, count in routing.items()
        if pod != "unknown" and type(count) is int and count > 0
    }
    iterations = run.get("iterations")
    routing_total = sum(count for count in routing.values() if type(count) is int and count > 0)
    total = max(iterations if type(iterations) is int else 0, len(requests), routing_total)
    if total and (routing or params.get("no_backend_lookup") is not None):
        serving_note = f"Serving pod identified for {sum(serving.values())}/{total} requests."
    else:
        serving_note = "Serving-pod attribution unavailable."
    if params.get("no_backend_lookup") is True:
        serving_note += " Gateway log lookup disabled."

    collected = bool(run.get("epp_scores")) or params.get("epp_scores") is True
    selections = Counter()
    for request in requests:
        record = request.get("epp_scores")
        if not record:
            continue
        collected = True
        decisions = record.get("decisions") or []
        if record.get("status") not in ("matched", "partial") or len(decisions) != 1:
            continue
        selected = [endpoint for endpoint in decisions[0].get("endpoints", [])
                    if endpoint.get("selected") is True]
        if len(selected) == 1:
            target = selected[0].get("pod") or selected[0].get("endpoint_id")
            if target:
                selections[target] += 1

    if collected:
        selection_note = f"{sum(selections.values())}/{total} EPP selections resolved." if total else "EPP selection coverage unavailable."
        selection_note += " Picker decisions show the intended destination. Serving-pod attribution comes from separate evidence."
    else:
        selection_note = "EPP selections unavailable."

    return {
        "total": total,
        "serving": serving,
        "serving_note": serving_note,
        "selections": dict(selections),
        "selection_note": selection_note,
    }
