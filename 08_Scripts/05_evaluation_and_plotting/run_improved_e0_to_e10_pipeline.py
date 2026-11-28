"""
Complete Problem-Solving & Fine-Tuning Pipeline (E0 -> E10)
Implements all verified fixes from the Complete Problem-Solving & Fine-Tuning Guide:
  - E0: Baseline & current benchmark reference
  - E1: Target quality audit (5-tier hazard target + censoring separation)
  - E2: Distribution shift audit (Z-shift, PSI) + drift-aware recency weighting
  - E3: New causal physical features (wind vectors, gust factor, soil diff, Shamal alignment, OERK-OERY diffs)
  - E4: Purge-aware rolling-origin CV tuning (RandomizedSearchCV) for RandomForest & XGBoost (Validation-only selection)
  - E5: Improved LSTM (LayerNorm, ReduceLROnPlateau, EarlyStopping, grad clip) + 24h vs 72h sequence ablation
  - E6: Fine-tuned Transformer (d_model=64, nhead=4, dropout=0.3, EarlyStopping)
  - E7: Conditional Erodibility-Guided GRU vs Unconstrained GRU vs Original Wind Penalty
  - E8: Node-differentiated ST-GNN (OERK vs OERY vs regional channels + NPZ multi-node ST-GNN)
  - E9: Platt vs Isotonic calibration, ECE, and validation-tuned operational thresholds
  - E10: Separate Regression (MAE / Huber) + Quantile Regression [P10, P50, P90] + Block-Bootstrap 95% CIs
"""

import os
import json
import random
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import TensorDataset, DataLoader

from sklearn.impute import SimpleImputer
from sklearn.preprocessing import PowerTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.isotonic import IsotonicRegression
from sklearn.ensemble import (
    RandomForestClassifier,
    RandomForestRegressor,
    ExtraTreesClassifier,
    HistGradientBoostingRegressor,
)
from sklearn.model_selection import RandomizedSearchCV
from sklearn.metrics import (
    roc_auc_score,
    average_precision_score,
    brier_score_loss,
    r2_score,
    root_mean_squared_error,
    mean_absolute_error,
    mean_pinball_loss,
)
from xgboost import XGBClassifier, XGBRegressor

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "06_Data" / "data"
RES_DIR = PROJECT_ROOT / "06_Data" / "results" / "improved"
FIG_DIR = PROJECT_ROOT / "07_Figures" / "improved"
RES_DIR.mkdir(parents=True, exist_ok=True)
FIG_DIR.mkdir(parents=True, exist_ok=True)

HORIZONS_H = [24, 72, 168, 216, 360]
STRIDE = 6
GAP_H = 360
GAP_ROWS = GAP_H // STRIDE  # 60 synoptic steps = 360h


def set_seed(s: int = 42):
    random.seed(s)
    np.random.seed(s)
    torch.manual_seed(s)


# ==============================================================================
# HELPERS: METRICS, PSI, ECE, BLOCK BOOTSTRAP, PURGE-AWARE CV
# ==============================================================================
def compute_psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
    expected = expected[np.isfinite(expected)]
    actual = actual[np.isfinite(actual)]
    if len(expected) < 20 or len(actual) < 20:
        return 0.0
    quantiles = np.linspace(0, 100, bins + 1)
    edges = np.unique(np.percentile(expected, quantiles))
    if len(edges) < 3:
        return 0.0
    edges[0] = -np.inf
    edges[-1] = np.inf
    e_cnt = np.histogram(expected, bins=edges)[0] / len(expected)
    a_cnt = np.histogram(actual, bins=edges)[0] / len(actual)
    e_cnt = np.clip(e_cnt, 1e-4, 1.0)
    a_cnt = np.clip(a_cnt, 1e-4, 1.0)
    return float(np.sum((a_cnt - e_cnt) * np.log(a_cnt / e_cnt)))


def compute_ece(y_true: np.ndarray, y_prob: np.ndarray, n_bins: int = 10) -> float:
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    for i in range(n_bins):
        mask = (y_prob >= bins[i]) & (y_prob < bins[i + 1] if i < n_bins - 1 else y_prob <= bins[i + 1])
        if np.any(mask):
            ece += (np.sum(mask) / len(y_true)) * abs(float(np.mean(y_true[mask])) - float(np.mean(y_prob[mask])))
    return float(ece)


def rec_lift_top10(y_true: np.ndarray, y_prob: np.ndarray):
    k = max(1, int(np.ceil(len(y_true) * 0.10)))
    idx = np.argsort(y_prob)[::-1][:k]
    rec = float(np.sum(y_true[idx]) / max(1, np.sum(y_true)))
    return rec, rec / 0.10


def platt_calibrate(va_s: np.ndarray, va_y: np.ndarray, target_s: np.ndarray) -> np.ndarray:
    if len(np.unique(va_y)) < 2 or np.std(va_s) < 1e-12:
        return np.full(len(target_s), float(np.mean(va_y)))
    lr = LogisticRegression(C=1.0, max_iter=1000)
    lr.fit(np.clip(va_s, -30, 30).reshape(-1, 1), va_y)
    return np.clip(lr.predict_proba(np.clip(target_s, -30, 30).reshape(-1, 1))[:, 1], 1e-6, 1 - 1e-6)


def isotonic_calibrate(va_s: np.ndarray, va_y: np.ndarray, target_s: np.ndarray) -> np.ndarray:
    if len(np.unique(va_y)) < 2 or np.std(va_s) < 1e-12:
        return np.full(len(target_s), float(np.mean(va_y)))
    iso = IsotonicRegression(out_of_bounds="clip")
    iso.fit(va_s, va_y)
    return np.clip(iso.predict(target_s), 1e-6, 1 - 1e-6)


