"""mdrag client extra (`pip install domain-state[mdrag]`): a `SourceResolver` and the citation mirror handler over
mdrag's public knowledge API. The core package imports nothing from here."""

from domain_state.mdrag.client import MdragClient, MdragCredential
from domain_state.mdrag.mirror import CitationMirrorHandler, MirrorCaller
from domain_state.mdrag.resolver import MdragSourceResolver

__all__ = ["CitationMirrorHandler", "MdragClient", "MdragCredential", "MdragSourceResolver", "MirrorCaller"]
