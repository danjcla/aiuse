"""Aggregate provider quotas and flag use-it-or-lose-it allotments."""

from aiuse.buildinfo import build_version as _build_version

# packaging/release.py rewrites this literal; keep it a plain quoted assignment.
__version__ = "5.11.1"
# What every surface reports: the release version, plus a `+git.<sha>[.dirty]`
# local label when running from a source checkout (aiuse/buildinfo.py).
__version__ = _build_version(__version__, __file__)