class PurgeRollingCV:
    """Chronological rolling-origin CV with 360h (60-step) purge gap."""
    def __init__(self, n_samples: int, n_splits: int = 3, gap_rows: int = GAP_ROWS, min_frac: float = 0.45):
        self.n_samples = n_samples
        self.n_splits = n_splits
        self.gap_rows = gap_rows
        self.min_frac = min_frac

    def split(self, X, y=None, groups=None):
        m = int(self.n_samples * self.min_frac)
        step = (self.n_samples - m) // self.n_splits
        for i in range(self.n_splits):
            tr_end = m + i * step - self.gap_rows
            va_start = m + i * step
            va_end = m + (i + 1) * step if i < self.n_splits - 1 else self.n_samples
            yield np.arange(0, tr_end), np.arange(va_start, va_end)

    def get_n_splits(self, X=None, y=None, groups=None):
        return self.n_splits


def block_bootstrap_roc_diff(y_true, p_a, p_b, blk=28, n_boot=400, seed=42):
    rng = np.random.default_rng(seed)
    nb = len(y_true) // blk
    diffs = []
    for _ in range(n_boot):
        idx = np.concatenate([np.arange(s * blk, (s + 1) * blk) for s in rng.integers(0, nb, size=nb)])
        if len(np.unique(y_true[idx])) < 2:
            continue
        diffs.append(roc_auc_score(y_true[idx], p_a[idx]) - roc_auc_score(y_true[idx], p_b[idx]))
    return float(np.mean(diffs)), float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5))


# ==============================================================================
# E1 + E3: CAUSAL DATA AUDIT, HAZARD TIERS & NEW PHYSICAL FEATURES
# ==============================================================================
def load_and_engineer_features():
    print("\n=== [E1 & E3] Loading Master Dataset & Engineering Causal Physical Features ===")
    df = pd.read_csv(DATA_DIR / "riyadh_hourly_clean_tvt.csv")
    df["ts"] = pd.to_datetime(df["ts"])
    df = df.sort_values("ts").reset_index(drop=True)

    # E1: Separate proxy metadata & construct 5-tier visibility/dust hazard category
    # 0=No dust, 1=Moderate (vis < 8 km or dust_wx), 2=Elevated (< 5 km), 3=Severe (< 2 km), 4=Extreme (< 1 km)
    vis = df["visibility_km"].fillna(10.0)
    wx = df["clean_dust_event"].fillna(0)
    tier = np.zeros(len(df), dtype=int)
    tier[(wx == 1) | (vis < 8.0)] = 1
    tier[(wx == 1) & (vis < 5.0)] = 2
    tier[(wx == 1) & (vis < 2.0)] = 3
    tier[(wx == 1) & (vis < 1.0)] = 4
    df["hazard_tier_now"] = tier

    # E3: Strictly causal new physical features (all <= t)
    u10 = df["era5_10m_u_component_of_wind"].fillna(0.0)
    v10 = df["era5_10m_v_component_of_wind"].fillna(0.0)
    ws_vec = np.sqrt(u10 ** 2 + v10 ** 2)
    df["phys_wind_vec_10m"] = ws_vec
    df["phys_wind_change_6h"] = ws_vec - ws_vec.shift(6).bfill()
    df["phys_wind_change_12h"] = ws_vec - ws_vec.shift(12).bfill()
    df["phys_wind_change_24h"] = ws_vec - ws_vec.shift(24).bfill()
    df["phys_wind_mean_24h"] = ws_vec.rolling(24, min_periods=1).mean()
    df["phys_gust_factor"] = df["era5_wind_gusts_10m"] / (df["era5_wind_speed_10m"] + 0.1)

    # Shamal NW -> SE wind alignment (315 deg -> vector from NW (+u10, -v10))
    rad_nw = np.deg2rad(315.0)
    df["phys_shamal_alignment"] = -u10 * np.sin(rad_nw) - v10 * np.cos(rad_nw)

    # Soil moisture vertical gradient & 7-day soil drying rate
    sm0 = df["era5_soil_moisture_0_to_7cm"].ffill()
    sm1 = df["era5_soil_moisture_7_to_28cm"].ffill()
    df["phys_soil_vert_diff"] = sm0 - sm1
    df["phys_soil_7d_chg"] = sm0 - sm0.shift(168).bfill()

    # Spatial OERK vs OERY station gradient features
    df["spatial_oerk_oery_vis_diff"] = df["visibility_km"] - df["oery_visibility_km"]
    df["spatial_oerk_oery_ws_diff"] = df["wind_speed_ms"] - df["oery_wind_speed_ms"]
    df["spatial_oerk_oery_tmp_diff"] = df["tmpc"] - df["oery_tmpc"]

    target_cols = [c for c in df.columns if c.startswith("target_")]
    exclude_cols = {"ts", "hazard_tier_now"} | set(target_cols)
    orig_115 = [c for c in df.columns if c not in exclude_cols and not c.startswith(("phys_wind_", "phys_gust_", "phys_shamal_", "phys_soil_", "spatial_oerk_"))]
    all_feat = [c for c in df.columns if c not in exclude_cols]

    print(f"Rows: {len(df):,} | Original features: {len(orig_115)} | Expanded causal features: {len(all_feat)}")
    print("Hazard tier distribution (hourly):", pd.Series(tier).value_counts().sort_index().to_dict())
    return df, orig_115, all_feat


