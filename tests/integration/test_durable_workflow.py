import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from requests.exceptions import RetryError
from sqlalchemy import text

from app import create_app, workers
from app.config import AppConfig
from app.db import transaction
from app.domain.jobs import provider_status_rank
from app.repositories.campaigns import (
    RECENT_SERVICE_DELIVERY,
    create_completed_service_workflow,
    enqueue_completed_service_from_recent_delivery,
)
from app.repositories.events import claim_inbound_events, store_inbound_event
from app.repositories.google_reviews import expire_google_review_cache, import_google_review
from app.repositories.jobs import (
    claim_message_jobs,
    mark_accepted,
    mark_sending,
    record_provider_event,
    retry_dead_or_failed_job,
)
from app.repositories.preferences import is_suppressed, save_preference
from app.repositories.service_notices import (
    cancel_service_notice_campaign,
    enqueue_service_notice_campaign,
    service_notice_candidate_page,
    service_notice_candidates,
)
from app.repositories.state import baseline_completed_jobs, processed_job_ids
from app.services.poolbrain import PoolBrainRateLimited
from app.time_utils import utc_now
from app.workers import sync_google_reviews_if_due

pytestmark = pytest.mark.integration


def test_processed_job_lookup_keeps_unseen_ids_eligible() -> None:
    baseline_completed_jobs([{"RecordID": 9_000_000_001, "CustomerId": 1}])
    assert processed_job_ids({9_000_000_001, 9_000_000_002}) == {9_000_000_001}
    assert processed_job_ids(set()) == set()


