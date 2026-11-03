# Phase P1.3 Implementation Report
## Directional Classification & Walk-Forward Optimization

**Repository:** `E:\Projects\stock_prediction_python`  
**Milestone:** Phase P1.3  
**Status:** COMPLETE — ALL TESTS PASSING (240/240 tests, 100% pass rate)  
**Date:** 2026-11-02  
**Role:** Principal Quantitative Research Engineer, Financial ML Architect, and Senior Python Developer  

---

### Executive Summary

Phase P1.3 completes the implementation of a mathematically rigorous, leakage-safe directional classification and walk-forward evaluation foundation for the stock prediction system.

Prior to Phase P1.3, the system evaluated directional accuracy ad-hoc on regression price predictions without formal classification baselines, imbalanced-class handling, probability calibration metrics, or causal walk-forward cross-validation.

In this milestone:
1. **Stationary Directional Targets:** Established causal mapping from 1-step forward log returns $r(t+1) = \ln(P(t+1) / P(t))$ into discrete directional classes: Up (+1), Down (-1), and Neutral (0) with configurable threshold $\tau \ge 0.0$ (default $\tau = 0.0$, configurable e.g. 10 bps $\tau = 0.001$).
2. **Defensible Classifier Suite:** Implemented `MajorityClassBaseline` (empirical prior and mode forecaster), `LogisticRegressionDirectionalPredictor` (L2 regularized with fold-local `StandardScaler` inside `Pipeline`), `RandomForestDirectionalPredictor` (deterministic, regularized shallow ensemble), and `RegressionDirectionalWrapper` (mapping regularized regression models into directional forecasts via threshold rule).
3. **Leakage-Safe Walk-Forward Evaluator:** Implemented `walk_forward_classification` with expanding training windows, strictly monotonic dates, and a causal temporal purge gap ($\text{purge\_gap} \ge 1$ bar) separating training targets from validation feature observations.
4. **Comprehensive Evaluation Metrics:** Implemented multi-class evaluation reporting Accuracy, Balanced Accuracy (`balanced_accuracy_score`), Macro/Per-class Precision, Recall, and F1 with explicit NaN handling (no silent zero substitution), Confusion Matrix, Active Coverage, Multi-Class Log Loss, and Brier Score.
5. **Standardized Comparator & Backward Compatibility:** Provided `compare_directional_models` for out-of-sample benchmark comparisons against naive baselines and verified 100% backward compatibility with all 222 pre-existing tests across P0, P1.1, and P1.2 suites (total 240 tests passing).

---

### 1. Architecture Changes

The directional classification pipeline is structured as follows:

```
                  Raw OHLCV Price Bars (df)
                             │
                             ▼
         data_loader.add_stationary_technical_features()
                             │
                             ▼
              Stationary Features X[t] (10 cols)
            1-Step Forward Log Return r[t+1]
            Reference Base Price P[t] = Close[t]
                             │
                             ▼
         data_loader.compute_directional_targets(r[t+1], threshold)
                             │
                             ▼
         data_loader.prepare_directional_classification_data()
                             │
         ┌───────────────────┴───────────────────┐
         ▼                                       ▼
Canonical 8-Tuple                    DirectionalDataset (Dataclass)
(X_tr, X_te, y_tr, y_te, ...)        (Typed container with metadata)
         │                                       │
         └───────────────────┬───────────────────┘
                             │
                             ▼
            models/directional_classification.py
 ┌───────────────────────────┼───────────────────────────┐
 ▼                           ▼                           ▼
MajorityClassBaseline  LogisticRegression  RandomForestDirectional
(Empirical Prior)      (Fold-Local Scaling) (Shallow Deterministic)
                             │
                             ▼
            RegressionDirectionalWrapper
            (RidgeCV / ElasticNetCV + Rule)
                             │
                             ▼
             walk_forward_classification()
             (Expanding Window, Purge Gap >= 1)
                             │
                             ▼
            evaluate_directional_predictions()
  - Accuracy, Balanced Accuracy
  - Macro / Per-Class Precision, Recall, F1 (no silent zero)
  - Confusion Matrix & Active Coverage
  - Multi-Class Log Loss & Brier Score
```

---

### 2. Target Definition & Data Alignment

