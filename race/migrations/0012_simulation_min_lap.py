import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    """The simulator is set with a minimum lap and a deviation in seconds (laps: minimum to minimum + deviation)."""

    dependencies = [
        ("race", "0011_event_auto_start"),
    ]

    operations = [
        migrations.RenameField(model_name="simulation", old_name="lap_seconds", new_name="min_lap_seconds"),
        migrations.AlterField(
            model_name="simulation",
            name="min_lap_seconds",
            field=models.FloatField(default=28, validators=[django.core.validators.MinValueValidator(2)],
                                    verbose_name="minimum lap (s)"),
        ),
        migrations.AlterField(
            model_name="simulation",
            name="deviation",
            field=models.FloatField(default=3, help_text="Each lap takes the minimum plus up to this many seconds.",
                                    validators=[django.core.validators.MinValueValidator(0)], verbose_name="deviation (s)"),
        ),
    ]