def test_rate_limited_alert_defers_without_spending_its_attempt_budget(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    config = AppConfig.from_environment()
    rate_limit = PoolBrainRateLimited("600")

    def raise_rate_limit(*_):
        raise rate_limit

    monkeypatch.setattr(workers, "_process_poolbrain_event", raise_rate_limit)
    row_id, _ = store_inbound_event(
        provider="poolbrain",
        event_type="alert.triggered",
        external_id="rate-limited-alert",
        payload={},
        payload_sha256="digest",
        max_attempts=1,
    )
    assert workers.process_inbound_events(config) == {
        "claimed": 1, "completed": 0, "failed": 0, "rate_limited": 1,
    }
    assert workers.process_inbound_events(config)["claimed"] == 0
    with transaction() as connection:
        saved = connection.execute(
            text("SELECT status, attempt_count, next_attempt_at FROM inbound_events WHERE id=:id"),
            {"id": row_id},
        ).one()
    assert tuple(saved) == ("retry", 0, rate_limit.retry_at)


@pytest.mark.parametrize("legacy_envelope", [False, True])
@pytest.mark.parametrize("active_status", ["Open", "Confirm"])
@pytest.mark.parametrize(
    ("alert_name", "alert_type", "message_kind"),
    [
        ("Water Level Low", "WaterLevelLow", "water_level_low"),
        ("No Access", "NoAccess", "no_access"),
        ("Dog out", "DogOut", "dog_out"),
    ],
)
def test_signed_alert_queues_each_eligible_channel_once(
    monkeypatch, legacy_envelope, active_status, alert_name, alert_type, message_kind
) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("OUTLOOK_SEND_ENABLED", "true")
    secret = b"test-poolbrain-secret"
    monkeypatch.setenv("POOLBRAIN_WEBHOOK_SIGNING_SECRET", secret.decode())
    config = AppConfig.from_environment()
    client = create_app({"TESTING": True}).test_client()
    phone = "+18135550123"
    email = "pool-customer@example.com"
    customers = {
        1: {"CustomerName": "Test <Customer>", "Phone": phone, "Email": email},
        2: {
            "CustomerName": "Email Only",
            "Contacts": [{"IsPrimary": True, "Email": "primary@example.com"}],
        },
        3: {"CustomerName": "Opted Out", "Phone": "+18135550124", "Email": email},
    }
    monkeypatch.setattr(workers, "PoolBrainClient", lambda: SimpleNamespace(customer=customers.get))
    save_preference("sms", "+18135550124", True, "test", "stop")

    jobs = [
        {
            "JobID": 200 + customer,
            "CustomerID": customer,
            "AlertCategories": [{
                "IssueReport": [
                    {"AlertName": "Repair Needed", "alertId": 300 + customer, "status": "Open"},
                    {"AlertName": alert_name, "alertId": 400 + customer, "status": "Closed"},
                ],
                "CustomAlert": [
                    {"AlertName": name, "alertId": 500 + customer, "status": active_status},
                ],
            }],
        }
        for customer, name in ((1, alert_name), (2, alert_type), (3, alert_name))
    ]
    for event_id in ("first-delivery", "second-delivery", "first-delivery"):
        body = json.dumps({
            "id": event_id,
            "event": "alert.triggered",
            "data": {"data": jobs} if legacy_envelope else jobs,
        }).encode()
        signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
        response = client.post(
            "/webhooks/poolbrain", data=body, content_type="application/json",
            headers={"X-Webhook-Signature": "sha256=" + signature},
        )
        assert response.status_code == 202
    assert workers.process_inbound_events(config) == {"claimed": 2, "completed": 2, "failed": 0}

    with transaction() as connection:
        alerts = connection.execute(text("SELECT alert_type FROM processed_alerts")).scalars().all()
        assert alerts == [alert_type] * 3
        queued = connection.execute(text("""
            SELECT customer_id, message_kind, destination_normalized
            FROM message_jobs ORDER BY customer_id, message_kind
        """)).all()
    assert queued == [
        (1, f"{message_kind}_email", email),
        (1, f"{message_kind}_sms", phone),
        (2, f"{message_kind}_email", "primary@example.com"),
        (3, f"{message_kind}_email", email),
    ]

    sends = []

    def mock_send(**message):
        sends.append(message)
        return SimpleNamespace(provider_message_id=f"test-{len(sends)}", provider_status="accepted")

    monkeypatch.setattr(workers, "within_local_hours", lambda *_: True)
    monkeypatch.setattr(workers, "TwilioSmsClient", lambda _: SimpleNamespace(send=mock_send))
    monkeypatch.setattr(
        workers, "MicrosoftGraphClient", lambda: SimpleNamespace(send_email=mock_send)
    )
    assert workers.process_due_messages(config)["accepted"] == 4
    assert workers.process_due_messages(config)["claimed"] == 0
    assert sum("body" in send for send in sends) == 1
    assert sum("subject" in send for send in sends) == 3
    assert any("&lt;Customer&gt;" in send.get("html_body", "") for send in sends)


def test_google_review_cache_expiry_keeps_campaign_confirmation() -> None:
    now = utc_now()
    campaign = create_completed_service_workflow(
        source_job_id=9000,
        customer_id=500,
        customer_name="Test Reviewer",
        phone_e164="+18135551210",
        email_normalized=None,
        now=now,
        timezone_name="America/New_York",
        sms_delay_hours=3,
        email_hour=10,
        suppression_days=120,
        max_attempts=5,
    )
    review = {
        "reviewId": "review-500",
        "reviewer": {"displayName": "Test Reviewer"},
        "starRating": "FIVE",
        "comment": "Review text should never be stored.",
        "createTime": now.isoformat(),
    }
    assert import_google_review(review)["match_status"] == "matched"
    assert import_google_review(review)["existing"] is True
    with transaction() as connection:
        cached = connection.execute(
            text("SELECT review_comment, raw_payload FROM google_reviews")
        ).one()
        assert tuple(cached) == (None, {})
        connection.execute(
            text("UPDATE google_reviews SET review_created_at = NOW() - INTERVAL '30 days'")
        )

    review["createTime"] = (now - timedelta(days=30)).isoformat()
    assert import_google_review(review)["match_status"] == "outside_cache_window"
    assert expire_google_review_cache() == 1
    with transaction() as connection:
        saved = connection.execute(
            text(
                """
                SELECT status, confirmed_at, google_review_id, google_reviewer_name
                FROM review_campaigns WHERE id = :id
                """
            ),
            {"id": campaign["campaign_id"]},
        ).one()
        assert saved.status == "confirmed"
        assert saved.confirmed_at
        assert saved.google_review_id is None
        assert saved.google_reviewer_name is None
        assert (
            connection.execute(
                text("SELECT status FROM message_jobs WHERE message_kind = 'initial_review_sms'")
            ).scalar_one()
            == "cancelled"
        )


def test_google_sync_scheduler_respects_recent_success(monkeypatch) -> None:
    from app.repositories.heartbeats import heartbeat_succeeded

    monkeypatch.setenv("GOOGLE_SYNC_ENABLED", "true")
    config = AppConfig.from_environment()

    def run_sync(_config):
        result = {"imported": 1}
        heartbeat_succeeded("sync_google_reviews", result)
        return result

    monkeypatch.setattr("app.workers.sync_google_reviews", run_sync)
    assert sync_google_reviews_if_due(config) == {"imported": 1}
    assert sync_google_reviews_if_due(config) == {"status": "not_due"}


def test_completed_workflow_is_idempotent_and_schedules_all_channels() -> None:
    arguments = {
        "source_job_id": 9001,
        "customer_id": 501,
        "customer_name": "Javier Tamayo",
        "phone_e164": "+18135551212",
        "email_normalized": "javier@example.com",
        "now": datetime(2026, 8, 20, 16, 0, tzinfo=UTC),
        "timezone_name": "America/New_York",
        "sms_delay_hours": 3,
        "email_hour": 10,
        "suppression_days": 120,
        "max_attempts": 5,
    }
    first = create_completed_service_workflow(**arguments)
    second = create_completed_service_workflow(**arguments)

    assert first["campaign_created"] is True
    assert second == {"created": False, "reason": "already_processed"}
    with transaction() as connection:
        rows = connection.execute(
            text(
                """
                SELECT message_kind, channel, scheduled_at
                FROM message_jobs ORDER BY message_kind
                """
            )
        ).mappings()
        jobs = {row["message_kind"]: dict(row) for row in rows}
    assert set(jobs) == {
        "completed_service_sms",
        "initial_review_sms",
        "next_day_review_email",
        "saturday_review_email",
    }
    assert jobs["next_day_review_email"]["scheduled_at"] == datetime(2026, 8, 21, 14, 0, tzinfo=UTC)
    assert jobs["saturday_review_email"]["scheduled_at"] == datetime(2026, 8, 22, 14, 0, tzinfo=UTC)


def test_weekly_service_text_continues_during_customer_lookup_outage() -> None:
    now = utc_now()
    phone = "+18135550110"
    common = {
        "customer_id": 505,
        "customer_name": "Pool Customer",
        "phone_e164": phone,
        "email_normalized": "weekly@example.com",
        "timezone_name": "America/New_York",
        "sms_delay_hours": 3,
        "email_hour": 10,
        "suppression_days": 120,
        "max_attempts": 5,
    }
    last_week = now - timedelta(days=7)
    assert create_completed_service_workflow(source_job_id=9050, now=last_week, **common)[
        "campaign_created"
    ]
    with transaction() as connection:
        connection.execute(
            text("""
                UPDATE message_jobs
                SET status = 'delivered', provider = 'twilio', delivered_at = :delivered
                WHERE idempotency_key = 'completed-service:9050'
            """),
            {"delivered": last_week},
        )

    def fallback(record_id: int, as_of: datetime = now) -> bool:
        return enqueue_completed_service_from_recent_delivery(
            source_job_id=record_id, customer_id=505, now=as_of, max_attempts=5
        )

    assert not fallback(9050)
    assert fallback(9051)
    assert not fallback(9051)
    with transaction() as connection:
        row = connection.execute(
            text("SELECT * FROM message_jobs WHERE idempotency_key = 'completed-service:9051'")
        ).mappings().one()
        assert row["destination_normalized"] == phone
        assert row["template_data"]["contact_source"] == RECENT_SERVICE_DELIVERY
        assert row["campaign_id"] is None
    workers._update_source_outcome(dict(row), "message_accepted", "SMweekly")
    assert processed_job_ids({9050, 9051}) == {9050}

    assert not create_completed_service_workflow(source_job_id=9051, now=now, **common)[
        "campaign_created"
    ]
    with transaction() as connection:
        assert connection.execute(
            text("SELECT COUNT(*) FROM message_jobs WHERE message_kind = 'completed_service_sms'")
        ).scalar_one() == 2
    assert not fallback(9052, now + timedelta(days=30))
    save_preference("sms", phone, True, "test", "stop")
    assert not fallback(9052)


@pytest.mark.parametrize("temporary_error", ["rate_limit", "upstream_unavailable"])
def test_active_alert_texts_are_independent_of_completion_and_email(
    monkeypatch, temporary_error
) -> None:
    now = utc_now()
    phone = "+18135550110"
    email = "weekly@example.com"
    common = {
        "customer_id": 505,
        "customer_name": "Pool Customer",
        "phone_e164": phone,
        "email_normalized": email,
        "timezone_name": "America/New_York",
        "sms_delay_hours": 3,
        "email_hour": 10,
        "suppression_days": 120,
        "max_attempts": 5,
    }
    last_week = now - timedelta(days=7)
    create_completed_service_workflow(source_job_id=9050, now=last_week, **common)
    with transaction() as connection:
        connection.execute(
            text("""
                UPDATE message_jobs SET status='delivered', provider='twilio', delivered_at=:at
                WHERE idempotency_key = 'completed-service:9050'
            """),
            {"at": last_week},
        )
    assert enqueue_completed_service_from_recent_delivery(
        source_job_id=9051, customer_id=505, now=now, max_attempts=5
    )

    payload = {"event": "alert.triggered", "data": [{
        "JobID": 9051,
        "CustomerID": 505,
        "AlertCategories": [{"IssueReport": [
            {"AlertName": "Water Level Low", "alertId": 1, "status": "Confirm"},
            {"AlertName": "No Access", "alertId": 2, "status": "Confirm"},
            {"AlertName": "Dog out", "alertId": 3, "status": "Confirm"},
            {"AlertName": "Dog out", "alertId": 4, "status": "Closed"},
        ]}],
    }]}
    event_id, _ = store_inbound_event(
        provider="poolbrain", event_type="alert.triggered", external_id="all-three-alerts",
        payload=payload, payload_sha256="test-digest", max_attempts=5,
    )
    event = {"id": event_id, "external_id": "all-three-alerts", "payload": payload}
    outage = (
        PoolBrainRateLimited("600") if temporary_error == "rate_limit"
        else RetryError("upstream unavailable")
    )

    def fail_lookup(_customer_id):
        raise outage

    monkeypatch.setenv("APP_ENV", "test")
    config = AppConfig.from_environment()
    for _ in range(2):
        with pytest.raises(type(outage)):
            workers._process_poolbrain_event(event, SimpleNamespace(customer=fail_lookup), config)
    with transaction() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM message_jobs WHERE inbound_event_id = :id"),
            {"id": event_id},
        ).scalar_one() == 3

    fresh_customer = SimpleNamespace(customer=lambda _: {"Phone": phone, "Email": email})
    workers._process_poolbrain_event(event, fresh_customer, config)
    workers._process_poolbrain_event(event, fresh_customer, config)
    with transaction() as connection:
        rows = connection.execute(text("""
            SELECT message_kind, destination_normalized FROM message_jobs
            WHERE inbound_event_id = :id OR idempotency_key = 'completed-service:9051'
        """), {"id": event_id}).all()
    assert sorted(rows) == sorted([
        ("completed_service_sms", phone),
        ("water_level_low_sms", phone), ("water_level_low_email", email),
        ("no_access_sms", phone), ("no_access_email", email),
        ("dog_out_sms", phone), ("dog_out_email", email),
    ])


