from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.db import transaction
from app.domain.contact import InvalidContact, normalize_us_phone
from app.domain.reviews import review_message_schedule

RECENT_SERVICE_DELIVERY = "recent_service_delivery"


def _recent_service_sms_contact(
    connection: Connection, customer_id: int, now: datetime
) -> tuple[str, str] | None:
    contact = connection.execute(
        text(
            """
            SELECT sms.destination_normalized, sms.template_data->>'customer_name' AS name
            FROM (
                SELECT destination_normalized, template_data, delivered_at, status, provider
                FROM message_jobs
                WHERE customer_id = :customer_id
                  AND message_kind = 'completed_service_sms'
                  AND template_data->>'contact_source' IS DISTINCT FROM :fallback_source
                ORDER BY id DESC
                LIMIT 1
            ) AS sms
            WHERE sms.status = 'delivered' AND sms.provider = 'twilio'
              AND sms.delivered_at >= CAST(:now AS TIMESTAMPTZ) - INTERVAL '30 days'
              AND NOT EXISTS (
                  SELECT 1 FROM communication_preferences
                  WHERE channel = 'sms' AND suppressed
                    AND destination_normalized = sms.destination_normalized
              )
            """
        ),
        {"customer_id": customer_id, "now": now, "fallback_source": RECENT_SERVICE_DELIVERY},
    ).first()
    if not contact:
        return None
    try:
        return str(contact.name or "Customer"), normalize_us_phone(contact.destination_normalized)
    except InvalidContact:
        return None


def enqueue_completed_service_from_recent_delivery(
    *,
    source_job_id: int,
    customer_id: int,
    now: datetime,
    max_attempts: int,
) -> bool:
    with transaction() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"completed-job:{source_job_id}"},
        )
        key = f"completed-service:{source_job_id}"
        already_handled = connection.execute(
            text(
                """
                SELECT EXISTS (SELECT 1 FROM processed_jobs WHERE record_id = :source_job_id)
                    OR EXISTS (SELECT 1 FROM message_jobs WHERE idempotency_key = :key)
                """
            ),
            {"source_job_id": source_job_id, "key": key},
        ).scalar_one()
        if already_handled:
            return False
        contact = _recent_service_sms_contact(connection, customer_id, now)
        if not contact:
            return False
        customer_name, destination = contact
        # Leave the source available for the normal review workflow once PoolBrain recovers.
        return _insert_message_job(
            connection,
            idempotency_key=key,
            campaign_id=None,
            customer_id=customer_id,
            channel="sms",
            message_kind="completed_service_sms",
            destination=destination,
            template_key="completed_service_sms",
            template_data={
                "customer_name": customer_name,
                "source_job_id": source_job_id,
                "contact_source": RECENT_SERVICE_DELIVERY,
            },
            scheduled_at=now,
            max_attempts=max_attempts,
        ) is not None


