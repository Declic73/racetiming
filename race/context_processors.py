from .models import Simulation


def simulation(request):
    """Every page shows a banner while simulated drivers replace the decoder."""
    return {"simulation": Simulation.objects.filter(pk=1, running=True).first()}
