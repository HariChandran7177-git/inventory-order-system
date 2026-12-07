-- ============================================================================
-- confirm.lua: Finalize Active Reservation on Successful Payment
--
-- KEYS[1] = Product Key (e.g. inventory_order_system:inventory.Product:{product_id})
-- KEYS[2] = Reservation Key (e.g. reservation:{order_id})
-- KEYS[3] = Active Reservations Set Key (e.g. inventory:active_reservations:{product_id})
--
-- ARGV[1] = order_id (string UUID)
-- ARGV[2] = current_timestamp (optional integer epoch seconds)
-- ============================================================================

local product_key = KEYS[1]
local reservation_key = KEYS[2]
local active_set_key = KEYS[3]

local order_id = ARGV[1]
local current_timestamp = tonumber(ARGV[2])

if not current_timestamp or current_timestamp <= 0 then
    local t = redis.call('TIME')
    current_timestamp = tonumber(t[1])
end

-- 1. Check Reservation Key Existence
if redis.call('EXISTS', reservation_key) == 0 then
    return cjson.encode({
        status = 'error',
        error_code = 'RESERVATION_NOT_FOUND',
        detail = 'Reservation not found or cannot be confirmed'
    })
end

-- 2. Inspect Reservation Fields
local current_status = nil
local qty = 0
local expires_at = 0
local k_type = redis.call('TYPE', reservation_key)['ok']

if k_type == 'hash' then
    current_status = redis.call('HGET', reservation_key, 'status')
    qty = tonumber(redis.call('HGET', reservation_key, 'quantity') or '0')
    expires_at = tonumber(redis.call('HGET', reservation_key, 'expires_at') or '0')
elseif k_type == 'string' then
    local raw_str = redis.call('GET', reservation_key)
    local ok, parsed = pcall(cjson.decode, raw_str)
    if ok and parsed then
        current_status = parsed.status
        qty = tonumber(parsed.quantity or '0')
        expires_at = tonumber(parsed.expires_at or '0')
    end
end

-- 3. Check Reservation Status for Idempotency
if current_status == 'CONFIRMED' then
    return cjson.encode({
        status = 'confirmed',
        idempotent = true,
        order_id = order_id,
        quantity = qty,
        message = 'Reservation already confirmed'
    })
elseif current_status == 'RELEASED' then
    return cjson.encode({
        status = 'error',
        error_code = 'RESERVATION_NOT_FOUND',
        detail = 'Reservation has already been released'
    })
end

-- 4. Expiration check for active reservations
if expires_at and expires_at > 0 and current_timestamp > expires_at then
    return cjson.encode({
        status = 'error',
        error_code = 'RESERVATION_EXPIRED',
        detail = 'Reservation not found or cannot be confirmed'
    })
end

if current_status ~= 'RESERVED' and current_status ~= 'active' then
    return cjson.encode({
        status = 'error',
        error_code = 'INVALID_STATUS',
        detail = 'Cannot confirm reservation in status: ' .. tostring(current_status)
    })
end

-- 5. Transition from RESERVED to CONFIRMED
local confirmed_sold = 0
if redis.call('EXISTS', product_key) == 1 then
    confirmed_sold = redis.call('HINCRBY', product_key, 'confirmed_sold_units', qty)
end

-- Remove from active reservations set
redis.call('SREM', active_set_key, order_id)

-- Mark reservation as CONFIRMED and retain for 24 hours for replay idempotency
if k_type == 'hash' then
    redis.call('HSET', reservation_key, 'status', 'CONFIRMED')
else
    redis.call('SET', reservation_key, cjson.encode({
        status = 'CONFIRMED',
        quantity = qty,
        order_id = order_id
    }))
end
redis.call('EXPIRE', reservation_key, 86400)

return cjson.encode({
    status = 'confirmed',
    idempotent = false,
    order_id = order_id,
    quantity = qty,
    confirmed_sold_units = confirmed_sold
})
