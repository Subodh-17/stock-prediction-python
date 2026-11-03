# STOCK PREDICTION PYTHON — PHASE P0.1 REMEDIATION REPORT
## Targeted Remediation of Independent Adversarial Audit Findings

**Repository**: `E:\Projects\stock_prediction_python`  
**Phase**: P0.1 — Independent Review Remediation  
**Status**: **COMPLETED & FULLY VERIFIED (171/171 TESTS PASSING)**  
**Date**: November 2, 2026  
**Auditor Finding Baseline**: `PHASE_P0_CODEX_INDEPENDENT_REVIEW.md` (Result: PASS WITH CONCERNS)

---

## 1. Executive Summary

During the Phase P0 independent adversarial code audit, all 166 baseline and Phase P0 tests passed, but two specific concerns were flagged for remediation before proceeding to Phase P1:

1. **AI Budget Accounting Flaw**: In `webapp/api_v2.py:ai_research()`, the monthly spend quota was charged eagerly before validating whether the forecast key existed, before checking if the response was served from cache, and before ensuring the AI model generation succeeded without raising an exception. This allowed invalid keys, cached responses, or API provider outages to exhaust the user's monthly spending limit.
2. **Rate Limiter Memory Growth**: In `webapp/api_v2.py:check_rate()`, while timestamps older than 60 seconds were popped from client deques during hits, keys in the `_hits` dictionary were never deleted once their deques became empty or idle, leading to unbounded dictionary growth over time with high client IP cardinality.

Both issues have been remediated cleanly, minimally, and safely within Phase P0.1 scope without introducing heavy external dependencies or altering unrelated application architecture.

---

## 2. Finding 1: AI Budget Accounting Remediation

### 2.1 Root Cause Analysis
In the initial P0 implementation, `_check_and_record_ai_spend()` executed both validation and budget increment simultaneously at the start of `/api/v2/ai/research`. Consequently:
- A request with an empty, non-existent, or expired forecast key returned HTTP 404, but still deducted \$0.02 from the budget.
- Repeated calls with the same key returned cached responses (`from_cache=True`) without making an external LLM provider call, yet billed the budget repeatedly.
- If upstream LLM providers (Anthropic, OpenAI, DeepSeek, Google, xAI) encountered rate limits, network timeouts, or exceptions, the user was billed for failed generations.

