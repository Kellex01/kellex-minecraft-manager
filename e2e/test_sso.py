"""Single sign-on against a real Keycloak (see the sso job in test.yml).

Its realm, with made-up people and passwords, is keycloak/home.json."""
import os
import re

import pytest
from playwright.sync_api import expect

ISSUER = os.environ.get("KSM_OIDC")
pytestmark = pytest.mark.skipif(not ISSUER, reason="needs KSM_OIDC, the address of the test Keycloak")


def through_keycloak(page, name):
    page.goto("/login")
    page.get_by_role("button", name="Sign in with single sign-on").click()
    expect(page).to_have_url(re.compile("^" + re.escape(ISSUER)))
    page.locator("#username").fill(name)
    page.locator("#password").fill("test-only-password")
    page.locator("#kc-login").click()


def test_groups_and_emails_decide_who_gets_in(people, base_url):
    admin = people()
    admin.goto("/accounts")
    admin.get_by_label("Username").fill("josh")
    admin.get_by_label("Password").fill("correct horse battery")
    admin.get_by_role("button", name="Turn on sign-in").click()
    admin.locator("summary", has_text="Single sign-on").click()
    form = admin.locator("#sso")
    form.get_by_label("Address of the service").fill(ISSUER)
    form.get_by_label("Client ID").fill("kellex")
    form.get_by_label("Client secret").fill("test-only-secret")
    expect(form.get_by_label("This manager's address")).to_have_value(base_url)
    form.get_by_label("Admins").fill("Parents")
    form.get_by_label("Viewers").fill("kid@example.com, unverified@example.com")
    form.get_by_role("button", name="Save").click()
    expect(form.get_by_role("status")).to_have_text("Done")

    parent = people()
    through_keycloak(parent, "parent")
    expect(parent).to_have_url("/")
    assert parent.request.get("/auth/me").json()["me"] == {"name": "parent", "role": "admin", "sso": True}
    assert parent.request.get("/api/status").status == 200

    kid = people()
    through_keycloak(kid, "kid")
    expect(kid.get_by_text("You can look, but not change anything")).to_be_visible()
    assert kid.request.get("/api/status").status == 403

    for name in ("unverified", "stranger"):
        page = people()
        through_keycloak(page, name)
        expect(page.get_by_role("status")).to_contain_text("not on the list")
        assert page.request.get("/api/view").status == 401
