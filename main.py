import os
from typing import List, Literal, Optional
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

load_dotenv()
app = FastAPI(title="OrderSpeak AI API")


class OrderItemInput(BaseModel):
    sku: str = Field(..., min_length=1)
    quantity: int = Field(..., ge=1)
    unit: Literal["carton", "unit"] = "carton"


class CreateOrderRequest(BaseModel):
    retailer_id: str = "11111111-1111-1111-1111-111111111111"
    retailer_name_snapshot: str = "Madina Kiryana Store"
    message_text: Optional[str] = None
    items: List[OrderItemInput] = Field(..., min_length=1)


class UpdateOrderStatusRequest(BaseModel):
    status: Literal["draft", "needs_clarification", "ready"]


def get_db_connection():
    db_url = os.getenv("DATABASE_URL")
    return psycopg.connect(db_url, connect_timeout=5, row_factory=dict_row)


@app.get("/health/db")
def db_health():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select count(*) as total from products;")
                products_count = cur.fetchone()["total"]
        return {"status": "ok", "products_count": products_count}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


@app.get("/products")
def list_products(
    q: Optional[str] = Query(default=None, description="Search by name or SKU"),
    limit: int = Query(default=20, ge=1, le=250),
):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                if q:
                    pattern = f"%{q.strip()}%"
                    cur.execute(
                        """
                        select
                          id, sku, name, pack_size, units_per_carton,
                          wholesale_carton_price, available_units
                        from products
                        where name ilike %s or sku ilike %s
                        order by name asc
                        limit %s;
                        """,
                        (pattern, pattern, limit),
                    )
                else:
                    cur.execute(
                        """
                        select
                          id, sku, name, pack_size, units_per_carton,
                          wholesale_carton_price, available_units
                        from products
                        order by name asc
                        limit %s;
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()
        return {"count": len(rows), "products": rows}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/orders")
def list_orders(
    status: Optional[str] = Query(default=None, description="Filter by order status (e.g. draft, ready)"),
    limit: int = Query(default=20, ge=1, le=100),
):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                if status:
                    cur.execute(
                        """
                        select
                          id, retailer_id, conversation_id, status, revision,
                          total, retailer_name_snapshot, confirmed_at, created_at
                        from orders
                        where status = %s
                        order by created_at desc
                        limit %s;
                        """,
                        (status.strip(), limit),
                    )
                else:
                    cur.execute(
                        """
                        select
                          id, retailer_id, conversation_id, status, revision,
                          total, retailer_name_snapshot, confirmed_at, created_at
                        from orders
                        order by created_at desc
                        limit %s;
                        """,
                        (limit,),
                    )
                orders = cur.fetchall()

                for order in orders:
                    cur.execute(
                        """
                        select
                          id, product_id, quantity, unit, base_units,
                          sku_snapshot, name_snapshot, pack_snapshot,
                          unit_price, line_total
                        from order_items
                        where order_id = %s
                        order by created_at asc;
                        """,
                        (order["id"],),
                    )
                    order["items"] = cur.fetchall()

        return {"count": len(orders), "orders": orders}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    select
                      id, retailer_id, conversation_id, status, revision,
                      total, retailer_name_snapshot, confirmed_at, created_at
                    from orders
                    where id = %s;
                    """,
                    (order_id,),
                )
                order = cur.fetchone()
                if not order:
                    raise HTTPException(status_code=404, detail="Order not found")

                cur.execute(
                    """
                    select
                      id, product_id, quantity, unit, base_units,
                      sku_snapshot, name_snapshot, pack_snapshot,
                      unit_price, line_total
                    from order_items
                    where order_id = %s
                    order by created_at asc;
                    """,
                    (order_id,),
                )
                order["items"] = cur.fetchall()
        return order
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/orders", status_code=201)
def create_order(payload: CreateOrderRequest):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    select id
                    from conversations
                    where retailer_id = %s
                    limit 1;
                    """,
                    (payload.retailer_id,),
                )
                existing_conv = cur.fetchone()
                if existing_conv:
                    conversation_id = existing_conv["id"]
                else:
                    cur.execute(
                        """
                        insert into conversations (retailer_id)
                        values (%s)
                        returning id;
                        """,
                        (payload.retailer_id,),
                    )
                    conversation_id = cur.fetchone()["id"]

                if payload.message_text:
                    cur.execute(
                        """
                        insert into messages (conversation_id, sender_id, kind, text, client_message_id)
                        values (%s, %s, 'text', %s, %s);
                        """,
                        (
                            conversation_id,
                            payload.retailer_id,
                            payload.message_text,
                            f"api-{conversation_id}",
                        ),
                    )

                prepared_items = []
                order_total = 0.0

                for item in payload.items:
                    cur.execute(
                        """
                        select
                          id, sku, name, pack_size, units_per_carton,
                          wholesale_carton_price, available_units
                        from products
                        where sku = %s;
                        """,
                        (item.sku.strip(),),
                    )
                    prod = cur.fetchone()
                    if not prod:
                        raise HTTPException(status_code=404, detail=f"Product SKU not found: {item.sku}")

                    carton_price = float(prod["wholesale_carton_price"])
                    units_per_carton = int(prod["units_per_carton"] or 1)

                    if item.unit == "carton":
                        unit_price = carton_price
                        base_units = item.quantity * units_per_carton
                    else:
                        unit_price = round(carton_price / units_per_carton, 2)
                        base_units = item.quantity

                    line_total = round(unit_price * item.quantity, 2)
                    order_total = round(order_total + line_total, 2)

                    prepared_items.append(
                        (
                            prod["id"],
                            item.quantity,
                            item.unit,
                            base_units,
                            prod["sku"],
                            prod["name"],
                            prod["pack_size"],
                            unit_price,
                            line_total,
                            1,
                            prod["available_units"],
                        )
                    )

                cur.execute(
                    """
                    insert into orders (retailer_id, conversation_id, status, total, retailer_name_snapshot)
                    values (%s, %s, 'draft', %s, %s)
                    returning id, status, total, retailer_name_snapshot, created_at;
                    """,
                    (
                        payload.retailer_id,
                        conversation_id,
                        order_total,
                        payload.retailer_name_snapshot,
                    ),
                )
                order_row = cur.fetchone()

                for p_item in prepared_items:
                    cur.execute(
                        """
                        insert into order_items (
                          order_id, product_id, quantity, unit, base_units,
                          sku_snapshot, name_snapshot, pack_snapshot,
                          unit_price, line_total, product_version, quoted_available_units
                        )
                        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                        """,
                        (order_row["id"], *p_item),
                    )

            conn.commit()

        return {
            "status": "created",
            "order_id": order_row["id"],
            "conversation_id": conversation_id,
            "order_status": order_row["status"],
            "total": order_row["total"],
            "items_count": len(prepared_items),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.patch("/orders/{order_id}/status")
def update_order_status(order_id: str, payload: UpdateOrderStatusRequest):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    update orders
                    set status = %s,
                        confirmed_at = case when %s = 'ready' then now() else confirmed_at end,
                        updated_at = now()
                    where id = %s
                    returning id, status, confirmed_at, updated_at;
                    """,
                    (payload.status, payload.status, order_id),
                )
                updated = cur.fetchone()
                if not updated:
                    raise HTTPException(status_code=404, detail="Order not found")
            conn.commit()
        return {"status": "updated", "order": updated}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))