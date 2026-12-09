"""Built-in providers, one file each. A stub raises ProviderError(kind="unsupported") for every op
but already declares its Capabilities, so routing and `allbox providers` work before it is built."""

from __future__ import annotations

from ..contract import Capabilities, Provider, ProviderError


class StubProvider(Provider):
    """Base for providers not built yet: capabilities only."""

    stub = True
    CAPS: Capabilities

    def capabilities(self) -> Capabilities:
        return self.CAPS

    def call(self, op, req, on_output=None):
        if op == "capabilities":
            return self.capabilities().to_json()
        raise ProviderError(f"{self.name}: not implemented yet (op {op})", "unsupported")
