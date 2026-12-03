"""SENTINEL AI - Neha Module (Monitoring & Reporting Agents)
Root package initialization.
"""

from .version_check import verify_python_version

# Perform version verification on package import
verify_python_version(strict=False)
