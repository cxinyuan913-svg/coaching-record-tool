"""行事曆同步的維運指令，在 VPS 的容器裡執行（見 GOOGLE_CALENDAR.md）：

    docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync status
    ... python -m app.calendar_sync adopt            # 試跑：只列出會怎麼接手，不寫入
    ... python -m app.calendar_sync adopt --apply    # 實際接手（模式必須是 dry_run）
    ... python -m app.calendar_sync sync --deep [--dry-run]

本機沒有金鑰檔、模式預設 off，這些指令在本機只會回報設定錯誤，不會連線 Google。
"""
import argparse
import sys

from app import models
from app.calendar_sync.config import CalendarConfigError, load_config
from app.database import SessionLocal


def _status(config) -> int:
    print(f"模式：{config.mode}")
    print(f"行事曆：{'測試行事曆' if config.is_test_calendar else '正式「羽球課表」'}（{config.calendar_id}）")
    print(f"金鑰檔：{'存在' if config.key_file.is_file() else '不存在'}（{config.key_file.name}）")
    with SessionLocal() as db:
        links = db.query(models.CalendarEventLink).filter(models.CalendarEventLink.calendar_id == config.calendar_id)
        print(f"對應表：共 {links.count()} 筆，錯誤 {links.filter(models.CalendarEventLink.status == 'error').count()} 筆")
        for run in db.query(models.CalendarSyncRun).order_by(models.CalendarSyncRun.id.desc()).limit(5):
            print(f"  {run.started_at:%Y-%m-%d %H:%M:%S} {run.kind:8} {run.mode:7} {'成功' if run.ok else '失敗'} "
                  f"新增{run.created} 更新{run.updated} 刪除{run.deleted} 失敗{run.failed}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.calendar_sync")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="顯示設定與最近同步紀錄（不連線 Google）")
    p_sync = sub.add_parser("sync", help="立即同步一次")
    p_sync.add_argument("--deep", action="store_true", help="深層對帳（實際讀 Google 比對）")
    p_sync.add_argument("--dry-run", action="store_true", help="只列出會做什麼，不寫入")
    p_adopt = sub.add_parser("adopt", help="接手 Grok 先前同步的事件")
    p_adopt.add_argument("--apply", action="store_true", help="實際寫入（預設只試跑）")
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except CalendarConfigError as exc:
        print(f"設定錯誤：{exc}", file=sys.stderr)
        return 2
    if args.command == "status":
        return _status(config)
    if not config.enabled:
        print("CALENDAR_SYNC_MODE 是 off，不執行", file=sys.stderr)
        return 2

    from app.calendar_sync.client import CalendarApiError, build_client

    try:
        client = build_client(config)
    except (CalendarConfigError, OSError, ValueError) as exc:
        print(f"無法建立 Google 連線：{exc}", file=sys.stderr)
        return 2

    try:
        if args.command == "sync":
            from app.calendar_sync.engine import run_once

            mode = "dry_run" if (args.dry_run or config.dry_run) else "live"
            with SessionLocal() as db:
                ok, _result, message = run_once(db, client, calendar_id=config.calendar_id, mode=mode,
                                                kind="manual", deep=args.deep, force=True)
            print(message)
            return 0 if ok else 1

        from app.calendar_sync.adopt import adopt_existing

        if args.apply and config.mode != "dry_run":
            # live 模式下背景執行緒會同時建立事件，跟接手搶著寫會產生重複；
            # 一定要在 dry_run 模式下接手，完成後再切 live
            print("接手必須在 CALENDAR_SYNC_MODE=dry_run 時執行，完成後再改成 live", file=sys.stderr)
            return 2
        with SessionLocal() as db:
            report = adopt_existing(db, client, config.calendar_id, dry_run=not args.apply)
        for line in report.lines:
            print(line)
        print(report.summary())
        if args.apply:
            print("接手完成。請把 CALENDAR_SYNC_MODE 改成 live 並重新啟動，背景同步會補上還沒有事件的課程。")
        return 0 if report.failed == 0 else 1
    except CalendarApiError as exc:
        print(f"Google API 錯誤：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
