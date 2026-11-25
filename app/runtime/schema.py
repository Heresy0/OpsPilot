"""共用的 Schema 展示处理函数，独立于 Agent 和工作流。"""

def compact_schema(schema):
    """移除展示元数据，保留校验约束。"""
    if isinstance(schema, list):
        return [compact_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {key: compact_schema(value) for key, value in schema.items()
            if key not in {'title', 'examples'}}
