"""Project hub: an optional add-on to Arango Agentic Memory (docs/CODE_GRAPH.md).

The hub depends on the core. The core never depends on the hub.
"""

from importlib.metadata import version

__version__ = version("arango-memory-hub")
