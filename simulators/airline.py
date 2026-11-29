"""Точка входа эталонного имитатора авиакомпании (ORCH-6).

Запуск: `uvicorn simulators.airline:app` (в Compose этим занимается сервис
`airline`, см. `docker-compose.yml`). Остальные поставщики добавляются такими же
тонкими модулями — пошаговый чеклист в README, «Как добавить нового имитатора».
"""

from orchestrator.domain.statuses import Supplier

from .app import create_app
from .schemas import AirlinePayload

app = create_app(Supplier.AIRLINE, AirlinePayload)
