"""Composition of the catalogue with the live, verified portal invocation."""
import content_factory_catalog_invocation as invocation
from content_factory_catalog_atomic import AtomicCatalog


class Reader:
    def __init__(self, atomic):
        self.atomic = atomic

    def read(self, provider, _key):
        # AtomicCatalog independently reads and checks the current key version.
        return self.atomic.read(provider)

    def attempt(self, provider):
        return self.atomic.attempt(provider)


def configure(vault):
    epoch = invocation.current()
    if epoch is None:
        return None
    atomic = AtomicCatalog(vault, epoch, invocation.is_current)
    return atomic, Reader(atomic)
