import logging

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connection, transaction
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

User = get_user_model()
logger = logging.getLogger(__name__)


class CanonicalEmailField(serializers.EmailField):
    """Run field validators on the same value that is stored."""

    def to_internal_value(self, data):
        return User.objects.normalize_email_address(super().to_internal_value(data))


def _is_duplicate_email(exc):
    if connection.vendor == "mysql" and exc.args and exc.args[0] == 1062:
        key = str(exc.args[-1]).rsplit("for key ", 1)[-1].strip("'\"`")
        return key in {"email", "accounts_user.email"}
    if connection.vendor == "sqlite":
        return str(exc) == "UNIQUE constraint failed: accounts_user.email"
    return False


class RegisterSerializer(serializers.ModelSerializer):
    # Explicit field: the single uniqueness query below uses the canonical email.
    email = CanonicalEmailField(max_length=User._meta.get_field("email").max_length)
    password = serializers.CharField(
        write_only=True, trim_whitespace=False, style={"input_type": "password"}
    )

    def validate_password(self, value):
        if not value.strip():
            raise serializers.ValidationError("Password cannot be blank.")
        return value

    class Meta:
        model = User
        fields = ["id", "email", "display_name", "password"]
        read_only_fields = ["id"]

    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError(
                "An account with this email already exists."
            )
        return value

    def validate(self, attrs):
        user = User(email=attrs["email"], display_name=attrs["display_name"])
        try:
            validate_password(attrs["password"], user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc
        return attrs

    def create(self, validated_data):
        try:
            with transaction.atomic():
                try:
                    group = Group.objects.get(name="Tenant")
                except Group.DoesNotExist as exc:
                    logger.error(
                        "Registration unavailable: required Tenant group is missing."
                    )
                    raise APIException(
                        "Registration is temporarily unavailable."
                    ) from exc
                user = User.objects.create_user(**validated_data)
                user.groups.add(group)
        except IntegrityError as exc:
            if not _is_duplicate_email(exc):
                raise
            raise serializers.ValidationError(
                {"email": "An account with this email already exists."}
            ) from exc
        return user


class LoginSerializer(TokenObtainPairSerializer):
    """Use the password exactly as supplied, consistently with Django auth."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password"].trim_whitespace = False

    def validate(self, attrs):
        attrs[self.username_field] = User.objects.normalize_email_address(
            attrs[self.username_field]
        )
        return super().validate(attrs)


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(write_only=True)
