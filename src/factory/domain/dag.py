from collections.abc import Mapping, Sequence
from graphlib import CycleError, TopologicalSorter

from factory.domain.errors import InvalidDocumentError


def longest_path_lengths(dependencies: Mapping[str, Sequence[str]]) -> dict[str, int]:
    """Validate the graph and return, per node, the length of the longest chain it starts.

    `dependencies` maps each node to the nodes it depends on. The result is used as the
    scheduling priority, so critical-path work is claimed first.
    """
    for node, deps in dependencies.items():
        unknown = sorted(set(deps) - dependencies.keys())
        if unknown:
            raise InvalidDocumentError(f"task {node} depends on unknown tasks {unknown}")
    try:
        order = list(TopologicalSorter(dependencies).static_order())
    except CycleError as exc:
        raise InvalidDocumentError(f"dependency cycle: {' -> '.join(exc.args[1])}") from exc

    lengths = dict.fromkeys(order, 1)
    for node in reversed(order):
        for dep in dependencies[node]:
            lengths[dep] = max(lengths[dep], lengths[node] + 1)
    return lengths
