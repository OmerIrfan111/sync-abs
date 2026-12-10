from typing import List, Optional
import json
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.schemas.supplier import SupplierCreate, SupplierUpdate, SupplierResponse
from app.services.sync_service import SyncService
from app.core.security import encrypt_credential
from app.api.deps import get_current_user, require_role

router = APIRouter()

@router.get("", response_model=List[SupplierResponse])
def get_suppliers(
    db: Session = Depends(get_db),
    # Optional auth dependency; can be public or auth protected
):
    suppliers = db.query(Supplier).all()
    results = []
    for s in suppliers:
        count = db.query(SupplierProduct).filter(SupplierProduct.supplier_id == s.id).count()
        results.append(SupplierResponse(
            id=s.id,
            name=s.name,
            adapter_class=s.adapter_class,
            is_active=s.is_active,
            default_shipping_charge=s.default_shipping_charge,
            last_synced_at=s.last_synced_at,
            created_at=s.created_at,
            updated_at=s.updated_at,
            product_count=count
        ))
    return results

@router.post("", response_model=SupplierResponse, status_code=status.HTTP_201_CREATED)
def create_supplier(
    payload: SupplierCreate,
    db: Session = Depends(get_db),
    _: object = Depends(require_role("admin")),
):
    existing = db.query(Supplier).filter(Supplier.name == payload.name).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Supplier with name '{payload.name}' already exists"
        )

    encrypted = None
    if payload.credentials:
        encrypted = encrypt_credential(json.dumps(payload.credentials))

    supplier = Supplier(
        name=payload.name,
        adapter_class=payload.adapter_class,
        credentials_encrypted=encrypted,
        is_active=payload.is_active,
        default_shipping_charge=payload.default_shipping_charge
    )
    db.add(supplier)
    db.commit()
    db.refresh(supplier)

    return SupplierResponse(
        id=supplier.id,
        name=supplier.name,
        adapter_class=supplier.adapter_class,
        is_active=supplier.is_active,
        default_shipping_charge=supplier.default_shipping_charge,
        last_synced_at=supplier.last_synced_at,
        created_at=supplier.created_at,
        updated_at=supplier.updated_at,
        product_count=0
    )

@router.get("/{supplier_id}", response_model=SupplierResponse)
def get_supplier(supplier_id: int, db: Session = Depends(get_db)):
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")
    count = db.query(SupplierProduct).filter(SupplierProduct.supplier_id == supplier.id).count()
    return SupplierResponse(
        id=supplier.id,
        name=supplier.name,
        adapter_class=supplier.adapter_class,
        is_active=supplier.is_active,
        default_shipping_charge=supplier.default_shipping_charge,
        last_synced_at=supplier.last_synced_at,
        created_at=supplier.created_at,
        updated_at=supplier.updated_at,
        product_count=count
    )

@router.put("/{supplier_id}", response_model=SupplierResponse)
def update_supplier(supplier_id: int, payload: SupplierUpdate, db: Session = Depends(get_db),
                    user=Depends(get_current_user)):
    sensitive = (payload.name, payload.adapter_class, payload.credentials)
    if any(v is not None for v in sensitive) and not (user.is_superuser or user.role == "admin"):
        raise HTTPException(status_code=403, detail="Only an admin can change a supplier's connection details.")
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    if payload.name is not None:
        supplier.name = payload.name
    if payload.adapter_class is not None:
        supplier.adapter_class = payload.adapter_class
    if payload.is_active is not None:
        supplier.is_active = payload.is_active
    if payload.credentials is not None:
        supplier.credentials_encrypted = encrypt_credential(json.dumps(payload.credentials))
    if payload.default_shipping_charge is not None:
        from datetime import datetime, timezone
        supplier.default_shipping_charge = payload.default_shipping_charge
        # Feature: Sets base_shipping_charge for all this supplier's existing products
        # Not over a figure someone typed, nor over an item that carries freight.
        db.query(SupplierProduct).filter(
            SupplierProduct.supplier_id == supplier.id,
            SupplierProduct.free_freight_eligible.isnot(False),
            (SupplierProduct.shipping_source.is_(None)) | (SupplierProduct.shipping_source != "manual"),
        ).update({
            SupplierProduct.base_shipping_charge: payload.default_shipping_charge,
            SupplierProduct.shipping_status: "valid",
            SupplierProduct.shipping_source: "default",
            SupplierProduct.shipping_updated_at: datetime.now(timezone.utc)
        }, synchronize_session=False)

    db.commit()
    db.refresh(supplier)
    count = db.query(SupplierProduct).filter(SupplierProduct.supplier_id == supplier.id).count()

    return SupplierResponse(
        id=supplier.id,
        name=supplier.name,
        adapter_class=supplier.adapter_class,
        is_active=supplier.is_active,
        default_shipping_charge=supplier.default_shipping_charge,
        last_synced_at=supplier.last_synced_at,
        created_at=supplier.created_at,
        updated_at=supplier.updated_at,
        product_count=count
    )

