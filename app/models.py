"""SQLAlchemy ORM models：六張表一次建齊（見 SPEC.md 資料模型）。"""
import enum
from datetime import datetime, date, time

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.timeutil import now_taipei


class Tier(str, enum.Enum):
    """學生等級：新生／朋友／熟客。"""

    NEW = "new"
    FRIEND = "friend"
    REGULAR = "regular"


class PackageStatus(str, enum.Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    EXPIRED = "expired"


class PaymentStatus(str, enum.Enum):
    UNPAID = "unpaid"
    PAID = "paid"


class LessonStatus(str, enum.Enum):
    SCHEDULED = "scheduled"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    LEAVE = "leave"


class BookingStatus(str, enum.Enum):
    NOT_BOOKED = "not_booked"
    BOOKED = "booked"
    FAILED = "failed"


class AdjustmentType(str, enum.Enum):
    HEADCOUNT_DIFF = "headcount_diff"
    VENUE_FEE = "venue_fee"
    VENUE_CHANGE = "venue_change"
    OTHER = "other"


class Student(Base):
    __tablename__ = "students"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    contact: Mapped[str | None] = mapped_column(String(200), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    tier: Mapped[Tier] = mapped_column(Enum(Tier), nullable=False, default=Tier.NEW)

    packages: Mapped[list["Package"]] = relationship(back_populates="student")
    lessons: Mapped[list["Lesson"]] = relationship(back_populates="student")


class Venue(Base):
    __tablename__ = "venues"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    address: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 兩者皆為 NULL 代表「隨時可訂」，訂場檢查時永遠視為已開放
    booking_open_days_before: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    booking_open_time: Mapped[time | None] = mapped_column(Time, nullable=True, default=time(0, 0))
    cancellation_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    lessons: Mapped[list["Lesson"]] = relationship(back_populates="venue")
    packages: Mapped[list["Package"]] = relationship(back_populates="default_venue")


class PriceRule(Base):
    __tablename__ = "price_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    headcount_min: Mapped[int] = mapped_column(Integer, nullable=False)
    headcount_max: Mapped[int] = mapped_column(Integer, nullable=False)
    tier: Mapped[Tier] = mapped_column(Enum(Tier), nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)


class Package(Base):
    __tablename__ = "packages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    session_duration: Mapped[int] = mapped_column(Integer, nullable=False)
    total_sessions: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    remaining_sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    # 堂課費／場地費皆為「每小時」費率；total_price、price_per_session 為依費率與時長算出的結果，非使用者直接輸入
    coach_fee_per_hour: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    venue_fee_per_hour: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    total_price: Mapped[float] = mapped_column(Float, nullable=False)
    price_per_session: Mapped[float] = mapped_column(Float, nullable=False)
    purchased_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    recur_weekday: Mapped[int] = mapped_column(Integer, nullable=False)
    recur_start_time: Mapped[time] = mapped_column(Time, nullable=False)
    default_venue_id: Mapped[int] = mapped_column(ForeignKey("venues.id"), nullable=False)
    status: Mapped[PackageStatus] = mapped_column(
        Enum(PackageStatus), nullable=False, default=PackageStatus.ACTIVE
    )
    payment_status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus), nullable=False, default=PaymentStatus.UNPAID
    )
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 「最後一堂課剩7天」提醒是否已發送過，避免每次排程檢查都重複通知
    ending_reminder_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    student: Mapped["Student"] = relationship(back_populates="packages")
    default_venue: Mapped["Venue"] = relationship(back_populates="packages")
    lessons: Mapped[list["Lesson"]] = relationship(back_populates="package")


