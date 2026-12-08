"""Regression for paginated municipality lookup in the live demo."""

import io
import os
import secrets
from contextlib import redirect_stdout
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import LiveServerTestCase, TestCase
from rest_framework.test import APIClient

from apps.listings.models import City, District
from infra import demo_flow


class DemoCatalogueTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.saved_checks = demo_flow.checks
        self.addCleanup(setattr, demo_flow, "checks", self.saved_checks)

    def call(self, method, path, expected):
        self.assertEqual(method, "GET")
        response = self.api.get(path)
        self.assertEqual(response.status_code, expected)
        return response.json()

    def test_lookup_on_first_and_second_page_and_absent(self):
        with (
            patch.object(demo_flow, "BASE_URL", "http://testserver"),
            patch.object(demo_flow, "call", side_effect=self.call) as call,
        ):
            self.assertTrue(demo_flow.catalogue_contains("Berlin", "11000000"))
            self.assertEqual(call.call_count, 1)
            City.objects.bulk_create(
                City(name=f"A synthetic {n:02}", ags=f"9900{n:04}") for n in range(20)
            )
            call.reset_mock()
            self.assertTrue(demo_flow.catalogue_contains("Berlin", "11000000"))
            self.assertEqual(call.call_count, 2)
            call.reset_mock()
            self.assertFalse(demo_flow.catalogue_contains("Berlin", "99999999"))
            self.assertEqual(call.call_count, 2)

    def test_reject_foreign_next_and_pagination_loop(self):
        for next_url, message in (
            ("http://foreign.invalid/api/cities/?page=2", "Unexpected"),
            (demo_flow.BASE_URL + "/api/cities/", "loop"),
        ):
            with (
                self.subTest(next_url=next_url),
                patch.object(
                    demo_flow, "call", return_value={"results": [], "next": next_url}
                ) as call,
            ):
                with self.assertRaisesRegex(AssertionError, message):
                    demo_flow.catalogue_contains("Berlin", "11000000")
                self.assertEqual(call.call_count, 1)


@skipUnless(connection.vendor == "mysql", "Live demo acceptance needs real MySQL")
class LiveDemoCatalogueTests(LiveServerTestCase):
    def test_complete_http_demo_with_berlin_on_both_pages(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # TransactionTestCase flushes seed migrations between tests, so restore
        # only the documented catalogue/group fixtures if another test ran first.
        for role in ("Tenant", "Landlord"):
            Group.objects.get_or_create(name=role)
        for name, code, districts in (
            ("Berlin", "11000000", ("Mitte", "Kreuzberg")),
            ("Hamburg", "02000000", ()),
            ("Hannover", "03241001", ("Mitte", "List")),
            ("Köln", "05315000", ()),
            ("Hildesheim", "03254021", ()),
            ("Bonn", "05314000", ()),
        ):
            city, _ = City.objects.get_or_create(ags=code, defaults={"name": name})
            for district in districts:
                District.objects.get_or_create(city=city, name=district)
        password = secrets.token_urlsafe(24)
        for seed, count, expected in ((2711203, 6, 77), (2711204, 26, 79)):
            with self.subTest(cities=count):
                if count == 26:
                    City.objects.bulk_create(
                        City(name=f"A synthetic {n:02}", ags=f"9900{n:04}")
                        for n in range(20)
                    )
                self.assertEqual(City.objects.count(), count)
                with patch.dict(os.environ, {"DEMO_USER_PASSWORD": password}):
                    call_command(
                        "seed_demo",
                        seed=seed,
                        landlords=2,
                        tenants=4,
                        listings=4,
                        bookings=8,
                        reviews=0,
                        events=16,
                        stdout=io.StringIO(),
                    )
                output = io.StringIO()
                with (
                    patch.object(demo_flow, "BASE_URL", self.live_server_url),
                    patch.object(demo_flow, "checks", 0),
                    redirect_stdout(output),
                ):
                    demo_flow.run(seed, password)
                    self.assertEqual(demo_flow.checks, expected)
                self.assertIn(
                    f"Demo flow verified: {expected} HTTP and content assertions",
                    output.getvalue(),
                )
                print(
                    f"Live HTTP demo: {count} municipalities, {expected}/{expected} PASS"
                )
