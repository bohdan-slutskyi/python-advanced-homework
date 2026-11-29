"""Small helpers shared by DRF viewsets."""

from rest_framework import permissions


class RequestActionMixin:
    def request_action(self):
        """SimpleMetadata clones the method but leaves action as metadata."""
        action = getattr(self, "action", None)
        if action == "metadata":
            return self.action_map.get(self.request.method.lower(), action)
        return action


class IsTenant(permissions.BasePermission):
    message = "Tenant membership is required."

    def has_permission(self, request, view):
        return bool(
            request.user.is_authenticated
            and request.user.groups.filter(name="Tenant").exists()
        )
