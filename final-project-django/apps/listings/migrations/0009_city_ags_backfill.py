"""Populate official codes without changing existing municipality PKs/FKs."""

from django.db import migrations, models

# Official statistical offices' municipality directory:
# https://www.statistikportal.de/de/gemeindeverzeichnis/<AGS>
CODES = {
    "Berlin": "11000000",
    "Hamburg": "02000000",
    "Hannover": "03241001",
    "Köln": "05315000",
    "Hildesheim": "03254021",
    "Bonn": "05314000",
}


def check_catalogue(apps, schema_editor):
    City = apps.get_model("listings", "City")
    names = list(
        City.objects.using(schema_editor.connection.alias).values_list(
            "name", flat=True
        )
    )
    if any(name not in CODES for name in names):
        raise RuntimeError(
            "Unknown municipality: verify its official AGS before migrating."
        )


def populate_codes(apps, schema_editor):
    City = apps.get_model("listings", "City")
    cities = City.objects.using(schema_editor.connection.alias)
    for name, code in CODES.items():
        cities.filter(name=name).update(ags=code)


class Migration(migrations.Migration):
    dependencies = [("listings", "0008_bound_text_fields")]
    operations = [
        migrations.RunPython(check_catalogue, migrations.RunPython.noop),
        migrations.AddField(
            model_name="city",
            name="ags",
            field=models.CharField(
                max_length=8, null=True, verbose_name="municipality code"
            ),
        ),
        migrations.RunPython(populate_codes, migrations.RunPython.noop),
    ]
