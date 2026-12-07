"""
Catalog Seeding Script
Initializes inventory-service with baseline products and initial stock quantities.
"""
import os
import sys
import json
import httpx
from loguru import logger

DEFAULT_PRODUCTS = [
    {
        "name": "Mechanical Keyboard",
        "price": 129.99,
        "quantity": 50,
        "category": "Electronics"
    },
    {
        "name": "Wireless Gaming Mouse",
        "price": 79.99,
        "quantity": 100,
        "category": "Electronics"
    },
    {
        "name": "Ultra-Wide Monitor 34\"",
        "price": 499.99,
        "quantity": 25,
        "category": "Electronics"
    },
    {
        "name": "Noise-Cancelling Headphones",
        "price": 249.99,
        "quantity": 10,  # Festival sale target stock
        "category": "Audio"
    },
    {
        "name": "USB-C Multiport Dock",
        "price": 49.99,
        "quantity": 150,
        "category": "Accessories"
    }
]

def seed_catalog(base_url: str = None):
    url = base_url or os.getenv("INVENTORY_SERVICE_URL", "http://localhost:8000")
    endpoint = f"{url.rstrip('/')}/inventory/product"
    logger.info(f"Seeding product catalog at {endpoint}...")

    seeded = []
    with httpx.Client(timeout=10.0) as client:
        for product in DEFAULT_PRODUCTS:
            try:
                response = client.post(endpoint, json=product)
                if response.status_code in (200, 201):
                    data = response.json()
                    logger.info(f"Seeded product: {product['name']} (ID: {data.get('pk', data.get('id', 'N/A'))})")
                    seeded.append(data)
                else:
                    logger.warning(f"Failed to seed {product['name']}: {response.status_code} - {response.text}")
            except Exception as e:
                logger.error(f"Error seeding {product['name']}: {e}")

    logger.info(f"Catalog seeding finished. {len(seeded)}/{len(DEFAULT_PRODUCTS)} products initialized.")
    return seeded

if __name__ == "__main__":
    target_url = sys.argv[1] if len(sys.argv) > 1 else None
    seed_catalog(target_url)
