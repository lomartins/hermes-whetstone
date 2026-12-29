"""Local auditable memory graph (SQLite 3.42+ with FTS5 secure-delete).

Trusted host code creates an ``OwnerCapability()`` and passes the same object
as ``Memory(home, owner_capability=cap)`` and ``actor=cap`` on owner operations.
Bind model-tool actors in the host wrapper; never forward a model-supplied
actor, capability, or private-read flag. ``show``, ``why``, ``log`` and
``recall`` require both ``include_sensitive=True`` and the bound capability to
reveal private content. The CLI is a local operator interface, not a model tool
or an authentication boundary. The same OS user can access the files directly.

Purge erases live engine files, not external backups or filesystem snapshots.
Schema v2 has no trustworthy origin metadata and is not opened as schema v3.
"""
from .store import Memory, OwnerCapability

from .recall import Recall, RecallItem

__all__ = ['Memory', 'OwnerCapability', 'Recall', 'RecallItem']