### 2.2 Exact Files and Functions Modified
- **File**: [`webapp/api_v2.py`](file:///E:/Projects/stock_prediction_python/webapp/api_v2.py)
- **Functions Added/Refactored**:
  - `_check_ai_budget(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> tuple[bool, float]`: Read-only quota check. Verifies whether incurring `cost` would breach `config.AI_MONTHLY_BUDGET_USD` without mutating state.
  - `_record_ai_spend(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> float`: Atomically records genuine billable spend to `.ai_monthly_spend.json` under `_spend_lock` using atomic file replacement (`os.replace`).
  - `_check_and_record_ai_spend()`: Retained as a backwards-compatible wrapper combining both steps for legacy callers.
  - `ai_research()`: Restructured execution flow:
    1. Extract and sanitize `key = (body.get("key") or "").strip()`.
    2. Lookup `stash = forecast_service.get_result(key)`. If missing or invalid, return HTTP 404 immediately **without checking or deducting budget**.
    3. Call `_check_ai_budget()`. If the budget is exhausted, return HTTP 429 (`budget_exceeded`).
    4. Execute `research.generate(pack, force=bool(body.get("force")))` inside a `try...except` block, safely mapping failures to HTTP 502 (`ai_failure`).
    5. **Spend Recording Guard**: Deduct budget via `_record_ai_spend()` **only** if `out.get("status") == "ok"` and `not out.get("from_cache")`.

---

## 3. Finding 2: Rate Limiter Memory Growth Remediation

### 3.1 Root Cause Analysis
The rate limiter in `webapp/api_v2.py` used `_hits = defaultdict(deque)`. While `check_rate()` popped expired timestamps from the *active* client's deque, it never removed empty deques from `_hits`. Furthermore, keys for transient client IPs that never made another request remained in memory indefinitely. On a publicly accessible server, this caused unbounded memory accumulation proportional to the number of distinct visitor IPs over the process lifetime.

### 3.2 Exact Files and Functions Modified
- **File**: [`webapp/api_v2.py`](file:///E:/Projects/stock_prediction_python/webapp/api_v2.py)
- **Functions Added/Updated**:
  - `prune_rate_limits(now: float = None) -> int`:
    Iterates over `_hits.items()` under `_hits_lock`, evicts expired timestamps (>60s old) from each deque, and deletes dictionary entries whose deques become completely empty. Preserves active request history intact. Returns the number of pruned keys.
  - `check_rate(bucket: str)`:
    Integrated opportunistic pruning inside `_hits_lock`:
    ```python
    # Opportunistic eviction: prune empty keys if table grows (>100) or 30s elapsed
    if now - _last_limiter_prune > 30.0 or len(_hits) > 100:
        _last_limiter_prune = now
        to_delete = []
        for k, deque_obj in list(_hits.items()):
            while deque_obj and now - deque_obj[0] > 60:
                deque_obj.popleft()
            if not deque_obj and k != (ip, bucket):
                to_delete.append(k)
        for k in to_delete:
            _hits.pop(k, None)
    ```
  - Rate limiting thresholds (60 requests/minute default, 10/minute for expensive endpoints, 5/minute for auth), HTTP 429 status code, and `Retry-After: 60` headers remain strictly preserved.

---

## 4. Regression Test Suite & Verification Results

### 4.1 Targeted Tests Added
File: [`tests/test_p0_security_and_lstm.py`](file:///E:/Projects/stock_prediction_python/tests/test_p0_security_and_lstm.py)

| Test Name | Targeted Invariant | Outcome |
| :--- | :--- | :--- |
| `test_ai_budget_invalid_key_does_not_consume_budget` | Missing/invalid forecast keys return 404 without altering `.ai_monthly_spend.json` | **PASSED** |
| `test_ai_budget_cached_result_does_not_consume_budget` | Cached research returns HTTP 200 with `from_cache=True` without incurring charges | **PASSED** |
| `test_ai_budget_genuine_uncached_research_consumes_budget_once` | Live uncached generation increments monthly spend exactly once by \$0.02 | **PASSED** |
| `test_ai_budget_failed_research_does_not_consume_budget` | Upstream provider failures (status="unavailable" or RuntimeError) do not bill budget | **PASSED** |
| `test_rate_limiter_memory_growth_prunes_expired_and_empty_entries` | `prune_rate_limits()` deletes idle and expired keys while keeping active client deques intact | **PASSED** |

### 4.2 Comprehensive Test Execution (All 5 Suites)

All test commands were executed on the actual codebase in the Windows environment:

```powershell
# Suite 1: P0 Security, Rate Limiter & LSTM Temporal Validation
pytest tests/test_p0_security_and_lstm.py -v
# Output: 19 passed in 39.18s | Exit Code: 0

# Suite 2: Flask Webapp Integration & Legacy Routes
python webapp/test_app.py
# Output: ALL 52 WEBAPP TESTS PASSED | Exit Code: 0

# Suite 3: Quantitative Ensemble & Purging Correctness
pytest tests/test_final_pass.py -v
# Output: 18 passed in 12.09s | Exit Code: 0

# Suite 4: Data Integrity, Calendar & Audit Repairs
pytest tests/test_v23_audit_repairs.py tests/test_v24_data_integrity.py -v
# Output: 19 passed in 7.21s | Exit Code: 0

# Suite 5: Security Hardening & Secret Redaction
pytest tests/test_v18_security.py tests/test_hardening.py -v
# Output: 63 passed in 9.16s | Exit Code: 0
```

**Total Test Count**: **171 Passed, 0 Failed, 0 Regressions** across the entire project.

---

## 5. Git Diff Summary (Phase P0.1 Remediations)

```diff
--- a/webapp/api_v2.py
+++ b/webapp/api_v2.py
@@ -82,10 +82,45 @@ def state_changing(fn):
     return wrapper
 
 
+_last_limiter_prune = 0.0
+
+
+def prune_rate_limits(now: float = None) -> int:
+    """
+    Remove expired timestamps from all tracking deques, and delete dictionary keys
+    whose deques become empty. Preserves active request history.
+    Returns the number of empty entries pruned from _hits.
+    """
+    now = now if now is not None else time.monotonic()
+    with _hits_lock:
+        to_delete = []
+        for k, deque_obj in list(_hits.items()):
+            while deque_obj and now - deque_obj[0] > 60:
+                deque_obj.popleft()
+            if not deque_obj:
+                to_delete.append(k)
+        for k in to_delete:
+            _hits.pop(k, None)
+        return len(to_delete)
+
+
 def check_rate(bucket: str):
     """Sliding 60 s window per (client IP, bucket). Returns a 429 response, or None if allowed."""
+    global _last_limiter_prune
     ip, now = request.remote_addr or "?", time.monotonic()
     with _hits_lock:
+        # Opportunistic eviction: prune empty keys if table grows (>100) or 30s elapsed
+        if now - _last_limiter_prune > 30.0 or len(_hits) > 100:
+            _last_limiter_prune = now
+            to_delete = []
+            for k, deque_obj in list(_hits.items()):
+                while deque_obj and now - deque_obj[0] > 60:
+                    deque_obj.popleft()
+                if not deque_obj and k != (ip, bucket):
+                    to_delete.append(k)
+            for k in to_delete:
+                _hits.pop(k, None)
+
         q = _hits[(ip, bucket)]
         while q and now - q[0] > 60:
             q.popleft()
@@ -297,6 +345,26 @@ def _get_monthly_ai_spend() -> float:
     return float(data.get(month_key, 0.0))
 
 
+def _check_ai_budget(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> tuple[bool, float]:
+    """
+    Check if incurring `cost` would exceed the monthly AI budget.
+    Does NOT mutate or record spend. Returns (allowed: bool, current_spend: float).
+    """
+    cap = float(getattr(config, "AI_MONTHLY_BUDGET_USD", 50.0))
+    if cap <= 0:
+        return True, 0.0
+    current_spend = _get_monthly_ai_spend()
+    if current_spend + cost > cap:
+        return False, current_spend
+    return True, current_spend
+
+
+def _record_ai_spend(cost=_AI_SPEND_ESTIMATE_PER_CALL) -> float:
+    """
+    Atomically record billable spend to the persistent monthly tracking ledger.
+    """
+    ...
+
@@ -398,9 +466,19 @@ def ai_research():
     body = request.get_json(silent=True) or {}
-    stash = forecast_service.get_result(body.get("key", ""))
+    key = (body.get("key") or "").strip()
+    if not key:
+        return _err("not_found", "Run a forecast first; AI commentary explains computed results only.", 404)
+
     stash = forecast_service.get_result(key)
     if not stash:
         return _err("not_found", "Run a forecast first; AI commentary explains computed results only.", 404)
+
+    # Check budget before executing expensive research (does not record yet)
+    allowed, current_spend = _check_ai_budget()
+    if not allowed:
+        return _err("budget_exceeded", f"AI monthly research spending limit (${config.AI_MONTHLY_BUDGET_USD:.2f}) reached.", 429)
+
     ...
-    out = research.generate(pack, force=bool(body.get("force")))
+    try:
+        out = research.generate(pack, force=bool(body.get("force")))
+    except Exception as e:
+        _log.exception("AI research generation failed")
+        return _err("ai_failure", f"AI commentary generation failed: {e}", 502)
+
+    # Record spend ONLY for genuine billable executions (successful, not served from cache)
+    if out.get("status") == "ok" and not out.get("from_cache"):
+        _record_ai_spend()
```

---

## 6. Documented Limitations & Multi-Worker Boundary

1. **In-Memory Rate Limiter**:
   - The sliding-window rate limiter stores timestamps in a Python process-local `defaultdict(deque)`. In multi-process WSGI deployments (e.g. Gunicorn with multiple worker processes or uWSGI), rate limits are enforced per-worker rather than globally.
   - For a production multi-worker deployment across several nodes, a distributed Redis or Memcached backend is recommended (planned for Phase P4 Infrastructure).
2. **AI Monthly Spend Storage**:
   - Spend records are serialized to `.ai_monthly_spend.json` via file replacement (`os.replace`) guarded by a `threading.Lock`. This guarantees thread-safety within a single process and file consistency on disk, but does not provide distributed cross-server transactional locks.
3. **Upstream LLM Provider Cost Approximations**:
   - Each genuine research call deducts an estimated standard cost of \$0.02. Dynamic token-based pricing per provider model (e.g., Anthropic Claude 3.5 Sonnet vs DeepSeek-V3) can be introduced in Phase P2.

---

## 7. Explicit Readiness for Phase P1

All findings from the adversarial audit have been successfully resolved, verified against 5 independent test suites, and validated under regression tests. 

**Readiness Verdict**: **READY FOR PHASE P1: TIME-SERIES DATA & SPLIT INTEGRITY PIPELINE**.
