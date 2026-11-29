import uuid

import pytest

from .conftest import SUPPLIERS, get_reservations, set_behavior


def get_unique_key() -> str:
    return f"key-{uuid.uuid4()}"

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, payload_template", SUPPLIERS)
async def test_health_check(client, base_url, payload_template):
    response = await client.get(f"{base_url}/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, payload_template", SUPPLIERS)
async def test_reserve_and_get_status(client, base_url, payload_template):
    key = get_unique_key()
    payload = {"idempotencyKey": key, "orderId": str(uuid.uuid4()), "payload": payload_template}
    
    # 1. Резервируем
    resp = await client.post(f"{base_url}/v1/reservations", json=payload)
    assert resp.status_code == 200, f"Ошибка reserve: {resp.text}"
    data = resp.json()
    assert data["status"] == "RESERVED"
    res_id = data["reservationId"]
    
    # 2. Проверяем getStatus
    resp_status = await client.get(f"{base_url}/v1/reservations/{key}")
    assert resp_status.status_code == 200
    assert resp_status.json()["reservationId"] == res_id
    
    # 3. Проверяем, что в базе ровно одна запись
    all_res = await get_reservations(client, base_url)
    assert len([r for r in all_res if r["idempotencyKey"] == key]) == 1

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, payload_template", SUPPLIERS)
async def test_idempotency_same_key_same_body(client, base_url, payload_template):
    key = get_unique_key()
    payload = {"idempotencyKey": key, "orderId": str(uuid.uuid4()), "payload": payload_template}
    
    resp1 = await client.post(f"{base_url}/v1/reservations", json=payload)
    assert resp1.status_code == 200
    res_id1 = resp1.json()["reservationId"]
    
    resp2 = await client.post(f"{base_url}/v1/reservations", json=payload)
    assert resp2.status_code == 200
    res_id2 = resp2.json()["reservationId"]
    
    assert res_id1 == res_id2

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, payload_template", SUPPLIERS)
async def test_idempotency_same_key_diff_body(client, base_url, payload_template):
    key = get_unique_key()
    payload1 = {"idempotencyKey": key, "orderId": str(uuid.uuid4()), "payload": payload_template}
    
    # Делаем копию payload и меняем один параметр (чтобы тело отличалось)
    import copy
    payload_template_2 = copy.deepcopy(payload_template)
    if "insured" in payload_template_2:
        payload_template_2["insured"]["firstName"] = "Петр"
    else:
        payload_template_2["firstName"] = "Петр"
        
    payload2 = {"idempotencyKey": key, "orderId": str(uuid.uuid4()), "payload": payload_template_2}
    
    resp1 = await client.post(f"{base_url}/v1/reservations", json=payload1)
    assert resp1.status_code == 200
    
    resp2 = await client.post(f"{base_url}/v1/reservations", json=payload2)
    assert resp2.status_code == 422
    assert resp2.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, payload_template", SUPPLIERS)
async def test_confirm_and_cancel(client, base_url, payload_template):
    key = get_unique_key()
    payload = {"idempotencyKey": key, "orderId": str(uuid.uuid4()), "payload": payload_template}
    
    await client.post(f"{base_url}/v1/reservations", json=payload)
    
    resp_conf = await client.post(f"{base_url}/v1/reservations/{key}/confirm")
    assert resp_conf.status_code == 200
    assert resp_conf.json()["status"] == "CONFIRMED"
    
    resp_cancel = await client.post(f"{base_url}/v1/reservations/{key}/cancel")
    assert resp_cancel.status_code == 200
    assert resp_cancel.json()["status"] == "CANCELLED"

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, payload_template", SUPPLIERS)
async def test_reject_mode(client, base_url, payload_template):
    await set_behavior(client, base_url, "reserve", "REJECT", times=1)
    
    key = get_unique_key()
    payload = {"idempotencyKey": key, "orderId": str(uuid.uuid4()), "payload": payload_template}
    
    resp = await client.post(f"{base_url}/v1/reservations", json=payload)
    assert resp.status_code in (400, 422, 409)