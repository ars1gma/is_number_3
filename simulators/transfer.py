from orchestrator.domain.statuses import Supplier

from .app import create_app
from .schemas import TransferPayload

app = create_app(Supplier.TRANSFER, TransferPayload)
