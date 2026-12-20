import django.core.validators
from django.db import migrations, models


def keep_current_laps(apps, schema_editor):
    """An existing simulator keeps laps like before: average = old minimum + half the old spread."""
    Simulation = apps.get_model("race", "Simulation")
    for sim in Simulation.objects.all():
        sim.lap_seconds = sim.min_lap_seconds + sim.deviation / 2
        sim.save(update_fields=["lap_seconds"])


class Migration(migrations.Migration):
    """The simulator is set with an average lap, a minimum lap and a deviation (standard deviation), in seconds."""

    dependencies = [
        ("race", "0013_race_auto_held"),
    ]

    operations = [
        migrations.AddField(
            model_name="simulation",
            name="lap_seconds",
            field=models.FloatField(default=30, validators=[django.core.validators.MinValueValidator(2)],
                                    verbose_name="average lap (s)"),
        ),
        migrations.RunPython(keep_current_laps, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="simulation",
            name="min_lap_seconds",
            field=models.FloatField(default=28, help_text="No lap is faster; at most the average.",
                                    validators=[django.core.validators.MinValueValidator(2)], verbose_name="minimum lap (s)"),
        ),
        migrations.AlterField(
            model_name="simulation",
            name="deviation",
            field=models.FloatField(default=1, help_text="How much laps vary around the average (standard deviation).",
                                    validators=[django.core.validators.MinValueValidator(0)], verbose_name="deviation (s)"),
        ),
    ]
