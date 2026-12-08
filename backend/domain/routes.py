"""Compose physical archive, level surveys, verification paths, and batch ledger."""
from fastapi import APIRouter
from domain import card_routes, ledger_routes, relocation_routes, river_routes

router=APIRouter()
for part in (river_routes,relocation_routes,card_routes,ledger_routes):
    router.include_router(part.router)
