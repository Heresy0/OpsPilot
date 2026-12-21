"""调查与诊断共用的模型选择、调用预算和输入输出计量。"""
import json

from langchain_core.messages import HumanMessage, SystemMessage

from agents import ENGINE_ID
from runtime.context import ExecutionError, activate, invoke_chat_model


def model_for(models, role):
    return models.get(role) or models.get('investigation') if isinstance(models, dict) else models


def call_model(model, context, stage, prompt, payload, schema):
    body = json.dumps({'stage': stage, 'input': payload, 'output_schema': schema}, ensure_ascii=False, separators=(',', ':'))
    context.emit({'type': 'model_input', 'role': stage, 'engine_id': ENGINE_ID,
                  'input_chars': len(prompt) + len(body), 'system_chars': len(prompt),
                  'schema_chars': len(json.dumps(schema, ensure_ascii=False)),
                  'payload_chars': len(json.dumps(payload, ensure_ascii=False))})
    with activate(context):
        response = invoke_chat_model(model, [SystemMessage(content=prompt), HumanMessage(content=body)], stage, terminal=True)
    finish = getattr(response, 'response_metadata', {}).get('finish_reason', 'unknown')
    context.emit({'type': 'model_output', 'role': stage, 'finish_reason': finish if finish in {'stop', 'length', 'tool_calls'} else 'unknown',
                  'output_chars': len(str(response.content)), 'tool_call_count': len(getattr(response, 'tool_calls', []))})
    if context.elapsed() >= context.limits.seconds:
        raise ExecutionError('TIME_BUDGET_EXCEEDED')
    if finish == 'length':
        raise ExecutionError('OUTPUT_TRUNCATED')
    return response
