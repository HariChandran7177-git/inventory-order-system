import time

from loguru import logger

from payment.app.db.redis_stream import get_redis_stream_client


class PaymentEventProducer:
    """
    Publishes payment and order lifecycle events to Redis Streams.
    """

    @staticmethod
    def emit_order_confirmed(
        order_id: str,
        product_id: str,
        quantity: int,
        total: float,
    ) -> str:
        """
        Publishes 'order_confirmed' event to Redis Streams with string-formatted fields.
        """
        client = get_redis_stream_client()
        fields = {
            "order_id": str(order_id),
            "product_id": str(product_id),
            "quantity": str(quantity),
            "total": str(total),
            "timestamp": str(int(time.time())),
        }
        msg_id = client.xadd("order_confirmed", fields=fields)
        logger.info(f"Published order_confirmed stream event msg_id={msg_id}: {fields}")
        return str(msg_id)

    @staticmethod
    def emit_order_failed(
        order_id: str,
        product_id: str,
        quantity: int,
        reason: str,
    ) -> str:
        """
        Publishes 'order_failed' event to Redis Streams with string-formatted fields.
        """
        client = get_redis_stream_client()
        fields = {
            "order_id": str(order_id),
            "product_id": str(product_id),
            "quantity": str(quantity),
            "reason": str(reason),
            "timestamp": str(int(time.time())),
        }
        msg_id = client.xadd("order_failed", fields=fields)
        logger.info(f"Published order_failed stream event msg_id={msg_id}: {fields}")
        return str(msg_id)


    @staticmethod
    def emit_reconciliation_alert(product_id: str, type_: str, expected: str, actual: str) -> str:
        """
        Publishes a 'reconciliation_alerts' event for a detected stock discrepancy.
        """
        client = get_redis_stream_client()
        fields = {
            "product_id": str(product_id),
            "type": str(type_),
            "expected": str(expected),
            "actual": str(actual),
            "detected_at": str(int(time.time())),
        }
        msg_id = client.xadd("reconciliation_alerts", fields=fields)
        logger.warning(f"Published reconciliation alert msg_id={msg_id}: {fields}")
        return str(msg_id)


emit_order_confirmed = PaymentEventProducer.emit_order_confirmed
emit_order_failed = PaymentEventProducer.emit_order_failed
emit_reconciliation_alert = PaymentEventProducer.emit_reconciliation_alert
