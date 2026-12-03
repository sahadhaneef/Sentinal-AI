"""Python Environment and Version Validation Module.

Enforces Python 3.12.4 requirement for SENTINEL AI backend development.
"""

import sys
import warnings

REQUIRED_MAJOR = 3
REQUIRED_MINOR = 12
REQUIRED_MICRO = 4
REQUIRED_VERSION_STR = f"{REQUIRED_MAJOR}.{REQUIRED_MINOR}.{REQUIRED_MICRO}"


class PythonVersionMismatchError(RuntimeError):
    """Raised when running on an incompatible Python version."""
    pass


def get_current_version_str() -> str:
    """Return formatted current Python version."""
    v = sys.version_info
    return f"{v.major}.{v.minor}.{v.micro}"


def verify_python_version(strict: bool = False) -> bool:
    """Check if the current runtime matches Python 3.12.4.

    Args:
        strict: If True, raises PythonVersionMismatchError or exits on mismatch.
                If False, emits a warning and returns False.

    Returns:
        True if the running version matches Python 3.12.4, False otherwise.
    """
    v = sys.version_info
    current_version = (v.major, v.minor, v.micro)
    target_version = (REQUIRED_MAJOR, REQUIRED_MINOR, REQUIRED_MICRO)

    if current_version == target_version:
        return True

    current_str = get_current_version_str()
    msg = (
        f"\n{'='*70}\n"
        f"ENVIRONMENT WARNING: PYTHON VERSION MISMATCH\n"
        f"  Required: Python {REQUIRED_VERSION_STR}\n"
        f"  Detected: Python {current_str} ({sys.executable})\n"
        f"\n"
        f"SENTINEL AI Neha Module requires Python {REQUIRED_VERSION_STR}.\n"
        f"Please configure a virtual environment using Python {REQUIRED_VERSION_STR}.\n"
        f"{'='*70}\n"
    )

    if strict:
        raise PythonVersionMismatchError(msg)
    else:
        sys.stderr.write(msg)
        warnings.warn(
            f"Python {REQUIRED_VERSION_STR} required, but running on {current_str}",
            RuntimeWarning,
            stacklevel=2,
        )
        return False


if __name__ == "__main__":
    is_valid = verify_python_version(strict=False)
    if not is_valid:
        sys.exit(1)
    print(f"Environment check passed: Running on Python {REQUIRED_VERSION_STR}")