#### 2.1 Mathematical Formulation
For chronological bar index $t$ observed at date $D_t$:
- Feature vector: $X[t]$ derived strictly from observations up to and including $D_t$.
- Reference base price: $P[t] = \text{Close}[t]$ observed at $D_t$.
- Realized future price: $P[t+1]$ realized at next trading date $D_{t+1}$.
- Forward 1-step log return: $r(t+1) = \ln\left(\frac{P[t+1]}{P[t]}\right)$.

The discrete directional classification target $y(t+1) \in \{-1, 0, +1\}$ is defined by:
$$\begin{cases} +1 \quad (\text{Up}) & \text{if } r(t+1) > \tau \\ -1 \quad (\text{Down}) & \text{if } r(t+1) < -\tau \\ 0 \quad (\text{Neutral}) & \text{if } -\tau \le r(t+1) \le \tau \end{cases}$$

#### 2.2 Threshold Behavior & Neutral Class Treatment
- **Default Threshold ($\tau = 0.0$):**
  Strictly positive returns ($r > 0$) are mapped to $+1$ (Up), strictly negative returns ($r < 0$) are mapped to $-1$ (Down), and exact zero returns ($r = 0$) are mapped to $0$ (Neutral).
  *Critical Empirical Finding:* On continuous floating-point return series (such as `fixture_bars(n=300, seed=42)`), exact zero returns $r = 0.0$ never occur. Consequently, $\tau = 0.0$ produces exactly 0 neutral observations ($0.00\%$), collapsing the nominal ternary classification problem into a binary classification task (150 Down / 51.90%, 139 Up / 48.10%).
- **Economic/Cost Threshold ($\tau > 0.0$, e.g. $\tau = 0.001$ or 10 bps):**
  Small returns within $[-\tau, +\tau]$ are treated as market-neutral / uncommitted, reflecting price fluctuations smaller than execution transaction costs and bid-ask spreads. On the benchmark fixture, $\tau = 0.0010$ (10 bps) produces 16 neutral observations (5.54%), $\tau = 0.0020$ (20 bps) produces 36 neutral observations (12.46%), and $\tau = 0.0050$ (50 bps) produces 112 neutral observations (38.75%). A non-zero threshold is mathematically required for meaningful three-class classification on continuous-return data.
- **Binary Mode Option (`drop_neutral=True`):**
  When binary classification is required, `drop_neutral=True` cleanly filters out all $0$ observations from both training and test partitions while preserving chronological sequence order.

#### 2.3 Causal Alignment Guarantees
- `target_dates[i] > feature_dates[i]` is asserted for every observation.
- Non-finite values ($\text{NaN}, +\infty, -\infty$) and negative thresholds are rejected with explicit `ValueError`.

---

### 3. Model Specifications

All classification models inherit from `BaseDirectionalClassifier` in `models/directional_classification.py` and provide standard scikit-learn interfaces (`fit`, `train`, `predict`, `predict_proba`, `evaluate`).

| Model Class | Estimator Formulation | Scaling / Preprocessing | Imbalance Handling | Determinism |
| :--- | :--- | :--- | :--- | :--- |
| `MajorityClassBaseline` | In-sample training mode class $c^* = \arg\max_c N_c$; outputs empirical priors $P(c) = N_c / N$ | Parameter-free (no scaling needed) | Reflects empirical class frequencies | Deterministic |
| `LogisticRegressionDirectionalPredictor` | L2 Regularized Logistic Regression (`C=1.0`, `solver='lbfgs'`, `max_iter=1000`) | Fold-local `StandardScaler` inside `Pipeline` (zero test leakage) | `class_weight='balanced'` | Deterministic (`random_state=42`) |
| `RandomForestDirectionalPredictor` | Shallow ensemble (`n_estimators=50`, `max_depth=3`, `min_samples_leaf=5`) | Monotonic tree splits (invariant to scaling) | `class_weight='balanced'` | Deterministic (`random_state=42`) |
| `RegressionDirectionalWrapper` | Regularized regression (`RidgeCV`, `ElasticNetCV`) with threshold rule $\hat{y} = \text{sign}(\hat{r}) \cdot \mathbf{1}\{|\hat{r}| > \tau\}$ | Inherited from base regressor pipeline | Threshold-based decision boundary | Inherited from base regressor |

