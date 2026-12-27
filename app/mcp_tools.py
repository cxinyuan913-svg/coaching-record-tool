"""MCP 工具：外部助理能用的每個操作。

原則：一律呼叫既有的路由函式（app/routers/*）與 app/package_logic.py，撞課、扣堂、
請假順延、金額重算都只有一份規則；這裡只負責「把參數整理好、多加 MCP 專屬的
安全限制」：

- 所有建立課程／改時間的操作都強制檢查時段重疊（網頁有幾個入口不檢查，維持原狀）。
- 沒有任何刪除工具；把「請假」改回其他狀態會刪除順延堂，所以擋下。
- 收款只能標記為已收，不能改回未收。

每個工具的輸入用 pydantic 模型描述，同時當作 MCP 的 inputSchema 與參數驗證。
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app import models, schemas
from app.booking_parser.slot_search import SlotSearchNotAllowed, SlotSearchRequest, search_slots
from app.models import AdjustmentType, BookingStatus, LessonStatus, PackageStatus, PaymentStatus, Tier
from app.package_logic import OCCUPYING_STATUSES, describe_lesson_time, find_overlapping_lesson
from app.routers import adjustments, booking, packages, stats, students, venues
from app.routers import lessons as lessons_router
from app.timeutil import now_taipei


class McpToolError(Exception):
    """工具層自己的錯誤（訊息會原樣回給外部助理）。"""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


@dataclass
class Tool:
    name: str
    title: str
    description: str
    model: type[BaseModel]
    func: Callable
    write: bool = False
    idempotent: bool = False


TOOLS: dict[str, Tool] = {}


def tool(name: str, title: str, description: str, model: type[BaseModel], write: bool = False, idempotent: bool = False):
    def decorator(func):
        TOOLS[name] = Tool(name, title, description, model, func, write, idempotent or not write)
        return func

    return decorator


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(Args):
    pass


# ---------- 共用：輸出格式 ----------


def lesson_dict(lesson: models.Lesson) -> dict:
    """一堂課的完整資訊：既有 LessonOut 欄位，再加結束時間、套組名稱、未結清差額。"""
    data = lessons_router._to_out(lesson).model_dump()
    start = datetime.combine(lesson.date, lesson.start_time)
    data["end_time"] = (start + timedelta(minutes=lesson.duration)).time()
    data["package_name"] = lesson.package.name if lesson.package_id else None
    data["is_makeup"] = lesson.makeup_for_lesson_id is not None
    data["unsettled_adjustments_total"] = round(
        sum(a.amount for a in lesson.adjustments if not a.settled), 2
    )
    return data


def adjustment_dict(adjustment: models.Adjustment) -> dict:
    return schemas.AdjustmentOut.model_validate(adjustment).model_dump()


def _get(db: Session, model, obj_id: int, label: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise McpToolError(f"{label}不存在（id={obj_id}）")
    return obj


def _ensure_no_overlap(db: Session, day: date, start: time, duration: int, exclude_lesson_id: int | None = None):
    """MCP 一律檢查教練時段重疊（不分場館），跟批次排課、請假順延用的是同一個函式。"""
    existing = find_overlapping_lesson(db, day, start, duration, exclude_lesson_id=exclude_lesson_id)
    if existing is not None:
        raise McpToolError(
            f"{day.isoformat()} {start:%H:%M} 起 {duration} 分鐘跟 {existing.student.name} "
            f"{describe_lesson_time(existing)} 的課重疊（課程 id={existing.id}），沒有建立或修改任何資料"
        )


# ======================= 唯讀工具 =======================


@tool(
    "list_venues",
    "列出場館",
    "列出所有場館（id、名稱、地址、訂場開放規則）。建立課程需要 venue_id 時先用這個查。",
    NoArgs,
)
def list_venues(db: Session, args: NoArgs):
    return {"venues": [schemas.VenueOut.model_validate(v) for v in venues.list_venues(db)]}


class ListStudentsArgs(Args):
    name_contains: str | None = Field(None, description="只列出姓名包含這段文字的學生")
    include_packages: bool = Field(True, description="是否附上每位學生的套組")
    package_status: PackageStatus | None = Field(
        None, description="只附上這個狀態的套組：active（進行中）／completed（已用完）／expired"
    )


@tool(
    "list_students",
    "列出學生與套組",
    "列出學生（id、姓名、聯絡方式、身份別 tier）與他們的套組："
    "剩餘堂數 remaining_sessions、可再排堂數 available_sessions、總價 total_price、"
    "每小時教練費／場地費、付款狀態 payment_status、套組狀態。",
    ListStudentsArgs,
)
def list_students(db: Session, args: ListStudentsArgs):
    query = db.query(models.Student)
    if args.name_contains:
        query = query.filter(models.Student.name.contains(args.name_contains))
    result = []
    for student in query.order_by(models.Student.id):
        data = schemas.StudentOut.model_validate(student).model_dump()
        if args.include_packages:
            data["packages"] = packages.list_packages(student_id=student.id, status=args.package_status, db=db)
        result.append(data)
    return {"students": result}


MAX_LIST_DAYS = 93


class ListLessonsArgs(Args):
    start: date = Field(description="起始日期（含），YYYY-MM-DD")
    end: date = Field(description="結束日期（含），最多查 93 天")
    venue_id: int | None = Field(None, description="只列這個場館")
    student_id: int | None = Field(None, description="只列這位學生")
    status: LessonStatus | None = Field(
        None, description="只列這個狀態：scheduled（排定）／completed（已上完）／leave（請假）／cancelled（取消）"
    )

    @model_validator(mode="after")
    def check_range(self):
        if self.end < self.start:
            raise ValueError("end 不能早於 start")
        if (self.end - self.start).days + 1 > MAX_LIST_DAYS:
            raise ValueError(f"一次最多查 {MAX_LIST_DAYS} 天")
        return self


@tool(
    "list_lessons",
    "依日期列出課程",
    "依日期區間列出課程，可依場館、學生、狀態篩選。每堂包含：學生、場館、日期、開始／結束時間、"
    "狀態、教練費 revenue_amount、場地費 venue_fee_amount、付款狀態 payment_status、"
    "訂場狀態 booking_status（not_booked／booked／failed）、所屬套組（package_id、package_name）、"
    "是否為順延堂 is_makeup、未結清差額 unsettled_adjustments_total。",
    ListLessonsArgs,
)
def list_lessons(db: Session, args: ListLessonsArgs):
    query = db.query(models.Lesson).filter(models.Lesson.date >= args.start, models.Lesson.date <= args.end)
    if args.venue_id is not None:
        query = query.filter(models.Lesson.venue_id == args.venue_id)
    if args.student_id is not None:
        query = query.filter(models.Lesson.student_id == args.student_id)
    if args.status is not None:
        query = query.filter(models.Lesson.status == args.status)
    rows = query.order_by(models.Lesson.date, models.Lesson.start_time).all()
    return {"count": len(rows), "lessons": [lesson_dict(lesson) for lesson in rows]}


class LessonIdArgs(Args):
    lesson_id: int


@tool("get_lesson", "查看一堂課", "查看單堂課的完整資訊，包含掛在這堂上的所有額外費用／差額。", LessonIdArgs)
def get_lesson(db: Session, args: LessonIdArgs):
    lesson = _get(db, models.Lesson, args.lesson_id, "課程")
    data = lesson_dict(lesson)
    data["adjustments"] = [adjustment_dict(a) for a in lesson.adjustments]
    return data


class ListPackagesArgs(Args):
    student_id: int | None = None
    status: PackageStatus | None = Field(None, description="active／completed／expired")


@tool("list_packages", "列出套組", "列出套組（可依學生、狀態篩選），新的在前。", ListPackagesArgs)
def list_packages(db: Session, args: ListPackagesArgs):
    return {"packages": packages.list_packages(student_id=args.student_id, status=args.status, db=db)}


class PackageIdArgs(Args):
    package_id: int


@tool(
    "get_package",
    "查看一個套組",
    "查看套組明細：基本資料與剩餘堂數、底下每一堂課（含請假／取消／順延堂）、尚未結清的差額與合計。",
    PackageIdArgs,
)
def get_package(db: Session, args: PackageIdArgs):
    package = _get(db, models.Package, args.package_id, "套組")
    rows = (
        db.query(models.Lesson)
        .filter(models.Lesson.package_id == package.id)
        .order_by(models.Lesson.date, models.Lesson.start_time)
        .all()
    )
    return {
        "package": packages.get_package(package.id, db),
        "lessons": [lesson_dict(lesson) for lesson in rows],
        "unsettled": packages.get_package_settlement(package.id, db),
    }


@tool(
    "list_unpaid",
    "未收款與未結清差額",
    "列出所有未收款項目：未收款的單堂課、未收款的套組、尚未結清的額外費用／差額，"
    "並依套組加總未結清差額，附上各類合計。",
    NoArgs,
)
def list_unpaid(db: Session, args: NoArgs):
    summary = stats.unpaid_summary(db)
    by_package: dict[int, dict] = {}
    for adj in summary.unsettled_adjustments:
        if adj.package_id is None:
            continue
        entry = by_package.setdefault(adj.package_id, {"package_id": adj.package_id, "total": 0.0, "count": 0})
        entry["total"] = round(entry["total"] + adj.amount, 2)
        entry["count"] += 1
    for entry in by_package.values():
        package = db.get(models.Package, entry["package_id"])
        entry["package_name"] = package.name if package else None
        entry["student_name"] = package.student.name if package else None
    return {
        "unpaid_lessons": [lesson_dict(db.get(models.Lesson, l.id)) for l in summary.unpaid_lessons],
        "unpaid_packages": summary.unpaid_packages,
        "unsettled_adjustments": summary.unsettled_adjustments,
        "unsettled_by_package": list(by_package.values()),
        "totals": {
            "unpaid_lessons_coach_fee": round(sum(l.revenue_amount for l in summary.unpaid_lessons), 2),
            "unpaid_lessons_venue_fee": round(sum(l.venue_fee_amount for l in summary.unpaid_lessons), 2),
            "unpaid_packages_total_price": round(sum(p.total_price for p in summary.unpaid_packages), 2),
            "unsettled_adjustments": round(sum(a.amount for a in summary.unsettled_adjustments), 2),
        },
    }


@tool(
    "list_booking_todo",
    "訂場待辦",
    "今天以後、狀態為排定的課程，依訂場狀況分成三類：need_booking（已開放訂場但還沒訂）、"
    "not_yet_open（還沒到開放訂場時間，附開放時刻）、booked（已訂）。",
    NoArgs,
)
def list_booking_todo(db: Session, args: NoArgs):
    return booking.booking_check(db)


@tool(
    "get_package_message",
    "套組課程訊息",
    "回傳套組頁「課程訊息」一鍵複製的完整文字（付費日期與金額、總時數、每堂上課日期時間、匯款資訊），"
    "跟網頁上複製到的內容完全相同，可直接貼給學生。",
    PackageIdArgs,
)
def get_package_message(db: Session, args: PackageIdArgs):
    return {"package_id": args.package_id, "text": packages.package_message_text(db, args.package_id)}


class FindOpenSlotsArgs(SlotSearchRequest):
    model_config = ConfigDict(extra="forbid")


@tool(
    "find_open_slots",
    "找空檔",
    "跟網頁「找空檔」同一套規則：在日期範圍（最多 31 天）、可上課時段內，找出教練能排進去的時間，"
    "會考慮既有課程與場館間車程。anchored_candidates 是緊接既有課程、最順路的時段；"
    "open_blocks 是其他整段空檔；message 是可以直接傳給學生的文字。",
    FindOpenSlotsArgs,
)
def find_open_slots(db: Session, args: FindOpenSlotsArgs):
    try:
        return search_slots(db, args, now_taipei())
    except SlotSearchNotAllowed as exc:
        raise McpToolError(str(exc)) from exc


@tool(
    "revenue_stats",
    "收入統計",
    "教練費收入統計（已收款的課程＋已結清的差額，不含代收的場地費）：本週、本月、今年、總計，"
    "總計拆成已上完／未上完，並附逐月收入與各學生已收、未收金額。",
    NoArgs,
)
def revenue_stats(db: Session, args: NoArgs):
    return {
        "summary": stats.revenue_stats(db),
        "by_month": stats.revenue_by_month(db),
        "paid_by_student": stats.revenue_by_student(db),
        "unpaid_by_student": stats.unpaid_by_student(db),
    }


@tool(
    "calendar_sync_status",
    "Google 行事曆同步狀態",
    "後台會自動把今天以後的課程單向同步到教練的 Google 行事曆「羽球課表」（課程一有變動就同步，"
    "另有定期與每晚對帳），不需要也不可以由助理另外寫入行事曆。這個工具回傳同步模式、"
    "上次成功時間、寫入失敗等待重試的課程、最近的同步紀錄。",
    NoArgs,
)
def calendar_sync_status(db: Session, args: NoArgs):
    from app.routers.calendar_sync import sync_status

    return sync_status(db)


# ======================= 寫入工具（全部留紀錄、沒有刪除） =======================


class CreateStudentArgs(Args):
    name: str = Field(min_length=1, max_length=100)
    contact: str | None = Field(None, max_length=200, description="聯絡方式（LINE、電話等）")
    note: str | None = None
    tier: Tier = Field(Tier.NEW, description="身份別，影響單堂課預設價格：new（新生）／friend（朋友）／regular（熟客）")


@tool(
    "create_student",
    "新增學生",
    "新增一位學生。同名學生已存在時仍會建立，但回傳 same_name_students 提醒，請先確認是不是同一人。",
    CreateStudentArgs,
    write=True,
)
def create_student(db: Session, args: CreateStudentArgs):
    same_name = db.query(models.Student).filter(models.Student.name == args.name).all()
    created = students.create_student(schemas.StudentCreate(**args.model_dump()), db)
    return {
        "student": schemas.StudentOut.model_validate(created),
        "same_name_students": [schemas.StudentOut.model_validate(s) for s in same_name],
    }


MAX_SESSIONS = 52  # 跟網頁批次排課一樣，純粹防手滑


class CreatePackageArgs(Args):
    student_id: int
    name: str = Field(min_length=1, max_length=100, description="套組名稱，例如「8 堂課程」")
    session_duration: int = Field(ge=15, le=480, description="每堂標準時長（分鐘）")
    coach_fee_per_hour: float = Field(ge=0, description="每小時教練費")
    venue_fee_per_hour: float = Field(0, ge=0, description="每小時場地費（代收代付）")
    purchased_date: date = Field(description="付費／購買日期")
    recur_start_time: time = Field(description="預設上課開始時間 HH:MM（sessions 沒指定時間的堂用這個）")
    default_venue_id: int
    payment_status: PaymentStatus = PaymentStatus.UNPAID
    sessions: list[schemas.PackageSession] = Field(
        [], max_length=MAX_SESSIONS, description="每堂各自的日期＋開始時間；有給就優先用這個"
    )
    session_dates: list[date] = Field(
        [], max_length=MAX_SESSIONS, description="上課日期清單（時間都用 recur_start_time）；堂數＝日期數"
    )
    total_sessions: int | None = Field(
        None, ge=1, le=MAX_SESSIONS,
        description="只在 sessions／session_dates 都沒給時使用：臨時約時間，先開額度、之後用 add_package_lesson 逐堂排",
    )


@tool(
    "create_package",
    "建立套組",
    "建立課程套組並一次排好每一堂（從套組扣堂）。一定會檢查每堂是否跟既有課程時段重疊，"
    "只要有一堂撞課就整個套組都不建立。sessions／session_dates 都不給、改給 total_sessions，"
    "就是「臨時約時間」套組：先開額度，之後用 add_package_lesson 逐堂排。",
    CreatePackageArgs,
    write=True,
)
def create_package(db: Session, args: CreatePackageArgs):
    payload = schemas.PackageCreate(**args.model_dump(), check_conflicts=True)
    created = packages.create_package(payload, db)
    return get_package(db, PackageIdArgs(package_id=created.id))


class AddPackageLessonArgs(Args):
    package_id: int
    date: date
    start_time: time
    duration: int | None = Field(None, ge=15, le=480, description="不給就用套組標準時長")
    venue_id: int | None = Field(None, description="不給就用套組預設場館")


@tool(
    "add_package_lesson",
    "排一堂套組課",
    "在既有套組底下排一堂課（佔用一堂套組額度；金額、收款狀態跟著套組）。"
    "會檢查時段重疊，也會檢查套組是否還有可排的額度（available_sessions）。",
    AddPackageLessonArgs,
    write=True,
)
def add_package_lesson(db: Session, args: AddPackageLessonArgs):
    package = _get(db, models.Package, args.package_id, "套組")
    duration = args.duration or package.session_duration
    _ensure_no_overlap(db, args.date, args.start_time, duration)
    created = lessons_router.create_lesson(
        schemas.LessonCreate(
            student_id=package.student_id,
            venue_id=args.venue_id or package.default_venue_id,
            date=args.date,
            start_time=args.start_time,
            duration=duration,
            package_id=package.id,
        ),
        db,
    )
    return {
        "lesson": lesson_dict(db.get(models.Lesson, created.id)),
        "package": packages.get_package(package.id, db),
    }


class CreateSingleLessonsArgs(Args):
    student_id: int
    venue_id: int
    dates: list[date] = Field(min_length=1, max_length=MAX_SESSIONS, description="一天或多天，同一個時段")
    start_time: time
    duration: int = Field(ge=15, le=480, description="分鐘")
    headcount: int = Field(1, ge=1, le=20)
    revenue_amount: float | None = Field(
        None, ge=0, description="每堂教練費；不給就依學生身份別與人數查價目表"
    )
    venue_fee_amount: float = Field(0, ge=0, description="每堂場地費")


@tool(
    "create_single_lessons",
    "建立單堂課",
    "建立單堂收費的課（不掛套組、不扣堂），可一次建立多天、同一時段。一律建成未收款。"
    "任何一天撞課就整批都不建立，並列出撞到哪幾天。",
    CreateSingleLessonsArgs,
    write=True,
)
def create_single_lessons(db: Session, args: CreateSingleLessonsArgs):
    result = lessons_router.create_lessons_batch(schemas.LessonBatchCreate(**args.model_dump()), db)
    return {
        "created": result.created,
        "lessons": [lesson_dict(db.get(models.Lesson, l.id)) for l in result.lessons],
    }


# 欄位名稱 date 會在類別內遮住 date 型別，後面的欄位改用別名
_Date = date
_Time = time


class UpdateLessonArgs(Args):
    lesson_id: int
    date: _Date | None = None
    start_time: _Time | None = None
    duration: int | None = Field(None, ge=15, le=480)
    venue_id: int | None = None
    headcount: int | None = Field(None, ge=1, le=20)
    status: LessonStatus | None = Field(
        None, description="scheduled（排定）／completed（已上完）／leave（請假）／cancelled（取消）"
    )
    makeup_date: _Date | None = Field(
        None, description="只在把套組課改成 leave 時使用：順延堂日期；不給就排在套組最後一堂的下一週"
    )
    makeup_start_time: _Time | None = Field(None, description="同上，順延堂開始時間；不給就用套組預設時間")


_LESSON_FIELDS = ("date", "start_time", "duration", "venue_id", "headcount")


@tool(
    "update_lesson",
    "修改課程",
    "修改一堂課的日期、時間、時長、場館、人數或狀態。改時間或從取消改回排定時，會檢查時段重疊。"
    "套組課改成 leave（請假）會自動補一堂順延課，回傳 leave_lesson 與新建的 makeup_lesson；"
    "順延時段撞課時會回錯誤，請帶 makeup_date／makeup_start_time 重試。"
    "已經請假的課不能改回其他狀態（會刪除順延堂），請教練在網頁處理。收款請用 mark_paid。",
    UpdateLessonArgs,
    write=True,
)
def update_lesson(db: Session, args: UpdateLessonArgs):
    lesson = _get(db, models.Lesson, args.lesson_id, "課程")
    changes = {k: getattr(args, k) for k in _LESSON_FIELDS if getattr(args, k) is not None}
    new_status = args.status or lesson.status
    has_makeup_args = args.makeup_date is not None or args.makeup_start_time is not None

    if not changes and args.status is None:
        raise McpToolError("沒有要修改的欄位")
    if lesson.status == LessonStatus.LEAVE and new_status != LessonStatus.LEAVE:
        raise McpToolError(
            "這堂已經請假；改回其他狀態會刪除它衍生的順延堂，MCP 不提供這個操作，請教練在網頁上處理"
        )
    if args.venue_id is not None:
        _get(db, models.Venue, args.venue_id, "場館")

    # 套組課請假：走既有的請假順延流程
    if lesson.package_id is not None and new_status == LessonStatus.LEAVE and lesson.status != LessonStatus.LEAVE:
        if changes:
            raise McpToolError("請假時不能同時修改日期、時間等欄位；請分兩次操作")
        result = lessons_router.leave_lesson(
            lesson.id,
            schemas.LessonLeaveRequest(makeup_date=args.makeup_date, makeup_start_time=args.makeup_start_time),
            db,
        )
        return {
            "action": "leave_with_makeup",
            "leave_lesson": lesson_dict(db.get(models.Lesson, result.leave_lesson.id)),
            "makeup_lesson": lesson_dict(db.get(models.Lesson, result.makeup_lesson.id)),
        }
    if has_makeup_args:
        raise McpToolError("makeup_date／makeup_start_time 只在把套組課改成 leave（請假）時使用")

    new_date = changes.get("date", lesson.date)
    new_start = changes.get("start_time", lesson.start_time)
    new_duration = changes.get("duration", lesson.duration)
    time_changed = (new_date, new_start, new_duration) != (lesson.date, lesson.start_time, lesson.duration)
    becomes_occupying = new_status in OCCUPYING_STATUSES and lesson.status not in OCCUPYING_STATUSES
    if new_status in OCCUPYING_STATUSES and (time_changed or becomes_occupying):
        _ensure_no_overlap(db, new_date, new_start, new_duration, exclude_lesson_id=lesson.id)

    payload = schemas.LessonUpdate(
        student_id=lesson.student_id,
        venue_id=changes.get("venue_id", lesson.venue_id),
        date=new_date,
        start_time=new_start,
        duration=new_duration,
        headcount=changes.get("headcount", lesson.headcount),
        payment_status=lesson.payment_status,
        revenue_amount=lesson.revenue_amount,
        venue_fee_amount=lesson.venue_fee_amount,
        status=new_status,
    )
    updated = lessons_router.update_lesson(lesson.id, payload, db)
    return {"action": "updated", "lesson": lesson_dict(db.get(models.Lesson, updated.id))}


class UpdateBookingStatusArgs(Args):
    lesson_id: int
    booking_status: BookingStatus = Field(description="not_booked（未訂）／booked（已訂）／failed（訂場失敗）")


@tool(
    "update_booking_status",
    "更新訂場狀態",
    "更新一堂課的場地預訂狀態；改成 booked 時會記下訂場時間。",
    UpdateBookingStatusArgs,
    write=True,
    idempotent=True,
)
def update_booking_status(db: Session, args: UpdateBookingStatusArgs):
    _get(db, models.Lesson, args.lesson_id, "課程")
    updated = booking.update_booking_status(
        args.lesson_id, schemas.BookingStatusUpdate(booking_status=args.booking_status), db
    )
    return {"lesson": lesson_dict(db.get(models.Lesson, updated.id))}


class CreateAdjustmentArgs(Args):
    lesson_id: int = Field(description="這筆費用掛在哪一堂課（所屬套組由這堂課自動決定）")
    type: AdjustmentType = Field(
        description="venue_fee（場地費差額）／venue_change（換場地差額）／headcount_diff（人數差額）／other（其他）"
    )
    amount: float = Field(description="金額；負數代表退款或折抵")
    note: str | None = Field(None, max_length=500)

    @model_validator(mode="after")
    def non_zero(self):
        if self.amount == 0:
            raise ValueError("amount 不能是 0")
        return self


@tool(
    "create_adjustment",
    "新增額外費用／差額",
    "在某一堂課上新增一筆額外費用或差額（例如場地費差額），建立時為未結清；"
    "之後用 mark_paid（target=adjustment 或 package_settlement）標記結清。",
    CreateAdjustmentArgs,
    write=True,
)
def create_adjustment(db: Session, args: CreateAdjustmentArgs):
    created = adjustments.create_adjustment(schemas.AdjustmentCreate(**args.model_dump()), db)
    return {"adjustment": adjustment_dict(created)}


class MarkPaidArgs(Args):
    target: Literal["package", "lesson", "adjustment", "package_settlement"] = Field(
        description="package：套組已收款（底下每堂一起）／lesson：單堂課已收款（套組課請改用 package）"
        "／adjustment：一筆差額已結清／package_settlement：某套組所有未結清差額一次結清"
    )
    id: int = Field(description="對應的套組 id、課程 id 或差額 id（package_settlement 填套組 id）")


@tool(
    "mark_paid",
    "標記已收款",
    "把套組、單堂課或差額標記為已收款／已結清。只能改成已收，不能改回未收；"
    "已經是已收的項目不會變動（也不會改掉原本的收款日期）。",
    MarkPaidArgs,
    write=True,
    idempotent=True,
)
def mark_paid(db: Session, args: MarkPaidArgs):
    if args.target == "package":
        package = _get(db, models.Package, args.id, "套組")
        if package.payment_status == PaymentStatus.PAID:
            return {"already_paid": True, "package": packages.get_package(package.id, db)}
        updated = packages.update_package_payment(
            package.id, schemas.PackagePaymentUpdate(payment_status=PaymentStatus.PAID), db
        )
        return {"already_paid": False, "package": updated}

    if args.target == "lesson":
        lesson = _get(db, models.Lesson, args.id, "課程")
        if lesson.package_id is not None:
            raise McpToolError(
                f"這堂屬於套組（id={lesson.package_id}），收款狀態跟著套組；請改用 target=package、id={lesson.package_id}"
            )
        if lesson.payment_status == PaymentStatus.PAID:
            return {"already_paid": True, "lesson": lesson_dict(lesson)}
        lessons_router.update_payment_status(
            lesson.id, schemas.LessonPaymentUpdate(payment_status=PaymentStatus.PAID), db
        )
        return {"already_paid": False, "lesson": lesson_dict(db.get(models.Lesson, lesson.id))}

    if args.target == "adjustment":
        adjustment = _get(db, models.Adjustment, args.id, "差額紀錄")
        if adjustment.settled:
            return {"already_paid": True, "adjustment": adjustment_dict(adjustment)}
        settled = adjustments.settle_adjustment(adjustment.id, db)
        return {"already_paid": False, "adjustment": adjustment_dict(settled)}

    # package_settlement
    _get(db, models.Package, args.id, "套組")
    result = packages.settle_package(args.id, db)
    return {"settled_count": len(result.adjustments), "settled": result}
