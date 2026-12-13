/**
 * 界面文案。键名扁平，值按语言分组，缺失时回退到 zh。
 *
 * 只放界面自身的文案。模型输出、工具结果、文件名、命令回显属于运行数据，
 * 不进这里、也不翻译。斜杠命令的 name 是协议，同样不翻译，只翻 label。
 */
export type Lang = 'zh' | 'en' | 'ja' | 'ko' | 'ru'

export const LANGS: { id: Lang; label: string }[] = [
  { id: 'zh', label: '中文' },
  { id: 'en', label: 'English' },
  { id: 'ja', label: '日本語' },
  { id: 'ko', label: '한국어' },
  { id: 'ru', label: 'Русский' },
]

type Dict = Record<string, string>

const zh: Dict = {
  'lang.name': '语言',
  'theme.name': '主题',
  'theme.paper': '纸',
  'theme.gray': '灰白',
  'theme.night': '墨夜',
  'app.brandNote': 'Self-Evolving Harness',
  'app.newChat': '新建会话',
  'app.noSessions': '还没有会话',
  'app.sessionUntitled': '新会话',
  'app.deleteSession': '删除会话',
  'app.todosHeading': '本轮任务',
  'app.teamHeading': '协作状态',
  'app.teamEmpty': '当前没有 worker 在跑。',
  'app.teamTools': '次工具',
  'app.summaryHeading': '旁路摘要',
  'app.summaryEmpty': '还没有摘要。每 4 轮对话会把旧轮次折叠进来。',

  'composer.placeholder': '说点什么，或贴一段代码；输入 / 查看命令',
  'composer.send': '发送',
  'composer.stop': '停止',
  'composer.hint': 'Enter 发送 · Shift + Enter 换行 · / 查看命令 · 工具调用需在弹窗里签字',

  'status.idle': '就绪',
  'status.thinking': '思考中',
  'status.outputting': '输出中',
  'status.compressing': '压缩上下文中',
  'status.tool': '调用工具 {name}',
  'status.disconnected': '连接已断开',
  'status.interrupted': '已中断',

  'boot.starting': '正在启动本地内核…',
  'boot.errorTitle': '后端没有起来',
  'boot.noPreload': 'preload 未注入：请通过 Electron 启动桌面端',

  'empty.line': '本地内核已就绪，工具调用要你签字。',
  'empty.ex1': 'Jify，告诉我你都会什么',
  'empty.ex2': 'Jify，帮我分析一份代码吧，帮我梳理下架构',
  'empty.ex3': 'Jify，帮我审计一个系统吧，然后挖掘漏洞',

  'tool.running': '执行中',
  'tool.ok': '完成',
  'tool.error': '失败',
  'tool.expand': '展开 {n} 字',
  'tool.collapse': '收起',

  'code.copy': '复制',
  'code.copied': '已复制',

  'thinking.summary': '思考',
  'thinking.chars': '{n} 字',

  'note.error': '错误',

  'seal.stamp': '待签',
  'seal.request': '请求执行',
  'seal.queued': '后面还有 {n} 个',
  'seal.approve': '放行',
  'seal.reject': '拒绝',
  'seal.allowAll': '本轮全放行',
  'seal.allowAllHint': '本轮后续工具调用不再弹窗，直接放行',
  'seal.break': '中断整轮',

  'msg.unknownCommand': '未知命令：/{name}。输入 / 查看可用命令。',
  'msg.busyClear': '任务运行中，无法清空会话',
  'msg.busyNew': '任务运行中，无法新建会话',
  'msg.busyModel': '任务运行中，无法切换模型',
  'msg.busySwitch': '任务运行中，无法切换会话',
  'msg.busyDelete': '任务运行中，无法删除当前会话',
  'msg.disconnected': '连接已断开',
  'msg.cleared': '对话历史已清除',
  'msg.currentModel': '当前模型：{name}',
  'msg.noModel': '(未配置)',
  'msg.noSessions': '(无历史会话)',
  'msg.resumeUsage': '用法：/resume <session_id>，先用 /sessions 查看',
  'msg.sessionNotFound': '未找到会话：{id}',
  'msg.noSkills': '(无已安装 skill)',
  'msg.skillNoDesc': '(无描述)',
  'msg.skillFailed': '读取 skill 失败：{err}',
  'msg.busyReload': '任务运行中，无法重载配置',
  'msg.configReloaded': '配置已重载：{provider} / {model}（{count} 个会话已更新）',
  'msg.reloadFailed': '重载配置失败：{err}',
  'cmd.refresh_config.label': '重新读取 config.yaml，无需重启',
  'msg.noPrompt': '/{name} 没有对应的提问内容',
  'msg.tokenExpired': 'token 已失效，请重启 Jify',
  'msg.wsClosed': '与本地内核的连接已断开',
  'msg.reconnect': '重新连接',
  'msg.reconnectFailed': '重连失败，内核可能尚未就绪',
  'msg.running': '任务运行中',

  'cmd.help.label': '列出可用命令',
  'cmd.clear.label': '清空当前会话的上下文',
  'cmd.new.label': '开一个新会话',
  'cmd.model.label': '切换模型',
  'cmd.sessions.label': '列出最近的会话',
  'cmd.resume.label': '打开指定会话',
  'cmd.skill.label': '列出已安装的 skill',
  'cmd.jify.label': '分析当前项目并生成 Jify.md',
  'cmd.learn.label': '回顾本次会话并沉淀 skill',
}

