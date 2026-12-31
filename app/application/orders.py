from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.application.views import order_view
from app.domain.models import Order
from app.errors import not_found
from app.schemas import OrderView


class OrderReadService:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.sf = session_factory

    def list_orders(self, user_id: str) -> list[OrderView]:
        with self.sf() as session:
            orders = session.scalars(
                select(Order).where(Order.user_id == user_id).order_by(Order.order_id)
            ).all()
            return [order_view(session, order) for order in orders]

    def get_order(self, user_id: str, order_id: str) -> OrderView:
        with self.sf() as session:
            order = session.scalar(
                select(Order).where(Order.order_id == order_id, Order.user_id == user_id)
            )
            if order is None:
                raise not_found("订单不存在")
            return order_view(session, order)
