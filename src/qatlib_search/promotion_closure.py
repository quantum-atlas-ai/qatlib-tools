"""Compatibility import for qatlib 0.4.x."""
from qatlib._compat import redirect

redirect(__name__, "qatlib.lean.promotion_closure")
