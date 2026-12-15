from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from app.db import transaction
from app.domain.reviews import name_match_score
from app.repositories.campaigns import cancel_campaign_jobs
from app.time_utils import utc_now

# Expire a day before the maximum so a daily cleanup can run before the limit.
GOOGLE_REVIEW_CACHE_DAYS = 29

STAR_RATINGS = {
    "ONE": 1,
    "TWO": 2,
    "THREE": 3,
    "FOUR": 4,
    "FIVE": 5,
}


def import_google_review(review: dict[str, Any]) -> dict[str, Any]:
    review_id = str(review.get("reviewId") or "").strip()
    if not review_id:
        raise ValueError("Google review is missing reviewId")
    reviewer = review.get("reviewer") or {}
    reviewer_name = str(reviewer.get("displayName") or "").strip() or None
    star_value = review.get("starRating")
    star_rating = STAR_RATINGS.get(str(star_value))
    created_at = _parse_datetime(review.get("createTime"))
    now = utc_now()
    if not created_at or not now - timedelta(days=GOOGLE_REVIEW_CACHE_DAYS) < created_at <= now:
        return {"match_status": "outside_cache_window"}

    with transaction() as connection:
        lock_google_review_matching(connection)
        cached = (
            connection.execute(
                text(
                    """
                INSERT INTO google_reviews (
                    google_review_id, reviewer_name, star_rating, review_created_at
                ) VALUES (
                    :review_id, :reviewer_name, :star_rating, :created_at
                )
                ON CONFLICT (google_review_id)
                DO UPDATE SET
                    reviewer_name = EXCLUDED.reviewer_name,
                    star_rating = EXCLUDED.star_rating,
                    review_created_at = EXCLUDED.review_created_at,
                    review_comment = NULL,
                    review_updated_at = NULL,
                    raw_payload = '{}'::jsonb,
                    updated_at = NOW()
                RETURNING campaign_id, match_status
                """
                ),
                {
                    "review_id": review_id,
                    "reviewer_name": reviewer_name,
                    "star_rating": star_rating,
                    "created_at": created_at,
                },
            )
            .mappings()
            .one()
        )
        if cached["match_status"] in {"matched", "ignored"}:
            return {
                "review_id": review_id,
                "match_status": cached["match_status"],
                "existing": True,
            }
        if not reviewer_name:
            if cached["match_status"] == "candidate":
                _set_review_match(connection, review_id, None, "unmatched", None)
            return {"review_id": review_id, "match_status": "unmatched"}

        candidates = (
            connection.execute(
                text(
                    """
                SELECT id, customer_name, created_at
                FROM review_campaigns
                WHERE status IN ('active', 'completed')
                  AND created_at BETWEEN :window_start AND :window_end
                ORDER BY created_at DESC, id DESC
                """
                ),
                {
                    "window_start": created_at - timedelta(days=45),
                    "window_end": created_at + timedelta(days=1),
                },
            )
            .mappings()
            .all()
        )
        scored = [
            (name_match_score(candidate["customer_name"], reviewer_name), candidate)
            for candidate in candidates
        ]
        strong = [(score, candidate) for score, candidate in scored if score == 1.0]
        if len(strong) == 1:
            campaign_id = int(strong[0][1]["id"])
            confirmed = connection.execute(
                text(
                    """
                    UPDATE review_campaigns
                    SET status = 'confirmed', confirmed_at = COALESCE(confirmed_at, NOW()),
                        updated_at = NOW()
                    WHERE id = :campaign_id AND status IN ('active', 'completed')
                    """
                ),
                {"campaign_id": campaign_id},
            )
            if confirmed.rowcount:
                _set_review_match(connection, review_id, campaign_id, "matched", 0.950)
                cancel_campaign_jobs(campaign_id, "matched Google review", connection=connection)
                return {
                    "review_id": review_id,
                    "match_status": "matched",
                    "campaign_id": campaign_id,
                }

        candidate_scores = [(score, candidate) for score, candidate in scored if score >= 0.5]
        if candidate_scores:
            best_score, best_candidate = max(candidate_scores, key=lambda item: item[0])
            _set_review_match(
                connection, review_id, int(best_candidate["id"]), "candidate", round(best_score, 3)
            )
            return {
                "review_id": review_id,
                "match_status": "candidate",
                "campaign_id": int(best_candidate["id"]),
            }
        if cached["match_status"] == "candidate":
            _set_review_match(connection, review_id, None, "unmatched", None)
        return {"review_id": review_id, "match_status": "unmatched"}


def _set_review_match(
    connection, review_id: str, campaign_id: int | None, status: str, confidence: float | None
) -> None:
    connection.execute(
        text(
            """
            UPDATE google_reviews
            SET campaign_id = :campaign_id, match_status = :status,
                match_confidence = :confidence, updated_at = NOW()
            WHERE google_review_id = :review_id
            """
        ),
        {
            "campaign_id": campaign_id,
            "status": status,
            "confidence": confidence,
            "review_id": review_id,
        },
    )


def expire_google_review_cache() -> int:
    with transaction() as connection:
        result = connection.execute(
            text(
                """
                DELETE FROM google_reviews
                WHERE LEAST(imported_at, COALESCE(review_created_at, imported_at)) <=
                      NOW() - (:days * INTERVAL '1 day')
                """
            ),
            {"days": GOOGLE_REVIEW_CACHE_DAYS},
        )
        return int(result.rowcount or 0)


def lock_google_review_matching(connection) -> None:
    # Serialize updates to the review and campaign tables.
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('google-review-matching'))"))


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None
