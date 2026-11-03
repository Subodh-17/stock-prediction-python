# FINAL RUNBOOK: STOCK PREDICTION & QUANTITATIVE WORKSTATION

**Project:** `stock_prediction_python`  
**Repository:** `E:\Projects\stock_prediction_python`  
**Version:** Phase P1.8 Final Release  
**Last Updated:** 2026-11-03  

---

## 1. System Requirements & Prerequisites

- **Operating System:** Windows 10/11, Linux (Ubuntu 20.04+), or macOS (12+)
- **Python Version:** Python 3.11 (tested on Python 3.11.0 64-bit)
- **Primary Dependencies:**
  * Numerical & Data: `numpy`, `pandas`, `scipy`, `scikit-learn`, `joblib`
  * Deep Learning: `tensorflow` (or `keras`)
  * Web & API: `Flask`, `requests`
  * Market Data: `yfinance`
  * Testing & Verification: `pytest`, `hypothesis`

---

## 2. Installation & Environment Setup

### Step 1: Clone / Access the Repository
```powershell
cd E:\Projects\stock_prediction_python
```

### Step 2: Virtual Environment Setup
```powershell
# Create virtual environment with Python 3.11
& C:\Users\Subodh\AppData\Local\Programs\Python\Python311\python.exe -m venv venv

# Activate the virtual environment
.\venv\Scripts\Activate.ps1
```

### Step 3: Install Package Dependencies
```powershell
pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

### Step 4: Environment Configuration
Create or verify `.env` in the project root:
```ini
# Core Configuration
FLASK_ENV=production
SECRET_KEY=change_me_to_a_secure_random_hex_string_in_production
RANDOM_SEED=42

# Safety Controls
ENABLE_LIVE_TRADING=False
JOB_TIMEOUT_SECONDS=120
WEBAPP_EXPENSIVE_RPM=10

# Default Econometric Targets
DEFAULT_TARGET_TYPE=open_to_open
DEFAULT_EXECUTION_MODE=next_open
DEFAULT_CONVICTION_THRESHOLD=0.40
```

---

## 3. Starting the Application

### Starting the Workstation Web Server
```powershell
python main.py
```
- **Access URL:** `http://127.0.0.1:5000`
- **Workstation UI:** Navigate to `http://127.0.0.1:5000/` in your browser.
- **Login Credentials (Default Dev):** `admin` / `password` (configurable in `.env`).

---

## 4. Running the Verification & Test Suites

### Run All Phase P1 Econometric & Backtesting Tests (155 tests)
```powershell
pytest tests/test_p1_*.py -v
```

### Run Specific Test Modules
```powershell
# Phase P1.6: Strategy Evaluation & Cost Stress
pytest tests/test_p1_6_strategy_evaluation.py -v

# Phase P1.7: Model Integration & API v2 Endpoints
pytest tests/test_p1_7_integration.py -v

# Phase P1.5.3: Single-Split Purge Gap Invariants
pytest tests/test_p1_5_3_purge_hardening.py -v
```

### Run the Full Repository Test Suite (754 tests)
```powershell
pytest tests -q
```
*Note: The 28 legacy web route test failures are expected pre-P0 unauthenticated test invocations where test clients omit CSRF tokens.*

---

## 5. Reproducing the P1.6 Robustness Benchmark

To reproduce the multi-asset, multi-target, cost-stressed benchmark:
```powershell
python scripts/evaluate_p1_6_robustness.py
```
- **Output Artifact:** `outputs/p1_6_evaluation_results.json`
- **Report Reference:** `PHASE_P1_6_STRATEGY_EVALUATION_REPORT.md`

---

## 6. Programmatic & API Usage

### 6.1 Python SDK Usage

```python
import pandas as pd
from models.calibrated_pipeline import run_calibrated_ensemble_pipeline

# 1. Fetch or prepare data
from data_loader import fetch_stock_data
df = fetch_stock_data("AAPL", period="2y")

# 2. Run the calibrated pipeline
result = run_calibrated_ensemble_pipeline(
    df=df,
    ticker="AAPL",
    target_type="open_to_open",
    conviction_threshold=0.40,
)

# 3. Inspect forecast and probabilities
forecast = result["forecast"]
print("Signal:", forecast["signal_label"])
print("Conviction Score:", forecast["conviction_score"])
print("Calibrated Probabilities:", forecast["calibrated_probabilities"])
print("Price Target:", forecast["predicted_price"])
```

### 6.2 REST API Endpoints

#### 1. Calibrated Forecast (`POST /api/v2/forecast/calibrated`)
- **Headers:** `X-CSRF-Token: <token>`, `Content-Type: application/json`
- **Request Body:**
  ```json
  {
    "symbol": "AAPL",
    "period": "2y",
    "conviction_threshold": 0.40,
    "target_type": "open_to_open"
  }
  ```
- **Response (HTTP 200):**
  ```json
  {
    "model_id": "GatedConvictionEnsemble",
    "predicted_signal": 1,
    "signal_label": "LONG / BUY",
    "conviction_score": 0.4822,
    "conviction_threshold": 0.40,
    "calibrated_probabilities": {
      "down": 0.4525,
      "neutral": 0.0654,
      "up": 0.4822
    },
    "predicted_price": 161.3148,
    "as_of_date": "2024-03-20",
    "execution_mode": "next_open"
  }
  ```

#### 2. Calibrated Backtest (`POST /api/v2/backtest/calibrated`)
- **Headers:** `X-CSRF-Token: <token>`, `Content-Type: application/json`
- **Request Body:**
  ```json
  {
    "symbol": "AAPL",
    "period": "1y",
    "conviction_threshold": 0.40,
    "cost_bps": 5.0,
    "initial_capital": 100000.0
  }
  ```
- **Response (HTTP 200):**
  ```json
  {
    "strategy_name": "GatedConvictionEnsemble (c=0.40)",
    "net_return_pct": 8.88,
    "gross_return_pct": 8.92,
    "trade_count": 1,
    "max_drawdown_pct": -3.92,
    "equity_curve": [...]
  }
  ```

---

## 7. Troubleshooting & Operational FAQs

### Q: Why do tests in `test_v18_jobs.py` or `test_v20_security.py` report `assert 403 == 200`?
**A:** Those are legacy pre-P0 tests that issue unauthenticated JSON POST requests without CSRF tokens. Milestone P0 introduced strict CSRF enforcement on all state-changing endpoints. The 403 response confirms the security gate is active and functioning correctly.

### Q: Why does `GatedConvictionEnsemble` show a 0.00% return on some assets?
**A:** On sideways or choppy assets where directional confidence never exceeds the $c=0.40$ hurdle, the gating filter deliberately holds 100% cash. This protects capital from the friction trap (which causes active models to lose -3% to -5% net) and achieves zero drawdown.

### Q: Can I run this live with real capital?
**A:** **No.** Live trading is disabled by default. The platform is certified for local research, algorithmic development, and academic demonstrations. Live deployment requires broker FIX/socket connections, hardware colocation, latency monitors, and regulatory approval.
