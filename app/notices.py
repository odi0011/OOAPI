from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from . import db, auth

router = APIRouter(prefix="/api/notices")
current = Depends(auth.get_current_user)

def init():
    with db.db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS notices(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          recipient INTEGER REFERENCES users(id) ON DELETE CASCADE,
          kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
          created INTEGER DEFAULT (unixepoch())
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
        INSERT INTO notices(recipient,kind,title,body)
        SELECT id,content_audit,'','' FROM users WHERE content_audit IN ('pending','active')
        AND NOT EXISTS(SELECT 1 FROM notices WHERE recipient=users.id);
        """)

audit_text = {
    'pending': ('内容审计申请','管理员申请开启内容审计。确认后，超管可查看你全部 API Key 的请求、上下文、回复及客户端信息，最长保留 24 小时。'),
    'active': ('内容审计已开启','超管可查看你全部 API Key 的请求、上下文、回复及客户端信息，最长保留 24 小时。'),
    'off': ('内容审计已关闭','此账户不再记录新的审计内容。')
}

@router.get("")
def inbox(user=current):
    uid = user['id']
    with db.db() as conn:
        items = [dict(row) for row in conn.execute("""
            SELECT n.id,kind,title,body,created, r.notice_id IS NULL AS unread
            FROM notices n LEFT JOIN notice_reads r ON r.notice_id=n.id AND r.user_id=?
            WHERE recipient IS NULL OR recipient=? ORDER BY n.id DESC""",(uid,uid))]
    latest = True
    for item in items:
        kind = item['kind']
        if kind in audit_text:
            item['title'],item['body'] = audit_text[kind]
            item['action'] = latest and kind=='pending' and user['content_audit']=='pending'
            latest = False
    return {'items':items}

class Announcement(BaseModel):
    title: str = Field(min_length=1,max_length=60)
    body: str = Field(min_length=1,max_length=2000)

@router.post("")
def publish(data: Announcement,user=current):
    if user['role'] != 'superadmin':
        raise HTTPException(403,'仅超级管理员可发布公告')
    if not data.title.strip() or not data.body.strip():
        raise HTTPException(422,'请填写标题和正文')
    with db.db() as conn:
        conn.execute("INSERT INTO notices(kind,title,body) VALUES('site',?,?)",(data.title.strip(),data.body.strip()))
    return {'ok':True}

@router.post("/read/{notice_id}")
def mark(notice_id:int,all_before:bool=False,user=current):
    uid=user['id']
    with db.db() as conn:
        conn.execute("""INSERT OR IGNORE INTO notice_reads(user_id,notice_id)
            SELECT ?,id FROM notices WHERE (recipient IS NULL OR recipient=?)
            AND (id=? OR (? AND id<?))""",(uid,uid,notice_id,all_before,notice_id))
    return {'ok':True}
