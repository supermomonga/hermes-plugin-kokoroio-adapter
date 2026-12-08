"""Test setup.

The adapter tests import Hermes' gateway package from a hermes-agent checkout: ``HERMES_AGENT_PATH``,
or ``~/ghq/github.com/NousResearch/hermes-agent`` by default. Without it they are skipped; the
protocol, parsing and REST tests run either way.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_DEFAULT_CHECKOUT = Path.home() / 'ghq' / 'github.com' / 'NousResearch' / 'hermes-agent'
HERMES_AGENT_PATH = Path(os.environ.get('HERMES_AGENT_PATH') or _DEFAULT_CHECKOUT)

# Keep Hermes state (scoped token locks, media cache) out of the real ~/.hermes.
os.environ['HERMES_HOME'] = tempfile.mkdtemp(prefix='kokoroio-test-hermes-home-')

if (HERMES_AGENT_PATH / 'gateway' / 'platforms' / 'base.py').is_file() and str(HERMES_AGENT_PATH) not in sys.path:
    sys.path.append(str(HERMES_AGENT_PATH))
