use super::{Tool, ToolContext};
use anyhow::Result;
use async_trait::async_trait;
use serde_json::{json, Value};

pub struct OpsTelemetryTool;

#[async_trait]
impl Tool for OpsTelemetryTool {
    fn name(&self) -> &str {
        "ops_telemetry"
    }
    fn description(&self) -> &str {
        "获取宿主机实时显存/内存/磁盘/温度、隐私屏和虚拟显示器状态（<1ms 零进程开销）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {},
            "additionalProperties": false
        })
    }
    async fn execute(&self, _args: Value, ctx: &ToolContext) -> Result<Value> {
        let (model, asr) = {
            let cfg = ctx.config.read().await;
            let asr_name = if cfg.asr_model.is_empty() {
                "builtin-sensevoice".to_string()
            } else {
                cfg.asr_model.clone()
            };
            (cfg.local_llm_model.clone(), asr_name)
        };
        let tel = ctx
            .display_ops
            .quick_telemetry(ctx.portal_summary(), &model, &asr)
            .await;
        Ok(serde_json::to_value(tel)?)
    }
}

pub struct OpsPrivacyScreenTool;

#[async_trait]
impl Tool for OpsPrivacyScreenTool {
    fn name(&self) -> &str {
        "ops_privacy_screen"
    }
    fn description(&self) -> &str {
        "开启或关闭宿主机本地物理显示器隐私屏（黑屏保护，不影响远控画面）"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "enabled": { "type": "boolean", "description": "true 开启物理黑屏隐私模式，false 恢复亮屏" }
            },
            "required": ["enabled"]
        })
    }
    async fn execute(&self, args: Value, ctx: &ToolContext) -> Result<Value> {
        let enabled = args["enabled"].as_bool().unwrap_or(true);
        let res = ctx.display_ops.set_privacy_screen(enabled).await;
        Ok(serde_json::to_value(res)?)
    }
}

pub struct OpsLockScreenTool;

#[async_trait]
impl Tool for OpsLockScreenTool {
    fn name(&self) -> &str {
        "ops_lock_screen"
    }
    fn description(&self) -> &str {
        "立即锁定宿主机操作系统屏幕"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {},
            "additionalProperties": false
        })
    }
    async fn execute(&self, _args: Value, ctx: &ToolContext) -> Result<Value> {
        let res = ctx.display_ops.lock_screen().await;
        Ok(serde_json::to_value(res)?)
    }
}

pub struct OpsVirtualDisplayTool;

#[async_trait]
impl Tool for OpsVirtualDisplayTool {
    fn name(&self) -> &str {
        "ops_virtual_display"
    }
    fn description(&self) -> &str {
        "检测宿主机虚拟显示器（Linux VKMS / Windows Virtual Display）驱动与输出状态"
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {},
            "additionalProperties": false
        })
    }
    async fn execute(&self, _args: Value, ctx: &ToolContext) -> Result<Value> {
        let status = ctx.display_ops.virtual_display_status();
        Ok(serde_json::to_value(status)?)
    }
}