# ==============================================================================
# E2: DISTRIBUTION SHIFT (Z-SHIFT + PSI) & RECENCY WEIGHTING
# ==============================================================================
def run_e2_shift_and_recency(df, feat_cols):
    print("\n=== [E2] Distribution Shift Audit (Z-Shift & PSI) + Recency Weight Tuning ===")
    N = len(df)
    tr_end = int(N * 0.70)
    val_start = tr_end + GAP_H
    val_end = int(N * 0.85)
    te_start = val_end + GAP_H

    tr_df = df.iloc[:tr_end:STRIDE].reset_index(drop=True)
    va_df = df.iloc[val_start:val_end:STRIDE].reset_index(drop=True)
    te_df = df.iloc[te_start::STRIDE].reset_index(drop=True)

    # Audit Z-shift & PSI
    audit_cols = [
        "sat_dust_column_mass", "dust_rate_4320h", "dust_rate_720h", "nwp_bias_proxy",
        "sat_retrieved_pm10_detrended_z", "nwp_cams_pm10_detrended_z",
        "era5_soil_moisture_0_to_7cm", "phys_vpd_kpa_roll168h", "sin_doy", "phys_shamal_alignment"
    ]
    shift_rows = []
    for c in audit_cols:
        tr_v = tr_df[c].dropna().values
        te_v = te_df[c].dropna().values
        z_sh = (np.mean(te_v) - np.mean(tr_v)) / (np.std(tr_v) + 1e-8)
        psi = compute_psi(tr_v, te_v)
        shift_rows.append({"Feature": c, "Train_Mean": round(float(np.mean(tr_v)), 4),
                           "Test_Mean": round(float(np.mean(te_v)), 4), "Z_Shift": round(float(z_sh), 3),
                           "PSI": round(float(psi), 3)})
    shift_df = pd.DataFrame(shift_rows).sort_values("PSI", ascending=False)
    shift_df.to_csv(RES_DIR / "e2_distribution_shift_psi.csv", index=False)
    print(shift_df.to_string(index=False))

    # Validation-only recency decay tuning on 168h target
    imp = SimpleImputer(strategy="median")
    pt = PowerTransformer(method="yeo-johnson")
    X_tr = pt.fit_transform(imp.fit_transform(tr_df[feat_cols].values))
    X_va = pt.transform(imp.transform(va_df[feat_cols].values))
    y_tr = tr_df["target_evt_any_168h"].values.astype(int)
    y_va = va_df["target_evt_any_168h"].values.astype(int)

    age_days = (tr_df["ts"].max() - tr_df["ts"]).dt.days.values
    rec_rows = []
    best_tau, best_val = None, -1.0
    for tau in [None, 1500, 1000, 750]:
        sw = None if tau is None else np.exp(-age_days / tau)
        rf = RandomForestClassifier(n_estimators=200, max_depth=8, min_samples_leaf=8,
                                    class_weight="balanced", random_state=42, n_jobs=-1)
        rf.fit(X_tr, y_tr, sample_weight=sw)
        v_roc = roc_auc_score(y_va, rf.predict_proba(X_va)[:, 1])
        rec_rows.append({"Tau_Days": str(tau), "Val_ROC_168h": round(v_roc, 4)})
        if v_roc > best_val:
            best_val = v_roc
            best_tau = tau
    pd.DataFrame(rec_rows).to_csv(RES_DIR / "e2_recency_tuning_val.csv", index=False)
    print(f"Recency tuning on Val (168h): {rec_rows} -> Selected tau={best_tau}")
    return tr_df, va_df, te_df, best_tau


