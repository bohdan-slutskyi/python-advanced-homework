"""MySQL concurrency for review writes and consistent paginated reads."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.bookings.models import Booking
from apps.listings.models import City, Listing
from apps.reviews.models import Review
from apps.reviews.services import ReviewConflict, create_review, update_review

User = get_user_model()


@skipUnless(connection.vendor == "mysql", "Concurrency acceptance needs MySQL")
class ReviewConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="race-review-owner@example.com",
            display_name="Owner",
            password="Test12345!safe",
        )
        self.tenant = User.objects.create_user(
            email="race-review-tenant@example.com",
            display_name="Tenant",
            password="Test12345!safe",
        )
        tenant_group, _ = Group.objects.get_or_create(name="Tenant")
        self.tenant.groups.add(tenant_group)
        listing = Listing.objects.create(
            landlord=self.owner,
            title="One reviewed stay",
            description="Concurrent reviews",
            city=City.objects.get_or_create(
                ags="03254021", defaults={"name": "Hildesheim"}
            )[0],
            postal_code="31134",
            street="Street",
            house_number="8",
            housing_type="STUDIO",
            rooms=1,
            price_per_night="60.00",
        )
        today = timezone.localdate()
        self.booking = Booking.objects.create(
            listing=listing,
            tenant=self.tenant,
            check_in=today - timedelta(days=3),
            check_out=today - timedelta(days=1),
            status=Booking.Status.CONFIRMED,
        )

    def test_two_concurrent_reviews_only_one_is_saved(self):
        gate = Barrier(2)

        def create_in_thread(rating):
            try:
                connection.ensure_connection()
                mysql_thread_id = connection.connection.thread_id()
                gate.wait(timeout=10)
                try:
                    create_review(
                        actor=self.tenant,
                        booking_id=self.booking.pk,
                        rating=rating,
                        comment=f"Rating {rating}",
                    )
                    return mysql_thread_id, "created"
                except ReviewConflict:
                    return mysql_thread_id, "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(create_in_thread, 3),
                pool.submit(create_in_thread, 5),
            ]
            outcomes = [future.result(timeout=20) for future in futures]

        self.assertNotEqual(outcomes[0][0], outcomes[1][0])
        self.assertCountEqual(
            [status for _, status in outcomes], ["created", "conflict"]
        )
        self.assertEqual(Review.objects.filter(booking=self.booking).count(), 1)

    def read_during_committed_write(self, mutation, *, page="1"):
        connection.ensure_connection()
        reader_id = connection.connection.thread_id()
        writer_ids = []

        def write_in_thread():
            try:
                connection.ensure_connection()
                writer_id = connection.connection.thread_id()
                mutation()
                return writer_id
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:

            def publish_after_page(execute, sql, params, many, context):
                result = execute(sql, params, many, context)
                upper = sql.upper()
                if (
                    not writer_ids
                    and upper.lstrip().startswith("SELECT")
                    and Review._meta.db_table.upper() in upper
                    and ("LIMIT" in upper or "ROW_NUMBER" in upper)
                ):
                    # The SELECT has executed on the reader's connection;
                    # now commit a real write on a different connection
                    # before the HTTP response is assembled.
                    writer_ids.append(pool.submit(write_in_thread).result(timeout=15))
                return result

            with connection.execute_wrapper(publish_after_page):
                response = APIClient().get(
                    f"/api/listings/{self.booking.listing_id}/reviews/", {"page": page}
                )
        self.assertEqual(len(writer_ids), 1)
        self.assertNotEqual(writer_ids[0], reader_id)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_page_and_aggregates_remain_consistent_during_review_publication(self):
        first = create_review(
            actor=self.tenant, booking_id=self.booking.pk, rating=5, comment="First"
        )
        second = Booking.objects.create(
            listing_id=self.booking.listing_id,
            tenant=self.tenant,
            check_in=self.booking.check_in - timedelta(days=5),
            check_out=self.booking.check_out - timedelta(days=5),
            status=Booking.Status.CONFIRMED,
        )

        def publish():
            create_review(
                actor=self.tenant, booking_id=second.pk, rating=1, comment="Second"
            )

        data = self.read_during_committed_write(publish)
        self.assertEqual(
            (data["count"], data["review_count"], data["average_rating"]), (1, 1, 5.0)
        )
        self.assertEqual([row["id"] for row in data["results"]], [first.pk])
        fresh = (
            APIClient().get(f"/api/listings/{self.booking.listing_id}/reviews/").data
        )
        self.assertEqual(
            (fresh["count"], fresh["review_count"], fresh["average_rating"]),
            (2, 2, 3.0),
        )
        self.assertEqual([row["rating"] for row in fresh["results"]], [1, 5])

    def test_last_page_and_average_remain_consistent_during_rating_update(self):
        first = create_review(
            actor=self.tenant, booking_id=self.booking.pk, rating=5, comment="First"
        )

        def edit_rating():
            update_review(actor=self.tenant, review_id=first.pk, changes={"rating": 1})

        data = self.read_during_committed_write(edit_rating, page="last")
        self.assertEqual(
            (data["count"], data["review_count"], data["average_rating"]), (1, 1, 5.0)
        )
        self.assertEqual([row["rating"] for row in data["results"]], [5])
        fresh = (
            APIClient()
            .get(f"/api/listings/{self.booking.listing_id}/reviews/", {"page": "last"})
            .data
        )
        self.assertEqual(
            (fresh["count"], fresh["review_count"], fresh["average_rating"]),
            (1, 1, 1.0),
        )
        self.assertEqual([row["rating"] for row in fresh["results"]], [1])
