#!/usr/bin/env python3
"""Extract a verified engine artifact without writing outside its destination."""
from pathlib import Path
import sys
import tarfile

archive, destination = map(Path, sys.argv[1:])
destination.mkdir(parents=True, exist_ok=False)
with tarfile.open(archive, "r:gz") as stream:
    stream.extractall(destination, filter="data")
