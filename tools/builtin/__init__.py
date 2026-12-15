# -*- coding: utf-8 -*-
"""内置工具聚合 — 导入即注册到 registry"""

# @register_tool 装饰器，自动注册所有工具
from tools.builtin.exec_tool import exec_tool
from tools.builtin.file_tools import read_file, write_file
from tools.builtin.patch_file import patch_file
from tools.builtin.load_skill import load_skill
from tools.builtin.static_analysis import static_analysis
from tools.builtin.code_sandbox import code_sandbox
# from tools.builtin.p2p_tools import p2p_send, get_all_peer_names    # P2P tools 暂时注销 Jify间的交互一期暂时不上
from tools.builtin.mcp_tools import mcp_reload, mcp_list
from tools.builtin.skill_create import skill_create
from tools.builtin.skill_experience import skill_experience_add
from tools.builtin.vuln_verify import vuln_verify
# from tools.builtin.workflow_tool import run_workflow # workflow 暂时摒弃
from tools.builtin.subagent import subagent_run
from tools.builtin.team_tools import team_delegate, team_broadcast, team_delegate_parallel, team_status, team_collect, team_add_worker, team_remove_worker, team_assign_squad, team_leave_squad, team_disband_squad, team_message, team_post, team_wait, team_delegate_async, team_wait_any, team_read, pivot_register
# 攻击树工具暂时注销：树本身（attack_tree.py）保留，之后改成挂在 team 小队上，
# 由 team_broadcast(tree=True) 驱动，不再需要这套独立 leader + 自动推进的实现。
# from tools.builtin.attack_tools import (attack_solve, attack_solve_batch,
#                                         attack_status, attack_stop)
# 建队入口保留：只负责拉起渗透小队（建人 + 开树），不含推进逻辑。
from tools.builtin.attack_squad_tool import attack_squad, attack_squad_destroy
from tools.builtin.todo_tool import update_todos
from tools.builtin.session_search import session_search
# from tools.builtin.memory_tool import memory_search    # 长期记忆暂不启用