const en: Dict = {
  'lang.name': 'Language',
  'theme.name': 'Theme',
  'theme.paper': 'Paper',
  'theme.gray': 'Gray',
  'theme.night': 'Night',
  'app.brandNote': 'Self-Evolving Harness',
  'app.newChat': 'New chat',
  'app.noSessions': 'No conversations yet',
  'app.sessionUntitled': 'New chat',
  'app.deleteSession': 'Delete conversation',
  'app.todosHeading': 'This task',
  'app.teamHeading': 'Team',
  'app.teamEmpty': 'No workers running.',
  'app.teamTools': 'tools',
  'app.summaryHeading': 'Side summary',
  'app.summaryEmpty': 'No summary yet. Old turns get folded in every 4 rounds.',

  'composer.placeholder': 'Type a message, or paste some code; use / for commands',
  'composer.send': 'Send',
  'composer.stop': 'Stop',
  'composer.hint': 'Enter to send · Shift+Enter for newline · / for commands · tool calls need your sign-off',

  'status.idle': 'Ready',
  'status.thinking': 'Thinking',
  'status.outputting': 'Responding',
  'status.compressing': 'Compacting context',
  'status.tool': 'Running {name}',
  'status.disconnected': 'Disconnected',
  'status.interrupted': 'Interrupted',

  'boot.starting': 'Starting the local engine…',
  'boot.errorTitle': "Backend didn't start",
  'boot.noPreload': 'preload missing: launch the desktop app through Electron',

  'empty.line': 'The local engine is ready. Tool calls wait for your sign-off.',
  'empty.ex1': 'Jify, tell me what you can do',
  'empty.ex2': "Jify, help me analyze a codebase and map out its architecture",
  'empty.ex3': 'Jify, help me audit a system and hunt for vulnerabilities',

  'tool.running': 'running',
  'tool.ok': 'done',
  'tool.error': 'failed',
  'tool.expand': 'Show {n} chars',
  'tool.collapse': 'Collapse',

  'code.copy': 'Copy',
  'code.copied': 'Copied',

  'thinking.summary': 'Thinking',
  'thinking.chars': '{n} chars',

  'note.error': 'Error',

  'seal.stamp': 'SIGN',
  'seal.request': 'wants to run',
  'seal.queued': '{n} more queued',
  'seal.approve': 'Approve',
  'seal.reject': 'Reject',
  'seal.allowAll': 'Allow rest of turn',
  'seal.allowAllHint': 'Approve remaining tool calls in this turn without prompting',
  'seal.break': 'Abort turn',

  'msg.unknownCommand': 'Unknown command: /{name}. Type / to see what is available.',
  'msg.busyClear': 'Cannot clear the conversation while a task is running',
  'msg.busyNew': 'Cannot start a new chat while a task is running',
  'msg.busyModel': 'Cannot switch model while a task is running',
  'msg.busySwitch': 'Cannot switch conversation while a task is running',
  'msg.busyDelete': 'Cannot delete the current conversation while a task is running',
  'msg.disconnected': 'Disconnected',
  'msg.cleared': 'Conversation cleared',
  'msg.currentModel': 'Current model: {name}',
  'msg.noModel': '(not configured)',
  'msg.noSessions': '(no saved conversations)',
  'msg.resumeUsage': 'Usage: /resume <session_id>, browse with /sessions first',
  'msg.sessionNotFound': 'Conversation not found: {id}',
  'msg.noSkills': '(no skills installed)',
  'msg.skillNoDesc': '(no description)',
  'msg.skillFailed': 'Failed to read skills: {err}',
  'msg.busyReload': 'Cannot reload config while a task is running',
  'msg.configReloaded': 'Config reloaded: {provider} / {model} ({count} session(s) updated)',
  'msg.reloadFailed': 'Failed to reload config: {err}',
  'cmd.refresh_config.label': 'Reload config.yaml without restarting',
  'msg.noPrompt': '/{name} has no prompt attached',
  'msg.tokenExpired': 'Token expired, please restart Jify',
  'msg.wsClosed': 'Lost the connection to the local engine',
  'msg.reconnect': 'Reconnect',
  'msg.reconnectFailed': 'Reconnect failed, the engine may still be starting',
  'msg.running': 'A task is running',

  'cmd.help.label': 'List available commands',
  'cmd.clear.label': 'Clear this conversation’s context',
  'cmd.new.label': 'Start a new chat',
  'cmd.model.label': 'Switch model',
  'cmd.sessions.label': 'List recent conversations',
  'cmd.resume.label': 'Open a conversation by id',
  'cmd.skill.label': 'List installed skills',
  'cmd.jify.label': 'Analyze this project and write Jify.md',
  'cmd.learn.label': 'Review this conversation and distill a skill',
}

