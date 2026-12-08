from django.db import OperationalError, transaction
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import generics, permissions, status, viewsets
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from apps.bookings.models import Booking
from apps.statistics.services import record_listing_view, record_search
from config.api import RequestActionMixin
from config.schema import detail_error, validation_error

from .filters import ListingCatalogQuerySerializer
from .models import City, Listing
from .permissions import IsLandlord, IsListingOwner
from .serializers import (
    CityCatalogueSerializer,
    ListingOwnerSerializer,
    ListingPublicSerializer,
    ListingWriteSerializer,
)


class ListingConflict(APIException):
    status_code = 409
    default_detail = "The listing is busy; retry the request."
    default_code = "listing_conflict"


def _ensure_can_hide(listing):
    """Call only after obtaining the Listing row lock."""
    today = timezone.localdate()
    if (
        Booking.objects.filter(listing_id=listing.pk)
        .filter(
            Q(status=Booking.Status.PENDING, check_in__gt=today)
            | Q(status=Booking.Status.CONFIRMED, check_out__gt=today)
        )
        .exists()
    ):
        raise ListingConflict(
            "Resolve pending bookings and complete confirmed stays before hiding this listing."
        )


def _run_locked(operation):
    try:
        with transaction.atomic():
            return operation()
    except OperationalError as exc:
        if exc.args and exc.args[0] in (1205, 1213):
            raise ListingConflict() from exc
        raise


@extend_schema_view(
    list=extend_schema(
        parameters=[ListingCatalogQuerySerializer],
        responses={
            200: ListingPublicSerializer(many=True),
            400: validation_error("Invalid catalog parameters or filter range."),
        },
    ),
    retrieve=extend_schema(
        description="Public detail omits unit_number. Only the listing owner receives it.",
        parameters=[
            OpenApiParameter(
                "Retry-After",
                int,
                location=OpenApiParameter.HEADER,
                response=[429],
                description="Seconds until another request is allowed.",
            )
        ],
        responses={
            200: {
                "anyOf": [
                    {"$ref": "#/components/schemas/ListingPublic"},
                    {"$ref": "#/components/schemas/ListingOwner"},
                ]
            },
            429: detail_error("Anonymous listing detail rate limit exceeded."),
        },
    ),
    create=extend_schema(
        request=ListingWriteSerializer,
        responses={
            201: ListingOwnerSerializer,
            400: validation_error(
                "Invalid listing fields, including inconsistent city/AGS."
            ),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("Landlord membership is required."),
        },
    ),
    partial_update=extend_schema(
        request=ListingWriteSerializer,
        responses={
            200: ListingOwnerSerializer,
            400: validation_error(
                "Invalid listing fields, including inconsistent city/AGS."
            ),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("Landlord membership or listing ownership is required."),
            404: detail_error("Listing not found."),
            409: detail_error(
                "Active bookings prevent hiding the listing, or a lock conflict occurred."
            ),
        },
    ),
    destroy=extend_schema(
        responses={
            204: None,
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("Landlord membership or listing ownership is required."),
            404: detail_error("Listing not found."),
            409: detail_error(
                "Active bookings prevent hiding the listing, or a lock conflict occurred."
            ),
        }
    ),
)
class ListingViewSet(RequestActionMixin, viewsets.ModelViewSet):
    serializer_class = ListingPublicSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_throttles(self):
        if self.action == "retrieve" and self.request.method == "GET":
            return [AnonRateThrottle()]
        return super().get_throttles()

    def get_serializer_class(self):
        if self.request_action() in {"create", "update", "partial_update"}:
            return ListingWriteSerializer
        return ListingPublicSerializer

    def get_permissions(self):
        if self.request_action() in {"list", "retrieve"}:
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated(), IsLandlord(), IsListingOwner()]

    def get_queryset(self):
        if self.action in {"update", "partial_update", "destroy"}:
            # update/destroy own the transaction. Lock only the Listing row,
            # before object permissions and serializer validation run.
            return Listing.objects.select_for_update().filter(deleted_at__isnull=True)
        qs = Listing.objects.select_related("city", "district__city").filter(
            deleted_at__isnull=True
        )
        if self.action == "list":
            params = ListingCatalogQuerySerializer(data=self.request.query_params)
            params.is_valid(raise_exception=True)
            return params.apply(qs.filter(is_active=True))
        if self.action == "retrieve":
            if self.request.user.is_authenticated:
                return qs.filter(
                    Q(is_active=True) | Q(landlord_id=self.request.user.pk)
                )
            return qs.filter(is_active=True)
        return qs

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if request.method == "GET" and response.status_code == 200:
            record_search(request.query_params.get("search", ""), request.user)
        return response

    def retrieve(self, request, *args, **kwargs):
        listing = self.get_object()
        serializer_class = (
            ListingOwnerSerializer
            if request.user.is_authenticated and listing.landlord_id == request.user.pk
            else ListingPublicSerializer
        )
        response = Response(
            serializer_class(listing, context=self.get_serializer_context()).data
        )
        if request.method == "GET":
            record_listing_view(listing, request.user)
        return response

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        data = ListingOwnerSerializer(
            serializer.instance, context=self.get_serializer_context()
        ).data
        return Response(
            data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(data)
        )

    def perform_create(self, serializer):
        serializer.save(landlord=self.request.user)

    def update(self, request, *args, **kwargs):
        def operation():
            instance = self.get_object()
            serializer = self.get_serializer(
                instance, data=request.data, partial=kwargs.pop("partial", False)
            )
            serializer.is_valid(raise_exception=True)
            if (
                instance.is_active
                and serializer.validated_data.get("is_active") is False
            ):
                _ensure_can_hide(instance)
            if serializer.validated_data:
                self.perform_update(serializer)
            return Response(
                ListingOwnerSerializer(
                    serializer.instance, context=self.get_serializer_context()
                ).data
            )

        return _run_locked(operation)

    def destroy(self, request, *args, **kwargs):
        operation = super().destroy
        return _run_locked(lambda: operation(request, *args, **kwargs))

    def perform_destroy(self, instance):
        _ensure_can_hide(instance)
        instance.deleted_at = timezone.now()
        instance.is_active = False
        instance.save(update_fields=["deleted_at", "is_active", "updated_at"])


class CityCatalogueView(generics.ListAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = CityCatalogueSerializer
    queryset = City.objects.all()
