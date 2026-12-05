"""Real-world dbt-labs/jaffle-shop false-positive benchmark test."""

from __future__ import annotations

from bqguard.config import BQGuardConfig
from bqguard.engine.runner import AnalysisEngine
from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata


def test_jaffle_shop_realworld_models_zero_false_positives() -> None:
    """Validate bqguard against compiled SQL models from dbt-labs/jaffle-shop (0 false positives)."""
    catalog = MetadataCatalog(
        tables={
            "jaffle_shop.raw_customers": TableMetadata(name="jaffle_shop.raw_customers", size_gb=0.05),
            "jaffle_shop.raw_orders": TableMetadata(name="jaffle_shop.raw_orders", size_gb=0.25),
            "jaffle_shop.raw_payments": TableMetadata(name="jaffle_shop.raw_payments", size_gb=0.18),
            "jaffle_shop.stg_customers": TableMetadata(name="jaffle_shop.stg_customers", size_gb=0.05),
            "jaffle_shop.stg_orders": TableMetadata(name="jaffle_shop.stg_orders", size_gb=0.25),
            "jaffle_shop.stg_payments": TableMetadata(name="jaffle_shop.stg_payments", size_gb=0.18),
        }
    )

    models = [
        QueryTarget(
            source_path="models/staging/stg_customers.sql",
            model_name="stg_customers",
            source_type="dbt",
            dbt_materialized="view",
            sql="""
            with source as (
                select * from `jaffle_shop.raw_customers`
            ),
            renamed as (
                select
                    id as customer_id,
                    first_name,
                    last_name
                from source
            )
            select * from renamed
            """,
        ),
        QueryTarget(
            source_path="models/staging/stg_orders.sql",
            model_name="stg_orders",
            source_type="dbt",
            dbt_materialized="view",
            sql="""
            with source as (
                select * from `jaffle_shop.raw_orders`
            ),
            renamed as (
                select
                    id as order_id,
                    user_id as customer_id,
                    order_date,
                    status
                from source
            )
            select * from renamed
            """,
        ),
        QueryTarget(
            source_path="models/staging/stg_payments.sql",
            model_name="stg_payments",
            source_type="dbt",
            dbt_materialized="view",
            sql="""
            with source as (
                select * from `jaffle_shop.raw_payments`
            ),
            renamed as (
                select
                    id as payment_id,
                    order_id,
                    payment_method,
                    amount / 100 as amount
                from source
            )
            select * from renamed
            """,
        ),
        QueryTarget(
            source_path="models/customers.sql",
            model_name="customers",
            source_type="dbt",
            dbt_materialized="table",
            sql="""
            with customers as (
                select * from `jaffle_shop.stg_customers`
            ),
            orders as (
                select * from `jaffle_shop.stg_orders`
            ),
            payments as (
                select * from `jaffle_shop.stg_payments`
            ),
            customer_orders as (
                select
                    customer_id,
                    min(order_date) as first_order,
                    max(order_date) as most_recent_order,
                    count(order_id) as number_of_orders
                from orders
                group by 1
            ),
            customer_payments as (
                select
                    orders.customer_id,
                    sum(amount) as total_amount
                from payments
                left join orders on payments.order_id = orders.order_id
                group by 1
            ),
            final as (
                select
                    customers.customer_id,
                    customers.first_name,
                    customers.last_name,
                    customer_orders.first_order,
                    customer_orders.most_recent_order,
                    customer_orders.number_of_orders,
                    customer_payments.total_amount as customer_lifetime_value
                from customers
                left join customer_orders on customers.customer_id = customer_orders.customer_id
                left join customer_payments on customers.customer_id = customer_payments.customer_id
            )
            select * from final
            """,
        ),
        QueryTarget(
            source_path="models/orders.sql",
            model_name="orders",
            source_type="dbt",
            dbt_materialized="table",
            sql="""
            with orders as (
                select * from `jaffle_shop.stg_orders`
            ),
            payments as (
                select * from `jaffle_shop.stg_payments`
            ),
            order_payments as (
                select
                    order_id,
                    sum(case when payment_method = 'credit_card' then amount else 0 end) as credit_card_amount,
                    sum(case when payment_method = 'coupon' then amount else 0 end) as coupon_amount,
                    sum(case when payment_method = 'bank_transfer' then amount else 0 end) as bank_transfer_amount,
                    sum(case when payment_method = 'gift_card' then amount else 0 end) as gift_card_amount,
                    sum(amount) as total_amount
                from payments
                group by 1
            ),
            final as (
                select
                    orders.order_id,
                    orders.customer_id,
                    orders.order_date,
                    orders.status,
                    order_payments.credit_card_amount,
                    order_payments.coupon_amount,
                    order_payments.bank_transfer_amount,
                    order_payments.gift_card_amount,
                    order_payments.total_amount as amount
                from orders
                left join order_payments on orders.order_id = order_payments.order_id
            )
            select * from final
            """,
        ),
    ]

    engine = AnalysisEngine(config=BQGuardConfig(), catalog=catalog)
    summary = engine.analyze_many(models)
    assert summary.passed is True
    assert summary.total_errors == 0
    assert summary.total_warnings == 0
