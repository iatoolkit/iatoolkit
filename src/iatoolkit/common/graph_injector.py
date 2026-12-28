# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import threading
from contextlib import contextmanager

from injector import ClassProvider, Injector, NoScope, ScopeDecorator


class GraphInjector(Injector):
    """An Injector that builds each class once per object graph.

    The plain Injector builds a class again for every constructor that asks for
    it, all the way down. Services share most of their dependencies, so the
    count multiplies at each level: one MCP view took 10,554 objects of some 200
    classes, and 0.2 to 0.4 seconds of CPU, on every request. A burst of tool
    calls kept the web processes busy building objects while they held database
    connections, and the other requests timed out waiting for one.

    Here the constructors of one graph share the instance. Nothing outlives the
    graph: each call from outside (a view per request, or `injector.get()`)
    starts a new one, so two requests never see the same object, except for
    singletons, as before. A singleton is built in a graph of its own, so what it
    keeps for the life of the process is not shared with a request either.
    """

    def __init__(self, *args, **kwargs):
        # Per thread, or per greenlet once gevent patched threading.
        self._graph = threading.local()
        super().__init__(*args, **kwargs)

    def get(self, interface, scope=None):
        # Same resolution the base class does, to know what it is about to build.
        binding, _ = self.binder.get_binding(interface)
        effective_scope = scope or binding.scope
        if isinstance(effective_scope, ScopeDecorator):
            effective_scope = effective_scope.scope

        if effective_scope is not NoScope:
            with self._new_graph():
                return super().get(interface, scope)

        with self._current_graph() as instances:
            if not isinstance(binding.provider, ClassProvider):
                return super().get(interface, scope)
            if interface not in instances:
                instances[interface] = super().get(interface, scope)
            return instances[interface]

    def create_object(self, cls, additional_kwargs=None):
        with self._current_graph():
            return super().create_object(cls, additional_kwargs)

    @contextmanager
    def _current_graph(self):
        """The graph being built, or a new one when nothing is."""
        instances = getattr(self._graph, "instances", None)
        if instances is not None:
            yield instances
            return
        with self._new_graph() as instances:
            yield instances

    @contextmanager
    def _new_graph(self):
        previous = getattr(self._graph, "instances", None)
        self._graph.instances = {}
        try:
            yield self._graph.instances
        finally:
            self._graph.instances = previous