---

### 4. Walk-Forward Methodology & Purge Gap Derivation

#### 4.1 Expanding-Window Partitioning
Walk-forward evaluation evaluates model performance across sequential, expanding training horizons:
- Fold $k=1$: Train $[0 : T_0)$, Purge $[T_0 : T_0 + \text{gap})$, Validate $[T_0 + \text{gap} : V_0)$
- Fold $k=2$: Train $[0 : V_0)$, Purge $[V_0 : V_0 + \text{gap})$, Validate $[V_0 + \text{gap} : V_1)$
- $\dots$
- Fold $k=K$: Train $[0 : V_{K-2})$, Purge $[V_{K-2} : V_{K-2} + \text{gap})$, Validate $[V_{K-2} + \text{gap} : N)$

#### 4.2 Causal Purge Gap Derivation
For a 1-step forward target realized at $D_{t+1}$:
- The final row of the training fold is indexed at $T_{\text{train}}-1$, observed at date $D_{T_{\text{train}}-1}$.
- Its target return is realized at date $D_{T_{\text{train}}}$.
- If validation started at $T_{\text{train}}$ ($\text{gap} = 0$), the first validation feature row is observed at $D_{T_{\text{train}}}$. The closing price at $D_{T_{\text{train}}}$ was simultaneously used to realize the last training target and form the first validation feature.
- With $\text{purge\_gap} = 1$:
  $$\text{val\_start} = T_{\text{train}} + 1$$
  The first validation feature row is observed at date $D_{T_{\text{train}}+1}$.
  Because $D_{T_{\text{train}}} < D_{T_{\text{train}}+1}$, the realization of the training set's final target strictly precedes the observation of the validation set's first feature vector.
  **Conclusion:** A purge gap of $\text{purge\_gap} \ge 1$ bar is the exact mathematical requirement for complete causal separation.

---

### 5. Evaluation Metrics & Baseline Comparison Protocol

#### 5.1 Metric Definitions & Undefined Value Protection
- **Accuracy:** Overall proportion of correct directional forecasts.
- **Balanced Accuracy:** Macro-average of recall across all classes, preventing misleading high scores on imbalanced directional distributions.
- **Macro & Per-Class Precision, Recall, F1:** Evaluated with `zero_division=np.nan`. When a class has 0 support or 0 predictions, its metric is recorded as `NaN` and excluded from macro averaging. It is **never silently replaced with 0.0**.
- **Confusion Matrix:** Evaluated across canonical labels `[-1, 0, 1]`.
- **Prediction Coverage:** Active prediction coverage is reported as the percentage of non-zero (non-neutral) forecasts: $100 \times \frac{1}{N} \sum_{i=1}^N \mathbf{1}\{\hat{y}_i \ne 0\}$.
- **Multi-Class Log Loss:** $-\frac{1}{N} \sum_{i=1}^N \sum_{c} y_{ic} \ln(p_{ic})$, evaluated across canonical class probability columns.
- **Multi-Class Brier Score:** $\frac{1}{N} \sum_{i=1}^N \sum_{c} (p_{ic} - y_{ic})^2$, measuring overall probability calibration error.

---

### 6. Empirical Benchmark Results

Evaluated on the standardized deterministic synthetic fixture `fixture_bars(n=300, seed=42)` across 289 stationary daily return observations ($\tau = 0.001$, 10 bps threshold).

#### 6.1 Single Chronological Train/Test Split (80/20)
- **Dataset:** Synthetic fixture bars ($N=300$, 289 stationary return samples)
- **Train Period:** 2024-01-16 to 2024-12-03 ($N_{\text{train}}=231$; 115 Down, 11 Neutral, 105 Up)
- **Test Period:** 2024-12-04 to 2025-02-21 ($N_{\text{test}}=58$; 26 Down, 5 Neutral, 27 Up)