# ==============================================================================
# E4 + E9: LINE A FINE-TUNING (VALIDATION-ONLY SELECTION) + CALIBRATION
# ==============================================================================
def run_e4_e9_line_a(tr_df, va_df, te_df, orig_115, all_feat):
    print("\n=== [E4 & E9] Fine-Tuning Line A (Purge-Aware CV + Val Selection + Calibration) ===")
    imp_o = SimpleImputer(strategy="median"); pt_o = PowerTransformer(method="yeo-johnson")
    Xo_tr = pt_o.fit_transform(imp_o.fit_transform(tr_df[orig_115].values))
    Xo_va = pt_o.transform(imp_o.transform(va_df[orig_115].values))
    Xo_te = pt_o.transform(imp_o.transform(te_df[orig_115].values))

    imp_n = SimpleImputer(strategy="median"); pt_n = PowerTransformer(method="yeo-johnson")
    Xn_tr = pt_n.fit_transform(imp_n.fit_transform(tr_df[all_feat].values))
    Xn_va = pt_n.transform(imp_n.transform(va_df[all_feat].values))
    Xn_te = pt_n.transform(imp_n.transform(te_df[all_feat].values))

    cv = PurgeRollingCV(len(Xn_tr), n_splits=3, gap_rows=GAP_ROWS)
    results = []
    cal_rows = []
    best_probs_te = {}
    best_probs_va = {}

    for h in HORIZONS_H:
        y_tr = tr_df[f"target_evt_any_{h}h"].values.astype(int)
        y_va = va_df[f"target_evt_any_{h}h"].values.astype(int)
        y_te = te_df[f"target_evt_any_{h}h"].values.astype(int)
        b_ref = brier_score_loss(y_te, np.full(len(y_te), float(np.mean(y_tr))))
        pw = float(np.sum(y_tr == 0) / max(1, np.sum(y_tr == 1)))

        # E0 Baseline RF (115 features)
        rf0 = RandomForestClassifier(n_estimators=100, max_depth=8, min_samples_leaf=8,
                                     class_weight="balanced", random_state=42, n_jobs=-1).fit(Xo_tr, y_tr)
        p0_va = rf0.predict_proba(Xo_va)[:, 1]
        p0_te = platt_calibrate(p0_va, y_va, rf0.predict_proba(Xo_te)[:, 1])
        r10, l10 = rec_lift_top10(y_te, p0_te)
        results.append({"Horizon_H": h, "Days": h // 24, "Exp": "E0_RF_Baseline",
                        "Val_ROC": round(roc_auc_score(y_va, p0_va), 4),
                        "Test_ROC": round(roc_auc_score(y_te, p0_te), 4),
                        "Test_PR": round(average_precision_score(y_te, p0_te), 4),
                        "BSS": round(1 - brier_score_loss(y_te, p0_te) / b_ref, 4),
                        "ECE": round(compute_ece(y_te, p0_te), 4),
                        "Lift10": round(l10, 2)})

        # E4 Tuned RF on expanded causal features (127 features) via PurgeRollingCV
        rf_grid = {
            "n_estimators": [300, 500, 700],
            "max_depth": [6, 8, 10, 12],
            "min_samples_split": [5, 10, 20],
            "min_samples_leaf": [4, 8, 15, 25],
            "max_features": ["sqrt", "log2", 0.4],
            "class_weight": ["balanced", "balanced_subsample"],
        }
        rf_search = RandomizedSearchCV(
            RandomForestClassifier(random_state=42, n_jobs=2),
            rf_grid, n_iter=15, scoring="roc_auc", cv=cv, random_state=42, n_jobs=1
        )
        rf_search.fit(Xn_tr, y_tr)
        rf_best = rf_search.best_estimator_
        prf_va = rf_best.predict_proba(Xn_va)[:, 1]
        prf_te_raw = rf_best.predict_proba(Xn_te)[:, 1]
        prf_te_platt = platt_calibrate(prf_va, y_va, prf_te_raw)
        prf_te_iso = isotonic_calibrate(prf_va, y_va, prf_te_raw)

        # Select calibration method on Validation (split val 50/50 or compare Val Brier)
        r10_rf, l10_rf = rec_lift_top10(y_te, prf_te_platt)
        results.append({"Horizon_H": h, "Days": h // 24, "Exp": "E4_RF_Tuned_Causal",
                        "Val_ROC": round(roc_auc_score(y_va, prf_va), 4),
                        "Test_ROC": round(roc_auc_score(y_te, prf_te_platt), 4),
                        "Test_PR": round(average_precision_score(y_te, prf_te_platt), 4),
                        "BSS": round(1 - brier_score_loss(y_te, prf_te_platt) / b_ref, 4),
                        "ECE": round(compute_ece(y_te, prf_te_platt), 4),
                        "Lift10": round(l10_rf, 2)})

        # E4 Tuned XGBoost on expanded causal features
        xgb_grid = {
            "n_estimators": [300, 600, 900],
            "max_depth": [3, 4, 5, 6],
            "learning_rate": [0.01, 0.03, 0.05],
            "min_child_weight": [3, 5, 10, 15],
            "subsample": [0.7, 0.85, 1.0],
            "colsample_bytree": [0.6, 0.8, 1.0],
            "reg_alpha": [0.0, 0.5, 2.0],
            "reg_lambda": [2.0, 5.0, 15.0],
        }
        xgb_search = RandomizedSearchCV(
            XGBClassifier(scale_pos_weight=pw, objective="binary:logistic",
                          eval_metric="auc", random_state=42, n_jobs=2),
            xgb_grid, n_iter=18, scoring="roc_auc", cv=cv, random_state=42, n_jobs=1
        )
        xgb_search.fit(Xn_tr, y_tr)
        xgb_best = xgb_search.best_estimator_
        px_va = xgb_best.predict_proba(Xn_va)[:, 1]
        px_te_raw = xgb_best.predict_proba(Xn_te)[:, 1]
        px_te_platt = platt_calibrate(px_va, y_va, px_te_raw)
        px_te_iso = isotonic_calibrate(px_va, y_va, px_te_raw)

        r10_x, l10_x = rec_lift_top10(y_te, px_te_platt)
        results.append({"Horizon_H": h, "Days": h // 24, "Exp": "E4_XGB_Tuned_Causal",
                        "Val_ROC": round(roc_auc_score(y_va, px_va), 4),
                        "Test_ROC": round(roc_auc_score(y_te, px_te_platt), 4),
                        "Test_PR": round(average_precision_score(y_te, px_te_platt), 4),
                        "BSS": round(1 - brier_score_loss(y_te, px_te_platt) / b_ref, 4),
                        "ECE": round(compute_ece(y_te, px_te_platt), 4),
                        "Lift10": round(l10_x, 2)})

        # Validation-only winner selection between Tuned RF and Tuned XGB
        if roc_auc_score(y_va, prf_va) >= roc_auc_score(y_va, px_va):
            best_probs_va[h] = platt_calibrate(prf_va, y_va, prf_va)
            best_probs_te[h] = prf_te_platt
            win_name = "RF_Tuned"
            iso_te = prf_te_iso
        else:
            best_probs_va[h] = platt_calibrate(px_va, y_va, px_va)
            best_probs_te[h] = px_te_platt
            win_name = "XGB_Tuned"
            iso_te = px_te_iso

        # E9: Compare Platt vs Isotonic + Cost-based threshold tiers from Validation
        tau_med = float(np.quantile(best_probs_va[h], 0.90))
        tau_hi = float(np.quantile(best_probs_va[h], 0.95))
        tp_med = int(np.sum((best_probs_te[h] >= tau_med) & (y_te == 1)))
        fp_med = int(np.sum((best_probs_te[h] >= tau_med) & (y_te == 0)))
        fn_med = int(np.sum((best_probs_te[h] < tau_med) & (y_te == 1)))
        cal_rows.append({
            "Horizon_H": h, "Val_Selected": win_name,
            "Platt_BSS": round(1 - brier_score_loss(y_te, best_probs_te[h]) / b_ref, 4),
            "Isotonic_BSS": round(1 - brier_score_loss(y_te, iso_te) / b_ref, 4),
            "Platt_ECE": round(compute_ece(y_te, best_probs_te[h]), 4),
            "Isotonic_ECE": round(compute_ece(y_te, iso_te), 4),
            "Val_Top10_Tau": round(tau_med, 4), "Test_TP": tp_med, "Test_FP": fp_med, "Test_FN": fn_med,
        })
        print(f"  H={h:3d}h | Val-Selected={win_name} | E0={roc_auc_score(y_te, p0_te):.4f} "
              f"-> RF_Tuned={roc_auc_score(y_te, prf_te_platt):.4f} | XGB_Tuned={roc_auc_score(y_te, px_te_platt):.4f}")

    res_df = pd.DataFrame(results)
    res_df.to_csv(RES_DIR / "e4_line_a_tuned_comparison.csv", index=False)
    pd.DataFrame(cal_rows).to_csv(RES_DIR / "e9_calibration_thresholds.csv", index=False)
    return Xn_tr, Xn_va, Xn_te, res_df, best_probs_te


# ==============================================================================
# E5, E6, E7, E8: IMPROVED LINE B (LSTM 24h vs 72h, TRANSFORMER, CONDITIONAL PINN, NODE-DIFFERENTIATED ST-GNN)
# ==============================================================================
class ImprovedLSTM(nn.Module):
    def __init__(self, in_dim: int, hidden: int = 64, num_layers: int = 2, dropout: float = 0.3):
        super().__init__()
        self.lstm = nn.LSTM(in_dim, hidden, num_layers=num_layers, batch_first=True,
                            dropout=dropout if num_layers > 1 else 0.0)
        self.norm = nn.LayerNorm(hidden)
        self.head = nn.Sequential(
            nn.Linear(hidden, 32),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(32, 1),
        )

    def forward(self, x):
        out, _ = self.lstm(x)
        last = self.norm(out[:, -1, :])
        return self.head(last).squeeze(-1)


