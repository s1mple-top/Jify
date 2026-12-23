# -*- coding: utf-8 -*-
"""builtin tool — ask_user：向用户发起选择题提问，阻塞等待用户选择。

交互与审批对齐：底部选择器 ↑↓ 选、Enter 确认、Esc 表示拒绝回答。
工具线程只登记请求并阻塞，渲染与按键由主线程在 service_pending_approval 里完成。
"""

import json

from tools.registry import register_tool


@register_tool(
    name="ask_user",
    description=(
        "向用户提问并让用户从给定选项中选择一个回答，阻塞等待用户选择。"
        "在任务进行中遇到必须由用户拍板的决策点（方向选择、需求澄清、风险取舍）时使用。"
        "返回 {\"answered\": true, \"choice\": ..., \"index\": ...} 表示用户已选择；"
        "用户按 Esc 拒绝回答或超时未选时返回 {\"answered\": false, ...}。"
        "用户拒绝回答后不要反复重问，应按自己的最佳判断继续或如实说明阻塞。"
        "能在合理默认下自行推进的事情不要调用本工具。"
        "仅在交互式终端 / Web / 桌面端可用，后台对话等无交互环境会返回不可用错误。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "要向用户提出的问题，一句话说清需要用户决定什么",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "候选项文本列表（2~8 项），用户上下键选择、回车确认",
            },
        },
        "required": ["question", "options"],
    },
)
def ask_user(question: str, options: list) -> str:
    from tools.approval import (
        request_user_choice, UserInputUnavailable, ApprovalBreak,
    )

    if not isinstance(question, str) or not question.strip():
        return json.dumps({"error": "question 不能为空"}, ensure_ascii=False)
    if not isinstance(options, list):
        return json.dumps({"error": "options 必须是字符串列表"}, ensure_ascii=False)
    opts = [str(o).strip() for o in options if str(o).strip()]
    if len(opts) < 2:
        return json.dumps({"error": "options 至少需要 2 个非空选项"}, ensure_ascii=False)
    if len(opts) > 8:
        return json.dumps({"error": "options 最多 8 个选项，请精简后再问"},
                          ensure_ascii=False)

    try:
        idx = request_user_choice(question.strip(), opts)
    except UserInputUnavailable as e:
        return json.dumps({
            "error": f"无法向用户提问：{e}",
            "user_input_unavailable": True,
        }, ensure_ascii=False)
    except ApprovalBreak:
        return json.dumps({
            "answered": False, "declined": True,
            "message": "用户取消了本次提问",
        }, ensure_ascii=False)

    if idx is None or not (0 <= idx < len(opts)):
        return json.dumps({
            "answered": False, "declined": True,
            "message": "用户拒绝回答（Esc）或超时未选择",
        }, ensure_ascii=False)
    return json.dumps({
        "answered": True,
        "choice": opts[idx],
        "index": idx,
    }, ensure_ascii=False)