class Lesson(Base):
    __tablename__ = "lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    venue_id: Mapped[int] = mapped_column(ForeignKey("venues.id"), nullable=False)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id"), nullable=True)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    duration: Mapped[int] = mapped_column(Integer, nullable=False)
    headcount: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    sequence_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[LessonStatus] = mapped_column(
        Enum(LessonStatus), nullable=False, default=LessonStatus.SCHEDULED
    )
    deduct_session: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    makeup_for_lesson_id: Mapped[int | None] = mapped_column(
        ForeignKey("lessons.id"), nullable=True
    )
    booking_status: Mapped[BookingStatus] = mapped_column(
        Enum(BookingStatus), nullable=False, default=BookingStatus.NOT_BOOKED
    )
    booked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    payment_status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus), nullable=False, default=PaymentStatus.UNPAID
    )
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    revenue_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    # 場地費：代收代付給場館的費用，不算教練收入，不計入收入統計
    venue_fee_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    # 已停用：原本「上課前一小時」逐堂提醒的已發送旗標。2026-10 起改成前一天 18:00
    # 發隔天課程總覽（見 app/scheduler.py），欄位保留不刪，避免動到既有資料表
    hour_reminder_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 由公開預約網站核准申請後建立的課程，記下對方的申請編號；只有這種課才允許
    # 預約網站透過整合端點取消／標記已付款，教練自己排的課預約網站動不到
    source_booking_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    student: Mapped["Student"] = relationship(back_populates="lessons")
    venue: Mapped["Venue"] = relationship(back_populates="lessons")
    package: Mapped["Package | None"] = relationship(back_populates="lessons")
    adjustments: Mapped[list["Adjustment"]] = relationship(back_populates="lesson")


class Adjustment(Base):
    __tablename__ = "adjustments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lesson_id: Mapped[int] = mapped_column(ForeignKey("lessons.id"), nullable=False)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id"), nullable=True)
    type: Mapped[AdjustmentType] = mapped_column(Enum(AdjustmentType), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    settled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    lesson: Mapped["Lesson"] = relationship(back_populates="adjustments")

    @property
    def student_name(self) -> str:
        return self.lesson.student.name

    @property
    def lesson_date(self):
        return self.lesson.date


class VenueArea(Base):
    """場地↔地區對照（例如「竹北」對到某幾個場地），給約課訊息解析功能
    查詢地區時用。一個場地可以對應多個地區字串，教練直接改這張表即可，
    不用改程式碼。全新的表，不影響 Venue 既有欄位。"""

    __tablename__ = "venue_areas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    venue_id: Mapped[int] = mapped_column(ForeignKey("venues.id"), nullable=False)
    area: Mapped[str] = mapped_column(String(50), nullable=False, index=True)

    venue: Mapped["Venue"] = relationship()


class StudentAlias(Base):
    """學生別名（暱稱、不同稱呼方式），給約課訊息解析比對學生姓名用。
    全新的表，不影響 Student 既有欄位。"""

    __tablename__ = "student_aliases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), nullable=False)
    alias: Mapped[str] = mapped_column(String(100), nullable=False, index=True)

    student: Mapped["Student"] = relationship()


class BookingRequestStatus(str, enum.Enum):
    OK = "ok"
    NEEDS_REVIEW = "needs_review"
    NOT_BOOKING = "not_booking"


class BookingRequest(Base):
    """約課訊息解析紀錄：原始訊息、LLM 原始輸出、換算後結果、驗證狀態，
    每次呼叫都留一筆，供之後評測跟除錯用。"""

    __tablename__ = "booking_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    reference_datetime: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    parsed_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[BookingRequestStatus] = mapped_column(
        Enum(BookingRequestStatus), nullable=False, default=BookingRequestStatus.NEEDS_REVIEW
    )
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_taipei)


