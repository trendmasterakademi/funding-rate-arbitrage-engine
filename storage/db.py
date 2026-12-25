from __future__ import annotations

from datetime import datetime

from loguru import logger
from sqlalchemy import (
    Float,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    sessionmaker,
)


class Base(DeclarativeBase):
    pass


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(32), nullable=False)
    entry_timestamp: Mapped[datetime] = mapped_column(nullable=False)
    spot_entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    perp_entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    entry_basis_pct: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    usdt_deployed: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    exit_timestamp: Mapped[datetime | None] = mapped_column(nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    realized_pnl_usdt: Mapped[float | None] = mapped_column(Float, nullable=True)


class FundingLog(Base):
    __tablename__ = "funding_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    position_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(nullable=False)
    rate_8h: Mapped[float] = mapped_column(Float, nullable=False)
    annual_pct: Mapped[float] = mapped_column(Float, nullable=False)
    payment_usdt: Mapped[float] = mapped_column(Float, nullable=False)


class BasisLog(Base):
    __tablename__ = "basis_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(nullable=False)
    spot_price: Mapped[float] = mapped_column(Float, nullable=False)
    perp_price: Mapped[float] = mapped_column(Float, nullable=False)
    basis_pct: Mapped[float] = mapped_column(Float, nullable=False)


class RiskEvent(Base):
    __tablename__ = "risk_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    action_taken: Mapped[str] = mapped_column(Text, nullable=False)


class TradeLog(Base):
    __tablename__ = "trade_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    exchange_type: Mapped[str] = mapped_column(String(16), nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    fee_usdt: Mapped[float] = mapped_column(Float, nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)


def create_db(database_url: str) -> sessionmaker[Session]:
    engine = create_engine(database_url, connect_args={"check_same_thread": False})

    # Enable WAL mode for SQLite — better concurrent read performance
    @event.listens_for(engine, "connect")
    def set_wal(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    Base.metadata.create_all(engine)
    logger.info("Database initialised at {url}", url=database_url)
    return sessionmaker(engine, expire_on_commit=False)


class Database:
    def __init__(self, database_url: str) -> None:
        self._Session = create_db(database_url)

    def session(self) -> Session:
        return self._Session()

    # ------------------------------------------------------------------ #
    # Positions                                                            #
    # ------------------------------------------------------------------ #

    def insert_position(self, position: Position) -> Position:
        with self._Session() as s:
            s.add(position)
            s.commit()
            s.refresh(position)
            logger.info(
                "Position inserted: id={id} symbol={sym}",
                id=position.id,
                sym=position.symbol,
            )
            return position

    def get_open_positions(self) -> list[Position]:
        with self._Session() as s:
            return s.query(Position).filter(Position.status == "open").all()

    def get_position(self, position_id: int) -> Position | None:
        with self._Session() as s:
            return s.get(Position, position_id)

    def close_position(
        self,
        position_id: int,
        exit_reason: str,
        realized_pnl_usdt: float,
    ) -> None:
        with self._Session() as s:
            pos = s.get(Position, position_id)
            if pos:
                pos.status = "closed"
                pos.exit_timestamp = datetime.utcnow()
                pos.exit_reason = exit_reason
                pos.realized_pnl_usdt = realized_pnl_usdt
                s.commit()

    # ------------------------------------------------------------------ #
    # Funding log                                                          #
    # ------------------------------------------------------------------ #

    def insert_funding_log(self, entry: FundingLog) -> None:
        with self._Session() as s:
            s.add(entry)
            s.commit()

    def get_funding_logs(self, position_id: int) -> list[FundingLog]:
        with self._Session() as s:
            return (
                s.query(FundingLog)
                .filter(FundingLog.position_id == position_id)
                .order_by(FundingLog.timestamp)
                .all()
            )

    # ------------------------------------------------------------------ #
    # Basis log                                                            #
    # ------------------------------------------------------------------ #

    def insert_basis_log(self, entry: BasisLog) -> None:
        with self._Session() as s:
            s.add(entry)
            s.commit()

    def get_basis_logs(self, symbol: str, limit: int = 50) -> list[BasisLog]:
        with self._Session() as s:
            return (
                s.query(BasisLog)
                .filter(BasisLog.symbol == symbol)
                .order_by(BasisLog.timestamp.desc())
                .limit(limit)
                .all()
            )

    # ------------------------------------------------------------------ #
    # Risk events                                                          #
    # ------------------------------------------------------------------ #

    def insert_risk_event(self, event: RiskEvent) -> None:
        with self._Session() as s:
            s.add(event)
            s.commit()

    # ------------------------------------------------------------------ #
    # Trade log                                                            #
    # ------------------------------------------------------------------ #

    def insert_trade_log(self, entry: TradeLog) -> None:
        with self._Session() as s:
            s.add(entry)
            s.commit()

    def get_trade_logs(self, symbol: str | None = None) -> list[TradeLog]:
        with self._Session() as s:
            q = s.query(TradeLog)
            if symbol:
                q = q.filter(TradeLog.symbol == symbol)
            return q.order_by(TradeLog.timestamp).all()
