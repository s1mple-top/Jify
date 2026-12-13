"""记录请求里 model 字段的假模型，用于验证「空状态选模型」是否真的生效。

仅由 electron/model-check.js 以子进程启动。把每次请求的 model 写进
$MODEL_LOG 指定的文件（一行一个），供测试脚本断言。
"""

import json
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()

LOG = os.environ.get("MODEL_LOG", "/tmp/jify-model-log.txt")


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    model = body.get("model", "")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(model + "\n")

    def stream():
        chunk = {
            "id": "chatcmpl-model",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"content": f"收到，模型 {model}"}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield f"data: {json.dumps({**chunk, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MOCK_PORT", "9911")), log_level="warning")
