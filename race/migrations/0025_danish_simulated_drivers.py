"""Simulated drivers made with the names of off-road stars get the made-up Danish name of their place (S1, S2 …), with
its brand and the Danish flag. Drivers renamed by hand keep their name."""

from django.db import migrations

OLD = [
    "Marcus Kaerup", "Ryan Maifield", "Spencer Rivkin", "Ty Tessmann", "Dustin Evans", "Jared Tebo", "Robert Batlle",
    "Ryan Cavalieri", "Lee Martin", "Elliott Boots", "Naoto Matsukura", "Neil Cragg", "Joern Neumann", "Davide Ongaro",
    "Ryan Lutz", "Adam Drake", "Darren Bloomfield", "Renaud Savoya", "Yannic Prümper", "Dominic Greiner",
]
NEW = [
    ("Mads Kjærgaard", "associated"), ("Freja Holm", "tekno"), ("Tobias Bech", "associated"), ("Ida Mortensen", "xray"),
    ("Kasper Lund", "associated"), ("Sofie Dalgaard", "tekno"), ("Jonas Vestergaard", "sworkz"), ("Emma Thygesen", "mayako"),
    ("Mikkel Overgaard", "schumacher"), ("Laura Bisgaard", "sworkz"), ("Anders Kirkegaard", "infinity"),
    ("Mathilde Juhl", "associated"), ("Frederik Brix", "sworkz"), ("Clara Skov", "associated"), ("Nikolaj Hvid", "tamiya"),
    ("Signe Damgaard", "losi"), ("Christoffer Lykke", "tlr"), ("Maja Søndergaard", "kyosho"), ("Oliver Krogh", ""),
    ("Asta Bundgaard", "serpent"),
]


def rename(apps, schema_editor):
    Competitor = apps.get_model("race", "Competitor")
    for driver in Competitor.objects.filter(simulated=True, name__in=OLD):
        n = OLD.index(driver.name)
        driver.name, driver.brand = NEW[n]
        driver.country = "dk"
        driver.save(update_fields=["name", "brand", "country"])


class Migration(migrations.Migration):
    dependencies = [("race", "0024_event_monitor_screen")]
    operations = [migrations.RunPython(rename, migrations.RunPython.noop)]
