#!/usr/bin/env python3
"""targets.yml als JSON für die Webseite: targets_json.py > targets.json"""
import json
import sys
from pathlib import Path

import yaml

json.dump(yaml.safe_load((Path(__file__).resolve().parent.parent / "targets.yml").read_text()), sys.stdout)
