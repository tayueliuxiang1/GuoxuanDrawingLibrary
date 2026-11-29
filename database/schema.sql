-- 国轩图库管理系统 SQLite 核心数据库 Schema (V1)
-- 所有时间字段采用 ISO-8601 UTC/本地标准文本存储

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

-- 1. 图库注册表（支持多图库）
CREATE TABLE IF NOT EXISTS libraries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    root_path TEXT NOT NULL,
    excel_catalog_path TEXT DEFAULT '',
    description TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active', -- active | archived
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. 任务主表
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    library_id INTEGER REFERENCES libraries(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    task_type TEXT NOT NULL, -- init | import | split | audit | excel_match | sandbox_exp
    status TEXT NOT NULL DEFAULT 'pending', -- pending | running | paused | completed | failed | cancelled
    progress REAL NOT NULL DEFAULT 0.0,
    current_stage TEXT DEFAULT '',
    user_prompt TEXT DEFAULT '',
    result_summary TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

-- 3. 任务阶段 / Agent 执行步骤与工具调用追踪
CREATE TABLE IF NOT EXISTS task_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_order INTEGER NOT NULL,
    agent_role TEXT NOT NULL,
    skill_name TEXT DEFAULT '',
    tool_name TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    evidence_json TEXT DEFAULT '{}',
    output_summary TEXT DEFAULT '',
    started_at TEXT,
    finished_at TEXT
);

-- 4. 图纸资产登记表（每张拆分/导入后的标准图纸记录）
CREATE TABLE IF NOT EXISTS drawings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    agent_run_id TEXT DEFAULT '',
    unit_id TEXT DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    source_name TEXT DEFAULT '',
    source_file_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    derived_file_path TEXT DEFAULT '',
    derived_sha256 TEXT DEFAULT '',
    file_format TEXT NOT NULL, -- dwg | dxf | pdf
    layout_or_page TEXT DEFAULT '',
    drawing_no TEXT DEFAULT '',
    drawing_title TEXT DEFAULT '',
    revision TEXT DEFAULT '',
    recognition_confidence REAL DEFAULT 0.0,
    recognition_method TEXT DEFAULT 'deterministic', -- deterministic | ai_text | ai_vision | manual
    review_status TEXT NOT NULL DEFAULT 'pending_review', -- reviewing | auto_confirmed | pending_review | confirmed | rejected | void | review_blocked | needs_reconcile
    section_image_path TEXT DEFAULT '',
    metadata_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 5. Excel 图纸目录快照与核对映射表
CREATE TABLE IF NOT EXISTS excel_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    workbook_path TEXT NOT NULL,
    sheet_name TEXT NOT NULL,
    row_index INTEGER NOT NULL,
    drawing_no TEXT NOT NULL,
    drawing_title TEXT DEFAULT '',
    revision TEXT DEFAULT '',
    linked_drawing_id INTEGER REFERENCES drawings(id) ON DELETE SET NULL,
    match_status TEXT NOT NULL DEFAULT 'unmatched', -- matched | missing_file | mismatch | duplicate | unmatched
    raw_row_json TEXT DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- 6. 核对与审核异常事项表
CREATE TABLE IF NOT EXISTS audit_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    issue_type TEXT NOT NULL, -- missing_file | orphan_file | duplicate_no | mismatch | uncertain_no | void_drawing
    severity TEXT NOT NULL DEFAULT 'warning', -- info | warning | critical
    drawing_no TEXT DEFAULT '',
    description TEXT NOT NULL,
    evidence_json TEXT DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open', -- open | approved_fix | fixed | ignored
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

-- 7. 文件修改备份与 SHA-256 审计日志
CREATE TABLE IF NOT EXISTS file_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    operation TEXT NOT NULL, -- backup | restore | write_excel | write_dwg | release
    target_path TEXT NOT NULL,
    backup_path TEXT DEFAULT '',
    sha256_before TEXT DEFAULT '',
    sha256_after TEXT DEFAULT '',
    approved_by_user INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- 8. AI API 调用与费用追踪表（严格控制月度 $10 预算）
CREATE TABLE IF NOT EXISTS ai_usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    request_type TEXT NOT NULL, -- text | reasoner | vision
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'success', -- success | failed | fallback | budget_blocked
    error_message TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

-- 9. 自主研发 Sandbox 实验与变更记录表
CREATE TABLE IF NOT EXISTS sandbox_experiments (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    target_scope TEXT NOT NULL, -- skill | core | module
    status TEXT NOT NULL DEFAULT 'draft', -- draft | tested | golden_verified | reviewed | approved | rejected
    test_report_path TEXT DEFAULT '',
    reviewer_notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 10. 系统键值状态表（如首次启动数据根目录、schema 版本等）
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 11. 图纸人工审核历史表
CREATE TABLE IF NOT EXISTS review_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drawing_id INTEGER NOT NULL REFERENCES drawings(id) ON DELETE CASCADE,
    action TEXT NOT NULL, -- confirm | modify_no | mark_void | reject | batch_confirm
    old_drawing_no TEXT DEFAULT '',
    new_drawing_no TEXT DEFAULT '',
    old_status TEXT DEFAULT '',
    new_status TEXT DEFAULT '',
    comment TEXT DEFAULT '',
    reviewer TEXT DEFAULT 'local_user',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drawings_library_no ON drawings(library_id, drawing_no);
CREATE INDEX IF NOT EXISTS idx_drawings_run_unit ON drawings(agent_run_id, unit_id);
CREATE INDEX IF NOT EXISTS idx_excel_library_no ON excel_records(library_id, drawing_no);
CREATE INDEX IF NOT EXISTS idx_audit_library_status ON audit_issues(library_id, status);
CREATE INDEX IF NOT EXISTS idx_ai_usage_month ON ai_usage_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_review_history_drawing ON review_history(drawing_id);
