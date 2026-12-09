"""Afrigen marketing engines v2 package.

Importing this package registers all v2 SQLAlchemy models in shared metadata.
It does not register HTTP routes or start workers.
"""
from marketing_engines import v2_models as _v2_models
from marketing_engines import v2_execution_models as _v2_execution_models

__all__ = ["_v2_models", "_v2_execution_models"]
