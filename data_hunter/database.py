from datetime import datetime, timezone
from typing import AsyncGenerator

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, JSON, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from data_hunter.config import DB_PATH


class Base(DeclarativeBase):
    pass


class SiteRecord(Base):
    __tablename__ = "sites"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    base_url: Mapped[str] = mapped_column(String(512))
    adapter: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(default=True)
    list_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    selectors: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    tenders: Mapped[list["TenderRecord"]] = relationship(back_populates="site")


class TenderRecord(Base):
    __tablename__ = "tenders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[str] = mapped_column(String(64), ForeignKey("sites.id"))
    title: Mapped[str] = mapped_column(String(512))
    url: Mapped[str] = mapped_column(String(2048), unique=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extracted: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 与 extracted JSON 同步的列，便于查询与确保资金/场景/难点等落库（爬虫+规则+LLM 合并后写入）
    st_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_budget: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_scene: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_difficulty: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_qualification: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_timeline: Mapped[str | None] = mapped_column(Text, nullable=True)
    st_materials: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    site: Mapped["SiteRecord"] = relationship(back_populates="tenders")


def _db_url() -> str:
    return f"sqlite+aiosqlite:///{DB_PATH}"


engine = create_async_engine(
    _db_url(),
    echo=False,
    pool_pre_ping=True,
    pool_size=20,
    max_overflow=40,
    pool_timeout=120,
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@event.listens_for(engine.sync_engine, "connect")
def _sqlite_pragma(dbapi_connection, _):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()


def _migrate_tenders_sqlite(sync_conn) -> None:
    r = sync_conn.execute(text("PRAGMA table_info(tenders)"))
    cols = [row[1] for row in r.fetchall()]
    if "detail_text" not in cols:
        sync_conn.execute(text("ALTER TABLE tenders ADD COLUMN detail_text TEXT"))
    for name in (
        "st_subject",
        "st_budget",
        "st_goal",
        "st_scene",
        "st_difficulty",
        "st_qualification",
        "st_timeline",
        "st_materials",
    ):
        if name not in cols:
            sync_conn.execute(text(f"ALTER TABLE tenders ADD COLUMN {name} TEXT"))


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_tenders_sqlite)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session