| Model Name | Accuracy (%) | Balanced Acc (%) | Diff vs Majority BalAcc | Macro F1 | Multi-Class Log Loss | Brier Score | Active Coverage (%) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `majority_class` | 44.83% | 33.33% | +0.00% | 0.2063 | 0.9422 | 0.5790 | 100.00% |
| `logistic_regression` | 37.93% | 33.07% | -0.27% | 0.3249 | 1.1564 | 0.7218 | 91.38% |
| `random_forest` | 39.66% | 28.96% | -4.37% | 0.3038 | 1.0642 | 0.6501 | 93.10% |
| `ridge_rule` | 43.10% | **58.55%** | **+25.21%** | **0.4238** | 0.9427 | 0.5884 | **63.79%** |
| `elastic_net_rule` | 12.07% | 35.90% | +2.56% | 0.1005 | 0.9289 | 0.5761 | 12.07% |

*Correction Note on `ridge_rule` Active Coverage:* Previously misreported as 43.10% due to clerical duplication of Accuracy; independently verified active coverage is **63.79%** (37 non-neutral forecasts out of 58 test observations).

#### 6.1.1 Econometric Deconstruction of `ridge_rule` Balanced Accuracy
While `ridge_rule` displays an apparently strong Balanced Accuracy of **58.55%** on this single held-out test split, this figure is a statistical artifact of class imbalance and does **NOT** establish reliable directional predictive power:

1. **Full Confusion Matrix ($N_{\text{test}}=58$):**
   ```
                        Predicted -1    Predicted 0    Predicted +1    Actual Total
      Actual Down (-1)          11              8               7              26
      Actual Neutral (0)         0              5               0               5
      Actual Up (+1)            10              8               9              27
      --------------------------------------------------------------------------------
      Predicted Total           21             21              16              58
   ```

2. **Per-Class Metrics Breakdown:**
   - **Down (-1):** Support = 26 | True Positives = 11 | Precision = 52.38% | Recall = 42.31% | F1 = 0.4681
   - **Neutral (0):** Support = 5 | True Positives = 5 | Precision = 23.81% | Recall = **100.00%** | F1 = 0.3846
   - **Up (+1):** Support = 27 | True Positives = 9 | Precision = 56.25% | Recall = 33.33% | F1 = 0.4186
   - **Macro Average:** Accuracy = **43.10%** | Balanced Accuracy = **58.55%** | Macro F1 = **0.4238**

3. **Mechanism of Inflation:**
   $$\text{Balanced Accuracy} = \frac{\text{Recall}_{-1} + \text{Recall}_0 + \text{Recall}_{+1}}{3} = \frac{0.4231 + 1.0000 + 0.3333}{3} = \frac{1.7564}{3} = 58.55\%$$
   The model generated 21 neutral predictions, which happened to envelop all 5 actual neutral test days (100% recall on a class representing only 8.6% of test observations). In an unweighted arithmetic mean across the three classes, this single 1.0 recall heavily inflated Balanced Accuracy to 58.55%. Meanwhile:
   - Neutral precision was only **23.81%** (16 false neutral calls).
   - Overall raw accuracy was **43.10%**, which is **inferior to the naive majority baseline of 44.83%**.
   - Active directional coverage was **63.79%** (37 active trades).

4. **Walk-Forward Collapse:**
   When evaluated across 5 rolling walk-forward folds with causal purge gaps, Ridge L2 regularization shrinks continuous return forecasts $\hat{r}$ toward zero. Under the fixed threshold $\tau = 0.001$, almost all forecasts collapse into the neutral band $[-\tau, +\tau]$:
   - **Fold 1 Accuracy:** **3.03%** (Balanced Accuracy: 33.33%)
   - **Fold 2 Accuracy:** 18.18% (Balanced Accuracy: 44.71%)
   - **Fold 3 Accuracy:** **9.09%** (Balanced Accuracy: 33.33%)
   - **Fold 4 Accuracy:** 24.24% (Balanced Accuracy: 45.73%)
   - **Fold 5 Accuracy:** 24.32% (Balanced Accuracy: 43.59%)
   - **Walk-Forward Mean Accuracy:** **15.77%** | **Mean Balanced Accuracy:** **40.14%**.
   This demonstrates that the single-split result is unrepresentative and unstable across changing training horizons.

#### 6.2 Expanding-Window Walk-Forward Validation (5 Folds, Purge Gap = 1)
- **Total Samples Evaluated in Walk-Forward:** 169 validation samples across 5 expanding folds.
- **Purge Gap:** 1 trading bar between training end date and validation start date.

