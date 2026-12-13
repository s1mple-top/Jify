"""会话切换验证用的假模型。

仅由 electron/session-switch-check.js 以子进程方式启动，不参与打包。

按提问内容分三种应答，用于在流式过程中切走会话：
  1. 提问含「审批」且尚无工具结果：先吐几段，再发起一次写文件（需审批）
  2. 已有工具结果：快速收尾（验证后台等审批、切回放行后能跑完）
  3. 其余：慢速长输出 40 段（约 10 秒），足够在回答中途切到别的会话
"""

import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()

SEGMENTS = 40
INTERVAL = 0.25
TARGET = "/tmp/jify-switch-probe.txt"


def _chunk(delta: dict, finish: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-slow",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "slow-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _done() -> str:
    return "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    messages = body.get("messages", [])
    roles = [m.get("role") for m in messages]
    last_user = next(
        (str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"),
        "",
    )
    has_tool_result = "tool" in roles
    want_approval = "审批" in last_user and not has_tool_result

    def stream():
        if has_tool_result:
            for i in range(1, 6):
                yield _chunk({"content": f"审批后第 {i} 段。"})
                time.sleep(0.08)
            yield _chunk({}, "stop")
            yield _done()
            return

        if want_approval:
            for i in range(1, 4):
                yield _chunk({"content": f"审批前第 {i} 段。"})
                time.sleep(0.2)
            yield _chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_switch_write",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps(
                                    {"path": TARGET, "content": "switch probe"}, ensure_ascii=False
                                ),
                            },
                        }
                    ]
                }
            )
            yield _chunk({}, "stop")
            yield _done()
            return

        for i in range(1, SEGMENTS + 1):
            yield _chunk({"content": f"第 {i} 段：后台保活测试。"})
            time.sleep(INTERVAL)
        yield _chunk({}, "stop")
        yield _done()

    return StreamingResponse(stream(), media_type="text/event-stream")


if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MOCK_PORT", "9911")), log_level="warning")
