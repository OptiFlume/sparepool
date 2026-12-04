"""Read how busy this machine is right now (see hosts/ for how each system does it).

What the numbers *mean* (how much is spare, when to give it back) is decided
in policy.py, not here.
"""
from .hosts import need


def machine():
    return need().machine()


def Meter():
    return need().Meter()
