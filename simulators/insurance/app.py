import uvicorn

from orchestrator.domain.statuses import Supplier
from simulators.app import create_app

from .schemas import InsurancePayload

# Создаем приложение с нужным поставщиком и моделью валидации
app = create_app(supplier=Supplier.INSURANCE, payload_model=InsurancePayload)

if __name__ == "__main__":
    # Запуск для локальной отладки (порт 8103)
    uvicorn.run(app, host="0.0.0.0", port=8103)
