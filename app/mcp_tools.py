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
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app import models, schemas
from app.booking_parser.slot_search import SlotSearchNotAllowed, SlotSearchRequest, search_slots
from app.models import LessonStatus, PackageStatus
from app.routers import booking, packages, stats, venues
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