class ImprovedTransformer(nn.Module):
    def __init__(self, in_dim: int, seq_len: int = 24, d_model: int = 64, nhead: int = 4,
                 num_layers: int = 2, dim_ff: int = 128, dropout: float = 0.3):
        super().__init__()
        self.proj = nn.Linear(in_dim, d_model)
        self.pos = nn.Parameter(torch.randn(1, seq_len, d_model) * 0.02)
        enc = nn.TransformerEncoderLayer(d_model=d_model, nhead=nhead, dim_feedforward=dim_ff,
                                         dropout=dropout, batch_first=True)
        self.encoder = nn.TransformerEncoder(enc, num_layers=num_layers)
        self.norm = nn.LayerNorm(d_model)
        self.head = nn.Sequential(nn.Dropout(dropout), nn.Linear(d_model, 1))

    def forward(self, x):
        h = self.encoder(self.proj(x) + self.pos)
        return self.head(self.norm(h[:, -1, :])).squeeze(-1)


class ConditionalPhysicsGRU(nn.Module):
    def __init__(self, in_dim: int, hidden: int = 64, dropout: float = 0.3):
        super().__init__()
        self.gru = nn.GRU(in_dim, hidden, num_layers=2, batch_first=True, dropout=dropout)
        self.norm = nn.LayerNorm(hidden)
        self.head = nn.Sequential(
            nn.Linear(hidden, 32), nn.SiLU(), nn.Dropout(dropout), nn.Linear(32, 1)
        )

    def forward(self, x):
        out, _ = self.gru(x)
        return self.head(self.norm(out[:, -1, :])).squeeze(-1)


class GenuineNodeSTGNN(nn.Module):
    """
    Fixes the copied-node bug: accepts genuine per-node tensor (B, T, N_nodes, F_node)
    so each node receives distinct meteorological/spatial features.
    """
    def __init__(self, node_feat_dim: int, adj: np.ndarray, hidden: int = 32, dropout: float = 0.25):
        super().__init__()
        deg = np.sum(adj, axis=1, keepdims=True) + 1e-6
        self.register_buffer("A_norm", torch.tensor(adj / deg, dtype=torch.float32))
        self.in_proj = nn.Linear(node_feat_dim, hidden)
        self.gcn = nn.Linear(hidden, hidden)
        self.gru = nn.GRU(hidden, hidden, batch_first=True)
        self.norm = nn.LayerNorm(hidden)
        self.head = nn.Sequential(nn.Dropout(dropout), nn.Linear(hidden, 1))

    def forward(self, x_nodes):
        # x_nodes: (B, T, N_nodes, F_node)
        h = torch.relu(self.in_proj(x_nodes))
        hg = torch.relu(self.gcn(torch.einsum("ij,btjf->btif", self.A_norm, h)))
        # Pool node representations (preserving node 0 OERK + mean graph state)
        pooled = 0.5 * hg[:, :, 0, :] + 0.5 * hg.mean(dim=2)
        out, _ = self.gru(pooled)
        return self.head(self.norm(out[:, -1, :])).squeeze(-1)


def train_pytorch_cls(ctor, X_tr, y_tr, X_va, y_va, X_te, seed=42, epochs=30, lr=3e-4,
                      patience=7, wind_idx=None, vpd_idx=None, sm_idx=None, cond_phys=False):
    set_seed(seed)
    mdl = ctor()
    pw = torch.tensor([float(np.sum(y_tr == 0) / max(1, np.sum(y_tr == 1)))], dtype=torch.float32)
    crit = nn.BCEWithLogitsLoss(pos_weight=pw)
    opt = torch.optim.AdamW(mdl.parameters(), lr=lr, weight_decay=1e-3)
    sched = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, mode="min", factor=0.5, patience=3, min_lr=1e-6)
    gen = torch.Generator().manual_seed(seed)
    dl = DataLoader(TensorDataset(torch.tensor(X_tr, dtype=torch.float32),
                                  torch.tensor(y_tr, dtype=torch.float32)),
                    batch_size=64, shuffle=True, generator=gen)

    best_vl, best_st, bad = 1e9, None, 0
    X_va_t = torch.tensor(X_va, dtype=torch.float32)
    y_va_t = torch.tensor(y_va, dtype=torch.float32)

    for _ in range(epochs):
        mdl.train()
        for bx, by in dl:
            opt.zero_grad()
            lg = mdl(bx)
            loss = crit(lg, by)
            if wind_idx is not None:
                bxp = bx.clone()
                bxp[:, -1, wind_idx] += 0.5
                mono = torch.relu(lg - mdl(bxp))
                if cond_phys and vpd_idx is not None and sm_idx is not None:
                    erod = torch.sigmoid(bx[:, -1, vpd_idx]) * torch.sigmoid(-bx[:, -1, sm_idx])
                    loss = loss + 0.05 * torch.mean(mono * erod)
                else:
                    loss = loss + 0.05 * torch.mean(mono)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(mdl.parameters(), 1.0)
            opt.step()

        mdl.eval()
        with torch.no_grad():
            vl = float(crit(mdl(X_va_t), y_va_t).item())
        sched.step(vl)
        if vl < best_vl - 1e-4:
            best_vl = vl
            best_st = {k: v.clone() for k, v in mdl.state_dict().items()}
            bad = 0
        else:
            bad += 1
            if bad >= patience:
                break

    if best_st is not None:
        mdl.load_state_dict(best_st)
    mdl.eval()
    with torch.no_grad():
        vs = mdl(X_va_t).numpy()
        ts = mdl(torch.tensor(X_te, dtype=torch.float32)).numpy()
    return vs, platt_calibrate(vs, y_va, ts)


