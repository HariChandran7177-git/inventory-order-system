-- ============================================================================
-- reserve.lua: Atomic, Idempotent Inventory Reservation with Soft/Hard TTL
--
-- KEYS[1] = Product Key (e.g. inventory_order_system:inventory.Product:{product_id})
-- KEYS[2] = Reservation Key (e.g. reservation:{order_id})
-- KEYS[3] = Active Reservations Set Key (e.g. inventory:active_reservations:{product_id})
--
-- ARGV[1] = order_id (string UUID)
-- ARGV[2] = product_id (string)
-- ARGV[3] = requested_quantity (integer > 0)
-- ARGV[4] = ttl_seconds (integer > 0, logical checkout timeout)
-- ARGV[5] = current_timestamp (optional integer epoch seconds)
-- ============================================================================

local product_key = KEYS[1]
local reservation_key = KEYS[2]
local active_set_key = KEYS[3]

local order_id = ARGV[1]
local product_id = ARGV[2]
local requested_quantity = tonumber(ARGV[3])
local ttl_seconds = tonumber(ARGV[4])
local current_timestamp = tonumber(ARGV[5])

if not ttl_seconds or ttl_seconds <= 0 then
    ttl_seconds = 300
end

if not current_timestamp or current_timestamp <= 0 then
    local t = redis.call('TIME')
    current_timestamp = tonumber(t[1])
end

local expires_at = current_timestamp + ttl_seconds

-- 1. Idempotency Check: if reservation key already exists
if redis.call('EXISTS', reservation_key) == 1 then
    local existing_status = nil
    local existing_qty = 0
    local existing_exp = expires_at
    local k_type = redis.call('TYPE', reservation_key)['ok']

    if k_type == 'hash' then
        existing_status = redis.call('HGET', reservation_key, 'status')
        existing_qty = tonumber(redis.call('HGET', reservation_key, 'quantity') or '0')
        existing_exp = tonumber(redis.call('HGET', reservation_key, 'expires_at') or tostring(expires_at))
    elseif k_type == 'string' then
        local raw_str = redis.call('GET', reservation_key)
        local ok, parsed = pcall(cjson.decode, raw_str)
        if ok and parsed then
            existing_status = parsed.status
            existing_qty = tonumber(parsed.quantity or '0')
            existing_exp = tonumber(parsed.expires_at or tostring(expires_at))
        end
    end

    if existing_status == 'RESERVED' or existing_status == 'active' then
        local cur_stock = tonumber(redis.call('HGET', product_key, 'quantity') or '0')
        return cjson.encode({
            status = 'reserved',
            idempotent = true,
            order_id = order_id,
            product_id = product_id,
            quantity = existing_qty,
            remaining_stock = cur_stock,
            expires_at = existing_exp,
            ttl_seconds = ttl_seconds
        })
    else
        return cjson.encode({
            status = 'error',
            error_code = 'RESERVATION_ALREADY_FINALIZED',
            detail = 'Reservation has already been ' .. tostring(existing_status)
        })
    end
end

-- 2. Validate Product Existence
if redis.call('EXISTS', product_key) == 0 then
    return cjson.encode({
        status = 'error',
        error_code = 'PRODUCT_NOT_FOUND',
        detail = 'Product not found'
    })
end

-- 3. Check Available Stock
local stock_str = redis.call('HGET', product_key, 'quantity')
if not stock_str then
    return cjson.encode({
        status = 'error',
        error_code = 'PRODUCT_NOT_FOUND',
        detail = 'Product stock field missing'
    })
end

local available_stock = tonumber(stock_str)
if requested_quantity <= 0 then
    return cjson.encode({
        status = 'error',
        error_code = 'INVALID_QUANTITY',
        detail = 'Requested quantity must be positive'
    })
end

if available_stock < requested_quantity then
    return cjson.encode({
        status = 'error',
        error_code = 'INSUFFICIENT_STOCK',
        detail = 'Insufficient stock',
        available_stock = available_stock,
        requested_quantity = requested_quantity
    })
end

-- 4. Atomic Deduct & Invariant Field Initialization
local remaining_stock = available_stock - requested_quantity
redis.call('HSET', product_key, 'quantity', tostring(remaining_stock))

-- Self-healing invariant initialization if not already present
if redis.call('HEXISTS', product_key, 'initial_quantity') == 0 then
    redis.call('HSET', product_key, 'initial_quantity', tostring(available_stock))
end
if redis.call('HEXISTS', product_key, 'confirmed_sold_units') == 0 then
    redis.call('HSET', product_key, 'confirmed_sold_units', '0')
end

-- 5. Record Reservation Record
-- No key TTL while RESERVED: if the key expired, its units would never return to stock.
-- The expiry reaper releases it past expires_at; confirm/release then set a 24h retention TTL.
redis.call('HSET', reservation_key,
    'order_id', order_id,
    'product_id', product_id,
    'quantity', tostring(requested_quantity),
    'status', 'RESERVED',
    'created_at', tostring(current_timestamp),
    'expires_at', tostring(expires_at)
)

-- 6. Add to Active Reservations Set
redis.call('SADD', active_set_key, order_id)

-- 7. Return Result
return cjson.encode({
    status = 'reserved',
    idempotent = false,
    order_id = order_id,
    product_id = product_id,
    quantity = requested_quantity,
    remaining_stock = remaining_stock,
    expires_at = expires_at,
    ttl_seconds = ttl_seconds
})
