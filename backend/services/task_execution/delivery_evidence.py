"""Read-only text delivery evidence; domain ledgers keep ownership of storage.

This projection never authorizes execution, creates content, or turns a text
receipt into a native operation receipt. Model wire references remain separate.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class TextDelivery:
    state: str
    publication: str
    generic: dict
    native: dict

    @property
    def native_unconfirmed(self):
        return self.native['state'] == 'unconfirmed' or (
            self.state == 'unconfirmed' and self.native['state'] == self.generic['state'] == 'complete')


def read(runtime, request=None, *, blocks=None):
    from .content_delivery import inherited_receipt, receipt
    from services.handlers.chat.native_plan_delivery import evidence
    generic = receipt(runtime, request)
    if generic['state'] == 'missing':
        generic = inherited_receipt(runtime, request)
    native = evidence(runtime, request, blocks=blocks)
    states = {generic['state'], native['state']}
    # No cross-store replacement relation exists. Both complete is not proof
    # that either source covers the other or the current user's whole request.
    ambiguous = generic['state'] == native['state'] == 'complete'
    state = ('unconfirmed' if ambiguous or 'unconfirmed' in states else 'open' if 'open' in states
             else 'complete' if 'complete' in states else 'missing')
    publication = ('pending' if native['state'] == 'complete' and native['publication'] != 'committed'
                   else 'committed' if state in {'complete', 'open'} else 'pending')
    return TextDelivery(state, publication, generic, native)
