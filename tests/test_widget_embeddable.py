"""The widget has to work on somebody else's website.

This was found only after the first deployment: the browser preflights the
widget's POST, the app had no CORS middleware, and the preflight came back 405 —
so the chat would have failed silently on every client site while working
perfectly on ours. A curl against the endpoint looks fine; only a browser, or
this test, notices.
"""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

CLIENT_SITE = "https://clinica-oarecare.ro"


class _NoSuchWidget:
    """Just enough of the repos to answer "that key is unknown"."""

    async def by_widget_key(self, key: str) -> None:
        return None


class _Repos:
    businesses = _NoSuchWidget()


@pytest.fixture()
def client() -> TestClient:
    import app.main as main_module

    importlib.reload(main_module)
    # The lifespan is what normally builds these, and it wants a database. These
    # tests are about headers, not about answers.
    main_module.app.state.repos = _Repos()
    return TestClient(main_module.app)


def test_preflight_from_a_client_site_is_allowed(client: TestClient) -> None:
    response = client.options(
        "/widget/chat",
        headers={
            "Origin": CLIENT_SITE,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )

    assert response.status_code == 200, "the browser never sends the POST"
    assert response.headers["access-control-allow-origin"] in {"*", CLIENT_SITE}


def test_config_is_readable_from_a_client_site(client: TestClient) -> None:
    """The widget reads the greeting before anyone types anything."""
    response = client.get("/widget/made-up-key/config", headers={"Origin": CLIENT_SITE})

    # 404 is the right answer to a key nobody issued. What matters here is the
    # CORS header, without which the browser hides even the 404 from the widget.
    assert response.status_code == 404
    assert response.headers["access-control-allow-origin"] in {"*", CLIENT_SITE}


def test_no_cookies_ride_along(client: TestClient) -> None:
    """Allowing every origin is only safe while credentials stay off."""
    response = client.options(
        "/widget/chat",
        headers={
            "Origin": CLIENT_SITE,
            "Access-Control-Request-Method": "POST",
        },
    )

    assert "access-control-allow-credentials" not in response.headers


def test_embed_script_reads_the_attribute_the_dashboard_writes(client: TestClient) -> None:
    """The snippet and the script have to agree on the attribute name.

    They did not: Integrări printed `data-recepta-key` and the script read
    `data-key`, so every client would have pasted a tag that logged an error and
    did nothing. Nothing catches that except loading the page in a browser — or
    this.
    """
    source = client.get("/widget/embed.js").text

    assert "data-recepta-key" in source
    assert "__BASE__" not in source, "the host placeholder was not substituted"
