"""Make the municipality code authoritative, allowing same-named municipalities."""

import django.core.validators
from django.db import migrations, models
from django.db.models import Q


def check_codes(apps, schema_editor):
    City = apps.get_model("listings", "City")
    codes = list(
        City.objects.using(schema_editor.connection.alias).values_list("ags", flat=True)
    )
    if any(
        code is None or len(code) != 8 or not code.isascii() or not code.isdigit()
        for code in codes
    ):
        raise RuntimeError("Incomplete or invalid official municipality codes.")
    if len(codes) != len(set(codes)):
        raise RuntimeError("Duplicate municipality code.")


class Migration(migrations.Migration):
    dependencies = [("listings", "0009_city_ags_backfill")]
    operations = [
        migrations.RunPython(check_codes, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="city",
            name="ags",
            field=models.CharField(
                max_length=8,
                unique=True,
                verbose_name="municipality code",
                validators=[
                    django.core.validators.RegexValidator(
                        r"\A[0-9]{8}\Z", "AGS must contain eight ASCII digits."
                    )
                ],
            ),
        ),
        migrations.AddConstraint(
            model_name="city",
            constraint=models.CheckConstraint(
                condition=Q(ags__regex=r"^[0-9]{8}$") & ~Q(ags__regex=r"[^0-9]"),
                name="city_ags_ascii_digits",
            ),
        ),
        migrations.AlterField(
            model_name="city",
            name="name",
            field=models.CharField(max_length=120, db_index=True, verbose_name="name"),
        ),
        migrations.AlterModelOptions(
            name="city",
            options={
                "ordering": ["name", "ags"],
                "verbose_name": "city",
                "verbose_name_plural": "cities",
            },
        ),
    ]
