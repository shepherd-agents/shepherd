"""Engine-free source marker for an explicit local edit."""

from enum import Enum
from typing import Final


class EditSource(Enum):
    """The only non-string edit value reads a local checkout file."""

    FROM_CHECKOUT = "checkout"


FROM_CHECKOUT: Final = EditSource.FROM_CHECKOUT
