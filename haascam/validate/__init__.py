"""Independent safety gate over final G-code text. Must never import haascam.cam."""

from .engine import validate

__all__ = ["validate"]
