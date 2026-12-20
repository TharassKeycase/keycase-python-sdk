"""AI app discovery: explore a web app in a browser and generate verified keywords.

The AI runs on the Keycase server; this package drives the browser, writes the code
and runs it. Command line: ``keycase-discover`` (see cli.py). Needs the optional
extra: ``pip install 'keycase-agent-sdk[discovery]'``.
"""

from .client import DiscoveryClient, DiscoveryError
from .writer import GeneratedFolder

__all__ = ["DiscoveryClient", "DiscoveryError", "GeneratedFolder"]
