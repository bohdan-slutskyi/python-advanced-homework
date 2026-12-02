"""Upgrade a disposable MySQL test database from the pre-Project 7 schema."""

from datetime import timedelta
from unittest import skipUnless

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


@skipUnless(connection.vendor == "mysql", "Schema upgrade acceptance needs MySQL")
class Project7MigrationTests(TransactionTestCase):
    def test_existing_rows_keep_keys_and_oversized_data_blocks_upgrade(self):
        old = [
            ("listings", "0007_limit_rooms"),
            ("reviews", "0002_localize_model_metadata"),
        ]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(old)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        apps = executor.loader.project_state(old).apps
        City = apps.get_model("listings", "City")
        District = apps.get_model("listings", "District")
        Listing = apps.get_model("listings", "Listing")
        Booking = apps.get_model("bookings", "Booking")
        Review = apps.get_model("reviews", "Review")
        User = apps.get_model("accounts", "User")
        city = City.objects.get_or_create(name="Hamburg")[0]
        district = District.objects.get_or_create(city=city, name="Test district")[0]
        owner = User.objects.create(
            email="p7-migration-owner@example.invalid", display_name="Owner"
        )
        tenant = User.objects.create(
            email="p7-migration-tenant@example.invalid", display_name="Tenant"
        )
        listing = Listing.objects.create(
            landlord_id=owner.pk,
            title="Historical listing",
            description="x" * 5001,
            city_id=city.pk,
            district_id=district.pk,
            legacy_city="Original city",
            legacy_district="Original district",
            postal_code="20095",
            street="Street",
            house_number="1",
            housing_type="STUDIO",
            rooms=1,
            price_per_night="50.00",
        )
        today = timezone.localdate()
        booking = Booking.objects.create(
            listing_id=listing.pk,
            tenant_id=tenant.pk,
            status="CONFIRMED",
            check_in=today - timedelta(days=3),
            check_out=today,
        )
        review = Review.objects.create(
            booking_id=booking.pk, rating=5, comment="x" * 2001
        )
        # Guards run before DDL and refuse to truncate any existing content.
        try:
            with self.assertRaisesRegex(RuntimeError, "description exceeds"):
                MigrationExecutor(connection).migrate(
                    [("listings", "0008_bound_text_fields")]
                )
            self.assertEqual(Listing.objects.get(pk=listing.pk).description, "x" * 5001)
            Listing.objects.filter(pk=listing.pk).update(
                description="Historical description"
            )
            with self.assertRaisesRegex(RuntimeError, "comment exceeds"):
                MigrationExecutor(connection).migrate(
                    [("reviews", "0003_bound_text_fields")]
                )
            self.assertEqual(Review.objects.get(pk=review.pk).comment, "x" * 2001)
            Review.objects.filter(pk=review.pk).update(comment="Historical comment")
            unknown = City.objects.create(name="Unverified municipality")
            with self.assertRaisesRegex(RuntimeError, "Unknown municipality"):
                MigrationExecutor(connection).migrate(
                    [("listings", "0009_city_ags_backfill")]
                )
            # This row exists only in this test's temporary database.
            unknown.delete()
            executor = MigrationExecutor(connection)
            executor.migrate(latest)
            new = executor.loader.project_state(latest).apps
            upgraded = new.get_model("listings", "Listing").objects.get(pk=listing.pk)
            self.assertEqual(
                (upgraded.city_id, upgraded.district_id), (city.pk, district.pk)
            )
            self.assertEqual(
                (upgraded.legacy_city, upgraded.legacy_district),
                ("Original city", "Original district"),
            )
            self.assertEqual(upgraded.description, "Historical description")
            self.assertEqual(
                new.get_model("listings", "City").objects.get(pk=city.pk).ags,
                "02000000",
            )
            self.assertEqual(
                new.get_model("bookings", "Booking")
                .objects.get(pk=booking.pk)
                .listing_id,
                listing.pk,
            )
            upgraded_review = new.get_model("reviews", "Review").objects.get(
                pk=review.pk
            )
            self.assertEqual(
                (upgraded_review.booking_id, upgraded_review.comment),
                (booking.pk, "Historical comment"),
            )
        finally:
            # Always restore acceptable values if an earlier assertion fails.
            Listing.objects.filter(pk=listing.pk).update(
                description="Historical description"
            )
            Review.objects.filter(pk=review.pk).update(comment="Historical comment")
            City.objects.filter(name="Unverified municipality").delete()
            MigrationExecutor(connection).migrate(latest)
