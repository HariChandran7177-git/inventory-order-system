import asyncio
import os
from typing import Optional, Union
import uuid

from loguru import logger

from payment.app.models.models import MockGatewayConfig

# Server-side gateway behaviour. A client-supplied mock_gateway is honoured only when
# ALLOW_CLIENT_GATEWAY_SIMULATION=true (tests, load tests); otherwise a buyer could choose "success".
GATEWAY_MODE = os.getenv("GATEWAY_MODE", "success").lower()
GATEWAY_LATENCY_MS = int(os.getenv("GATEWAY_LATENCY_MS", "0"))


def client_simulation_allowed() -> bool:
    return os.getenv("ALLOW_CLIENT_GATEWAY_SIMULATION", "false").lower() == "true"


class MockPaymentGateway:
    """
    Mock payment gateway supporting configurable success, failure, and latency emulation.
    """

    @staticmethod
    async def process_payment(
        order_id: str,
        amount: float,
        method: str = "credit_card",
        config: Optional[Union[MockGatewayConfig, dict]] = None,
    ) -> tuple[bool, str]:
        """
        Simulates payment processing.
        Returns:
            (success: bool, tx_or_error: str)
        """
        delay_ms, simulate = GATEWAY_LATENCY_MS, GATEWAY_MODE

        if config is not None and client_simulation_allowed():
            if isinstance(config, dict):
                config = MockGatewayConfig(**config)  # same bounds as the request model
            delay_ms, simulate = config.delay_ms, config.simulate

        if delay_ms > 0:
            logger.info(f"Simulating payment gateway latency of {delay_ms}ms for order {order_id}")
            await asyncio.sleep(delay_ms / 1000.0)

        if simulate == "failure":
            logger.warning(f"Payment simulated failure for order {order_id}")
            return False, "Card declined: simulated failure"

        tx_id = f"tx_{uuid.uuid4().hex[:12]}"
        logger.info(f"Payment processed successfully for order {order_id}, tx_id={tx_id}")
        return True, tx_id