def test_review_campaign_is_suppressed_for_shared_email_across_customers() -> None:
    common = {
        "phone_e164": None,
        "email_normalized": "shared@example.com",
        "now": datetime(2026, 8, 20, 16, 0, tzinfo=UTC),
        "timezone_name": "America/New_York",
        "sms_delay_hours": 3,
        "email_hour": 10,
        "suppression_days": 120,
        "max_attempts": 5,
    }
    first = create_completed_service_workflow(
        source_job_id=9010,
        customer_id=510,
        customer_name="First Customer",
        **common,
    )
    second = create_completed_service_workflow(
        source_job_id=9011,
        customer_id=511,
        customer_name="Second Customer",
        **common,
    )

    assert first["campaign_created"] is True
    assert second == {
        "created": True,
        "campaign_created": False,
        "reason": "recent_or_confirmed_campaign",
    }
    with transaction() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM review_campaigns")).scalar_one() == 1
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM message_jobs WHERE channel = 'email'")
            ).scalar_one()
            == 2
        )


def test_suppression_is_audited_and_cancels_pending_jobs() -> None:
    create_completed_service_workflow(
        source_job_id=9002,
        customer_id=502,
        customer_name="Customer",
        phone_e164="+18135551212",
        email_normalized=None,
        now=datetime(2026, 8, 20, 16, 0, tzinfo=UTC),
        timezone_name="America/New_York",
        sms_delay_hours=3,
        email_hour=10,
        suppression_days=120,
        max_attempts=5,
    )
    save_preference("sms", "+18135551212", True, "customer_stop", "twilio")
    assert is_suppressed("sms", "+18135551212")
    with transaction() as connection:
        statuses = connection.execute(
            text("SELECT DISTINCT status FROM message_jobs WHERE channel = 'sms'")
        ).scalars()
        event_count = connection.execute(
            text("SELECT COUNT(*) FROM communication_preference_events")
        ).scalar_one()
    assert set(statuses) == {"cancelled"}
    assert event_count == 1