const ja: Dict = {
  'lang.name': '言語',
  'theme.name': 'テーマ',
  'theme.paper': '紙',
  'theme.gray': 'グレー',
  'theme.night': '夜',
  'app.brandNote': 'Self-Evolving Harness',
  'app.newChat': '新しい会話',
  'app.noSessions': '会話はまだありません',
  'app.sessionUntitled': '新しい会話',
  'app.deleteSession': '会話を削除',
  'app.todosHeading': '今回のタスク',
  'app.teamHeading': '協調状態',
  'app.teamEmpty': '稼働中の worker はありません。',
  'app.teamTools': 'ツール',
  'app.summaryHeading': 'サイド要約',
  'app.summaryEmpty': 'まだ要約はありません。4 往復ごとに古いターンが畳み込まれます。',

  'composer.placeholder': 'メッセージを入力、またはコードを貼り付け（/ でコマンド）',
  'composer.send': '送信',
  'composer.stop': '停止',
  'composer.hint': 'Enter で送信 · Shift+Enter で改行 · / でコマンド · ツール実行には承認が必要',

  'status.idle': '待機中',
  'status.thinking': '考えています',
  'status.outputting': '出力中',
  'status.compressing': 'コンテキストを圧縮中',
  'status.tool': '{name} を実行中',
  'status.disconnected': '切断されました',
  'status.interrupted': '中断しました',

  'boot.starting': 'ローカルエンジンを起動しています…',
  'boot.errorTitle': 'バックエンドが起動しませんでした',
  'boot.noPreload': 'preload が見つかりません。Electron から起動してください',

  'empty.line': 'ローカルエンジンの準備ができました。ツール実行には承認が必要です。',
  'empty.ex1': 'Jify、あなたは何ができるの？',
  'empty.ex2': 'Jify、コードを分析してアーキテクチャを整理してほしい',
  'empty.ex3': 'Jify、あるシステムを監査して脆弱性を探してほしい',

  'tool.running': '実行中',
  'tool.ok': '完了',
  'tool.error': '失敗',
  'tool.expand': '{n} 文字を表示',
  'tool.collapse': '折りたたむ',

  'code.copy': 'コピー',
  'code.copied': 'コピー済み',

  'thinking.summary': '思考',
  'thinking.chars': '{n} 文字',

  'note.error': 'エラー',

  'seal.stamp': '承認待ち',
  'seal.request': 'の実行を要求',
  'seal.queued': '他に {n} 件',
  'seal.approve': '許可',
  'seal.reject': '拒否',
  'seal.allowAll': '今回の残りを全て許可',
  'seal.allowAllHint': 'このターン中の残りのツール実行は確認なしで許可します',
  'seal.break': 'ターンを中断',

  'msg.unknownCommand': '不明なコマンド: /{name}。 / で一覧を表示します。',
  'msg.busyClear': 'タスク実行中は会話をクリアできません',
  'msg.busyNew': 'タスク実行中は新しい会話を開始できません',
  'msg.busyModel': 'タスク実行中はモデルを切り替えできません',
  'msg.busySwitch': 'タスク実行中は会話を切り替えできません',
  'msg.busyDelete': 'タスク実行中は現在の会話を削除できません',
  'msg.disconnected': '切断されました',
  'msg.cleared': '会話履歴を削除しました',
  'msg.currentModel': '現在のモデル: {name}',
  'msg.noModel': '(未設定)',
  'msg.noSessions': '(保存された会話はありません)',
  'msg.resumeUsage': '使い方: /resume <session_id>、まず /sessions で確認してください',
  'msg.sessionNotFound': '会話が見つかりません: {id}',
  'msg.noSkills': '(インストール済みの skill はありません)',
  'msg.skillNoDesc': '(説明なし)',
  'msg.skillFailed': 'skill の読み込みに失敗: {err}',
  'msg.busyReload': 'タスク実行中は設定を再読み込みできません',
  'msg.configReloaded': '設定を再読み込みしました: {provider} / {model}（{count} セッション更新）',
  'msg.reloadFailed': '設定の再読み込みに失敗: {err}',
  'cmd.refresh_config.label': '再起動せずに config.yaml を再読み込み',
  'msg.noPrompt': '/{name} にはプロンプトがありません',
  'msg.tokenExpired': 'token が無効です。Jify を再起動してください',
  'msg.wsClosed': 'ローカルエンジンとの接続が切れました',
  'msg.reconnect': '再接続',
  'msg.reconnectFailed': '再接続に失敗しました。エンジンがまだ起動中かもしれません',
  'msg.running': 'タスク実行中',

  'cmd.help.label': 'コマンド一覧を表示',
  'cmd.clear.label': 'この会話のコンテキストをクリア',
  'cmd.new.label': '新しい会話を開始',
  'cmd.model.label': 'モデルを切り替え',
  'cmd.sessions.label': '最近の会話を一覧',
  'cmd.resume.label': 'ID で会話を開く',
  'cmd.skill.label': 'インストール済み skill を一覧',
  'cmd.jify.label': 'プロジェクトを分析して Jify.md を生成',
  'cmd.learn.label': 'この会話を振り返り skill を抽出',
}

