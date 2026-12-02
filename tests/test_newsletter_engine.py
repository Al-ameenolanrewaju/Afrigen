"""Tests for the manual Write -> Approve -> 80/Day Batch Newsletter Engine."""
from unittest.mock import patch

from app import app
from models import EmailOptOut, NewsletterDelivery, NewsletterIssue, Notification, Subscriber, User, db
from services.newsletter import (
    DAILY_BATCH_SIZE,
    collect_recipients,
    format_newsletter_body,
    generate_unsubscribe_token,
    get_issue_progress,
    run_daily_approved_newsletter_batch,
    send_next_batch,
    verify_unsubscribe_token,
)


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_recipient_collection_respects_consent_and_opt_outs():
    from services.newsletter import sync_user_email_preferences

    with app.app_context():
        u_opted_in = User(username="u1", email="creator1@gmail.com", password="x", marketing_emails=True)
        u_legacy = User(username="u_leg", email="legacy@gmail.com", password="x", marketing_emails=False)
        u_opted_out = User(username="u2", email="creator2@gmail.com", password="x", marketing_emails=False)
        u_banned = User(username="u3", email="banned@gmail.com", password="x", marketing_emails=True, plan="banned")
        u_placeholder = User(username="u4", email="fake@example.com", password="x", marketing_emails=True)
        sub_active = Subscriber(name="Sub1", email="sub1@yahoo.com", newsletter=True)
        sub_global_optout = Subscriber(name="Sub2", email="unsub@yahoo.com", newsletter=True)
        optout = EmailOptOut(email="unsub@yahoo.com")

        db.session.add_all([u_opted_in, u_legacy, u_opted_out, u_banned, u_placeholder, sub_active, sub_global_optout, optout])
        db.session.commit()

        # Simulate u2 explicitly saving marketing_emails=False in Settings
        sync_user_email_preferences(u_opted_out)

        recipients = collect_recipients()
        emails = {r["email"] for r in recipients}
        assert "creator1@gmail.com" in emails
        assert "legacy@gmail.com" in emails
        assert "sub1@yahoo.com" in emails
        assert "creator2@gmail.com" not in emails
        assert "banned@gmail.com" not in emails
        assert "fake@example.com" not in emails
        assert "unsub@yahoo.com" not in emails


def test_public_subscribe_and_signed_unsubscribe_flow():
    client = app.test_client()

    resp = client.post("/newsletter/subscribe", data={"email": "newfan@gmail.com", "name": "Fan"}, follow_redirects=False)
    assert resp.status_code == 302

    with app.app_context():
        sub = Subscriber.query.filter_by(email="newfan@gmail.com").first()
        assert sub is not None
        assert sub.newsletter is True
        token = generate_unsubscribe_token("newfan@gmail.com")
        assert verify_unsubscribe_token("newfan@gmail.com", token) is True
        assert verify_unsubscribe_token("newfan@gmail.com", "tampered") is False

    unsub_resp = client.get(f"/unsubscribe?email=newfan@gmail.com&token={token}")
    assert unsub_resp.status_code == 200
    assert b"You've Been Unsubscribed" in unsub_resp.data

    with app.app_context():
        sub = Subscriber.query.filter_by(email="newfan@gmail.com").first()
        assert sub.newsletter is False
        assert EmailOptOut.query.filter_by(email="newfan@gmail.com").first() is not None


def test_plain_text_formatting_and_no_auto_generation_endpoint():
    formatted = format_newsletter_body("Hello creators,\n\nNew tools are live.")
    assert "<p " in formatted
    assert "Hello creators," in formatted
    assert "New tools are live." in formatted

    # Ensure legacy AI auto-generate route is gone
    rules = {r.rule for r in app.url_map.iter_rules()}
    assert "/admin/newsletter/generate" not in rules
    assert "/admin/newsletter/approve" in rules
    assert "/admin/newsletter/send-batch" in rules


