"""Install public import names only within an isolated backtest worker."""
import sys
from contextlib import contextmanager
from . import jqfactor


@contextmanager
def joinquant_modules():
    previous = sys.modules.get("jqfactor")
    sys.modules["jqfactor"] = jqfactor
    try:
        yield
    finally:
        if previous is None:
            sys.modules.pop("jqfactor", None)
        else:
            sys.modules["jqfactor"] = previous
