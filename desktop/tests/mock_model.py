"""冒烟用的假模型：OpenAI 兼容的流式接口，用于验证工具调用与审批链路。

位于 tests 目录，仅由 scripts/smoke.mjs 以子进程方式启动，不参与打包。

按请求中的消息形态分两步应答：
  1. 尚无工具结果：返回一句话，并发起一次 write_file（该工具需要审批）
  2. 已有工具结果：说明写入完成
"""

import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()

TARGET = "/tmp/jify-desktop-smoke.txt"


def _chunk(delta: dict, finish: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-smoke",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "smoke-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    roles = [m.get("role") for m in body.get("messages", [])]
    has_tool_result = "tool" in roles
    print(f"[mock] roles={roles} has_tool_result={has_tool_result}", flush=True)

    def stream():
        if has_tool_result:
            # 输出足够长，使回答超过一屏，滚动时才能验证锚点贴顶
            yield _chunk({"content": "写入完成。"})
            time.sleep(0.05)
            for i in range(1, 21):
                yield _chunk({"content": f"\n第 {i} 行：桌面端链路正常。"})
                time.sleep(0.02)
            yield _chunk({}, "stop")
        else:
            for piece in ["用户要写文件，", "先确认目标路径。"]:
                yield _chunk({"reasoning_content": piece})
                time.sleep(0.05)
            yield _chunk({"content": "先写一个探针文件。"})
            time.sleep(0.05)
            # 同时下发任务清单：验证 update_todos 在对话流里的内联渲染
            yield _chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_smoke_todo",
                            "type": "function",
                            "function": {
                                "name": "update_todos",
                                "arguments": json.dumps(
                                    {
                                        "todos": [
                                            {
                                                "content": "确认写入路径",
                                                "status": "completed",
                                                "priority": "high",
                                                "id": "1",
                                            },
                                            {
                                                "content": "写入探针文件",
                                                "status": "in_progress",
                                                "priority": "high",
                                                "id": "2",
                                            },
                                            {
                                                "content": "校验写入结果",
                                                "status": "pending",
                                                "priority": "medium",
                                                "id": "3",
                                            },
                                        ]
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        },
                        {
                            "index": 1,
                            "id": "call_smoke_1",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps(
                                    {"path": TARGET, "content": "desktop smoke"}, ensure_ascii=False
                                ),
                            },
                        },
                    ]
                },
                "tool_calls",
            )
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(__import__("os").environ.get("MOCK_PORT", "9911")), log_level="warning")