def test_service_notice_queues_only_eligible_unique_recipients() -> None:
    common = {
        "now": datetime(2026, 11, 2, 15, 0, tzinfo=UTC),
        "timezone_name": "America/New_York",
        "sms_delay_hours": 3,
        "email_hour": 10,
        "suppression_days": 120,
        "max_attempts": 5,
    }
    create_completed_service_workflow(
        source_job_id=9201,
        customer_id=701,
        customer_name="Eligible Customer",
        phone_e164="+18135550101",
        email_normalized=None,
        **common,
    )
    create_completed_service_workflow(
        source_job_id=9202,
        customer_id=702,
        customer_name="Stopped Customer",
        phone_e164="+18135550102",
        email_normalized=None,
        **common,
    )
    create_completed_service_workflow(
        source_job_id=9203,
        customer_id=703,
        customer_name="Second Eligible Customer",
        phone_e164="+18135550103",
        email_normalized=None,
        **common,
    )
    save_preference("sms", "+18135550102", True, "customer_stop", "twilio")

    candidates = service_notice_candidates()
    assert [row["customer_id"] for row in candidates] == [701, 703]
    first_page = service_notice_candidate_page(page=1, page_size=1)
    second_page = service_notice_candidate_page(page=2, page_size=1)
    assert first_page["total"] == 2
    assert first_page["pages"] == 2
    assert [row["customer_id"] for row in first_page["items"]] == [701]
    assert [row["customer_id"] for row in second_page["items"]] == [703]

    result = enqueue_service_notice_campaign(
        name="Storm schedule",
        message_body="Friday service will move to Saturday because of the storm.",
        customer_ids=[701, 702],
        consent_basis="poolbrain_service_agreement",
        consent_evidence="Operational SMS authorization in the service agreement.",
        scheduled_at=datetime(2026, 11, 2, 16, 0, tzinfo=UTC),
        created_by="admin@example.com",
        max_attempts=5,
    )
    assert result["recipient_count"] == 1
    with transaction() as connection:
        job = (
            connection.execute(
                text(
                    """
                    SELECT job.id, job.message_kind, job.destination_normalized, job.status
                    FROM message_jobs AS job
                    JOIN service_notice_recipients AS recipient
                      ON recipient.message_job_id = job.id
                    WHERE recipient.campaign_id = :campaign_id
                    """
                ),
                {"campaign_id": result["campaign_id"]},
            )
            .mappings()
            .one()
        )
    assert job["message_kind"] == "service_notice_sms"
    assert job["destination_normalized"] == "+18135550101"
    assert job["status"] == "queued"

    cancelled = cancel_service_notice_campaign(int(result["campaign_id"]))
    assert cancelled == {"cancelled_jobs": 1}
    with transaction() as connection:
        assert (
            connection.execute(
                text("SELECT status FROM message_jobs WHERE id = :job_id"), {"job_id": job["id"]}
            ).scalar_one()
            == "cancelled"
        )