def create_completed_service_workflow(
    *,
    source_job_id: int,
    customer_id: int,
    customer_name: str,
    phone_e164: str | None,
    email_normalized: str | None,
    now: datetime,
    timezone_name: str,
    sms_delay_hours: int,
    email_hour: int,
    suppression_days: int,
    max_attempts: int,
) -> dict[str, Any]:
    schedule = review_message_schedule(
        now,
        timezone_name=timezone_name,
        sms_delay_hours=sms_delay_hours,
        email_hour=email_hour,
    )
    with transaction() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"completed-job:{source_job_id}"},
        )
        inserted_job = connection.execute(
            text(
                """
                INSERT INTO processed_jobs (record_id, customer_id, status, twilio_message_sid)
                SELECT :source_job_id, :customer_id, COALESCE(sms.status, 'queued'),
                    sms.provider_message_id
                FROM (VALUES (:sms_key)) AS pending(idempotency_key)
                LEFT JOIN message_jobs AS sms USING (idempotency_key)
                ON CONFLICT (record_id) DO NOTHING
                RETURNING record_id
                """
            ),
            {
                "source_job_id": source_job_id,
                "customer_id": customer_id,
                "sms_key": f"completed-service:{source_job_id}",
            },
        ).first()
        if not inserted_job:
            return {"created": False, "reason": "already_processed"}

        if phone_e164:
            _insert_message_job(
                connection,
                idempotency_key=f"completed-service:{source_job_id}",
                campaign_id=None,
                customer_id=customer_id,
                channel="sms",
                message_kind="completed_service_sms",
                destination=phone_e164,
                template_key="completed_service_sms",
                template_data={"customer_name": customer_name, "source_job_id": source_job_id},
                scheduled_at=now,
                max_attempts=max_attempts,
            )

        # Serialize campaign creation across every stable recipient identity.
        # Lock keys are sorted so concurrent requests acquire multiple locks in
        # a consistent order and cannot deadlock one another.
        recipient_lock_keys = {f"review-customer:{customer_id}"}
        if phone_e164:
            recipient_lock_keys.add(f"review-phone:{phone_e164}")
        if email_normalized:
            recipient_lock_keys.add(f"review-email:{email_normalized}")
        for lock_key in sorted(recipient_lock_keys):
            connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": lock_key},
            )
        suppressed_campaign = connection.execute(
            text(
                """
                SELECT id
                FROM review_campaigns
                WHERE (
                    customer_id = :customer_id
                    OR phone_e164 = :phone
                    OR email_normalized = :email
                )
                  AND (
                      confirmed_at IS NOT NULL
                      OR (
                          status IN ('active', 'completed', 'confirmed')
                          AND created_at >= NOW() - (:days * INTERVAL '1 day')
                      )
                  )
                LIMIT 1
                """
            ),
            {
                "customer_id": customer_id,
                "phone": phone_e164,
                "email": email_normalized,
                "days": suppression_days,
            },
        ).first()
        if suppressed_campaign:
            return {
                "created": True,
                "campaign_created": False,
                "reason": "recent_or_confirmed_campaign",
            }

        campaign = connection.execute(
            text(
                """
                INSERT INTO review_campaigns (
                    source_job_id, customer_id, customer_name, phone_e164,
                    email_normalized, review_token
                ) VALUES (
                    :source_job_id, :customer_id, :customer_name, :phone,
                    :email, :review_token
                )
                RETURNING id, review_token
                """
            ),
            {
                "source_job_id": source_job_id,
                "customer_id": customer_id,
                "customer_name": customer_name,
                "phone": phone_e164,
                "email": email_normalized,
                "review_token": secrets.token_urlsafe(32),
            },
        ).one()
        campaign_id = int(campaign.id)
        common_data = {"customer_name": customer_name, "review_token": campaign.review_token}

        if phone_e164:
            _insert_message_job(
                connection,
                idempotency_key=f"review:{campaign_id}:initial-sms",
                campaign_id=campaign_id,
                customer_id=customer_id,
                channel="sms",
                message_kind="initial_review_sms",
                destination=phone_e164,
                template_key="initial_review_sms",
                template_data=common_data,
                scheduled_at=schedule["initial_review_sms"],
                max_attempts=max_attempts,
            )
        if email_normalized:
            for kind in ("next_day_review_email", "saturday_review_email"):
                _insert_message_job(
                    connection,
                    idempotency_key=f"review:{campaign_id}:{kind}",
                    campaign_id=campaign_id,
                    customer_id=customer_id,
                    channel="email",
                    message_kind=kind,
                    destination=email_normalized,
                    template_key=kind,
                    template_data=common_data,
                    scheduled_at=schedule[kind],
                    max_attempts=max_attempts,
                )
        return {"created": True, "campaign_created": True, "campaign_id": campaign_id}


