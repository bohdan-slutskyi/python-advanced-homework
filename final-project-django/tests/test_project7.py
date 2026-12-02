"""Regression tests for the Project 7 teacher review."""

import re
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.bookings.models import Booking
from apps.listings.models import MAX_DESCRIPTION_LENGTH, City, District, Listing
from apps.reviews.models import MAX_COMMENT_LENGTH, Review
from apps.reviews.services import create_review, update_review
from tests.test_vertical import LISTING


class ListingHideTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(
            email="p7-owner@example.invalid", display_name="Owner"
        )
        cls.tenant = User.objects.create_user(
            email="p7-tenant@example.invalid", display_name="Tenant"
        )
        cls.owner.groups.add(Group.objects.get(name="Landlord"))
        cls.tenant.groups.add(Group.objects.get(name="Tenant"))
        cls.city = City.objects.get(name="Berlin")

    def test_hide_policy_for_all_booking_states(self):
        today = timezone.localdate()
        for state, start, end, blocked in (
            (Booking.Status.PENDING, 1, 3, True),
            (Booking.Status.CONFIRMED, 1, 3, True),
            (Booking.Status.CONFIRMED, 0, 3, True),
            (Booking.Status.CONFIRMED, -1, 3, True),
            (Booking.Status.CONFIRMED, -3, 0, False),
            (Booking.Status.CANCELLED, 1, 3, False),
            (Booking.Status.REJECTED, 1, 3, False),
            (Booking.Status.PENDING, 0, 3, False),
        ):
            for method in ("patch", "delete"):
                with self.subTest(state=state, start=start, end=end, method=method):
                    listing = Listing.objects.create(
                        landlord=self.owner,
                        title="P7",
                        description="P7",
                        city=self.city,
                        postal_code="10115",
                        street="Street",
                        house_number="1",
                        housing_type="STUDIO",
                        rooms=1,
                        price_per_night="50.00",
                    )
                    booking = Booking.objects.create(
                        listing=listing,
                        tenant=self.tenant,
                        status=state,
                        check_in=today + timedelta(days=start),
                        check_out=today + timedelta(days=end),
                        cancelled_at=(
                            timezone.now()
                            if state == Booking.Status.CANCELLED
                            else None
                        ),
                    )
                    initial_updated = listing.updated_at
                    url = f"/api/listings/{listing.pk}/"
                    client = APIClient()
                    client.force_authenticate(self.owner)
                    response = (
                        client.patch(
                            url, {"is_active": False, "title": "Changed"}, format="json"
                        )
                        if method == "patch"
                        else client.delete(url)
                    )
                    self.assertEqual(
                        response.status_code,
                        409 if blocked else (200 if method == "patch" else 204),
                    )
                    listing.refresh_from_db()
                    booking.refresh_from_db()
                    self.assertEqual(booking.status, state)
                    self.assertEqual(listing.is_active, blocked)
                    if blocked:
                        self.assertEqual(listing.updated_at, initial_updated)
                        self.assertEqual(listing.title, "P7")
                        self.assertIsNone(listing.deleted_at)
                        client.force_authenticate(self.tenant)
                        self.assertEqual(client.get(url).status_code, 200)
                    elif method == "delete":
                        self.assertIsNotNone(listing.deleted_at)

    def test_description_limit_api_model_and_db(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        for size in (MAX_DESCRIPTION_LENGTH - 1, MAX_DESCRIPTION_LENGTH):
            response = client.post(
                "/api/listings/", {**LISTING, "description": "😀" * size}, format="json"
            )
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(
                Listing.objects.get(pk=response.data["id"]).description, "😀" * size
            )
        listing = Listing.objects.get(pk=response.data["id"])
        too_long = "😀" * (MAX_DESCRIPTION_LENGTH + 1)
        self.assertIn(
            "description",
            client.post(
                "/api/listings/", {**LISTING, "description": too_long}, format="json"
            ).data,
        )
        response = client.patch(
            f"/api/listings/{listing.pk}/", {"description": too_long}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("description", response.data)
        listing.description = too_long
        with self.assertRaises(ModelValidationError) as error:
            listing.full_clean()
        self.assertIn("description", error.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Listing.objects.filter(pk=listing.pk).update(description=too_long)
        listing.refresh_from_db()
        self.assertEqual(listing.description, "😀" * MAX_DESCRIPTION_LENGTH)

    def test_review_limit_api_service_model_and_db(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        listing = Listing.objects.get(
            pk=client.post("/api/listings/", LISTING, format="json").data["id"]
        )
        today = timezone.localdate()
        booking = Booking.objects.create(
            listing=listing,
            tenant=self.tenant,
            status=Booking.Status.CONFIRMED,
            check_in=today - timedelta(days=3),
            check_out=today,
        )
        client.force_authenticate(self.tenant)
        too_long = "😀" * (MAX_COMMENT_LENGTH + 1)
        payload = {"booking_id": booking.pk, "rating": 5}
        response = client.post(
            "/api/reviews/", {**payload, "comment": too_long}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("comment", response.data)
        with self.assertRaises(ValidationError) as error:
            create_review(
                actor=self.tenant, booking_id=booking.pk, rating=5, comment=too_long
            )
        self.assertIn("comment", error.exception.detail)
        self.assertFalse(Review.objects.filter(booking=booking).exists())
        response = client.post(
            "/api/reviews/",
            {**payload, "comment": "😀" * (MAX_COMMENT_LENGTH - 1)},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        review = Review.objects.get(pk=response.data["id"])
        url = f"/api/reviews/{review.pk}/"
        self.assertEqual(
            client.patch(
                url, {"comment": "😀" * MAX_COMMENT_LENGTH}, format="json"
            ).status_code,
            200,
        )
        response = client.patch(url, {"comment": too_long}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("comment", response.data)
        with self.assertRaises(ValidationError) as error:
            update_review(
                actor=self.tenant, review_id=review.pk, changes={"comment": too_long}
            )
        self.assertIn("comment", error.exception.detail)
        review.comment = too_long
        with self.assertRaises(ModelValidationError) as error:
            review.full_clean()
        self.assertIn("comment", error.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Review.objects.filter(pk=review.pk).update(comment=too_long)
        review.refresh_from_db()
        self.assertEqual(review.comment, "😀" * MAX_COMMENT_LENGTH)

    def test_same_named_municipalities_require_ags_and_keep_district_scope(self):
        first = City.objects.create(name="Berg", ags="09188113")
        second = City.objects.create(name="Berg", ags="09475113")
        districts = [
            District.objects.create(city=city, name="Test district")
            for city in (first, second)
        ]
        client = APIClient()
        client.force_authenticate(self.owner)
        payload = {**LISTING, "city": "Berg", "district": "Test district"}
        response = client.post("/api/listings/", payload, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("city", response.data)
        for code in ("11000000", "99999999", "123", "０９１８８１１３"):
            response = client.post(
                "/api/listings/", {**payload, "city_ags": code}, format="json"
            )
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("city_ags", response.data)
        ids = []
        for city, district in zip((first, second), districts, strict=True):
            response = client.post(
                "/api/listings/", {**payload, "city_ags": city.ags}, format="json"
            )
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(
                (response.data["city"], response.data["city_ags"]), ("Berg", city.ags)
            )
            listing = Listing.objects.get(pk=response.data["id"])
            self.assertEqual(
                (listing.city_id, listing.district_id), (city.pk, district.pk)
            )
            ids.append(listing.pk)
        url = f"/api/listings/{ids[0]}/"
        self.assertEqual(
            client.patch(url, {"city_ags": second.ags}, format="json").status_code, 400
        )
        self.assertEqual(
            client.patch(url, {"title": "Keep location"}, format="json").data[
                "city_ags"
            ],
            first.ags,
        )
        client.force_authenticate(None)
        self.assertCountEqual(
            [
                row["id"]
                for row in client.get("/api/listings/", {"city": "Berg"}).data[
                    "results"
                ]
            ],
            ids,
        )
        response = client.get(
            "/api/listings/", {"city": "Berg", "city_ags": second.ags}
        )
        self.assertEqual([row["id"] for row in response.data["results"]], [ids[1]])
        catalogue = client.get("/api/cities/").data["results"]
        self.assertIn({"city": "Berg", "city_ags": first.ags}, catalogue)
        self.assertIn({"city": "Berg", "city_ags": second.ags}, catalogue)
        self.assertIn({"city": "Hamburg", "city_ags": "02000000"}, catalogue)

    def test_ags_database_constraints_and_legacy_string_api(self):
        for invalid in ("", "1234567", "1234567x", "１２３４５６７８", self.city.ags):
            with self.subTest(code=invalid):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    City.objects.create(name="Test", ags=invalid)
        client = APIClient()
        client.force_authenticate(self.owner)
        response = client.post("/api/listings/", LISTING, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["city_ags"], "03241001")
        response = client.patch(
            f"/api/listings/{response.data['id']}/",
            {"title": "No geography change"},
            format="json",
        )
        self.assertEqual(response.data["city_ags"], "03241001")

    def test_ags_input_contract_in_all_parsers(self):
        client = APIClient()
        client.force_authenticate(self.owner)

        def write(method, url, data, fmt):
            fn = getattr(client, method)
            if fmt == "form":
                return fn(
                    url,
                    urlencode(data),
                    content_type="application/x-www-form-urlencoded",
                )
            return fn(url, data, format=fmt)

        City.objects.create(name="Berg", ags="09188113")
        City.objects.create(name="Berg", ags="09475113")
        for fmt in ("json", "multipart", "form"):
            for extra in ({}, {"city_ags": ""}, {"city_ags": "03241001"}):
                with self.subTest(fmt=fmt, extra=extra):
                    response = write(
                        "post", "/api/listings/", {**LISTING, **extra}, fmt
                    )
                    self.assertEqual(response.status_code, 201, response.data)
                    self.assertEqual(response.data["city_ags"], "03241001")
                    pk = response.data["id"]
                    url = f"/api/listings/{pk}/"
                    result = write("patch", url, {"title": "Changed", **extra}, fmt)
                    self.assertEqual(result.status_code, 200, result.data)
                    self.assertEqual(result.data["city_ags"], "03241001")
                    self.assertEqual(result.data["title"], "Changed")
                    for bad in (
                        " ",
                        "0324100",
                        "99999999",
                        "11000000",
                        "０３２４１００１",
                    ):
                        before = Listing.objects.values().get(pk=pk)
                        result = write(
                            "patch",
                            url,
                            {
                                "city": "Hannover",
                                "city_ags": bad,
                                "title": "Must not change",
                            },
                            fmt,
                        )
                        self.assertEqual(result.status_code, 400, result.data)
                        self.assertIn("city_ags", result.data)
                        self.assertEqual(Listing.objects.values().get(pk=pk), before)
            for code in ("", "09188113", "09475113"):
                result = write(
                    "post",
                    "/api/listings/",
                    {**LISTING, "city": "Berg", "district": "", "city_ags": code},
                    fmt,
                )
                self.assertEqual(result.status_code, 201 if code else 400, result.data)
                if code:
                    self.assertEqual(result.data["city_ags"], code)
        berlin = {**LISTING, "city": "Berlin", "district": "Mitte"}
        for bad in (11000000, 11000000.0, True, None, []):
            result = client.post(
                "/api/listings/", {**berlin, "city_ags": bad}, format="json"
            )
            self.assertEqual(result.status_code, 400, result.data)
            self.assertIn("city_ags", result.data)
        created = client.post("/api/listings/", berlin, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        pk = created.data["id"]
        before = Listing.objects.values().get(pk=pk)
        result = client.patch(
            f"/api/listings/{pk}/",
            {"title": "Must not change", "city_ags": 11000000},
            format="json",
        )
        self.assertEqual(result.status_code, 400, result.data)
        self.assertEqual(Listing.objects.values().get(pk=pk), before)

    def test_ags_schema_documents_optional_blank_string(self):
        schema = SchemaGenerator().get_schema(public=True)
        for component in ("ListingWrite", "PatchedListingWrite"):
            field = schema["components"]["schemas"][component]["properties"]["city_ags"]
            pattern, blank = field["oneOf"]
            self.assertEqual(pattern["type"], "string")
            self.assertEqual(blank, {"type": "string", "maxLength": 0})
            self.assertIsNone(re.fullmatch(pattern["pattern"], ""))
            self.assertIsNotNone(re.fullmatch(pattern["pattern"], "03241001"))
            self.assertIsNone(re.fullmatch(pattern["pattern"], "0324100"))
            self.assertIn("blank", field["description"].lower())
