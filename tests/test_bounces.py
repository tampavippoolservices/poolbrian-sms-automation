from app.domain.bounces import extract_permanent_bounce


def test_extracts_unique_known_permanent_bounce() -> None:
    message = {
        "subject": "Undeliverable: pool service",
        "bodyPreview": "550 5.1.1 User unknown customer@example.com",
    }
    assert extract_permanent_bounce(message, {"customer@example.com"}) == "customer@example.com"


def test_does_not_suppress_temporary_or_ambiguous_bounce() -> None:
    temporary = {
        "subject": "Delivery is delayed",
        "bodyPreview": "We will keep trying customer@example.com",
    }
    assert extract_permanent_bounce(temporary, {"customer@example.com"}) is None
    ambiguous = {
        "subject": "Undeliverable",
        "bodyPreview": "550 5.1 customer@example.com and other@example.com",
    }
    assert (
        extract_permanent_bounce(ambiguous, {"customer@example.com", "other@example.com"}) is None
    )


def test_sender_restrictions_do_not_suppress_customer() -> None:
    recipient = "customer@example.com"
    for diagnostic in (
        "550 5.1.8 Access denied, bad outbound sender AS(42004)",
        "This message couldn't be delivered because the sending email address was not",
        "550 5.7.1 Access denied",
        "550 5.2.2 Mailbox full",
        "Delivery has failed to these recipients or groups",
    ):
        message = {
            "subject": "Undeliverable: How was your recent pool service?",
            "bodyPreview": f"{recipient} {diagnostic}",
        }
        assert extract_permanent_bounce(message, {recipient}) is None


def test_recipient_not_found_is_permanent() -> None:
    recipient = "customer@example.com"
    message = {
        "subject": "Undeliverable: pool service",
        "bodyPreview": f"550 5.1.10 Recipient not found {recipient}",
    }
    assert extract_permanent_bounce(message, {recipient}) == recipient
