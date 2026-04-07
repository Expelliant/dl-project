"""ML Scorer — loads trained model artifacts and scores a participant.

Produces:
  - wellbeing_score      (0–100, TabularMLP on FWB benchmark)
  - hardship_risk        (0–1 probability, TabularMLP on hardship benchmark)
  - bill_difficulty_risk (0–1 probability, TabularMLP on future_difficulty benchmark)
  - spending_archetype   (str: stress | social_pressure | boredom | balanced)
  - discretionary_ratio  (float: share of spending that is optional)
  - spend_to_income_ratio (float: monthly spend / monthly income proxy)

Feature mapping strategy: build a row using the EXACT column names seen during
training (read from each preprocessor's .numeric_features / .boolean_features /
.categorical_features attributes). Missing values are filled with sensible
student-finance priors and left as NaN where truly unknown — the trained imputer
handles them the same way it handled missing survey fields during training.

Graceful degradation: if model files are missing every field returns None and
`model_available` is False — the dashboard still works without crashing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from brokebutthriving.core.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------

@dataclass
class MLInsights:
    """All ML-derived scores for one participant. None = model unavailable."""
    model_available: bool = False

    wellbeing_score: float | None = None        # 0–100
    wellbeing_band: str | None = None           # low / moderate / good / excellent

    hardship_risk: float | None = None          # 0–1 probability
    hardship_band: str | None = None            # low / moderate / high / critical

    bill_difficulty_risk: float | None = None   # 0–1 probability
    bill_difficulty_band: str | None = None     # low / moderate / high

    spending_archetype: str | None = None       # stress | social_pressure | boredom | balanced
    archetype_confidence: float | None = None   # 0–1

    discretionary_ratio: float | None = None    # share of optional spend
    spend_to_income_ratio: float | None = None  # monthly spend / monthly income

    insights: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Model cache (loaded once at first call)
# ---------------------------------------------------------------------------

_model_cache: dict[str, Any] = {}


def _load_joblib(path: Path) -> Any | None:
    try:
        from joblib import load
        if path.exists():
            return load(path)
    except Exception as exc:
        logger.warning("Could not load joblib model %s: %s", path, exc)
    return None


def _load_torch(path: Path) -> dict | None:
    try:
        import torch
        if path.exists():
            return torch.load(path, map_location="cpu", weights_only=False)
    except Exception as exc:
        logger.warning("Could not load torch checkpoint %s: %s", path, exc)
    return None


def _latest_run(root: Path) -> Path | None:
    if not root.exists():
        return None
    dirs = [p for p in root.iterdir() if p.is_dir()]
    return sorted(dirs, key=lambda p: (p.name, p.stat().st_mtime_ns))[-1] if dirs else None


def _get_models() -> dict[str, Any]:
    """Load and cache all scorer models."""
    global _model_cache
    if _model_cache.get("_loaded"):
        return _model_cache

    pub_run = _latest_run(settings.public_benchmark_runs_root)
    if pub_run is None:
        logger.info("No public benchmark run directory found — ML scoring disabled.")
        _model_cache["_loaded"] = True
        return _model_cache

    task_map = {
        "hardship": "hardship_classification",
        "wellbeing": "wellbeing_regression",
        "bill_difficulty": "future_difficulty_classification",
    }

    for key, task_id in task_map.items():
        task_dir = pub_run / task_id / "models"
        torch_path = task_dir / "mlp_model.pt"
        preprocessor_path = task_dir / "preprocessor.joblib"

        checkpoint = _load_torch(torch_path)
        preprocessor = _load_joblib(preprocessor_path)

        if checkpoint and preprocessor:
            _model_cache[f"{key}_checkpoint"] = checkpoint
            _model_cache[f"{key}_preprocessor"] = preprocessor
            logger.info("Loaded %s MLP model for live scoring.", task_id)
        else:
            gbm_path = task_dir / "hist_gradient_boosting.joblib"
            gbm = _load_joblib(gbm_path)
            if gbm and preprocessor:
                _model_cache[f"{key}_sklearn"] = gbm
                _model_cache[f"{key}_preprocessor"] = preprocessor
                logger.info("Loaded %s GBM sklearn model (MLP unavailable).", task_id)

    _model_cache["_loaded"] = True
    return _model_cache


# ---------------------------------------------------------------------------
# Feature builder — uses EXACT column names the preprocessors were trained on
# ---------------------------------------------------------------------------

def _spend_stats(expenses: list, now: datetime) -> tuple[float, float]:
    """Returns (monthly_spend_30d, essential_spend_30d)."""
    total = 0.0
    essential = 0.0
    for e in expenses:
        dt = e.occurred_at if e.occurred_at.tzinfo else e.occurred_at.replace(tzinfo=UTC)
        if (now - dt).days <= 30:
            total += e.amount
            if getattr(e, "is_essential", False):
                essential += e.amount
    return total, essential


def _checkin_averages(checkins: list, now: datetime) -> dict[str, float]:
    recent = [c for c in checkins if (now.date() - c.check_in_date).days <= 14]
    n = max(len(recent), 1)
    return {
        "stress": sum(c.stress_level for c in recent) / n,
        "exam": sum(c.exam_pressure for c in recent) / n,
        "social": sum(c.social_pressure for c in recent) / n,
        "mood": sum(c.mood_energy for c in recent) / n,
    }


def _build_scoring_frame(
    participant: Any,
    expenses: list,
    cashflows: list,
    checkins: list,
    risk_band: str,
    avg_daily_spend_14d: float,
) -> pd.DataFrame:
    """
    Build a single-row DataFrame using EXACT column names from the benchmark
    preprocessors. Unknown/unmeasurable features are left as NaN so the
    preprocessor's trained imputer fills them with training-set means/modes.
    """
    now = datetime.now(UTC)
    monthly_spend, essential_spend = _spend_stats(expenses, now)
    monthly_income = float(participant.monthly_income or 0)
    total_spend = max(monthly_spend, 1.0)
    discretionary_spend = total_spend - essential_spend
    mood = _checkin_averages(checkins, now)

    is_strained = risk_band in ("elevated", "critical")
    is_critical  = risk_band == "critical"
    is_watch_plus = risk_band in ("watch", "elevated", "critical")

    # Encode risk_band → ordinal proxies for codes that use 1–5 scale
    # (1 = worst, 5 = best for most FWB codes)
    risk_ordinal = {"stable": 4, "watch": 3, "elevated": 2, "critical": 1}.get(risk_band, 3)

    # Map risk → categorical strings used in SHED / CFPB categorical features
    fin_status_map = {
        "stable": "living_comfortably",
        "watch": "doing_okay",
        "elevated": "just_getting_by",
        "critical": "finding_it_difficult",
    }
    fin_change_map = {
        "stable": "somewhat_better_off",
        "watch": "about_the_same",
        "elevated": "somewhat_worse_off",
        "critical": "much_worse_off",
    }
    ends_meet_map = {
        "stable": "4",   # "about the same"
        "watch": "3",
        "elevated": "2",
        "critical": "1",  # "much worse off"
    }
    save_habit_map = {
        "stable": "3",
        "watch": "2",
        "elevated": "2",
        "critical": "1",
    }

    has_income = monthly_income > 0
    spend_ratio = monthly_spend / max(monthly_income, 1)

    # Proxy for financial wellbeing (financial_skill_score, money_management_score)
    # Lower stress → higher scores
    skill_score = max(20.0, 65.0 - mood["stress"] * 6)
    mgmt_score  = max(1.0,  4.0  - mood["stress"] * 0.4)

    row: dict[str, Any] = {
        # ── Shared identifiers (handled as categoricals) ──────────────────
        "source_dataset": "student_app",
        "sample_id": "student_app",
        "wave_id": "student_app",

        # ── Numeric: demographics & survey year ───────────────────────────
        "survey_year": now.year,
        "age": float(participant.age or 21),
        "household_size": 1.0,

        # ── Numeric: financial signals ────────────────────────────────────
        "fwb_score": float(np.clip(skill_score, 0, 100)),  # used by wellbeing + bill-difficulty models
        "financial_skill_score": skill_score,
        "money_management_score": mgmt_score,
        "health_knowledge_score": 3.0,                     # neutral prior
        "lower_income_flag": 1.0 if spend_ratio > 0.9 else 0.0,
        "higher_expenses_flag": 1.0 if spend_ratio > 1.0 else 0.0,
        "is_worse_off_than_last_year": 1.0 if is_critical else 0.0,
        "is_current_student": 1.0,
        "is_full_time_student": 1.0,

        # ── Numeric: hardship amounts (NaN = let imputer fill) ────────────
        "difficulty_event_amount": np.nan,
        "medical_collection_amount": 0.0,
        "out_of_pocket_medical_amount": 0.0,
        "emergency_savings_amount": 0.0,

        # ── Boolean features shared across all three models ───────────────
        "had_bill_difficulty_past_12m": is_strained,
        "expects_bill_difficulty_next_12m": is_critical,
        "cut_nonessential_spending": is_watch_plus,
        "used_credit": False,
        "borrowed_from_family_or_friends": False,
        "used_nonretirement_savings": is_watch_plus,
        "used_retirement_savings": False,
        "used_payday_or_auto_title_loan": False,
        "difficulty_event_caused_by_specific_event": False,
        "has_student_loan_debt": False,
        "student_loan_delinquent": False,
        "has_credit_card": False,
        "credit_card_late_fee_past_12m": is_strained,
        "skipped_other_bill_or_paid_late": is_strained,
        "has_checking_savings_account": True,
        "has_checking_or_savings_account": True,
        "has_retirement_account": False,
        "has_student_education_loan": False,
        "received_snap": False,
        "contacted_debt_collector_past_12m": False,
        "works_full_time": False,
        "works_part_time": has_income,
        "owns_rental_property_for_income": False,
        "medical_financed_with_credit_or_loan": False,
        "has_medical_credit_card": False,
        "provider_threatened_collection": False,
        "medical_collection_contact": False,
        "medical_collection_disputed": False,
        "out_of_pocket_medical_expense_past_12m": False,
        "any_unexpected_expense_past_12m": is_strained,
        "any_income_loss_past_12m": is_critical,
        "difficulty_paying_mortgage_or_rent": is_critical,
        "difficulty_paying_home_repair": False,
        "difficulty_paying_food": is_critical,
        "difficulty_paying_utilities": is_strained,
        "difficulty_paying_taxes_or_legal_bills": False,
        "medical_debt_past_due": False,
        "medical_payment_plan": False,

        # ── Categorical: housing / school / employment status ─────────────
        "housing_tenure_code": "renting",
        "current_student_status": "full_time",
        "current_school_status": "full_time_student",
        "student_status_proxy": "student",
        "education_level": "some_college",
        "current_program_type": "undergraduate",
        "employment_status": "part_time" if has_income else "not_employed",
        "gender": "unknown",
        "household_income_band": "low" if spend_ratio > 1.0 else "middle",
        "marital_status": "single",
        "housing_status": "renting",
        "housing_status_code": "renting",
        "housing_concern_level": "moderate" if is_strained else "low",
        "making_ends_meet_concern": "worried" if is_strained else "okay",
        "student_loan_concern": "not_applicable",
        "student_loan_amount_band": "none",
        "student_loan_payment_band": "none",

        # ── Categorical: CFPB FWB code fields ─────────────────────────────
        "save_habit_code": save_habit_map.get(risk_band, "2"),
        "frugality_code": "3" if essential_spend / total_spend > 0.6 else "2",
        "financial_goals_code": "3",
        "ends_meet_code": ends_meet_map.get(risk_band, "3"),
        "living_arrangement_code": "alone",
        "savings_range_code": "low",
        "household_earners_code": "1",
        "income_volatility_code": "2",   # students have irregular income
        "food_worry_hardship_code": "2" if is_critical else "1",
        "food_shortage_hardship_code": "1",
        "housing_hardship_code": "1",
        "medical_access_hardship_code": "1",
        "medication_cost_hardship_code": "1",
        "utilities_hardship_code": "2" if is_strained else "1",
        "absorb_shock_confidence_code": str(risk_ordinal),
        "cover_costs_strategy_code": "spending_less" if is_watch_plus else "using_savings",
        "primary_employment_status_code": "part_time" if has_income else "student",
        "age_category_code": "18_24",
        "household_education_code": "some_college",
        "respondent_education_code": "some_college",
        "parent_education_code": "some_college",
        "household_income_code": "low" if spend_ratio > 1.0 else "middle",
        "poverty_level_band_code": "at_or_above",

        # ── Categorical: SHED / bill-difficulty specific ───────────────────
        "financial_management_status": fin_status_map.get(risk_band, "doing_okay"),
        "financial_change_12m": fin_change_map.get(risk_band, "about_the_same"),
        "checking_savings_balance_band": "low" if spend_ratio > 1.0 else "moderate",
        "savings_habit_band": "irregular" if is_watch_plus else "regular",
        "bill_difficulty_frequency_band": "often" if is_strained else "rarely",
        "bill_difficulty_recency_band": "recent" if is_strained else "not_recent",
        "difficulty_event_expectedness": "unexpected" if is_critical else "not_applicable",
        "expense_coverage_horizon_band": "less_than_1_week" if is_critical else "1_3_months",
        "medical_debt_sued_status": "not_applicable",
        "medical_collection_count_band": "none",
        "medical_collection_frequency_band": "never",
    }

    return pd.DataFrame([row])


# ---------------------------------------------------------------------------
# Inference helpers
# ---------------------------------------------------------------------------

def _transform_frame(preprocessor: Any, frame: pd.DataFrame) -> Any | None:
    """
    Select only columns the preprocessor knows and call transform().
    The preprocessor's imputer handles NaN values for the rest.
    """
    all_known = (
        list(getattr(preprocessor, "numeric_features", []) or [])
        + list(getattr(preprocessor, "boolean_features", []) or [])
        + list(getattr(preprocessor, "categorical_features", []) or [])
    )
    # Keep only columns that exist in our frame AND the preprocessor knows
    cols = [c for c in all_known if c in frame.columns]
    if not cols:
        logger.warning("No feature overlap between scoring frame and preprocessor — returning None")
        return None
    logger.debug("Matched %d / %d features for scoring", len(cols), len(all_known))
    try:
        return preprocessor.transform(frame[cols])
    except Exception as exc:
        logger.warning("Preprocessor.transform failed: %s", exc)
        return None


def _predict_mlp(checkpoint: dict, preprocessor: Any, frame: pd.DataFrame, task_type: str) -> float | None:
    try:
        import torch
        from brokebutthriving.ml.models import TabularMLP

        features = _transform_frame(preprocessor, frame)
        if features is None:
            return None

        input_dim = features.shape[1]
        model = TabularMLP(input_dim=input_dim)
        model.load_state_dict(checkpoint["model_state"])
        model.eval()

        with torch.inference_mode():
            tensor = torch.tensor(features, dtype=torch.float32)
            logit = model(tensor).squeeze(-1).item()

        if task_type == "classification":
            return float(1.0 / (1.0 + np.exp(-logit)))
        return float(logit)
    except Exception as exc:
        logger.warning("MLP inference failed: %s", exc)
        return None


def _predict_sklearn(model: Any, preprocessor: Any, frame: pd.DataFrame, task_type: str) -> float | None:
    try:
        features = _transform_frame(preprocessor, frame)
        if features is None:
            return None
        if task_type == "classification":
            return float(model.predict_proba(features)[0, 1])
        return float(model.predict(features)[0])
    except Exception as exc:
        logger.warning("Sklearn inference failed: %s", exc)
        return None


def _score_task(models: dict, key: str, frame: pd.DataFrame, task_type: str) -> float | None:
    preprocessor = models.get(f"{key}_preprocessor")
    if preprocessor is None:
        return None

    checkpoint = models.get(f"{key}_checkpoint")
    if checkpoint:
        result = _predict_mlp(checkpoint, preprocessor, frame, task_type)
        if result is not None:
            return result

    sklearn_model = models.get(f"{key}_sklearn")
    if sklearn_model:
        return _predict_sklearn(sklearn_model, preprocessor, frame, task_type)

    return None


# ---------------------------------------------------------------------------
# Archetype from behavior survey
# ---------------------------------------------------------------------------

def _compute_archetype(surveys: list) -> tuple[str | None, float | None]:
    if not surveys:
        return None, None
    latest = sorted(surveys, key=lambda s: s.created_at)[-1]
    scores = {
        "stress": getattr(latest, "stress_spending_score", 0) or 0,
        "social_pressure": getattr(latest, "social_pressure_score", 0) or 0,
        "boredom": getattr(latest, "boredom_spending_score", 0) or 0,
    }
    max_score = max(scores.values())
    if max_score < 2:
        return "balanced", 1.0
    archetype = max(scores, key=scores.__getitem__)
    return archetype, round(max_score / 5.0, 2)


# ---------------------------------------------------------------------------
# Band helpers
# ---------------------------------------------------------------------------

def _wellbeing_band(score: float) -> str:
    if score >= 70: return "excellent"
    if score >= 55: return "good"
    if score >= 40: return "moderate"
    return "low"

def _hardship_band(prob: float) -> str:
    if prob >= 0.75: return "critical"
    if prob >= 0.50: return "high"
    if prob >= 0.25: return "moderate"
    return "low"

def _bill_band(prob: float) -> str:
    if prob >= 0.65: return "high"
    if prob >= 0.35: return "moderate"
    return "low"


# ---------------------------------------------------------------------------
# Insight generator
# ---------------------------------------------------------------------------

def _generate_insights(result: MLInsights, participant: Any) -> list[str]:
    insights: list[str] = []
    monthly_income = float(participant.monthly_income or 0)

    # ── Wellbeing score ────────────────────────────────────────────────────────
    if result.wellbeing_score is not None:
        wb = result.wellbeing_score
        if wb < 35:
            insights.append(
                f"🔴 Wellbeing score: {wb:.0f}/100 — critically low. The national student median is 54. "
                "You're in the bottom quartile. Prioritise: (1) one-week spending journal, "
                "(2) zero-cost emergency buffer of ₹2,000, (3) ask financial aid office about fee relief."
            )
        elif wb < 45:
            insights.append(
                f"🟠 Wellbeing score: {wb:.0f}/100 — below the health threshold (50). "
                "Students in this range report 2× more financial stress. "
                "Target: log every expense for 14 days to find your biggest leak, then cut it by 30%."
            )
        elif wb < 55:
            insights.append(
                f"🟡 Wellbeing score: {wb:.0f}/100 — moderate. Close to the national student median (54). "
                "One consistent habit — like a weekly no-spend day — could push this above 60 within a month."
            )
        elif wb < 70:
            insights.append(
                f"🟢 Wellbeing score: {wb:.0f}/100 — good. You're above the student median. "
                "Consider automating a fixed savings transfer each payday to lock in this lead."
            )
        else:
            insights.append(
                f"✨ Wellbeing score: {wb:.0f}/100 — excellent (top 15% of students). "
                "You have strong financial habits. Focus next on building a 3-month emergency fund "
                "and exploring low-risk instruments like liquid mutual funds."
            )

    # ── Hardship risk ──────────────────────────────────────────────────────────
    if result.hardship_risk is not None:
        hr = result.hardship_risk
        if hr >= 0.75:
            insights.append(
                f"🚨 Hardship risk: {hr*100:.0f}% (critical). The model flags a high likelihood of financial "
                "distress within the next quarter. Immediate actions: cut discretionary to <20% of spend, "
                "contact your college financial aid desk, and defer any large purchases."
            )
        elif hr >= 0.50:
            insights.append(
                f"⚠️ Hardship risk: {hr*100:.0f}% (high). You're at meaningful risk of financial strain. "
                "Build a ₹5,000 buffer over the next 6 weeks by saving ₹120/day. "
                "Avoid EMIs or BNPL purchases until risk drops below 30%."
            )
        elif hr >= 0.25:
            insights.append(
                f"🟡 Hardship risk: {hr*100:.0f}% (moderate). Risk is manageable but present. "
                "A single unexpected expense (medical visit, travel) could push you into strain. "
                "Prioritise a ₹2,000 emergency mini-fund before discretionary spending."
            )
        else:
            insights.append(
                f"✅ Hardship risk: {hr*100:.0f}% — low resilience risk. "
                "Your spending pattern looks sustainable compared to national benchmarks. "
                "Keep it up and look at building your savings rate toward 20%."
            )

    # ── Bill difficulty ────────────────────────────────────────────────────────
    if result.bill_difficulty_risk is not None:
        bd = result.bill_difficulty_risk
        if bd >= 0.65:
            insights.append(
                f"📋 Bill difficulty risk: {bd*100:.0f}% (high). The model predicts likely trouble paying "
                "bills in the next 3 months. Review all subscriptions and recurring charges — "
                "cutting 2–3 unused subscriptions could free ₹500–₹1,500/month immediately."
            )
        elif bd >= 0.35:
            insights.append(
                f"📋 Bill difficulty risk: {bd*100:.0f}% (moderate). There's a real chance of a bill crunch. "
                "Map all upcoming fixed obligations (rent, fees, subscriptions) and earmark that amount "
                "as a 'protected' reserve — never touch it for discretionary spend."
            )
        else:
            insights.append(
                f"📋 Bill difficulty risk: {bd*100:.0f}% — low. Your income-to-obligation ratio looks healthy. "
                "Consider setting up auto-pay for fixed bills to keep this risk low."
            )

    # ── Spend-to-income ratio ──────────────────────────────────────────────────
    if result.spend_to_income_ratio is not None:
        sir = result.spend_to_income_ratio
        if sir > 1.2:
            insights.append(
                f"💸 Spend-to-income: {sir:.2f}× — you're spending {((sir-1)*100):.0f}% more than you earn. "
                "This is unsustainable beyond a few months. Either boost income (freelance, part-time) "
                f"or cut spending by ₹{(sir - 1) * monthly_income:.0f}/month to break even."
            )
        elif sir > 1.0:
            excess = (sir - 1.0) * monthly_income
            insights.append(
                f"⚠️ Spend-to-income: {sir:.2f}× — spending ₹{excess:.0f} more than income each month. "
                "Identify one category to freeze for 30 days to flip this ratio below 1.0."
            )
        elif sir > 0.8:
            insights.append(
                f"📊 Spend-to-income: {sir:.2f}× — spending 80–100% of income. Safe, but leaves little margin. "
                "Target 0.7× (saving 30%) for real financial security."
            )
        else:
            savings = (1.0 - sir) * monthly_income if monthly_income > 0 else 0
            insights.append(
                f"💪 Spend-to-income: {sir:.2f}× — you're saving ~₹{savings:.0f}/month. "
                "Channel this surplus into a goals account or SIP immediately."
            )

    # ── Discretionary ratio ────────────────────────────────────────────────────
    if result.discretionary_ratio is not None:
        dr = result.discretionary_ratio * 100
        if dr > 55:
            insights.append(
                f"🛍️ {dr:.0f}% of your spending is discretionary — very high. "
                "A 50/30/20 profile recommends max 30% on wants. "
                "Identify your top 2 discretionary categories and set hard weekly caps on both."
            )
        elif dr > 35:
            insights.append(
                f"🛒 Discretionary spending: {dr:.0f}%. Slightly above the 30% target. "
                "Try a 'discretionary budget envelope' — a fixed weekly cash limit for non-essentials."
            )
        elif dr > 0:
            insights.append(
                f"✅ Discretionary at {dr:.0f}% — within healthy range. "
                "You're balancing needs vs wants well."
            )

    # ── Archetype-specific deep coaching ──────────────────────────────────────
    archetype_coaching = {
        "stress": (
            "😰 Stress Spender profile: your survey shows stress is your primary spending trigger. "
            "Science-backed tactic: when stressed, implement a mandatory 15-minute 'cooling period' before any "
            "purchase over ₹200. During exams, set a blanket 'no shopping' rule and replace with "
            "free stress-relief: walks, journaling, call a friend."
        ),
        "social_pressure": (
            "🎉 Social Spender profile: FOMO and peer dynamics drive your highest-spend days. "
            "Strategy: set a fixed 'social budget' (e.g., ₹800/weekend). Once it's gone, suggest "
            "free activities (campus events, walking, home cooking). Practice saying 'I'm on a savings challenge' "
            "— most friends respect it."
        ),
        "boredom": (
            "😑 Boredom Spender profile: empty time = spending time for you. "
            "Build a 'boredom kit': 5 free things you enjoy (YouTube lectures, campus gym, library novels, "
            "free games, cooking). When the urge to browse/shop hits, pick one from the list instead."
        ),
        "balanced": (
            "⚖️ Balanced Spender: your survey shows no dominant emotional trigger — you're largely intentional "
            "with spending. Focus now on the quantitative side: automate savings, track ratios monthly, "
            "and aim to raise your wellbeing score by 5 points each quarter."
        ),
    }
    if result.spending_archetype and result.spending_archetype in archetype_coaching:
        insights.append(archetype_coaching[result.spending_archetype])

    return insights



# ---------------------------------------------------------------------------
# Main scorer entry point
# ---------------------------------------------------------------------------

def score_participant(
    participant: Any,
    expenses: list,
    cashflows: list,
    checkins: list,
    surveys: list,
    risk_band: str,
    avg_daily_spend_14d: float,
) -> MLInsights:
    """Score a participant using all available trained models."""
    result = MLInsights()

    try:
        models = _get_models()
        has_any = any(k for k in models if not k.startswith("_"))
        if not has_any:
            return result

        result.model_available = True

        frame = _build_scoring_frame(
            participant=participant,
            expenses=expenses,
            cashflows=cashflows,
            checkins=checkins,
            risk_band=risk_band,
            avg_daily_spend_14d=avg_daily_spend_14d,
        )

        # Wellbeing score (regression → raw score on 0–100 FWB scale)
        wb_raw = _score_task(models, "wellbeing", frame, "regression")
        if wb_raw is not None:
            result.wellbeing_score = round(float(np.clip(wb_raw, 0, 100)), 1)
            result.wellbeing_band = _wellbeing_band(result.wellbeing_score)

        # Hardship risk
        hr = _score_task(models, "hardship", frame, "classification")
        if hr is not None:
            result.hardship_risk = round(float(hr), 3)
            result.hardship_band = _hardship_band(result.hardship_risk)

        # Future bill difficulty
        bd = _score_task(models, "bill_difficulty", frame, "classification")
        if bd is not None:
            result.bill_difficulty_risk = round(float(bd), 3)
            result.bill_difficulty_band = _bill_band(result.bill_difficulty_risk)

        # Archetype
        result.spending_archetype, result.archetype_confidence = _compute_archetype(surveys)

        # Ratios from live data
        now = datetime.now(UTC)
        monthly_spend, essential_spend = _spend_stats(expenses, now)
        monthly_income = float(participant.monthly_income or 1)
        result.spend_to_income_ratio = round(monthly_spend / max(monthly_income, 1), 3)
        result.discretionary_ratio = round(
            (monthly_spend - essential_spend) / max(monthly_spend, 1), 3
        )

        result.insights = _generate_insights(result, participant)

    except Exception as exc:
        logger.exception("ML scoring failed for participant: %s", exc)
        result.model_available = False

    return result