def test_write_approve_and_80_per_day_batch_rollover(monkeypatch):
    from routes import main as main_routes

    monkeypatch.setattr(main_routes, "is_admin_user", lambda user: True)
    with app.app_context():
        admin = User(username="nladmin", email="nladmin@gmail.com", password="hash", marketing_emails=False)
        db.session.add(admin)
        db.session.add(EmailOptOut(email="nladmin@gmail.com"))
        # Create 105 opted-in subscribers (needs 2 daily batches: 80 on Day 1, 25 on Day 2)
        for i in range(105):
            db.session.add(Subscriber(name=f"Sub{i}", email=f"user{i:03d}@gmail.com", newsletter=True))
        db.session.commit()
        admin_id = admin.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)
        sess["_fresh"] = True

    # 1. Admin writes draft manually and saves
    save_resp = client.post(
        "/admin/newsletter/save",
        data={
            "subject": "December Creator Update",
            "body": "Hello creators,\n\nWe just shipped Afrigen Studio upgrades.",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 302

    # 2. Admin sends a test preview before approving
    with patch("services.newsletter.send_newsletter_email", return_value=(True, None)) as mock_test:
        test_resp = client.post(
            "/admin/newsletter/test",
            data={"test_email": "preview@gmail.com"},
            follow_redirects=False,
        )
        assert test_resp.status_code == 302
        assert mock_test.call_count == 1
        assert "[TEST]" in mock_test.call_args.kwargs["subject"]

    # 3. Admin approves the draft for 80/day daily batches
    approve_resp = client.post("/admin/newsletter/approve", data={}, follow_redirects=False)
    assert approve_resp.status_code == 302

    with app.app_context():
        issue = NewsletterIssue.query.order_by(NewsletterIssue.id.desc()).first()
        assert issue.status == "approved"
        assert issue.auto_generated is False
        assert issue.daily_batch_size == DAILY_BATCH_SIZE == 80
        issue_id = issue.id

    # 4. Day 1: Send batch #1 -> exactly 80 sent, 25 remaining
    sent_day1 = []
    with patch("services.newsletter._today_local_str", return_value="2026-12-01"), \
         patch("services.newsletter.send_newsletter_email", side_effect=lambda **kw: (sent_day1.append(kw["to_email"]) or True, None)):
        b1_resp = client.post("/admin/newsletter/send-batch", data={"issue_id": issue_id}, follow_redirects=False)
        assert b1_resp.status_code == 302

    assert len(sent_day1) == 80

    with patch("services.newsletter._today_local_str", return_value="2026-12-01"), \
         app.app_context():
        issue = db.session.get(NewsletterIssue, issue_id)
        assert issue.status == "approved"  # Still queued for tomorrow
        assert issue.recipients_count == 80
        progress = get_issue_progress(issue)
        assert progress["delivered"] == 80
        assert progress["remaining"] == 25
        assert progress["daily_cap_reached"] is True

    # 5. Trying to send a second batch on the SAME day (2026-12-01) is blocked at 80/day cap
    with patch("services.newsletter._today_local_str", return_value="2026-12-01"), \
         patch("services.newsletter.send_newsletter_email", return_value=(True, None)) as mock_blocked, \
         app.app_context():
        res_cap = send_next_batch(issue_id, pace_seconds=0)
        assert res_cap["ok"] is False
        assert res_cap.get("daily_cap_reached") is True
        assert mock_blocked.call_count == 0

    # 6. Day 2 (2026-12-02): Scheduler runs -> sends remaining 25 without duplicates -> completes!
    # Also simulate a new subscriber signing up before Day 2 (should get included without duplicating anyone!)
    with app.app_context():
        db.session.add(Subscriber(name="NewUser", email="a_new_subscriber@gmail.com", newsletter=True))
        db.session.commit()

    sent_day2 = []
    with patch("services.newsletter._today_local_str", return_value="2026-12-02"), \
         patch("services.newsletter.send_newsletter_email", side_effect=lambda **kw: (sent_day2.append(kw["to_email"]) or True, None)), \
         app.app_context():
        res_day2 = run_daily_approved_newsletter_batch()
        assert res_day2 is not None
        assert res_day2["ok"] is True
        assert res_day2["sent"] == 26  # 25 remaining + 1 new subscriber
        assert res_day2["completed"] is True

    # Zero overlap between Day 1 and Day 2 recipients!
    assert len(set(sent_day1) & set(sent_day2)) == 0
    assert len(sent_day1) + len(sent_day2) == 106

    with app.app_context():
        issue = db.session.get(NewsletterIssue, issue_id)
        assert issue.status == "sent"
        assert issue.recipients_count == 106
        assert issue.sent_at is not None
        assert NewsletterDelivery.query.filter_by(issue_id=issue_id, status="sent").count() == 106
        notif = Notification.query.filter_by(user_id=admin_id).order_by(Notification.id.desc()).first()
        assert notif is not None
        assert "Completed" in notif.title


def test_stale_approved_issue_never_hijacks_active_daily_batch():
    from services.newsletter import approve_issue, get_active_campaign

    with app.app_context():
        stale_old = NewsletterIssue(
            subject="Old Leftover Issue",
            body="Old body",
            status="approved",
            auto_generated=True,
        )
        db.session.add(stale_old)
        for i in range(5):
            db.session.add(Subscriber(name=f"Sub{i}", email=f"sub{i}@gmail.com", newsletter=True))
        db.session.commit()
        stale_id = stale_old.id

        # Approving a new manual issue must archive the stale approved one
        current = approve_issue(subject="New Manual Issue", body="Fresh content")
        assert current.id > stale_id
        assert db.session.get(NewsletterIssue, stale_id).status == "archived"
        assert get_active_campaign().id == current.id

        sent_subjects = []
        with patch("services.newsletter._today_local_str", return_value="2026-12-02"), \
             patch("services.newsletter.send_newsletter_email", side_effect=lambda **kw: (sent_subjects.append(kw["subject"]) or True, None)):
            res = run_daily_approved_newsletter_batch()
            assert res is not None and res["ok"] is True
        assert all(s == "New Manual Issue" for s in sent_subjects)
        assert len(sent_subjects) == 5