const ko: Dict = {
  'lang.name': '언어',
  'theme.name': '테마',
  'theme.paper': '종이',
  'theme.gray': '회색',
  'theme.night': '밤',
  'app.brandNote': 'Self-Evolving Harness',
  'app.newChat': '새 대화',
  'app.noSessions': '아직 대화가 없습니다',
  'app.sessionUntitled': '새 대화',
  'app.deleteSession': '대화 삭제',
  'app.todosHeading': '이번 작업',
  'app.teamHeading': '협업 상태',
  'app.teamEmpty': '실행 중인 worker가 없습니다.',
  'app.teamTools': '회 도구',
  'app.summaryHeading': '사이드 요약',
  'app.summaryEmpty': '아직 요약이 없습니다. 4회 대화마다 이전 턴이 접혀 들어갑니다.',

  'composer.placeholder': '메시지를 입력하거나 코드를 붙여넣으세요 (/ 로 명령)',
  'composer.send': '보내기',
  'composer.stop': '중지',
  'composer.hint': 'Enter 전송 · Shift+Enter 줄바꿈 · / 명령 · 도구 실행에는 승인이 필요합니다',

  'status.idle': '준비됨',
  'status.thinking': '생각 중',
  'status.outputting': '출력 중',
  'status.compressing': '컨텍스트 압축 중',
  'status.tool': '{name} 실행 중',
  'status.disconnected': '연결 끊김',
  'status.interrupted': '중단됨',

  'boot.starting': '로컬 엔진을 시작하는 중…',
  'boot.errorTitle': '백엔드가 시작되지 않았습니다',
  'boot.noPreload': 'preload 가 없습니다. Electron 으로 실행하세요',

  'empty.line': '로컬 엔진이 준비되었습니다. 도구 실행에는 승인이 필요합니다.',
  'empty.ex1': 'Jify, 너는 어떤 걸 할 수 있어?',
  'empty.ex2': 'Jify, 코드를 분석하고 아키텍처를 정리해줘',
  'empty.ex3': 'Jify, 어떤 시스템을 감사하고 취약점을 찾아줘',

  'tool.running': '실행 중',
  'tool.ok': '완료',
  'tool.error': '실패',
  'tool.expand': '{n}자 펼치기',
  'tool.collapse': '접기',

  'code.copy': '복사',
  'code.copied': '복사됨',

  'thinking.summary': '생각',
  'thinking.chars': '{n}자',

  'note.error': '오류',

  'seal.stamp': '승인 대기',
  'seal.request': '실행을 요청',
  'seal.queued': '뒤에 {n} 개 더',
  'seal.approve': '승인',
  'seal.reject': '거부',
  'seal.allowAll': '이번 턴 전체 허용',
  'seal.allowAllHint': '이번 턴의 나머지 도구 실행을 확인 없이 허용합니다',
  'seal.break': '턴 중단',

  'msg.unknownCommand': '알 수 없는 명령: /{name}. / 로 사용 가능한 명령을 보세요.',
  'msg.busyClear': '작업 실행 중에는 대화를 비울 수 없습니다',
  'msg.busyNew': '작업 실행 중에는 새 대화를 시작할 수 없습니다',
  'msg.busyModel': '작업 실행 중에는 모델을 바꿀 수 없습니다',
  'msg.busySwitch': '작업 실행 중에는 대화를 전환할 수 없습니다',
  'msg.busyDelete': '작업 실행 중에는 현재 대화를 삭제할 수 없습니다',
  'msg.disconnected': '연결이 끊겼습니다',
  'msg.cleared': '대화 기록을 지웠습니다',
  'msg.currentModel': '현재 모델: {name}',
  'msg.noModel': '(설정 없음)',
  'msg.noSessions': '(저장된 대화 없음)',
  'msg.resumeUsage': '사용법: /resume <session_id>, 먼저 /sessions 로 확인하세요',
  'msg.sessionNotFound': '대화를 찾을 수 없습니다: {id}',
  'msg.noSkills': '(설치된 skill 없음)',
  'msg.skillNoDesc': '(설명 없음)',
  'msg.skillFailed': 'skill 을 읽지 못했습니다: {err}',
  'msg.busyReload': '작업 실행 중에는 설정을 다시 불러올 수 없습니다',
  'msg.configReloaded': '설정을 다시 불러왔습니다: {provider} / {model} ({count}개 세션 갱신)',
  'msg.reloadFailed': '설정 다시 불러오기 실패: {err}',
  'cmd.refresh_config.label': '재시작 없이 config.yaml 다시 읽기',
  'msg.noPrompt': '/{name} 에는 프롬프트가 없습니다',
  'msg.tokenExpired': 'token 이 만료되었습니다. Jify 를 다시 시작하세요',
  'msg.wsClosed': '로컬 엔진과의 연결이 끊겼습니다',
  'msg.reconnect': '다시 연결',
  'msg.reconnectFailed': '다시 연결하지 못했습니다. 엔진이 아직 시작 중일 수 있습니다',
  'msg.running': '작업 실행 중',

  'cmd.help.label': '사용 가능한 명령 목록',
  'cmd.clear.label': '이 대화의 컨텍스트 비우기',
  'cmd.new.label': '새 대화 시작',
  'cmd.model.label': '모델 전환',
  'cmd.sessions.label': '최근 대화 목록',
  'cmd.resume.label': 'ID 로 대화 열기',
  'cmd.skill.label': '설치된 skill 목록',
  'cmd.jify.label': '프로젝트를 분석해 Jify.md 생성',
  'cmd.learn.label': '이 대화를 돌아보고 skill 로 정리',
}

