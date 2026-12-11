"""
stress_model.py - everything the backend needs to run the stress model (adaboost_w60_v1).

Input: one child's per-second readings with columns ts, hr_bpm, eda_us, temp_c, acc_mean_g, acc_max_g, acc_std_g.
Steps: from_db -> make_windows (60 s windows every 10 s) -> predict -> build_alerts (early / full),
and top_feature for each alert (which signal pushed the model towards stress, with an Arabic sentence).
"""
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
WIN_S, STEP_S = 60, 10

# database column -> model signal name
INPUT_COLS = {"hr": "hr_bpm", "eda": "eda_us", "temp": "temp_c",
              "acc_mean": "acc_mean_g", "acc_max": "acc_max_g", "acc_std": "acc_std_g"}
NOUN_AR = {"hr": "النبض", "eda": "العرق", "temp": "حرارة الجلد", "acc": "الحركة"}


def load(model_dir=HERE / "model"):
    """Load the trained model and its config."""
    cfg = json.loads((Path(model_dir) / "config.json").read_text(encoding="utf-8"))
    model = joblib.load(Path(model_dir) / cfg["model_file"])
    return model, cfg


def from_db(readings):
    """Rename sensor_reading columns to the model's signal names."""
    return readings.rename(columns={v: k for k, v in INPUT_COLS.items()})


def window_features(w):
    """The 18 features of one 60 s window (same code as cleaned_data/wesad_windows.ipynb)."""
    t = np.arange(len(w)) - (len(w) - 1) / 2
    f = {}
    for col in ["hr", "eda", "temp"]:
        y = w[col].to_numpy(float)
        f[f"{col}_mean"] = y.mean()
        f[f"{col}_std"] = y.std()
        f[f"{col}_min"] = y.min()
        f[f"{col}_max"] = y.max()
        f[f"{col}_slope"] = float(y @ t / (t @ t))      # same as np.polyfit(..., 1)[0]
    f["acc_std_mean"] = w["acc_std"].mean()
    f["acc_std_max"] = w["acc_std"].max()
    f["acc_peak"] = (w["acc_max"] - w["acc_mean"]).max()
    return f


def make_windows(sec):
    """Per-second readings of one child -> one row per 60 s window, every 10 s.
    Windows with a time gap or any NULL are skipped (no prediction for them)."""
    sec = sec.sort_values("ts").reset_index(drop=True)
    ts = pd.to_datetime(sec["ts"])
    rows = []
    for i in range(0, len(sec) - WIN_S + 1, STEP_S):
        w = sec.iloc[i:i + WIN_S]
        if (ts.iloc[i + WIN_S - 1] - ts.iloc[i]).total_seconds() != WIN_S - 1:
            continue
        if w[list(INPUT_COLS)].isna().any().any():
            continue
        rows.append({"window_start": ts.iloc[i],
                     "window_end": ts.iloc[i + WIN_S - 1] + pd.Timedelta(seconds=1),
                     **window_features(w)})
    return pd.DataFrame(rows)


def predict(model, cfg, windows):
    """Stress probability for every window."""
    return model.predict_proba(windows[cfg["features"]])[:, 1]


def _stump_votes(model, x):
    """Exact split of AdaBoost's score (same scale as model.decision_function):
    each stump asks about one feature and votes for (+) or against (-) stress."""
    W = model.estimator_weights_.sum()
    votes = []
    for est, w in zip(model.estimators_, model.estimator_weights_):
        tree = est.tree_
        f = int(tree.feature[0])
        if f < 0:                                        # stump without a split
            continue
        right = x[f] > tree.threshold[0]
        child = tree.children_right[0] if right else tree.children_left[0]
        pred = est.classes_[int(np.argmax(tree.value[child]))]
        votes.append((f, 2 * w / W * (1 if pred == 1 else -1), right))
    return votes


def describe(feature, higher):
    """Arabic sentence for the parent."""
    sig, stat = feature.split("_", 1)
    noun = NOUN_AR[sig]
    if sig == "acc":
        return "الحركة زادت" if higher else "الحركة قلّت"
    if stat == "std":
        return f"تغيّر سريع في {noun}" if higher else f"ثبات غير عادي في {noun}"
    if stat == "slope":
        return f"زيادة مستمرة في {noun}" if higher else f"نزول مستمر في {noun}"
    return f"{noun} أعلى من العادي" if higher else f"{noun} أقل من العادي"


def top_feature(model, cfg, window_row):
    """The feature whose stumps vote most for stress in this window, its direction and an Arabic sentence."""
    x = window_row[cfg["features"]].to_numpy(float)
    votes = _stump_votes(model, x)
    score = {}
    for f, v, _ in votes:
        score[f] = score.get(f, 0.0) + v
    best = max(score, key=score.get)
    stress_votes = [(abs(v), right) for f, v, right in votes if f == best and v > 0]
    higher = max(stress_votes)[1] if stress_votes else True
    name = cfg["features"][best]
    return {"top_feature": name, "direction": "high" if higher else "low",
            "text_ar": describe(name, higher), "score": round(score[best], 4)}


def build_alerts(windows, probs, cfg):
    """Database alert rules: windows >= threshold are merged when the gap is < merge_gap_s;
    an episode becomes 'early' at min_episode_s and 'full' at full_alert_s (same alert row)."""
    probs = np.asarray(probs)
    hit = windows.loc[probs >= cfg["stress_threshold"], ["window_start", "window_end"]].copy()
    hit["prob"] = probs[probs >= cfg["stress_threshold"]]
    eps = []
    for r in hit.sort_values("window_start").itertuples():
        if eps and (r.window_start - eps[-1]["end_ts"]).total_seconds() < cfg["merge_gap_s"]:
            eps[-1]["end_ts"] = max(eps[-1]["end_ts"], r.window_end)
            eps[-1]["peak_prob"] = max(eps[-1]["peak_prob"], r.prob)
        else:
            eps.append({"start_ts": r.window_start, "end_ts": r.window_end, "peak_prob": r.prob})
    out = []
    for e in eps:
        dur = (e["end_ts"] - e["start_ts"]).total_seconds()
        if dur < cfg["min_episode_s"]:
            continue
        full = dur >= cfg["full_alert_s"]
        e["alert_level"] = "full" if full else "early"
        e["escalated_at"] = e["start_ts"] + pd.Timedelta(seconds=cfg["full_alert_s"]) if full else pd.NaT
        out.append(e)
    return pd.DataFrame(out)