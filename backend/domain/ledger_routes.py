"""Batch base-ledger API: ingest copies, reconcile by batch, query versions,
and re-check signed relocations/cards against the pinned original version."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import ledger

router = APIRouter(tags=["Batch ledger"])


# ---- batches ---------------------------------------------------------------

@router.post("/ledger/batches", status_code=201)
@router.post("/batches", status_code=201)
def create_batch(body: ledger.BatchCreate, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return ledger.add_batch(conn, body, actor["username"])


@router.get("/ledger")
@router.get("/ledger/batches")
@router.get("/batches")
def list_batches(_actor=Depends(allow())):
    with transaction() as conn:
        return ledger.list_batches(conn)


@router.get("/ledger/batches/{batch}")
@router.get("/batches/{batch}")
@router.get("/ledger/{batch}")
def current_ledger(batch: str, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.snapshot_current(conn, batch)


@router.get("/ledger/batches/{batch}/versions")
def list_versions(batch: str, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.list_versions(conn, batch)


@router.get("/ledger/batches/{batch}/versions/{version_no}")
def version_snapshot(batch: str, version_no: int, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.snapshot_version(conn, batch, version_no)


# ---- incoming rubbing copies -----------------------------------------------

@router.post("/ledger/batches/{batch}/copies", status_code=201)
@router.post("/batches/{batch}/copies", status_code=201)
@router.post("/ledger/{batch}/copies", status_code=201)
def add_copy(batch: str, body: ledger.CopyIn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return ledger.add_copy(conn, batch, body, actor["username"])


@router.post("/ledger/batches/{batch}/corrections", status_code=201)
@router.post("/batches/{batch}/corrections", status_code=201)
def add_correction(batch: str, body: ledger.CopyIn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        body.kind = "correction"
        return ledger.add_copy(conn, batch, body, actor["username"], force_correction=True)


# ---- reconciliation (idempotent per identical batch input) ----------------

@router.post("/ledger/batches/{batch}/reconcile")
@router.post("/batches/{batch}/reconcile")
@router.post("/ledger/{batch}/reconcile")
def reconcile(batch: str, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return ledger.reconcile(conn, batch, actor["username"])


# ---- cross-batch number resolution for morning stone selection -------------

@router.get("/ledger/resolve/{code}")
def resolve(code: str, batch: str | None = None, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.resolve_code(conn, code, batch)


@router.get("/ledger/lookup/{code}")
def lookup(code: str, batch: str | None = None, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.resolve_code(conn, code, batch)


# ---- pins and original-version review of signed records --------------------

@router.post("/ledger/batches/{batch}/pins", status_code=201)
def create_pin(batch: str, body: ledger.PinIn, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return ledger.create_pin(conn, batch, body, actor["username"])


@router.get("/ledger/batches/{batch}/pins")
def list_pins(batch: str, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.list_pins(conn, batch)


@router.get("/ledger/review/relocations/{code}")
def review_relocation(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.review_signed(conn, relocation_code=code)


@router.get("/ledger/review/cards/{card}")
def review_card(card: str, _actor=Depends(allow())):
    with transaction() as conn:
        return ledger.review_signed(conn, card_code=card)
