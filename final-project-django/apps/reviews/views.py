"""Review write endpoints and listing-scoped public/historical review reads."""

from django.core.paginator import InvalidPage
from django.db.models import Avg, Count, F, Q, Value, Window
from django.db.models.functions import Mod, RowNumber
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, mixins, permissions, status, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from apps.listings.models import Listing
from config.api import IsTenant, RequestActionMixin
from config.schema import detail_error, validation_error

from .models import Review
from .permissions import IsReviewAuthor
from .serializers import (
    ReviewCreateSerializer,
    ReviewPublicSerializer,
    ReviewReadSerializer,
    ReviewUpdateSerializer,
)
from .services import create_review, update_review


def visible_listings(user):
    public = Q(is_active=True, deleted_at__isnull=True)
    if user.is_authenticated:
        public |= Q(landlord_id=user.pk) | Q(bookings__tenant_id=user.pk)
    return Listing.objects.filter(public).distinct()


class ReviewViewSet(
    RequestActionMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = ReviewReadSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_serializer_class(self):
        action = self.request_action()
        if action == "retrieve":
            return ReviewPublicSerializer
        if action == "create":
            return ReviewCreateSerializer
        if action == "partial_update":
            return ReviewUpdateSerializer
        return ReviewReadSerializer

    def get_permissions(self):
        action = self.request_action()
        if action == "retrieve":
            return [permissions.AllowAny()]
        if action == "create":
            return [permissions.IsAuthenticated(), IsTenant()]
        if action == "partial_update":
            # BrowsableAPIRenderer also calls object permissions for PATCH.
            # The owner-filtered queryset and service retain the HTTP 404 contract.
            return [permissions.IsAuthenticated(), IsReviewAuthor()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        qs = Review.objects.select_related("booking")
        if self.action == "retrieve":
            return qs.filter(
                booking__listing_id__in=visible_listings(self.request.user).values("pk")
            )
        if self.action == "partial_update":
            return qs.filter(booking__tenant_id=self.request.user.pk)
        return qs.none()

    @extend_schema(
        request=ReviewCreateSerializer,
        responses={
            201: ReviewReadSerializer,
            400: validation_error("Invalid review fields or stay/review deadline."),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("Tenant membership is required."),
            404: detail_error("Booking not found."),
            409: detail_error(
                "The booking already has a review, or a lock conflict occurred."
            ),
        },
        description=(
            "Create one review for your confirmed stay from the checkout day through "
            "30 calendar days after checkout (Europe/Berlin), inclusive. "
            "An expired deadline returns HTTP 400; existing reviews remain editable."
        ),
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        review = create_review(actor=request.user, **serializer.validated_data)
        return Response(
            ReviewReadSerializer(review).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(
        request=ReviewUpdateSerializer,
        responses={
            200: ReviewReadSerializer,
            400: validation_error("Invalid review fields or stay."),
            401: detail_error("Authentication credentials missing or invalid."),
            404: detail_error("Review not found or not authored by the user."),
            409: detail_error("Review lock conflict."),
        },
    )
    def partial_update(self, request, *args, **kwargs):
        review = self.get_object()
        serializer = self.get_serializer(review, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = update_review(
            actor=request.user, review_id=review.pk, changes=serializer.validated_data
        )
        return Response(ReviewReadSerializer(updated).data)


class ListingReviewsPagination(PageNumberPagination):
    """Read the page and its aggregates from one SQL statement."""

    def paginate_queryset(self, queryset, request, view=None):
        self.request = request
        page_size = self.get_page_size(request)
        if not page_size:
            return None

        # No COUNT query before fetching the page: under READ COMMITTED,
        # separate SELECT statements can observe different committed versions.
        snapshot = queryset.annotate(
            snapshot_count=Window(Count("pk")),
            snapshot_average=Window(Avg("rating")),
        )
        requested = request.query_params.get(self.page_query_param) or 1
        rows = []
        if requested in self.last_page_strings:
            # Number rows in the same deterministic order as the queryset.
            # The last page begins after the largest full-page boundary
            # strictly below the total count.
            last_boundary = F("snapshot_count") - Value(1)
            rows = list(
                snapshot.annotate(
                    snapshot_row=Window(
                        RowNumber(),
                        order_by=[F("created_at").desc(), F("pk").desc()],
                    ),
                ).filter(
                    snapshot_row__gt=last_boundary
                    - Mod(last_boundary, Value(page_size))
                )
            )
        else:
            try:
                number = int(requested)
            except TypeError, ValueError:
                number = 0
            # Avoid generating an out-of-range database OFFSET for maliciously
            # large page numbers. Such pages are invalid in the normal paginator.
            if 0 < number <= (2**63 - 1) // page_size:
                offset = (number - 1) * page_size
                rows = list(snapshot[offset : offset + page_size])

        total = rows[0].snapshot_count if rows else 0
        self.average_rating = rows[0].snapshot_average if rows else None
        # A range supplies the already known count without another SQL query
        # or allocating a list of all review objects. Preserve DRF's links,
        # invalid-page handling, and browsable API page controls.
        paginator = self.django_paginator_class(range(total), page_size)
        page_number = self.get_page_number(request, paginator)
        try:
            self.page = paginator.page(page_number)
        except InvalidPage as exc:
            raise NotFound(
                self.invalid_page_message.format(
                    page_number=page_number, message=str(exc)
                )
            ) from exc
        self.page.object_list = rows
        if paginator.num_pages > 1 and self.template is not None:
            self.display_page_controls = True
        return rows

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        response.data["review_count"] = response.data["count"]
        response.data["average_rating"] = self.average_rating
        return response

    def get_paginated_response_schema(self, schema):
        result = super().get_paginated_response_schema(schema)
        result["properties"].update(
            average_rating={"type": "number", "nullable": True},
            review_count={"type": "integer", "minimum": 0},
        )
        result["required"] = ["count", "results", "average_rating", "review_count"]
        return result


class ListingReviewsView(generics.ListAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = ReviewPublicSerializer
    pagination_class = ListingReviewsPagination

    def get_listing(self):
        if not hasattr(self, "_listing"):
            self._listing = get_object_or_404(
                visible_listings(self.request.user), pk=self.kwargs["pk"]
            )
        return self._listing

    def get_queryset(self):
        return Review.objects.filter(
            booking__listing_id=self.get_listing().pk
        ).order_by("-created_at", "-pk")

    @extend_schema(responses=ReviewPublicSerializer(many=True))
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