const ru: Dict = {
  'lang.name': 'Язык',
  'theme.name': 'Тема',
  'theme.paper': 'Бумага',
  'theme.gray': 'Серый',
  'theme.night': 'Ночь',
  'app.brandNote': 'Self-Evolving Harness',
  'app.newChat': 'Новый диалог',
  'app.noSessions': 'Диалогов пока нет',
  'app.sessionUntitled': 'Новый диалог',
  'app.deleteSession': 'Удалить диалог',
  'app.todosHeading': 'Текущая задача',
  'app.teamHeading': 'Команда',
  'app.teamEmpty': 'Нет запущенных worker.',
  'app.teamTools': 'инстр.',
  'app.summaryHeading': 'Боковое резюме',
  'app.summaryEmpty': 'Резюме пока нет. Каждые 4 раунда старые реплики сворачиваются в него.',

  'composer.placeholder': 'Введите сообщение или вставьте код; / — команды',
  'composer.send': 'Отправить',
  'composer.stop': 'Остановить',
  'composer.hint': 'Enter — отправить · Shift+Enter — перенос строки · / — команды · вызовы инструментов требуют подтверждения',

  'status.idle': 'Готово',
  'status.thinking': 'Обдумываю',
  'status.outputting': 'Печатаю',
  'status.compressing': 'Сжимаю контекст',
  'status.tool': 'Выполняю {name}',
  'status.disconnected': 'Соединение потеряно',
  'status.interrupted': 'Прервано',

  'boot.starting': 'Запускаю локальное ядро…',
  'boot.errorTitle': 'Бэкенд не запустился',
  'boot.noPreload': 'preload не внедрён: запускайте через Electron',

  'empty.line': 'Локальное ядро готово. Вызовы инструментов ждут вашего подтверждения.',
  'empty.ex1': 'Jify, расскажи, что ты умеешь',
  'empty.ex2': 'Jify, помоги разобрать код и описать архитектуру',
  'empty.ex3': 'Jify, помоги провести аудит системы и найти уязвимости',

  'tool.running': 'выполняется',
  'tool.ok': 'готово',
  'tool.error': 'ошибка',
  'tool.expand': 'Показать {n} симв.',
  'tool.collapse': 'Свернуть',

  'code.copy': 'Копировать',
  'code.copied': 'Скопировано',

  'thinking.summary': 'Рассуждение',
  'thinking.chars': '{n} симв.',

  'note.error': 'Ошибка',

  'seal.stamp': 'ПОДПИСЬ',
  'seal.request': 'просит выполнить',
  'seal.queued': 'ещё {n} в очереди',
  'seal.approve': 'Разрешить',
  'seal.reject': 'Отклонить',
  'seal.allowAll': 'Разрешить весь ход',
  'seal.allowAllHint': 'Разрешить оставшиеся вызовы инструментов в этом ходе без запроса',
  'seal.break': 'Прервать ход',

  'msg.unknownCommand': 'Неизвестная команда: /{name}. Введите / для списка.',
  'msg.busyClear': 'Нельзя очистить диалог, пока задача выполняется',
  'msg.busyNew': 'Нельзя начать новый диалог, пока задача выполняется',
  'msg.busyModel': 'Нельзя сменить модель, пока задача выполняется',
  'msg.busySwitch': 'Нельзя переключить диалог, пока задача выполняется',
  'msg.busyDelete': 'Нельзя удалить текущий диалог, пока задача выполняется',
  'msg.disconnected': 'Соединение потеряно',
  'msg.cleared': 'История диалога очищена',
  'msg.currentModel': 'Текущая модель: {name}',
  'msg.noModel': '(не настроена)',
  'msg.noSessions': '(сохранённых диалогов нет)',
  'msg.resumeUsage': 'Использование: /resume <session_id>, сначала посмотрите /sessions',
  'msg.sessionNotFound': 'Диалог не найден: {id}',
  'msg.noSkills': '(установленных skill нет)',
  'msg.skillNoDesc': '(без описания)',
  'msg.skillFailed': 'Не удалось прочитать skill: {err}',
  'msg.busyReload': 'Нельзя перезагрузить настройки, пока выполняется задача',
  'msg.configReloaded': 'Настройки перезагружены: {provider} / {model} (обновлено сессий: {count})',
  'msg.reloadFailed': 'Не удалось перезагрузить настройки: {err}',
  'cmd.refresh_config.label': 'Перечитать config.yaml без перезапуска',
  'msg.noPrompt': 'у /{name} нет привязанного промпта',
  'msg.tokenExpired': 'Токен истёк, перезапустите Jify',
  'msg.wsClosed': 'Связь с локальным ядром потеряна',
  'msg.reconnect': 'Переподключиться',
  'msg.reconnectFailed': 'Не удалось переподключиться, возможно ядро ещё запускается',
  'msg.running': 'Задача выполняется',

  'cmd.help.label': 'Список доступных команд',
  'cmd.clear.label': 'Очистить контекст этого диалога',
  'cmd.new.label': 'Начать новый диалог',
  'cmd.model.label': 'Сменить модель',
  'cmd.sessions.label': 'Последние диалоги',
  'cmd.resume.label': 'Открыть диалог по id',
  'cmd.skill.label': 'Список установленных skill',
  'cmd.jify.label': 'Разобрать проект и создать Jify.md',
  'cmd.learn.label': 'Пересмотреть диалог и выделить skill',
}

export const DICTS: Record<Lang, Dict> = { zh, en, ja, ko, ru }

const STORAGE_KEY = 'jify.lang'

/** 把系统语言映射到支持的语言，匹配不到时返回 en */
export function detectLang(): Lang {
  const saved = localStorage.getItem(STORAGE_KEY) as Lang | null
  if (saved && saved in DICTS) return saved
  const nav = (navigator.language || 'en').toLowerCase()
  if (nav.startsWith('zh')) return 'zh'
  if (nav.startsWith('ja')) return 'ja'
  if (nav.startsWith('ko')) return 'ko'
  if (nav.startsWith('ru')) return 'ru'
  return 'en'
}

export function saveLang(lang: Lang): void {
  localStorage.setItem(STORAGE_KEY, lang)
}

/** 替换 {name} 占位符；缺失键回退中文，仍缺失则返回键名本身，便于发现漏翻 */
export function translate(lang: Lang, key: string, vars?: Record<string, string | number>): string {
  const raw = DICTS[lang]?.[key] ?? zh[key] ?? key
  if (!vars) return raw
  return raw.replace(/\{(\w+)\}/g, (_, k) => (k in vars ? String(vars[k]) : `{${k}}`))
}