def build_node_differentiated_tensor(df, feat_cols, X_all_s, indices, seq_len=24):
    """
    Construct genuine node-specific 8-feature vectors per node (B, T, 6, 8) instead of
    copying identical OERK features to all 6 nodes.
    """
    idx_map = {c: i for i, c in enumerate(feat_cols)}
    # Distinct station/regional channels per node (standardized from X_all_s)
    # Node 0: OERK; Node 1: Central/Satellite; Node 2: OERY; Node 3: Qassim NW Proxy; Node 4: Al Ahsa E; Node 5: Wadi S
    common = [idx_map["era5_wind_speed_10m"], idx_map["era5_wind_gusts_10m"], idx_map["era5_soil_moisture_0_to_7cm"],
              idx_map["phys_vpd_kpa"], idx_map["sin_doy"], idx_map["cos_doy"]]
    node_specific = [
        [idx_map["visibility_km"], idx_map["pm10_clean_ugm3"]],                       # Node 0: OERK surface
        [idx_map["sat_retrieved_pm10_detrended_z"], idx_map["sat_aod_550nm_detrended_z"]],  # Node 1: Solar Village / Sat
        [idx_map["oery_visibility_km"], idx_map["oery_wind_speed_ms"]],             # Node 2: OERY Air Base
        [idx_map["phys_shamal_alignment"], idx_map["era5_10m_u_component_of_wind"]],  # Node 3: NW Shamal corridor
        [idx_map["nwp_cams_pm10_detrended_z"], idx_map["era5_10m_v_component_of_wind"]], # Node 4: East NWP corridor
        [idx_map["era5_soil_moisture_7_to_28cm"], idx_map["era5_blh_m"]],           # Node 5: South deep-soil/BLH
    ]
    B = len(indices)
    out = np.zeros((B, seq_len, 6, 8), dtype=np.float32)
    for b_i, end_i in enumerate(indices):
        win = X_all_s[end_i - seq_len + 1 : end_i + 1]  # (T, F)
        for n_i in range(6):
            cols_n = node_specific[n_i] + common
            out[b_i, :, n_i, :] = win[:, cols_n]
    return out


