from packaging.version import Version


class LooseVersion:
    def __init__(self, v):
        self.vstring = str(v)
        self._v = Version(self.vstring.split("+")[0])

    def _other(self, o):
        return o._v if isinstance(o, LooseVersion) else Version(str(o))

    def __lt__(self, o): return self._v < self._other(o)
    def __le__(self, o): return self._v <= self._other(o)
    def __gt__(self, o): return self._v > self._other(o)
    def __ge__(self, o): return self._v >= self._other(o)
    def __eq__(self, o): return self._v == self._other(o)
    def __hash__(self): return hash(self._v)
    def __str__(self): return self.vstring