def test_inbound_event_claim_is_atomic() -> None:
    event_id, created = store_inbound_event(
        provider="poolbrain",
        event_type="alert.triggered",
        external_id="event-1",
        payload={"event": "alert.triggered"},
        payload_sha256="digest",
        max_attempts=5,
    )
    duplicate_id, duplicate_created = store_inbound_event(
        provider="poolbrain",
        event_type="alert.triggered",
        external_id="event-1",
        payload={"event": "alert.triggered"},
        payload_sha256="digest",
        max_attempts=5,
    )
    first_claim = claim_inbound_events(worker_id="one", limit=10, lease_minutes=10)
    second_claim = claim_inbound_events(worker_id="two", limit=10, lease_minutes=10)
    assert created is True
    assert duplicate_created is False
    assert duplicate_id == event_id
    assert [row["id"] for row in first_claim] == [event_id]
    assert second_claim == []


def test_fast_provider_callback_cannot_be_overwritten_by_sender() -> None:
    create_completed_service_workflow(
        source_job_id=9003,
        customer_id=503,
        customer_name="Customer",
        phone_e164="+18135551212",
        email_normalized=None,
        now=datetime(2026, 8, 20, 16, 0, tzinfo=UTC),
        timezone_name="America/New_York",
        sms_delay_hours=3,
        email_hour=10,
        suppression_days=120,
        max_attempts=5,
    )
    job = claim_message_jobs(
        worker_id="sender-one",
        limit=1,
        lease_minutes=10,
        allowed_kinds=["completed_service_sms"],
    )[0]
    assert mark_sending(int(job["id"]), "sender-one")
    record_provider_event(
        provider="twilio",
        provider_message_id="SM12345678901234567890123456789012",
        status="delivered",
        status_rank=provider_status_rank("delivered"),
        error_code=None,
        destination="+18135551212",
        payload={"MessageStatus": "delivered"},
        message_job_id=int(job["id"]),
    )
    assert mark_accepted(
        job_id=int(job["id"]),
        worker_id="sender-one",
        provider="twilio",
        provider_message_id="SM12345678901234567890123456789012",
        provider_status="accepted",
        status_rank=provider_status_rank("accepted"),
    )
    with transaction() as connection:
        final = (
            connection.execute(
                text(
                    """
                SELECT status, provider_status, locked_by
                FROM message_jobs WHERE id = :job_id
                """
                ),
                {"job_id": job["id"]},
            )
            .mappings()
            .one()
        )
    assert final["status"] == "delivered"
    assert final["provider_status"] == "delivered"
    assert final["locked_by"] is None