@router.delete("/{supplier_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_supplier(supplier_id: int, db: Session = Depends(get_db), _: object = Depends(require_role("admin"))):
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")
    db.delete(supplier)
    db.commit()
    return None

@router.post("/{supplier_id}/test")
def test_supplier_connection(supplier_id: int, db: Session = Depends(get_db)):
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    # Credentials may live in the database OR in the server's environment (that
    # is where production keeps them, and what syncing uses), so don't refuse up
    # front: the adapter itself raises a clear error when it truly has none.
    service = SyncService(db)
    adapter = service.get_adapter_for_supplier(supplier)
    try:
        success = adapter.test_connection()
        return {"success": success, "message": f"Live connection to {supplier.name} verified successfully."}
    except Exception as exc:
        from app.services.order_checks import explain_error
        raise HTTPException(status_code=400, detail=explain_error(exc, supplier.name)[:500])

@router.post("/{supplier_id}/sync")
def sync_supplier(
    supplier_id: int,
    sync_async: bool = Query(False, description="Whether to queue via Celery or execute immediately"),
    limit: Optional[int] = Query(None, description="Max item count to prefetch before processing"),
    category: Optional[str] = Query(None, description="Category filter to push to fetch layer"),
    brand: Optional[str] = Query(None, description="Brand filter to push to fetch layer"),
    supplier_filter: Optional[str] = Query(None, alias="supplier", description="Supplier name filter"),
    db: Session = Depends(get_db)
):
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    if limit is not None and limit <= 0:
        raise HTTPException(status_code=400, detail="Invalid prefetch filter: limit must be a positive integer greater than 0")

    filters = {}
    if limit is not None:
        filters["limit"] = limit
    if category is not None:
        filters["category"] = category
    if brand is not None:
        filters["brand"] = brand
    if supplier_filter is not None:
        filters["supplier"] = supplier_filter

    if sync_async:
        from app.tasks.sync_tasks import sync_supplier_task
        task = sync_supplier_task.delay(supplier_id)
        return {
            "task_id": task.id,
            "message": f"Sync queued asynchronously for {supplier.name}",
            "supplier_id": supplier.id
        }

    # Synchronous execution for instant frontend response / testing
    service = SyncService(db)
    try:
        result = service.sync_supplier(supplier_id, filters=filters)
        return result
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Sync failed: {str(exc)}")


@router.get("/{supplier_id}/warehouses")
def get_supplier_warehouses(supplier_id: int, db: Session = Depends(get_db)):
    """
    Lists this supplier's known warehouse locations and their aggregate
    stock across all products (Phase 3: multi-warehouse support). Only
    populated for suppliers whose API reports per-location breakdown
    (currently D&H); suppliers reporting only an aggregate quantity
    (e.g. Ingram Micro) will simply show no warehouses here.
    """
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    from app.models.warehouse import Warehouse, WarehouseStock
    from sqlalchemy import func

    warehouses = db.query(Warehouse).filter(Warehouse.supplier_id == supplier_id).all()
    results = []
    for w in warehouses:
        total_stock = db.query(func.sum(WarehouseStock.qty_available)).filter(
            WarehouseStock.warehouse_id == w.id
        ).scalar() or 0
        product_count = db.query(func.count(WarehouseStock.id)).filter(
            WarehouseStock.warehouse_id == w.id,
            WarehouseStock.qty_available > 0,
        ).scalar() or 0
        results.append({
            "id": w.id,
            "code": w.code,
            "name": w.name,
            "is_active": w.is_active,
            "total_stock": int(total_stock),
            "products_in_stock": product_count,
        })

    return {"supplier_id": supplier_id, "supplier_name": supplier.name, "warehouses": results}
