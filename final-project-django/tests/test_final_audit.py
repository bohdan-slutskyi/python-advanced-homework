"""Regression tests for the final audit's documented errors and review UI."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from jsonschema import validate
from rest_framework.test import APIClient

from apps.bookings.models import Booking
from apps.listings.models import City, Listing
from apps.reviews.models import Review
from tests.test_vertical import LISTING


class FinalAuditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model()
        cls.owner = user.objects.create_user(
            email="audit-owner@example.invalid", display_name="Owner"
        )
        cls.author = user.objects.create_user(
            email="audit-author@example.invalid", display_name="Author"
        )
        cls.other = user.objects.create_user(
            email="audit-other@example.invalid", display_name="Other"
        )
        cls.owner.groups.add(Group.objects.get(name="Landlord"))
        cls.author.groups.add(Group.objects.get(name="Tenant"))
        cls.other.groups.add(Group.objects.get(name="Tenant"))
        cls.listing = Listing.objects.create(
            landlord=cls.owner,
            title="Audit flat",
            description="Audit",
            city=City.objects.get(name="Hannover"),
            postal_code="30159",
            street="Street",
            house_number="5",
            housing_type="STUDIO",
            rooms=1,
            price_per_night="72.50",
        )
        today = timezone.localdate()
        cls.stay = Booking.objects.create(
            listing=cls.listing,
            tenant=cls.author,
            check_in=today - timedelta(days=4),
            check_out=today,
            status=Booking.Status.CONFIRMED,
        )
        cls.future = Booking.objects.create(
            listing=cls.listing,
            tenant=cls.author,
            check_in=today + timedelta(days=3),
            check_out=today + timedelta(days=6),
        )
        cls.review = Review.objects.create(
            booking=cls.stay, rating=5, comment="Original"
        )
        cls.paths = SchemaGenerator().get_schema(public=True)["paths"]

    def setUp(self):
        self.client = APIClient()

    def assert_error(self, method, path, status, response):
        self.assertEqual(response.status_code, status, response.data)
        declaration = self.paths[path][method]["responses"][str(status)]
        schema = declaration["content"]["application/json"]["schema"]
        self.assertTrue(declaration["description"])
        validate(instance=response.json(), schema=schema)

    def test_listing_validation_response_matches_openapi(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/listings/",
            {**LISTING, "city_ags": "11000000"},
            format="json",
        )
        self.assert_error("post", "/api/listings/", 400, response)
        response = self.client.get("/api/listings/?min_price=100&max_price=1")
        self.assert_error("get", "/api/listings/", 400, response)
        response = self.client.patch(
            f"/api/listings/{self.listing.pk}/",
            {"city": "Hannover", "city_ags": "11000000"},
            format="json",
        )
        self.assert_error("patch", "/api/listings/{id}/", 400, response)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.city.name, "Hannover")

    def test_profile_authentication_response_matches_openapi(self):
        response = self.client.get("/api/auth/me/")
        self.assert_error("get", "/api/auth/me/", 401, response)
        response = self.client.get(
            "/api/auth/me/", HTTP_AUTHORIZATION="Bearer invalid-token"
        )
        self.assert_error("get", "/api/auth/me/", 401, response)

    def test_duplicate_review_response_matches_openapi(self):
        self.client.force_authenticate(self.author)
        response = self.client.post(
            "/api/reviews/",
            {"booking_id": self.stay.pk, "rating": 1, "comment": "Duplicate"},
            format="json",
        )
        self.assert_error("post", "/api/reviews/", 409, response)
        self.assertEqual(Review.objects.count(), 1)
        self.review.refresh_from_db()
        self.assertEqual(self.review.comment, "Original")

    def test_booking_action_conflicts_match_openapi(self):
        url = f"/api/bookings/{self.future.pk}/"
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.post(url + "confirm/").status_code, 200)
        for action in ("confirm", "reject"):
            with self.subTest(action=action):
                response = self.client.post(url + action + "/")
                self.assert_error(
                    "post", f"/api/bookings/{{id}}/{action}/", 409, response
                )
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.post(url + "cancel/").status_code, 200)
        response = self.client.post(url + "cancel/")
        self.assert_error("post", "/api/bookings/{id}/cancel/", 409, response)
        self.future.refresh_from_db()
        self.assertEqual(self.future.status, Booking.Status.CANCELLED)

    def test_review_browsable_patch_only_for_author(self):
        url = f"/api/reviews/{self.review.pk}/"
        for user, visible, expected in (
            (None, False, 401),
            (self.other, False, 404),
            (self.owner, False, 404),
            (self.author, True, 200),
        ):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                page = self.client.get(url, HTTP_ACCEPT="text/html")
                self.assertEqual(page.status_code, 200)
                if visible:
                    self.assertContains(page, 'data-method="PATCH"')
                else:
                    self.assertNotContains(page, 'data-method="PATCH"')
                self.assertNotIn("tenant_id", page.data)
                self.assertNotIn("booking_id", page.data)
                response = self.client.patch(url, {"rating": 4}, format="json")
                self.assertEqual(response.status_code, expected, response.data)
                if not visible:
                    self.assert_error("patch", "/api/reviews/{id}/", expected, response)
                    self.review.refresh_from_db()
                    self.assertEqual(self.review.rating, 5)
        self.review.refresh_from_db()
        self.assertEqual(self.review.rating, 4)
        self.assertEqual(self.review.booking_id, self.stay.pk)

    def test_review_author_can_edit_retained_history_after_role_removal(self):
        self.listing.is_active = False
        self.listing.deleted_at = timezone.now()
        self.listing.save(update_fields=["is_active", "deleted_at"])
        self.author.groups.remove(Group.objects.get(name="Tenant"))
        url = f"/api/reviews/{self.review.pk}/"
        self.client.force_authenticate(self.author)
        self.assertContains(
            self.client.get(url, HTTP_ACCEPT="text/html"), 'data-method="PATCH"'
        )
        self.assertEqual(
            self.client.patch(url, {"comment": "Edited"}, format="json").status_code,
            200,
        )
        self.client.force_authenticate(self.owner)
        self.assertNotContains(
            self.client.get(url, HTTP_ACCEPT="text/html"), 'data-method="PATCH"'
        )
        self.assertEqual(
            self.client.patch(url, {"rating": 1}, format="json").status_code, 404
        )
