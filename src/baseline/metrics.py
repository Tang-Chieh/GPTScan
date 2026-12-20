"""Accounting for recorded detection and actual per-finding reporting requests."""

from collections import Counter

COUNTERS = {
    "input_tokens": None,
    "output_tokens": None,
    "total_tokens": None,
    "input_tokens_details": {
        "cached_tokens": None,
        "cache_write_tokens": None,
        "cache_write_tokens_details": {"ttl_30m_tokens": None, "ttl_12h_tokens": None},
    },
    "output_tokens_details": {"reasoning_tokens": None},
}


def counters(obj, fields=COUNTERS):
    result = {}
    for name, nested in fields.items():
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if nested:
            result[name] = counters(value, nested)
        else:
            result[name] = value if type(value) is int and value >= 0 else None
    return result


def totals(records):
    calls = [r for r in records if r["request_sent"]]
    known = Counter()

    def subtotal(items, fields, prefix=""):
        result = {}
        for name, nested in fields.items():
            key = prefix + name
            values = [obj[name] for obj in items if obj[name] is not None]
            if nested:
                result[name] = subtotal(values, nested, key + ".")
            else:
                known[key] = len(values)
                result[name] = sum(values) if values or not calls else None
        return result

    usage = subtotal([counters(r.get("usage")) for r in calls], COUNTERS)
    covered = sum(
        any(
            r.get("usage", {}).get(k) is not None
            for k in ("total_tokens", "input_tokens", "output_tokens")
        )
        for r in calls
        if r.get("usage")
    )
    return {
        "llm_calls": len(calls),
        "failed_calls": sum(r["status"] != "completed" for r in calls),
        "requests_with_usage": covered,
        "requests_without_usage": len(calls) - covered,
        "known_subtotal": usage,
        "coverage": dict(known),
        "cumulative_request_seconds": sum(r["request_duration_seconds"] for r in calls),
    }


def summarize(repos, wall):
    detection, detection_attempts, active, reporting_attempts = [], [], [], []
    missing = []
    unreadable = {}
    details = {}
    for key, state in repos.items():
        trace = state.get("detection")
        if lost := state.get("unreadable_detection_attempts"):
            unreadable[key] = lost
        if trace is None:
            missing.append(key)
        else:
            detection.extend(trace["requests"])
        detection_attempts.extend(
            state.get("detection_attempts", trace["requests"] if trace else [])
        )
        history = state.get("requests", [])
        reporting_attempts.extend(
            history + state.get("previous_reporting_attempts", [])
        )
        chosen = [r for r in history if r["status"] == "completed"]
        if state.get("llm", {}).get("status") == "completed":
            active.extend(chosen)
        part = {
            "preparation_seconds": state.get("preparation_seconds"),
            "detection_seconds": trace["detection_seconds"] if trace else None,
            "native_findings": state.get("native_findings"),
            "reporting_usage": totals(history),
        }
        for variant in ("template", "llm"):
            item = state.get(variant, {})
            timing = item.get("seconds")
            part[variant + "_reporting_seconds"] = timing
            ready = item.get("status") == "completed" and trace is not None
            part[variant + "_detector_seconds"] = (
                part["preparation_seconds"] + part["detection_seconds"] + timing
                if ready
                else None
            )
            part[variant + "_usage"] = (
                totals(trace["requests"] + (chosen if variant == "llm" else []))
                if ready
                else None
            )
        details[key] = part
    return {
        "wall_clock_seconds": wall,
        "repositories": details,
        "missing_detection_metrics": missing,
        "unreadable_detection_attempts": unreadable,
        "consumption_history_complete": not unreadable,
        "detection_usage": totals(detection) if not missing else None,
        "detection_consumed_usage": totals(detection_attempts),
        "template_reporting_usage": totals([]),
        "llm_reporting_usage": totals(reporting_attempts),
        "active_result_usage": totals(detection + active) if not missing else None,
        "total_consumed_usage": totals(detection_attempts + reporting_attempts),
        "consumption_scope": "all Detection and Reporting requests in this run",
    }
