"""Catalogue identities, never credentials, permissions or progress consent.

The singleton connectors share the wire parser. Only a real, persisted
connection can supply an instance key; never synthesise one from a URL,
provider name, remote library or the current user.

Ownership and adoption contract:

* A connection belongs to one active Shelf library. Compare the binding's
  items.id and library_items.library_id under the writer lock. The scope in
  digital_holdings.library_id belongs to the remote server. It never grants
  Shelf access. Recheck users.id, token version, role and membership after
  waits. Personal progress requires separate user/instance consent, even
  when the account manages the server or acts as a guardian.
* Use a fresh immutable UID on replacement. Check the current configuration
  revision, selected scope, lease and generation separately. A record key
  survives a change of remote scope; recheck its item binding revision.
* The legacy (item_id, provider, external_id) key cannot represent multiple
  instances. Keep instance writes out of that namespace. A future central
  migration must establish instances before records (unique source_id and
  exact external_id), then bindings and dependent preferences. Inventory
  inline, sidecar and plural evidence including Trash first. Require explicit
  mapping and preserve holding IDs; never infer a library, title or ISBN
  match. Integrate item moves, merge, cleanup, restore and rollback before
  enabling those writers.
"""

from dataclasses import dataclass, field
import re


def opaque_id(value: object) -> str | None:
    """Translate a provider integer once; preserve every character of text."""
    if type(value) is int:
        value = str(value)
    if (not isinstance(value, str) or not value.strip() or len(value) > 512
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        return None
    return value


def path_id(value: object) -> str | None:
    """Dot segments change the target even when quoted by a URL builder."""
    identity = opaque_id(value)
    return None if identity in {'.', '..'} else identity


@dataclass(frozen=True, kw_only=True)
class ConnectionKey:
    """Snapshot of immutable local ownership, including the connection incarnation."""

    shelf_library_id: int
    source_id: int
    instance_uid: str
    provider: str

    def __post_init__(self):
        if (any(type(key) is not int or not 0 < key < 2**63 for key in (self.shelf_library_id, self.source_id))
                or not isinstance(self.instance_uid, str) or not re.fullmatch('[0-9a-f]{32}', self.instance_uid)
                or self.provider not in ('audiobookshelf', 'komga', 'romm', 'opds', 'jellyfin', 'links')):
            raise ValueError('Invalid connection identity')


@dataclass(frozen=True, kw_only=True)
class RecordKey:
    """One connection's exact record, independent of its current item or remote scope."""

    connection: ConnectionKey
    external_id: str = field(repr=False)

    def __post_init__(self):
        if (not isinstance(self.connection, ConnectionKey) or not isinstance(self.external_id, str)
                or opaque_id(self.external_id) is None):
            raise ValueError('Invalid record identity')
