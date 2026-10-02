"""mdrag client extra (`pip install domain-state[mdrag]`): a `SourceResolver` and the citation mirror handler over
mdrag's public knowledge API. The core package imports nothing from here."""

from domain_state.mdrag.client import MdragClient, MdragCredential
from domain_state.mdrag.durable import StoreDeadLetters, StoreMirrorLedger
from domain_state.mdrag.errors import MirrorLeaseLostError
from domain_state.mdrag.mirror import (
    CitationMirrorHandler,
    DeadLetter,
    InMemoryDeadLetters,
    InMemoryMirrorLedger,
    MirrorCaller,
    MirrorIntent,
    MirrorLease,
    MirrorLedger,
    MirrorRecord,
    replay_dead_letters,
)
from domain_state.mdrag.resolver import CredentialFor, MdragSourceResolver

__all__ = [
    "CitationMirrorHandler",
    "CredentialFor",
    "DeadLetter",
    "InMemoryDeadLetters",
    "InMemoryMirrorLedger",
    "MdragClient",
    "MdragCredential",
    "MdragSourceResolver",
    "MirrorCaller",
    "MirrorIntent",
    "MirrorLease",
    "MirrorLeaseLostError",
    "MirrorLedger",
    "MirrorRecord",
    "StoreDeadLetters",
    "StoreMirrorLedger",
    "replay_dead_letters",
]
