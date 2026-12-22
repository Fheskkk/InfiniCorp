#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本地音频转写成 Markdown 文稿与分段 JSON 的命令行工具。

只使用 Python 标准库，读取公司资源注入的环境变量：
  ASR_API_KEY      必填，DashScope 语音服务密钥
  ASR_BASE_URL     可选，默认 https://dashscope.aliyuncs.com/api/v1
  ASR_MODEL        可选，默认 qwen-audio-3.1-asr-flash
  ASR_LONG_MODEL   可选，默认 qwen-audio-3.1-asr-flash-filetrans
  ASR_SYNC_MAX_BYTES 可选，小于等于该字节数走同步接口，默认 8MB
  ASR_LONG_TIMEOUT 可选，长录音轮询超时秒数，默认 900

用法：
  python3 tools/asr_transcribe.py uploads/demo.wav \
      --out outputs/demo_转写.md --json outputs/demo_segments.json
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


ASR_BASE_URL = _env("ASR_BASE_URL", "https://dashscope.aliyuncs.com/api/v1").rstrip("/")
ASR_API_KEY = _env("ASR_API_KEY")
ASR_MODEL = _env("ASR_MODEL", "qwen-audio-3.1-asr-flash")
ASR_LONG_MODEL = _env("ASR_LONG_MODEL", "qwen-audio-3.1-asr-flash-filetrans")
SYNC_MAX_BYTES = int(_env("ASR_SYNC_MAX_BYTES", str(8 * 1024 * 1024)) or 8 * 1024 * 1024)
LONG_TIMEOUT = float(_env("ASR_LONG_TIMEOUT", "900") or "900")


class AsrError(RuntimeError):
    """ASR 调用失败（保留可读原因，不包含密钥）。"""


