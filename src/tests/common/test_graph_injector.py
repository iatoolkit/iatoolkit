import threading

import pytest
from injector import CircularDependency, Injector, inject, singleton

from iatoolkit.common.graph_injector import GraphInjector


class Leaf:
    built = 0

    def __init__(self):
        type(self).built += 1


class Left:
    @inject
    def __init__(self, leaf: Leaf):
        self.leaf = leaf


class Right:
    @inject
    def __init__(self, leaf: Leaf, left: Left):
        self.leaf = leaf
        self.left = left


class Root:
    @inject
    def __init__(self, left: Left, right: Right, leaf: Leaf):
        self.left = left
        self.right = right
        self.leaf = leaf


@singleton
class Shared:
    @inject
    def __init__(self, leaf: Leaf):
        self.leaf = leaf


class UsesShared:
    @inject
    def __init__(self, leaf: Leaf, shared: Shared):
        self.leaf = leaf
        self.shared = shared


@pytest.fixture(autouse=True)
def reset():
    Leaf.built = 0


def test_plain_injector_builds_a_class_once_per_constructor():
    """What GraphInjector is for: the count grows with every level of the graph."""
    Injector().get(Root)
    assert Leaf.built == 4


@pytest.mark.parametrize("build", [
    lambda injector: injector.get(Root),
    lambda injector: injector.create_object(Root),  # how Flask-Injector builds a view
])
def test_one_graph_builds_each_class_once(build):
    root = build(GraphInjector())

    assert Leaf.built == 1
    assert root.leaf is root.left.leaf is root.right.leaf
    assert root.left is root.right.left


def test_two_graphs_share_nothing():
    injector = GraphInjector()
    first, second = injector.create_object(Root), injector.create_object(Root)

    assert first.leaf is not second.leaf
    assert injector.get(Leaf) is not injector.get(Leaf)


def test_a_singleton_is_the_same_everywhere_and_keeps_its_own_dependencies():
    injector = GraphInjector()
    first, second = injector.get(UsesShared), injector.get(UsesShared)

    assert first.shared is second.shared
    assert first.shared.leaf not in (first.leaf, second.leaf)


def test_a_binding_to_a_callable_runs_every_time_as_before():
    injector = GraphInjector()
    injector.binder.bind(Leaf, to=lambda: Leaf())
    root = injector.get(Root)

    assert root.leaf is not root.left.leaf


def test_a_failed_graph_leaves_nothing_behind():
    class Broken:
        @inject
        def __init__(self, leaf: Leaf):
            raise ValueError("no")

    injector = GraphInjector()
    with pytest.raises(ValueError):
        injector.get(Broken)

    assert injector._graph.instances is None
    assert injector.get(Root).leaf is not None


def test_circular_dependencies_are_still_reported():
    class A:
        pass

    class B:
        @inject
        def __init__(self, a: A):
            pass

    class C(A):
        @inject
        def __init__(self, b: B):
            pass

    injector = GraphInjector()
    injector.binder.bind(A, to=C)
    with pytest.raises(CircularDependency):
        injector.get(A)


def test_threads_do_not_share_a_graph_being_built():
    injector = GraphInjector()
    seen = []

    class Slow:
        @inject
        def __init__(self, leaf: Leaf):
            thread = threading.Thread(target=lambda: seen.append(getattr(injector._graph, "instances", None)))
            thread.start()
            thread.join()

    injector.get(Slow)
    assert seen == [None]
