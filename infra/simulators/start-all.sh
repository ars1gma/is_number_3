#!/bin/sh
# Все четыре имитатора в одном контейнере: экономит сервисы на хостинге.
#
# Вариант для Railway и подобных платформ, где каждый сервис тарифицируется
# отдельно: вместо четырёх сервисов — один с этой командой запуска
# (`sh /start-all.sh`). Адреса для оркестратора не меняются:
#
#     SUPPLIER_AIRLINE_URL=http://simulators.railway.internal:8101
#     SUPPLIER_HOTEL_URL=http://simulators.railway.internal:8102
#     SUPPLIER_INSURANCE_URL=http://simulators.railway.internal:8103
#     SUPPLIER_TRANSFER_URL=http://simulators.railway.internal:8104
#
# Публичный домен этому сервису не нужен: оркестратор ходит по приватной сети.
set -eu

# Останавливаем все четыре процесса одной командой: `docker stop` шлёт SIGTERM
# только PID 1 (этому скрипту), поэтому сигнал нужно разослать всей группе.
trap 'kill 0' TERM INT

python -m alembic -c simulators/alembic.ini upgrade head

python -m uvicorn simulators.airline:app --host 0.0.0.0 --port 8101 --log-level info &
python -m uvicorn simulators.hotel:app --host 0.0.0.0 --port 8102 --log-level info &
python -m uvicorn simulators.insurance.app:app --host 0.0.0.0 --port 8103 --log-level info &
python -m uvicorn simulators.transfer:app --host 0.0.0.0 --port 8104 --log-level info &

wait
