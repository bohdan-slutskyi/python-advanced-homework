"""Object permission for the review edit action and browsable API."""

from rest_framework.permissions import BasePermission


class IsReviewAuthor(BasePermission):
    def has_object_permission(self, request, view, obj):
        return obj.booking.tenant_id == request.user.pk
