-- ============================================================================
-- release.lua: Release Reserved Stock on Payment Failure or Expiry
--
-- KEYS[1] = Product Key (e.g. inventory_order_system:inventory.Product:{product_id})
-- KEYS[2] = Reservation Key (e.g. reservation:{order_id})
-- KEYS[3] = Active Reservations Set Key (e.g. inventory:active_reservations:{product_id})
--
-- ARGV[1] = order_id (string UUID)
-- ARGV[2] = reason (optional diagnostic string)
-- ============================================================================

local product_key = KEYS[1]
local reservation_key = KEYS[2]
local active_set_key = KEYS[3]

local order_id = ARGV[1]
local reason = ARGV[2]

-- 1. Check Reservation Key Existence
if redis.call('EXISTS', reservation_key) == 0 then
    return cjson.encode({
        status = 'error',
        error_code = 'RESERVATION_NOT_FOUND',
        detail = 'Reservation not found or already released'
    })
end

-- 2. Inspect Reservation Fields
local current_status = nil
local qty = 0
local product_id = ''
local k_type = redis.call('TYPE', reservation_key)['ok']

if k_type == 'hash' then
    current_status = redis.call('HGET', reservation_key, 'status')
    qty = tonumber(redis.call('HGET', reservation_key, 'quantity') or '0')
    product_id = redis.call('HGET', reservation_key, 'product_id') or ''
elseif k_type == 'string' then
    local raw_str = redis.call('GET', reservation_key)
    local ok, parsed = pcall(cjson.decode, raw_str)
    if ok and parsed then
        current_status = parsed.status
        qty = tonumber(parsed.quantity or '0')
        product_id = parsed.product_id or ''
    end
end

-- 3. Handle Idempotent Repeated Release
if current_status == 'RELEASED' then
    return cjson.encode({
        status = 'released',
        idempotent = true,
        order_id = order_id,
        product_id = product_id,
        restored_stock = qty,
        message = 'Reservation already released'
    })
elseif current_status == 'CONFIRMED' then
    return cjson.encode({
        status = 'error',
        error_code = 'CANNOT_RELEASE_CONFIRMED',
        detail = 'Cannot release an already confirmed reservation'
    })
elseif current_status ~= 'RESERVED' and current_status ~= 'active' then
    return cjson.encode({
        status = 'error',
        error_code = 'INVALID_STATUS',
        detail = 'Cannot release reservation in status: ' .. tostring(current_status)
    })
end

-- 4. Restore Stock & Remove from Active Reservations
local new_stock = 0
if redis.call('EXISTS', product_key) == 1 then
    new_stock = redis.call('HINCRBY', product_key, 'quantity', qty)
end

redis.call('SREM', active_set_key, order_id)

-- Mark as RELEASED and retain for 24h for replay idempotency
if k_type == 'hash' then
    redis.call('HSET', reservation_key, 'status', 'RELEASED')
else
    redis.call('SET', reservation_key, cjson.encode({
        status = 'RELEASED',
        quantity = qty,
        product_id = product_id,
        order_id = order_id
    }))
end
redis.call('EXPIRE', reservation_key, 86400)

return cjson.encode({
    status = 'released',
    idempotent = false,
    order_id = order_id,
    product_id = product_id,
    restored_stock = qty,
    remaining_stock = new_stock
})