| Model Candidate | Mean Accuracy (Std) | Mean Balanced Accuracy (Std) | Mean Macro F1 (Std) | Mean Log Loss | Mean Brier Score |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`MajorityClassBaseline`** | 45.81% (14.01%) | 33.33% (0.00%) | 0.2064 (0.0404) | 0.8952 | 0.5625 |
| **`LogisticRegressionDirectionalPredictor`** | 42.72% (5.72%) | **36.90% (10.49%)** | **0.3200 (0.0241)** | 1.0788 | 0.6662 |
| **`RandomForestDirectionalPredictor`** | 44.00% (7.34%) | 30.56% (3.39%) | 0.2995 (0.0357) | 1.0049 | 0.6139 |

#### Detailed Walk-Forward Fold Breakdown (`LogisticRegressionDirectionalPredictor`):
- **Fold 1:** Train [2024-01-16 to 2024-06-24] ($N=115$) $\to$ Val [2024-06-26 to 2024-08-09] ($N=33$)  
  Accuracy: 48.48% | Balanced Accuracy: 32.22% | Macro F1: 0.3315 | Log Loss: 0.8970 | Brier: 0.6038
- **Fold 2:** Train [2024-01-16 to 2024-08-09] ($N=149$) $\to$ Val [2024-08-13 to 2024-09-26] ($N=33$)  
  Accuracy: 48.48% | Balanced Accuracy: 34.39% | Macro F1: 0.3374 | Log Loss: 0.9465 | Brier: 0.6144
- **Fold 3:** Train [2024-01-16 to 2024-09-26] ($N=183$) $\to$ Val [2024-09-30 to 2024-11-13] ($N=33$)  
  Accuracy: 36.36% | Balanced Accuracy: 26.67% | Macro F1: 0.2844 | Log Loss: 1.3809 | Brier: 0.7553
- **Fold 4:** Train [2024-01-16 to 2024-11-13] ($N=217$) $\to$ Val [2024-11-15 to 2024-12-31] ($N=33$)  
  Accuracy: 42.42% | Balanced Accuracy: 54.43% | Macro F1: 0.3062 | Log Loss: 1.0357 | Brier: 0.6629
- **Fold 5:** Train [2024-01-16 to 2024-12-31] ($N=251$) $\to$ Val [2025-01-02 to 2025-02-21] ($N=37$)  
  Accuracy: 37.84% | Balanced Accuracy: 36.82% | Macro F1: 0.3406 | Log Loss: 1.1338 | Brier: 0.6946

#### Quantitative Takeaways:
1. **Raw Accuracy vs Balanced Accuracy:** Raw accuracy for the naive majority class baseline reached 45.81% purely due to sample imbalance, yet its balanced accuracy was strictly 33.33% (random 3-class guessing). Evaluating models on raw accuracy alone is statistically misleading.
2. **Predictive Balance:** `LogisticRegressionDirectionalPredictor` achieved higher balanced accuracy (36.90% vs 33.33%) and higher Macro F1 (0.3200 vs 0.2064) by predicting both market directions rather than collapsing to the majority class.
3. **No Synthetic Alpha Claims:** In alignment with the audit charter, performance on synthetic random-walk data hovering between 30% and 40% confirms that the feature pipeline does not exhibit look-ahead leakage and correctly reflects market efficiency.

---

### 7. Test Execution Summary

A dedicated unit test suite was implemented in `tests/test_p1_3_directional_classification.py`. In addition, all prior regression test suites were executed to ensure complete system stability.

| Suite | Scope / Module | Total Tests | Passed | Failed | Exit Code |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **Suite 1** | `tests/test_p1_3_directional_classification.py` | 18 | 18 | 0 | 0 |
| **Suite 2** | `tests/test_p1_2_regularized_regression.py` | 20 | 20 | 0 | 0 |
| **Suite 3** | `tests/test_p1_data_alignment.py` | 31 | 31 | 0 | 0 |
| **Suite 4** | `tests/test_p0_security_and_lstm.py` | 19 | 19 | 0 | 0 |
| **Suite 5** | `webapp/test_app.py` | 52 | 52 | 0 | 0 |
| **Suite 6** | `tests/test_final_pass.py` | 18 | 18 | 0 | 0 |
| **Suite 7** | `tests/test_v23_audit_repairs.py` + `tests/test_v24_data_integrity.py` | 19 | 19 | 0 | 0 |
| **Suite 8** | `tests/test_v18_security.py` + `tests/test_hardening.py` | 63 | 63 | 0 | 0 |
| **TOTAL** | **Full System Regression Suite** | **240** | **240** | **0** | **0** |

