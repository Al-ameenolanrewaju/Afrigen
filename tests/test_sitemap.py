from app import app
from models import db


class _SlugQuery:
    def filter_by(self, **kwargs):
        assert kwargs == {"status": "published"}
        return self

    def order_by(self, *args):
        return self

    def all(self):
        return [("published-test-post",)]


def test_sitemap_reads_scalar_blog_slugs(monkeypatch):
    monkeypatch.setattr(db.session, "query", lambda *args: _SlugQuery())

    response = app.test_client().get("/sitemap.xml")

    assert response.status_code == 200
    assert response.mimetype == "application/xml"
    assert b"<loc>https://afrigen.com.ng/blog/published-test-post</loc>" in response.data
    assert b"<loc>https://afrigen.com.ng/</loc>" in response.data


def test_sitemap_still_serves_static_urls_when_blog_query_fails(monkeypatch):
    def fail_query(*args):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db.session, "query", fail_query)

    response = app.test_client().get("/sitemap.xml")

    assert response.status_code == 200
    assert response.mimetype == "application/xml"
    assert b"<loc>https://afrigen.com.ng/</loc>" in response.data
