import os
import json
import sqlitecloud
import logging
from datetime import datetime
from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage, JoinEvent, MemberJoinedEvent
from openai import OpenAI
import httpx
from dotenv import load_dotenv

# 加載 .env 檔案
load_dotenv()

app = Flask(__name__)

# 從環境變數獲取密鑰
CHANNEL_ACCESS_TOKEN = os.getenv("TOKEN")
CHANNEL_SECRET = os.getenv("SECRET")
OPENAI_API_KEY = os.getenv("GPT_KEY")
SQLITE_CLOUD_URL = os.getenv("SQLITE_CLOUD_URL")

token_api = LineBotApi(CHANNEL_ACCESS_TOKEN)
line_handler = WebhookHandler(CHANNEL_SECRET)
custom_client = httpx.Client()
client = OpenAI(api_key=OPENAI_API_KEY, http_client=custom_client)

# 設置 SQLite Cloud 連線
def create_connection():
    return sqlitecloud.connect(SQLITE_CLOUD_URL)

def create_table():
    conn = create_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS linebot_message (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            line_id TEXT,
            category TEXT,
            date TEXT,
            event TEXT,
            notes TEXT,
            location TEXT,
            group_id TEXT,
            group_name TEXT,  -- 新增 group_name 欄位
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS line_groupid (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            line_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            group_name TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

# 儲存訊息到資料庫
def save_message_to_db(line_id, category, parsed_json, group_id=None, group_name=None):
    conn = create_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO linebot_message (line_id, category, date, event, notes, location, group_id, group_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (line_id, category, parsed_json['date'], parsed_json['event'], parsed_json['notes'], parsed_json['location'], group_id, group_name))
    conn.commit()
    conn.close()

# 儲存用戶到群組
def save_user_to_group(line_id, group_id, group_name):
    conn = create_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM line_groupid WHERE line_id = ? AND group_id = ?", (line_id, group_id))
    existing_entry = cursor.fetchone()
    if existing_entry:
        conn.close()
        return False
    cursor.execute("INSERT INTO line_groupid (line_id, group_id, group_name) VALUES (?, ?, ?)", 
                   (line_id, group_id, group_name))
    conn.commit()
    conn.close()
    return True

# 刪除群組紀錄
def delete_group_records(group_id):
    conn = create_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM line_groupid WHERE group_id = ?", (group_id,))
    conn.commit()
    conn.close()

# 分類事件
def classify_event(parsed_json):
    keywords = {
        "活動": ["活動", "會議", "聚會", "演講"],
        "作業": ["作業", "報告", "簡報"],
        "考試": ["考試", "測驗", "期中", "期末"]
    }
    for category, terms in keywords.items():
        if any(term in parsed_json.get("event", "") for term in terms):
            return category
    return "其他"

# 解析文本成 JSON
def convert_to_json_with_date(input_text: str) -> dict:
    now = datetime.now()
    system_prompt = f"""你是一個可以將文字解析成 JSON 的語言模型。
    請依照以下 JSON 格式輸出：
    {{
      "date": "xxx",
      "event": "xxx",
      "notes": "xxx",
      "location": "xxx"
    }}
    今天的日期和時間是 {now.strftime("%Y-%m-%d %H:%M")}，請依據此資訊進行解析。
    """
    user_prompt = f"請將以下文字轉成上述格式：{input_text}"
    response = client.chat.completions.create(
        model="gpt-3.5-turbo",
        messages=[ 
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ],
        temperature=0.0
    )
    try:
        return json.loads(response.choices[0].message.content)
    except json.JSONDecodeError:
        return {"date": "", "event": "", "notes": "", "location": ""}

@app.route("/")
def home():
    return "Hello, this is a LINE Bot for collecting personal messages."

@app.route("/callback", methods=['POST'])
def callback():
    signature = request.headers.get('X-Line-Signature')
    body = request.get_data(as_text=True)
    app.logger.info(f"Request body: {body}")
    try:
        line_handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return 'OK'

@line_handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    line_id = event.source.user_id
    text = event.message.text.strip()
    group_id = event.source.group_id if event.source.type == 'group' else None
    group_name = None  # 預設 group_name 為 None

    if group_id:
        group_summary = token_api.get_group_summary(group_id)
        group_name = group_summary.group_name

    if text == "!add" and group_id:
        if save_user_to_group(line_id, group_id, group_name):
            reply_text = f"已成功登錄你的 Line ID 和群組！"
        else:
            reply_text = f"你早已在資料庫裡了！"
        token_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
        return
    
    if text == "!help" and group_id:
        token_api.reply_message(event.reply_token, TextSendMessage(text=
            f"!ann  公告並記錄訊息\n"
            f"!add  登入你的ID"
        ))
        return

    if text == "!delete" and group_id:
        delete_group_records(group_id)
        token_api.reply_message(event.reply_token, TextSendMessage(text="已刪除所有群組紀錄！"))
        return
    
    if text.startswith("!ann"):
        announcement_text = text[4:].strip()
        if line_id and announcement_text:
            parsed_json = convert_to_json_with_date(announcement_text)
            category = classify_event(parsed_json)
            save_message_to_db(line_id, category, parsed_json, group_id, group_name)  # 傳遞 group_name
            reply_message = (
                f"已記錄以下內容：\n"
                f"類別: {category}\n"
                f"日期: {parsed_json['date']}\n"
                f"事項: {parsed_json['event']}\n"
                f"備註: {parsed_json['notes']}\n"
                f"地點: {parsed_json['location']}"
            )
            token_api.reply_message(event.reply_token, TextSendMessage(text=reply_message))

@line_handler.add(MemberJoinedEvent)
def handle_member_join(event):
    group_id = event.source.group_id
    group_summary = token_api.get_group_summary(group_id)
    group_name = group_summary.group_name
    
    for member in event.joined.members:
        line_id = member.user_id
        save_user_to_group(line_id, group_id, group_name)
    
    token_api.reply_message(event.reply_token, TextSendMessage(text="歡迎你進入群組，接下來我會紀錄你的訊息。"))

# 初始化資料表（僅在部署時執行一次）
create_table()

# Vercel 需要 WSGI 應用程式物件
application = app