class VenueTravelTime(Base):
    """場館兩兩之間的固定車程（分鐘），給找空檔排班用（見 spec/scheduling-agent.md）。
    雙向共用一筆，存的時候固定 venue_a_id < venue_b_id；同場館車程視為 0，
    不存在這張表裡。查不到的組合代表「不可銜接」，不要自己猜一個預設值。"""

    __tablename__ = "venue_travel_times"
    __table_args__ = (UniqueConstraint("venue_a_id", "venue_b_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    venue_a_id: Mapped[int] = mapped_column(ForeignKey("venues.id"), nullable=False)
    venue_b_id: Mapped[int] = mapped_column(ForeignKey("venues.id"), nullable=False)
    travel_minutes: Mapped[int] = mapped_column(Integer, nullable=False)


class VenueFeeRate(Base):
    """場館 × 時段的場地費價目表（每小時價），給公開預約網站計算場地費用
    （見 coaching-booking-site 的 spec/booking_flow.md）。同一個場館可以有多筆：
    例如平日白天、平日晚上、假日各一個價。

    weekdays 存逗號分隔的星期（週一=0 … 週日=6），例如 "0,1,2,3,4"。同一個
    場館同一個星期的時段不能重疊（存檔時檢查），計價時才不會有兩個價格。
    """

    __tablename__ = "venue_fee_rates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    venue_id: Mapped[int] = mapped_column(ForeignKey("venues.id"), nullable=False, index=True)
    weekdays: Mapped[str] = mapped_column(String(20), nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    fee_per_hour: Mapped[float] = mapped_column(Float, nullable=False)

    @property
    def weekday_list(self) -> list[int]:
        return [int(d) for d in self.weekdays.split(",") if d != ""]


# ---------- MCP 端點（外部助理）用：OAuth 用戶端、token、寫入紀錄（見 app/mcp_auth.py） ----------


class McpOAuthClient(Base):
    """透過 OAuth 動態註冊進來的 MCP 用戶端。revoked 之後底下所有 token 一起失效；
    跟網頁登入、後台密碼完全獨立，撤銷這裡不影響網頁，改密碼也不影響這裡。"""

    __tablename__ = "mcp_oauth_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    client_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    redirect_uris: Mapped[str] = mapped_column(Text, nullable=False)  # JSON 陣列
    token_endpoint_auth_method: Mapped[str] = mapped_column(String(40), nullable=False)
    # 只存雜湊；公開用戶端（none）沒有 secret
    client_secret_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_taipei)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class McpOAuthToken(Base):
    """發給 MCP 用戶端的 access／refresh token，只存 SHA-256 雜湊、不存明文。"""

    __tablename__ = "mcp_oauth_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # access / refresh
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String(100), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_taipei)


class CalendarEventLink(Base):
    """課程 ↔ Google 行事曆事件的對應（見 app/calendar_sync/、GOOGLE_CALENDAR.md）。

    一堂課在一本行事曆上最多一筆。lesson_id 刻意不設外鍵：課程刪掉之後，這筆
    要留到背景同步把事件刪掉才移除。calendar_id 一起記，從測試行事曆切到正式
    行事曆時，舊的對應自動不再使用。google_event_id 為 NULL 代表第一次建立就
    失敗、事件還不存在（status=error，等重試）。"""

    __tablename__ = "calendar_event_links"
    __table_args__ = (UniqueConstraint("calendar_id", "lesson_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calendar_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    lesson_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    google_event_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # 最後一次成功寫入 Google 的事件內容雜湊；跟目前應有內容一樣就不用再寫
    synced_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 事件目前在 Google 上的開始時間（台灣時間、不帶時區），判斷「過去的事件不動」用
    event_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="ok")  # ok / error
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_taipei)


class CalendarSyncRun(Base):
    """每次行事曆同步的執行紀錄（只留最近幾百筆），網頁上的同步狀態從這裡讀。"""

    __tablename__ = "calendar_sync_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_taipei)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # trigger/periodic/nightly/manual/adopt
    mode: Mapped[str] = mapped_column(String(10), nullable=False)  # dry_run / live
    deep: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    calendar_id: Mapped[str] = mapped_column(String(200), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)


class McpAuditLog(Base):
    """MCP 寫入工具的操作紀錄：誰（用戶端）、什麼時候、呼叫哪個工具、帶什麼參數、結果。"""

    __tablename__ = "mcp_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_taipei)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tool: Mapped[str] = mapped_column(String(60), nullable=False)
    arguments: Mapped[str] = mapped_column(Text, nullable=False)  # JSON
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
