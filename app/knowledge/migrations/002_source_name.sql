-- 为浏览器上传添加可选展示信息，兼容已有的命令行导入文档。
ALTER TABLE incident_runbook_documents ADD COLUMN IF NOT EXISTS source_name TEXT
    CHECK (source_name IS NULL OR length(source_name) BETWEEN 1 AND 180);
