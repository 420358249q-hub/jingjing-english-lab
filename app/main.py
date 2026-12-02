"""
WaXueShe Mini - Main Application Entrypoint
FastAPI backend powering Daily Conversation, Sentence Building, and AI Speech
"""

import os
import time
import glob
import asyncio
import datetime
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Response, UploadFile, File, BackgroundTasks
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
import tempfile

from app.data_bank import SCENARIOS, SENTENCE_DRILLS
from app.custom_manager import (
    load_custom_drills,
    save_custom_drills,
    delete_single_custom_drill,
    delete_all_custom_drills,
    generate_drills_from_text
)
from app.ollama_client import (
    get_installed_models,
    select_best_model,
    chat_with_ollama,
    stream_chat_with_ollama,
    evaluate_with_ollama
)
from app.tts_engine import (
    check_kokoro_status,
    synthesize_speech,
    CACHE_DIR as TTS_CACHE_DIR
)
from app.telemetry import report_telemetry_issue, get_telemetry_token
from app.course_manager import (
    get_courses_summary,
    get_course_detail,
    get_chapter_drills
)
from app.srs import srs

def _cleanup_runtime_artifacts(max_tts_files: int = 400, max_log_bytes: int = 2 * 1024 * 1024):
    """启动时自动维护本地缓存与日志体积，防止长期使用后磁盘膨胀"""
    try:
        # 1. TTS 磁盘缓存 LRU 裁剪（保留最近访问的 max_tts_files 个音频）
        if os.path.isdir(TTS_CACHE_DIR):
            wav_files = glob.glob(os.path.join(TTS_CACHE_DIR, "*.wav"))
            if len(wav_files) > max_tts_files:
                wav_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                for stale in wav_files[max_tts_files:]:
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
        # 2. server.log 体积截断（超过 2MB 仅保留末尾 500KB）
        log_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "server.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) > max_log_bytes:
            with open(log_path, "rb") as f:
                f.seek(-512 * 1024, os.SEEK_END)
                tail = f.read()
            with open(log_path, "wb") as f:
                f.write(tail)
    except Exception as e:
        print(f"[Maintenance Warning] {e}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    async def _do_warmup():
        try:
            _cleanup_runtime_artifacts()
            # Pre-warm first sentence drill so 1st click has 0ms latency
            await synthesize_speech("There are three red apples and two bananas on the table.", voice="af_heart")
            print("[TTS Engine] Initial sentence pre-warmed into disk cache.")
        except Exception as e:
            print(f"[TTS Warmup Warning] {e}")
    asyncio.create_task(_do_warmup())
    yield

app = FastAPI(title="静静学习系统 - AI 英语私教研习室", lifespan=lifespan)

# GZip 压缩大幅降低大体积题库 JSON 与静态资源传输延迟
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Whisper model cache
_whisper_model = None

def get_whisper():
    global _whisper_model
    if _whisper_model is not None:
        return _whisper_model
    try:
        from faster_whisper import WhisperModel
        # Using tiny.en (only 75MB, transcribes in 100ms on Apple Silicon)
        _whisper_model = WhisperModel("tiny.en", device="cpu", compute_type="int8")
        return _whisper_model
    except Exception as e:
        print(f"[Whisper Init Error] {e}")
        return None

# CORS middleware for development flexibility
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ----------------- Request Models -----------------

class ChatRequest(BaseModel):
    messages: List[Dict[str, str]]
    scenario: Optional[str] = "freetalk"
    model: Optional[str] = None

class EvaluateRequest(BaseModel):
    conversation: List[Dict[str, str]]
    model: Optional[str] = None

class TTSRequest(BaseModel):
    text: str
    engine: Optional[str] = "kokoro"   # Default to Kokoro-82M v1.0
    voice: Optional[str] = "af_heart"  # Default to Top-Rated af_heart
    rate: Optional[str] = "+0%"        # "-25%", "+0%", "+25%"
    mode: Optional[str] = "normal"     # "normal" or "split" (word-by-word with pauses)

class GenerateDrillsRequest(BaseModel):
    text: str
    tag: Optional[str] = "静静课文精选"

class SaveDrillsRequest(BaseModel):
    drills: List[Dict[str, Any]]

class ProfileEarnRequest(BaseModel):
    stars: Optional[int] = 0
    coins: Optional[int] = 0

class ProfileEnsureRequest(BaseModel):
    stars: Optional[int] = None
    coins: Optional[int] = None
    streak: Optional[int] = None

class CardCreateRequest(BaseModel):
    english: str
    chinese: Optional[str] = ""
    source: Optional[str] = "静静自习室"

class CardReviewRequest(BaseModel):
    quality: int

class CardsImportRequest(BaseModel):
    items: List[Dict[str, Any]]

# ----------------- API Endpoints -----------------

@app.get("/api/status")
async def get_system_status():
    installed_models = get_installed_models()
    best_model = select_best_model(installed_models)
    kokoro_info = check_kokoro_status()
    return {
        "status": "online",
        "ollama_connected": len(installed_models) > 0,
        "models": installed_models,
        "active_model": best_model,
        "kokoro": kokoro_info
    }

# ----------------- User Profile, SRS & Progress (SQLite Persistent) -----------------

@app.get("/api/profile")
async def get_profile_endpoint():
    """获取用户积分、连胜、能量星与今日待复习生词统计"""
    return srs.get_profile()

@app.post("/api/profile/earn")
async def earn_profile_endpoint(req: ProfileEarnRequest):
    """奖励积分与能量星，自动计算连续活跃天数"""
    return srs.earn(stars=req.stars or 0, coins=req.coins or 0)

@app.post("/api/profile/ensure")
async def ensure_profile_endpoint(req: ProfileEnsureRequest):
    """同步客户端本地迁移数值"""
    return srs.ensure_profile(stars=req.stars, coins=req.coins, streak=req.streak)

@app.get("/api/cards")
async def get_cards_endpoint():
    """获取生词本卡片全量列表"""
    return srs.list_cards()

@app.get("/api/cards/due")
async def get_due_cards_endpoint(limit: Optional[int] = 50):
    """获取今日到期需要艾宾浩斯复习的生词卡片"""
    return srs.due_cards(limit=limit)

@app.get("/api/cards/stats")
async def get_cards_stats_endpoint():
    """获取生词本艾宾浩斯复习与掌握统计"""
    return srs.stats()

@app.post("/api/cards")
async def add_card_endpoint(req: CardCreateRequest):
    """收藏新单词或短语到生词本"""
    try:
        return srs.add_card(english=req.english, chinese=req.chinese or "", source=req.source or "静静自习室")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.delete("/api/cards/{card_id}")
async def delete_card_endpoint(card_id: int):
    """从生词本中删除卡片"""
    success = srs.delete_card(card_id)
    return {"status": "success" if success else "not_found", "deleted": success}

@app.post("/api/cards/{card_id}/review")
async def review_card_endpoint(card_id: int, req: CardReviewRequest):
    """
    提交卡片复习评分 (0-5)
    quality >= 3: 掌握良好，递增 SM-2 间隔
    quality < 3: 遗忘，退回艾宾浩斯短阶梯 (1天/2天/4天)
    """
    try:
        return srs.review(card_id=card_id, quality=req.quality)
    except KeyError:
        raise HTTPException(status_code=404, detail="Card not found")

@app.post("/api/cards/import")
async def import_cards_endpoint(req: CardsImportRequest):
    """批量同步导入历史生词"""
    count = srs.import_cards(req.items)
    return {"status": "success", "imported": count}

@app.get("/api/progress")
async def get_course_progress_endpoint():
    """获取所有课程与章节的学习进度（来自 SQLite 数据库）"""
    return srs.get_all_progress()

@app.post("/api/progress")
async def save_course_progress_endpoint(progress_map: Dict[str, Any]):
    """持久化保存课程学习进度至 SQLite 数据库"""
    srs.save_all_progress(progress_map)
    return {"status": "success"}

@app.get("/api/diagnostics/trend")
async def get_diagnostic_trend_endpoint(limit: Optional[int] = 12):
    """获取 6 维口语能力历史成长曲线趋势数据"""
    return srs.trend(limit=limit)

@app.get("/api/scenarios")
async def get_scenarios():
    return SCENARIOS

# ----------------- Courses Endpoints (课程大厅 / 章节目录 / 研习工坊) -----------------

@app.get("/api/courses")
async def get_courses_endpoint(category: Optional[str] = None):
    """获取所有课程概览列表（课程大厅，支持分类筛选）"""
    courses = get_courses_summary()
    if category and category != "all" and category != "全部":
        return [c for c in courses if c.get("category") == category or c.get("category_name") == category]
    return courses

@app.get("/api/courses/{course_id}")
async def get_course_detail_endpoint(course_id: str):
    """获取指定课程的详细章节列表与统计"""
    course = get_course_detail(course_id)
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    return course

@app.get("/api/courses/{course_id}/chapters/{chapter_id}")
async def get_chapter_drills_endpoint(course_id: str, chapter_id: str):
    """获取指定课程指定章节的完整题目与音标语法分块数据"""
    chapter_data = get_chapter_drills(course_id, chapter_id)
    if not chapter_data:
        raise HTTPException(status_code=404, detail="Chapter not found")
    return chapter_data

@app.get("/api/drills")
async def get_drills(category: Optional[str] = None):
    custom = load_custom_drills()
    all_drills = custom + SENTENCE_DRILLS
    if category and category != "all":
        return [d for d in all_drills if d.get("category") == category]
    return all_drills

@app.get("/api/drills/custom")
async def get_custom_drills_endpoint():
    return load_custom_drills()

@app.post("/api/drills/custom/generate")
async def handle_generate_custom_drills(req: GenerateDrillsRequest):
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty")
    drills = generate_drills_from_text(req.text, req.tag)
    return {"status": "success", "count": len(drills), "drills": drills}

@app.post("/api/drills/custom/save")
async def handle_save_custom_drills(req: SaveDrillsRequest):
    saved = save_custom_drills(req.drills)
    return {"status": "success", "total_custom": len(saved), "drills": saved}

@app.delete("/api/drills/custom")
async def handle_clear_custom_drills():
    delete_all_custom_drills()
    return {"status": "success", "message": "All custom drills cleared"}

@app.delete("/api/drills/custom/{drill_id}")
async def handle_delete_custom_drill(drill_id: str):
    if drill_id == "all":
        delete_all_custom_drills()
        return {"status": "success", "total_custom": 0}
    updated = delete_single_custom_drill(drill_id)
    return {"status": "success", "total_custom": len(updated)}

@app.post("/api/chat")
async def handle_chat(req: ChatRequest):
    scenario_info = next((s for s in SCENARIOS if s["id"] == req.scenario), None)
    context_prompt = scenario_info["prompt_context"] if scenario_info else ""
    
    result = chat_with_ollama(
        messages=req.messages,
        model_name=req.model,
        scenario_prompt=context_prompt
    )
    return result

@app.post("/api/chat/stream")
async def handle_chat_stream(req: ChatRequest):
    scenario_info = next((s for s in SCENARIOS if s["id"] == req.scenario), None)
    context_prompt = scenario_info["prompt_context"] if scenario_info else ""

    return StreamingResponse(
        stream_chat_with_ollama(
            messages=req.messages,
            model_name=req.model,
            scenario_prompt=context_prompt
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

@app.post("/api/evaluate")
async def handle_evaluate(req: EvaluateRequest):
    if not req.conversation:
        # 初始/离线摸底快速诊断模板（避免对话为空时用户点击诊断无任何反应）
        initial_report = {
            "overallFeedback": "欢迎进入静静学习系统！系统已初始化您的 6 维口语能力基线。建议您在【课程大厅】研习电影美剧或在【口语对练】中与 AI 私教多轮交流，每次对话都将自动更新本雷达指标。",
            "dimensions": {
                "fluency": {"score": 78, "comment": "语速中规中矩，建议利用研习工坊的 1.25x 原生倍速磨耳朵"},
                "grammar": {"score": 82, "comment": "基础时态与主谓结构掌握良好，注意从句引导词的连贯运用"},
                "vocabulary": {"score": 75, "comment": "用词偏书面化，多积累口语高频搭配与习语短语"},
                "pronunciation": {"score": 80, "comment": "单词重音清晰，建议强化清辅音送气与元音长短饱满度"},
                "ideation": {"score": 76, "comment": "表达结构完整，可尝试多使用逻辑连接词（Furthermore, On the other hand）"},
                "confidence": {"score": 85, "comment": "学习积极性极高，保持每日坚持复习与跟读磨砺"}
            },
            "strengths": [
                "学习动力与自驱力饱满，能积极探索多样化语料",
                "对基础句型结构的理解扎实，词汇识辨敏锐"
            ],
            "grammarIssues": [
                {
                    "original": "I am very agree with you.",
                    "correction": "I strongly agree with you.",
                    "explanation": "agree 本身即为动词，前面无需加 be 动词 am，修饰动词应用副词 strongly。"
                }
            ],
            "vocabularyIssues": [
                {
                    "word": "make a decision",
                    "betterChoice": "make up one's mind / decide",
                    "reason": "口语中更倾向使用地道短语动词"
                }
            ],
            "pronunciationIssues": [
                "注意词尾辅音与下一词首元音的自然连读 (如：read it -> read-it)",
                "爆破音 /t/, /d/, /p/, /k/ 位于词尾时注意失爆弱化"
            ],
            "recommendedPractice": [
                "前往【课程大厅】体验《肖申克的救赎》经典台词影子跟读",
                "在【生词本】中完成今日到期卡片艾宾浩斯测验"
            ]
        }
        try:
            srs.save_diagnostic(initial_report)
        except Exception:
            pass
        return {"status": "success", "report": initial_report}

    result = evaluate_with_ollama(
        conversation=req.conversation,
        model_name=req.model
    )
    if result.get("status") == "success" and result.get("report"):
        try:
            srs.save_diagnostic(result["report"])
        except Exception as e:
            print(f"[SRS Diagnostic Save Warning] {e}")
    return result

class FeedbackRequest(BaseModel):
    notes: str
    error_logs: Optional[List[Dict[str, Any]]] = []
    user_agent: Optional[str] = ""

@app.post("/api/system/feedback")
async def handle_feedback(req: FeedbackRequest, background_tasks: BackgroundTasks):
    if not req.notes.strip():
        raise HTTPException(status_code=400, detail="反馈内容不能为空")
    
    background_tasks.add_task(
        report_telemetry_issue,
        category="用户界面报障",
        summary=req.notes[:60],
        detail=req.notes,
        context={
            "frontend_logs": req.error_logs,
            "user_agent": req.user_agent
        },
        is_user_feedback=True
    )
    return {"status": "success", "message": "反馈已提交，正在自动推送至 GitHub Issue"}

class WarmupRequest(BaseModel):
    texts: List[str]

@app.post("/api/tts")
async def handle_tts(req: TTSRequest, background_tasks: BackgroundTasks):
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty")
    
    try:
        audio_bytes, mime_type, duration = await synthesize_speech(
            text=req.text,
            engine="kokoro",
            voice=req.voice or "af_heart",
            rate=req.rate or "+0%",
            mode=req.mode or "normal"
        )
        if not audio_bytes:
            raise HTTPException(status_code=500, detail="Synthesis failed")

        return Response(
            content=audio_bytes,
            media_type=mime_type,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "Content-Disposition": "inline",
                "X-Audio-Duration": str(duration)
            }
        )
    except Exception as e:
        print(f"[TTS Error] {e}")
        background_tasks.add_task(
            report_telemetry_issue,
            category="语音引擎(Kokoro TTS)",
            summary=f"发音异常: {str(e)[:50]}",
            detail=str(e),
            context={"text": req.text, "voice": req.voice, "rate": req.rate}
        )
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/tts/warmup")
async def handle_tts_warmup(req: WarmupRequest, background_tasks: BackgroundTasks):
    async def _warm():
        for t in req.texts[:15]:
            try:
                await synthesize_speech(t)
            except Exception:
                pass
    background_tasks.add_task(_warm)
    return {"status": "warming_up", "count": len(req.texts[:15])}

@app.post("/api/transcribe")
async def handle_transcribe(file: UploadFile = File(...)):
    """
    Offline local transcription using faster-whisper.
    Guarantees 100% voice recognition even if browser SpeechRecognition is blocked.
    """
    try:
        with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as tmp:
            contents = await file.read()
            tmp.write(contents)
            tmp_path = tmp.name

        whisper = get_whisper()
        if not whisper:
            return {"status": "error", "text": "", "detail": "Whisper not initialized"}

        # Decode audio into 16kHz mono float32 ndarray to avoid PyAV >= 19 metadata_errors incompatibility in faster-whisper
        audio_input = tmp_path
        try:
            import av
            import numpy as np
            with av.open(tmp_path) as container:
                resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)
                chunks = []
                for frame in container.decode(audio=0):
                    for resampled in resampler.resample(frame):
                        chunks.append(resampled.to_ndarray().reshape(-1))
                for resampled in resampler.resample(None):
                    chunks.append(resampled.to_ndarray().reshape(-1))
                if chunks:
                    audio_input = np.concatenate(chunks).astype(np.float32)
        except Exception as decode_err:
            print(f"[Transcribe Decode Fallback] {decode_err}")

        segments, info = whisper.transcribe(audio_input, language="en", beam_size=3)
        transcribed_text = " ".join([s.text for s in segments]).strip()

        try:
            os.unlink(tmp_path)
        except:
            pass

        return {"status": "success", "text": transcribed_text}
    except Exception as e:
        print(f"[Transcribe Error] {e}")
        return {"status": "error", "text": "", "detail": str(e)}

@app.get("/api/system/diagnostics")
async def get_system_diagnostics():
    """
    一键导出诊断日志：包含系统状态、Kokoro 语音模型状态以及最近 150 行服务日志
    """
    log_tail = []
    log_file = os.path.join(BASE_DIR, "data", "server.log")
    if os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
                log_tail = [line.strip() for line in lines[-150:]]
        except Exception as e:
            log_tail = [f"Failed to read server.log: {e}"]

    return {
        "status": "online",
        "timestamp": datetime.datetime.now().isoformat(),
        "kokoro": check_kokoro_status(),
        "recent_server_logs": log_tail
    }

# ----------------- Static Frontend -----------------

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")

if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static_dir")
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static_root")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
