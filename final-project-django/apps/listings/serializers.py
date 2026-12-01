from rest_framework import serializers
from rest_framework.fields import empty

from .models import City, District, Listing


class DistrictNameField(serializers.CharField):
    def to_representation(self, value):
        return value.name


class ListingActivityField(serializers.BooleanField):
    """Distinguish omitted data from explicit blank input in every parser."""

    def get_value(self, dictionary):
        # HTML select sends both boolean states explicitly. Let DRF's normal
        # default/partial handling process omission, never an explicit blank.
        return dictionary.get(self.field_name, empty)


class ListingWriteSerializer(serializers.ModelSerializer):
    """Input contract; ownership and timestamps are never client-controlled."""

    city = serializers.CharField(max_length=120)
    district = DistrictNameField(
        max_length=120, required=False, allow_blank=True, allow_null=True
    )
    is_active = ListingActivityField(
        default=True,
        initial=True,
        style={"template": "listings/activity_select.html"},
    )

    class Meta:
        model = Listing
        extra_kwargs = {"postal_code": {"trim_whitespace": False}}
        fields = (
            "title",
            "description",
            "city",
            "district",
            "postal_code",
            "street",
            "house_number",
            "unit_number",
            "housing_type",
            "rooms",
            "price_per_night",
            "is_active",
        )

    def validate(self, attrs):
        city_name = attrs.pop("city", None)
        district_provided = "district" in attrs
        district_name = attrs.pop("district", None)
        city = self.instance.city if self.instance else None
        if city_name is not None:
            city = City.objects.filter(name__iexact=city_name.strip()).first()
            if city is None:
                raise serializers.ValidationError(
                    {"city": "Unknown city; use a registered German city."}
                )
            attrs["city"] = city
        if city is None:
            raise serializers.ValidationError({"city": "This field is required."})
        if district_provided:
            if district_name is None or not district_name.strip():
                attrs["district"] = None
            else:
                district = District.objects.filter(
                    city=city, name__iexact=district_name.strip()
                ).first()
                if district is None:
                    raise serializers.ValidationError(
                        {"district": "Unknown district for this city."}
                    )
                attrs["district"] = district
        elif self.instance is not None and self.instance.city_id != city.pk:
            # Switching city must never silently preserve a district from old city.
            if self.instance.district_id is not None:
                raise serializers.ValidationError(
                    {
                        "district": "Specify a district of the new city, null or empty string."
                    }
                )
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Keep the public contract as a plain district name, not District.__str__.
        data["district"] = data.get("district") or ""
        return data


class ListingPublicSerializer(serializers.ModelSerializer):
    """Uniform public catalogue and detail; unit number is private."""

    landlord_id = serializers.IntegerField(read_only=True)
    city = serializers.CharField(source="city.name", read_only=True)
    district = DistrictNameField(read_only=True)

    class Meta:
        model = Listing
        fields = (
            "id",
            "landlord_id",
            "title",
            "description",
            "country_code",
            "city",
            "district",
            "postal_code",
            "street",
            "house_number",
            "housing_type",
            "rooms",
            "price_per_night",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["district"] = data.get("district") or ""
        return data


class ListingOwnerSerializer(ListingPublicSerializer):
    """Private detail and successful mutation response for the actual owner."""

    class Meta(ListingPublicSerializer.Meta):
        fields = (*ListingPublicSerializer.Meta.fields, "unit_number")
        read_only_fields = fields
