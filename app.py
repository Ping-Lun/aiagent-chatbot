import os
import sqlite3
import google.generativeai as genai
from fastapi import FastAPI, Request, BackgroundTasks, Header
from dotenv import load_dotenv

from linebot.v3.webhook import WebhookParser
from linebot.v3.exceptions import (
    InvalidSignatureError
)
from linebot.v3.messaging import (
    AsyncApiClient,
    AsyncMessagingApi,
    Configuration,
    ReplyMessageRequest,
    TextMessage
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent
)

# 載入環境變數
load_dotenv()

LINE_CHANNEL_SECRET = os.getenv('LINE_CHANNEL_SECRET')
LINE_CHANNEL_ACCESS_TOKEN = os.getenv('LINE_CHANNEL_ACCESS_TOKEN')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY')

if not all([LINE_CHANNEL_SECRET, LINE_CHANNEL_ACCESS_TOKEN, GEMINI_API_KEY]):
    print("Warning: Some environment variables are missing. Please check your .env file.")
else:
    print(f"LINE_CHANNEL_SECRET check: {LINE_CHANNEL_SECRET[:4] if LINE_CHANNEL_SECRET else None}...")
    print(f"LINE_CHANNEL_ACCESS_TOKEN check: {LINE_CHANNEL_ACCESS_TOKEN[:4] if LINE_CHANNEL_ACCESS_TOKEN else None}...")

# 初始化 FastAPI
app = FastAPI()

# 初始化 LINE Bot SDK v3
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
async_api_client = AsyncApiClient(configuration)
line_bot_api = AsyncMessagingApi(async_api_client)
parser = WebhookParser(LINE_CHANNEL_SECRET)

# 初始化 Google Gemini API
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
# 定義備用模型清單 (依照優先順序)
PREFERRED_MODELS = [
    'gemini-2.5-flash',
    'gemini-2.0-flash',
    'gemini-flash-latest',
    'gemini-pro-latest',
    'gemini-pro'
]

# 建立與初始化 SQLite 資料庫
DB_FILE = "users.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            last_message TEXT
        )
    ''')
    conn.commit()
    conn.close()

# 應用程式啟動時初始化資料庫
init_db()


@app.post("/callback")
async def callback(request: Request, x_line_signature: str = Header(None)):
    """
    LINE Webhook 接收端點
    """
    print(">>> 收到 LINE Webhook 請求了！")
    
    if x_line_signature is None:
        # 如果沒有 signature，一樣回傳 200 OK 避免 LINE 重複發送
        print(">>> 錯誤：找不到 X-Line-Signature 標頭")
        return {"status": "ok"}

    body = await request.body()
    body_str = body.decode('utf-8')

    try:
        events = parser.parse(body_str, x_line_signature)
    except InvalidSignatureError as e:
        print(f">>> Invalid signature error: {e}")
        print(f">>> Received Signature: {x_line_signature}")
        print(f">>> Received Body: {body_str}")
        return {"status": "ok"}
    except Exception as e:
        print(f"Error handling webhook: {e}")
        return {"status": "ok"}
        
    for event in events:
        if isinstance(event, MessageEvent) and isinstance(event.message, TextMessageContent):
            await handle_message(event)
            
    # 無論成功或失敗，Webhook 都必須回傳 HTTP 200 OK
    return {"status": "ok"}


async def handle_message(event):
    """
    處理文字訊息事件
    """
    user_id = event.source.user_id
    user_message = event.message.text
    
    # 1. 將使用者的 user_id 與訊息存入/更新至 SQLite
    try:
        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()
        # 使用 INSERT OR REPLACE 來達到存入或更新的效果
        cursor.execute('''
            INSERT INTO users (user_id, last_message)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_message=excluded.last_message
        ''', (user_id, user_message))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Database error: {e}")

    # 2. 將使用者的訊息丟給 Gemini API 進行股票分析，並加入自動切換模型機制
    try:
        prompt = f"作為一位專業的股票分析師，請針對以下訊息進行股票分析：\n\n{user_message}"
        reply_text = None
        
        # 2a. 先嘗試預設的優先模型清單
        for model_name in PREFERRED_MODELS:
            try:
                model = genai.GenerativeModel(model_name)
                response = model.generate_content(prompt)
                reply_text = response.text
                print(f">>> 成功使用模型: {model_name}")
                break
            except Exception as e:
                print(f">>> 模型 {model_name} 失敗: {e}")
                continue
                
        # 2b. 如果優先清單都失敗，動態抓取可用模型清單
        if not reply_text:
            print(">>> 預設模型皆失敗，嘗試動態抓取可用模型...")
            available_models = [m.name for m in genai.list_models() if 'generateContent' in m.supported_generation_methods]
            for model_name in available_models:
                clean_name = model_name.replace('models/', '')
                if clean_name in PREFERRED_MODELS:
                    continue
                try:
                    model = genai.GenerativeModel(model_name)
                    response = model.generate_content(prompt)
                    reply_text = response.text
                    print(f">>> 成功使用動態抓取模型: {model_name}")
                    break
                except Exception as e:
                    print(f">>> 動態模型 {model_name} 失敗: {e}")
                    continue
                    
        if not reply_text:
            raise Exception("所有可用的 Gemini 模型皆測試失敗。")
            
    except Exception as e:
        print(f">>> Gemini API 最終崩潰錯誤: {e}")
        reply_text = "抱歉，目前所有AI模型皆暫時無法使用，請稍後再試。"

    # 3. 將 Gemini 回傳的結果透過 LINE Reply Message API 回傳給使用者
    try:
        await line_bot_api.reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=reply_text)]
            )
        )
    except Exception as e:
        print(f"LINE reply error: {e}")