def _http(
    method: str,
    url: str,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 120,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 - 网络错误统一转成可读信息
        raise AsrError(f"请求失败: {exc}") from exc


def _to_int(value) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _segments_from_sentences(sentences: list) -> tuple[list[dict], bool]:
    segments: list[dict] = []
    estimated = False
    for sentence in sentences:
        if not isinstance(sentence, dict):
            continue
        text = str(sentence.get("text") or "").strip()
        if not text:
            continue
        start = _to_int(sentence.get("begin_time"))
        end = _to_int(sentence.get("end_time"))
        if start is None or end is None:
            words = sentence.get("words") or []
            starts = [_to_int(w.get("begin_time")) for w in words if isinstance(w, dict)]
            ends = [_to_int(w.get("end_time")) for w in words if isinstance(w, dict)]
            starts = [v for v in starts if v is not None]
            ends = [v for v in ends if v is not None]
            if start is None and starts:
                start = min(starts)
            if end is None and ends:
                end = max(ends)
        if start is None or end is None:
            estimated = True
            start = start if start is not None else 0
            end = end if end is not None else start
        if end < start:
            end = start
        segments.append({
            "i": len(segments),
            "speaker": sentence.get("speaker_id"),
            "start_ms": int(start),
            "end_ms": int(end),
            "text": text,
        })
    return segments, estimated


def _sync_sentences(data: dict) -> list:
    output = data.get("output") or {}
    inner = output.get("output") if isinstance(output.get("output"), dict) else {}
    for candidate in (output.get("sentence"), inner.get("sentence")):
        if candidate:
            return candidate if isinstance(candidate, list) else [candidate]
    return []


def transcribe_sync(raw_bytes: bytes, filename: str, hint: str = "") -> dict:
    if not ASR_API_KEY:
        raise AsrError("未配置 ASR_API_KEY，请先在项目资源中填写 ASR_API_KEY 与 ASR_BASE_URL")
    fmt = os.path.splitext(filename or "")[1].lstrip(".").lower() or "wav"
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    messages: list[dict] = []
    if hint:
        messages.append({
            "role": "system",
            "content": [{"type": "text", "text": hint}],
        })
    messages.append({
        "role": "user",
        "content": [{
            "type": "input_audio",
            "input_audio": {"data": f"data:audio/{fmt};base64,{encoded}"},
        }],
    })
    body = {
        "model": ASR_MODEL,
        "parameters": {"format": fmt},
        "input": {"messages": messages},
    }
    status, text = _http(
        "POST",
        ASR_BASE_URL + "/services/aigc/multimodal-generation/generation",
        json.dumps(body).encode("utf-8"),
        {"Content-Type": "application/json", "Authorization": "Bearer " + ASR_API_KEY},
        timeout=300,
    )
    if status != 200:
        raise AsrError(f"ASR 同步调用失败（HTTP {status}）：{text[:400]}")
    data = json.loads(text or "{}")
    output = data.get("output") or {}
    inner = output.get("output") if isinstance(output.get("output"), dict) else {}
    sentences = _sync_sentences(data)
    segments, estimated = _segments_from_sentences(sentences)
    plain = ""
    for candidate in (
        inner.get("text"),
        output.get("text"),
        output.get("sentence", {}).get("text") if isinstance(output.get("sentence"), dict) else None,
        inner.get("sentence", {}).get("text") if isinstance(inner.get("sentence"), dict) else None,
    ):
        if candidate:
            plain = str(candidate).strip()
            break
    if not plain and segments:
        plain = "\n".join(item["text"] for item in segments)
    duration = _to_int((data.get("usage") or {}).get("duration")
                       or (output.get("usage") or {}).get("duration"))
    duration_ms = duration * 1000 if duration else (segments[-1]["end_ms"] if segments else 0)
    return {
        "text": plain,
        "segments": segments,
        "duration_ms": int(duration_ms or 0),
        "estimated": bool(estimated),
        "path": "sync",
        "model": ASR_MODEL,
    }


def _get_policy(model: str) -> dict:
    url = f"{ASR_BASE_URL}/uploads?model={model}&action=getPolicy"
    status, text = _http(
        "GET", url, headers={"Authorization": "Bearer " + ASR_API_KEY}, timeout=60
    )
    if status != 200:
        raise AsrError(f"获取上传策略失败（HTTP {status}）：{text[:300]}")
    return json.loads(text)["data"]


def _oss_upload(raw_bytes: bytes, filename: str) -> str:
    policy = _get_policy(ASR_LONG_MODEL)
    object_key = f"{policy['upload_dir']}/{os.path.basename(filename or 'audio.wav')}"
    boundary = "----infini" + uuid.uuid4().hex
    fields = [
        ("OSSAccessKeyId", policy["oss_access_key_id"]),
        ("Signature", policy["signature"]),
        ("policy", policy["policy"]),
        ("key", object_key),
        ("x-oss-object-acl", policy["x_oss_object_acl"]),
        ("x-oss-forbid-overwrite", policy["x_oss_forbid_overwrite"]),
        ("success_action_status", "200"),
        ("x-oss-content-type", "audio/wav"),
    ]
    body = b""
    for key, value in fields:
        body += (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n"
        ).encode("utf-8")
    body += (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{os.path.basename(filename or 'audio.wav')}\"\r\n"
        "Content-Type: audio/wav\r\n\r\n"
    ).encode("utf-8")
    body += raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    status, text = _http(
        "POST",
        policy["upload_host"],
        body,
        {"Content-Type": "multipart/form-data; boundary=" + boundary},
        timeout=600,
    )
    if status not in (200, 204):
        raise AsrError(f"上传音频到 OSS 失败（HTTP {status}）：{text[:300]}")
    return "oss://" + object_key


def _filetrans_submit(raw_bytes: bytes, filename: str, vocabulary: dict | None) -> str:
    file_url = _oss_upload(raw_bytes, filename)
    params: dict = {
        "channel_id": [0],
        "enable_words": False,
        "diarization_enabled": True,
    }
    if vocabulary:
        params["vocabulary"] = {str(k): int(v) for k, v in vocabulary.items()}
    payload = {
        "model": ASR_LONG_MODEL,
        "input": {"file_urls": [file_url]},
        "parameters": params,
    }
    status, text = _http(
        "POST",
        ASR_BASE_URL + "/services/audio/asr/transcription",
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        {
            "Authorization": "Bearer " + ASR_API_KEY,
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
            "X-DashScope-OssResourceResolve": "enable",
        },
        timeout=60,
    )
    if status != 200:
        raise AsrError(f"提交长录音任务失败（HTTP {status}）：{text[:400]}")
    return json.loads(text)["output"]["task_id"]


def _join_transcripts(doc: dict) -> dict:
    parts: list[str] = []
    segments: list[dict] = []
    duration_ms = 0
    props = doc.get("properties") or {}
    original_duration = _to_int(props.get("original_duration_in_milliseconds"))
    if original_duration:
        duration_ms = max(duration_ms, original_duration)
    estimated = False
    for transcript in doc.get("transcripts") or []:
        content_duration = _to_int(transcript.get("content_duration_in_milliseconds"))
        if content_duration:
            duration_ms = max(duration_ms, content_duration)
        sentences = transcript.get("sentences") or transcript.get("sentence") or []
        if isinstance(sentences, dict):
            sentences = [sentences]
        if sentences:
            segs, est = _segments_from_sentences(sentences)
            estimated = estimated or est
            for seg in segs:
                item = dict(seg)
                item["i"] = len(segments)
                segments.append(item)
                speaker = item.get("speaker")
                text = item["text"]
                parts.append(f"说话人{speaker}：{text}" if speaker is not None else text)
        elif transcript.get("text"):
            text = str(transcript["text"]).strip()
            if text:
                parts.append(text)
                segments.append({
                    "i": len(segments),
                    "speaker": None,
                    "start_ms": 0,
                    "end_ms": 0,
                    "text": text,
                })
                estimated = True
    text = "\n".join(part for part in parts if part).strip()
    if not duration_ms and segments:
        duration_ms = max(int(seg.get("end_ms") or 0) for seg in segments)
    return {
        "text": text,
        "segments": segments,
        "duration_ms": int(duration_ms or 0),
        "estimated": bool(estimated),
    }


def _fetch_filetrans_result(output: dict) -> dict:
    url = output.get("transcription_url")
    if not url:
        results = output.get("results") or []
        if results and isinstance(results[0], dict):
            url = results[0].get("transcription_url")
    if not url:
        raise AsrError("长录音任务没有返回 transcription_url")
    status, text = _http("GET", url, timeout=120)
    if status != 200:
        raise AsrError(f"下载长录音转写结果失败（HTTP {status}）")
    return _join_transcripts(json.loads(text or "{}"))


def transcribe_long(raw_bytes: bytes, filename: str, vocabulary: dict | None) -> dict:
    task_id = _filetrans_submit(raw_bytes, filename, vocabulary)
    deadline = time.time() + LONG_TIMEOUT
    while time.time() < deadline:
        status, text = _http(
            "GET",
            ASR_BASE_URL + "/tasks/" + task_id,
            headers={"Authorization": "Bearer " + ASR_API_KEY},
            timeout=60,
        )
        if status != 200:
            raise AsrError(f"查询长录音任务失败（HTTP {status}）：{text[:300]}")
        output = (json.loads(text or "{}").get("output") or {})
        task_status = output.get("task_status")
        if task_status == "SUCCEEDED":
            result = _fetch_filetrans_result(output)
            result.update({"path": "filetrans", "model": ASR_LONG_MODEL})
            return result
        if task_status in ("FAILED", "CANCELED", "UNKNOWN"):
            raise AsrError(
                f"长录音任务失败：{task_status} "
                f"{json.dumps(output, ensure_ascii=False)[:300]}"
            )
        time.sleep(3)
    raise AsrError("长录音任务轮询超时")


def _format_clock(milliseconds: int) -> str:
    total_seconds = max(0, int(milliseconds or 0)) // 1000
    return f"{total_seconds // 3600:02d}:{total_seconds % 3600 // 60:02d}:{total_seconds % 60:02d}"


def _format_clock_ms(milliseconds: int) -> str:
    total_ms = max(0, int(milliseconds or 0))
    total_seconds = total_ms // 1000
    millis = total_ms % 1000
    return (
        f"{total_seconds // 3600:02d}:{total_seconds % 3600 // 60:02d}:"
        f"{total_seconds % 60:02d}.{millis:03d}"
    )


def render_markdown(source: str, result: dict) -> str:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    duration_ms = int(result.get("duration_ms") or 0)
    segments = result.get("segments") or []
    mode = "长录音 filetrans" if result.get("path") == "filetrans" else "同步接口"
    lines = [
        "# 音频转写稿",
        "",
        f"- 源文件：`{source}`",
        f"- 转写时间：{now}",
        f"- 识别方式：{mode}（{result.get('model') or ''}）",
        f"- 时长：{duration_ms / 1000:.1f} 秒（{_format_clock(duration_ms)}）",
        f"- 分段数：{len(segments)}",
        f"- 时间轴是否估算：{'是' if result.get('estimated') else '否'}",
        "",
        "---",
        "",
        "## 转写正文",
        "",
        result.get("text") or "（空）",
        "",
    ]
    if segments:
        lines.extend([
            "## 分段明细",
            "",
            "| 序号 | 开始 | 结束 | 说话人 | 文本 |",
            "| --- | --- | --- | --- | --- |",
        ])
        for seg in segments:
            text = str(seg.get("text") or "").replace("|", "\\|").replace("\n", " ")
            speaker = seg.get("speaker")
            speaker_text = "" if speaker is None else str(speaker)
            lines.append(
                f"| {int(seg.get('i', 0)) + 1} "
                f"| {_format_clock_ms(int(seg.get('start_ms') or 0))} "
                f"| {_format_clock_ms(int(seg.get('end_ms') or 0))} "
                f"| {speaker_text} | {text} |"
            )
    return "\n".join(lines).rstrip() + "\n"


def _parse_words(text: str) -> list[str]:
    words = []
    for part in (text or "").replace("，", ",").replace("、", ",").split(","):
        word = part.strip()
        if word and word not in words:
            words.append(word)
    return words


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="音频转写为 Markdown 文稿与分段 JSON")
    parser.add_argument("audio", help="工作区内的音频路径")
    parser.add_argument("--out", required=True, help="转写稿 Markdown 输出路径")
    parser.add_argument("--json", dest="json_out", default="", help="分段 JSON 输出路径")
    parser.add_argument("--hints", default="", help="可选的专名提示，逗号分隔")
    args = parser.parse_args(argv)

    audio_path = Path(args.audio)
    if not audio_path.is_file():
        print(json.dumps({"ok": False, "error": f"音频文件不存在: {args.audio}"},
                         ensure_ascii=False))
        return 1
    if not ASR_API_KEY:
        print(json.dumps({"ok": False, "error": "未配置 ASR_API_KEY 或 ASR_BASE_URL"},
                         ensure_ascii=False))
        return 1
    raw = audio_path.read_bytes()
    hints = _parse_words(args.hints)
    vocabulary = {word: 4 for word in hints[:150]} if hints else None
    hint_text = "专有名词：" + "、".join(hints) if hints else ""
    try:
        if len(raw) <= SYNC_MAX_BYTES:
            try:
                result = transcribe_sync(raw, audio_path.name, hint=hint_text)
                if not (result.get("text") or "").strip():
                    raise AsrError("同步接口返回空文本")
            except AsrError:
                result = transcribe_long(raw, audio_path.name, vocabulary)
        else:
            result = transcribe_long(raw, audio_path.name, vocabulary)
    except AsrError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(args.audio, result), encoding="utf-8")
    payload = {
        "ok": True,
        "source_file": args.audio,
        "output_file": str(out_path),
        "model": result.get("model"),
        "path": result.get("path"),
        "duration_ms": int(result.get("duration_ms") or 0),
        "estimated": bool(result.get("estimated")),
        "segment_count": len(result.get("segments") or []),
        "text_chars": len(result.get("text") or ""),
        "text": result.get("text") or "",
        "segments": result.get("segments") or [],
    }
    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    summary = {key: value for key, value in payload.items() if key not in ("segments", "text")}
    summary["text_preview"] = (payload["text"] or "")[:200]
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())