def _insert_message_job(
    connection,
    *,
    idempotency_key: str,
    campaign_id: int | None,
    customer_id: int | None,
    channel: str,
    message_kind: str,
    destination: str,
    template_key: str,
    template_data: dict[str, Any],
    scheduled_at: datetime,
    max_attempts: int,
    inbound_event_id: int | None = None,
) -> int | None:
    row = connection.execute(
        text(
            """
            INSERT INTO message_jobs (
                idempotency_key, campaign_id, inbound_event_id, customer_id,
                channel, message_kind, destination_normalized, template_key,
                template_data, scheduled_at, max_attempts
            ) VALUES (
                :idempotency_key, :campaign_id, :inbound_event_id, :customer_id,
                :channel, :message_kind, :destination, :template_key,
                CAST(:template_data AS JSONB), :scheduled_at, :max_attempts
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "idempotency_key": idempotency_key,
            "campaign_id": campaign_id,
            "inbound_event_id": inbound_event_id,
            "customer_id": customer_id,
            "channel": channel,
            "message_kind": message_kind,
            "destination": destination,
            "template_key": template_key,
            "template_data": json.dumps(template_data),
            "scheduled_at": scheduled_at,
            "max_attempts": max_attempts,
        },
    ).first()
    return int(row.id) if row else None


def create_poolbrain_alert_jobs(
    *,
    alert_id: int,
    alert_type: str,
    message_kind: str,
    customer_id: int,
    source_job_id: int | None,
    customer_name: str,
    phone_e164: str | None,
    email_normalized: str | None,
    inbound_event_id: int,
    scheduled_at: datetime,
    max_attempts: int,
    use_recent_service_contact: bool = False,
) -> bool:
    with transaction() as connection:
        if use_recent_service_contact:
            recent = _recent_service_sms_contact(connection, customer_id, scheduled_at)
            if not recent:
                return False
            customer_name, phone_e164 = recent
        claimed = connection.execute(
            text(
                """
                INSERT INTO processed_alerts (
                    alert_id, customer_id, job_id, alert_type, status
                ) VALUES (
                    :alert_id, :customer_id, :job_id, :alert_type, :status
                )
                ON CONFLICT (alert_id) DO NOTHING
                RETURNING alert_id
                """
            ),
            {
                "alert_id": alert_id,
                "alert_type": alert_type,
                "customer_id": customer_id,
                "job_id": source_job_id,
                "status": "queued" if phone_e164 or email_normalized else "no_eligible_contact",
            },
        ).first()
        sms_key = f"water-alert:{alert_id}"
        if not claimed:
            if use_recent_service_contact or not email_normalized:
                return False
            # An SMS queued while PoolBrain was unavailable can still be followed by its email.
            fallback_sms_exists = connection.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM message_jobs
                        WHERE idempotency_key = :key AND customer_id = :customer_id
                          AND message_kind = :kind
                          AND template_data->>'contact_source' = :source
                    )
                    """
                ),
                {
                    "key": sms_key,
                    "customer_id": customer_id,
                    "kind": f"{message_kind}_sms",
                    "source": RECENT_SERVICE_DELIVERY,
                },
            ).scalar_one()
            if not fallback_sms_exists:
                return False
            phone_e164 = None
        template_data = {
            "customer_name": customer_name,
            "alert_id": alert_id,
            "source_job_id": source_job_id,
        }
        if use_recent_service_contact:
            template_data["contact_source"] = RECENT_SERVICE_DELIVERY
        for channel, destination, key in (
            ("sms", phone_e164, sms_key),
            ("email", email_normalized, f"{sms_key}:email"),
        ):
            if not destination:
                continue
            kind = f"{message_kind}_{channel}"
            _insert_message_job(
                connection,
                idempotency_key=key,
                campaign_id=None,
                customer_id=customer_id,
                channel=channel,
                message_kind=kind,
                destination=destination,
                template_key=kind,
                template_data=template_data,
                scheduled_at=scheduled_at,
                max_attempts=max_attempts,
                inbound_event_id=inbound_event_id,
            )
        return True


def mark_campaign_clicked(review_token: str) -> int | None:
    with transaction() as connection:
        row = connection.execute(
            text(
                """
                UPDATE review_campaigns
                SET clicked_at = COALESCE(clicked_at, NOW()), updated_at = NOW()
                WHERE review_token = :review_token
                RETURNING id
                """
            ),
            {"review_token": review_token},
        ).first()
        return int(row.id) if row else None


def cancel_campaign_jobs(campaign_id: int, reason: str, *, connection=None) -> None:
    statement = text(
        """
        UPDATE message_jobs
        SET status = 'cancelled', cancelled_at = NOW(), last_error = :reason, updated_at = NOW()
        WHERE campaign_id = :campaign_id AND status IN ('queued', 'retry', 'leased')
        """
    )
    if connection is not None:
        connection.execute(statement, {"campaign_id": campaign_id, "reason": reason})
    else:
        with transaction() as owned_connection:
            owned_connection.execute(statement, {"campaign_id": campaign_id, "reason": reason})