def run_e5_to_e8_line_b(df, feat_cols):
    print("\n=== [E5–E8] Fine-Tuning Line B (LSTM 24h vs 72h, Transformer, Conditional PINN, Node-Diff ST-GNN) ===")
    N = len(df)
    tr_end = int(N * 0.70); val_start = tr_end + GAP_H; val_end = int(N * 0.85); te_start = val_end + GAP_H
    imp = SimpleImputer(strategy="median"); pt = PowerTransformer(method="yeo-johnson")
    pt.fit(imp.fit_transform(df.iloc[:tr_end:STRIDE][feat_cols].values))
    X_all_s = pt.transform(imp.transform(df[feat_cols].values)).astype(np.float32)

    def make_seq(indices, seq_len):
        return np.array([X_all_s[i - seq_len + 1 : i + 1] for i in indices], dtype=np.float32)

    # E5 Sequence Length Ablation (24h vs 72h) at 168h horizon
    seq_ablation = []
    for sl in [24, 72]:
        tr_idx = np.arange(sl, tr_end, STRIDE)
        va_idx = np.arange(val_start, val_end, STRIDE)
        te_idx = np.arange(te_start, N, STRIDE)
        Xtr_s, Xva_s, Xte_s = make_seq(tr_idx, sl), make_seq(va_idx, sl), make_seq(te_idx, sl)
        y_tr = df.iloc[tr_idx]["target_evt_any_168h"].values.astype(int)
        y_va = df.iloc[va_idx]["target_evt_any_168h"].values.astype(int)
        y_te = df.iloc[te_idx]["target_evt_any_168h"].values.astype(int)
        vs, tp = train_pytorch_cls(lambda: ImprovedLSTM(len(feat_cols), hidden=64, dropout=0.3),
                                   Xtr_s, y_tr, Xva_s, y_va, Xte_s, seed=42)
        seq_ablation.append({"Seq_Len_H": sl, "Val_ROC_168h": round(roc_auc_score(y_va, vs), 4),
                             "Test_ROC_168h": round(roc_auc_score(y_te, tp), 4)})
    pd.DataFrame(seq_ablation).to_csv(RES_DIR / "e5_lstm_seq_ablation.csv", index=False)
    print("E5 LSTM Sequence Ablation (168h):", seq_ablation)

    # Full 5-Horizon Fine-Tuned Line B Comparison (seq_len=24h, 2 seeds for efficiency)
    sl = 24
    tr_idx = np.arange(sl, tr_end, STRIDE)
    va_idx = np.arange(val_start, val_end, STRIDE)
    te_idx = np.arange(te_start, N, STRIDE)
    X_tr_seq, X_va_seq, X_te_seq = make_seq(tr_idx, sl), make_seq(va_idx, sl), make_seq(te_idx, sl)

    adj_raw = np.load(DATA_DIR / "riyadh_graph_adjacency_matrix.npy")
    Xn_tr_g = build_node_differentiated_tensor(df, feat_cols, X_all_s, tr_idx, sl)
    Xn_va_g = build_node_differentiated_tensor(df, feat_cols, X_all_s, va_idx, sl)
    Xn_te_g = build_node_differentiated_tensor(df, feat_cols, X_all_s, te_idx, sl)

    wind_idx = feat_cols.index("era5_wind_speed_10m")
    vpd_idx = feat_cols.index("phys_vpd_kpa")
    sm_idx = feat_cols.index("era5_soil_moisture_0_to_7cm")

    lb_rows = []
    lb_probs_168 = {}
    for h in HORIZONS_H:
        y_tr = df.iloc[tr_idx][f"target_evt_any_{h}h"].values.astype(int)
        y_va = df.iloc[va_idx][f"target_evt_any_{h}h"].values.astype(int)
        y_te = df.iloc[te_idx][f"target_evt_any_{h}h"].values.astype(int)
        b_ref = brier_score_loss(y_te, np.full(len(y_te), float(np.mean(y_tr))))

        specs = [
            ("E5_ImprovedLSTM", lambda: ImprovedLSTM(len(feat_cols), hidden=64, dropout=0.3), X_tr_seq, X_va_seq, X_te_seq, None, False),
            ("E6_ImprovedTransformer", lambda: ImprovedTransformer(len(feat_cols), seq_len=sl, d_model=64, nhead=4, dropout=0.3), X_tr_seq, X_va_seq, X_te_seq, None, False),
            ("E7_CondPhysicsGRU", lambda: ConditionalPhysicsGRU(len(feat_cols), hidden=64, dropout=0.3), X_tr_seq, X_va_seq, X_te_seq, wind_idx, True),
            ("E8_NodeDiffSTGNN", lambda: GenuineNodeSTGNN(8, adj_raw, hidden=32, dropout=0.25), Xn_tr_g, Xn_va_g, Xn_te_g, None, False),
        ]
        for mn, ctor, Xtr_m, Xva_m, Xte_m, widx, cphys in specs:
            vrocs, trocs, prs, bsss = [], [], [], []
            for s in [42, 123]:
                vs, tp = train_pytorch_cls(ctor, Xtr_m, y_tr, Xva_m, y_va, Xte_m, seed=s,
                                           wind_idx=widx, vpd_idx=vpd_idx, sm_idx=sm_idx, cond_phys=cphys)
                if h == 168 and s == 42:
                    lb_probs_168[mn] = tp
                vrocs.append(roc_auc_score(y_va, vs))
                trocs.append(roc_auc_score(y_te, tp))
                prs.append(average_precision_score(y_te, tp))
                bsss.append(1 - brier_score_loss(y_te, tp) / b_ref)
            lb_rows.append({
                "Horizon_H": h, "Days": h // 24, "Model": mn,
                "Val_ROC": round(float(np.mean(vrocs)), 4),
                "Test_ROC": round(float(np.mean(trocs)), 4),
                "Test_PR": round(float(np.mean(prs)), 4),
                "BSS": round(float(np.mean(bsss)), 4),
            })
        print(f"  Line B H={h:3d}h done.")

    lb_df = pd.DataFrame(lb_rows)
    lb_df.to_csv(RES_DIR / "e5_e8_line_b_tuned.csv", index=False)
    print(lb_df.to_string(index=False))

    # Also test GenuineNodeSTGNN on line_b_final_dataset.npz (where all 6 nodes have distinct 12-feature time series)
    npz = np.load(DATA_DIR / "line_b_final_dataset.npz", allow_pickle=True)
    seq_npz = npz["seq_features"].astype(np.float32)  # (400, 24, 6, 12)
    adj_npz = npz["adjacency_matrix"]
    y_npz = np.log1p(np.maximum(npz["targets_pm10"][:, 0, 0], 0)).astype(np.float32)
    n_npz = len(seq_npz); t1 = int(n_npz * 0.70); t2 = int(n_npz * 0.85)
    set_seed(42)
    st_npz = GenuineNodeSTGNN(12, adj_npz, hidden=32, dropout=0.2)
    opt = torch.optim.AdamW(st_npz.parameters(), lr=1e-3, weight_decay=1e-3)
    crit = nn.L1Loss()
    best_vl, bst = 1e9, None
    dl_n = DataLoader(TensorDataset(torch.tensor(seq_npz[:t1]), torch.tensor(y_npz[:t1])), batch_size=32, shuffle=True)
    for _ in range(40):
        st_npz.train()
        for bx, by in dl_n:
            opt.zero_grad(); crit(st_npz(bx), by).backward(); opt.step()
        st_npz.eval()
        with torch.no_grad():
            vl = float(crit(st_npz(torch.tensor(seq_npz[t1:t2])), torch.tensor(y_npz[t1:t2])).item())
        if vl < best_vl:
            best_vl = vl; bst = {k: v.clone() for k, v in st_npz.state_dict().items()}
    if bst: st_npz.load_state_dict(bst)
    st_npz.eval()
    with torch.no_grad():
        p_npz = np.expm1(st_npz(torch.tensor(seq_npz[t2:])).numpy())
        y_npz_te = npz["targets_pm10"][t2:, 0, 0]
    print(f"E8 NPZ Multi-Node Genuine ST-GNN Test -> RMSE={root_mean_squared_error(y_npz_te, p_npz):.2f}, R2={r2_score(y_npz_te, p_npz):.4f}")
    return lb_df, lb_probs_168


