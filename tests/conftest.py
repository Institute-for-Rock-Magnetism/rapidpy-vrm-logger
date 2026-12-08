"""Make the VRM logger tests runnable from an uninstalled checkout."""

import sys
from pathlib import Path


VRM_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(VRM_ROOT), str(VRM_ROOT.parent)]