def test_manual_retry_preserves_attempt_history_and_replaces_provider_reference() -> None:
    create_completed_service_workflow(
        source_job_id=9004,
        customer_id=504,
        customer_name="Customer",
        phone_e164="+18135551212",
        email_normalized=None,
        now=datetime(2026, 8, 20, 16, 0, tzinfo=UTC),
        timezone_name="America/New_York",
        sms_delay_hours=3,
        email_hour=10,
        suppression_days=120,
        max_attempts=5,
    )
    first = claim_message_jobs(
        worker_id="sender-one",
        limit=1,
        lease_minutes=10,
        allowed_kinds=["completed_service_sms"],
    )[0]
    job_id = int(first["id"])
    first_message_id = "SM11111111111111111111111111111111"
    second_message_id = "SM22222222222222222222222222222222"

    assert first["attempt_count"] == 1
    assert mark_sending(job_id, "sender-one")
    assert mark_accepted(
        job_id=job_id,
        worker_id="sender-one",
        provider="twilio",
        provider_message_id=first_message_id,
        provider_status="accepted",
        status_rank=provider_status_rank("accepted"),
    )
    record_provider_event(
        provider="twilio",
        provider_message_id=first_message_id,
        status="undelivered",
        status_rank=provider_status_rank("undelivered"),
        error_code="30006",
        destination="+18135551212",
        payload={"MessageStatus": "undelivered", "ErrorCode": "30006"},
        message_job_id=job_id,
    )

    assert retry_dead_or_failed_job(job_id)
    with transaction() as connection:
        retried = (
            connection.execute(
                text(
                    """
                    SELECT status, attempt_count, provider, provider_message_id,
                           provider_status, provider_status_rank
                    FROM message_jobs WHERE id = :job_id
                    """
                ),
                {"job_id": job_id},
            )
            .mappings()
            .one()
        )
    assert dict(retried) == {
        "status": "queued",
        "attempt_count": 1,
        "provider": None,
        "provider_message_id": None,
        "provider_status": None,
        "provider_status_rank": 0,
    }

    second = claim_message_jobs(
        worker_id="sender-two",
        limit=1,
        lease_minutes=10,
        allowed_kinds=["completed_service_sms"],
    )[0]
    assert second["id"] == job_id
    assert second["attempt_count"] == 2
    assert mark_sending(job_id, "sender-two")
    assert mark_accepted(
        job_id=job_id,
        worker_id="sender-two",
        provider="twilio",
        provider_message_id=second_message_id,
        provider_status="accepted",
        status_rank=provider_status_rank("accepted"),
    )

    with transaction() as connection:
        final = (
            connection.execute(
                text(
                    """
                    SELECT status, attempt_count, provider_message_id
                    FROM message_jobs WHERE id = :job_id
                    """
                ),
                {"job_id": job_id},
            )
            .mappings()
            .one()
        )
        attempts = list(
            connection.execute(
                text(
                    """
                    SELECT attempt_number, provider_message_id
                    FROM message_attempts
                    WHERE message_job_id = :job_id
                    ORDER BY attempt_number
                    """
                ),
                {"job_id": job_id},
            ).mappings()
        )
    assert dict(final) == {
        "status": "accepted",
        "attempt_count": 2,
        "provider_message_id": second_message_id,
    }
    assert [dict(attempt) for attempt in attempts] == [
        {"attempt_number": 1, "provider_message_id": first_message_id},
        {"attempt_number": 2, "provider_message_id": second_message_id},
    ]


