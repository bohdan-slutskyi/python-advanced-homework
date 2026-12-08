"""Regression acceptance of the serializer review (S01–S07)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from html.parser import HTMLParser
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db import IntegrityError, connection, connections
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.accounts.serializers import RegisterSerializer
from apps.bookings.models import Booking
from apps.listings.models import Listing
from tests.test_vertical import LISTING, PASSWORD

User = get_user_model()


class AccountSerializerReviewTests(TestCase):
    def setUp(self):
        # Independent test requests must not inherit another test's rate budget.
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()

    def registration(self, email):
        return {"email": email, "display_name": "Synthetic", "password": PASSWORD}

    def test_normalized_email_boundaries(self):
        for length in (254, 255, 256):
            email = "one@" + ".".join(
                ["ß" * 20, "a" * 50, "b" * 50, "c" * 50, "d" * (length - 202), "net"]
            )
            self.assertEqual(len(email.casefold()), length)
            response = self.client.post(
                "/api/auth/register/", self.registration(email), format="json"
            )
            self.assertEqual(
                response.status_code, 201 if length == 254 else 400, response.data
            )
            self.assertEqual(
                User.objects.filter(email=email.casefold()).count(), int(length == 254)
            )
            if length != 254:
                self.assertIn("email", response.data)
        self.assertEqual(User.objects.count(), 1)

    def test_same_unicode_email_can_register_and_login(self):
        email = "probe@Ა.invalid"
        padded = f"  {PASSWORD}  "
        response = self.client.post(
            "/api/auth/register/",
            {**self.registration(email), "password": padded},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["email"], email.casefold())
        for value in (email, email.casefold()):
            response = self.client.post(
                "/api/auth/login/", {"email": value, "password": padded}, format="json"
            )
            self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(
            "/api/auth/login/", {"email": email, "password": PASSWORD}, format="json"
        )
        self.assertEqual(response.status_code, 401)

    def test_one_canonical_uniqueness_query(self):
        serializer = RegisterSerializer(data=self.registration("Mixed@Example.invalid"))
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(serializer.is_valid(), serializer.errors)
        selects = [
            q["sql"]
            for q in queries
            if q["sql"].lstrip().upper().startswith("SELECT")
            and "accounts_user" in q["sql"]
        ]
        self.assertEqual(len(selects), 1)
        self.assertEqual(serializer.validated_data["email"], "mixed@example.invalid")

    def test_unrelated_integrity_error_rolls_back_without_false_duplicate(self):
        serializer = RegisterSerializer(data=self.registration("fk@example.invalid"))
        self.assertTrue(serializer.is_valid(), serializer.errors)
        manager = User.groups.related_manager_cls
        with patch.object(
            manager, "add", side_effect=IntegrityError(1452, "Synthetic FK failure")
        ):
            with self.assertRaises(IntegrityError):
                serializer.save()
        self.assertFalse(User.objects.filter(email="fk@example.invalid").exists())

    def test_registration_missing_tenant_group_returns_json_and_no_user(self):
        Group.objects.filter(name="Tenant").update(name="MissingTenant")
        email = "missing-group@example.invalid"
        with self.assertLogs("apps.accounts.serializers", level="ERROR") as log:
            response = self.client.post(
                "/api/auth/register/",
                self.registration(email),
                format="json",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            response.json(), {"detail": "Registration is temporarily unavailable."}
        )
        self.assertFalse(User.objects.filter(email=email).exists())
        self.assertEqual(len(log.output), 1)
        self.assertNotIn(email, log.output[0])
        self.assertNotIn(PASSWORD, log.output[0])

    def test_logout_schema_has_no_response_body(self):
        self.assertEqual(
            self.client.post(
                "/api/auth/register/",
                self.registration("logout@example.invalid"),
                format="json",
            ).status_code,
            201,
        )
        token = self.client.post(
            "/api/auth/login/",
            {"email": "logout@example.invalid", "password": PASSWORD},
            format="json",
        ).data
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + token["access"])
        response = self.client.post(
            "/api/auth/logout/", {"refresh": token["refresh"]}, format="json"
        )
        self.assertEqual((response.status_code, response.content), (204, b""))
        schema = SchemaGenerator().get_schema(public=True)
        operation = schema["paths"]["/api/auth/logout/"]["post"]
        self.assertEqual(set(operation["responses"]), {"204"})
        self.assertNotIn("content", operation["responses"]["204"])
        self.assertTrue(
            schema["components"]["schemas"]["Logout"]["properties"]["refresh"][
                "writeOnly"
            ]
        )


@skipUnless(
    connection.vendor == "mysql", "Concurrent registration acceptance needs MySQL"
)
class RegistrationRaceTests(TransactionTestCase):
    def test_canonical_email_race_creates_one_user_and_tenant_membership(self):
        Group.objects.get_or_create(name="Tenant")
        gate = Barrier(2)

        def register(email):
            try:
                connection.ensure_connection()
                thread_id = connection.connection.thread_id()
                serializer = RegisterSerializer(
                    data={
                        "email": email,
                        "display_name": "Synthetic",
                        "password": PASSWORD,
                    }
                )
                assert serializer.is_valid(), serializer.errors
                gate.wait(timeout=10)
                try:
                    serializer.save()
                    return thread_id, 201
                except ValidationError as exc:
                    assert "email" in exc.detail
                    return thread_id, 400
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(register, email)
                for email in ("Race@example.invalid", "race@EXAMPLE.invalid")
            ]
            outcomes = [f.result(timeout=20) for f in futures]
        self.assertNotEqual(outcomes[0][0], outcomes[1][0])
        self.assertCountEqual([x[1] for x in outcomes], [201, 400])
        user = User.objects.get(email="race@example.invalid")
        self.assertEqual(list(user.groups.values_list("name", flat=True)), ["Tenant"])
        self.assertTrue(user.check_password(PASSWORD))


class ActivityFormParser(HTMLParser):
    """Inspect the actual rendered POST control and its submitted options."""

    def __init__(self):
        super().__init__()
        self.form = None
        self.in_activity = False
        self.controls = []
        self.options = []
        self.checkboxes = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.form = attrs
        if tag == "select" and attrs.get("name") == "is_active":
            self.in_activity = True
            self.controls.append((self.form, attrs))
        if tag == "input" and attrs.get("name") == "is_active":
            self.checkboxes.append(attrs)
        if tag == "option" and self.in_activity:
            self.options.append(attrs)

    def handle_endtag(self, tag):
        if tag == "select":
            self.in_activity = False
        if tag == "form":
            self.form = None


class ListingSerializerReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email="owner-s@example.invalid", display_name="Owner"
        )
        cls.other_owner = User.objects.create_user(
            email="other-s@example.invalid", display_name="Other"
        )
        cls.tenant = User.objects.create_user(
            email="tenant-s@example.invalid", display_name="Tenant"
        )
        for owner in (cls.owner, cls.other_owner):
            owner.groups.add(Group.objects.get(name="Landlord"))
        cls.tenant.groups.add(Group.objects.get(name="Tenant"))

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def write(self, method, url, data, fmt):
        fn = getattr(self.client, method)
        if fmt == "form":
            return fn(
                url, urlencode(data), content_type="application/x-www-form-urlencoded"
            )
        return fn(url, data, format=fmt)

    def create(self, **changes):
        response = self.client.post(
            "/api/listings/", {**LISTING, "unit_number": "4B", **changes}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response

    def test_activation_default_and_patch_for_all_formats(self):
        for fmt in ("json", "multipart", "form"):
            for value in (None, False):
                with self.subTest(fmt=fmt, value=value):
                    body = dict(LISTING)
                    if value is not None:
                        body["is_active"] = False if fmt == "json" else "false"
                    response = self.write("post", "/api/listings/", body, fmt)
                    self.assertEqual(response.status_code, 201, response.data)
                    lid = response.data["id"]
                    self.assertIs(response.data["is_active"], value is None)
                    url = f"/api/listings/{lid}/"
                    response = self.write("patch", url, {"title": "Updated"}, fmt)
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertIs(response.data["is_active"], value is None)
                    self.client.force_authenticate(None)
                    self.assertEqual(
                        self.client.get(url).status_code, 200 if value is None else 404
                    )
                    self.client.force_authenticate(self.owner)

    def test_rendered_activity_form_submits_both_states(self):
        # Use the values from the real browsable API control, not manually
        # invented BooleanField values that a browser may never submit.
        html = self.client.get("/api/listings/", HTTP_ACCEPT="text/html")
        self.assertEqual(html.status_code, 200)
        form = ActivityFormParser()
        form.feed(html.content.decode(html.charset))
        self.assertEqual(len(form.controls), 1)
        self.assertEqual(form.checkboxes, [])
        form_attrs, select = form.controls[0]
        self.assertEqual(form_attrs["method"].lower(), "post")
        self.assertEqual(select["name"], "is_active")
        self.assertEqual([opt["value"] for opt in form.options], ["true", "false"])
        self.assertEqual(
            [opt["value"] for opt in form.options if "selected" in opt],
            ["true"],
        )
        for option in form.options:
            with self.subTest(option=option["value"]):
                self.assertNotIn("disabled", option)
                active = option["value"] == "true"
                body = {**LISTING, select["name"]: option["value"]}
                # The generated DRF HTML form uses multipart/form-data.
                content_type = form_attrs.get(
                    "enctype", "application/x-www-form-urlencoded"
                )
                fmt = "multipart" if content_type == "multipart/form-data" else "form"
                self.assertIn(
                    content_type,
                    ("multipart/form-data", "application/x-www-form-urlencoded"),
                )
                response = self.write("post", "/api/listings/", body, fmt)
                self.assertEqual(response.status_code, 201, response.data)
                self.assertIs(response.data["is_active"], active)
                url = f"/api/listings/{response.data['id']}/"
                self.client.force_authenticate(None)
                self.assertEqual(
                    self.client.get(url).status_code, 200 if active else 404
                )
                self.client.force_authenticate(self.owner)

    def test_explicit_blank_activity_rejected_in_all_formats(self):
        active = self.create(is_active=True).data["id"]
        inactive = self.create(is_active=False).data["id"]
        before = Listing.objects.count()
        for fmt in ("json", "multipart", "form"):
            with self.subTest(fmt=fmt, method="POST"):
                response = self.write(
                    "post", "/api/listings/", {**LISTING, "is_active": ""}, fmt
                )
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("is_active", response.data)
                self.assertEqual(Listing.objects.count(), before)
            for lid in (active, inactive):
                with self.subTest(fmt=fmt, method="PATCH", lid=lid):
                    snapshot = Listing.objects.values().get(pk=lid)
                    response = self.write(
                        "patch",
                        f"/api/listings/{lid}/",
                        {"is_active": "", "title": "Must not change"},
                        fmt,
                    )
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn("is_active", response.data)
                    self.assertEqual(Listing.objects.values().get(pk=lid), snapshot)

    def test_public_owner_write_contract_and_visibility(self):
        created = self.create()
        lid = created.data["id"]
        self.assertEqual(created.data["unit_number"], "4B")
        url = f"/api/listings/{lid}/"
        for actor in (None, self.tenant, self.other_owner, self.owner):
            self.client.force_authenticate(actor)
            detail = self.client.get(url)
            self.assertEqual(detail.status_code, 200, detail.data)
            self.assertEqual("unit_number" in detail.data, actor == self.owner)
            catalog = self.client.get("/api/listings/").data["results"]
            self.assertNotIn("unit_number", next(x for x in catalog if x["id"] == lid))
        self.client.force_authenticate(self.other_owner)
        self.assertEqual(
            self.client.patch(url, {"unit_number": "X"}, format="json").status_code, 403
        )
        self.client.force_authenticate(self.owner)
        changed = self.client.patch(
            url, {"unit_number": "5A", "is_active": False}, format="json"
        )
        self.assertEqual(changed.data["unit_number"], "5A")
        self.assertEqual(self.client.get(url).data["unit_number"], "5A")
        self.client.force_authenticate(self.other_owner)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_empty_unknown_and_readonly_patch_dont_write(self):
        lid = self.create().data["id"]
        url = f"/api/listings/{lid}/"
        before = Listing.objects.values().get(pk=lid)
        for body in ({}, {"titel": "Typo"}, {"landlord_id": self.other_owner.pk}):
            with self.subTest(body=body), CaptureQueriesContext(connection) as queries:
                r = self.client.patch(url, body, format="json")
                self.assertEqual(r.status_code, 200, r.data)
                self.assertEqual(Listing.objects.values().get(pk=lid), before)
            self.assertFalse(
                any(q["sql"].lstrip().upper().startswith("UPDATE") for q in queries)
            )
        r = self.client.patch(
            url, {"title": "Changed", "landlord_id": self.other_owner.pk}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["title"], "Changed")
        self.assertEqual(r.data["landlord_id"], self.owner.pk)

    def test_metadata_and_html_forms_follow_request_action(self):
        lid = self.create().data["id"]
        booking = Booking.objects.create(
            listing_id=lid,
            tenant=self.tenant,
            check_in=timezone.localdate() + timedelta(days=2),
            check_out=timezone.localdate() + timedelta(days=3),
        )
        self.client.force_authenticate(self.tenant)
        for url, fields in (
            ("/api/bookings/", {"listing_id", "check_in", "check_out"}),
            ("/api/reviews/", {"booking_id", "rating", "comment"}),
        ):
            r = self.client.options(url)
            self.assertEqual(r.status_code, 200, r.data)
            post = r.data["actions"]["POST"]
            self.assertEqual(set(post), fields)
            self.assertTrue(
                all(not x["read_only"] and x["required"] for x in post.values())
            )
        html = self.client.get("/api/bookings/", HTTP_ACCEPT="text/html")
        self.assertEqual(html.status_code, 200)
        self.assertContains(html, 'name="listing_id"')
        self.assertContains(html, 'name="check_in"')
        html = self.client.options("/api/reviews/", HTTP_ACCEPT="text/html")
        self.assertEqual(html.status_code, 200)
        self.assertContains(html, 'name="booking_id"')
        self.assertContains(html, 'name="rating"')
        self.assertEqual(
            self.client.options(f"/api/bookings/{booking.pk}/cancel/").data["actions"][
                "POST"
            ],
            {},
        )
        self.assertNotIn(
            "POST",
            self.client.options(f"/api/bookings/{booking.pk}/confirm/").data.get(
                "actions", {}
            ),
        )
        self.client.force_authenticate(self.owner)
        for url in ("/api/bookings/", "/api/reviews/"):
            self.assertNotIn("POST", self.client.options(url).data.get("actions", {}))
        for name in ("confirm", "reject"):
            self.assertEqual(
                self.client.options(f"/api/bookings/{booking.pk}/{name}/").data[
                    "actions"
                ]["POST"],
                {},
            )
        self.assertNotIn(
            "POST",
            self.client.options(f"/api/bookings/{booking.pk}/cancel/").data.get(
                "actions", {}
            ),
        )

    def test_listing_and_booking_schema_contracts(self):
        s = SchemaGenerator().get_schema(public=True)
        components = s["components"]["schemas"]
        self.assertNotIn("unit_number", components["ListingPublic"]["properties"])
        self.assertTrue(
            components["ListingOwner"]["properties"]["unit_number"]["readOnly"]
        )
        self.assertIn("unit_number", components["ListingWrite"]["properties"])
        self.assertNotIn("landlord_id", components["ListingWrite"]["properties"])
        self.assertTrue(
            components["ListingWrite"]["properties"]["is_active"]["default"]
        )
        detail = s["paths"]["/api/listings/{id}/"]["get"]["responses"]["200"][
            "content"
        ]["application/json"]["schema"]
        self.assertCountEqual(
            detail["anyOf"],
            [
                {"$ref": "#/components/schemas/ListingPublic"},
                {"$ref": "#/components/schemas/ListingOwner"},
            ],
        )
        params = {
            p["name"]: p["schema"]
            for p in s["paths"]["/api/bookings/"]["get"]["parameters"]
        }
        self.assertCountEqual(params["role"]["enum"], ["tenant", "landlord"])
        self.assertEqual(params["role"]["default"], "tenant")
        self.assertCountEqual(
            params["scope"]["enum"], ["active", "completed", "history"]
        )
        self.assertCountEqual(params["status"]["enum"], Booking.Status.values)
