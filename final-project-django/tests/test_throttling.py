"""Regression tests for the three scoped request limits."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from drf_spectacular.generators import SchemaGenerator
from jsonschema import validate
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from apps.listings.models import City, Listing
from apps.statistics.models import ViewEvent
from tests.test_vertical import PASSWORD

User = get_user_model()
REGISTER = "/api/auth/register/"
LOGIN = "/api/auth/login/"
ADDRESS = "192.0.2.10"
SECOND = "192.0.2.11"


class ThrottlingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email="throttle-owner@example.invalid",
            display_name="Owner",
            password=PASSWORD,
        )
        cls.tenant = User.objects.create_user(
            email="throttle-tenant@example.invalid",
            display_name="Tenant",
            password=PASSWORD,
        )
        cls.listings = [
            Listing.objects.create(
                landlord=cls.owner,
                title=f"Throttle flat {i}",
                description="Test",
                city=City.objects.get(name="Hannover"),
                postal_code="30159",
                street="Test street",
                house_number=str(i + 1),
                housing_type=Listing.HousingType.STUDIO,
                rooms=1,
                price_per_night="50.00",
            )
            for i in range(2)
        ]

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.now = 10000.0
        timer = patch.object(
            SimpleRateThrottle, "timer", staticmethod(lambda: self.now)
        )
        timer.start()
        self.addCleanup(timer.stop)
        self.client = APIClient(REMOTE_ADDR=ADDRESS)

    def register(self, n, **headers):
        return self.client.post(
            REGISTER,
            {
                "email": f"throttle-new-{n}@example.invalid",
                "display_name": "New tenant",
                "password": PASSWORD,
            },
            format="json",
            **headers,
        )

    def login(self, password, **headers):
        return self.client.post(
            LOGIN,
            {"email": self.tenant.email, "password": password},
            format="json",
            **headers,
        )

    def assert_limited(self, response, seconds):
        self.assertEqual(response.status_code, 429, response.data)
        self.assertEqual(response["Retry-After"], str(seconds))
        self.assertIn("detail", response.json())

    def test_registration_boundary_reset_and_independent_address(self):
        for i in range(5):
            self.assertEqual(self.register(i).status_code, 201)
        self.assert_limited(self.register(5, HTTP_X_FORWARDED_FOR=SECOND), 3600)
        self.assertFalse(
            User.objects.filter(email="throttle-new-5@example.invalid").exists()
        )
        self.now += 3599
        self.assert_limited(self.register(5), 1)
        self.assertEqual(self.register(6, REMOTE_ADDR=SECOND).status_code, 201)
        self.now += 1
        self.assertEqual(self.register(5).status_code, 201)

    def test_failed_registration_counts_and_options_does_not(self):
        for _ in range(6):
            self.assertEqual(self.client.options(REGISTER).status_code, 200)
        for _ in range(5):
            self.assertEqual(
                self.client.post(REGISTER, {}, format="json").status_code, 400
            )
        self.assert_limited(self.register(1), 3600)
        self.assertEqual(self.login(PASSWORD).status_code, 200)

    def test_login_counts_success_failure_and_reset(self):
        for _ in range(11):
            self.assertEqual(self.client.options(LOGIN).status_code, 200)
        for i in range(10):
            response = self.login(PASSWORD if i == 0 else "wrong-password")
            self.assertEqual(response.status_code, 200 if i == 0 else 401)
        self.assert_limited(self.login(PASSWORD, HTTP_X_FORWARDED_FOR=SECOND), 60)
        self.now += 59
        self.assert_limited(self.login(PASSWORD), 1)
        self.assertEqual(self.login(PASSWORD, REMOTE_ADDR=SECOND).status_code, 200)
        self.assertEqual(self.register(1).status_code, 201)
        self.now += 1
        self.assertEqual(self.login(PASSWORD).status_code, 200)

    def test_guest_card_limit_shared_across_listings_and_no_extra_event(self):
        urls = [f"/api/listings/{listing.pk}/" for listing in self.listings]
        for i in range(30):
            self.assertEqual(self.client.get(urls[i % 2]).status_code, 200)
        self.assertEqual(ViewEvent.objects.filter(viewer__isnull=True).count(), 30)
        self.assert_limited(self.client.get(urls[0], HTTP_X_FORWARDED_FOR=SECOND), 60)
        self.assertEqual(ViewEvent.objects.count(), 30)
        self.now += 59
        self.assert_limited(self.client.get(urls[1]), 1)
        self.assertEqual(ViewEvent.objects.count(), 30)
        self.assertEqual(self.client.get(urls[0], REMOTE_ADDR=SECOND).status_code, 200)
        self.now += 1
        self.assertEqual(self.client.get(urls[0]).status_code, 200)
        self.assertEqual(ViewEvent.objects.count(), 32)

    def test_other_methods_and_authenticated_views_are_not_limited(self):
        url = f"/api/listings/{self.listings[0].pk}/"
        for _ in range(31):
            self.assertEqual(self.client.head(url).status_code, 200)
            self.assertEqual(self.client.options(url).status_code, 401)
            self.assertEqual(self.client.get("/api/listings/").status_code, 200)
        self.assertEqual(ViewEvent.objects.count(), 0)
        for _ in range(30):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assert_limited(self.client.get(url), 60)
        self.assertEqual(self.client.head(url).status_code, 200)
        self.assertEqual(self.client.options(url).status_code, 401)
        self.assertEqual(self.client.get("/api/listings/").status_code, 200)
        self.client.force_authenticate(self.tenant)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(ViewEvent.objects.filter(viewer=self.tenant).count(), 1)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(ViewEvent.objects.count(), 31)
        self.client.force_authenticate(None)
        self.assert_limited(self.client.get(url), 60)

    def test_openapi_documents_error_and_retry_after(self):
        paths = SchemaGenerator().get_schema(public=True)["paths"]
        for path, method, count, seconds, request in (
            (
                REGISTER,
                "post",
                5,
                3600,
                lambda: self.client.post(REGISTER, {}, format="json"),
            ),
            (LOGIN, "post", 10, 60, lambda: self.client.post(LOGIN, {}, format="json")),
            (
                "/api/listings/{id}/",
                "get",
                30,
                60,
                lambda: self.client.get(f"/api/listings/{self.listings[0].pk}/"),
            ),
        ):
            with self.subTest(path=path):
                for _ in range(count):
                    self.assertNotEqual(request().status_code, 429)
                result = request()
                self.assert_limited(result, seconds)
                declaration = paths[path][method]["responses"]["429"]
                validate(
                    result.json(), declaration["content"]["application/json"]["schema"]
                )
                self.assertEqual(
                    declaration["headers"]["Retry-After"]["schema"]["type"], "integer"
                )
