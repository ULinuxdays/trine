from dataclasses import dataclass


@dataclass(frozen=True)
class Usage:
    fresh: int = 0
    cached: int = 0
    output: int = 0
    estimated: bool = False

    def counted(self) -> int:
        return self.fresh + self.output

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(self.fresh + other.fresh, self.cached + other.cached,
                     self.output + other.output, self.estimated or other.estimated)

    def minus(self, other: "Usage") -> "Usage":
        return Usage(max(0, self.fresh - other.fresh),
                     max(0, self.cached - other.cached),
                     max(0, self.output - other.output),
                     self.estimated or other.estimated)

    def at_least(self, other: "Usage") -> "Usage":
        """Each figure the larger of the two: a later report never lowers an earlier one."""
        return Usage(max(self.fresh, other.fresh), max(self.cached, other.cached),
                     max(self.output, other.output), self.estimated or other.estimated)

    def to_dict(self) -> dict:
        return {"fresh": self.fresh, "cached": self.cached,
                "output": self.output, "estimated": self.estimated}

    @staticmethod
    def from_dict(d: "dict | None") -> "Usage":
        if not d:
            return Usage()
        return Usage(int(d.get("fresh", 0)), int(d.get("cached", 0)),
                     int(d.get("output", 0)), bool(d.get("estimated", False)))
