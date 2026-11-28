"""topopath -- protected path planning over a virtual topology.

The public surface is intentionally small:

``Topology``
    Routers, directed virtual links, and the physical cables they ride on.
``Request`` / ``Restriction``
    A protected demand and the maintenance exclusions applied to it.
``Planner``
    Plans and re-plans demands atomically, holding capacity reservations.
``RoutingFailure``
    Structured explanation of which constraint group blocked a request.
"""

from .engine import BatchReport, Path, Plan, Planner
from .errors import FailureKind, RoutingFailure
from .model import Cable, Link, Request, Restriction, Topology
from .resources import Overlap, ReservationBook, overlap_between, path_resources

__all__ = [
    "BatchReport",
    "Cable",
    "FailureKind",
    "Link",
    "Overlap",
    "Path",
    "Plan",
    "Planner",
    "Request",
    "ReservationBook",
    "Restriction",
    "RoutingFailure",
    "Topology",
    "overlap_between",
    "path_resources",
]

__version__ = "0.1.0"
