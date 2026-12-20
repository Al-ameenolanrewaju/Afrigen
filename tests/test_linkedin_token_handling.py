from unittest.mock import Mock, patch

from scripts.platforms.linkedin import post_article


def test_expired_token_does_not_fall_back_to_legacy_ugc_endpoint(capsys):
    response = Mock()
    response.status_code = 401
    response.text = '{"code":"EXPIRED_ACCESS_TOKEN"}'
    response.headers = {"Authorization": "Bearer do-not-log-this-secret"}

    with patch("scripts.platforms.linkedin.requests.post", return_value=response) as post:
        result = post_article(
            "A useful Afrigen update",
            access_token="do-not-log-this-secret",
            person_id="urn:li:person:123",
        )

    assert result["ok"] is False
    assert "token expired or was revoked" in result["error"].lower()
    # A 401 is an OAuth failure, not an endpoint-version mismatch.
    assert post.call_count == 1
    assert "do-not-log-this-secret" not in capsys.readouterr().out


def test_performance_analysis_treats_null_engagement_rate_as_default():
    from datetime import datetime, timezone

    from app import app
    from models import db, User, SocialPost, SocialAnalytics
    from services.social_analytics import analyze_marketing_performance

    with app.app_context():
        db.create_all()
        user = User(
            username="null_rate_regression",
            email="null-rate-regression@afrigen.test",
            password="testpassword",
            plan="creator",
            credits=0,
        )
        db.session.add(user)
        db.session.flush()

        post = SocialPost(
            user_id=user.id,
            platform="linkedin",
            title="Null analytics regression",
            caption="Regression coverage for missing analytics values.",
            content_pillar="education",
            content_format="text",
            status="published",
            remote_post_id="urn:li:share:null-rate-regression",
            published_at=datetime.now(timezone.utc),
        )
        db.session.add(post)
        db.session.flush()
        db.session.add(SocialAnalytics(
            user_id=user.id,
            post_id=post.id,
            platform="linkedin",
            engagement_rate=None,
            impressions=None,
            reactions=None,
            comments=None,
            shares=None,
            clicks=None,
        ))
        db.session.commit()

        # SQLAlchemy applies the column's Python-side default (0.0) when
        # inserting None. Force a genuine legacy SQL NULL so this regression
        # test exercises the nullable-value fallback in the analytics reader.
        db.session.query(SocialAnalytics).filter_by(post_id=post.id).update(
            {SocialAnalytics.engagement_rate: None}, synchronize_session=False
        )
        db.session.commit()
        db.session.expire_all()

        analysis = analyze_marketing_performance(user.id)
        assert analysis["has_data"] is True
        assert analysis["average_engagement_rate"] == 2.5
        assert analysis["total_impressions"] == 0

        db.session.delete(user)
        db.session.commit()
