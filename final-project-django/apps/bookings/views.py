"""Read-only booking resources with explicit transactional state-change actions."""

from django.db.models import Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from apps.listings.permissions import IsLandlord
from config.api import IsTenant, RequestActionMixin
from config.schema import detail_error, validation_error

from .choices import BookingRole, BookingScope
from .models import Booking
from .serializers import (
    BookingCreateSerializer,
    BookingQuerySerializer,
    BookingReadSerializer,
)
from .services import cancel_booking, confirm_booking, create_booking, reject_booking


class BookingViewSet(
    RequestActionMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = BookingReadSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_serializer_class(self):
        action = self.request_action()
        if action == "create":
            return BookingCreateSerializer
        if action in {"confirm", "reject", "cancel"}:
            return serializers.Serializer
        return BookingReadSerializer

    def get_permissions(self):
        required = [permissions.IsAuthenticated()]
        action = self.request_action()
        if action in {"create", "cancel"}:
            required.append(IsTenant())
        if action in {"confirm", "reject"}:
            required.append(IsLandlord())
        return required

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return Booking.objects.none()
        qs = Booking.objects.all()
        if self.action != "list":
            return qs.filter(Q(tenant_id=user.pk) | Q(listing__landlord_id=user.pk))

        params = BookingQuerySerializer(data=self.request.query_params)
        params.is_valid(raise_exception=True)
        filters = params.validated_data
        if filters["role"] == BookingRole.LANDLORD:
            if not user.groups.filter(name="Landlord").exists():
                raise PermissionDenied("Landlord membership is required.")
            qs = qs.filter(listing__landlord_id=user.pk)
        else:
            qs = qs.filter(tenant_id=user.pk)

        today = timezone.localdate()
        if filters.get("scope") == BookingScope.ACTIVE:
            qs = qs.filter(
                Q(status=Booking.Status.PENDING, check_in__gt=today)
                | Q(status=Booking.Status.CONFIRMED, check_out__gt=today)
            )
        elif filters.get("scope") == BookingScope.COMPLETED:
            qs = qs.filter(status=Booking.Status.CONFIRMED, check_out__lte=today)
        elif filters.get("scope") == BookingScope.HISTORY:
            qs = qs.filter(
                Q(status__in=(Booking.Status.CANCELLED, Booking.Status.REJECTED))
                | Q(status=Booking.Status.PENDING, check_in__lte=today)
            )
        if "status" in filters:
            qs = qs.filter(status=filters["status"])
        return qs

    @extend_schema(
        parameters=[BookingQuerySerializer],
        description="Omitted or empty query parameters use the existing default/absence semantics.",
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        request=BookingCreateSerializer,
        responses={
            201: BookingReadSerializer,
            400: validation_error("Invalid booking fields or dates."),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error(
                "Tenant membership is required; own listings cannot be booked."
            ),
            404: detail_error("Listing not found."),
            409: detail_error(
                "Listing is inactive, dates overlap, or a lock conflict occurred."
            ),
        },
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = create_booking(tenant=request.user, **serializer.validated_data)
        return Response(
            BookingReadSerializer(booking).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(
        request=None,
        responses={
            200: BookingReadSerializer,
            400: validation_error("Booking model validation failed."),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("The actor lacks the required role or permission."),
            404: detail_error("Booking not found."),
            409: detail_error(
                "Invalid booking state, unavailable listing, past check-in, overlapping dates or lock conflict."
            ),
        },
    )
    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        booking = confirm_booking(booking_id=self.get_object().pk, actor=request.user)
        return Response(BookingReadSerializer(booking).data)

    @extend_schema(
        request=None,
        responses={
            200: BookingReadSerializer,
            400: validation_error("Booking model validation failed."),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("The actor lacks the required role or permission."),
            404: detail_error("Booking not found."),
            409: detail_error("Invalid booking state or lock conflict."),
        },
    )
    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        booking = reject_booking(booking_id=self.get_object().pk, actor=request.user)
        return Response(BookingReadSerializer(booking).data)

    @extend_schema(
        request=None,
        responses={
            200: BookingReadSerializer,
            400: validation_error("Booking model validation failed."),
            401: detail_error("Authentication credentials missing or invalid."),
            403: detail_error("The actor lacks the required role or permission."),
            404: detail_error("Booking not found."),
            409: detail_error(
                "Invalid booking state, cancellation deadline passed or lock conflict."
            ),
        },
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        booking = cancel_booking(booking_id=self.get_object().pk, actor=request.user)
        return Response(BookingReadSerializer(booking).data)