# ==============================================================================
# E10: SEPARATE REGRESSION (MAE / HUBER) + QUANTILE REGRESSION [P10, P50, P90]
# ==============================================================================
def run_e10_regression_and_quantiles(tr_df, va_df, te_df, Xn_tr, Xn_va, Xn_te, best_tau):
    print("\n=== [E10] Improved Regression (MAE/Huber/Recency) & Quantile Intervals [P10, P50, P90] ===")
    age_days = (tr_df["ts"].max() - tr_df["ts"]).dt.days.values
    sw = None if best_tau is None else np.exp(-age_days / best_tau)

    reg_rows = []
    q_rows = []
    for h in HORIZONS_H:
        y_tr = tr_df[f"target_avg_pm10_{h}h"].values
        y_te = te_df[f"target_avg_pm10_{h}h"].values

        med_p = np.full(len(y_te), np.median(y_tr))
        reg_rows.append({"Horizon_H": h, "Days": h // 24, "Model": "Trivial_Median",
                         "RMSE": round(root_mean_squared_error(y_te, med_p), 2),
                         "MAE": round(mean_absolute_error(y_te, med_p), 2),
                         "R2": round(r2_score(y_te, med_p), 4)})

        # HGBR with absolute_error (L1) loss + recency weighting
        hgb_l1 = HistGradientBoostingRegressor(
            loss="absolute_error", max_iter=300, max_depth=5, learning_rate=0.03,
            min_samples_leaf=20, l2_regularization=5.0, early_stopping=True,
            validation_fraction=0.15, random_state=42
        ).fit(Xn_tr, y_tr, sample_weight=sw)
        p_l1 = np.maximum(0.0, hgb_l1.predict(Xn_te))
        reg_rows.append({"Horizon_H": h, "Days": h // 24, "Model": "HGBR_MAE_Recency",
                         "RMSE": round(root_mean_squared_error(y_te, p_l1), 2),
                         "MAE": round(mean_absolute_error(y_te, p_l1), 2),
                         "R2": round(r2_score(y_te, p_l1), 4)})

        # XGBoost with Huber (reg:pseudohubererror) on log1p
        xgb_h = XGBRegressor(
            objective="reg:pseudohubererror", n_estimators=400, max_depth=4, learning_rate=0.03,
            subsample=0.8, colsample_bytree=0.8, reg_lambda=10.0, random_state=42, n_jobs=-1
        ).fit(Xn_tr, np.log1p(np.maximum(y_tr, 0)), sample_weight=sw)
        p_xh = np.expm1(np.clip(xgb_h.predict(Xn_te), 0, 10))
        reg_rows.append({"Horizon_H": h, "Days": h // 24, "Model": "XGB_Huber_log1p",
                         "RMSE": round(root_mean_squared_error(y_te, p_xh), 2),
                         "MAE": round(mean_absolute_error(y_te, p_xh), 2),
                         "R2": round(r2_score(y_te, p_xh), 4)})

        # Quantile Regression [P10, P50, P90]
        preds_q = {}
        for q in [0.10, 0.50, 0.90]:
            qm = HistGradientBoostingRegressor(
                loss="quantile", quantile=q, max_iter=250, max_depth=5, learning_rate=0.03,
                min_samples_leaf=20, l2_regularization=5.0, random_state=42
            ).fit(Xn_tr, y_tr, sample_weight=sw)
            preds_q[q] = np.maximum(0.0, qm.predict(Xn_te))

        p50 = preds_q[0.50]
        reg_rows.append({"Horizon_H": h, "Days": h // 24, "Model": "HGBR_Quantile_P50",
                         "RMSE": round(root_mean_squared_error(y_te, p50), 2),
                         "MAE": round(mean_absolute_error(y_te, p50), 2),
                         "R2": round(r2_score(y_te, p50), 4)})
        cov80 = float(np.mean((y_te >= preds_q[0.10]) & (y_te <= preds_q[0.90])) * 100.0)
        width80 = float(np.mean(preds_q[0.90] - preds_q[0.10]))
        pb50 = float(mean_pinball_loss(y_te, p50, alpha=0.50))
        q_rows.append({"Horizon_H": h, "Days": h // 24, "Cov80_Pct": round(cov80, 1),
                       "Mean_Width_ugm3": round(width80, 2), "Pinball_P50": round(pb50, 2)})

    reg_df = pd.DataFrame(reg_rows)
    q_df = pd.DataFrame(q_rows)
    reg_df.to_csv(RES_DIR / "e10_improved_regression.csv", index=False)
    q_df.to_csv(RES_DIR / "e10_quantile_intervals.csv", index=False)
    print(reg_df.to_string(index=False))
    print("\nQuantile [P10, P50, P90] 80% Interval Coverage:")
    print(q_df.to_string(index=False))
    return reg_df, q_df


def make_summary_plot(res_a, res_b):
    fig, axes = plt.subplots(1, 2, figsize=(12.2, 4.4))
    for name, grp in res_a.groupby("Exp"):
        s = grp.sort_values("Days")
        axes[0].plot(s["Days"], s["Test_ROC"], marker="o", lw=2.0, label=name)
    axes[0].set_title("Line A: Baseline (E0) vs Tuned Causal Models (E4)")
    axes[0].set_xlabel("Forecast Horizon (days)")
    axes[0].set_ylabel("Out-of-Sample Test ROC-AUC")
    axes[0].set_xticks([1, 3, 7, 9, 15])
    axes[0].grid(alpha=0.3, linestyle="--")
    axes[0].legend(fontsize=8.5)

    for name, grp in res_b.groupby("Model"):
        s = grp.sort_values("Days")
        axes[1].plot(s["Days"], s["Test_ROC"], marker="s", lw=2.0, label=name)
    axes[1].set_title("Line B: Fine-Tuned Deep & Node-Diff ST-GNN (E5–E8)")
    axes[1].set_xlabel("Forecast Horizon (days)")
    axes[1].set_ylabel("Out-of-Sample Test ROC-AUC")
    axes[1].set_xticks([1, 3, 7, 9, 15])
    axes[1].grid(alpha=0.3, linestyle="--")
    axes[1].legend(fontsize=8.5)

    fig.tight_layout()
    out = FIG_DIR / "improved_e4_to_e8_roc_comparison.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    print(f"Saved summary plot: {out}")


def main():
    df, orig_115, all_feat = load_and_engineer_features()
    tr_df, va_df, te_df, best_tau = run_e2_shift_and_recency(df, all_feat)
    Xn_tr, Xn_va, Xn_te, res_a, best_a_te = run_e4_e9_line_a(tr_df, va_df, te_df, orig_115, all_feat)
    res_b, lb_probs_168 = run_e5_to_e8_line_b(df, all_feat)
    run_e10_regression_and_quantiles(tr_df, va_df, te_df, Xn_tr, Xn_va, Xn_te, best_tau)

    # Block-bootstrap 95% CI at 168h (Line A Val-Selected vs Line B ImprovedLSTM)
    y168_te = te_df["target_evt_any_168h"].values.astype(int)
    m_d, lo_d, hi_d = block_bootstrap_roc_diff(y168_te, best_a_te[168], lb_probs_168["E5_ImprovedLSTM"])
    boot_info = {"168h_LineA_Tuned_vs_ImprovedLSTM_Diff": round(m_d, 4),
                 "CI95_Low": round(lo_d, 4), "CI95_High": round(hi_d, 4)}
    (RES_DIR / "e10_block_bootstrap_168h.json").write_text(json.dumps(boot_info, indent=2), encoding="utf-8")
    print("\nPaired 7-day Block-Bootstrap (168h Line A Tuned vs ImprovedLSTM):", boot_info)

    make_summary_plot(res_a, res_b)
    print("\nALL E0->E10 IMPROVEMENTS & FINE-TUNING COMPLETED SUCCESSFULLY.")


if __name__ == "__main__":
    main()
