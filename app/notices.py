import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from . import db, auth, notice_events

router = APIRouter(prefix="/api/notices")
current = Depends(auth.get_current_user)

# Global announcements are kept slightly idempotent for accidental double
# clicks/retries while still allowing the same text to be republished later.
_ANNOUNCEMENT_DEDUP_SECONDS = 30


def _ensure_columns(conn):
    cols = notice_events.table_columns(conn, "notices")
    for name, ddl in (
        ("expires_at", "INTEGER"),
        ("deleted_at", "INTEGER"),
        ("dedup_key", "TEXT"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE notices ADD COLUMN {name} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS notice_target ON notices(recipient,id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS notice_dedup ON notices(dedup_key) "
        "WHERE dedup_key IS NOT NULL"
    )


def init():
    if db.pg.configured():
        return
    with db.db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS notices(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          recipient INTEGER REFERENCES users(id) ON DELETE CASCADE,
          kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
          created INTEGER DEFAULT (unixepoch()),
          expires_at INTEGER,
          deleted_at INTEGER,
          dedup_key TEXT
        );
        CREATE INDEX IF NOT EXISTS notice_target ON notices(recipient,id);
        CREATE TABLE IF NOT EXISTS notice_reads(
          user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          notice_id INTEGER REFERENCES notices(id) ON DELETE CASCADE,
          PRIMARY KEY(user_id,notice_id)
        );
        CREATE TRIGGER IF NOT EXISTS notice_audit_change AFTER UPDATE OF content_audit ON users
        WHEN NEW.content_audit != OLD.content_audit
        BEGIN
          INSERT INTO notices(recipient,kind,title,body)
          VALUES(NEW.id,NEW.content_audit,'','');
        END;
        """)
        _ensure_columns(conn)
        conn.execute("""
        INSERT INTO notices(recipient,kind,title,body)
        SELECT id,content_audit,'','' FROM users WHERE content_audit IN ('pending','active')
        AND NOT EXISTS(SELECT 1 FROM notices n
                       WHERE n.recipient=users.id AND n.kind=users.content_audit)
        """)

audit_text = {
    'pending': ('内容审计申请','管理员申请开启内容审计。确认后，超管可查看你全部 API Key 的请求、上下文、回复及客户端信息，最长保留 24 小时。'),
    'active': ('内容审计已开启','超管可查看你全部 API Key 的请求、上下文、回复及客户端信息，最长保留 24 小时。'),
    'off': ('内容审计已关闭','此账户不再记录新的审计内容。')
}


def _active_filter(cols, alias="n"):
    parts = []
    args = []
    if "deleted_at" in cols:
        parts.append(f"{alias}.deleted_at IS NULL")
    if "expires_at" in cols:
        parts.append(f"({alias}.expires_at IS NULL OR {alias}.expires_at > ?)")
        args.append(int(time.time()))
    return (" AND " + " AND ".join(parts)) if parts else "", args


@router.get("")
def inbox(user=current, limit: int = 0, offset: int = 0):
    uid = user['id']
    try:
        limit = max(0, int(limit))
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        limit, offset = 0, 0
    if limit:
        limit = min(limit, 500)
    with db.db() as conn:
        cols = notice_events.table_columns(conn, "notices")
        active_sql, active_args = _active_filter(cols)
        sql = f"""
            SELECT n.id,kind,title,body,created, r.notice_id IS NULL AS unread
            FROM notices n LEFT JOIN notice_reads r ON r.notice_id=n.id AND r.user_id=?
            WHERE (n.recipient IS NULL OR n.recipient=?){active_sql}
            ORDER BY n.id DESC"""
        args = [uid, uid, *active_args]
        if limit:
            sql += " LIMIT ? OFFSET ?"
            args.extend([limit, offset])
        items = [dict(row) for row in conn.execute(sql, args)]
        try:
            counts = conn.execute(
                f"""SELECT COUNT(*),
                           COALESCE(SUM(CASE WHEN NOT EXISTS(
                               SELECT 1 FROM notice_reads r
                                WHERE r.user_id=? AND r.notice_id=n.id
                           ) THEN 1 ELSE 0 END),0)
                      FROM notices n
                     WHERE (n.recipient IS NULL OR n.recipient=?){active_sql}""",
                [uid, uid, *active_args],
            ).fetchone()
            total = int(counts[0] or 0)
            unread_count = int(counts[1] or 0)
        except Exception:
            total = len(items)
            unread_count = sum(1 for item in items if item.get("unread"))
    latest = True
    for item in items:
        kind = item['kind']
        if kind in audit_text:
            item['title'], item['body'] = audit_text[kind]
            item['action'] = latest and kind == 'pending' and user.get('content_audit') == 'pending'
            latest = False
    return {'items': items, 'unread_count': unread_count, 'total': total}


def _parse_expiry(value):
    if isinstance(value, bool):
        raise HTTPException(422, '过期时间无效')
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        raise HTTPException(422, '过期时间无效')
    try:
        if text.lstrip('-').isdigit():
            return int(text)
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        raise HTTPException(422, '过期时间无效') from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=db.TZ)
    return int(moment.astimezone(timezone.utc).timestamp())


class Announcement(BaseModel):
    title: str = Field(min_length=1, max_length=60)
    body: str = Field(min_length=1, max_length=2000)
    expires_at: int | float | str | None = None
    expires_in: int | None = Field(default=None, ge=0)
    dedup_key: str | None = Field(default=None, max_length=160)


@router.post("")
def publish(data: Announcement, user=current):
    if user['role'] != 'superadmin':
        raise HTTPException(403, '仅超级管理员可发布公告')
    if not data.title.strip() or not data.body.strip():
        raise HTTPException(422, '请填写标题和正文')
    now = int(time.time())
    expires = None
    if data.expires_at is not None:
        expires = _parse_expiry(data.expires_at)
    if data.expires_in is not None and expires is None:
        expires = now + int(data.expires_in)
    title = data.title.strip()
    body = data.body.strip()
    dedup_key = (data.dedup_key or '').strip() or None
    with db.db() as conn:
        cols = notice_events.table_columns(conn, "notices")
        if dedup_key and "dedup_key" in cols:
            active = ["recipient IS NULL", "kind='site'", "dedup_key=?"]
            dedup_args = [dedup_key]
            if "deleted_at" in cols:
                active.append("deleted_at IS NULL")
            if "expires_at" in cols:
                active.append("(expires_at IS NULL OR expires_at>?)")
                dedup_args.append(now)
            if conn.execute(
                "SELECT 1 FROM notices WHERE " + " AND ".join(active) + " LIMIT 1",
                dedup_args,
            ).fetchone() is not None:
                return {'ok': True}
        elif not dedup_key:
            recent = ["recipient IS NULL", "kind='site'", "title=?", "body=?", "created>=?"]
            if "deleted_at" in cols:
                recent.append("deleted_at IS NULL")
            if conn.execute(
                "SELECT 1 FROM notices WHERE " + " AND ".join(recent) + " LIMIT 1",
                (title, body, now - _ANNOUNCEMENT_DEDUP_SECONDS),
            ).fetchone() is not None:
                return {'ok': True}
        fields = ["recipient", "kind", "title", "body", "created"]
        values = [None, 'site', title, body, now]
        if "expires_at" in cols:
            fields.append("expires_at")
            values.append(expires)
        if "dedup_key" in cols and dedup_key:
            fields.append("dedup_key")
            values.append(dedup_key)
        conn.execute(
            f"INSERT INTO notices({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
            values,
        )
    return {'ok': True}


@router.post("/read-all")
def mark_all(user=current):
    uid = user['id']
    with db.db() as conn:
        cols = notice_events.table_columns(conn, "notices")
        active_sql, active_args = _active_filter(cols)
        conn.execute(
            f"""INSERT OR IGNORE INTO notice_reads(user_id,notice_id)
                SELECT ?, n.id FROM notices n
                WHERE (n.recipient IS NULL OR n.recipient=?){active_sql}""",
            (uid, uid, *active_args),
        )
    return {'ok': True}


@router.post("/read/{notice_id}")
def mark(notice_id: int, all_before: bool = False, user=current):
    uid = user['id']
    with db.db() as conn:
        cols = notice_events.table_columns(conn, "notices")
        active_sql, active_args = _active_filter(cols)
        target = conn.execute(
            f"""SELECT n.id FROM notices n
                WHERE n.id=? AND (n.recipient IS NULL OR n.recipient=?){active_sql}""",
            (notice_id, uid, *active_args),
        ).fetchone()
        if target is None:
            raise HTTPException(404, '通知不存在')
        if all_before:
            conn.execute(
                f"""INSERT OR IGNORE INTO notice_reads(user_id,notice_id)
                    SELECT ?, n.id FROM notices n
                    WHERE (n.recipient IS NULL OR n.recipient=?){active_sql}
                      AND n.id<=?""",
                (uid, uid, *active_args, notice_id),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO notice_reads(user_id,notice_id) VALUES(?,?)",
                (uid, notice_id),
            )
    return {'ok': True}


@router.delete("/{notice_id}")
def delete_notice(notice_id: int, user=current):
    if user['role'] != 'superadmin':
        raise HTTPException(403, '仅超级管理员可删除公告')
    with db.db() as conn:
        cols = notice_events.table_columns(conn, "notices")
        if "deleted_at" not in cols:
            raise HTTPException(404, '公告不存在')
        row = conn.execute(
            """SELECT id FROM notices
                WHERE id=? AND kind='site' AND recipient IS NULL
                  AND deleted_at IS NULL""",
            (notice_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, '公告不存在')
        conn.execute(
            "UPDATE notices SET deleted_at=? WHERE id=?",
            (int(time.time()), notice_id),
        )
    return {'ok': True}