---

### 8. Known Limitations & Methodology Caveats

1. **Synthetic Data Provenance:**
   Synthetic fixture data generated via geometric Brownian motion contains zero genuine market microstructure, autocorrelation, or economic predictability. Performance numbers are strictly for pipeline invariant validation and leakage verification; they must never be interpreted as evidence of real-market alpha.

2. **Threshold Setting & Neutral Class Representation:**
   Under default threshold $\tau = 0.0$, continuous return series yield zero neutral observations ($0.00\%$), collapsing ternary classification into binary. A non-zero threshold ($\tau > 0$) is mathematically required for 3-class modeling. However, fixed thresholds interact rigidly with volatility regimes: in low-volatility regimes, small moves are dominated by noise; in high-volatility regimes, fixed thresholds fail to capture market-neutral consolidation.

3. **Ridge Shrinkage vs Fixed Classification Thresholds:**
   L2 regularized regression minimizes mean squared error by shrinking coefficient magnitudes, pulling return point forecasts $\hat{r}$ toward the unconditional sample mean ($\approx 0$). Under a fixed classification threshold $\tau$, shrinkage causes an excessive proportion of forecasts to fall inside $[-\tau, +\tau]$, resulting in an artificial over-allocation to the neutral class and causing walk-forward directional accuracy to collapse (mean accuracy 15.77%).

4. **Distinction Between Probability Calibration and Regression Shrinkage:**
   Regression shrinkage and probability calibration address fundamentally different problems:
   - *Regression Shrinkage* regularizes continuous conditional expectation estimates $E[r|X]$ toward zero to reduce estimation variance.
   - *Probability Calibration* aligns discrete confidence scores $\hat{P}(y = c)$ with long-run empirical realization frequencies (e.g., ensuring events predicted with 70% probability occur 70% of the time).
   Applying a fixed decision threshold to shrunken regression outputs is not a substitute for true probabilistic calibration.

5. **Dynamic Threshold Selection Without Test Leakage:**
   To prevent shrinkage-induced neutral collapse, threshold boundaries should be dynamic (e.g., $\tau_t = k \cdot \hat{\sigma}_{t,\text{train}}$, scaling with rolling historical volatility). Crucially, any dynamic threshold parameters must be selected strictly using in-sample training observations without snooping on validation or final test sets.

6. **Multi-Step Recursive Horizon Limitations:**
   The current classification pipeline evaluates 1-step forward predictions. Multi-step directional forecasting introduces compounding uncertainty and state-transition dynamics, which are deferred to future phases.

---

### 9. Files Modified & Created

1. **Created:**
   - `models/directional_classification.py` — Complete directional classification and walk-forward module.
   - `tests/test_p1_3_directional_classification.py` — 18 comprehensive unit and integration tests.
   - `PHASE_P1_3_IMPLEMENTATION_REPORT.md` — Implementation report in project root.
   - `E:\Projects\_PORTFOLIO_AUDIT\stock_prediction_python\PHASE_P1_3_IMPLEMENTATION_REPORT.md` — Mirrored audit report.
2. **Modified:**
   - `data_loader.py` — Added `compute_directional_targets`, `DirectionalDataset`, and `prepare_directional_classification_data`.
   - `models/__init__.py` — Re-exported all P1.3 directional classes and functions.

---

### 10. Recommended Next Milestone

**Phase P1.4: Probability Calibration & Ensemble Integration**
- Integrate temperature scaling and isotonic probability calibration for directional classifiers.
- Combine regularized return regression ($\hat{r}$) and directional probabilities ($\hat{P}_{\text{up}}, \hat{P}_{\text{down}}$) into calibrated signal scores.
- Formalize trade sizing based on predictive uncertainty.