def test_claim_repairs_legacy_attempt_counter_drift() -> None:
    create_completed_service_workflow(
        source_job_id=9005,
        customer_id=505,
        customer_name="Customer",
        phone_e164="+18135551212",
        email_normalized=None,
        now=datetime(2026, 8, 20, 16, 0, tzinfo=UTC),
        timezone_name="America/New_York",
        sms_delay_hours=3,
        email_hour=10,
        suppression_days=120,
        max_attempts=5,
    )
    first = claim_message_jobs(
        worker_id="sender-one",
        limit=1,
        lease_minutes=10,
        allowed_kinds=["completed_service_sms"],
    )[0]
    job_id = int(first["id"])
    with transaction() as connection:
        connection.execute(
            text(
                """
                UPDATE message_jobs
                SET status = 'queued', attempt_count = 0,
                    locked_at = NULL, locked_by = NULL, lease_expires_at = NULL
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id},
        )

    repaired = claim_message_jobs(
        worker_id="sender-two",
        limit=1,
        lease_minutes=10,
        allowed_kinds=["completed_service_sms"],
    )[0]

    assert repaired["id"] == job_id
    assert repaired["attempt_count"] == 2
    with transaction() as connection:
        attempt_numbers = list(
            connection.execute(
                text(
                    """
                    SELECT attempt_number FROM message_attempts
                    WHERE message_job_id = :job_id
                    ORDER BY attempt_number
                    """
                ),
                {"job_id": job_id},
            ).scalars()
        )
    assert attempt_numbers == [1, 2]
