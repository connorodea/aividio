"""Pure-Python planar two-link arm model for the math-explainer template (VS-15-005).

Every number a math-explainer scene shows is computed here and written to values.json by
``math_explainer.py``. Angles are radians internally; scene inputs are degrees.
The JavaScript twin in ``math_model.mjs`` is cross-checked against this module by the tests.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

Matrix2 = tuple[tuple[float, float], tuple[float, float]]


class UnreachableError(ValueError):
    """The target point lies outside the arm's annulus of reach."""


@dataclass(frozen=True)
class Point:
    x: float
    y: float


@dataclass(frozen=True)
class TwoLinkArm:
    """Shoulder at the origin, link 1 of length ``l1``, link 2 of length ``l2``.

    ``theta1`` is the shoulder angle from the +x axis; ``theta2`` is the elbow angle relative to link 1.
    """

    l1: float
    l2: float

    def __post_init__(self) -> None:
        for name, value in (("l1", self.l1), ("l2", self.l2)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite positive length")

    def elbow(self, theta1: float) -> Point:
        return Point(self.l1 * math.cos(theta1), self.l1 * math.sin(theta1))

    def forward(self, theta1: float, theta2: float) -> Point:
        """End-effector position for shoulder angle ``theta1`` and elbow angle ``theta2`` (radians)."""
        total = theta1 + theta2
        return Point(
            self.l1 * math.cos(theta1) + self.l2 * math.cos(total),
            self.l1 * math.sin(theta1) + self.l2 * math.sin(total),
        )

    def jacobian(self, theta1: float, theta2: float) -> Matrix2:
        """d(x, y)/d(theta1, theta2), rows are x and y, columns are the two joints."""
        total = theta1 + theta2
        s1, c1 = math.sin(theta1), math.cos(theta1)
        s12, c12 = math.sin(total), math.cos(total)
        return (
            (-self.l1 * s1 - self.l2 * s12, -self.l2 * s12),
            (self.l1 * c1 + self.l2 * c12, self.l2 * c12),
        )

    def determinant(self, theta1: float, theta2: float) -> float:
        """Determinant of the Jacobian, computed from its entries (the closed form is in ``closed_form_det``)."""
        ((a, b), (c, d)) = self.jacobian(theta1, theta2)
        return a * d - b * c

    def closed_form_det(self, theta2: float) -> float:
        """det J = l1 * l2 * sin(theta2): independent of theta1, zero exactly at the singular elbow angles."""
        return self.l1 * self.l2 * math.sin(theta2)

    def inverse(self, x: float, y: float, elbow: str = "up") -> tuple[float, float]:
        """Joint angles (theta1, theta2) that reach (x, y).

        ``elbow`` selects the branch: 'up' (theta2 > 0) or 'down' (theta2 < 0).
        """
        if elbow not in ("up", "down"):
            raise ValueError("elbow must be 'up' or 'down'")
        radius_sq = x * x + y * y
        cos2 = (radius_sq - self.l1 * self.l1 - self.l2 * self.l2) / (2 * self.l1 * self.l2)
        if cos2 < -1 - 1e-12 or cos2 > 1 + 1e-12:
            raise UnreachableError("target is outside the arm's reach")
        cos2 = max(-1.0, min(1.0, cos2))
        theta2 = math.acos(cos2)
        if elbow == "down":
            theta2 = -theta2
        theta1 = math.atan2(y, x) - math.atan2(self.l2 * math.sin(theta2), self.l1 + self.l2 * math.cos(theta2))
        return _wrap(theta1), theta2

    def is_singular(self, theta2: float, tolerance: float = 1e-9) -> bool:
        """True when the Jacobian loses rank: the elbow is fully straight (0) or fully folded (pi)."""
        return abs(self.l1 * self.l2 * math.sin(theta2)) <= tolerance

    def singular_elbows(self) -> tuple[float, float]:
        """The two elbow angles (radians) at which the Jacobian is singular, in [0, 2*pi)."""
        return 0.0, math.pi

    def reach(self) -> tuple[float, float]:
        """(inner, outer) radius of the reachable annulus."""
        return abs(self.l1 - self.l2), self.l1 + self.l2


def _wrap(angle: float) -> float:
    """Map to (-pi, pi]."""
    wrapped = math.remainder(angle, 2 * math.pi)
    return math.pi if wrapped == -math.pi else wrapped


def deg(radians: float) -> float:
    return math.degrees(radians)


def rad(degrees: float) -> float:
    return math.radians(degrees)


def smoothstep(s: float) -> float:
    """Ease-in-out on [0, 1] with zero slope at both ends, so keyframe transitions have no velocity jumps."""
    s = min(1.0, max(0.0, s))
    return s * s * (3 - 2 * s)
